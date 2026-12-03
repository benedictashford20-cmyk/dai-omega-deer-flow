"""Supabase access-token authentication for the Dai Ω gateway.

The same Supabase project backs daiizen and Dai Ω, so a Supabase access token
is accepted here as a second credential next to local email/password
sessions and personal access tokens.

Trust model: only ``app_metadata.role`` / ``user_metadata.role`` may decide
the admin bit. The top-level ``role`` claim is PostgREST's ``authenticated``
and must never be read as a privilege signal.

Local accounts stay authoritative for storage ownership: an incoming Supabase
identity is resolved to an existing local user by email. A Supabase ``admin``
claim may elevate the role for the lifetime of the request; it is never
persisted and never demotes a local admin.
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from typing import Any

import jwt
from fastapi import HTTPException, Request, status
from jwt import PyJWKClient

from app.gateway.auth.errors import AuthErrorCode, AuthErrorResponse
from app.gateway.auth.models import User

logger = logging.getLogger(__name__)

DEFAULT_AUDIENCE = "authenticated"
_JWKS_CACHE_SECONDS = 300
_ENV_AUTO_PROVISION = "SUPABASE_AUTH_AUTO_PROVISION"
_ENV_JWT_ISSUER = "SUPABASE_JWT_ISSUER"
_ENV_JWT_SECRET = "SUPABASE_JWT_SECRET"
_ENV_JWT_AUDIENCE = "SUPABASE_JWT_AUDIENCE"
_ENV_ALLOWED_DOMAINS = "SUPABASE_AUTH_ALLOWED_EMAIL_DOMAINS"


class SupabaseAuthError(Exception):
    """Verification failure carrying the gateway auth error semantics."""

    def __init__(self, code: AuthErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class SupabaseIdentity:
    subject: str
    email: str | None
    email_verified: bool
    role: str
    claims: dict[str, Any]


def _truthy(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _supabase_url() -> str:
    url = (os.environ.get("SUPABASE_URL") or os.environ.get("VITE_SUPABASE_URL") or "").strip()
    return url.rstrip("/")


def _extract_role(payload: dict[str, Any]) -> str:
    for key in ("app_metadata", "user_metadata"):
        metadata = payload.get(key)
        if isinstance(metadata, dict):
            role = metadata.get("role")
            if role in {"admin", "user"}:
                return role
    # Deliberately ignore the top-level ``role`` claim (always "authenticated"
    # for Supabase tokens) so a service token cannot borrow admin semantics.
    return "user"


def _extract_email_verified(payload: dict[str, Any]) -> bool:
    metadata = payload.get("user_metadata")
    if isinstance(metadata, dict) and metadata.get("email_verified") is True:
        return True
    return bool(payload.get("email_confirmed_at"))


class SupabaseJWTVerifier:
    """Verify Supabase-issued access tokens (ES256 via JWKS, HS256 fallback)."""

    def __init__(
        self,
        *,
        supabase_url: str,
        jwt_secret: str | None = None,
        issuer: str | None = None,
        audience: str = DEFAULT_AUDIENCE,
    ) -> None:
        self._supabase_url = supabase_url
        self._secret = jwt_secret
        self._issuer = issuer or f"{supabase_url}/auth/v1"
        self._audience = audience
        self._jwks_uri = f"{supabase_url}/auth/v1/.well-known/jwks.json"
        self._client: PyJWKClient | None = None
        self._lock = threading.Lock()

    @property
    def issuer(self) -> str:
        return self._issuer

    @property
    def jwks_uri(self) -> str:
        return self._jwks_uri

    def _jwks_client(self) -> PyJWKClient:
        if self._client is None:
            with self._lock:
                if self._client is None:
                    self._client = PyJWKClient(
                        self._jwks_uri,
                        cache_keys=True,
                        lifespan=_JWKS_CACHE_SECONDS,
                    )
        return self._client

    def _decode(self, token: str) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise SupabaseAuthError(AuthErrorCode.TOKEN_INVALID, "Malformed token") from exc

        algorithm = header.get("alg")
        if not isinstance(algorithm, str) or not algorithm:
            raise SupabaseAuthError(AuthErrorCode.TOKEN_INVALID, "Token has no algorithm")

        try:
            if algorithm == "HS256":
                if not self._secret:
                    raise SupabaseAuthError(
                        AuthErrorCode.TOKEN_INVALID,
                        "HS256 token received but SUPABASE_JWT_SECRET is not configured",
                    )
                return jwt.decode(
                    token,
                    self._secret,
                    algorithms=["HS256"],
                    audience=self._audience,
                    issuer=self._issuer,
                )

            if algorithm.startswith("HS"):
                raise SupabaseAuthError(AuthErrorCode.TOKEN_INVALID, f"Unsupported algorithm {algorithm}")

            signing_key = self._jwks_client().get_signing_key_from_jwt(token)
            return jwt.decode(
                token,
                signing_key.key,
                algorithms=[algorithm],
                audience=self._audience,
                issuer=self._issuer,
            )
        except jwt.ExpiredSignatureError as exc:
            raise SupabaseAuthError(AuthErrorCode.TOKEN_EXPIRED, "Supabase token expired") from exc
        except jwt.InvalidSignatureError as exc:
            raise SupabaseAuthError(AuthErrorCode.TOKEN_INVALID, "Invalid Supabase token signature") from exc
        except jwt.InvalidAudienceError as exc:
            raise SupabaseAuthError(AuthErrorCode.TOKEN_INVALID, f"Unexpected token audience: {exc}") from exc
        except jwt.InvalidIssuerError as exc:
            raise SupabaseAuthError(AuthErrorCode.TOKEN_INVALID, f"Unexpected token issuer: {exc}") from exc
        except jwt.PyJWTError as exc:
            raise SupabaseAuthError(AuthErrorCode.TOKEN_INVALID, f"Token validation failed: {exc}") from exc

    def verify(self, token: str) -> SupabaseIdentity:
        payload = self._decode(token)
        subject = payload.get("sub")
        if not isinstance(subject, str) or not subject:
            raise SupabaseAuthError(AuthErrorCode.TOKEN_INVALID, "Token has no subject")

        email = payload.get("email")
        email = email.strip().lower() if isinstance(email, str) and email.strip() else None

        return SupabaseIdentity(
            subject=subject,
            email=email,
            email_verified=_extract_email_verified(payload),
            role=_extract_role(payload),
            claims=payload,
        )


# One verifier per process: the JWKS client keeps its own key cache.
_verifier: SupabaseJWTVerifier | None = None
_verifier_signature: tuple[str, str | None, str, str] | None = None


def get_supabase_verifier() -> SupabaseJWTVerifier:
    """Return the process-wide verifier, rebuilding when env changes."""

    global _verifier, _verifier_signature

    url = _supabase_url()
    if not url:
        raise SupabaseAuthError(
            AuthErrorCode.NOT_AUTHENTICATED,
            "Supabase authentication is not configured (SUPABASE_URL missing)",
        )

    secret = os.environ.get(_ENV_JWT_SECRET) or None
    issuer = os.environ.get(_ENV_JWT_ISSUER) or f"{url}/auth/v1"
    audience = os.environ.get(_ENV_JWT_AUDIENCE) or DEFAULT_AUDIENCE
    signature = (url, secret, issuer, audience)

    if _verifier is None or _verifier_signature != signature:
        _verifier = SupabaseJWTVerifier(
            supabase_url=url,
            jwt_secret=secret,
            issuer=issuer,
            audience=audience,
        )
        _verifier_signature = signature

    return _verifier


def _auth_error(error: SupabaseAuthError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=AuthErrorResponse(code=error.code, message=error.message).model_dump(),
    )


def _allowed_domains() -> tuple[str, ...]:
    raw = os.environ.get(_ENV_ALLOWED_DOMAINS) or ""
    return tuple(part.strip().lower() for part in raw.split(",") if part.strip())


async def resolve_identity_to_user(identity: SupabaseIdentity, provider: Any | None = None) -> User:
    """Map a verified Supabase identity onto a local gateway user.

    - existing local user by email: reuse storage identity, let a Supabase
      ``admin`` claim elevate the role for this request only;
    - unknown email: provisions a new local user when enabled, otherwise 403.

    ``provider`` is injectable for tests; production passes ``None`` and the
    cached ``LocalAuthProvider`` is resolved lazily so importing this module
    never pulls the gateway's ORM stack.
    """

    if provider is None:
        from app.gateway.deps import get_local_provider

        provider = get_local_provider()

    if not identity.email:
        raise _auth_error(SupabaseAuthError(AuthErrorCode.TOKEN_INVALID, "Supabase token has no email claim"))

    domains = _allowed_domains()
    if domains and identity.email.rsplit("@", 1)[-1] not in domains:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Email domain is not allowed for Dai Ω: {identity.email}",
        )

    user = await provider.get_user_by_email(identity.email)

    if user is None:
        if not identity.email_verified:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Supabase email is not verified; cannot provision a Dai Ω account",
            )
        if not _truthy(os.environ.get(_ENV_AUTO_PROVISION), True):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "This Supabase account has no Dai Ω account yet. "
                    "Sign in with an invited account or ask an operator to provision one."
                ),
            )
        user = await provider.create_user(
            email=identity.email,
            password=None,
            system_role=identity.role,
            needs_setup=False,
        )
        logger.info("Provisioned Dai Ω user from Supabase identity: %s (%s)", identity.email, identity.role)
        return user

    if identity.role == "admin" and user.system_role != "admin":
        # Request-scoped elevation: never persist, never demote a local admin.
        user = user.model_copy(update={"system_role": "admin"})

    return user


async def authenticate_supabase_request(request: Request) -> User:
    """Authenticate an ``Authorization: Bearer <supabase-access-token>`` request."""

    authorization = request.headers.get("authorization") or ""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _auth_error(SupabaseAuthError(AuthErrorCode.NOT_AUTHENTICATED, "Bearer token missing"))

    try:
        identity = get_supabase_verifier().verify(token.strip())
    except SupabaseAuthError as error:
        raise _auth_error(error) from error

    return await resolve_identity_to_user(identity)

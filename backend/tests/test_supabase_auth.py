"""Tests for Supabase access-token authentication (shared daiizen account).

Covers the trust boundary that matters most: only ``app_metadata`` /
``user_metadata`` may carry the admin bit, and a Supabase identity never
overwrites local storage ownership or demotes a local admin.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest

from app.gateway.auth.models import User
from app.gateway.auth.supabase import (
    SupabaseAuthError,
    SupabaseIdentity,
    SupabaseJWTVerifier,
    resolve_identity_to_user,
)

SECRET = "unit-test-secret-value-32-bytes!!"
SUPABASE_URL = "https://example.supabase.co"
ISSUER = f"{SUPABASE_URL}/auth/v1"


def _token(**overrides) -> str:
    payload = {
        "sub": "310a3b55-98f3-4d1b-bfd5-6464ca77a7bd",
        "email": "sean_lab@me.com",
        "aud": "authenticated",
        "iss": ISSUER,
        "exp": datetime.now(UTC) + timedelta(hours=1),
        "role": "authenticated",
        "app_metadata": {"role": "admin", "provider": "email"},
        "user_metadata": {"email_verified": True},
    }
    payload.update(overrides)
    return jwt.encode(payload, SECRET, algorithm="HS256")


@pytest.fixture()
def verifier() -> SupabaseJWTVerifier:
    return SupabaseJWTVerifier(supabase_url=SUPABASE_URL, jwt_secret=SECRET)


class _FakeProvider:
    def __init__(self, user: User | None = None) -> None:
        self.user = user
        self.created = 0

    async def get_user_by_email(self, email: str) -> User | None:
        return self.user

    async def create_user(self, email: str, password: str | None = None, system_role: str = "user", needs_setup: bool = False) -> User:
        self.created += 1
        self.user = User(id=uuid4(), email=email, password_hash=None, system_role=system_role, needs_setup=needs_setup)  # type: ignore[arg-type]
        return self.user


# ── verification ──────────────────────────────────────────────────────────


def test_admin_claim_from_app_metadata(verifier: SupabaseJWTVerifier):
    identity = verifier.verify(_token())
    assert identity.role == "admin"
    assert identity.email == "sean_lab@me.com"
    assert identity.email_verified is True


def test_top_level_authenticated_role_is_not_admin(verifier: SupabaseJWTVerifier):
    identity = verifier.verify(_token(app_metadata={}, user_metadata={"email_verified": True}))
    assert identity.role == "user"


def test_user_metadata_admin_is_honoured(verifier: SupabaseJWTVerifier):
    identity = verifier.verify(_token(app_metadata={}, user_metadata={"role": "admin", "email_verified": True}))
    assert identity.role == "admin"


def test_expired_token_rejected(verifier: SupabaseJWTVerifier):
    with pytest.raises(SupabaseAuthError) as exc:
        verifier.verify(_token(exp=datetime.now(UTC) - timedelta(minutes=5)))
    assert exc.value.code == "token_expired"


def test_wrong_signature_rejected(verifier: SupabaseJWTVerifier):
    bad = jwt.encode({"sub": "u", "aud": "authenticated", "iss": ISSUER, "exp": datetime.now(UTC) + timedelta(hours=1)}, "wrong-secret-value-32-bytes-long!!", algorithm="HS256")
    with pytest.raises(SupabaseAuthError) as exc:
        verifier.verify(bad)
    assert exc.value.code == "token_invalid"


def test_wrong_issuer_rejected(verifier: SupabaseJWTVerifier):
    with pytest.raises(SupabaseAuthError):
        verifier.verify(_token(iss="https://evil.example/auth/v1"))


def test_wrong_audience_rejected(verifier: SupabaseJWTVerifier):
    with pytest.raises(SupabaseAuthError):
        verifier.verify(_token(aud="anon"))


def test_hs256_requires_configured_secret():
    verifier = SupabaseJWTVerifier(supabase_url=SUPABASE_URL, jwt_secret=None)
    with pytest.raises(SupabaseAuthError):
        verifier.verify(_token())


# ── identity → local user ─────────────────────────────────────────────────


def test_supabase_admin_elevates_local_user_for_request_only():
    local = User(id=uuid4(), email="sean_lab@me.com", password_hash=None, system_role="user")  # type: ignore[arg-type]
    provider = _FakeProvider(local)
    result = asyncio.run(resolve_identity_to_user(SupabaseIdentity("sub", "sean_lab@me.com", True, "admin", {}), provider=provider))
    assert result.system_role == "admin"
    assert local.system_role == "user"  # storage untouched


def test_supabase_user_never_demotes_local_admin():
    local = User(id=uuid4(), email="sean_lab@me.com", password_hash=None, system_role="admin")  # type: ignore[arg-type]
    provider = _FakeProvider(local)
    result = asyncio.run(resolve_identity_to_user(SupabaseIdentity("sub", "sean_lab@me.com", True, "user", {}), provider=provider))
    assert result.system_role == "admin"


def test_unknown_email_is_provisioned_when_enabled(monkeypatch):
    monkeypatch.delenv("SUPABASE_AUTH_AUTO_PROVISION", raising=False)
    provider = _FakeProvider(None)
    result = asyncio.run(resolve_identity_to_user(SupabaseIdentity("sub", "new@dai-yan.me", True, "user", {}), provider=provider))
    assert provider.created == 1
    assert result.email == "new@dai-yan.me"


def test_unknown_email_blocked_when_auto_provision_disabled(monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setenv("SUPABASE_AUTH_AUTO_PROVISION", "0")
    provider = _FakeProvider(None)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(resolve_identity_to_user(SupabaseIdentity("sub", "new@dai-yan.me", True, "user", {}), provider=provider))
    assert exc.value.status_code == 403
    assert provider.created == 0


def test_unverified_email_cannot_provision():
    from fastapi import HTTPException

    provider = _FakeProvider(None)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(resolve_identity_to_user(SupabaseIdentity("sub", "new@dai-yan.me", False, "admin", {}), provider=provider))
    assert exc.value.status_code == 403


def test_domain_allowlist(monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setenv("SUPABASE_AUTH_ALLOWED_EMAIL_DOMAINS", "dai-yan.me")
    provider = _FakeProvider(None)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(resolve_identity_to_user(SupabaseIdentity("sub", "someone@gmail.com", True, "user", {}), provider=provider))
    assert exc.value.status_code == 403

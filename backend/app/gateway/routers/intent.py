"""意图理解接口 —— Dai Ω 作为 OS 层对上层应用暴露的最小能力。

约定（2026-12）：daiizen（应用层）在用户发消息时先调本接口拿结构化意图，
再由应用层自己做商品检索/下单/文案；omega 不持有业务数据，只负责"听懂"。

POST /api/v1/intent
  body: {"message": "...", "language": "zh|en", "app": "daiizen"}
  resp: {"intent": "...", "keywords": [...], "categorySlug": "...",
         "budgetMaxUsdd": 0, "language": "...", "replyHint": "..."}

配置（全部可选，缺配置时返回 503，上层自动回落本地推理）：
  OMEGA_INTENT_BASE_URL   OpenAI 兼容端点，如 https://ark.cn-beijing.volces.com/api/v3
  OMEGA_INTENT_API_KEY    对应 key
  OMEGA_INTENT_MODEL      模型名，如 doubao-seed-1-8-251228
  OMEGA_INTENT_TOKEN      服务间令牌；设置后请求必须带 Authorization: Bearer <token>
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/v1", tags=["intent"])

IntentName = Literal["recommend", "search", "compare", "price", "support", "smalltalk"]

SYSTEM_PROMPT = """You are the intent-understanding module of Daiizen, a cross-border e-commerce app.
Return STRICT JSON only, no prose, with this shape:
{"intent":"recommend|search|compare|price|support|smalltalk","keywords":["lowercase product words"],"categorySlug":"<slug or empty>","budgetMaxUsdd":<number or 0>,"language":"zh|en|other","replyHint":"<short tone hint, optional>"}
Rules:
- keywords must be concrete product nouns (e.g. "socks","kitchen","usb cable"), never greetings or filler.
- categorySlug only when the user clearly names a category; otherwise empty string.
- budgetMaxUsdd: parse "under $20", "20 美元以内" etc; 0 when absent.
- language follows the user's message."""


class IntentIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    language: str = "en"
    app: str = "daiizen"


class IntentOut(BaseModel):
    intent: IntentName = "search"
    keywords: list[str] = []
    categorySlug: str = ""
    budgetMaxUsdd: float = 0
    language: str = "en"
    replyHint: str = ""


def _config() -> tuple[str, str, str] | None:
    base = os.getenv("OMEGA_INTENT_BASE_URL", "").rstrip("/")
    key = os.getenv("OMEGA_INTENT_API_KEY", "")
    model = os.getenv("OMEGA_INTENT_MODEL", "")
    if not (base and key and model):
        return None
    return base, key, model


def _coerce(payload: Any, fallback_language: str) -> IntentOut:
    if not isinstance(payload, dict):
        return IntentOut(language=fallback_language)
    intent = payload.get("intent", "search")
    if intent not in ("recommend", "search", "compare", "price", "support", "smalltalk"):
        intent = "search"
    keywords = [str(k).lower().strip() for k in (payload.get("keywords") or []) if str(k).strip()][:6]
    budget = payload.get("budgetMaxUsdd") or 0
    try:
        budget = float(budget)
    except (TypeError, ValueError):
        budget = 0
    lang = payload.get("language") or fallback_language
    if lang not in ("zh", "en", "other"):
        lang = fallback_language
    return IntentOut(
        intent=intent,
        keywords=keywords,
        categorySlug=str(payload.get("categorySlug") or ""),
        budgetMaxUsdd=max(0.0, budget),
        language=lang,
        replyHint=str(payload.get("replyHint") or "")[:80],
    )


@router.post("/intent", response_model=IntentOut)
async def understand_intent(body: IntentIn, authorization: str | None = Header(default=None)) -> IntentOut:
    expected = os.getenv("OMEGA_INTENT_TOKEN", "")
    if expected:
        token = (authorization or "").removeprefix("Bearer ").strip()
        if token != expected:
            raise HTTPException(status_code=401, detail="invalid service token")

    cfg = _config()
    if cfg is None:
        # 未配置模型：让上层走自己的兜底，而不是在 OS 层假装成功
        raise HTTPException(status_code=503, detail="intent model not configured")

    base, key, model = cfg
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "temperature": 0.1,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": f"{body.message}\n(ui language: {body.language}, app: {body.app})"},
                    ],
                },
            )
        resp.raise_for_status()
        text = resp.json()["choices"][0]["message"]["content"]
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"upstream model error: {exc}") from exc

    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="model returned non-JSON") from None
    return _coerce(parsed, body.language)

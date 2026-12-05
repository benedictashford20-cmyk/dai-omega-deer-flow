"""Dai Ω intent layer (OS): structured intent + catalog-grounded shop chat.

生产部署：HK 43.129.72.104 /opt/omega-intent，systemd 单元 omega-intent，
127.0.0.1:8801，nginx 由 api.dai-yan.me/omega-intent/ 反代。
模型走 OpenAI 兼容网关（默认 DeepSeek deepseek-flash）。
"""
import json
import os
import re
from typing import Any, Dict, List, Optional

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

BASE_URL = os.getenv("OMEGA_INTENT_BASE_URL", "").rstrip("/")
API_KEY = os.getenv("OMEGA_INTENT_API_KEY", "")
MODEL = os.getenv("OMEGA_INTENT_MODEL", "deepseek-flash")
TOKEN = os.getenv("OMEGA_INTENT_TOKEN", "")

CATEGORIES = [
    "baby-maternal-care", "infant-gear", "fem-care", "storage",
    "kitchenware", "bottles", "daily", "cleaning",
]

INTENT_SCHEMA = (
    'Return JSON only: {"intent":"recommend|search|compare|price|support|smalltalk",'
    '"keywords":["product nouns in the same language as the user"],"categorySlug":"",'
    '"budgetMaxUsdd":0,"language":"zh|en|other"}. '
    "categorySlug must be one of: " + ", ".join(CATEGORIES) + " (or empty string)."
)

app = FastAPI(title="Dai Omega Intent", version="1.0")


class IntentRequest(BaseModel):
    message: str = Field(..., max_length=400)
    locale: Optional[str] = "zh"


class ChatRequest(BaseModel):
    message: str = Field(..., max_length=400)
    locale: Optional[str] = "zh"
    history: Optional[List[Dict[str, str]]] = None
    order: Optional[str] = None
    catalog: Optional[List[Dict[str, Any]]] = None


def check_auth(authorization: Optional[str]) -> None:
    if not TOKEN:
        raise HTTPException(503, "intent token not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing token")
    if authorization.split(" ", 1)[1].strip() != TOKEN:
        raise HTTPException(401, "bad token")


def detect_language(text: str) -> str:
    if re.search(r"[\u4e00-\u9fff]", text):
        return "zh"
    if re.search(r"[A-Za-z]", text):
        return "en"
    return "other"


def normalize(raw: Dict[str, Any], message: str, locale: Optional[str]) -> Dict[str, Any]:
    intent = str(raw.get("intent") or "search").lower()
    if intent not in {"recommend", "search", "compare", "price", "support", "smalltalk"}:
        intent = "search"
    kws = raw.get("keywords") or []
    if isinstance(kws, str):
        kws = [kws]
    keywords = [str(k).strip().lower() for k in kws if str(k).strip()][:6]
    slug = str(raw.get("categorySlug") or "").strip().lower()
    if slug not in CATEGORIES:
        slug = ""
    try:
        budget = float(raw.get("budgetMaxUsdd") or 0)
    except Exception:
        budget = 0.0
    lang = detect_language(message)
    if lang == "other":
        lang = "zh" if (locale or "zh").startswith("zh") else "en"
    return {
        "intent": intent, "keywords": keywords, "categorySlug": slug,
        "budgetMaxUsdd": max(budget, 0.0), "language": lang,
    }


def _providers() -> List[Dict[str, str]]:
    """主模型 + OMEGA_INTENT_FALLBACKS（JSON 数组），逐个尝试直到有可用响应。"""
    ps: List[Dict[str, str]] = []
    if BASE_URL and API_KEY:
        ps.append({"base": BASE_URL, "key": API_KEY, "model": MODEL, "name": MODEL})
    raw = os.getenv("OMEGA_INTENT_FALLBACKS", "").strip()
    if raw:
        try:
            for p in json.loads(raw):
                if p.get("base") and p.get("key") and p.get("model"):
                    ps.append({"base": p["base"].rstrip("/"), "key": p["key"],
                               "model": p["model"], "name": p["model"]})
        except Exception:
            pass
    return ps


async def call_model(messages: List[Dict[str, str]], max_tokens: int = 400) -> tuple:
    providers = _providers()
    if not providers:
        raise HTTPException(503, "model not configured")
    errors: List[str] = []
    for p in providers:
        try:
            async with httpx.AsyncClient(timeout=25) as client:
                resp = await client.post(
                    f"{p['base']}/chat/completions",
                    headers={"Authorization": f"Bearer {p['key']}", "Content-Type": "application/json"},
                    json={"model": p["model"], "temperature": 0.2, "max_tokens": max_tokens,
                          "response_format": {"type": "json_object"}, "messages": messages},
                )
            if resp.status_code >= 400:
                errors.append(f"{p['name']}:HTTP{resp.status_code}")
                continue
            text = resp.json()["choices"][0]["message"]["content"]
            if text and text.strip():
                return text, p["name"]
            errors.append(f"{p['name']}:empty")
        except Exception as exc:
            errors.append(f"{p['name']}:{type(exc).__name__}")
    raise HTTPException(502, "all providers failed: " + ", ".join(errors))


def parse_json(text: str) -> Dict[str, Any]:
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise HTTPException(502, "model returned non-JSON")
        return json.loads(m.group(0))


@app.get("/health")
async def health() -> Dict[str, Any]:
    return {"ok": True, "model": MODEL, "base": BASE_URL, "token": bool(TOKEN),
            "providers": [p["name"] for p in _providers()]}


@app.post("/api/v1/intent")
async def intent(body: IntentRequest, authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
    check_auth(authorization)
    system = ("You are the intent layer of an e-commerce OS. Classify the shopper message. "
              + INTENT_SCHEMA)
    content, served = await call_model(
        [{"role": "system", "content": system}, {"role": "user", "content": body.message}],
        max_tokens=200,
    )
    raw = parse_json(content)
    out = normalize(raw, body.message, body.locale)
    out["intentSource"] = "omega"
    out["model"] = served
    return out


@app.post("/api/v1/shop-chat")
async def shop_chat(body: ChatRequest, authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
    check_auth(authorization)
    catalog = body.catalog or []
    slim = [
        {"id": c.get("id"), "n": (c.get("name") or "")[:48], "p": c.get("price"),
         "c": c.get("categorySlug")}
        for c in catalog
        if c.get("active", True)
    ][:140]
    system = (
        "You are the shopping assistant of daiizen, a maternal & household goods store. "
        "Speak in the shopper's language (Chinese if they write Chinese). Reply language rule: reply in the SAME language as the shopper's latest message, ignoring the UI locale. English message -> English reply; Chinese message -> Chinese reply; other languages -> same language. Be warm and concise, 1-2 sentences, no ids, no markdown. "
        "Only recommend products from CATALOG by their id; never invent products, prices or stock. "
        "If nothing fits, say so plainly and list the categories that do exist. "
        "If the shopper gives an order number, set intent=support and do not push products. Never print product ids, SKU codes or internal fields in the reply text. "
        'CATALOG: ' + json.dumps(slim, ensure_ascii=False) + ". "
        'Return JSON only: {"reply":"answer text","productIds":["id"],"intent":"recommend|search|compare|price|support|smalltalk",'
        '"keywords":["..."],"categorySlug":"","budgetMaxUsdd":0}. '
        "productIds: at most 4, empty array when nothing matches. "
        "categorySlug must be one of: " + ", ".join(CATEGORIES) + " or empty."
    )
    msgs: List[Dict[str, str]] = [{"role": "system", "content": system}]
    for turn in (body.history or [])[-4:]:
        role = turn.get("role")
        if role in ("user", "assistant") and turn.get("content"):
            msgs.append({"role": role, "content": str(turn["content"])[:300]})
    user_text = body.message if not body.order else f"{body.message} (order {body.order})"
    msgs.append({"role": "user", "content": user_text})

    raw = None
    for attempt in range(2):
        content, served = await call_model(msgs, max_tokens=900)
        try:
            raw = parse_json(content)
            break
        except HTTPException:
            if attempt == 1:
                raise
    ids = [str(x) for x in (raw.get("productIds") or [])][:4]
    valid = {str(c.get("id")) for c in slim}
    ids = [i for i in ids if i in valid]
    out = normalize(raw, body.message, body.locale)
    out["reply"] = str(raw.get("reply") or "").strip()[:600]
    out["productIds"] = ids
    out["intentSource"] = "omega"
    out["model"] = served
    return out

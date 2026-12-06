#!/usr/bin/env python3
"""
ai_calendar_client.py
Opt-in, quota-capped multimodal calendar adapter with exact SHA-256 deduplication
and Weekday Cross-Check validation.

Notes:
- Disabled cleanly by default (when GEMINI_API_KEY is unset), falling back gracefully
  to the zero-cost self-service AI prompt flow.
- Never stores uploaded binaries on disk or in SQLite.
- Never uses fuzzy perceptual image hashing (pHash/dHash), preventing cross-class
  or cross-year false merges.
- Always requires a 5-second human preview confirmation before writing any snapshot.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import urllib.error
import urllib.request
from typing import Any

from calendar_parser import (
    CALENDAR_AI_CONVERSION_PROMPT,
    validate_calendar_json_with_weekday_crosscheck,
)
from db import TimetableDB

MAX_CALENDAR_UPLOAD_BYTES = 2 * 1024 * 1024  # 2 MB
ALLOWED_CALENDAR_MIMES = frozenset(
    {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/webp",
    }
)
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_ENDPOINT_TMPL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def is_builtin_ai_enabled() -> bool:
    """Return True if opt-in GEMINI_API_KEY is configured."""
    return bool(os.getenv("GEMINI_API_KEY", "").strip())


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if raw.isdigit():
        return max(1, int(raw))
    return default


def _call_gemini_multimodal(
    api_key: str,
    model: str,
    file_bytes: bytes,
    mime_type: str,
    prompt: str,
    *,
    timeout: int = 30,
) -> str:
    """Invoke Gemini generateContent with x-goog-api-key header (never key in URL query)."""
    url = GEMINI_ENDPOINT_TMPL.format(model=model)
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": mime_type,
                            "data": base64.b64encode(file_bytes).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_resp = json.loads(resp.read().decode("utf-8"))

    candidates = raw_resp.get("candidates") or []
    if not candidates:
        raise RuntimeError("AI 未回傳任何候選內容。")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    texts = [str(p.get("text", "")) for p in parts if p.get("text")]
    if not texts:
        raise RuntimeError("AI 回傳格式未包含 JSON 文字。")
    return "\n".join(texts)


def parse_calendar_file_with_capped_ai(
    db: TimetableDB,
    user_id: str | int,
    file_bytes: bytes,
    *,
    mime_type: str,
    source_url: str = "",
    academic_year: str = "",
) -> dict[str, Any]:
    """
    Parse a school calendar PDF/image using exact-match cache lookup first, then
    quota-capped opt-in Gemini API + Weekday Cross-Check validation.
    Never saves to calendar_snapshots without subsequent human confirmation.
    """
    if not file_bytes:
        return {"ok": False, "fallback_to_prompt": False, "ai_called": False, "error": "上傳的校曆檔案是空的。"}
    if len(file_bytes) > MAX_CALENDAR_UPLOAD_BYTES:
        return {
            "ok": False,
            "fallback_to_prompt": False,
            "ai_called": False,
            "error": "校曆檔案過大（上限 2 MB，請只上傳單頁校曆或清晰截圖）。",
        }
    clean_mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if clean_mime not in ALLOWED_CALENDAR_MIMES:
        return {
            "ok": False,
            "fallback_to_prompt": False,
            "ai_called": False,
            "error": f"不支援的檔案格式 `{clean_mime or '未知'}`（僅支援 PDF、PNG、JPG、WEBP）。",
        }

    # Exact SHA-256 cache check BEFORE touching AI quota or API (NO fuzzy pHash!)
    sha256 = hashlib.sha256(file_bytes).hexdigest()
    cached_snap = db.find_snapshot_by_exact_source(
        source_url=source_url,
        source_sha256=sha256,
        academic_year=academic_year,
    )
    if cached_snap is not None:
        return {
            "ok": True,
            "cached_snapshot": cached_snap,
            "needs_confirmation": False,
            "ai_called": False,
            "fallback_to_prompt": False,
        }

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return {
            "ok": False,
            "fallback_to_prompt": True,
            "ai_called": False,
            "error": (
                "本實例未啟用內建 AI 通道（預設零伺服器 AI 費用），"
                "請直接複製下方「校曆轉 JSON Prompt」貼給任意免費 AI，再貼回 JSON 建立本校快照！"
            ),
        }

    daily_limit = _env_int("AI_DAILY_GLOBAL_LIMIT", 20)
    weekly_limit = _env_int("AI_USER_WEEKLY_LIMIT", 2)
    allowed, reason = db.check_ai_quota(
        user_id,
        daily_global_limit=daily_limit,
        weekly_user_limit=weekly_limit,
    )
    if not allowed:
        return {
            "ok": False,
            "fallback_to_prompt": True,
            "ai_called": False,
            "error": reason,
        }

    model = (os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    try:
        raw_ai_json = _call_gemini_multimodal(
            api_key,
            model,
            file_bytes,
            clean_mime,
            CALENDAR_AI_CONVERSION_PROMPT,
        )
    except urllib.error.HTTPError as err:
        return {
            "ok": False,
            "fallback_to_prompt": True,
            "ai_called": False,
            "error": f"內建 AI 服務暫時限流或不可用（HTTP {err.code}），已為你切換為自助複製 Prompt 模式。",
        }
    except Exception as err:
        return {
            "ok": False,
            "fallback_to_prompt": True,
            "ai_called": False,
            "error": f"內建 AI 呼叫失敗（{type(err).__name__}），請改用自助複製 Prompt 模式匯入。",
        }

    # Record quota usage once API call completed
    db.record_ai_usage(user_id, kind="calendar", source_sha256=sha256)

    validated = validate_calendar_json_with_weekday_crosscheck(
        raw_ai_json,
        default_source_url=source_url,
    )
    if not validated["ok"]:
        return {
            "ok": False,
            "fallback_to_prompt": True,
            "ai_called": True,
            "error": validated["error"],
        }

    draft = validated["draft"]
    draft["source_sha256"] = sha256
    return {
        "ok": True,
        "cached_snapshot": None,
        "needs_confirmation": True,
        "ai_called": True,
        "fallback_to_prompt": False,
        "draft": draft,
        "warnings": validated["warnings"],
        "checked_weekdays": validated["checked_weekdays"],
    }

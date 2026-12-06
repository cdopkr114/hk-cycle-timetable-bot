#!/usr/bin/env python3
"""
ai_calendar_client.py
Opt-in, quota-capped calendar AI adapter supporting:
- Primary: Google Gemini multimodal API (handles PDF + PNG/JPEG/WEBP directly)
- Secondary fallback: DeepSeek API (extracts text/tables locally from text-based PDFs)
- Exact SHA-256 deduplication (NO fuzzy pHash/dHash) + Weekday Cross-Check validation

Notes:
- Disabled cleanly by default (when neither GEMINI_API_KEY nor DEEPSEEK_API_KEY is set),
  falling back gracefully to the zero-cost self-service AI prompt flow.
- Never stores uploaded binaries on disk or in SQLite.
- Always requires a 5-second human preview confirmation before writing any snapshot.
"""

from __future__ import annotations

import base64
import gc
import hashlib
import io
import json
import os
import re
import urllib.error
import urllib.parse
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

DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEFAULT_DEEPSEEK_MODEL = "deepseek-chat"
MAX_DEEPSEEK_PDF_PAGES = 5
MAX_DEEPSEEK_TEXT_CHARS = 24000


def get_configured_ai_providers() -> list[str]:
    """Return configured AI providers in strict priority order: ['gemini', 'deepseek']."""
    providers: list[str] = []
    if os.getenv("GEMINI_API_KEY", "").strip():
        providers.append("gemini")
    if os.getenv("DEEPSEEK_API_KEY", "").strip():
        providers.append("deepseek")
    return providers


def is_builtin_ai_enabled() -> bool:
    """Return True if at least one opt-in provider (GEMINI_API_KEY or DEEPSEEK_API_KEY) is set."""
    return bool(get_configured_ai_providers())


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
        raise RuntimeError("Gemini 未回傳任何候選內容。")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    texts = [str(p.get("text", "")) for p in parts if p.get("text")]
    if not texts:
        raise RuntimeError("Gemini 回傳格式未包含 JSON 文字。")
    return "\n".join(texts)


def _extract_pdf_text_for_llm(
    file_bytes: bytes,
    *,
    max_pages: int = MAX_DEEPSEEK_PDF_PAGES,
) -> str:
    """Extract readable text & table rows from a text-based PDF for DeepSeek fallback."""
    try:
        import pdfplumber
    except ImportError:
        return ""

    chunks: list[str] = []
    try:
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            for idx, page in enumerate(pdf.pages[:max_pages], start=1):
                txt = (page.extract_text() or "").strip()
                if txt:
                    chunks.append(f"--- Page {idx} Text ---\n{txt}")
                tables = page.extract_tables() or []
                for t_idx, tbl in enumerate(tables, start=1):
                    rows_txt = [
                        " | ".join(re.sub(r"\s+", " ", (c or "")).strip() for c in row)
                        for row in tbl
                        if any((c or "").strip() for c in row)
                    ]
                    if rows_txt:
                        chunks.append(f"--- Page {idx} Table {t_idx} ---\n" + "\n".join(rows_txt))
                if hasattr(page, "flush_cache"):
                    page.flush_cache()
    except Exception:
        return ""
    finally:
        gc.collect()

    joined = "\n\n".join(chunks).strip()
    return joined[:MAX_DEEPSEEK_TEXT_CHARS]


def _call_deepseek_chat(
    api_key: str,
    base_url: str,
    model: str,
    system_prompt: str,
    calendar_text: str,
    *,
    timeout: int = 35,
) -> str:
    """Invoke DeepSeek OpenAI-compatible chat completions API over HTTPS."""
    clean_base = (base_url or DEFAULT_DEEPSEEK_BASE_URL).strip().rstrip("/")
    endpoint = f"{clean_base}/chat/completions"
    if urllib.parse.urlsplit(endpoint).scheme.lower() != "https":
        raise ValueError("DEEPSEEK_BASE_URL 必須為 https:// 網址。")

    payload = {
        "model": (model or DEFAULT_DEEPSEEK_MODEL).strip() or DEFAULT_DEEPSEEK_MODEL,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": "以下是從香港中學校曆 PDF 提取的文字與表格內容，請轉換為嚴格 JSON：\n\n" + calendar_text,
            },
        ],
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_resp = json.loads(resp.read().decode("utf-8"))

    choices = raw_resp.get("choices") or []
    if not choices:
        raise RuntimeError("DeepSeek 未回傳任何候選內容。")
    content = str(((choices[0].get("message") or {}).get("content")) or "").strip()
    if not content:
        raise RuntimeError("DeepSeek 回傳格式未包含 JSON 文字。")
    return content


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
    Parse a school calendar PDF/image using:
    1) Exact-match cache lookup (normalized source_url or exact SHA-256, NO pHash)
    2) Primary: Gemini multimodal API (if GEMINI_API_KEY set)
    3) Secondary fallback: DeepSeek text API on text-based PDFs (if DEEPSEEK_API_KEY set)
    4) Weekday Cross-Check anti-hallucination validation + 5s human confirmation gate
    """
    if not file_bytes:
        return {"ok": False, "fallback_to_prompt": False, "ai_called": False, "ai_provider": "", "error": "上傳的校曆檔案是空的。"}
    if len(file_bytes) > MAX_CALENDAR_UPLOAD_BYTES:
        return {
            "ok": False,
            "fallback_to_prompt": False,
            "ai_called": False,
            "ai_provider": "",
            "error": "校曆檔案過大（上限 2 MB，請只上傳單頁校曆或清晰截圖）。",
        }
    clean_mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if clean_mime not in ALLOWED_CALENDAR_MIMES:
        return {
            "ok": False,
            "fallback_to_prompt": False,
            "ai_called": False,
            "ai_provider": "",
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
            "ai_provider": "cache",
            "fallback_to_prompt": False,
        }

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    deepseek_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if not gemini_key and not deepseek_key:
        return {
            "ok": False,
            "fallback_to_prompt": True,
            "ai_called": False,
            "ai_provider": "",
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
            "ai_provider": "",
            "error": reason,
        }

    errors: list[str] = []
    any_upstream_responded = False

    # 1. Primary provider: Gemini (supports both PDF and screenshots natively)
    if gemini_key:
        gem_model = (os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
        try:
            raw_gem_json = _call_gemini_multimodal(
                gemini_key,
                gem_model,
                file_bytes,
                clean_mime,
                CALENDAR_AI_CONVERSION_PROMPT,
            )
            any_upstream_responded = True
            validated = validate_calendar_json_with_weekday_crosscheck(
                raw_gem_json,
                default_source_url=source_url,
            )
            if validated["ok"]:
                db.record_ai_usage(user_id, kind="calendar:gemini", source_sha256=sha256)
                draft = validated["draft"]
                draft["source_sha256"] = sha256
                return {
                    "ok": True,
                    "cached_snapshot": None,
                    "needs_confirmation": True,
                    "ai_called": True,
                    "ai_provider": "gemini",
                    "fallback_to_prompt": False,
                    "draft": draft,
                    "warnings": validated["warnings"],
                    "checked_weekdays": validated["checked_weekdays"],
                }
            errors.append(f"Gemini 校驗未通過：{validated['error']}")
        except urllib.error.HTTPError as err:
            errors.append(f"Gemini 服務暫時限流或不可用（HTTP {err.code}）")
        except Exception as err:
            errors.append(f"Gemini 呼叫失敗（{type(err).__name__}）")

    # 2. Secondary fallback: DeepSeek API (extracts PDF text/tables cleanly)
    if deepseek_key:
        if clean_mime != "application/pdf":
            errors.append("DeepSeek 文字通道僅支援文字型 PDF，圖片校曆需由 Gemini 視覺通道或自助 Prompt 處理。")
        else:
            extracted_txt = _extract_pdf_text_for_llm(file_bytes)
            if len(extracted_txt.strip()) < 40:
                errors.append("此 PDF 為掃描圖片（無法提取可讀文字），DeepSeek 備援通道無法直接讀取，請由 Gemini 視覺通道或免費自助 Prompt 處理。")
            else:
                ds_base = os.getenv("DEEPSEEK_BASE_URL", DEFAULT_DEEPSEEK_BASE_URL)
                ds_model = os.getenv("DEEPSEEK_MODEL", DEFAULT_DEEPSEEK_MODEL)
                try:
                    raw_ds_json = _call_deepseek_chat(
                        deepseek_key,
                        ds_base,
                        ds_model,
                        CALENDAR_AI_CONVERSION_PROMPT,
                        extracted_txt,
                    )
                    any_upstream_responded = True
                    validated = validate_calendar_json_with_weekday_crosscheck(
                        raw_ds_json,
                        default_source_url=source_url,
                    )
                    if validated["ok"]:
                        db.record_ai_usage(user_id, kind="calendar:deepseek", source_sha256=sha256)
                        draft = validated["draft"]
                        draft["source_sha256"] = sha256
                        return {
                            "ok": True,
                            "cached_snapshot": None,
                            "needs_confirmation": True,
                            "ai_called": True,
                            "ai_provider": "deepseek",
                            "fallback_to_prompt": False,
                            "draft": draft,
                            "warnings": validated["warnings"],
                            "checked_weekdays": validated["checked_weekdays"],
                        }
                    errors.append(f"DeepSeek 校驗未通過：{validated['error']}")
                except urllib.error.HTTPError as err:
                    errors.append(f"DeepSeek 服務暫時限流或不可用（HTTP {err.code}）")
                except Exception as err:
                    errors.append(f"DeepSeek 呼叫失敗（{type(err).__name__}）")

    if any_upstream_responded:
        db.record_ai_usage(user_id, kind="calendar:failed", source_sha256=sha256)

    return {
        "ok": False,
        "fallback_to_prompt": True,
        "ai_called": any_upstream_responded,
        "ai_provider": "",
        "error": "\n".join(errors) if errors else "內建 AI 解析失敗，請改用自助複製 Prompt 模式匯入。",
    }

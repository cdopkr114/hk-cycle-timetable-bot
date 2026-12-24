"""Strict, shared decoder for student uploads and portable class packs."""

from __future__ import annotations

import json
import math
from typing import Any


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON 物件內有重複鍵名，請合併重複的欄位。")
        result[key] = value
    return result


def _check_value(value: Any, depth: int = 0) -> None:
    if depth > 64:
        raise ValueError("JSON 巢狀層數過多。")
    if isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _check_value(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_value(item, depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("JSON 包含無效數字。")


def load_import_json(raw: str) -> Any:
    """Reject ambiguous data and invalid text before it reaches SQLite or Discord."""
    try:
        data = json.loads(raw, object_pairs_hook=_unique_pairs)
        _check_value(data)
        return data
    except json.JSONDecodeError:
        raise
    except (UnicodeError, RecursionError, OverflowError) as err:
        raise ValueError("JSON 編碼無效或巢狀層數過多。") from err
    except ValueError as err:
        if str(err).startswith("JSON "):
            raise
        raise ValueError("JSON 包含過長或無效的數字。") from err

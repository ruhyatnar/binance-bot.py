"""Compact JSON serialization and strict deserialization using the standard library."""

from __future__ import annotations

from decimal import Decimal
import json as _stdlib_json
import math
from typing import Any

USING_ORJSON = False


def _default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Type is not JSON serializable: {type(obj).__name__}")


def _parse_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"JSON number is outside the finite range: {value}")
    return parsed


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _sanitize_non_finite(value: Any, ancestors: set[int] | None = None) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if not isinstance(value, (dict, list, tuple)):
        return value
    if ancestors is None:
        ancestors = set()
    identity = id(value)
    if identity in ancestors:
        raise ValueError("Circular reference detected")
    ancestors.add(identity)
    try:
        sanitized = None
        if isinstance(value, dict):
            for key, item in value.items():
                clean_item = _sanitize_non_finite(item, ancestors)
                if sanitized is None and clean_item is not item:
                    sanitized = dict(value)
                if sanitized is not None:
                    sanitized[key] = clean_item
            return sanitized if sanitized is not None else value

        for index, item in enumerate(value):
            clean_item = _sanitize_non_finite(item, ancestors)
            if sanitized is None and clean_item is not item:
                sanitized = list(value)
            if sanitized is not None:
                sanitized[index] = clean_item
        return sanitized if sanitized is not None else value
    finally:
        ancestors.remove(identity)


def dumps_bytes(obj: Any) -> bytes:
    """Serialize object to compact UTF-8 JSON bytes."""
    return dumps_str(obj).encode("utf-8")


def dumps_str(obj: Any) -> str:
    """Serialize object to compact JSON string."""
    return _stdlib_json.dumps(
        _sanitize_non_finite(obj),
        default=_default,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def loads(data: bytes | bytearray | memoryview | str) -> Any:
    """Deserialize JSON with the standard library's non-colliding key handling."""
    if isinstance(data, memoryview):
        data = data.tobytes()
    return _stdlib_json.loads(
        data,
        parse_float=_parse_float,
        parse_constant=_reject_constant,
    )

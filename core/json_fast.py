"""Fast JSON serialization/deserialization powered by orjson with stdlib fallback."""

from __future__ import annotations

from decimal import Decimal
import json as _stdlib_json
from typing import Any

try:
    import orjson as _orjson

    USING_ORJSON = True
except ImportError:  # pragma: no cover - fallback when orjson is unavailable
    _orjson = None
    USING_ORJSON = False


def _default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Type is not JSON serializable: {type(obj).__name__}")


def dumps_bytes(obj: Any) -> bytes:
    """Serialize object to compact UTF-8 JSON bytes."""
    if _orjson is not None:
        return _orjson.dumps(obj, default=_default, option=_orjson.OPT_NON_STR_KEYS)
    return _stdlib_json.dumps(
        obj,
        default=_default,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def dumps_str(obj: Any) -> str:
    """Serialize object to compact JSON string."""
    if _orjson is not None:
        return _orjson.dumps(obj, default=_default, option=_orjson.OPT_NON_STR_KEYS).decode("utf-8")
    return _stdlib_json.dumps(
        obj,
        default=_default,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def loads(data: bytes | bytearray | memoryview | str) -> Any:
    """Deserialize JSON bytes or string into Python objects."""
    if _orjson is not None:
        return _orjson.loads(data)
    if isinstance(data, (bytes, bytearray, memoryview)):
        data = bytes(data).decode("utf-8")
    return _stdlib_json.loads(data)

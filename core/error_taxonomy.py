"""Error phase taxonomy for Binance order execution and failover."""

from dataclasses import dataclass
import re
from typing import Any, Literal, Optional

ErrorPhase = Literal["pre_call", "rejected", "ambiguous", "accepted"]

_CODE_RE = re.compile(r"code[=:\s]+(-?\d+)")
_NEG_CODE_RE = re.compile(r"(?:^|[\(\s,:=])(-\d{4})(?=$|[,:\s\)\'])")

_ACCEPTED_CODES = {-2026}
_AMBIGUOUS_CODES = {-1001, -1006, -1007}


@dataclass(frozen=True)
class ClassifiedError:
    """Structured classification of a Binance or transport exception."""

    code: Optional[int]
    phase: ErrorPhase
    retryable: bool
    reason: str


def _as_int_code(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _extract_error_code(exc: Exception) -> Optional[int]:
    code = _as_int_code(getattr(exc, "code", None))
    if code is not None:
        return code

    # binance_common errors (e.g. BadRequestError, TooManyRequestsError) place Binance negative codes in .status_code / args[0].
    status_code = _as_int_code(getattr(exc, "status_code", None))
    if status_code is not None and status_code < 0:
        return status_code

    args = getattr(exc, "args", ())
    if isinstance(args, tuple) and args:
        arg0 = _as_int_code(args[0])
        if arg0 is not None and arg0 < 0:
            return arg0

    msg = str(exc)
    for pattern in (_CODE_RE, _NEG_CODE_RE):
        match = pattern.search(msg)
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                return None
    return None


def classify_binance_error(exc: Exception) -> ClassifiedError:
    """Classify an exception into pre_call, rejected, ambiguous, or accepted."""
    code = _extract_error_code(exc)
    reason = str(exc) or exc.__class__.__name__

    if code in _ACCEPTED_CODES:
        return ClassifiedError(code=code, phase="accepted", retryable=False, reason=reason)

    if isinstance(exc, (TimeoutError, ConnectionError, OSError)) or code in _AMBIGUOUS_CODES:
        return ClassifiedError(code=code, phase="ambiguous", retryable=False, reason=reason)

    if isinstance(exc, (ValueError, TypeError, KeyError)) and code is None:
        return ClassifiedError(code=None, phase="pre_call", retryable=False, reason=reason)

    if code is not None and code < 0:
        return ClassifiedError(code=code, phase="rejected", retryable=False, reason=reason)

    return ClassifiedError(code=code, phase="ambiguous", retryable=False, reason=reason)

"""Turning whatever an application logs into plain JSON, at the moment it is
logged: an object mutated after ``log()`` must not change the record, and a
cycle, a ``datetime`` or an object whose ``__repr__`` raises must never raise
inside a logger.
"""

from __future__ import annotations

import datetime as _dt
import enum
import math
import traceback
from types import TracebackType
from typing import Any, Dict, Mapping, Optional, Set, Tuple, Type

MAX_DEPTH = 5
MAX_KEYS = 50
MAX_ITEMS = 50
MAX_STRING = 8192
# A stack trace is not an attribute, so it is not cut at 8192, but a chain of
# deep recursions must not push a batch past the API's 1 MB body limit.
MAX_STACKTRACE = 65536
# JSON numbers are read as doubles by the API: an int past 2**53 loses digits,
# so it travels as a string, as the JS SDK sends a BigInt.
MAX_SAFE_INTEGER = 2**53 - 1

ExceptionInfo = Dict[str, str]


def _cut(text: str, limit: int = MAX_STRING) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def safe_str(value: Any) -> str:
    """``str(value)``, or a placeholder when ``__str__`` itself raises."""
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:
        try:
            return f"[{type(value).__name__}]"
        except Exception:
            return "[Unprintable]"


def exception_summary(exc: BaseException) -> str:
    text = safe_str(exc)
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


def normalize(value: Any, depth: int = 0, seen: Optional[Set[int]] = None) -> Any:
    """``value`` as JSON-ready data, within the caps of proto/sdk.md. Never raises."""
    try:
        return _normalize(value, depth, seen if seen is not None else set())
    except Exception:
        return "[Unserializable]"


def _normalize(value: Any, depth: int, seen: Set[int]) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _cut(value)
    if isinstance(value, int) and not isinstance(value, enum.Enum):
        return value if -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER else str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, enum.Enum):
        return _normalize(value.value, depth, seen)
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, _dt.timedelta):
        return value.total_seconds()
    if isinstance(value, BaseException):
        return _cut(exception_summary(value))
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value[: MAX_STRING + 1])
        return _cut(raw.decode("utf-8", "replace"))
    if callable(value) and not isinstance(value, (Mapping, list, tuple, set, frozenset)):
        name = getattr(value, "__qualname__", None) or getattr(value, "__name__", None) or "anonymous"
        return f"[Function {name}]"

    if isinstance(value, (Mapping, list, tuple, set, frozenset)):
        marker = id(value)
        if marker in seen:
            return "[Circular]"
        if depth >= MAX_DEPTH:
            return "[Object]" if isinstance(value, Mapping) else "[Array]"
        seen.add(marker)
        try:
            if isinstance(value, Mapping):
                output: Dict[str, Any] = {}
                for count, (key, item) in enumerate(value.items()):
                    if count >= MAX_KEYS:
                        break
                    output[_cut(safe_str(key), 256)] = normalize(item, depth + 1, seen)
                return output
            items = []
            for count, item in enumerate(value):
                if count >= MAX_ITEMS:
                    break
                items.append(normalize(item, depth + 1, seen))
            return items
        finally:
            seen.discard(marker)

    # Anything else (Decimal, UUID, Path, a model instance): its own string.
    return _cut(safe_str(value))


def format_stacktrace(exc_type: Optional[Type[BaseException]], exc: BaseException, tb: Optional[TracebackType]) -> str:
    """Python's own rendering of the trace. It already carries chained causes
    ("The above exception was the direct cause of …"), cause first."""
    try:
        text = "".join(traceback.format_exception(exc_type or type(exc), exc, tb)).rstrip()
    except Exception:
        text = exception_summary(exc)
    if len(text) > MAX_STACKTRACE:
        # Keep the end: the last frames and the final exception line are what
        # tell one error from another.
        text = "…" + text[-MAX_STACKTRACE:]
    return text


def describe_exception(exc: Any, tb: Optional[TracebackType] = None) -> ExceptionInfo:
    """``{type, message, stacktrace}`` for an exception, or for anything else
    passed where one was expected (a string, a dict)."""
    if isinstance(exc, BaseException):
        trace = tb if tb is not None else exc.__traceback__
        info: ExceptionInfo = {"type": type(exc).__name__, "message": _cut(safe_str(exc), MAX_STRING * 4)}
        stacktrace = format_stacktrace(type(exc), exc, trace)
        if stacktrace:
            info["stacktrace"] = stacktrace
        return info
    if isinstance(exc, str):
        return {"type": "Error", "message": _cut(exc, MAX_STRING * 4)}
    try:
        import json

        message = json.dumps(normalize(exc), ensure_ascii=False, default=str)
    except Exception:
        message = safe_str(exc)
    return {"type": "Error", "message": _cut(message, MAX_STRING * 4)}


def prepare_attributes(attributes: Optional[Mapping[str, Any]]) -> Tuple[Dict[str, Any], Optional[ExceptionInfo], Optional[BaseException]]:
    """Attributes as JSON, with the first exception among them lifted out as the
    record's exception: ``log.error("payment failed", {"err": err})`` is the
    common shape. Also returns that exception object, so it is reported once."""
    if not attributes:
        return {}, None, None
    found: Optional[BaseException] = None
    raw: Dict[str, Any] = {}
    try:
        items = list(attributes.items())
    except Exception:
        return {}, None, None
    for key, value in items:
        if found is None and isinstance(value, BaseException):
            found = value
        raw[safe_str(key)] = value
    normalized = normalize(raw)
    output = normalized if isinstance(normalized, dict) else {}
    return output, (describe_exception(found) if found is not None else None), found

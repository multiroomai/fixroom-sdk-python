"""fixroom: send a Python app's logs and errors to a Fixroom project.

::

    import fixroom

    fixroom.init(key="fxk_…", host="https://fixroom.example.com", service="billing")
    fixroom.info("order placed", order_id=42)
    try:
        charge()
    except Exception:
        fixroom.capture_exception(attributes={"order.id": 42})

Records go as plain JSON to ``/api/sdk/v1/logs``, batched by one background
thread and retried with backoff while Fixroom is unreachable. Uncaught
exceptions are reported by default. Standard library only; the integrations
(``fixroom.logging``, ``fixroom.asgi``, ``fixroom.wsgi``, ``fixroom.flask``,
``fixroom.django``) import their framework only when used.
"""

from __future__ import annotations

import functools
import inspect
import os
import threading
from typing import Any, Callable, Dict, Mapping, Optional, TypeVar, Union, cast

from . import _state
from ._client import (
    LEVELS,
    SDK_NAME,
    SDK_VERSION,
    BeforeSend,
    ClientStats,
    FeedbackResult,
    FixroomClient,
    Logger,
)
from ._context import with_context
from ._state import get_client
from ._version import __version__

__all__ = [
    "LEVELS",
    "SDK_NAME",
    "SDK_VERSION",
    "ClientStats",
    "FeedbackResult",
    "FixroomClient",
    "Logger",
    "__version__",
    "capture_exception",
    "child",
    "close",
    "debug",
    "error",
    "fatal",
    "feedback",
    "flush",
    "get_client",
    "info",
    "init",
    "log",
    "set_attributes",
    "set_user",
    "shutdown",
    "trace",
    "warn",
    "warning",
    "with_context",
    "with_flush",
]

_lock = threading.Lock()
# What the shortcuts were told before (or across) init(), e.g. a user
# restored from a session before the SDK started.
_saved_user: Optional[Dict[str, Any]] = None
_saved_attributes: Dict[str, Any] = {}

# The shortcuts log through a logger that looks the client up each time, so
# before init() they do nothing and a library can log without knowing whether
# the app set Fixroom up.
_root = Logger(get_client, {})


def init(
    key: Optional[str] = None,
    host: Optional[str] = None,
    *,
    service: Optional[str] = None,
    environment: Optional[str] = None,
    release: Optional[str] = None,
    resource: Optional[Mapping[str, Any]] = None,
    attributes: Optional[Mapping[str, Any]] = None,
    min_level: str = "debug",
    capture_errors: bool = True,
    flush_interval: float = 2.0,
    max_batch_size: int = 50,
    max_queue_size: int = 1000,
    dedupe: Union[bool, float] = True,
    before_send: Optional[BeforeSend] = None,
    enabled: bool = True,
    debug: bool = False,
) -> FixroomClient:
    """Starts the SDK and makes it the one the ``fixroom.*`` shortcuts use.

    ``key``, ``host``, ``service``, ``environment`` and ``release`` fall back to
    ``FIXROOM_KEY``, ``FIXROOM_HOST``, ``FIXROOM_SERVICE``,
    ``FIXROOM_ENVIRONMENT`` and ``FIXROOM_RELEASE``. Without a key and a host
    the client is a no-op (with one warning). Calling it again replaces the
    previous client, which sends what it holds and stops.
    """
    env = os.environ
    client = FixroomClient(
        key or env.get("FIXROOM_KEY"),
        host or env.get("FIXROOM_HOST"),
        service=service or env.get("FIXROOM_SERVICE") or None,
        environment=environment or env.get("FIXROOM_ENVIRONMENT") or None,
        release=release or env.get("FIXROOM_RELEASE") or None,
        resource=resource,
        attributes=attributes,
        min_level=min_level,
        capture_errors=capture_errors,
        flush_interval=flush_interval,
        max_batch_size=max_batch_size,
        max_queue_size=max_queue_size,
        dedupe=dedupe,
        before_send=before_send,
        enabled=enabled,
        debug=debug,
    )
    with _lock:
        previous, _state.current = _state.current, client
        user, attributes_saved = _saved_user, dict(_saved_attributes)
    if user:
        client.set_user(user)
    if attributes_saved:
        client.set_attributes(attributes_saved)
    if previous is not None and previous is not client:
        previous.shutdown(2.0)
    return client


def trace(message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
    _root.log("trace", message, attributes, **fields)


def debug(message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
    _root.log("debug", message, attributes, **fields)


def info(message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
    _root.log("info", message, attributes, **fields)


def warn(message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
    _root.log("warn", message, attributes, **fields)


warning = warn


def error(message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
    _root.log("error", message, attributes, **fields)


def fatal(message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
    _root.log("fatal", message, attributes, **fields)


def log(level: str, message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
    """A record at ``level`` (``trace`` … ``fatal``, or ``warning``/``critical``)."""
    _root.log(level, message, attributes, **fields)


def capture_exception(exc: Any = None, attributes: Optional[Mapping[str, Any]] = None, level: str = "error", **fields: Any) -> None:
    """An exception with its traceback; with no argument, the one being handled.
    The same exception object is reported once, however many layers catch it."""
    _root.capture_exception(exc, attributes, level, **fields)


def child(attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> Logger:
    """A logger bound to attributes. It finds the client when it logs, so one
    made at the top of a module, before ``init()`` ran, still logs afterwards."""
    return _root.child(attributes, **fields)


def set_user(user: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
    """Who is using the app, on every record from now on; ``None`` (or no
    argument) after sign-out. ``set_user(id=user.id, email=user.email)``."""
    global _saved_user
    data = {**(user or {}), **fields} if (user or fields) else None
    with _lock:
        _saved_user = data
        client = _state.current
    if client is not None:
        client.set_user(data)


def set_attributes(attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
    """Attributes on every record from now on; a ``None`` value removes one."""
    global _saved_attributes
    added = {**(attributes or {}), **fields}
    with _lock:
        _saved_attributes = {key: value for key, value in {**_saved_attributes, **added}.items() if value is not None}
        client = _state.current
    if client is not None:
        client.set_attributes(added)


def feedback(message: str, subject: Optional[str] = None, email: Optional[str] = None, name: Optional[str] = None) -> FeedbackResult:
    """Sends what a user wrote as a ticket, after what is queued. Never raises;
    before ``init()`` it answers ``FeedbackResult(ok=False)``."""
    client = _state.current
    if client is None:
        return FeedbackResult(False, error="Call fixroom.init() first.")
    return client.feedback(message, subject=subject, email=email, name=name)


def flush(timeout: Optional[float] = 5.0) -> bool:
    """Sends what is queued, waiting at most ``timeout`` seconds. True when nothing is left."""
    client = _state.current
    return client.flush(timeout) if client is not None else True


def shutdown(timeout: Optional[float] = 5.0) -> bool:
    """Sends what is pending, then stops the client; later records are ignored."""
    client = _state.current
    return client.shutdown(timeout) if client is not None else True


close = shutdown

F = TypeVar("F", bound=Callable[..., Any])


def with_flush(handler: F) -> F:
    """Wraps a serverless handler (AWS Lambda, Google Cloud Functions, Azure
    Functions) so what it logged is sent before it returns: such a runtime
    freezes once the response is out, before the sending thread's next batch.
    An exception the handler raises is reported, then raised on. Works on
    plain and ``async`` functions."""
    if inspect.iscoroutinefunction(handler):

        @functools.wraps(handler)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await handler(*args, **kwargs)
            except Exception as exc:
                _root.capture_exception(exc, {"error.source": "handler"})
                raise
            finally:
                flush(5.0)

        return cast(F, async_wrapper)

    @functools.wraps(handler)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return handler(*args, **kwargs)
        except Exception as exc:
            _root.capture_exception(exc, {"error.source": "handler"})
            raise
        finally:
            flush(5.0)

    return cast(F, wrapper)

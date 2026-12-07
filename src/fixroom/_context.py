"""Per-request attributes. A ``ContextVar`` follows the code through threads
started with ``contextvars.copy_context()`` and through ``await``, so every
record logged while a request is handled carries its ``request.id``, however
deep the call."""

from __future__ import annotations

import contextlib
import re
import uuid
from contextvars import ContextVar
from typing import Any, Dict, Iterator, Mapping, Optional

from ._serialize import normalize

_current: ContextVar[Optional[Dict[str, Any]]] = ContextVar("fixroom_context", default=None)

_REQUEST_ID = re.compile(r"^[\w.:-]{1,128}$", re.ASCII)


def current_context() -> Optional[Dict[str, Any]]:
    """The attributes of the context this code runs in, already normalized."""
    try:
        return _current.get()
    except Exception:
        return None


def push_context(attributes: Mapping[str, Any]) -> Any:
    """Adds attributes to the current context; returns the token for ``pop_context``."""
    merged = dict(_current.get() or {})
    normalized = normalize(dict(attributes))
    if isinstance(normalized, dict):
        merged.update(normalized)
    return _current.set(merged)


def pop_context(token: Any) -> None:
    try:
        _current.reset(token)
    except (ValueError, RuntimeError):
        # Reset from another context (a framework that ran the teardown
        # elsewhere): that context ends with its request anyway.
        pass


@contextlib.contextmanager
def with_context(attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> Iterator[None]:
    """Every record logged inside the block carries these attributes, added to
    any context it is already in::

        with fixroom.with_context({"job.id": job.id}):
            run(job)
    """
    token = push_context({**(attributes or {}), **fields})
    try:
        yield
    finally:
        pop_context(token)


def request_id(incoming: Any) -> str:
    """A request id from an incoming header when it is a sensible one, otherwise a new one."""
    if isinstance(incoming, bytes):
        incoming = incoming.decode("latin-1", "replace")
    if isinstance(incoming, str) and _REQUEST_ID.match(incoming):
        return incoming
    return str(uuid.uuid4())


def path_of(url: Optional[str]) -> str:
    """The path of a URL without its query string, which may carry tokens or personal data."""
    if not url:
        return "/"
    for mark in ("?", "#"):
        index = url.find(mark)
        if index != -1:
            url = url[:index]
    return url or "/"

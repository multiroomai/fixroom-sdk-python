"""fixroom.django: request logs and error reports for Django (sync and async).

In ``settings.py``::

    FIXROOM = {
        "key": os.environ["FIXROOM_KEY"],
        "host": "https://fixroom.example.com",
        "service": "web",
        "ignore": lambda method, path: path == "/health/",   # optional
    }

    MIDDLEWARE = [
        "fixroom.django.FixroomMiddleware",   # first, so it sees every request
        # …
    ]

The middleware calls ``fixroom.init(**FIXROOM)`` the first time Django loads
it, unless the app already called ``fixroom.init()``. Without a ``FIXROOM``
setting it reads ``FIXROOM_KEY``, ``FIXROOM_HOST`` and the other ``FIXROOM_*``
variables. The middleware's own options (``ignore``, ``log_requests``,
``request_id_header``, ``set_response_header``) may sit in the same dict.

Each request gets a ``request.id`` (the caller's ``X-Request-ID`` when it is a
sensible one, and answered in the same header), carried by every record
logged while it is handled, and one ``http.request`` record with the URL
pattern (``/orders/<int:id>/``). Exceptions that become a 500 are reported
through ``process_exception`` and Django's ``got_request_exception`` signal
(which also catches other middleware's); ``Http404``, ``PermissionDenied``
and the other exceptions Django answers with a 4xx are not.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, Type

from ._context import path_of, pop_context, push_context, request_id
from ._http import DEFAULT_REQUEST_ID_HEADER, IgnoreFn, capture_request_error, client_for, log_request, request_attributes, should_ignore
from ._state import get_client

if TYPE_CHECKING:
    from ._client import FixroomClient

__all__ = ["FixroomMiddleware"]

_MIDDLEWARE_OPTIONS = ("ignore", "log_requests", "request_id_header", "set_response_header")
_setup_lock = threading.Lock()
_signal_connected = False


def _settings() -> Dict[str, Any]:
    from django.conf import settings

    raw = getattr(settings, "FIXROOM", None) or {}
    return {str(key).lower(): value for key, value in dict(raw).items()}


def _load(value: Any) -> Any:
    """A callable, or the dotted path of one (``"myapp.health.ignore"``)."""
    if isinstance(value, str):
        from django.utils.module_loading import import_string

        return import_string(value)
    return value


def _ensure_setup() -> Dict[str, Any]:
    """Starts the SDK from settings (once) and connects the exception signal."""
    global _signal_connected
    options = _settings()
    with _setup_lock:
        if get_client() is None:
            init_options = {key: value for key, value in options.items() if key not in _MIDDLEWARE_OPTIONS}
            if init_options or os.environ.get("FIXROOM_KEY"):
                import fixroom

                fixroom.init(**init_options)
        if not _signal_connected:
            from django.core.signals import got_request_exception

            got_request_exception.connect(_on_request_exception, dispatch_uid="fixroom.django", weak=False)
            _signal_connected = True
    return {key: options[key] for key in _MIDDLEWARE_OPTIONS if key in options}


def _client_errors() -> Tuple[Type[BaseException], ...]:
    """Exceptions Django answers with a 4xx: not errors of the app."""
    from django.core.exceptions import PermissionDenied, SuspiciousOperation
    from django.http import Http404

    kinds: List[Type[BaseException]] = [Http404, PermissionDenied, SuspiciousOperation]
    try:
        from django.core.exceptions import BadRequest

        kinds.append(BadRequest)
    except ImportError:  # Django < 3.2
        pass
    return tuple(kinds)


def _route_of(request: Any) -> Optional[str]:
    match = getattr(request, "resolver_match", None)
    route = getattr(match, "route", None)
    if not isinstance(route, str) or not route:
        return None
    return route if route.startswith("/") else "/" + route


def _state_of(request: Any) -> Optional[Dict[str, Any]]:
    state = getattr(request, "_fixroom", None)
    return state if isinstance(state, dict) else None


def _report(request: Any, error: BaseException, client: "Optional[FixroomClient]" = None) -> None:
    if isinstance(error, _client_errors()):
        return
    state = _state_of(request) if request is not None else None
    if state is not None:
        attributes = state["attributes"]
        client = client if client is not None else state.get("client")
    elif request is not None:
        attributes = request_attributes(request_id(request.META.get("HTTP_X_REQUEST_ID")), request.method or "GET", path_of(request.path))
    else:
        attributes = {}
    capture_request_error(client_for(client), error, attributes, _route_of(request) if request is not None else None, "django")


def _on_request_exception(sender: Any, request: Any = None, **_kwargs: Any) -> None:
    # Sent from inside Django's `except` block, so the exception is the one being handled.
    try:
        error = sys.exc_info()[1]
        if error is not None:
            _report(request, error)
    except Exception:
        pass


def _is_coroutine_function(func: Any) -> bool:
    try:
        from asgiref.sync import iscoroutinefunction

        return bool(iscoroutinefunction(func))
    except ImportError:
        return asyncio.iscoroutinefunction(func)


def _mark_coroutine(instance: Any) -> None:
    try:
        from asgiref.sync import markcoroutinefunction

        markcoroutinefunction(instance)
    except ImportError:  # asgiref < 3.6 (Django < 4.1), on Pythons that still have the marker
        marker = getattr(asyncio.coroutines, "_is_coroutine", None)
        if marker is not None:
            instance._is_coroutine = marker


class FixroomMiddleware:
    sync_capable = True
    async_capable = True

    #: Set on a subclass, or in ``settings.FIXROOM``.
    client: "Optional[FixroomClient]" = None
    ignore: Optional[IgnoreFn] = None
    log_requests: bool = True
    request_id_header: str = DEFAULT_REQUEST_ID_HEADER
    set_response_header: bool = True

    def __init__(self, get_response: Callable[[Any], Any]) -> None:
        self.get_response = get_response
        options = _ensure_setup()
        # Read from the class, so a plain function set on a subclass is not bound to the instance.
        self._ignore: Optional[IgnoreFn] = _load(options["ignore"]) if "ignore" in options else type(self).ignore
        for key in ("log_requests", "request_id_header", "set_response_header"):
            if key in options:
                setattr(self, key, options[key])
        self._meta_header = "HTTP_" + self.request_id_header.upper().replace("-", "_")
        self._async = _is_coroutine_function(get_response)
        if self._async:
            _mark_coroutine(self)

    def __call__(self, request: Any) -> Any:
        if self._async:
            return self.__acall__(request)
        state = self._start(request)
        token = push_context(state["attributes"])
        try:
            response = self.get_response(request)
        except Exception as error:
            # Django turns exceptions into responses below this middleware;
            # one that gets here came from a middleware above it.
            _report(request, error, self.client)
            self._finish(request, state, None)
            raise
        finally:
            pop_context(token)
        self._finish(request, state, response)
        return response

    async def __acall__(self, request: Any) -> Any:
        state = self._start(request)
        token = push_context(state["attributes"])
        try:
            response = await self.get_response(request)
        except Exception as error:
            _report(request, error, self.client)
            self._finish(request, state, None)
            raise
        finally:
            pop_context(token)
        self._finish(request, state, response)
        return response

    def process_exception(self, request: Any, exception: Exception) -> None:
        """Reports the view's exception; returns None, so Django answers as it would."""
        try:
            _report(request, exception, self.client)
        except Exception:
            pass
        return None

    def _start(self, request: Any) -> Dict[str, Any]:
        method = str(getattr(request, "method", None) or "GET")
        path = path_of(getattr(request, "path", None) or "/")
        rid = request_id(request.META.get(self._meta_header))
        state = {
            "attributes": request_attributes(rid, method, path),
            "method": method,
            "path": path,
            "started": time.perf_counter(),
            "client": self.client,
        }
        try:
            request._fixroom = state
            request.fixroom_request_id = rid
        except Exception:
            pass
        return state

    def _finish(self, request: Any, state: Dict[str, Any], response: Any) -> None:
        status = getattr(response, "status_code", None) if response is not None else None
        if not isinstance(status, int):
            status = 500
        if response is not None and self.set_response_header:
            try:
                if not response.has_header(self.request_id_header):
                    response[self.request_id_header] = state["attributes"]["request.id"]
            except Exception:
                pass
        if not self.log_requests or should_ignore(self._ignore, state["method"], state["path"]):
            return
        log_request(
            client_for(self.client),
            method=state["method"],
            path=state["path"],
            route=_route_of(request),
            attributes=state["attributes"],
            status=status,
            duration_ms=(time.perf_counter() - state["started"]) * 1000,
        )

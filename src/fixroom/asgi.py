"""fixroom.asgi: request logs and error reports for any ASGI app (FastAPI,
Starlette, Litestar, Quart, Django's ASGI handler).

::

    import fixroom
    from fastapi import FastAPI
    from fixroom.asgi import FixroomMiddleware

    fixroom.init(key="fxk_…", host="https://fixroom.example.com", service="api")
    app = FastAPI()
    app.add_middleware(FixroomMiddleware, ignore=lambda method, path: path == "/health")

Each request gets a ``request.id`` (the caller's ``X-Request-ID`` when it is a
sensible one, and answered in the same header), carried by every record
logged while it is handled, and one ``http.request`` record when it finishes:
5xx as error, 4xx as warn, the rest as info, with the route template
(``/orders/{id}``) when the router sets one. An unhandled exception is
reported with the request's attributes, then raised on to the server.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, MutableMapping, Optional

from ._context import path_of, pop_context, push_context, request_id
from ._http import DEFAULT_REQUEST_ID_HEADER, IgnoreFn, capture_request_error, client_for, log_request, request_attributes, should_ignore

if TYPE_CHECKING:
    from ._client import FixroomClient

__all__ = ["FixroomMiddleware"]

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def _find_route(routes: Any, endpoint: Any, path: str, prefix: str = "", depth: int = 0) -> Optional[str]:
    """Starlette before 0.50 does not put the route in the scope, only its
    endpoint: find the route (inside mounts too) that has it and matches the path."""
    for route in routes or ():
        template = getattr(route, "path_format", None)
        if not isinstance(template, str):
            continue
        if getattr(route, "endpoint", None) is endpoint:
            regex = getattr(route, "path_regex", None)
            if regex is None or regex.match(path[len(prefix):] or "/"):
                return prefix + template
        children = getattr(route, "routes", None)
        mount = getattr(route, "path", None)  # a Mount's own prefix, without "{path}"
        if children and isinstance(mount, str) and depth < 5 and path.startswith(prefix + mount):
            found = _find_route(children, endpoint, path, prefix + mount.rstrip("/"), depth + 1)
            if found:
                return found
    return None


def _route_of(scope: Scope, root_before: str, path: str) -> Optional[str]:
    """The matched route's template, which routers write into the scope while
    the app runs. A mounted sub-app's prefix is what it added to ``root_path``."""
    route = scope.get("route")
    template = getattr(route, "path_format", None) or getattr(route, "path", None)
    if not isinstance(template, str) or not template:
        endpoint, router = scope.get("endpoint"), scope.get("router")
        if endpoint is None or router is None:
            return None
        try:
            return _find_route(getattr(router, "routes", None), endpoint, path[len(root_before):] if path.startswith(root_before) else path)
        except Exception:
            return None
    root_after = scope.get("root_path") or ""
    prefix = root_after[len(root_before):] if isinstance(root_after, str) and root_after.startswith(root_before) else ""
    if prefix and not template.startswith(prefix):
        template = prefix.rstrip("/") + template
    return template


class FixroomMiddleware:
    """Pure ASGI middleware; HTTP only, other scopes (websocket, lifespan) pass through."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        client: "Optional[FixroomClient]" = None,
        log_requests: bool = True,
        ignore: Optional[IgnoreFn] = None,
        request_id_header: str = DEFAULT_REQUEST_ID_HEADER,
        set_response_header: bool = True,
    ) -> None:
        self.app = app
        self.client = client
        self.log_requests = log_requests
        self.ignore = ignore
        self.header = request_id_header.lower().encode("latin-1")
        self.set_response_header = set_response_header

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "GET")
        path = path_of(scope.get("path") or "/")
        incoming = None
        for name, value in scope.get("headers") or ():
            if name.lower() == self.header:
                incoming = value
                break
        rid = request_id(incoming)
        attributes = request_attributes(rid, method, path)
        root_before = scope.get("root_path") or ""
        if not isinstance(root_before, str):
            root_before = ""
        state: Dict[str, Any] = {"status": None}
        header = self.header

        async def send_with_id(message: Message) -> None:
            if message.get("type") == "http.response.start":
                state["status"] = message.get("status")
                if self.set_response_header:
                    headers = list(message.get("headers") or ())
                    if not any(name.lower() == header for name, _ in headers):
                        headers.append((header, rid.encode("latin-1")))
                        message = {**message, "headers": headers}
            await send(message)

        started = time.perf_counter()
        token = push_context(attributes)
        aborted = False
        try:
            await self.app(scope, receive, send_with_id)
        except Exception as error:
            capture_request_error(client_for(self.client), error, attributes, _route_of(scope, root_before, path), "asgi")
            if state["status"] is None:
                state["status"] = 500
            raise
        except BaseException:
            # Cancelled: the client went away, or the server is stopping.
            aborted = state["status"] is None
            raise
        finally:
            pop_context(token)
            if self.log_requests and not should_ignore(self.ignore, method, path):
                status = state["status"] if isinstance(state["status"], int) else 500
                log_request(
                    client_for(self.client),
                    method=method,
                    path=path,
                    route=_route_of(scope, root_before, path),
                    attributes=attributes,
                    status=status,
                    duration_ms=(time.perf_counter() - started) * 1000,
                    aborted=aborted,
                )

"""fixroom.wsgi: request logs and error reports for any WSGI app.

::

    import fixroom
    from fixroom.wsgi import FixroomMiddleware

    fixroom.init(key="fxk_…", host="https://fixroom.example.com", service="api")
    application = FixroomMiddleware(application, ignore=lambda method, path: path == "/health")

For Flask, prefer ``fixroom.flask.init_app(app)``: Flask turns an unhandled
exception into a 500 page itself, so it never reaches this middleware, and
the Flask integration also knows the route (``/orders/<int:id>``).

Each request gets a ``request.id`` (the caller's ``X-Request-ID`` when it is a
sensible one, and answered in the same header), carried by every record
logged while it is handled, and one ``http.request`` record when the server
closes the response, so a streamed body counts in the duration.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from ._context import path_of, pop_context, push_context, request_id
from ._http import DEFAULT_REQUEST_ID_HEADER, IgnoreFn, capture_request_error, client_for, log_request, request_attributes, should_ignore

if TYPE_CHECKING:
    from ._client import FixroomClient

__all__ = ["FixroomMiddleware", "ROUTE_KEY", "REQUEST_ID_KEY"]

#: An integration that knows the route template (Flask's url_rule) puts it here.
ROUTE_KEY = "fixroom.route"
#: The request's id, for the app to show or pass on.
REQUEST_ID_KEY = "fixroom.request_id"

StartResponse = Callable[..., Any]
WSGIApp = Callable[[Dict[str, Any], StartResponse], Iterable[bytes]]


class FixroomMiddleware:
    def __init__(
        self,
        app: WSGIApp,
        *,
        client: "Optional[FixroomClient]" = None,
        log_requests: bool = True,
        ignore: Optional[IgnoreFn] = None,
        request_id_header: str = DEFAULT_REQUEST_ID_HEADER,
        set_response_header: bool = True,
        source: str = "wsgi",
    ) -> None:
        self.app = app
        self.client = client
        self.log_requests = log_requests
        self.ignore = ignore
        self.header = request_id_header
        self.environ_header = "HTTP_" + request_id_header.upper().replace("-", "_")
        self.set_response_header = set_response_header
        self.source = source

    def __call__(self, environ: Dict[str, Any], start_response: StartResponse) -> Iterable[bytes]:
        method = str(environ.get("REQUEST_METHOD") or "GET")
        path = path_of((environ.get("SCRIPT_NAME") or "") + (environ.get("PATH_INFO") or ""))
        rid = request_id(environ.get(self.environ_header))
        environ[REQUEST_ID_KEY] = rid
        attributes = request_attributes(rid, method, path)
        state: Dict[str, Any] = {"status": None, "done": False}
        started = time.perf_counter()
        header = self.header.lower()

        def start_with_id(status: str, headers: List[Tuple[str, str]], exc_info: Any = None) -> Any:
            try:
                state["status"] = int(str(status).split(" ", 1)[0])
            except ValueError:
                pass
            if self.set_response_header and not any(name.lower() == header for name, _ in headers):
                headers = list(headers) + [(_title(self.header), rid)]
            if exc_info is None:
                return start_response(status, headers)
            return start_response(status, headers, exc_info)

        def finish(aborted: bool = False) -> None:
            if state["done"]:
                return
            state["done"] = True
            if not self.log_requests or should_ignore(self.ignore, method, path):
                return
            status = state["status"] if isinstance(state["status"], int) else 500
            log_request(
                client_for(self.client),
                method=method,
                path=path,
                route=environ.get(ROUTE_KEY),
                attributes=attributes,
                status=status,
                duration_ms=(time.perf_counter() - started) * 1000,
                aborted=aborted,
            )

        def fail(error: BaseException) -> None:
            capture_request_error(client_for(self.client), error, attributes, environ.get(ROUTE_KEY), self.source)
            if state["status"] is None:
                state["status"] = 500

        token = push_context(attributes)
        try:
            result = self.app(environ, start_with_id)
        except Exception as error:
            fail(error)
            finish()
            raise
        finally:
            pop_context(token)
        return _Body(result, attributes, finish, fail)


def _title(name: str) -> str:
    return "-".join(part.upper() if part.lower() == "id" else part.capitalize() for part in name.split("-"))


class _Body:
    """The app's response body, passed through. Iterating it runs in the
    request's context, and closing it (which every WSGI server does) logs the
    request."""

    def __init__(self, inner: Iterable[bytes], attributes: Dict[str, Any], finish: Callable[..., None], fail: Callable[[BaseException], None]) -> None:
        self._inner = inner
        self._iterator: Optional[Iterator[bytes]] = None
        self._attributes = attributes
        self._finish = finish
        self._fail = fail

    def __iter__(self) -> "_Body":
        return self

    def __next__(self) -> bytes:
        token = push_context(self._attributes)
        try:
            if self._iterator is None:
                self._iterator = iter(self._inner)
            return next(self._iterator)
        except StopIteration:
            raise
        except Exception as error:
            self._fail(error)
            raise
        finally:
            pop_context(token)

    def close(self) -> None:
        try:
            close = getattr(self._inner, "close", None)
            if close is not None:
                close()
        finally:
            self._finish()

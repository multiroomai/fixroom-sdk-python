"""fixroom.flask: request logs and error reports for Flask.

::

    import fixroom
    import fixroom.flask
    from flask import Flask

    fixroom.init(key="fxk_…", host="https://fixroom.example.com", service="web")
    app = Flask(__name__)
    fixroom.flask.init_app(app, ignore=lambda method, path: path == "/health")

Flask answers an unhandled exception with its own 500 page, so the exception
never leaves the app: ``init_app`` listens for ``got_request_exception`` to
report it, and wraps ``app.wsgi_app`` in ``fixroom.wsgi.FixroomMiddleware`` for
the request id, the request log and its timing, using the matched rule
(``/orders/<int:id>``) as the route.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from ._http import DEFAULT_REQUEST_ID_HEADER, IgnoreFn, capture_request_error, client_for, request_attributes
from ._context import path_of, request_id
from .wsgi import REQUEST_ID_KEY, ROUTE_KEY, FixroomMiddleware

if TYPE_CHECKING:
    from flask import Flask

    from ._client import FixroomClient

__all__ = ["init_app"]


def init_app(
    app: "Flask",
    *,
    client: "Optional[FixroomClient]" = None,
    log_requests: bool = True,
    ignore: Optional[IgnoreFn] = None,
    request_id_header: str = DEFAULT_REQUEST_ID_HEADER,
    set_response_header: bool = True,
) -> "Flask":
    """Reports the app's unhandled exceptions and logs each request. Call it
    once, after ``fixroom.init()`` or before: the client is looked up per request."""
    from flask import got_request_exception, request

    if app.extensions.get("fixroom"):
        return app
    app.extensions["fixroom"] = True

    if not isinstance(app.wsgi_app, FixroomMiddleware):
        app.wsgi_app = FixroomMiddleware(  # type: ignore[method-assign]
            app.wsgi_app,
            client=client,
            log_requests=log_requests,
            ignore=ignore,
            request_id_header=request_id_header,
            set_response_header=set_response_header,
            source="flask",
        )

    def record_route(_error: Optional[BaseException] = None) -> None:
        # Teardown runs inside wsgi_app, before the middleware logs the request.
        rule = request.url_rule
        if rule is not None:
            request.environ[ROUTE_KEY] = rule.rule

    app.teardown_request(record_route)

    def report(sender: Any, exception: BaseException, **_extra: Any) -> None:
        try:
            environ = request.environ
            rule = request.url_rule
            route = rule.rule if rule is not None else None
            if route:
                environ[ROUTE_KEY] = route
            rid = environ.get(REQUEST_ID_KEY) or request_id(environ.get("HTTP_X_REQUEST_ID"))
            attributes = request_attributes(rid, request.method, path_of((environ.get("SCRIPT_NAME") or "") + (environ.get("PATH_INFO") or "")))
            capture_request_error(client_for(client), exception, attributes, route, "flask")
        except Exception:
            pass

    # Flask's signals hold receivers weakly: keep this one alive with the app.
    got_request_exception.connect(report, app, weak=False)
    return app

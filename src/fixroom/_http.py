"""What the framework integrations share: which client to use, the request's
attributes, and one record per finished request."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

from ._state import get_client

if TYPE_CHECKING:
    from ._client import FixroomClient

#: ``ignore(method, path)``: True leaves the request out of request logging
#: (health checks, metrics scrapes). Its errors are still reported.
IgnoreFn = Callable[[str, str], bool]

DEFAULT_REQUEST_ID_HEADER = "x-request-id"


def client_for(explicit: "Optional[FixroomClient]") -> "Optional[FixroomClient]":
    """The client passed to the integration, else the one ``init()`` made, looked up per request."""
    return explicit if explicit is not None else get_client()


def should_ignore(ignore: Optional[IgnoreFn], method: str, path: str) -> bool:
    if ignore is None:
        return False
    try:
        return bool(ignore(method, path))
    except Exception:
        return False


def level_for(status: int, aborted: bool = False) -> str:
    if aborted:
        return "warn"
    if status >= 500:
        return "error"
    if status >= 400:
        return "warn"
    return "info"


def request_attributes(request_id: str, method: str, path: str) -> Dict[str, Any]:
    return {"request.id": request_id, "http.request.method": method, "url.path": path}


def log_request(
    client: "Optional[FixroomClient]",
    *,
    method: str,
    path: str,
    route: Optional[str],
    attributes: Dict[str, Any],
    status: int,
    duration_ms: float,
    aborted: bool = False,
) -> None:
    """``GET /orders/{id} 200`` at info, warn for 4xx, error for 5xx, with the
    route template when the framework knows it and the path otherwise."""
    if client is None:
        return
    record = dict(attributes)
    record["http.response.status_code"] = status
    record["http.server.request.duration_ms"] = round(duration_ms, 1)
    if route:
        record["http.route"] = route
    if aborted:
        record["http.aborted"] = True
    outcome = "aborted" if aborted else str(status)
    client.log(level_for(status, aborted), f"{method} {route or path} {outcome}", record, event="http.request")


def capture_request_error(
    client: "Optional[FixroomClient]",
    error: BaseException,
    attributes: Dict[str, Any],
    route: Optional[str],
    source: str,
) -> None:
    """An unhandled exception, with the request's attributes and status 500."""
    if client is None:
        return
    extra = dict(attributes)
    if route:
        extra["http.route"] = route
    extra["http.response.status_code"] = 500
    extra["error.source"] = source
    client.capture_exception(error, extra)

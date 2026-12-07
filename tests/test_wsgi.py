from __future__ import annotations

import unittest
from typing import Any, Dict, Iterable, List, Tuple
from wsgiref.util import setup_testing_defaults

from fake_fixroom import FixroomTestCase

import fixroom
from fixroom.wsgi import REQUEST_ID_KEY, ROUTE_KEY, FixroomMiddleware


def app(environ: Dict[str, Any], start_response: Any) -> Iterable[bytes]:
    path = environ["PATH_INFO"]
    if path == "/boom":
        raise ValueError("boom")
    fixroom.info("inside", path=path)
    environ[ROUTE_KEY] = "/orders/<int:id>" if path.startswith("/orders/") else None
    status = "404 Not Found" if path == "/missing" else "200 OK"
    start_response(status, [("Content-Type", "text/plain")])

    def body() -> Iterable[bytes]:
        fixroom.info("streaming")
        yield b"o"
        if path == "/broken-stream":
            raise RuntimeError("stream broke")
        yield b"k"

    return body()


def call(middleware: Any, path: str, headers: Dict[str, str] = {}) -> Tuple[str, List[Tuple[str, str]], bytes]:  # noqa: B006
    environ: Dict[str, Any] = {"PATH_INFO": path, "QUERY_STRING": "token=secret"}
    setup_testing_defaults(environ)
    environ.update(headers)
    captured: Dict[str, Any] = {}

    def start_response(status: str, response_headers: List[Tuple[str, str]], exc_info: Any = None) -> None:
        captured["status"], captured["headers"] = status, response_headers

    result = middleware(environ, start_response)
    try:
        body = b"".join(result)
    finally:
        result.close()
    captured["environ"] = environ
    return captured["status"], captured["headers"], body


class WsgiTest(FixroomTestCase):
    def test_logs_the_request_when_the_body_is_closed(self) -> None:
        self.init()
        status, headers, body = call(FixroomMiddleware(app), "/orders/7", {"HTTP_X_REQUEST_ID": "r-1"})
        self.assertEqual((status, body), ("200 OK", b"ok"))
        self.assertIn(("X-Request-ID", "r-1"), headers)
        fixroom.flush()
        inside, streaming, request = self.fake.logs()
        self.assertEqual(inside["attributes"]["request.id"], "r-1")
        self.assertEqual(streaming["attributes"]["request.id"], "r-1")
        self.assertEqual(request["message"], "GET /orders/<int:id> 200")
        self.assertEqual(request["event"], "http.request")
        self.assertEqual(request["attributes"]["url.path"], "/orders/7")
        self.assertEqual(request["attributes"]["http.route"], "/orders/<int:id>")

    def test_404_is_warn_and_ignore_skips(self) -> None:
        self.init()
        call(FixroomMiddleware(app), "/missing")
        call(FixroomMiddleware(app, ignore=lambda method, path: path == "/health"), "/health")
        fixroom.flush()
        requests = [r for r in self.fake.logs() if r.get("event") == "http.request"]
        self.assertEqual([(r["message"], r["level"]) for r in requests], [("GET /missing 404", "warn")])

    def test_exceptions_from_the_app_and_the_body(self) -> None:
        self.init()
        with self.assertRaises(ValueError):
            call(FixroomMiddleware(app), "/boom")
        with self.assertRaises(RuntimeError):
            call(FixroomMiddleware(app), "/broken-stream")
        fixroom.flush()
        logs = self.fake.logs()
        messages = [r["message"] for r in logs]
        self.assertEqual(messages, ["ValueError: boom", "GET /boom 500", "inside", "streaming", "RuntimeError: stream broke", "GET /broken-stream 200"])
        self.assertEqual(logs[0]["attributes"]["error.source"], "wsgi")
        self.assertEqual(logs[0]["attributes"]["http.response.status_code"], 500)

    def test_request_id_in_environ(self) -> None:
        self.init()
        seen = {}

        def inner(environ: Dict[str, Any], start_response: Any) -> Iterable[bytes]:
            seen["id"] = environ[REQUEST_ID_KEY]
            start_response("204 No Content", [("X-Request-ID", "app-set")])
            return [b""]

        _, headers, _ = call(FixroomMiddleware(inner), "/x")
        self.assertEqual(len(seen["id"]), 36)
        self.assertEqual(headers, [("X-Request-ID", "app-set")])


if __name__ == "__main__":
    unittest.main()

"""A fake Fixroom for the tests: an http.server in a thread that records the
JSON bodies it receives and answers what the test asks for."""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

# The tests talk to 127.0.0.1; a proxy from the environment must not get in the way.
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"

import fixroom  # noqa: E402

KEY = "fxk_test"


class Received:
    def __init__(self, path: str, headers: Dict[str, str], body: Any) -> None:
        self.path = path
        self.headers = headers
        self.body = body


class FakeFixroom:
    def __init__(self) -> None:
        self.received: List[Received] = []
        self.responses: Deque[Tuple[int, Any, Dict[str, str]]] = deque()
        self.cond = threading.Condition()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = None
                with fake.cond:
                    fake.received.append(Received(self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                    response = fake.responses.popleft() if fake.responses else None
                    fake.cond.notify_all()
                if response is None:
                    if self.path.endswith("/feedback"):
                        response = (201, {"id": f"t_{len(fake.received)}"}, {})
                    else:
                        count = len(body.get("logs", [])) if isinstance(body, dict) else 0
                        response = (200, {"accepted": count, "dropped": 0}, {})
                status, answer, headers = response
                data = json.dumps(answer).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def respond(self, status: int, body: Any = None, headers: Optional[Dict[str, str]] = None) -> None:
        """The answer to the next request (then back to the defaults)."""
        with self.cond:
            self.responses.append((status, body if body is not None else {}, headers or {}))

    def log_requests(self) -> List[Received]:
        with self.cond:
            return [item for item in self.received if item.path == "/api/sdk/v1/logs"]

    def logs(self) -> List[Dict[str, Any]]:
        return [record for item in self.log_requests() for record in item.body.get("logs", [])]

    def wait_for(self, predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        with self.cond:
            while not predicate():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self.cond.wait(min(remaining, 0.05))
        return True

    def wait_for_logs(self, count: int, timeout: float = 5.0) -> List[Dict[str, Any]]:
        self.wait_for(lambda: len([r for item in self.received if item.path == "/api/sdk/v1/logs" for r in item.body.get("logs", [])]) >= count, timeout)
        return self.logs()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class FixroomTestCase(unittest.TestCase):
    """A fake Fixroom per test, and no client left behind."""

    fake: FakeFixroom

    def setUp(self) -> None:
        self.fake = FakeFixroom()

    def tearDown(self) -> None:
        fixroom.shutdown(1.0)
        fixroom._state.current = None
        fixroom.set_user(None)
        fixroom._saved_attributes = {}
        self.fake.close()

    def init(self, **options: Any) -> "fixroom.FixroomClient":
        options.setdefault("key", KEY)
        options.setdefault("host", self.fake.url)
        options.setdefault("flush_interval", 60.0)
        return fixroom.init(**options)

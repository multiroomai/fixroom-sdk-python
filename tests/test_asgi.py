from __future__ import annotations

import asyncio
import unittest
from typing import Any, Dict, List

from fake_fixroom import FixroomTestCase

import fixroom
from fixroom.asgi import FixroomMiddleware

try:
    import fastapi  # noqa: F401
    from fastapi.testclient import TestClient

    HAS_FASTAPI = True
except ImportError:  # pragma: no cover - depends on the environment
    HAS_FASTAPI = False

try:
    import starlette  # noqa: F401

    HAS_STARLETTE = True
except ImportError:  # pragma: no cover
    HAS_STARLETTE = False


class Route:
    path = "/orders/{id}"


async def app(scope: Dict[str, Any], receive: Any, send: Any) -> None:
    if scope["path"] == "/boom":
        fixroom.info("about to fail")
        raise ValueError("boom")
    scope["route"] = Route()
    fixroom.info("inside the request")
    status = 404 if scope["path"] == "/missing" else 200
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"ok"})


def call(middleware: Any, path: str, headers: Any = ()) -> List[Dict[str, Any]]:
    sent: List[Dict[str, Any]] = []

    async def receive() -> Dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Dict[str, Any]) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": path, "query_string": b"token=secret", "headers": list(headers), "root_path": ""}
    asyncio.run(middleware(scope, receive, send))
    return sent


class AsgiTest(FixroomTestCase):
    def test_logs_each_request_with_its_route_and_id(self) -> None:
        self.init()
        sent = call(FixroomMiddleware(app), "/orders/7", [(b"x-request-id", b"req-123")])
        fixroom.flush()
        inside, request = self.fake.logs()
        self.assertEqual(inside["attributes"]["request.id"], "req-123")
        self.assertEqual(request["event"], "http.request")
        self.assertEqual(request["level"], "info")
        self.assertEqual(request["message"], "GET /orders/{id} 200")
        attributes = request["attributes"]
        self.assertEqual(attributes["http.request.method"], "GET")
        self.assertEqual(attributes["url.path"], "/orders/7")
        self.assertEqual(attributes["http.route"], "/orders/{id}")
        self.assertEqual(attributes["http.response.status_code"], 200)
        self.assertEqual(attributes["request.id"], "req-123")
        self.assertIsInstance(attributes["http.server.request.duration_ms"], (int, float))
        self.assertIn((b"x-request-id", b"req-123"), sent[0]["headers"])

    def test_generates_an_id_and_levels_4xx_as_warn(self) -> None:
        self.init()
        sent = call(FixroomMiddleware(app), "/missing", [(b"x-request-id", b"not ok!")])
        fixroom.flush()
        request = self.fake.logs()[-1]
        self.assertEqual(request["level"], "warn")
        rid = request["attributes"]["request.id"]
        self.assertNotEqual(rid, "not ok!")
        self.assertEqual(len(rid), 36)
        self.assertIn((b"x-request-id", rid.encode()), sent[0]["headers"])

    def test_unhandled_exception_reported_with_request_then_raised(self) -> None:
        self.init()
        with self.assertRaises(ValueError):
            call(FixroomMiddleware(app), "/boom")
        fixroom.flush()
        inside, exception, request = self.fake.logs()
        self.assertEqual(inside["message"], "about to fail")
        self.assertEqual(exception["message"], "ValueError: boom")
        self.assertEqual(exception["attributes"]["url.path"], "/boom")
        self.assertEqual(exception["attributes"]["http.response.status_code"], 500)
        self.assertEqual(exception["attributes"]["error.source"], "asgi")
        self.assertEqual(request["level"], "error")
        self.assertEqual(request["message"], "GET /boom 500")

    def test_ignore_and_non_http_scopes(self) -> None:
        self.init()
        call(FixroomMiddleware(app, ignore=lambda method, path: path == "/orders/1"), "/orders/1")

        async def lifespan() -> None:
            seen = []

            async def inner(scope: Any, receive: Any, send: Any) -> None:
                seen.append(scope["type"])

            await FixroomMiddleware(inner)({"type": "lifespan"}, None, None)
            self.assertEqual(seen, ["lifespan"])

        asyncio.run(lifespan())
        fixroom.flush()
        self.assertEqual([r["message"] for r in self.fake.logs()], ["inside the request"])


@unittest.skipUnless(HAS_FASTAPI, "fastapi is not installed")
class FastApiTest(FixroomTestCase):
    def test_fastapi_routes_errors_and_request_ids(self) -> None:
        from fastapi import FastAPI, HTTPException

        self.init()
        api = FastAPI()
        api.add_middleware(FixroomMiddleware, ignore=lambda method, path: path == "/health")

        @api.get("/orders/{order_id}")
        async def order(order_id: int) -> Dict[str, Any]:
            fixroom.info("loading order", order_id=order_id)
            return {"id": order_id}

        @api.get("/sync/{name}")
        def sync(name: str) -> Dict[str, str]:
            fixroom.info("sync handler")
            return {"name": name}

        @api.get("/teapot")
        async def teapot() -> None:
            raise HTTPException(status_code=418)

        @api.get("/boom")
        async def boom() -> None:
            raise RuntimeError("kaboom")

        @api.get("/health")
        async def health() -> Dict[str, str]:
            return {"ok": "yes"}

        client = TestClient(api, raise_server_exceptions=False)
        response = client.get("/orders/42?token=secret", headers={"X-Request-ID": "abc-1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["x-request-id"], "abc-1")
        self.assertEqual(client.get("/sync/x").status_code, 200)
        self.assertEqual(client.get("/teapot").status_code, 418)
        self.assertEqual(client.get("/boom").status_code, 500)
        self.assertEqual(client.get("/health").status_code, 200)
        fixroom.flush()
        logs = self.fake.logs()
        messages = [r["message"] for r in logs]
        self.assertEqual(
            messages,
            [
                "loading order",
                "GET /orders/{order_id} 200",
                "sync handler",
                "GET /sync/{name} 200",
                "GET /teapot 418",
                "RuntimeError: kaboom",
                "GET /boom 500",
            ],
        )
        self.assertEqual(logs[0]["attributes"]["request.id"], "abc-1")
        self.assertEqual(logs[1]["attributes"]["url.path"], "/orders/42")
        self.assertEqual(logs[2]["attributes"]["request.id"], logs[3]["attributes"]["request.id"])
        self.assertEqual(logs[4]["level"], "warn")
        self.assertEqual(logs[5]["attributes"]["http.route"], "/boom")
        self.assertEqual(logs[6]["level"], "error")

    def test_mounted_sub_app_route_has_its_prefix(self) -> None:
        from fastapi import FastAPI

        self.init()
        api = FastAPI()
        sub = FastAPI()

        @sub.get("/items/{item_id}")
        async def item(item_id: int) -> Dict[str, int]:
            return {"id": item_id}

        api.mount("/v1", sub)
        api.add_middleware(FixroomMiddleware)
        self.assertEqual(TestClient(api).get("/v1/items/3").status_code, 200)
        fixroom.flush()
        [request] = self.fake.logs()
        self.assertEqual(request["message"], "GET /v1/items/{item_id} 200")


@unittest.skipUnless(HAS_STARLETTE and HAS_FASTAPI, "starlette (and httpx for its TestClient) are not installed")
class StarletteTest(FixroomTestCase):
    def test_plain_starlette(self) -> None:
        from starlette.applications import Starlette
        from starlette.middleware import Middleware
        from starlette.responses import JSONResponse
        from starlette.routing import Mount
        from starlette.routing import Route as StarletteRoute
        from starlette.testclient import TestClient as StarletteClient

        async def user(request: Any) -> JSONResponse:
            return JSONResponse({"id": request.path_params["user_id"]})

        self.init()
        api = Starlette(
            routes=[StarletteRoute("/users/{user_id:int}", user), Mount("/v1", routes=[StarletteRoute("/teams/{team}/users/{user_id:int}", user)])],
            middleware=[Middleware(FixroomMiddleware)],
        )
        client = StarletteClient(api)
        self.assertEqual(client.get("/users/5").status_code, 200)
        self.assertEqual(client.get("/v1/teams/a/users/6").status_code, 200)
        self.assertEqual(client.get("/nowhere").status_code, 404)
        fixroom.flush()
        first, mounted, missing = self.fake.logs()
        self.assertEqual(first["message"], "GET /users/{user_id} 200")
        self.assertEqual(first["attributes"]["http.route"], "/users/{user_id}")
        self.assertEqual(mounted["message"], "GET /v1/teams/{team}/users/{user_id} 200")
        self.assertEqual(missing["message"], "GET /nowhere 404")

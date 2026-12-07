from __future__ import annotations

import unittest
from typing import Any, List

from fake_fixroom import KEY, FixroomTestCase

import fixroom

try:
    import django
    from django.urls import path

    HAS_DJANGO = True
except ImportError:  # pragma: no cover - depends on the environment
    HAS_DJANGO = False


def order(request: Any, order_id: int) -> Any:
    from django.http import JsonResponse

    fixroom.info("loading order", order_id=order_id)
    return JsonResponse({"id": order_id})


def boom(request: Any) -> Any:
    raise RuntimeError("kaboom")


def forbidden(request: Any) -> Any:
    from django.core.exceptions import PermissionDenied

    raise PermissionDenied()


def health(request: Any) -> Any:
    from django.http import HttpResponse

    return HttpResponse("ok")


async def async_order(request: Any, order_id: int) -> Any:
    from django.http import JsonResponse

    fixroom.info("async order")
    return JsonResponse({"id": order_id})


urlpatterns: List[Any] = (
    [
        path("orders/<int:order_id>/", order),
        path("boom/", boom),
        path("forbidden/", forbidden),
        path("health/", health),
        path("async/<int:order_id>/", async_order),
    ]
    if HAS_DJANGO
    else []
)


def setUpModule() -> None:
    if not HAS_DJANGO:
        return
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            DEBUG=False,
            SECRET_KEY="test",
            ALLOWED_HOSTS=["testserver"],
            ROOT_URLCONF=__name__,
            INSTALLED_APPS=[],
            MIDDLEWARE=["fixroom.django.FixroomMiddleware"],
            LOGGING={
                "version": 1,
                "disable_existing_loggers": False,
                "handlers": {"fixroom": {"class": "fixroom.logging.FixroomHandler", "level": "ERROR"}},
                "loggers": {"django.request": {"handlers": ["fixroom"], "level": "ERROR", "propagate": False}},
            },
        )
        django.setup()


@unittest.skipUnless(HAS_DJANGO, "django is not installed")
class DjangoTest(FixroomTestCase):
    def client(self) -> Any:
        from django.test import Client

        return Client(raise_request_exception=False)

    def test_requests_routes_errors_and_logging(self) -> None:
        self.init()
        client = self.client()
        response = client.get("/orders/42/?token=secret", headers={"X-Request-ID": "d-1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Request-ID"], "d-1")
        self.assertEqual(client.get("/boom/").status_code, 500)
        self.assertEqual(client.get("/forbidden/").status_code, 403)
        self.assertEqual(client.get("/nope/").status_code, 404)
        fixroom.flush()
        logs = self.fake.logs()
        self.assertEqual(
            [r["message"] for r in logs],
            [
                "loading order",
                "GET /orders/<int:order_id>/ 200",
                "RuntimeError: kaboom",
                "Internal Server Error: /boom/",
                "GET /boom/ 500",
                "GET /forbidden/ 403",
                "GET /nope/ 404",
            ],
        )
        self.assertEqual(logs[0]["attributes"]["request.id"], "d-1")
        self.assertEqual(logs[1]["attributes"]["url.path"], "/orders/42/")
        self.assertEqual(logs[1]["attributes"]["http.route"], "/orders/<int:order_id>/")
        error = logs[2]
        self.assertEqual(error["attributes"]["error.source"], "django")
        self.assertEqual(error["attributes"]["http.route"], "/boom/")
        self.assertEqual(error["attributes"]["http.response.status_code"], 500)
        # Django's own error log line is kept, without the exception sent twice.
        self.assertNotIn("exception", logs[3])
        self.assertEqual(logs[3]["attributes"]["log.logger"], "django.request")
        self.assertEqual(logs[4]["level"], "error")
        self.assertEqual(logs[5]["level"], "warn")

    def test_init_from_settings_and_ignore(self) -> None:
        from django.test import override_settings

        self.assertIsNone(fixroom.get_client())
        settings = {"key": KEY, "host": self.fake.url, "service": "django-app", "flush_interval": 60, "ignore": lambda method, path: path == "/health/"}
        with override_settings(FIXROOM=settings):
            client = self.client()
            client.get("/health/")
            client.get("/orders/1/")
        self.assertIsNotNone(fixroom.get_client())
        fixroom.flush()
        logs = self.fake.logs()
        self.assertEqual([r["message"] for r in logs], ["loading order", "GET /orders/<int:order_id>/ 200"])
        self.assertEqual(self.fake.log_requests()[0].body["resource"]["service.name"], "django-app")

    def test_async_view_and_async_middleware(self) -> None:
        import asyncio

        from django.test import AsyncClient

        self.init()

        async def run() -> Any:
            return await AsyncClient().get("/async/9/", headers={"X-Request-ID": "a-1"})

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Request-ID"], "a-1")
        fixroom.flush()
        inside, request = self.fake.logs()
        self.assertEqual(inside["attributes"]["request.id"], "a-1")
        self.assertEqual(request["message"], "GET /async/<int:order_id>/ 200")


if __name__ == "__main__":
    unittest.main()

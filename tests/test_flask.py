from __future__ import annotations

import logging
import unittest
from typing import Any

from fake_fixroom import FixroomTestCase

import fixroom

try:
    import flask  # noqa: F401

    HAS_FLASK = True
except ImportError:  # pragma: no cover - depends on the environment
    HAS_FLASK = False


@unittest.skipUnless(HAS_FLASK, "flask is not installed")
class FlaskTest(FixroomTestCase):
    def make_app(self, **options: Any) -> Any:
        from flask import Blueprint, Flask, abort
        from flask.logging import default_handler

        import fixroom.flask

        app = Flask(__name__)
        # Keep Flask's own report of the expected exception out of the test output.
        app.logger.removeHandler(default_handler)
        app.logger.addHandler(logging.NullHandler())
        app.logger.propagate = False

        @app.get("/orders/<int:order_id>")
        def order(order_id: int) -> Any:
            fixroom.info("loading order", order_id=order_id)
            return {"id": order_id}

        @app.get("/boom")
        def boom() -> Any:
            raise RuntimeError("kaboom")

        @app.get("/forbidden")
        def forbidden() -> Any:
            abort(403)

        @app.get("/health")
        def health() -> Any:
            return "ok"

        api = Blueprint("api", __name__, url_prefix="/api")

        @api.get("/users/<name>")
        def user(name: str) -> Any:
            return {"name": name}

        app.register_blueprint(api)
        fixroom.flask.init_app(app, **options)
        fixroom.flask.init_app(app)  # a second call changes nothing
        return app

    def test_requests_routes_and_errors(self) -> None:
        self.init()
        app = self.make_app(ignore=lambda method, path: path == "/health")
        client = app.test_client()

        def get(path: str, **kwargs: Any) -> Any:
            # A WSGI server closes every response; the request is logged then.
            with client.get(path, **kwargs) as response:
                return response

        response = get("/orders/42?token=secret", headers={"X-Request-ID": "f-1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Request-ID"], "f-1")
        self.assertEqual(get("/boom").status_code, 500)
        self.assertEqual(get("/forbidden").status_code, 403)
        self.assertEqual(get("/nope").status_code, 404)
        self.assertEqual(get("/api/users/ana").status_code, 200)
        self.assertEqual(get("/health").status_code, 200)
        fixroom.flush()
        logs = self.fake.logs()
        self.assertEqual(
            [r["message"] for r in logs],
            [
                "loading order",
                "GET /orders/<int:order_id> 200",
                "RuntimeError: kaboom",
                "GET /boom 500",
                "GET /forbidden 403",
                "GET /nope 404",
                "GET /api/users/<name> 200",
            ],
        )
        self.assertEqual(logs[0]["attributes"]["request.id"], "f-1")
        self.assertEqual(logs[1]["attributes"]["url.path"], "/orders/42")
        error = logs[2]
        self.assertEqual(error["attributes"]["error.source"], "flask")
        self.assertEqual(error["attributes"]["http.route"], "/boom")
        self.assertEqual(error["attributes"]["request.id"], logs[3]["attributes"]["request.id"])
        self.assertEqual(logs[3]["level"], "error")
        self.assertEqual(logs[4]["level"], "warn")

    def test_propagated_exception_is_reported_once(self) -> None:
        self.init()
        app = self.make_app()
        app.config["PROPAGATE_EXCEPTIONS"] = True
        with self.assertRaises(RuntimeError):
            app.test_client().get("/boom")
        fixroom.flush()
        messages = [r["message"] for r in self.fake.logs()]
        self.assertEqual(messages.count("RuntimeError: kaboom"), 1)
        self.assertIn("GET /boom 500", messages)


if __name__ == "__main__":
    unittest.main()

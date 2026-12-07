from __future__ import annotations

import contextlib
import io
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
import unittest
import warnings

from fake_fixroom import KEY, FakeFixroom, FixroomTestCase

import fixroom
from fixroom import _client

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


def closed_port_url() -> str:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


class WireFormatTest(FixroomTestCase):
    def test_sends_the_contract_body(self) -> None:
        self.init(service="billing", environment="production", release="4f2c9e1", resource={"region": "eu"})
        fixroom.info("order placed", {"order.id": "o_1"}, amount=42)
        self.assertTrue(fixroom.flush())
        [request] = self.fake.log_requests()
        self.assertEqual(request.headers["authorization"], f"Bearer {KEY}")
        self.assertEqual(request.headers["content-type"], "application/json")
        body = request.body
        self.assertEqual(body["sdk"], {"name": "fixroom-python", "version": fixroom.__version__})
        resource = body["resource"]
        self.assertEqual(resource["service.name"], "billing")
        self.assertEqual(resource["deployment.environment"], "production")
        self.assertEqual(resource["service.version"], "4f2c9e1")
        self.assertIn(resource["process.runtime.name"], ("cpython", "pypy"))
        self.assertEqual(resource["process.pid"], os.getpid())
        self.assertEqual(resource["host.name"], socket.gethostname())
        self.assertEqual(resource["region"], "eu")
        [record] = body["logs"]
        self.assertEqual(record["level"], "info")
        self.assertEqual(record["message"], "order placed")
        self.assertEqual(record["attributes"], {"order.id": "o_1", "amount": 42})
        self.assertIsInstance(record["timestamp"], int)
        self.assertLess(abs(record["timestamp"] - time.time() * 1000), 5000)

    def test_levels_aliases_and_extras(self) -> None:
        self.init(min_level="trace")
        for name in ("trace", "debug", "info", "warn", "warning", "error", "fatal"):
            getattr(fixroom, name)(name)
        fixroom.log("critical", "crit")
        fixroom.info("traced", event="checkout.completed", trace_id="4bf9", span_id="00f0")
        fixroom.flush()
        logs = self.fake.logs()
        self.assertEqual([r["level"] for r in logs], ["trace", "debug", "info", "warn", "warn", "error", "fatal", "fatal", "info"])
        self.assertEqual(logs[-1]["event"], "checkout.completed")
        self.assertEqual(logs[-1]["traceId"], "4bf9")
        self.assertEqual(logs[-1]["spanId"], "00f0")

    def test_min_level(self) -> None:
        self.init(min_level="warning")
        fixroom.info("no")
        fixroom.warn("yes")
        fixroom.flush()
        self.assertEqual([r["message"] for r in self.fake.logs()], ["yes"])

    def test_batches_at_max_batch_size(self) -> None:
        self.init(max_batch_size=50)
        for index in range(120):
            fixroom.info(f"n{index}")
        fixroom.flush()
        self.assertEqual([len(r.body["logs"]) for r in self.fake.log_requests()], [50, 50, 20])
        self.assertEqual([r["message"] for r in self.fake.logs()], [f"n{i}" for i in range(120)])

    def test_full_batch_is_sent_without_waiting(self) -> None:
        self.init(max_batch_size=3, flush_interval=60)
        for index in range(3):
            fixroom.info(f"n{index}")
        self.assertEqual(len(self.fake.wait_for_logs(3, timeout=3)), 3)

    def test_flush_interval_sends_in_the_background(self) -> None:
        self.init(flush_interval=0.2)
        fixroom.info("later")
        self.assertEqual([r["message"] for r in self.fake.wait_for_logs(1, timeout=3)], ["later"])

    def test_many_threads(self) -> None:
        self.init(max_queue_size=5000, flush_interval=0.1)

        def work(thread: int) -> None:
            for index in range(100):
                fixroom.info("t", thread=thread, index=index)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        fixroom.flush()
        logs = self.fake.wait_for_logs(1000)
        self.assertEqual(len(logs), 1000)
        self.assertEqual(len({(r["attributes"]["thread"], r["attributes"]["index"]) for r in logs}), 1000)


class ExceptionTest(FixroomTestCase):
    def test_capture_exception_current_and_explicit(self) -> None:
        self.init()
        try:
            raise ValueError("bad amount")
        except ValueError:
            fixroom.capture_exception(attributes={"order.id": "o_1"})
        fixroom.capture_exception(KeyError("k"), level="warn")
        fixroom.capture_exception()  # nothing being handled: nothing sent
        fixroom.flush()
        first, second = self.fake.logs()
        self.assertEqual(first["message"], "ValueError: bad amount")
        self.assertEqual(first["event"], "exception")
        self.assertEqual(first["level"], "error")
        self.assertEqual(first["attributes"], {"order.id": "o_1"})
        self.assertEqual(first["exception"]["type"], "ValueError")
        self.assertEqual(first["exception"]["message"], "bad amount")
        self.assertIn('raise ValueError("bad amount")', first["exception"]["stacktrace"])
        self.assertEqual(second["level"], "warn")
        self.assertEqual(second["message"], "KeyError: 'k'")

    def test_same_exception_reported_once(self) -> None:
        self.init()
        error = RuntimeError("once")
        fixroom.capture_exception(error)
        fixroom.capture_exception(error)
        fixroom.error(error)
        fixroom.flush()
        self.assertEqual(len(self.fake.logs()), 1)

    def test_exception_as_message_or_attribute(self) -> None:
        self.init(dedupe=False)
        fixroom.error(TypeError("as message"), order=1)
        fixroom.error("payment failed", {"err": OSError("disk")})
        try:
            1 / 0
        except ZeroDivisionError:
            fixroom.warn("handled", exc_info=True)
        fixroom.flush()
        as_message, as_attribute, with_exc_info = self.fake.logs()
        self.assertEqual(as_message["message"], "TypeError: as message")
        self.assertEqual(as_message["attributes"], {"order": 1})
        self.assertEqual(as_attribute["message"], "payment failed")
        self.assertEqual(as_attribute["exception"]["type"], "OSError")
        self.assertEqual(as_attribute["attributes"]["err"], "OSError: disk")
        self.assertEqual(with_exc_info["level"], "warn")
        self.assertEqual(with_exc_info["exception"]["type"], "ZeroDivisionError")

    def test_dedupe_counts_repeats_and_sends_one_after_the_window(self) -> None:
        self.init(dedupe=0.3, flush_interval=0.05)
        for _ in range(5):
            try:
                raise ValueError("loop")
            except ValueError:
                fixroom.capture_exception()
        fixroom.error("plain", n=1)
        fixroom.error("plain", n=2)
        logs = self.fake.wait_for_logs(4, timeout=3)
        self.assertEqual(len(logs), 4, logs)
        first, plain, repeated_loop, repeated_plain = logs[0], logs[1], *sorted(logs[2:], key=lambda r: r["message"])
        self.assertEqual(first["message"], "ValueError: loop")
        self.assertNotIn("log.repeated", first.get("attributes", {}))
        self.assertEqual(plain["message"], "plain")
        self.assertEqual(repeated_loop["message"], "ValueError: loop")
        self.assertEqual(repeated_loop["attributes"]["log.repeated"], 4)
        self.assertEqual(repeated_loop["attributes"]["log.repeated_window_ms"], 300)
        self.assertEqual(repeated_plain["attributes"]["log.repeated"], 1)
        self.assertEqual(fixroom.get_client().stats.repeated, 5)  # type: ignore[union-attr]

    def test_dedupe_off_and_info_never_deduped(self) -> None:
        self.init(dedupe=False)
        for _ in range(3):
            fixroom.error("same")
        fixroom.flush()
        self.assertEqual(len(self.fake.logs()), 3)

    def test_shutdown_sends_pending_repeats(self) -> None:
        self.init()
        for _ in range(3):
            fixroom.error("again")
        fixroom.shutdown()
        logs = self.fake.logs()
        self.assertEqual(len(logs), 2)
        self.assertEqual(logs[1]["attributes"]["log.repeated"], 2)
        fixroom.error("after shutdown")
        self.assertEqual(len(self.fake.logs()), 2)


class ContextTest(FixroomTestCase):
    def test_attribute_precedence(self) -> None:
        self.init(attributes={"from": "init", "init": 1})
        fixroom.set_user(id=7, email="ana@example.com", username="ana", plan="pro")
        fixroom.set_attributes({"from": "set_attributes", "tenant": "acme"})
        log = fixroom.child({"from": "child", "module": "billing"})
        with fixroom.with_context({"from": "context", "request.id": "r1"}):
            log.info("x", {"from": "record"})
            log.info("y")
            fixroom.info("z")
        fixroom.flush()
        x, y, z = self.fake.logs()
        self.assertEqual(x["attributes"]["from"], "record")
        self.assertEqual(y["attributes"]["from"], "child")
        self.assertEqual(z["attributes"]["from"], "context")
        self.assertEqual(
            {k: v for k, v in z["attributes"].items() if k != "from"},
            {"init": 1, "user.id": "7", "user.email": "ana@example.com", "user.name": "ana", "user.plan": "pro", "tenant": "acme", "request.id": "r1"},
        )

    def test_user_cleared_and_attributes_removed(self) -> None:
        self.init()
        fixroom.set_user({"id": "u_9"})
        fixroom.set_attributes(tenant="acme", keep=1)
        fixroom.set_user(None)
        fixroom.set_attributes(tenant=None)
        fixroom.info("x")
        fixroom.flush()
        self.assertEqual(self.fake.logs()[0]["attributes"], {"keep": 1})

    def test_shortcuts_before_init_are_no_ops_and_child_logs_after(self) -> None:
        early = fixroom.child(module="early")
        fixroom.info("dropped")
        fixroom.capture_exception(ValueError("dropped"))
        fixroom.set_user(id="u_1")
        fixroom.set_attributes(tenant="acme")
        self.assertTrue(fixroom.flush())
        result = fixroom.feedback("hello")
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "Call fixroom.init() first.")
        self.init()
        early.info("now")
        fixroom.flush()
        [record] = self.fake.logs()
        self.assertEqual(record["attributes"], {"user.id": "u_1", "tenant": "acme", "module": "early"})

    def test_before_send_changes_or_drops(self) -> None:
        def scrub(record: dict) -> "dict | None":
            if record["message"] == "drop":
                return None
            record["attributes"]["password"] = "[redacted]"
            fixroom.info("logged inside before_send is ignored")
            return record

        self.init(before_send=scrub)
        fixroom.info("keep", password="hunter2")
        fixroom.info("drop")
        fixroom.flush()
        [record] = self.fake.logs()
        self.assertEqual(record["attributes"]["password"], "[redacted]")

    def test_before_send_that_raises_sends_the_record(self) -> None:
        def broken(record: dict) -> dict:
            raise RuntimeError("bug")

        self.init(before_send=broken)
        fixroom.info("still sent")
        fixroom.flush()
        self.assertEqual(len(self.fake.logs()), 1)

    def test_reinit_replaces_and_keeps_user(self) -> None:
        first = self.init()
        fixroom.set_user(id="u_1")
        fixroom.info("one")
        second = self.init(service="again")
        self.assertIsNot(first, second)
        self.assertFalse(first.enabled)
        fixroom.info("two")
        fixroom.flush()
        logs = self.fake.logs()
        self.assertEqual([r["message"] for r in logs], ["one", "two"])
        self.assertEqual(logs[1]["attributes"], {"user.id": "u_1"})


class TransportTest(FixroomTestCase):
    def test_retries_after_5xx_honouring_retry_after(self) -> None:
        self.fake.respond(503, {"error": "busy"}, {"Retry-After": "1"})
        client = self.init(flush_interval=0.05)
        fixroom.info("kept")
        self.assertFalse(fixroom.flush())
        self.assertEqual(client.stats.queued, 1)
        started = time.monotonic()
        self.assertTrue(self.fake.wait_for(lambda: len(self.fake.received) >= 2, timeout=4))
        self.assertGreaterEqual(time.monotonic() - started, 0.7)
        self.assertEqual([r["message"] for r in self.fake.log_requests()[1].body["logs"]], ["kept"])
        self.fake.wait_for(lambda: client.stats.sent == 1, timeout=2)
        self.assertEqual(client.stats.sent, 1)

    def test_429_is_retried(self) -> None:
        self.fake.respond(429, {"error": "slow down"})
        client = self.init()
        fixroom.info("x")
        fixroom.flush()
        client._retry_at = 0  # skip the backoff
        self.assertTrue(fixroom.flush())
        self.assertEqual(len(self.fake.log_requests()), 2)

    def test_drops_on_400_with_one_warning(self) -> None:
        self.fake.respond(401, {"error": "unknown key"})
        self.fake.respond(401, {"error": "unknown key"})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            client = self.init()
            fixroom.info("a")
            fixroom.flush()
            fixroom.info("b")
            fixroom.flush()
        self.assertEqual(client.stats.failed, 2)
        self.assertEqual(client.stats.queued, 0)
        self.assertEqual(stderr.getvalue().count("[fixroom] Fixroom refused 1 record(s) (401): unknown key"), 1)

    def test_unreachable_keeps_a_bounded_queue(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            client = fixroom.init(key=KEY, host=closed_port_url(), max_queue_size=5, flush_interval=60)
            fixroom.flush(1.0)
            for index in range(10):
                fixroom.info(f"n{index}")
            self.assertFalse(fixroom.flush(1.0))
        stats = client.stats
        self.assertEqual(stats.queued, 5)
        self.assertEqual(stats.dropped, 5)
        self.assertIn("the queue is full (5)", stderr.getvalue())
        self.assertEqual([r["message"] for r in client._queue], [f"n{i}" for i in range(5, 10)])

    def test_disabled_without_key_or_when_asked(self) -> None:
        stderr = io.StringIO()
        old = {name: os.environ.pop(name, None) for name in ("FIXROOM_KEY", "FIXROOM_HOST")}
        try:
            with contextlib.redirect_stderr(stderr):
                client = fixroom.init(host=self.fake.url)
                fixroom.info("x")
                off = fixroom.init(key=KEY, host=self.fake.url, enabled=False)
                fixroom.info("y")
        finally:
            for name, value in old.items():
                if value is not None:
                    os.environ[name] = value
        self.assertFalse(client.enabled)
        self.assertFalse(off.enabled)
        self.assertEqual(stderr.getvalue().count("`key` and `host` are required"), 1)
        self.assertTrue(fixroom.flush())
        self.assertFalse(fixroom.feedback("x").ok)
        self.assertEqual(self.fake.received, [])

    def test_environment_variables(self) -> None:
        names = ("FIXROOM_KEY", "FIXROOM_HOST", "FIXROOM_SERVICE", "FIXROOM_ENVIRONMENT", "FIXROOM_RELEASE")
        old = {name: os.environ.get(name) for name in names}
        os.environ.update({"FIXROOM_KEY": "fxk_env", "FIXROOM_HOST": self.fake.url + "/", "FIXROOM_SERVICE": "svc", "FIXROOM_ENVIRONMENT": "staging", "FIXROOM_RELEASE": "abc"})
        try:
            fixroom.init(flush_interval=60)
            fixroom.info("x")
            fixroom.flush()
        finally:
            for name, value in old.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        [request] = self.fake.log_requests()
        self.assertEqual(request.headers["authorization"], "Bearer fxk_env")
        resource = request.body["resource"]
        self.assertEqual((resource["service.name"], resource["deployment.environment"], resource["service.version"]), ("svc", "staging", "abc"))


class FeedbackTest(FixroomTestCase):
    def test_sends_queued_logs_first_then_the_feedback(self) -> None:
        self.init(service="web")
        fixroom.set_user(id="u_9", email="ana@example.com")
        fixroom.info("before")
        result = fixroom.feedback("  The total is wrong  ", subject="Wrong total", email="ana@example.com", name="Ana")
        self.assertTrue(result.ok)
        self.assertTrue(result)
        self.assertEqual(result.id, "t_2")
        logs_request, feedback_request = self.fake.received
        self.assertEqual(logs_request.path, "/api/sdk/v1/logs")
        self.assertEqual(feedback_request.path, "/api/sdk/v1/feedback")
        self.assertEqual(feedback_request.headers["authorization"], f"Bearer {KEY}")
        body = feedback_request.body
        self.assertEqual(body["message"], "The total is wrong")
        self.assertEqual(body["subject"], "Wrong total")
        self.assertEqual(body["email"], "ana@example.com")
        self.assertEqual(body["name"], "Ana")
        self.assertEqual(body["sdk"]["name"], "fixroom-python")
        self.assertEqual(body["resource"]["service.name"], "web")
        self.assertEqual(body["user"], {"user.id": "u_9", "user.email": "ana@example.com"})

    def test_errors_are_results_not_exceptions(self) -> None:
        self.init()
        self.fake.respond(403, {"error": "This project does not accept feedback."})
        refused = fixroom.feedback("hi")
        self.assertEqual((refused.ok, refused.status, refused.error), (False, 403, "This project does not accept feedback."))
        self.assertEqual(fixroom.feedback("   ").error, "Feedback needs a message.")
        fixroom.init(key=KEY, host=closed_port_url())
        self.assertEqual(fixroom.feedback("hi").error, "Fixroom is unreachable.")


class HookTest(FixroomTestCase):
    def test_excepthook_reports_fatal_then_chains(self) -> None:
        self.init()
        calls = []
        previous = _client._previous_excepthook
        _client._previous_excepthook = lambda *args: calls.append(args)
        try:
            try:
                raise RuntimeError("crash")
            except RuntimeError:
                info = sys.exc_info()
            _client._excepthook(*info)  # type: ignore[arg-type]
        finally:
            _client._previous_excepthook = previous
        self.assertEqual(len(calls), 1)
        [record] = self.fake.logs()  # flushed by the hook itself
        self.assertEqual(record["level"], "fatal")
        self.assertEqual(record["attributes"]["error.source"], "sys.excepthook")
        self.assertEqual(record["message"], "RuntimeError: crash")

    def test_thread_exception_reported(self) -> None:
        self.init(flush_interval=0.05)
        previous = _client._previous_threading_excepthook
        _client._previous_threading_excepthook = lambda args: None
        try:
            thread = threading.Thread(target=lambda: 1 / 0, name="worker-1")
            thread.start()
            thread.join()
        finally:
            _client._previous_threading_excepthook = previous
        [record] = self.fake.wait_for_logs(1)
        self.assertEqual(record["level"], "fatal")
        self.assertEqual(record["attributes"]["thread.name"], "worker-1")
        self.assertEqual(record["exception"]["type"], "ZeroDivisionError")

    @unittest.skipUnless(hasattr(os, "fork"), "needs os.fork")
    def test_forked_child_sends_with_its_own_thread_and_pid(self) -> None:
        self.init(flush_interval=0.05)
        fixroom.info("parent")
        fixroom.flush()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # fork with threads (3.12+)
            pid = os.fork()
        if pid == 0:
            code = 1
            try:
                fixroom.info("child")
                code = 0 if fixroom.flush(3.0) else 2
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else status >> 8, 0)
        child = [r for r in self.fake.log_requests() if r.body["logs"][0]["message"] == "child"]
        self.assertEqual(len(child), 1)
        self.assertEqual(child[0].body["resource"]["process.pid"], pid)
        fixroom.info("parent again")
        self.assertTrue(fixroom.flush())


class ProcessTest(unittest.TestCase):
    """Exit behaviour, in a real interpreter."""

    def setUp(self) -> None:
        self.fake = FakeFixroom()

    def tearDown(self) -> None:
        self.fake.close()

    def run_script(self, body: str) -> "subprocess.CompletedProcess[str]":
        script = textwrap.dedent(
            f"""
            import fixroom
            fixroom.init(key={KEY!r}, host={self.fake.url!r}, flush_interval=60)
            """
        ) + textwrap.dedent(body)
        env = {**os.environ, "PYTHONPATH": SRC}
        return subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30)

    def test_atexit_sends_what_is_queued(self) -> None:
        result = self.run_script('fixroom.info("bye")\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([r["message"] for r in self.fake.logs()], ["bye"])

    def test_uncaught_exception_is_sent_and_still_printed(self) -> None:
        result = self.run_script('raise SystemError("boom")\n')
        self.assertEqual(result.returncode, 1)
        self.assertIn("SystemError: boom", result.stderr)
        [record] = self.fake.logs()
        self.assertEqual(record["level"], "fatal")
        self.assertEqual(record["message"], "SystemError: boom")
        self.assertIn("Traceback", record["exception"]["stacktrace"])

    def test_keyboard_interrupt_is_not_reported(self) -> None:
        result = self.run_script("raise KeyboardInterrupt\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.fake.logs(), [])


if __name__ == "__main__":
    unittest.main()

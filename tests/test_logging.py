from __future__ import annotations

import logging
import logging.config

from fake_fixroom import FixroomTestCase

import fixroom
from fixroom.logging import FixroomHandler, level_for_record


class HandlerTest(FixroomTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.logger = logging.getLogger("tests.app")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.handler = FixroomHandler()
        self.logger.addHandler(self.handler)

    def tearDown(self) -> None:
        self.logger.removeHandler(self.handler)
        super().tearDown()

    def test_maps_levels(self) -> None:
        self.assertEqual(
            [level_for_record(n) for n in (0, 5, 10, 20, 30, 40, 50, 60)],
            ["debug", "debug", "debug", "info", "warn", "error", "fatal", "fatal"],
        )

    def test_message_extra_logger_and_code_location(self) -> None:
        self.init()
        self.logger.warning("slow query took %d ms", 1200, extra={"db.ms": 1200, "query": {"table": "orders"}})
        fixroom.flush()
        [record] = self.fake.logs()
        self.assertEqual(record["level"], "warn")
        self.assertEqual(record["message"], "slow query took 1200 ms")
        attributes = record["attributes"]
        self.assertEqual(attributes["db.ms"], 1200)
        self.assertEqual(attributes["query"], {"table": "orders"})
        self.assertEqual(attributes["log.logger"], "tests.app")
        self.assertTrue(attributes["code.filepath"].endswith("test_logging.py"))
        self.assertIsInstance(attributes["code.lineno"], int)
        self.assertEqual(attributes["code.function"], "test_message_extra_logger_and_code_location")
        for standard in ("args", "msg", "levelname", "process", "thread"):
            self.assertNotIn(standard, attributes)

    def test_exc_info_becomes_the_exception(self) -> None:
        self.init()
        try:
            raise ValueError("bad amount")
        except ValueError:
            self.logger.exception("charge failed")
        fixroom.flush()
        [record] = self.fake.logs()
        self.assertEqual(record["level"], "error")
        self.assertEqual(record["message"], "charge failed")
        self.assertEqual(record["exception"]["type"], "ValueError")
        self.assertIn("Traceback", record["exception"]["stacktrace"])

    def test_already_reported_exception_is_not_sent_twice(self) -> None:
        self.init()
        try:
            raise RuntimeError("seen")
        except RuntimeError as error:
            fixroom.capture_exception(error)
            self.logger.error("Internal Server Error", exc_info=True)
            self.logger.critical("once more", exc_info=True)
        fixroom.flush()
        captured, logged, critical = self.fake.logs()
        self.assertIn("exception", captured)
        self.assertNotIn("exception", logged)
        self.assertEqual(logged["message"], "Internal Server Error")
        self.assertEqual(critical["level"], "fatal")

    def test_logged_exception_counts_as_reported(self) -> None:
        self.init()
        try:
            raise KeyError("k")
        except KeyError as error:
            self.logger.exception("lookup failed")
            fixroom.capture_exception(error)
        fixroom.flush()
        self.assertEqual(len(self.fake.logs()), 1)

    def test_sdk_logger_and_records_before_init_are_ignored(self) -> None:
        self.logger.info("before init")
        self.init()
        sdk = logging.getLogger("fixroom.internal")
        sdk.addHandler(self.handler)
        sdk.propagate = False
        try:
            sdk.error("about itself")
        finally:
            sdk.removeHandler(self.handler)
        self.logger.info("after init")
        fixroom.flush()
        self.assertEqual([r["message"] for r in self.fake.logs()], ["after init"])

    def test_handler_level_and_explicit_client(self) -> None:
        client = fixroom.FixroomClient("fxk_other", self.fake.url, flush_interval=60)
        handler = FixroomHandler(level=logging.WARNING, client=client)
        self.logger.addHandler(handler)
        try:
            self.logger.info("filtered by the handler")
            self.logger.warning("to the explicit client")
        finally:
            self.logger.removeHandler(handler)
        client.flush()
        [request] = self.fake.log_requests()
        self.assertEqual(request.headers["authorization"], "Bearer fxk_other")
        self.assertEqual([r["message"] for r in request.body["logs"]], ["to the explicit client"])
        client.shutdown()

    def test_no_loop_when_before_send_logs(self) -> None:
        def chatty(record: dict) -> dict:
            self.logger.info("from before_send")
            return record

        self.init(before_send=chatty)
        self.logger.info("once")
        fixroom.flush()
        self.assertEqual([r["message"] for r in self.fake.logs()], ["once"])

    def test_dict_config(self) -> None:
        self.init()
        logging.config.dictConfig(
            {
                "version": 1,
                "disable_existing_loggers": False,
                "handlers": {"fixroom": {"class": "fixroom.logging.FixroomHandler", "level": "INFO"}},
                "loggers": {"tests.configured": {"handlers": ["fixroom"], "level": "DEBUG", "propagate": False}},
            }
        )
        configured = logging.getLogger("tests.configured")
        try:
            configured.debug("below the handler level")
            configured.info("configured", extra={"job": "sync"})
        finally:
            for handler in list(configured.handlers):
                configured.removeHandler(handler)
        fixroom.flush()
        [record] = self.fake.logs()
        self.assertEqual(record["message"], "configured")
        self.assertEqual(record["attributes"]["job"], "sync")

from __future__ import annotations

import datetime
import decimal
import enum
import json
import unittest
import uuid

from fixroom._serialize import MAX_STRING, describe_exception, normalize, prepare_attributes


class Color(enum.Enum):
    RED = "red"


class BadStr:
    def __str__(self) -> str:
        raise RuntimeError("no")

    def __repr__(self) -> str:
        raise RuntimeError("no")


class NormalizeTest(unittest.TestCase):
    def test_plain_json_values_pass_through(self) -> None:
        value = {"s": "x", "i": 3, "f": 1.5, "b": True, "n": None, "l": [1, "a"]}
        self.assertEqual(normalize(value), value)

    def test_caps_strings_keys_items_and_depth(self) -> None:
        self.assertEqual(len(normalize("x" * 10000)), MAX_STRING + 1)
        self.assertEqual(len(normalize({str(i): i for i in range(80)})), 50)
        self.assertEqual(len(normalize(list(range(80)))), 50)
        deep = {"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}}
        self.assertEqual(normalize(deep), {"a": {"b": {"c": {"d": {"e": "[Object]"}}}}})
        self.assertEqual(normalize([[[[[[1]]]]]]), [[[[["[Array]"]]]]])

    def test_turns_other_values_into_strings_without_raising(self) -> None:
        cycle: dict = {}
        cycle["self"] = cycle
        when = datetime.datetime(2026, 10, 12, 7, 30, tzinfo=datetime.timezone.utc)
        out = normalize(
            {
                "cycle": cycle,
                "when": when,
                "day": datetime.date(2026, 10, 12),
                "error": ValueError("bad amount"),
                "bad": BadStr(),
                "big": 2**64,
                "nan": float("nan"),
                "bytes": b"hi\xff",
                "set": {1},
                "tuple": (1, 2),
                "dec": decimal.Decimal("1.10"),
                "uuid": uuid.UUID(int=0),
                "enum": Color.RED,
                "fn": len,
                1: "int key",
            }
        )
        self.assertEqual(out["cycle"], {"self": "[Circular]"})
        self.assertEqual(out["when"], "2026-10-12T07:30:00+00:00")
        self.assertEqual(out["day"], "2026-10-12")
        self.assertEqual(out["error"], "ValueError: bad amount")
        self.assertEqual(out["bad"], "[BadStr]")
        self.assertEqual(out["big"], str(2**64))
        self.assertEqual(out["nan"], "nan")
        self.assertEqual(out["bytes"], "hi�")
        self.assertEqual(out["set"], [1])
        self.assertEqual(out["tuple"], [1, 2])
        self.assertEqual(out["dec"], "1.10")
        self.assertEqual(out["uuid"], "00000000-0000-0000-0000-000000000000")
        self.assertEqual(out["enum"], "red")
        self.assertEqual(out["fn"], "[Function len]")
        self.assertEqual(out["1"], "int key")
        json.dumps(out)  # all of it is JSON

    def test_shared_objects_are_not_cycles(self) -> None:
        shared = {"x": 1}
        self.assertEqual(normalize({"a": shared, "b": shared}), {"a": {"x": 1}, "b": {"x": 1}})

    def test_mapping_that_raises_while_iterated(self) -> None:
        class Broken(dict):
            def items(self):  # type: ignore[override]
                raise RuntimeError("no")

        self.assertEqual(normalize({"x": Broken(a=1)}), {"x": "[Unserializable]"})


class ExceptionTest(unittest.TestCase):
    def test_describes_type_message_and_chained_trace(self) -> None:
        try:
            try:
                raise KeyError("missing")
            except KeyError as cause:
                raise ValueError("bad amount") from cause
        except ValueError as error:
            info = describe_exception(error)
        self.assertEqual(info["type"], "ValueError")
        self.assertEqual(info["message"], "bad amount")
        self.assertIn("Traceback (most recent call last)", info["stacktrace"])
        self.assertIn("KeyError: 'missing'", info["stacktrace"])
        self.assertIn("direct cause", info["stacktrace"])
        self.assertTrue(info["stacktrace"].endswith("ValueError: bad amount"))

    def test_non_exceptions(self) -> None:
        self.assertEqual(describe_exception("boom"), {"type": "Error", "message": "boom"})
        self.assertEqual(describe_exception({"a": 1}), {"type": "Error", "message": '{"a": 1}'})

    def test_prepare_lifts_the_first_exception(self) -> None:
        error = RuntimeError("x")
        attributes, exception, found = prepare_attributes({"order": 1, "err": error})
        self.assertEqual(attributes, {"order": 1, "err": "RuntimeError: x"})
        self.assertIsNotNone(exception)
        self.assertEqual(exception["type"], "RuntimeError")  # type: ignore[index]
        self.assertIs(found, error)


if __name__ == "__main__":
    unittest.main()

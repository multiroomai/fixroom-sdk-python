"""fixroom.logging: a ``logging.Handler`` that sends records to Fixroom.

::

    import logging
    import fixroom
    from fixroom.logging import FixroomHandler

    fixroom.init(key="fxk_…", host="https://fixroom.example.com", service="billing")
    logging.getLogger().addHandler(FixroomHandler(level=logging.INFO))

    log = logging.getLogger(__name__)
    log.warning("slow query", extra={"db.ms": 1200})   # extra fields become attributes
    log.exception("charge failed")                      # the traceback becomes the exception

Or in ``dictConfig``::

    "handlers": {"fixroom": {"class": "fixroom.logging.FixroomHandler", "level": "INFO"}}

The handler looks the client up per record, so it can be configured before
``fixroom.init()`` runs (Django's ``LOGGING`` is read before apps start).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Dict, Optional

from ._client import _already_reported, _busy, inside_sdk
from ._state import get_client

if TYPE_CHECKING:
    from ._client import FixroomClient

__all__ = ["FixroomHandler", "level_for_record"]

#: Records from loggers under this name are never sent: they would be the
#: SDK talking about itself, and sending them could loop.
SDK_LOGGER = "fixroom"

# Every attribute a plain LogRecord has; anything else came from `extra=`.
_STANDARD = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime", "taskName", "stack_info"}


def level_for_record(levelno: int) -> str:
    if levelno >= logging.CRITICAL:
        return "fatal"
    if levelno >= logging.ERROR:
        return "error"
    if levelno >= logging.WARNING:
        return "warn"
    if levelno >= logging.INFO:
        return "info"
    return "debug"


class FixroomHandler(logging.Handler):
    """Sends each record to Fixroom: its message (``record.getMessage()``),
    ``exc_info`` as the exception, ``extra=`` fields as attributes, plus
    ``log.logger`` and the code location (``code.filepath``, ``code.lineno``,
    ``code.function``).

    ``client`` defaults to the one ``fixroom.init()`` made, looked up per
    record; before init, records are dropped.
    """

    def __init__(self, level: int = logging.NOTSET, client: "Optional[FixroomClient]" = None) -> None:
        super().__init__(level)
        self.client = client

    def emit(self, record: logging.LogRecord) -> None:
        # A record logged while the SDK is sending, or by the SDK itself, would loop.
        if _busy() or record.name == SDK_LOGGER or record.name.startswith(SDK_LOGGER + "."):
            return
        client = self.client if self.client is not None else get_client()
        if client is None or not client.enabled:
            return
        try:
            with inside_sdk():
                attributes = self._attributes(record)
                message = record.getMessage()
                exception: Any = None
                if record.exc_info and record.exc_info[1] is not None:
                    # An exception a middleware already reported is not sent twice;
                    # the log line still is.
                    if not _already_reported(record.exc_info[1]):
                        exception = record.exc_info
                elif record.exc_text:
                    exception = {"type": "Error", "message": message, "stacktrace": record.exc_text}
                if record.stack_info:
                    attributes["code.stacktrace"] = record.stack_info
            # Outside inside_sdk(): the client drops records from a busy thread.
            client.emit(
                level_for_record(record.levelno),
                message,
                timestamp=record.created * 1000,
                attributes=attributes,
                exception=exception,
            )
        except Exception:
            # Never raise into the app, and never print through handleError:
            # a misconfigured stderr handler would loop.
            pass

    def _attributes(self, record: logging.LogRecord) -> Dict[str, Any]:
        attributes: Dict[str, Any] = {}
        for key, value in record.__dict__.items():
            if key in _STANDARD or key.startswith("_"):
                continue
            attributes[key] = value
        attributes["log.logger"] = record.name
        if record.pathname:
            attributes["code.filepath"] = record.pathname
        if record.lineno:
            attributes["code.lineno"] = record.lineno
        if record.funcName:
            attributes["code.function"] = record.funcName
        if record.threadName and record.threadName != "MainThread":
            attributes["thread.name"] = record.threadName
        return attributes

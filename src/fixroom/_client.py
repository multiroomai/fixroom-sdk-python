"""The client: loggers, the bounded queue, the sending thread, dedupe, and the
hooks into the interpreter (uncaught exceptions, exit, fork)."""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import platform
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import weakref
from collections import OrderedDict, deque
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Callable, Deque, Dict, Iterator, List, Mapping, Optional, Set, Tuple, Type, Union

from ._context import current_context
from ._serialize import MAX_STRING, describe_exception, normalize, prepare_attributes, safe_str
from ._version import __version__

SDK_NAME = "fixroom-python"
SDK_VERSION = __version__

LEVELS = ("trace", "debug", "info", "warn", "error", "fatal")
_ALIASES = {"warning": "warn", "critical": "fatal", "err": "error", "exception": "error"}
_RANK = {name: index for index, name in enumerate(LEVELS)}

REQUEST_TIMEOUT = 10.0
MAX_BACKOFF = 60.0
EXIT_FLUSH = 2.0
DEDUPE_WINDOW = 60.0
#: Distinct errors tracked for dedupe; past it the oldest is reported and forgotten.
MAX_REPEAT_KEYS = 200
#: What the API accepts in one body.
MAX_BODY_BYTES = 1_000_000
MAX_RECORDS_PER_BODY = 1000
#: A message is not an attribute, but one huge message must not make a batch unsendable.
MAX_MESSAGE = MAX_STRING * 4
#: Set on an exception once it is reported. Exceptions cannot be weakly
#: referenced, and holding them strongly would keep their frames alive.
_REPORTED = "__fixroom_reported__"

Record = Dict[str, Any]
BeforeSend = Callable[[Record], Optional[Record]]
ExcInfo = Tuple[Optional[Type[BaseException]], Optional[BaseException], Optional[TracebackType]]

# Records logged by a thread that is inside the SDK (sending, running
# before_send) are dropped: a logging handler that logs while Fixroom sends
# would otherwise feed itself forever.
_local = threading.local()


def _busy() -> bool:
    return getattr(_local, "busy", 0) > 0


@contextlib.contextmanager
def inside_sdk() -> Iterator[None]:
    _local.busy = getattr(_local, "busy", 0) + 1
    try:
        yield
    finally:
        _local.busy -= 1


def level_name(level: Any) -> Optional[str]:
    """``"warning"`` → ``"warn"``; ``None`` for anything that is not a level."""
    if not isinstance(level, str):
        return None
    name = level.strip().lower()
    name = _ALIASES.get(name, name)
    return name if name in _RANK else None


def _now_ms() -> int:
    return int(time.time() * 1000)


def _already_reported(error: Any) -> bool:
    try:
        return bool(getattr(error, _REPORTED, False))
    except Exception:
        return False


def _mark_reported(error: Any) -> None:
    try:
        setattr(error, _REPORTED, True)
    except Exception:
        pass


def _exception_from(exc_info: Any) -> Tuple[Optional[BaseException], Optional[TracebackType]]:
    """An exception and its traceback from what ``logging`` accepts as ``exc_info``."""
    if exc_info is None or exc_info is False:
        return None, None
    if isinstance(exc_info, BaseException):
        return exc_info, exc_info.__traceback__
    if isinstance(exc_info, tuple) and len(exc_info) == 3:
        return exc_info[1], exc_info[2]
    if exc_info is True:
        _, error, tb = sys.exc_info()
        return error, tb
    return None, None


def _fingerprint(record: Record) -> str:
    """What makes two errors "the same" for dedupe: level, type, message, and
    the top stack frame (in Python's rendering, the last ``File`` line)."""
    exception = record.get("exception") or {}
    frame = ""
    stacktrace = exception.get("stacktrace") if isinstance(exception, dict) else None
    if isinstance(stacktrace, str):
        for line in reversed(stacktrace.splitlines()):
            if line.lstrip().startswith('File "'):
                frame = line.strip()
                break
    kind = exception.get("type", "") if isinstance(exception, dict) else ""
    return "\0".join((str(record.get("level")), str(kind), str(record.get("message")), frame))


def _user_attributes(user: Mapping[str, Any]) -> Dict[str, Any]:
    output: Dict[str, Any] = {}
    for key, value in user.items():
        if value is None:
            continue
        name = "user.name" if key == "username" else f"user.{key}"
        output[name] = str(value) if key == "id" else value
    normalized = normalize(output)
    return normalized if isinstance(normalized, dict) else {}


def _merge(attributes: Optional[Mapping[str, Any]], fields: Mapping[str, Any]) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    if attributes:
        try:
            merged.update(attributes)
        except Exception:
            pass
    merged.update(fields)
    return merged


@dataclass(frozen=True)
class FeedbackResult:
    """Whether Fixroom took the feedback: the ticket's id, or why not."""

    ok: bool
    id: Optional[str] = None
    status: Optional[int] = None
    error: Optional[str] = None

    def __bool__(self) -> bool:
        return self.ok


@dataclass(frozen=True)
class ClientStats:
    """``repeated``: errors held back by dedupe (sent as one record per window)."""

    queued: int
    sent: int
    dropped: int
    failed: int
    repeated: int


class Logger:
    """Logs with a set of attributes attached. ``child()`` makes one that adds more.

    A logger finds its client each time it logs, so ``fixroom.child()`` made at
    the top of a module, before ``fixroom.init()`` ran, still logs afterwards.
    """

    def __init__(self, resolve: Callable[[], Optional["FixroomClient"]], bound: Optional[Dict[str, Any]] = None) -> None:
        self._resolve = resolve
        self._bound: Dict[str, Any] = bound or {}

    def trace(self, message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
        self.log("trace", message, attributes, **fields)

    def debug(self, message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
        self.log("debug", message, attributes, **fields)

    def info(self, message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
        self.log("info", message, attributes, **fields)

    def warn(self, message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
        self.log("warn", message, attributes, **fields)

    warning = warn

    def error(self, message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
        self.log("error", message, attributes, **fields)

    def fatal(self, message: Any, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
        self.log("fatal", message, attributes, **fields)

    critical = fatal

    def log(
        self,
        level: str,
        message: Any,
        attributes: Optional[Mapping[str, Any]] = None,
        *,
        event: Optional[str] = None,
        trace_id: Optional[str] = None,
        span_id: Optional[str] = None,
        exc_info: Any = None,
        **fields: Any,
    ) -> None:
        """One record. Keyword arguments other than ``event``, ``trace_id``,
        ``span_id`` and ``exc_info`` are attributes. An exception passed as the
        message, or among the attributes, becomes the record's exception;
        ``exc_info=True`` attaches the one being handled, as in ``logging``."""
        try:
            name = level_name(level) or "info"
            if isinstance(message, BaseException):
                self.capture_exception(message, _merge(attributes, fields), level=name)
                return
            client = self._resolve()
            if client is None:
                return
            prepared, exception, _ = prepare_attributes(_merge(self._bound, _merge(attributes, fields)))
            error, tb = _exception_from(exc_info)
            if error is not None:
                exception = describe_exception(error, tb)
            record: Record = {"timestamp": _now_ms(), "level": name, "message": safe_str(message)[:MAX_MESSAGE]}
            if prepared:
                record["attributes"] = prepared
            if exception:
                record["exception"] = exception
            _add_extra(record, event, trace_id, span_id)
            client._enqueue(record)
        except Exception:
            # Logging never raises into the app.
            pass

    def capture_exception(
        self,
        exc: Any = None,
        attributes: Optional[Mapping[str, Any]] = None,
        level: str = "error",
        **fields: Any,
    ) -> None:
        """An exception with its traceback, like Sentry's ``capture_exception``.
        With no argument, the exception being handled (``sys.exc_info()``).
        The same exception object is reported once, so a middleware, a
        framework signal and the crash hook that all see it send one record."""
        try:
            tb: Optional[TracebackType] = None
            if exc is None:
                _, exc, tb = sys.exc_info()
                if exc is None:
                    return
            elif isinstance(exc, tuple) and len(exc) == 3:
                _, exc, tb = exc
                if exc is None:
                    return
            if isinstance(exc, BaseException) and _already_reported(exc):
                return
            client = self._resolve()
            if client is None:
                return
            exception = describe_exception(exc, tb)
            prepared, _, _ = prepare_attributes(_merge(self._bound, _merge(attributes, fields)))
            message = f"{exception['type']}: {exception['message']}" if exception.get("message") else exception["type"]
            record: Record = {"timestamp": _now_ms(), "level": level_name(level) or "error", "message": message[:MAX_MESSAGE]}
            if prepared:
                record["attributes"] = prepared
            record["exception"] = exception
            record["event"] = "exception"
            if client._enqueue(record) and isinstance(exc, BaseException):
                _mark_reported(exc)
        except Exception:
            pass

    def emit(
        self,
        level: str,
        message: Any,
        *,
        timestamp: Optional[float] = None,
        attributes: Optional[Mapping[str, Any]] = None,
        exception: Any = None,
        event: Optional[str] = None,
        trace_id: Optional[str] = None,
        span_id: Optional[str] = None,
    ) -> bool:
        """A record built elsewhere (a ``logging`` handler, another logger's
        adapter), with its own time (milliseconds) and exception. ``exception``
        is an exception object, an ``exc_info`` tuple, or an already described
        ``{type, message, stacktrace}``. An exception object is then counted as
        reported. Returns whether the record was taken."""
        try:
            client = self._resolve()
            if client is None:
                return False
            prepared, lifted, _ = prepare_attributes(_merge(self._bound, attributes or {}))
            described: Optional[Dict[str, str]] = None
            error: Optional[BaseException] = None
            if isinstance(exception, dict):
                described = {str(k): safe_str(v) for k, v in exception.items() if v is not None}
            elif exception is not None:
                error, tb = _exception_from(exception)
                if error is not None:
                    described = describe_exception(error, tb)
            described = described or lifted
            when = timestamp if isinstance(timestamp, (int, float)) and timestamp == timestamp and timestamp > 0 else None
            record: Record = {"timestamp": int(when) if when else _now_ms(), "level": level_name(level) or "info", "message": safe_str(message)[:MAX_MESSAGE]}
            if prepared:
                record["attributes"] = prepared
            if described:
                record["exception"] = described
            _add_extra(record, event, trace_id, span_id)
            taken = client._enqueue(record)
            if taken and error is not None:
                _mark_reported(error)
            return taken
        except Exception:
            return False

    def child(self, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> "Logger":
        """A logger that adds these attributes to everything it logs, e.g. ``{"job.id": job.id}``."""
        normalized = normalize(_merge(attributes, fields))
        added = normalized if isinstance(normalized, dict) else {}
        return Logger(self._resolve, {**self._bound, **added})


def _add_extra(record: Record, event: Optional[str], trace_id: Optional[str], span_id: Optional[str]) -> None:
    if event:
        record["event"] = str(event)
    if trace_id:
        record["traceId"] = str(trace_id)
    if span_id:
        record["spanId"] = str(span_id)


class FixroomClient(Logger):
    """Sends records to one Fixroom project. Most apps use ``fixroom.init()``,
    which makes one and points the ``fixroom.*`` shortcuts at it."""

    def __init__(
        self,
        key: Optional[str] = None,
        host: Optional[str] = None,
        *,
        service: Optional[str] = None,
        environment: Optional[str] = None,
        release: Optional[str] = None,
        resource: Optional[Mapping[str, Any]] = None,
        attributes: Optional[Mapping[str, Any]] = None,
        min_level: str = "debug",
        capture_errors: bool = True,
        flush_interval: float = 2.0,
        max_batch_size: int = 50,
        max_queue_size: int = 1000,
        dedupe: Union[bool, float] = True,
        before_send: Optional[BeforeSend] = None,
        enabled: bool = True,
        debug: bool = False,
    ) -> None:
        super().__init__(self._self, {})
        self._debug_enabled = bool(debug)
        self._warned: Set[str] = set()
        self._key = (key or "").strip()
        base = (host or "").strip().rstrip("/")
        self._endpoint = f"{base}/api/sdk/v1/logs"
        self._feedback_endpoint = f"{base}/api/sdk/v1/feedback"
        self._enabled = bool(enabled) and bool(self._key and base)
        if enabled and not self._enabled:
            self._warn_once("config", "`key` and `host` are required; the SDK is disabled.")
        elif self._enabled and not base.lower().startswith(("http://", "https://")):
            self._enabled = False
            self._warn_once("config", f"`host` must start with http:// or https:// (got {base!r}); the SDK is disabled.")

        minimum = level_name(min_level)
        if minimum is None:
            self._warn_once("level", f"unknown min_level {min_level!r}; using debug.")
            minimum = "debug"
        self._min_rank = _RANK[minimum]
        self._capture_errors = bool(capture_errors)
        self._flush_interval = max(0.01, float(flush_interval))
        self._max_batch = min(max(1, int(max_batch_size)), MAX_RECORDS_PER_BODY)
        self._max_queue = max(1, int(max_queue_size))
        if dedupe is True:
            self._dedupe_window = DEDUPE_WINDOW
        elif dedupe is False or dedupe is None:
            self._dedupe_window = 0.0
        else:
            self._dedupe_window = max(0.0, float(dedupe))
        self._before_send = before_send

        self._resource: Dict[str, Any] = {}
        if service:
            self._resource["service.name"] = service
        if environment:
            self._resource["deployment.environment"] = environment
        if release:
            self._resource["service.version"] = release
        self._resource.update(_runtime_resource())
        if resource:
            extra = normalize(dict(resource))
            if isinstance(extra, dict):
                self._resource.update(extra)

        context = normalize(dict(attributes)) if attributes else {}
        # Init attributes live in the context rather than in the bound
        # attributes, so loggers made before init and crash reports carry them.
        self._context: Dict[str, Any] = context if isinstance(context, dict) else {}
        self._user: Dict[str, Any] = {}

        self._pid = os.getpid()
        self._reset_state()
        self._stopped = False
        self._counters = {"sent": 0, "dropped": 0, "failed": 0, "repeated": 0}

        if self._enabled:
            _register(self)
            if self._capture_errors:
                _install_error_hooks()
            self._debug(f"sending to {self._endpoint}")

    def _self(self) -> "FixroomClient":
        return self

    def _reset_state(self) -> None:
        """The locks, queue and thread: made at start, and again in a forked child,
        where a lock the parent's sending thread held would stay locked forever."""
        self._cond = threading.Condition(threading.RLock())
        self._send_lock = threading.Lock()
        self._queue: Deque[Record] = deque()
        self._first_at = 0.0
        self._retry_at = 0.0
        self._backoff = 0.0
        self._repeats: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._thread: Optional[threading.Thread] = None

    # ── public surface ─────────────────────────────────────────────────────

    @property
    def enabled(self) -> bool:
        return self._enabled and not self._stopped

    @property
    def resource(self) -> Dict[str, Any]:
        return dict(self._resource)

    @property
    def stats(self) -> ClientStats:
        with self._cond:
            queued = len(self._queue)
            counters = dict(self._counters)
        return ClientStats(queued=queued, **counters)

    def set_user(self, user: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
        """Who is using the app, on every record from now on (``user.id``,
        ``user.email``, ``user.name`` from ``username``, ``user.<key>``).
        ``None`` (or no argument) after they sign out. Keep it to what you need
        to find their errors: these are stored with the logs."""
        data = _merge(user, fields) if (user or fields) else None
        self._user = _user_attributes(data) if data else {}

    def set_attributes(self, attributes: Optional[Mapping[str, Any]] = None, **fields: Any) -> None:
        """Adds attributes to every record from now on. A ``None`` value removes one."""
        updated = dict(self._context)
        for key, value in _merge(attributes, fields).items():
            if value is None:
                updated.pop(str(key), None)
            else:
                updated[str(key)] = normalize(value)
        self._context = updated

    def feedback(
        self,
        message: str,
        subject: Optional[str] = None,
        email: Optional[str] = None,
        name: Optional[str] = None,
    ) -> FeedbackResult:
        """Sends what a user wrote as a ticket in the key's project. What is
        queued is sent first, so the ticket finds the latest logs. The project
        must accept in-app feedback. Blocks for the request (10 s at most);
        never raises."""
        try:
            if not self.enabled:
                return FeedbackResult(False, error="The SDK is disabled.")
            text = message.strip() if isinstance(message, str) else ""
            if not text:
                return FeedbackResult(False, error="Feedback needs a message.")
            self.flush(5.0)
            payload: Dict[str, Any] = {"sdk": {"name": SDK_NAME, "version": SDK_VERSION}, "message": text}
            if subject:
                payload["subject"] = str(subject)
            if email:
                payload["email"] = str(email)
            if name:
                payload["name"] = str(name)
            payload["resource"] = self._resource
            payload["user"] = self._user
            with inside_sdk():
                status, body, _ = self._post(self._feedback_endpoint, _dumps(payload), REQUEST_TIMEOUT)
            answer = _json_object(body)
            if 200 <= status < 300 and answer.get("id"):
                return FeedbackResult(True, id=str(answer["id"]), status=status)
            error = answer.get("error")
            return FeedbackResult(False, status=status, error=str(error) if error else f"Fixroom answered {status}.")
        except _Unreachable as error:
            self._debug("Fixroom is unreachable; the feedback was not sent", error.__cause__)
            return FeedbackResult(False, error="Fixroom is unreachable.")
        except Exception as error:
            self._debug("the feedback was not sent", error)
            return FeedbackResult(False, error="The feedback could not be sent.")

    def flush(self, timeout: Optional[float] = 5.0) -> bool:
        """Sends everything queued, in this thread. Returns True when the queue
        is empty; False when Fixroom asked to wait (kept for a retry) or
        ``timeout`` seconds passed. Never raises."""
        if not self._enabled:
            return True
        try:
            self._check_fork()
            deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
            if timeout is None:
                acquired = self._send_lock.acquire()
            elif timeout <= 0:
                acquired = self._send_lock.acquire(blocking=False)
            else:
                acquired = self._send_lock.acquire(timeout=timeout)
            if not acquired:
                return False
            try:
                return self._drain(deadline)
            finally:
                self._send_lock.release()
                with self._cond:
                    self._cond.notify_all()
        except Exception as error:
            self._debug("flush failed", error)
            return False

    def shutdown(self, timeout: Optional[float] = 5.0) -> bool:
        """Sends what is pending (dedupe counts too), then stops: later records
        are ignored and the sending thread ends. Returns whether the queue was
        emptied."""
        if self._stopped:
            return True
        self._report_all_repeats()
        emptied = self.flush(timeout)
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
        _unregister(self)
        return emptied

    close = shutdown

    # ── taking records ─────────────────────────────────────────────────────

    def _enqueue(self, record: Record) -> bool:
        """Called by every logger. False when the record was not taken."""
        if not self._enabled or self._stopped or _busy():
            return False
        if _RANK.get(record.get("level", "info"), 2) < self._min_rank:
            return False
        self._check_fork()
        # The record's own attributes win, then the request's, then
        # set_attributes(), then the user.
        attributes: Dict[str, Any] = {}
        attributes.update(self._user)
        attributes.update(self._context)
        context = current_context()
        if context:
            attributes.update(context)
        own = record.get("attributes")
        if own:
            attributes.update(own)
        if attributes:
            record["attributes"] = attributes
        if self._is_repeat(record):
            return True
        self._accept(record)
        return True

    def _accept(self, record: Record) -> None:
        final: Any = record
        if self._before_send is not None:
            with inside_sdk():
                try:
                    final = self._before_send(record)
                except Exception as error:
                    self._debug("before_send raised; the record is sent unchanged", error)
                    final = record
        if not final:
            return
        if not isinstance(final, dict):
            try:
                final = dict(final)
            except Exception:
                return
        overflow = False
        with self._cond:
            if self._stopped:
                return
            if not self._queue:
                self._first_at = time.monotonic()
            self._queue.append(final)
            while len(self._queue) > self._max_queue:
                self._queue.popleft()
                self._counters["dropped"] += 1
                overflow = True
            if len(self._queue) == 1 or len(self._queue) >= self._max_batch:
                self._cond.notify_all()
        if overflow:
            self._warn_once("queue", f"the queue is full ({self._max_queue}); the oldest records are being dropped.")
        self._ensure_worker()

    # ── dedupe ─────────────────────────────────────────────────────────────

    def _is_repeat(self, record: Record) -> bool:
        """True when the record repeats an error already sent in this window; it is counted instead."""
        if not self._dedupe_window or _RANK.get(record.get("level", ""), 0) < _RANK["error"]:
            return False
        key = _fingerprint(record)
        now = time.monotonic()
        report: List[Record] = []
        with self._cond:
            seen = self._repeats.get(key)
            if seen is not None and now < seen["until"]:
                seen["count"] += 1
                self._counters["repeated"] += 1
                if seen["count"] == 1:
                    # The sending thread now has a window end to wait for.
                    self._cond.notify_all()
                return True
            if seen is not None:
                del self._repeats[key]
                if seen["count"]:
                    report.append(self._repeat_record(seen))
            if len(self._repeats) >= MAX_REPEAT_KEYS:
                _, oldest = self._repeats.popitem(last=False)
                if oldest["count"]:
                    report.append(self._repeat_record(oldest))
            snapshot = dict(record)
            if isinstance(record.get("attributes"), dict):
                snapshot["attributes"] = dict(record["attributes"])
            self._repeats[key] = {"until": now + self._dedupe_window, "count": 0, "record": snapshot}
        self._ensure_worker()
        for repeated in report:
            self._accept(repeated)
        return False

    def _repeat_record(self, seen: Dict[str, Any]) -> Record:
        record = dict(seen["record"])
        record["timestamp"] = _now_ms()
        record["attributes"] = {
            **(record.get("attributes") or {}),
            "log.repeated": seen["count"],
            "log.repeated_window_ms": int(self._dedupe_window * 1000),
        }
        return record

    def _due_repeats(self, now: float) -> List[Record]:
        """Called with the lock held: the windows that ended, as records to send."""
        due: List[Record] = []
        for key, seen in list(self._repeats.items()):
            if seen["until"] <= now:
                del self._repeats[key]
                if seen["count"]:
                    due.append(self._repeat_record(seen))
        return due

    def _next_repeat_wait(self, now: float) -> Optional[float]:
        ends = [seen["until"] for seen in self._repeats.values() if seen["count"]]
        return max(0.0, min(ends) - now) if ends else None

    def _report_all_repeats(self) -> None:
        with self._cond:
            pending = [self._repeat_record(seen) for seen in self._repeats.values() if seen["count"]]
            self._repeats.clear()
        for record in pending:
            self._accept(record)

    # ── sending ────────────────────────────────────────────────────────────

    def _ensure_worker(self) -> None:
        with self._cond:
            if self._stopped or (self._thread is not None and self._thread.is_alive()):
                return
            thread = threading.Thread(target=self._run, name="fixroom-sender", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                # The interpreter is shutting down: the exit hook flushes in its own thread.
                return
            self._thread = thread

    def _run(self) -> None:
        """The sending thread: one batch every flush_interval, or as soon as
        max_batch_size records wait, and the ends of dedupe windows."""
        _local.busy = 1
        cond = self._cond
        while True:
            due: List[Record] = []
            send = False
            with cond:
                while True:
                    if self._stopped or cond is not self._cond:
                        return
                    now = time.monotonic()
                    due = self._due_repeats(now)
                    if due:
                        break
                    wait = self._next_repeat_wait(now)
                    if self._queue:
                        if now < self._retry_at:
                            until_send = self._retry_at - now
                        elif len(self._queue) >= self._max_batch or now >= self._first_at + self._flush_interval:
                            send = True
                            break
                        else:
                            until_send = self._first_at + self._flush_interval - now
                        wait = until_send if wait is None else min(wait, until_send)
                    cond.wait(wait)
            if due:
                for record in due:
                    self._accept(record)
                continue
            if send:
                with self._send_lock:
                    self._drain(None)

    def _drain(self, deadline: Optional[float]) -> bool:
        """Sends batches until the queue is empty (True), Fixroom asks to wait,
        or the deadline passes (False). The caller holds the send lock."""
        with inside_sdk():
            while True:
                with self._cond:
                    if not self._queue:
                        return True
                    if time.monotonic() < self._retry_at:
                        return False
                    count = min(len(self._queue), self._max_batch)
                    batch = [self._queue.popleft() for _ in range(count)]
                body, used = self._body(batch)
                if used < len(batch):
                    # Over the API's body limit: the rest waits for the next batch.
                    with self._cond:
                        self._queue.extendleft(reversed(batch[used:]))
                    batch = batch[:used]
                if body is None:
                    with self._cond:
                        self._counters["failed"] += len(batch)
                    self._warn_once("encode", f"{len(batch)} record(s) could not be encoded as JSON and were dropped.")
                    continue
                remaining = REQUEST_TIMEOUT if deadline is None else min(REQUEST_TIMEOUT, max(0.1, deadline - time.monotonic()))
                outcome = self._send(body, len(batch), remaining)
                if outcome == "retry":
                    with self._cond:
                        # Back to the front, in order, within the queue's bound.
                        self._queue.extendleft(reversed(batch))
                        while len(self._queue) > self._max_queue:
                            self._queue.pop()
                            self._counters["dropped"] += 1
                        self._first_at = time.monotonic()
                    return False
                if deadline is not None and time.monotonic() >= deadline:
                    with self._cond:
                        return not self._queue

    def _body(self, batch: List[Record]) -> Tuple[Optional[bytes], int]:
        count = len(batch)
        while True:
            try:
                body = _dumps({"sdk": {"name": SDK_NAME, "version": SDK_VERSION}, "resource": self._resource, "logs": batch[:count]})
            except Exception:
                return None, count
            if len(body) <= MAX_BODY_BYTES or count == 1:
                return body, count
            count = (count + 1) // 2

    def _send(self, body: bytes, count: int, timeout: float) -> str:
        try:
            status, raw, headers = self._post(self._endpoint, body, timeout)
        except _Unreachable as error:
            self._debug("Fixroom is unreachable; will retry", error.__cause__)
            self._back_off()
            return "retry"
        if 200 <= status < 300:
            answer = _json_object(raw)
            accepted = answer.get("accepted")
            dropped = answer.get("dropped")
            with self._cond:
                self._counters["sent"] += accepted if isinstance(accepted, int) else count
                self._counters["dropped"] += dropped if isinstance(dropped, int) else 0
                self._backoff = 0.0
                self._retry_at = 0.0
            self._debug(f"sent {count} record(s)")
            return "ok"
        if status == 429 or status >= 500:
            self._back_off(_retry_after(headers))
            self._debug(f"Fixroom answered {status}; will retry")
            return "retry"
        # 400, 401, 413: sending it again would get the same answer.
        with self._cond:
            self._counters["failed"] += count
        detail = _json_object(raw).get("error")
        suffix = f": {detail}" if detail else ""
        self._warn_once(f"status-{status}", f"Fixroom refused {count} record(s) ({status}){suffix}")
        return "dropped"

    def _post(self, url: str, body: bytes, timeout: float) -> Tuple[int, bytes, Any]:
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._key}",
                "User-Agent": f"{SDK_NAME}/{SDK_VERSION}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read(65536), response.headers
        except urllib.error.HTTPError as error:
            try:
                raw = error.read(65536)
            except Exception:
                raw = b""
            finally:
                error.close()
            return error.code, raw, error.headers
        except Exception as error:
            raise _Unreachable() from error

    def _back_off(self, seconds: Optional[float] = None) -> None:
        with self._cond:
            if seconds is not None and seconds > 0:
                self._backoff = seconds
            else:
                self._backoff = min(self._backoff * 2 if self._backoff else 1.0, MAX_BACKOFF)
            self._retry_at = time.monotonic() + self._backoff

    # ── process lifecycle ──────────────────────────────────────────────────

    def _check_fork(self) -> None:
        if os.getpid() != self._pid:
            self._after_fork()

    def _after_fork(self) -> None:
        """In a forked child (a gunicorn worker): fresh locks and thread, and an
        empty queue, since the parent sends the records it had."""
        old_pid, self._pid = self._pid, os.getpid()
        self._reset_state()
        if self._resource.get("process.pid") == old_pid:
            self._resource = {**self._resource, "process.pid": self._pid}

    def _warn_once(self, key: str, message: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        _stderr(f"[fixroom] {message}")

    def _debug(self, message: str, detail: Any = None) -> None:
        if self._debug_enabled:
            _stderr(f"[fixroom] {message}" + (f": {detail!r}" if detail is not None else ""))


class _Unreachable(Exception):
    """A request that got no HTTP answer (DNS, refused, timeout, TLS)."""


def _dumps(payload: Any) -> bytes:
    # ensure_ascii: a lone surrogate in a str would otherwise fail to encode.
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"), default=safe_str).encode("ascii")


def _json_object(raw: bytes) -> Dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _retry_after(headers: Any) -> Optional[float]:
    try:
        value = headers.get("Retry-After") if headers is not None else None
        seconds = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return seconds if seconds is not None and seconds > 0 else None


def _stderr(message: str) -> None:
    # Never the logging module: a FixroomHandler on the root logger would loop.
    try:
        stream = sys.stderr or sys.__stderr__
        if stream is not None:
            stream.write(message + "\n")
            stream.flush()
    except Exception:
        pass


def _runtime_resource() -> Dict[str, Any]:
    resource: Dict[str, Any] = {}
    try:
        resource["process.runtime.name"] = platform.python_implementation().lower()
        resource["process.runtime.version"] = platform.python_version()
    except Exception:
        pass
    resource["process.pid"] = os.getpid()
    try:
        resource["host.name"] = socket.gethostname()
    except Exception:
        pass
    return resource


# ── interpreter hooks, shared by every client ──────────────────────────────

_clients: "weakref.WeakSet[FixroomClient]" = weakref.WeakSet()
_registry_lock = threading.Lock()
_hooks_installed = False
_atexit_installed = False
_previous_excepthook: Optional[Callable[..., Any]] = None
_previous_threading_excepthook: Optional[Callable[..., Any]] = None


def _register(client: FixroomClient) -> None:
    global _atexit_installed
    with _registry_lock:
        _clients.add(client)
        if not _atexit_installed:
            atexit.register(_at_exit)
            _atexit_installed = True


def _unregister(client: FixroomClient) -> None:
    with _registry_lock:
        _clients.discard(client)


def _live_clients() -> List[FixroomClient]:
    with _registry_lock:
        return [client for client in _clients if client.enabled]


def _at_exit() -> None:
    """What is queued is sent within about 2 s of the interpreter exiting."""
    deadline = time.monotonic() + EXIT_FLUSH
    for client in _live_clients():
        try:
            client._report_all_repeats()
            client.flush(max(0.0, deadline - time.monotonic()))
        except Exception:
            pass


def _install_error_hooks() -> None:
    global _hooks_installed, _previous_excepthook, _previous_threading_excepthook
    with _registry_lock:
        if _hooks_installed:
            return
        _hooks_installed = True
        _previous_excepthook = sys.excepthook
        sys.excepthook = _excepthook
        _previous_threading_excepthook = threading.excepthook
        threading.excepthook = _threading_excepthook


def _excepthook(exc_type: Type[BaseException], exc: BaseException, tb: Optional[TracebackType]) -> None:
    """An uncaught exception in the main thread: report it as fatal, send what
    is queued (2 s at most), then let the previous hook print it as before."""
    try:
        if not issubclass(exc_type, KeyboardInterrupt):
            clients = [client for client in _live_clients() if client._capture_errors]
            for client in clients:
                client.capture_exception((exc_type, exc, tb), {"error.source": "sys.excepthook"}, level="fatal")
            deadline = time.monotonic() + EXIT_FLUSH
            for client in clients:
                client.flush(max(0.0, deadline - time.monotonic()))
    except Exception:
        pass
    previous = _previous_excepthook or sys.__excepthook__
    previous(exc_type, exc, tb)


def _threading_excepthook(args: Any) -> None:
    """An exception that ended a thread. The process goes on, so the sending
    thread delivers it; the previous hook still prints it."""
    try:
        if args.exc_type is not None and not issubclass(args.exc_type, SystemExit):
            thread = getattr(args, "thread", None)
            attributes: Dict[str, Any] = {"error.source": "threading.excepthook"}
            if thread is not None:
                attributes["thread.name"] = thread.name
            for client in _live_clients():
                if client._capture_errors:
                    client.capture_exception((args.exc_type, args.exc_value, args.exc_traceback), attributes, level="fatal")
    except Exception:
        pass
    previous = _previous_threading_excepthook or threading.__excepthook__
    previous(args)


def _after_fork_in_child() -> None:
    global _registry_lock
    _registry_lock = threading.Lock()
    for client in list(_clients):
        try:
            client._after_fork()
        except Exception:
            pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


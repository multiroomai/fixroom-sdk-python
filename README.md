# fixroom-sdk

Send logs and errors from Python apps to a Fixroom project, the way you would
with Sentry or PostHog. No OpenTelemetry, no dependencies: the standard
library only, on Python 3.9 and later.

```python
import fixroom

fixroom.init(
    key=os.environ["FIXROOM_KEY"],          # fxk_…, from Project → Logs Monitoring → Fixroom SDK
    host="https://fixroom.example.com",
    service="checkout-api",
    release=os.environ.get("GIT_SHA"),
)

fixroom.info("order placed", order_id=42)
fixroom.error("payment failed", {"order.id": 42, "err": error})  # an exception among the attributes becomes the exception

try:
    charge(order)
except Exception:
    fixroom.capture_exception(attributes={"order.id": 42})   # the exception being handled, with its traceback

log = fixroom.child(module="billing")    # bound attributes; fine before init()
log.warn("slow query", ms=1200)

fixroom.set_user(id=user.id, email=user.email)   # on every record from now on; set_user(None) on sign-out
fixroom.set_attributes(tenant="acme")            # likewise; tenant=None removes it
```

## What it does

- Batches records (50, or every 2 s) on one background thread and posts
  plain JSON to `<host>/api/sdk/v1/logs`. Logging only puts a record on a
  queue: it never waits for the network and never raises into your app.
- Retries with exponential backoff (1 s doubling to 60 s, or the
  `Retry-After` Fixroom sends) while Fixroom is unreachable or answers
  429/5xx, and holds at most `max_queue_size` records (default 1000),
  dropping the oldest and counting them. A 400/401/413 is not retried: the
  batch is dropped with one warning on stderr.
- Reports uncaught exceptions as `fatal` (`capture_errors`, default on), from
  the main thread (`sys.excepthook`) and from other threads
  (`threading.excepthook`), then hands them to the previous hook, so they
  are still printed and the exit code is unchanged. Ctrl-C is not reported.
- Sends what is queued when the interpreter exits (`atexit`, about 2 s at
  most).
- Sends the same error once a minute (`dedupe`). Repeats are counted and sent
  as one record with `log.repeated` when the minute ends, so an error in a
  loop cannot use up the key's rate limit. The same exception object is
  reported once, however many layers catch it: a middleware, a framework
  signal, `logger.exception()` and the crash hook that all see it send one
  record.
- Survives `os.fork()`: a gunicorn or uWSGI worker forked after `init()`
  gets its own sending thread and its own `process.pid`.
- Turns anything you log into JSON safely: `datetime`, `Decimal`, `UUID`,
  bytes, cycles, objects whose `__str__` raises. Strings are cut at 8192
  characters, nesting at 5 levels, and objects and lists at 50 entries.
- Adds the runtime to every batch: `process.runtime.name` (`cpython`,
  `pypy`), `process.runtime.version`, `process.pid` and `host.name`.

## Options

| Option | Default | |
| --- | --- | --- |
| `key` | `FIXROOM_KEY` | The project's SDK key (`fxk_…`). |
| `host` | `FIXROOM_HOST` | Fixroom's URL. |
| `service` | `FIXROOM_SERVICE`, else the key's name | `service.name` for grouping. |
| `environment` | `FIXROOM_ENVIRONMENT`, else the key's environment | `deployment.environment`. |
| `release` | `FIXROOM_RELEASE` | `service.version`. |
| `resource` | | More attributes sent once per batch. |
| `attributes` | | Attributes on every record. |
| `min_level` | `"debug"` | `trace` … `fatal` (`warning` and `critical` work too). |
| `capture_errors` | `True` | Uncaught exceptions in the main thread and in threads. |
| `flush_interval` | `2.0` | Seconds a record may wait before its batch is sent. |
| `max_batch_size` | `50` | A batch is sent at once when it reaches this size. |
| `max_queue_size` | `1000` | Records held while Fixroom is unreachable. |
| `dedupe` | `True` | `False`, or a window in seconds (default 60) for `error` and `fatal` records. |
| `before_send` | | `def before_send(record: dict) -> dict \| None`, to redact or drop. |
| `enabled` | `True` | `False` makes every call a no-op, e.g. in tests. |
| `debug` | `False` | Print what the SDK is doing on stderr. |

Without a key and a host, `init()` returns a client that does nothing, with
one warning, so an app runs the same where Fixroom is not configured.

## Logging

Every level takes a message, an optional dict of attributes, and attributes
as keyword arguments:

```python
fixroom.trace("cache miss", key=key)
fixroom.debug("…"); fixroom.info("…"); fixroom.warn("…")   # warning() too
fixroom.error("job failed", {"job.id": job.id})
fixroom.fatal("cannot start", exc_info=True)                # attaches the exception being handled
fixroom.info("checkout done", event="checkout.completed", trace_id=trace_id, span_id=span_id)
```

`event`, `trace_id`, `span_id` and `exc_info` are the record's own fields;
every other keyword is an attribute. A record's own attributes win over the
logger's `child()` attributes, which win over `set_attributes()`, which win
over the user.

`fixroom.with_context(...)` puts attributes on every record logged inside
the block, however deep, including threads started with
`contextvars.copy_context()` and `await`ed code. The framework integrations
use it for `request.id`:

```python
with fixroom.with_context({"job.id": job.id}):
    run(job)
```

## The logging module

Send what your app already logs with the standard `logging` module:

```python
import logging
from fixroom.logging import FixroomHandler

logging.getLogger().addHandler(FixroomHandler(level=logging.INFO))

log = logging.getLogger(__name__)
log.warning("slow query", extra={"db.ms": 1200})   # extra fields become attributes
log.exception("charge failed")                      # the traceback becomes the exception
```

Or with `dictConfig`:

```python
LOGGING = {
    "version": 1,
    "handlers": {"fixroom": {"class": "fixroom.logging.FixroomHandler", "level": "INFO"}},
    "root": {"handlers": ["fixroom"], "level": "INFO"},
}
```

The message is `record.getMessage()`. DEBUG maps to `debug`, INFO to `info`,
WARNING to `warn`, ERROR to `error` and CRITICAL to `fatal`. Each record
carries `log.logger` (the logger's name) and its code location
(`code.filepath`, `code.lineno`, `code.function`). The handler finds the
client when a record arrives, so it can be configured before `init()` runs;
records before that are dropped. Records logged while the SDK is sending, and
records from loggers named `fixroom.*`, are never sent, so the handler cannot
feed itself.

## FastAPI and Starlette

```python
from fastapi import FastAPI
from fixroom.asgi import FixroomMiddleware

app = FastAPI()
app.add_middleware(FixroomMiddleware, ignore=lambda method, path: path == "/health")
```

`FixroomMiddleware` is plain ASGI, so it also works with Starlette, Litestar,
Quart and Django's ASGI handler. Each request gets a `request.id` (the
caller's `X-Request-ID` when it is a sensible one, and answered in the same
header), carried by every record logged while it is handled. When the
request finishes it writes one `http.request` record, `GET /orders/{id} 200`,
with `http.request.method`, `url.path` (never the query string),
`http.route`, `http.response.status_code` and
`http.server.request.duration_ms`: 5xx as `error`, 4xx as `warn`, the rest as
`info`. An unhandled exception is reported with the request's attributes,
then raised on, so the server still answers 500. `ignore(method, path)`
leaves requests out of request logging; their errors are still reported.

## Flask

```python
import fixroom.flask
from flask import Flask

app = Flask(__name__)
fixroom.flask.init_app(app, ignore=lambda method, path: path == "/health")
```

Flask answers an unhandled exception with its own 500 page, so the exception
never leaves the app: `init_app` listens for `got_request_exception` to
report it, and wraps `app.wsgi_app` for the request id and the request log,
named after the matched rule (`GET /orders/<int:id> 200`).

Any other WSGI app (Bottle, Falcon, Pyramid) wraps itself:

```python
from fixroom.wsgi import FixroomMiddleware

app.wsgi_app = FixroomMiddleware(app.wsgi_app)   # Flask without init_app: no exceptions, no route
application = FixroomMiddleware(application)     # a plain WSGI callable
```

## Django

In `settings.py`:

```python
FIXROOM = {
    "key": os.environ["FIXROOM_KEY"],
    "host": "https://fixroom.example.com",
    "service": "web",
    "ignore": lambda method, path: path == "/health/",   # optional
}

MIDDLEWARE = [
    "fixroom.django.FixroomMiddleware",   # first, so it sees every request
    # …
]

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"fixroom": {"class": "fixroom.logging.FixroomHandler", "level": "INFO"}},
    "root": {"handlers": ["fixroom"], "level": "INFO"},
}
```

The middleware calls `fixroom.init(**FIXROOM)` the first time Django loads
it, unless your code already called `fixroom.init()`. Without a `FIXROOM`
setting it reads `FIXROOM_KEY`, `FIXROOM_HOST` and the other `FIXROOM_*`
variables. Every option of `init()` can go in the dict, and so can the
middleware's own: `ignore` (a function or its dotted path), `log_requests`,
`request_id_header` and `set_response_header`.

It works for sync and async views. Requests are logged with the URL pattern
(`GET /orders/<int:id>/ 200`), and `request.fixroom_request_id` holds the
request's id. Exceptions that become a 500 are reported once, through
`process_exception` and Django's `got_request_exception` signal (which also
catches exceptions raised in other middleware). `Http404`,
`PermissionDenied` and the other exceptions Django answers with a 4xx are
not reported. Django's own "Internal Server Error" log line still reaches
the handler, without the exception attached a second time.

## Feedback

Let users report a problem from inside the app, and it arrives in Fixroom's
Tickets Room linked to the latest logs:

```python
result = fixroom.feedback(form.message, subject="Wrong total", email=form.email, name=form.name)
if not result.ok:
    show_error(result.error)
```

What is queued is sent first. The ticket carries the resource (service,
release) and the user from `set_user()`. `feedback()` waits for Fixroom's
answer (10 s at most), never raises, and returns a `FeedbackResult`: `ok`
and `id`, or `ok=False` with `status` and `error`. The project must accept
in-app feedback first (Project Settings → Tickets Room → In-app feedback).
Each key may open 30 tickets an hour (`FIXROOM_FEEDBACK_MAX_PER_HOUR` on the
Fixroom host); past that, the answer is 429.

## Flushing, serverless and shutdown

`fixroom.flush(timeout=5.0)` sends what is queued in the calling thread and
returns `True` when nothing is left. `fixroom.shutdown(timeout=5.0)` sends
what is pending, dedupe counts included, then stops the client.

A function runtime (AWS Lambda, Google Cloud Functions, Azure Functions)
freezes the process once the handler returns, before the next batch. Wrap
the handler so what it logged goes first; an exception it raises is
reported, then raised on:

```python
@fixroom.with_flush
def handler(event, context):
    ...
```

It works on `async def` handlers too. In a Celery or RQ worker, call
`fixroom.flush()` at the end of a task if the worker may be stopped right
after it.

## Keys

A key belongs to one Fixroom project, and it alone decides where records are
stored. It can only add logs to that project, under its rate limit. Keep it
in the environment rather than in the code, and rotate it from the project's
Logs Monitoring tab if it leaks; the old key stops at once.

## Install

Not on PyPI. Every Fixroom serves the SDK it was built with at
`<FIXROOM_PUBLIC_URL>/sdk/fixroom_sdk-<version>-py3-none-any.whl`, so an app
installs it with one command (the project's Logs Monitoring tab → Setup
guide shows them with the address filled in):

```sh
pip install https://fixroom.example.com/sdk/fixroom_sdk-0.1.1-py3-none-any.whl
uv add https://fixroom.example.com/sdk/fixroom_sdk-0.1.1-py3-none-any.whl
poetry add https://fixroom.example.com/sdk/fixroom_sdk-0.1.1-py3-none-any.whl
```

In `requirements.txt`:

```
fixroom-sdk @ https://fixroom.example.com/sdk/fixroom_sdk-0.1.1-py3-none-any.whl
```

The package is `fixroom-sdk`; you import `fixroom`. A newer SDK gets a new
address, and the old one keeps working, so a lockfile keeps installing the
same build.

### Releasing a version

`npm run sdk:pack` (from the Fixroom checkout) builds the wheel into
`api/internal/api/assets/sdk/`, and `fixroom-api` embeds it. Bump `version`
in `pyproject.toml` and `src/fixroom/_version.py` together whenever the SDK
changes: a version's wheel must never change once apps have installed it.

### Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The framework tests are skipped unless FastAPI (with httpx), Flask and
Django are installed; to run them:

```sh
python3 -m venv .venv && .venv/bin/pip install fastapi starlette httpx flask django
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

## Wire format

Other languages can post the same body:

```sh
curl -X POST https://fixroom.example.com/api/sdk/v1/logs \
  -H 'Authorization: Bearer fxk_…' -H 'Content-Type: application/json' \
  -d '{"resource":{"service.name":"worker"},"logs":[{"level":"error","message":"job failed","attributes":{"job":"sync"},"exception":{"type":"TimeoutError","message":"timeout","stacktrace":"…"}}]}'
```

`proto/sdk.md` in the Fixroom repository is the contract every Fixroom SDK
follows.

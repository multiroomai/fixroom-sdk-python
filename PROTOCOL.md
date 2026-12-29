# Fixroom SDK protocol

What every Fixroom SDK sends to a Fixroom host and how it behaves. The SDKs
live in their own repositories, and this file is the same in each:

| Language | Repository | Package |
| --- | --- | --- |
| JavaScript / TypeScript | [fixroom-sdk-js](https://github.com/multiroomai/fixroom-sdk-js) | `@fixroom/sdk` on npm |
| Python | [fixroom-sdk-python](https://github.com/multiroomai/fixroom-sdk-python) | `fixroom-sdk` on PyPI |
| PHP | [fixroom-sdk-php](https://github.com/multiroomai/fixroom-sdk-php) | `fixroom/sdk` on Packagist |
| Rust | [fixroom-sdk-rust](https://github.com/multiroomai/fixroom-sdk-rust) | `fixroom` on crates.io |
| Go | [fixroom-sdk-go](https://github.com/multiroomai/fixroom-sdk-go) | `github.com/multiroomai/fixroom-sdk-go` |

The JavaScript SDK is the reference; the others follow it. Anything else
that posts these bodies works the same way.

## Logs: `POST <host>/api/sdk/v1/logs`

Headers: `Content-Type: application/json`, `Authorization: Bearer <key>`.
The key is the project's SDK key (`fxk_…`); it alone decides the project.
(Only a browser puts `"key"` in the body instead.) Body, at most 1 MB and
1000 records:

```json
{
  "sdk": { "name": "fixroom-python", "version": "0.1.0" },
  "resource": {
    "service.name": "billing",
    "deployment.environment": "production",
    "service.version": "4f2c9e1",
    "process.runtime.name": "cpython",
    "process.runtime.version": "3.12.4",
    "process.pid": 4242,
    "host.name": "web-1"
  },
  "logs": [
    {
      "timestamp": 1760000000123,
      "level": "error",
      "message": "ValueError: bad amount",
      "attributes": { "order.id": "o_1", "user.id": "u_9" },
      "event": "exception",
      "traceId": "4bf92f3577b34da6a3ce929d0e0e4736",
      "spanId": "00f067aa0ba902b7",
      "exception": { "type": "ValueError", "message": "bad amount", "stacktrace": "Traceback (most recent call last):\n  …" }
    }
  ]
}
```

- `timestamp`: milliseconds since the Unix epoch (an ISO 8601 string also works).
- `level`: `trace`, `debug`, `info`, `warn`, `error` or `fatal`.
- `attributes`: a flat or nested JSON object; nested objects are flattened
  to dotted keys by the API. Keep values JSON: strings, numbers, booleans,
  arrays, objects. Cap strings at 8192 characters, nesting at 5 levels, 50
  keys or items per level, and turn anything else (dates, errors, cycles)
  into strings, never throwing.
- `exception`: for a captured error. `type` is the class name, `message` its
  message, `stacktrace` the language's own rendering of the trace (with
  chained causes appended as `Caused by: …`). `event` is then `"exception"`
  and `message` is `"<type>: <message>"`.
- `event`: an optional name for the kind of record; `http.request` for the
  request log lines the framework integrations write.
- `traceId`/`spanId`: optional, hex, when the app has a trace context.

Answers: `200 {"accepted": n, "dropped": m}` (`dropped`: over the key's rate
limit). `429` and `5xx`: retry later, honouring `Retry-After` (seconds).
`400`, `401`, `413`: sending again would get the same answer, so the batch
is dropped and the SDK warns once on stderr (or the language's logger).

## Feedback: `POST <host>/api/sdk/v1/feedback`

Same headers. Body:

```json
{
  "sdk": { "name": "fixroom-python", "version": "0.1.0" },
  "message": "The invoice page shows the wrong total",
  "subject": "Wrong total",
  "email": "ana@example.com",
  "name": "Ana",
  "resource": { "...": "the same resource as logs" },
  "user": { "user.id": "u_9", "user.email": "ana@example.com" }
}
```

Only `message` is required. Answers `201 {"id": "…"}`, or an error status
with `{"error": "…"}` (403 when the project does not accept feedback, 429
past the hourly cap). Send what is queued first, so the ticket finds the
latest logs. Never throws: return a result (ok + id, or the error).

## Behaviour every SDK has

- `init(key, host, …)` with options: `service`, `environment`, `release`,
  `resource` (more resource attributes), `attributes` (on every record),
  `min_level` (default `debug`), `capture_errors` (uncaught errors/panics,
  default on), `flush_interval` (2 s), `max_batch_size` (50),
  `max_queue_size` (1000), `dedupe` (default on, 60 s window),
  `before_send` (change or drop a record), `enabled` (default on; a no-op
  client when off or when key/host are missing, with one warning),
  `debug` (print what the SDK does).
- Logging: `trace`/`debug`/`info`/`warn`/`error`/`fatal(message,
  attributes)`, `capture_exception(error, attributes, level="error")`,
  `child(attributes)` (a logger that adds attributes to everything),
  `set_user({id, email, username, …})` (sent as `user.id`, `user.email`,
  `user.name`, `user.<key>` attributes; `None`/null clears it),
  `set_attributes(…)` (on every record from now on; a null value removes a
  key), `feedback(…)`, `flush(timeout)`, `shutdown/close(timeout)`.
- Logging never blocks on the network and never raises into the app.
  Records go into a bounded in-memory queue; a background worker (thread,
  goroutine) sends batches every `flush_interval` or as soon as
  `max_batch_size` records wait. Past `max_queue_size` the oldest records
  are dropped and counted. A network error, `429` or `5xx` keeps the batch
  for a retry with exponential backoff (1 s doubling to 60 s, or
  `Retry-After`). Request timeout 10 s.
- Dedupe: an `error` or `fatal` record with the same level, exception type,
  message and top stack frame as one sent in the last window is counted
  instead of sent; when the window ends one copy is sent with
  `log.repeated` (the count) and `log.repeated_window_ms` attributes.
- The same exception object is reported once, however many layers catch it.
- On exit (atexit, Drop of the init guard, shutdown function, `Close()`),
  what is queued is sent within about 2 s.
- Attribute precedence, lowest to highest: the user, `set_attributes`, the
  logger's `child()` attributes, the record's own attributes.
- Resource: `service.name`, `deployment.environment`, `service.version`
  from the options, plus the runtime (`process.runtime.name`,
  `process.runtime.version`, `process.pid`, `host.name`), then `resource`.
- `sdk.name` is `fixroom-<language>` (`fixroom-python`, `fixroom-php`,
  `fixroom-rust`, `fixroom-go`), `sdk.version` the package version.
- No telemetry about the SDK itself, and nothing sent anywhere but `host`.

## Distribution

Each SDK is released from its repository by pushing a `v<version>` tag,
which publishes it to its language's public registry (Go needs only the
tag). Every Fixroom host also serves the SDK versions it was built with,
under `<FIXROOM_PUBLIC_URL>/sdk/`, for installs that should not leave your
network:

| SDK | Served as | Install from the host |
| --- | --- | --- |
| JavaScript | `/sdk/fixroom-sdk-<v>.tgz` | `npm install --allow-remote=root @fixroom/sdk@<url>`, with `allow-remote=root` in the project's `.npmrc` for npm 12 (also pnpm, yarn, bun) |
| Python | `/sdk/fixroom_sdk-<v>-py3-none-any.whl` | `pip install <url>` (also uv, poetry) |
| PHP | a Composer repository at `/sdk/composer` | `composer config repositories.fixroom composer <host>/sdk/composer && composer require fixroom/sdk` |
| Rust | a Cargo sparse registry at `/sdk/cargo/` | registry `fixroom` in `.cargo/config.toml`, then `cargo add fixroom --registry fixroom` |
| Go | a module proxy (`go-import` `mod`) for `<host>/sdk/fixroom` | `GOPRIVATE=<host> go get <host>/sdk/fixroom` |

A released version never changes (lockfiles pin its hash): bump the version
whenever an SDK changes, in its manifest and in the constant it reports as
`sdk.version`.

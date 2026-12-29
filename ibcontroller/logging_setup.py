"""Shared logging configuration.

**File handlers run on listener threads, not the caller's.** `configure_logging`'s
app-log file handler, `configure_trace`'s trace handlers, and
`configure_gateway_stdout`'s launched-process stdout handler all attach to their
loggers as `logging.handlers.QueueHandler`s, with the real `FileHandler`s owned by
per-stream `QueueListener` threads. This is the stdlib's canonical answer to
"don't block the event loop on disk I/O": a coroutine's
`logger.info(...)`/`logger.debug(...)` is a synchronous `queue.put()`; the file
write happens on the listener thread. (There is no `asyncio` logging handler in
the stdlib -- `QueueHandler`/`QueueListener` is the documented replacement, and
it is what `dispatch.py`'s trace path and `launcher.py`'s stdout-drain both rely
on to keep their per-line writes off the event loop.) Whichever console
`StreamHandler`s are attached (gated by `sink`, see below) deliberately stay
attached directly (synchronous): a tty write is the cheap case, and keeping it
sync means console output can't be lost in a dying process. `stop_logging()`
drains and joins the listener threads; call it at the final shutdown path
(control_loop) and in any test that needs to read a file it wrote.

**`sink` ("std" or "file") is exclusive, not additive.** Both
`configure_logging` and `configure_gateway_stdout` take a `sink` parameter:
`"std"` attaches only a console `StreamHandler`, `"file"` attaches only the
queued file handler -- never both. This exists for Docker deployments, where
output belongs on stdout/stderr (`docker logs`) rather than inside the
container's filesystem; `configure_gateway_stdout` in particular would
otherwise write Gateway/TWS's own log lines only to a file that
`docker logs` never shows. `configure_trace`'s NDJSON wire trace is untouched
by this -- it stays file-only regardless of `sink`, since it's meant to be
tailed as two per-instance files, not mixed into a formatted stdout stream.

**Credentials.** A `Secret` masks itself in any `%s`-style log call, so values
from `Config` are safe at their origin. The user name also comes back from the
UI (for example a "Logging in <user name>" label in a dump), as plain text no
`Secret` protects. `configure_logging` and `configure_trace` therefore take
`user_name` and replace it in every line they write. This happens on output only:
recognisers still match on the original text. The Gateway/TWS stdout passthrough
is not altered.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import queue
import re
from pathlib import Path

from typed_settings.types import Secret

_FORMAT = "%(asctime)s %(levelname)s [%(instance)s] %(name)s: %(message)s"
# No timestamp/level/name prefix -- for streams where each line already carries
# its own content and must not be altered: trace files (NDJSON, one line = one
# JSON object) and the launched process's own raw stdout passthrough (already
# Gateway/TWS's own formatted log output). The FileHandler's own terminator
# supplies the trailing newline.
_MESSAGE_ONLY_FORMAT = "%(message)s"
_REDACTED_USER_NAME = "<redacted user name>"
# When trace is disabled the loggers are still created (so `dispatch.py`'s
# `isEnabledFor(DEBUG)` gate is false even if a stale Dispatcher references
# them) but set above CRITICAL with no handlers.
_TRACE_LEVEL_DISABLED = logging.CRITICAL + 1

# Every live QueueListener, keyed by owner so reconfiguration and shutdown can
# find exactly the right ones: "app" for the `ibcontroller` logger's file
# handler, f"trace:{instance}" for one instance's two trace streams,
# f"stdout:{instance}" for one instance's launched-process stdout passthrough.
# Keys exist because `configure_logging`/`configure_trace`/
# `configure_gateway_stdout` are called independently (launch_instance calls
# all three, back to back); stopping a reconfiguring owner's *own* previous
# listeners must not stop another owner's.
_active_listeners: dict[str, list[logging.handlers.QueueListener]] = {}


class _RedactingFormatter(logging.Formatter):
    """Formatter that replaces `user_name` in the finished line, tracebacks
    included, ignoring case. Matches substrings too: hiding too much is safe,
    hiding too little is a leak."""

    def __init__(
        self,
        fmt: str,
        *,
        defaults: dict[str, str] | None = None,
        user_name: Secret | None = None,
    ) -> None:
        super().__init__(fmt, defaults=defaults)
        name = user_name.get_secret_value() if user_name is not None else None
        self._pattern: re.Pattern[str] | None = None
        if name:
            # Trace lines are JSON, where some characters are escaped.
            forms = {name, json.dumps(name)[1:-1]}
            self._pattern = re.compile("|".join(map(re.escape, forms)), re.IGNORECASE)

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        if self._pattern is None:
            return line
        return self._pattern.sub(_REDACTED_USER_NAME, line)


class _FlushFileHandler(logging.FileHandler):
    """FileHandler that flushes after every record.

    Needed for the trace files specifically: `cmd-{instance}.jsonl`/
    `events-{instance}.jsonl` exist to be tailed live, and a stock FileHandler
    only flushes when a record is at or above the listener's `flush_level`
    (default: ERROR) or when the buffer fills/wraps out -- at DEBUG level lines
    would otherwise sit in the buffered stream indefinitely. Flushing per record
    restores exactly the write()+flush()-per-line behaviour `dispatch.py`'s old
    hand-rolled trace had, now running on the listener thread instead of the
    event loop."""

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        self.flush()


class _FlushRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that flushes after every record -- same
    reasoning as `_FlushFileHandler` above, just on the rotating base class so
    rollover can still happen (`FileHandler` itself never rotates)."""

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        self.flush()


def _stop_listeners(key: str | None = None) -> None:
    """Stop (drain, then join) every QueueListener registered under `key`, or
    every listener when `key` is None; closes each listener's handlers, which
    flushes whatever those handlers still buffered. Idempotent."""
    keys = [key] if key is not None else list(_active_listeners)
    for k in keys:
        for listener in _active_listeners.pop(k, []):
            listener.stop()
            for handler in listener.handlers:
                handler.close()


def _queued_file_handler(  # noqa: PLR0913 -- one keyword per format/rotation knob
    path: Path,
    *,
    key: str,
    mode: str = "a",
    fmt: str = _FORMAT,
    defaults: dict[str, str] | None = None,
    max_bytes: int = 0,
    backup_count: int = 0,
    user_name: Secret | None = None,
) -> logging.handlers.QueueHandler:
    """Build one QueueHandler/QueueListener pair for `path` -- the QueueHandler
    is what callers attach to a logger (a synchronous `queue.put()`), the
    QueueListener owns the real file handler and runs it on its own thread.
    The listener is registered under `key` so `_stop_listeners`/reconfig can
    find it.

    `max_bytes > 0` swaps the plain `_FlushFileHandler` for
    `_FlushRotatingFileHandler`, rotating at `max_bytes` and keeping
    `backup_count` old files; rollover runs on the listener thread, so it's
    single-threaded per stream and the queue absorbs its cost. `max_bytes=0`
    (the default) keeps the old unbounded-file behaviour. `defaults` supplies
    values for extra `fmt` fields (e.g. `instance`) that records do not carry.
    `user_name`, if given, is redacted from every line."""
    handler: _FlushFileHandler | _FlushRotatingFileHandler
    if max_bytes > 0:
        handler = _FlushRotatingFileHandler(
            path,
            mode=mode,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
    else:
        handler = _FlushFileHandler(path, mode=mode, encoding="utf-8")
    handler.setFormatter(
        _RedactingFormatter(fmt, defaults=defaults, user_name=user_name)
    )
    q = queue.Queue()
    listener = logging.handlers.QueueListener(q, handler)
    listener.start()
    _active_listeners.setdefault(key, []).append(listener)
    return logging.handlers.QueueHandler(q)


def stop_logging() -> None:
    """Drain and shut down every active listener, closing its handler. Safe to
    call any number of times (idempotent). The final shutdown path
    (`control_loop.run_control_loop`) calls this; tests that assert against a
    real log/trace file must call it too, because the records they just logged
    may still be sitting in a listener's queue until the thread drains it."""
    _stop_listeners()


def configure_logging(  # noqa: PLR0913 -- one keyword per logging knob
    *,
    level: int = logging.INFO,
    log_dir: str | Path | None = None,
    filename: str = "ibcontroller.log",
    sink: str = "std",
    max_bytes: int = 0,
    backup_count: int = 0,
    instance: str = "",
    user_name: Secret | None = None,
) -> None:
    """Configures the `ibcontroller` logger hierarchy (every submodule's
    `logging.getLogger(__name__)` is a child of it, e.g. `ibcontroller.dispatch`)
    -- either a console handler (`sink="std"`, synchronous `StreamHandler`) or a
    file handler under `log_dir` (`sink="file"`; `ibcontroller.log` by default,
    alongside `dispatch.py`'s own `cmd-{instance}.jsonl`/`events-{instance}.jsonl`
    under the same flat directory convention -- app_dirs.py's log dir, typically),
    never both (see module docstring). The file handler is queued: the logger
    sees a `QueueHandler`, and the real `FileHandler` lives on a listener thread
    (see the module docstring). `propagate = False` so nothing double-logs
    through the root logger if something else ever configures that too. Safe to
    call more than once -- replaces this logger's handlers each time rather than
    accumulating them (previous "app" listeners are stopped first).

    **`filename` exists for the instance-isolation design principle.**
    All of ibcontroller's files live flat in one shared `log_dir`, so two
    instances never collide because every filename carries the instance name --
    `launcher.py`'s `launch_instance` passes
    `filename=f"ibcontroller-{instance}.log"`, keeping the file self-identifying
    whether it's copied, tailed, or globbed alongside another instance's log in
    the same directory. This matches the convention `build_launch_plan` already
    uses for socket filenames (`ibcontroller-agent-{instance}-{cmd,events}.sock`,
    one shared runtime directory) -- one consistent scheme across all per-instance
    files.

    `max_bytes > 0` rotates the file at that size, keeping `backup_count` old
    ones; `max_bytes=0` (the default) is the old unbounded-file
    behaviour. Ignored when `sink="std"`.

    `instance` fills the `[%(instance)s]` field of every console and file line, so
    the output of several instances can be told apart; an empty value prints `[]`.

    `user_name`, if given, is redacted from every line, console and file.
    """
    logger = logging.getLogger("ibcontroller")
    defaults = {"instance": instance}
    _stop_listeners("app")
    logger.setLevel(level)
    logger.propagate = False
    logger.handlers = []

    if sink == "std":
        console = logging.StreamHandler()
        console.setFormatter(
            _RedactingFormatter(_FORMAT, defaults=defaults, user_name=user_name)
        )
        logger.addHandler(console)
    elif sink == "file":
        if log_dir is not None:
            path = Path(log_dir)
            path.mkdir(parents=True, exist_ok=True)
            logger.addHandler(
                _queued_file_handler(
                    path / filename,
                    key="app",
                    mode="a",
                    fmt=_FORMAT,
                    defaults=defaults,
                    max_bytes=max_bytes,
                    backup_count=backup_count,
                    user_name=user_name,
                )
            )
    else:
        raise ValueError(f"sink: expected 'std' or 'file', got {sink!r}")


def configure_trace(
    *,
    instance: str,
    enabled: bool,
    trace_dir: str | Path | None = None,
    max_bytes: int = 0,
    backup_count: int = 0,
    user_name: Secret | None = None,
) -> None:
    """Configures one instance's two trace streams, `ibcontroller.trace.{instance}`
    child loggers `.cmd` and `.event` -- the loggers `dispatch.py`'s `Dispatcher`
    emits its NDJSON lines to (one line per command, one per raw event message).

    `enabled` must be `True` **and** `trace_dir` given for tracing to be on;
    otherwise the two loggers are set to a level above CRITICAL with no
    handlers, so `Dispatcher`'s `isEnabledFor(DEBUG)` gate is false and nothing
    is ever emitted (and no files created). When enabled, each stream gets its
    own `FileHandler` (`cmd-{instance}.jsonl`/`events-{instance}.jsonl` under
    `trace_dir`, created here) with a message-only formatter, behind its own
    QueueHandler/QueueListener pair -- file open is `"w"` (truncate on start:
    a trace file only makes sense for the current session, stale lines from
    long-dead instances must not survive a relaunch).

    Safe to call more than once for the same instance -- previous listeners for
    that instance are stopped first. Reconfiguring a different instance leaves
    this one's streams untouched.

    `max_bytes`/`backup_count`/`user_name`: same contract as `configure_logging`.
    """
    key = f"trace:{instance}"
    _stop_listeners(key)
    cmd_logger = logging.getLogger(f"ibcontroller.trace.{instance}.cmd")
    event_logger = logging.getLogger(f"ibcontroller.trace.{instance}.event")
    for trace_logger in (cmd_logger, event_logger):
        trace_logger.handlers = []
        trace_logger.propagate = False

    if not enabled or trace_dir is None:
        cmd_logger.setLevel(_TRACE_LEVEL_DISABLED)
        event_logger.setLevel(_TRACE_LEVEL_DISABLED)
        return

    path = Path(trace_dir)
    path.mkdir(parents=True, exist_ok=True)
    cmd_logger.setLevel(logging.DEBUG)
    event_logger.setLevel(logging.DEBUG)
    cmd_logger.addHandler(
        _queued_file_handler(
            path / f"cmd-{instance}.jsonl",
            key=key,
            mode="w",
            fmt=_MESSAGE_ONLY_FORMAT,
            max_bytes=max_bytes,
            backup_count=backup_count,
            user_name=user_name,
        )
    )
    event_logger.addHandler(
        _queued_file_handler(
            path / f"events-{instance}.jsonl",
            key=key,
            mode="w",
            fmt=_MESSAGE_ONLY_FORMAT,
            max_bytes=max_bytes,
            backup_count=backup_count,
            user_name=user_name,
        )
    )


def configure_gateway_stdout(
    instance: str,
    log_dir: str | Path,
    *,
    sink: str = "std",
    max_bytes: int = 0,
    backup_count: int = 0,
) -> logging.Logger:
    """Configures one instance's logger for the launched process's raw stdout
    (Gateway/TWS's own console/log4j output). `sink="file"` writes it, queued,
    to `gateway-{instance}.log` under `log_dir` -- appended across the process's
    whole life (unlike `configure_trace`'s per-session truncate: a restarted
    process should keep adding to the same file, not lose the prior run's
    lines). `sink="std"` (the default) instead attaches a synchronous console
    `StreamHandler`, so Gateway/TWS's own log lines reach `docker logs` the same
    way ibcontroller's own do (see module docstring) -- `log_dir` is unused in
    this case. Either way, message-only formatter, since each line is already
    Gateway/TWS's own formatted output.

    Safe to call more than once for the same instance -- previous listeners for
    that instance are stopped first, matching `configure_trace`'s own contract.

    `max_bytes`/`backup_count`: same rotation contract as `configure_logging`;
    ignored when `sink="std"`.
    """
    key = f"stdout:{instance}"
    _stop_listeners(key)
    logger = logging.getLogger(f"ibcontroller.stdout.{instance}")
    logger.handlers = []
    logger.propagate = False
    logger.setLevel(logging.INFO)

    if sink == "std":
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter(_MESSAGE_ONLY_FORMAT))
        logger.addHandler(console)
    elif sink == "file":
        path = Path(log_dir)
        path.mkdir(parents=True, exist_ok=True)
        logger.addHandler(
            _queued_file_handler(
                path / f"gateway-{instance}.log",
                key=key,
                mode="a",
                fmt=_MESSAGE_ONLY_FORMAT,
                max_bytes=max_bytes,
                backup_count=backup_count,
            )
        )
    else:
        raise ValueError(f"sink: expected 'std' or 'file', got {sink!r}")
    return logger

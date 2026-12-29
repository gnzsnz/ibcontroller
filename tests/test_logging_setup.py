"""Unit tests for logging_setup.py -- no live Gateway needed."""

from __future__ import annotations

import io
import json
import logging
import logging.handlers
import re

import pytest
from typed_settings.types import Secret

from ibcontroller.logging_setup import (
    configure_logging,
    configure_trace,
    stop_logging,
)


def test_configure_logging_sets_up_console_handler():
    configure_logging(level=logging.DEBUG)
    logger = logging.getLogger("ibcontroller")
    assert logger.level == logging.DEBUG
    assert logger.propagate is False
    assert any(isinstance(h, logging.StreamHandler) for h in logger.handlers)
    stop_logging()


def test_configure_logging_adds_queued_file_handler_when_log_dir_given(tmp_path):
    configure_logging(log_dir=tmp_path, sink="file")
    logger = logging.getLogger("ibcontroller")
    # The file handler is behind a QueueHandler (see module docstring):
    # the logger itself sees no FileHandler -- that lives on the listener thread.
    assert any(isinstance(h, logging.handlers.QueueHandler) for h in logger.handlers)
    assert not any(isinstance(h, logging.FileHandler) for h in logger.handlers)
    # sink="file" is exclusive -- no console handler either.
    assert not any(
        isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.handlers.QueueHandler)
        for h in logger.handlers
    )

    child = logging.getLogger("ibcontroller.dispatch")
    child.info("test message, no secret involved")
    # stop_logging is load-bearing here: the record was queued, and only the
    # listener thread's drain (joined by stop_logging) guarantees it reached
    # the file before we read it.
    stop_logging()

    log_file = tmp_path / "ibcontroller.log"
    assert log_file.exists()
    assert "test message" in log_file.read_text()


def test_configure_logging_std_sink_creates_no_file_even_with_log_dir(tmp_path):
    """sink="std" (the default) is exclusive -- log_dir is ignored, no file is
    ever created, only the console handler."""
    configure_logging(log_dir=tmp_path)
    logger = logging.getLogger("ibcontroller")
    assert any(isinstance(h, logging.StreamHandler) for h in logger.handlers)
    assert not any(
        isinstance(h, logging.handlers.QueueHandler) for h in logger.handlers
    )
    stop_logging()

    assert not (tmp_path / "ibcontroller.log").exists()


def test_configure_logging_rejects_unknown_sink():
    with pytest.raises(ValueError, match="sink"):
        configure_logging(sink="bogus")


def test_configure_logging_filename_carries_the_instance_name(tmp_path):
    configure_logging(log_dir=tmp_path, filename="ibcontroller-paper.log", sink="file")
    logger = logging.getLogger("ibcontroller")
    logger.info("instance-qualified log file")
    stop_logging()

    assert (tmp_path / "ibcontroller-paper.log").exists()
    assert not (tmp_path / "ibcontroller.log").exists()


def test_configure_logging_is_idempotent(tmp_path):
    configure_logging(log_dir=tmp_path, sink="file")
    configure_logging(log_dir=tmp_path, sink="file")
    logger = logging.getLogger("ibcontroller")
    assert len(logger.handlers) == 1  # queue handler only, not accumulated
    stop_logging()


def test_secret_is_already_safe_through_ordinary_logging(tmp_path):
    """Sanitization isn't this module's job -- it's already handled at the
    value's own origin (typed_settings.types.Secret). A Secret passed straight
    into a logging call, with no special handling here, must never show its
    real value. Checked against the real file this module writes, not
    `caplog` -- `caplog`'s default capture relies on propagation to the root
    logger, which `configure_logging` deliberately disables (its own module
    docstring), so it can't see records from an `ibcontroller.*` child logger
    without extra wiring caplog itself doesn't do automatically."""
    configure_logging(log_dir=tmp_path, sink="file")
    logger = logging.getLogger("ibcontroller.somewhere")
    secret = Secret("super-secret-value")

    logger.info("attempting login as %s", secret)
    stop_logging()

    log_file = tmp_path / "ibcontroller.log"
    contents = log_file.read_text()
    assert "super-secret-value" not in contents
    assert "*******" in contents


def test_configure_trace_enabled_writes_pure_ndjson(tmp_path):
    configure_trace(instance="paper", enabled=True, trace_dir=tmp_path)
    logger = logging.getLogger("ibcontroller.trace.paper.cmd")
    assert logger.isEnabledFor(logging.DEBUG)
    logger.debug('{"sent": true}')
    stop_logging()

    cmd_file = tmp_path / "cmd-paper.jsonl"
    assert cmd_file.exists()
    # NDJSON: the line is exactly the JSON object, no
    # asctime/levelname/name prefix from the default formatter.
    assert cmd_file.read_text().splitlines() == ['{"sent": true}']


def test_configure_trace_disabled_emits_nothing(tmp_path):
    configure_trace(instance="paper", enabled=False, trace_dir=tmp_path)
    logger = logging.getLogger("ibcontroller.trace.paper.cmd")
    assert not logger.isEnabledFor(logging.DEBUG)
    logger.debug("should not be written")
    assert not logger.handlers
    stop_logging()
    assert not (tmp_path / "cmd-paper.jsonl").exists()
    assert not (tmp_path / "events-paper.jsonl").exists()


def test_configure_trace_instances_do_not_cross_write(tmp_path):
    configure_trace(instance="paper", enabled=True, trace_dir=tmp_path)
    configure_trace(instance="live", enabled=True, trace_dir=tmp_path)
    logging.getLogger("ibcontroller.trace.paper.cmd").debug('{"who": "paper"}')
    logging.getLogger("ibcontroller.trace.live.cmd").debug('{"who": "live"}')
    stop_logging()

    paper_text = (tmp_path / "cmd-paper.jsonl").read_text()
    live_text = (tmp_path / "cmd-live.jsonl").read_text()
    assert '"who": "paper"' in paper_text
    assert '"who": "live"' not in paper_text
    assert '"who": "live"' in live_text
    assert '"who": "paper"' not in live_text


def test_configure_logging_rotates_at_max_bytes(tmp_path):
    configure_logging(log_dir=tmp_path, sink="file", max_bytes=200, backup_count=2)
    logger = logging.getLogger("ibcontroller")
    for i in range(50):
        logger.info("line number %d padded to force rollover", i)
    stop_logging()

    assert (tmp_path / "ibcontroller.log").exists()
    assert (tmp_path / "ibcontroller.log.1").exists()
    # backup_count=2 -- never more than 2 backups plus the live file.
    assert not (tmp_path / "ibcontroller.log.3").exists()


def test_configure_logging_max_bytes_zero_never_rotates(tmp_path):
    """Default (max_bytes=0) is unbounded-file behaviour -- no
    `.1`/`.2` backups ever appear, however much is written."""
    configure_logging(log_dir=tmp_path, sink="file")
    logger = logging.getLogger("ibcontroller")
    for i in range(50):
        logger.info("line number %d padded to force rollover", i)
    stop_logging()

    assert (tmp_path / "ibcontroller.log").exists()
    assert not (tmp_path / "ibcontroller.log.1").exists()


def test_configure_trace_rotates_at_max_bytes(tmp_path):
    configure_trace(
        instance="paper",
        enabled=True,
        trace_dir=tmp_path,
        max_bytes=200,
        backup_count=2,
    )
    logger = logging.getLogger("ibcontroller.trace.paper.cmd")
    for i in range(50):
        logger.debug('{"line": %d, "padding": "xxxxxxxxxxxxxxxxxxxx"}', i)
    stop_logging()

    assert (tmp_path / "cmd-paper.jsonl").exists()
    assert (tmp_path / "cmd-paper.jsonl.1").exists()


def test_configure_trace_truncates_stale_files_when_enabled(tmp_path):
    (tmp_path / "cmd-paper.jsonl").write_text("stale content from a dead instance\n")
    configure_trace(instance="paper", enabled=True, trace_dir=tmp_path)
    logging.getLogger("ibcontroller.trace.paper.cmd").debug('{"fresh": true}')
    stop_logging()

    cmd_text = (tmp_path / "cmd-paper.jsonl").read_text()
    assert "stale content" not in cmd_text
    assert '"fresh": true' in cmd_text


def test_configure_logging_file_lines_carry_the_instance(tmp_path):
    configure_logging(
        log_dir=tmp_path,
        filename="ibcontroller-paper.log",
        sink="file",
        instance="paper",
    )
    logging.getLogger("ibcontroller.dispatch").info("hello")
    stop_logging()
    lines = (tmp_path / "ibcontroller-paper.log").read_text().splitlines()
    assert lines
    for line in lines:
        assert re.match(r"^\S+ \S+ \w+ \[paper\] ibcontroller", line)


def test_configure_logging_console_lines_carry_the_instance():
    configure_logging(sink="std", instance="live")
    logger = logging.getLogger("ibcontroller")
    (console,) = [h for h in logger.handlers if isinstance(h, logging.StreamHandler)]
    stream = io.StringIO()
    console.stream = stream
    logging.getLogger("ibcontroller.launcher").info("hello")
    stop_logging()
    assert "[live]" in stream.getvalue()


def test_two_instances_are_distinguishable(tmp_path):
    for name in ("a", "b"):
        configure_logging(
            log_dir=tmp_path,
            filename=f"ibcontroller-{name}.log",
            sink="file",
            instance=name,
        )
        logging.getLogger("ibcontroller.dispatch").info("hello")
        stop_logging()
    text_a = (tmp_path / "ibcontroller-a.log").read_text()
    text_b = (tmp_path / "ibcontroller-b.log").read_text()
    assert "[a]" in text_a and "[b]" not in text_a
    assert "[b]" in text_b and "[a]" not in text_b


def test_configure_logging_redacts_the_user_name_in_the_file(tmp_path):
    """The UI repeats the user name in labels, so it arrives as plain text that
    no `Secret` protects; exceptions can quote those labels too."""
    configure_logging(
        log_dir=tmp_path, filename="x.log", sink="file", user_name=Secret("jsmith99")
    )
    logger = logging.getLogger("ibcontroller.diagnostics")
    logger.info("accessible_name=%r", "Logging in jsmith99")
    try:
        raise ValueError("available names: Logging in JSmith99")
    except ValueError:
        logger.exception("failed")
    stop_logging()
    text = (tmp_path / "x.log").read_text()
    assert "jsmith99" not in text.lower()
    assert "accessible_name='Logging in <redacted user name>'" in text


def test_configure_logging_redacts_the_user_name_on_the_console():
    configure_logging(sink="std", user_name=Secret("jsmith99"))
    (console,) = logging.getLogger("ibcontroller").handlers
    assert isinstance(console, logging.StreamHandler)
    console.stream = stream = io.StringIO()
    logging.getLogger("ibcontroller.login").info("Logging in jsmith99")
    stop_logging()
    assert "Logging in <redacted user name>" in stream.getvalue()


@pytest.mark.parametrize("name", ["jsmith99", "a.b+c", 'jos\u00e9"x'])
def test_configure_trace_redacts_the_user_name_and_stays_json(tmp_path, name):
    configure_trace(
        instance="paper", enabled=True, trace_dir=tmp_path, user_name=Secret(name)
    )
    line = json.dumps({"accessible_name": f"Logging in {name}"})
    for stream in ("cmd", "event"):
        logging.getLogger(f"ibcontroller.trace.paper.{stream}").debug(line)
    stop_logging()
    for filename in ("cmd-paper.jsonl", "events-paper.jsonl"):
        written = json.loads((tmp_path / filename).read_text())
        assert written == {"accessible_name": "Logging in <redacted user name>"}


@pytest.mark.parametrize("name", [None, Secret(None), Secret("")])
def test_configure_logging_without_a_user_name_alters_nothing(tmp_path, name):
    configure_logging(log_dir=tmp_path, filename="x.log", sink="file", user_name=name)
    logging.getLogger("ibcontroller.dispatch").info("hello")
    stop_logging()
    assert (tmp_path / "x.log").read_text().endswith(": hello\n")

"""Edge inputs and invariants for `zotero_capture.logging_setup`.

`test_cli_logging.py` and `test_hook_logging.py` hold the WHY of the two
configurations (which applications opt in, and what shape each line has). This
file holds what each function must do for every input it accepts, and what it
must leave behind when it refuses one. hypothesis is not a dev dependency here,
so the invariants are table-driven: each table is the input space, named.
"""

from __future__ import annotations

import io
import itertools
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from zotero_capture.logging_setup import (
    _HANDLER_NAME,
    HOOK_HANDLER_NAME,
    PACKAGE_LOGGER,
    configure_cli_logging,
    configure_hook_logging,
)

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def bare_package_logger():
    """The package logger is process-global. Each test starts it with only the
    package's NullHandler and no level, and gets the previous state back after,
    so a handler leaked here cannot decide a later test's silence assertion."""
    logger = logging.getLogger(PACKAGE_LOGGER)
    saved_handlers, saved_level = list(logger.handlers), logger.level
    logger.handlers[:] = [h for h in logger.handlers if isinstance(h, logging.NullHandler)]
    logger.setLevel(logging.NOTSET)
    yield logger
    logger.handlers[:] = saved_handlers
    logger.setLevel(saved_level)


def _named(logger: logging.Logger, name: str) -> list[logging.Handler]:
    return [h for h in logger.handlers if getattr(h, "name", None) == name]


# --- configure_hook_logging: a level given by name ---------------------------
#
# `logging` accepts a level as its registered name everywhere (`setLevel("INFO")`),
# and so does configure_cli_logging. configure_hook_logging compared the RAW
# argument with the logger's numeric level, so a name worked on a fresh logger
# and raised TypeError on one that already had a level -- AFTER the handler had
# been attached. That left the hook's handler in place under a logger whose
# level was never lowered, and made every retry a silent no-op.


def test_hook_accepts_a_level_name_when_the_logger_already_has_a_level(
    bare_package_logger,
) -> None:
    bare_package_logger.setLevel(logging.ERROR)
    configure_hook_logging(level="INFO", stream=io.StringIO())
    assert bare_package_logger.level == logging.INFO


def test_a_named_level_reaches_the_stream_like_the_number_does(bare_package_logger) -> None:
    """Positive control and the observable symptom together: the same request
    by name and by number must produce the same line on the stream."""
    for level in (logging.INFO, "INFO"):
        bare_package_logger.handlers[:] = []
        bare_package_logger.setLevel(logging.ERROR)
        buf = io.StringIO()
        configure_hook_logging(level=level, stream=buf)
        logging.getLogger("zotero_capture.capture").warning("item K1 is gone")
        assert buf.getvalue() == "item K1 is gone\n", f"level={level!r}"


def test_a_rejected_level_leaves_no_handler_behind(bare_package_logger) -> None:
    """A refused call must not leave half its work attached: a stray handler
    would turn every later call into an early return."""
    with pytest.raises(ValueError, match="Unknown level"):
        configure_hook_logging(level="LOUD", stream=io.StringIO())
    assert _named(bare_package_logger, HOOK_HANDLER_NAME) == []
    assert bare_package_logger.level == logging.NOTSET

    # The refusal is scoped to that call: the next valid one works.
    buf = io.StringIO()
    configure_hook_logging(stream=buf)
    logging.getLogger("zotero_capture.capture").warning("after a refusal")
    assert buf.getvalue() == "after a refusal\n"


# --- the input space ---------------------------------------------------------

# Every standard level by number and by name, plus two unnamed numbers in between.
LEVELS: list[int | str] = [
    logging.DEBUG,
    logging.INFO,
    logging.WARNING,
    logging.ERROR,
    logging.CRITICAL,
    "DEBUG",
    "INFO",
    "WARNING",
    "ERROR",
    "CRITICAL",
    5,
    25,
]
RECORD_LEVELS = [logging.DEBUG, logging.INFO, 25, logging.WARNING, logging.ERROR, logging.CRITICAL]
PRIOR_LOGGER_LEVELS = [
    logging.NOTSET,
    logging.DEBUG,
    logging.INFO,
    logging.WARNING,
    logging.ERROR,
]
MESSAGES = [
    "",
    "plain",
    "unicode é 漢字 🙂 \u200b",
    "100% done",  # a bare % with no args must not be treated as a format
    "%s %d %(name)s",
    "trailing space ",
    "\x00nul\x1bescape",
    "x" * 200_000,
]
# Logged with no args, so the message is the text itself; a newline-free subset
# for the CLI's one-line shape.
ONE_LINE_MESSAGES = [m for m in MESSAGES if "\n" not in m]
# (bad level, the exception logging raises for it)
BAD_LEVELS = [
    ("LOUD", ValueError),
    ("info", ValueError),  # names are case-sensitive in logging
    ("", ValueError),
    (None, TypeError),
    (1.5, TypeError),
    (b"INFO", TypeError),
]


def _num(level: int | str) -> int:
    return level if isinstance(level, int) else logging.getLevelName(level)


def _emit(level: int, message: str) -> None:
    logging.getLogger("zotero_capture.capture").log(level, message)


# --- configure_hook_logging invariants ---------------------------------------


@pytest.mark.parametrize("level", LEVELS, ids=repr)
def test_hook_line_is_exactly_the_message_at_or_above_its_level(level) -> None:
    """The hook's line is byte-for-byte what lastResort wrote: the message and a
    newline, nothing else, for every record at or above the level -- and no line
    at all for a record below it."""
    for record_level, message in itertools.product(RECORD_LEVELS, MESSAGES):
        _reset(logging.getLogger(PACKAGE_LOGGER))
        buf = io.StringIO()
        configure_hook_logging(level=level, stream=buf)
        _emit(record_level, message)
        expected = message + "\n" if record_level >= _num(level) else ""
        assert buf.getvalue() == expected, (level, record_level, message[:40])


def _reset(logger: logging.Logger, level: int = logging.NOTSET) -> None:
    logger.handlers[:] = []
    logger.setLevel(level)


@pytest.mark.parametrize("prior", PRIOR_LOGGER_LEVELS, ids=repr)
def test_hook_lowers_the_logger_level_and_never_raises_it(prior, bare_package_logger) -> None:
    """The hook may only open the logger wider: a level someone already set
    lower (a CLI at DEBUG, a test) must survive it, or their records vanish."""
    for level in LEVELS:
        _reset(bare_package_logger, prior)
        configure_hook_logging(level=level, stream=io.StringIO())
        want = _num(level) if prior == logging.NOTSET else min(prior, _num(level))
        assert bare_package_logger.level == want, (prior, level)
        assert isinstance(bare_package_logger.level, int), (prior, level)


@pytest.mark.parametrize("calls", [1, 2, 3, 7])
def test_hook_attaches_one_handler_however_often_it_is_called(calls, bare_package_logger) -> None:
    first = io.StringIO()
    configure_hook_logging(stream=first)
    for _ in range(calls - 1):
        configure_hook_logging(stream=io.StringIO())
    assert len(_named(bare_package_logger, HOOK_HANDLER_NAME)) == 1
    _emit(logging.WARNING, "once")
    assert first.getvalue() == "once\n"


def test_hook_defaults_to_the_stderr_of_the_moment_it_was_called(
    bare_package_logger, monkeypatch
) -> None:
    fake = io.StringIO()
    monkeypatch.setattr(sys, "stderr", fake)
    configure_hook_logging()
    _emit(logging.WARNING, "to stderr")
    assert fake.getvalue() == "to stderr\n"


# --- configure_cli_logging invariants ----------------------------------------

_CLI_STAMP = re.compile(r"\A\d\d:\d\d:\d\d ")


@pytest.mark.parametrize("record_level", RECORD_LEVELS, ids=repr)
def test_cli_line_names_its_level_and_carries_the_message_whole(record_level) -> None:
    for message in ONE_LINE_MESSAGES:
        _reset(logging.getLogger(PACKAGE_LOGGER))
        buf = io.StringIO()
        configure_cli_logging(level=logging.DEBUG, stream=buf)
        _emit(record_level, message)
        line = buf.getvalue()
        stamp = _CLI_STAMP.match(line)
        assert stamp, (record_level, line[:80])
        # %-7s pads a short name and never truncates a long one (CRITICAL, "Level 25").
        assert line[stamp.end() :] == f"{logging.getLevelName(record_level):<7} {message}\n"


@pytest.mark.parametrize("first", LEVELS, ids=repr)
def test_cli_repeat_call_applies_the_new_level_without_a_second_handler(
    first, bare_package_logger
) -> None:
    """Idempotent in handlers, NOT in level: the last call's level is the one in
    force, on the logger and on the handler, and output is never doubled."""
    for second in LEVELS:
        _reset(bare_package_logger)
        buf = io.StringIO()
        configure_cli_logging(level=first, stream=buf)
        configure_cli_logging(level=second, stream=io.StringIO())
        (handler,) = _named(bare_package_logger, _HANDLER_NAME)
        assert bare_package_logger.level == _num(second), (first, second)
        assert handler.level == _num(second), (first, second)
        _emit(logging.CRITICAL, "once")
        assert buf.getvalue().count("once") == 1, (first, second)


# --- both functions: what a refusal leaves behind -----------------------------


@pytest.mark.parametrize(("bad", "exc"), BAD_LEVELS, ids=repr)
@pytest.mark.parametrize(
    ("configure", "name"),
    [(configure_hook_logging, HOOK_HANDLER_NAME), (configure_cli_logging, _HANDLER_NAME)],
    ids=["hook", "cli"],
)
def test_a_bad_level_is_refused_with_logging_s_own_error_and_changes_nothing(
    configure, name, bad, exc, bare_package_logger
) -> None:
    bare_package_logger.setLevel(logging.ERROR)
    with pytest.raises(exc):
        configure(level=bad, stream=io.StringIO())
    assert _named(bare_package_logger, name) == []
    assert bare_package_logger.level == logging.ERROR

    # Positive control in the same test: the valid call after it succeeds.
    buf = io.StringIO()
    configure(level=logging.WARNING, stream=buf)
    _emit(logging.WARNING, "valid")
    assert "valid" in buf.getvalue()


def test_cli_repeat_call_with_a_bad_level_keeps_the_old_one(bare_package_logger) -> None:
    configure_cli_logging(level=logging.INFO, stream=io.StringIO())
    with pytest.raises(ValueError, match="Unknown level"):
        configure_cli_logging(level="LOUD")
    (handler,) = _named(bare_package_logger, _HANDLER_NAME)
    assert (bare_package_logger.level, handler.level) == (logging.INFO, logging.INFO)


@pytest.mark.parametrize(
    "sequence",
    [
        ("hook", "cli"),
        ("cli", "hook"),
        ("hook", "hook", "cli", "cli"),
        ("cli", "hook", "cli", "hook", "hook"),
    ],
)
def test_any_call_order_leaves_root_alone_and_one_handler_of_each(
    sequence, bare_package_logger
) -> None:
    root_before = list(logging.getLogger().handlers)
    root_level_before = logging.getLogger().level
    for which in sequence:
        if which == "hook":
            configure_hook_logging(stream=io.StringIO())
        else:
            configure_cli_logging(stream=io.StringIO())
    assert len(_named(bare_package_logger, HOOK_HANDLER_NAME)) == 1
    assert len(_named(bare_package_logger, _HANDLER_NAME)) == 1
    assert list(logging.getLogger().handlers) == root_before
    assert logging.getLogger().level == root_level_before
    assert bare_package_logger.propagate is True


# --- configure_cli_logging: stdout line buffering -----------------------------


class _NoReconfigure:
    """A stdout replacement with no reconfigure(), as some test harnesses use."""

    def write(self, s: str) -> int:
        return len(s)

    def flush(self) -> None:
        pass


def test_cli_turns_on_line_buffering_for_a_real_text_stream(monkeypatch) -> None:
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", stdout)
    assert stdout.line_buffering is False
    configure_cli_logging(stream=io.StringIO())
    assert stdout.line_buffering is True


@pytest.mark.parametrize(
    "make_stdout",
    [
        _NoReconfigure,  # AttributeError
        lambda: None,  # pythonw / a detached process: sys.stdout is None
        lambda: _closed_text_stream(),  # ValueError: I/O operation on closed file
    ],
    ids=["no-reconfigure", "none", "closed"],
)
def test_cli_tolerates_a_stdout_it_cannot_reconfigure(make_stdout, monkeypatch) -> None:
    """Logging must still be configured when stdout is not a real stream: the
    handler goes on and the line reaches its stream."""
    monkeypatch.setattr(sys, "stdout", make_stdout())
    buf = io.StringIO()
    configure_cli_logging(stream=buf)
    _emit(logging.INFO, "still configured")
    assert "still configured" in buf.getvalue()


def _closed_text_stream() -> io.TextIOWrapper:
    s = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    s.close()
    return s


# --- real execution at the boundary: a fresh interpreter, real pipes ----------


def test_cli_configuration_in_a_real_process_with_piped_stdout() -> None:
    """No fixture: a fresh interpreter whose stdout and stderr are OS pipes, as
    under `>log 2>&1`. stdout must become line-buffered, the INFO line must reach
    stderr labelled, and the root logger must still have no handlers."""
    src = (
        "import sys, logging; sys.path.insert(0, 'scripts');"
        "from zotero_capture.logging_setup import configure_cli_logging;"
        "before = sys.stdout.line_buffering;"
        "configure_cli_logging();"
        "logging.getLogger('zotero_capture.snapshot').info('read %s', 'é');"
        "print(before, sys.stdout.line_buffering, len(logging.getLogger().handlers))"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, "-c", src],
        cwd=str(REPO),
        capture_output=True,
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode() == "False True 0\n"
    assert re.fullmatch(rb"\d\d:\d\d:\d\d INFO    read \xc3\xa9\n", proc.stderr), proc.stderr

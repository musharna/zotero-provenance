"""Edge inputs and invariants for `zotero_capture.logging_setup`.

`test_cli_logging.py` and `test_hook_logging.py` hold the WHY of the two
configurations (which applications opt in, and what shape each line has). This
file holds what each function must do for every input it accepts, and what it
must leave behind when it refuses one. hypothesis is not a dev dependency here,
so the invariants are table-driven: each table is the input space, named.
"""

from __future__ import annotations

import io
import logging

import pytest

from zotero_capture.logging_setup import (
    HOOK_HANDLER_NAME,
    PACKAGE_LOGGER,
    configure_hook_logging,
)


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

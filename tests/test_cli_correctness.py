"""Correctness review of cli.py: each test here was seen failing on 0.66.0.

No test touches the network or a real Zotero library: `build_client` is replaced
by a recording fake, and `capture_message` by a spy wherever the capture itself
is not the subject.
"""

from __future__ import annotations

import io
import json
import os
import signal
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import zotero_capture.cli as cli
from zotero_capture.capture import CaptureResult
from zotero_capture.sqlite_cache import (
    bind_identity,
    init_db,
    insert_url,
    reserve_url,
    set_zotero_key,
)
from zotero_capture.zotero_client import api_base
from zotero_capture.url_processing import canonicalize


# --- shared scaffolding ------------------------------------------------------


@pytest.fixture(autouse=True)
def _restore_signals():
    """main() installs a SIGTERM handler; never leak it into the next test."""
    term = signal.getsignal(signal.SIGTERM)
    alrm = signal.getsignal(signal.SIGALRM)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGTERM, term)
    signal.signal(signal.SIGALRM, alrm)


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ZOTERO_API_KEY", "k")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "1")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "C")
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "user")
    monkeypatch.setenv("ZOTERO_CAPTURE_PROJECT", "proj")
    monkeypatch.delenv("ZOTERO_CAPTURE_DISABLE", raising=False)
    return tmp_path


class _FakeClient:
    """Stands in for ZoteroClient: records every call, sends nothing."""

    def __init__(self) -> None:
        self.add_tags = MagicMock(return_value=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def fake_zotero(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(cli, "build_client", lambda config, **kw: client)
    return client


@pytest.fixture
def capture_spy(monkeypatch):
    """Replace the capture itself; record the message text it was handed."""
    seen: list[str] = []

    def fake_capture_message(*, message, **_kw):
        seen.append(message)
        return CaptureResult()

    monkeypatch.setattr(cli, "capture_message", fake_capture_message)
    return seen


def _events(state: Path) -> list[dict]:
    try:
        text = (state / "capture.log").read_text()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# --- 1. `--triage ""` ran a capture of stdin and reported success -------------


def test_an_empty_triage_argument_is_refused_not_run_as_a_capture(
    configured, fake_zotero, capture_spy, monkeypatch, capsys
) -> None:
    """`/triage` with no argument expands to `--triage ""`.

    main() dispatched on `if args.triage:`, so the empty string fell through to
    the CAPTURE path: it read stdin, captured whatever URL was there, appended a
    capture line to the log and exited 0, which the slash command reports as
    "the triaged tag was added".
    """
    db = configured / "idx.db"
    init_db(db)
    monkeypatch.setattr(sys, "stdin", io.StringIO("see https://fixturehost.org/a\n"))

    rc = cli.main(["--triage", "", "--db-path", str(db)])

    assert capture_spy == [], "an empty --triage ran a capture"
    assert rc != 0, "an empty --triage reported success"
    assert "no URL" in capsys.readouterr().err
    fake_zotero.add_tags.assert_not_called()

    # Positive control: a real URL on the same path is triaged.
    bind_identity(
        db, api_origin=api_base(), library_type="user", library_id="1", collection_key="C"
    )
    insert_url(db, canonicalize("https://fixturehost.org/a"), "ITEMKEY1", date(2026, 1, 1))
    rc = cli.main(["--triage", "https://fixturehost.org/a", "--db-path", str(db)])
    assert rc == 0
    fake_zotero.add_tags.assert_called_once_with("ITEMKEY1", ["triaged"])
    assert capture_spy == []


def test_run_triage_names_a_blank_url_as_missing(tmp_db: Path, capsys) -> None:
    """ "URL not found in capture cache: " with nothing after the colon read as
    a lookup that ran and missed; nothing was asked."""
    init_db(tmp_db)
    z = MagicMock()
    for blank in ("", "   ", "\t\n"):
        assert cli.run_triage(url=blank, db_path=tmp_db, zotero=z) == 2
        assert "no URL" in capsys.readouterr().err
    z.add_tags.assert_not_called()


# --- 2. triaging a URL whose claim has no Zotero item yet ---------------------


def test_triage_of_an_in_flight_claim_does_not_tag_an_empty_key(tmp_db: Path, capsys) -> None:
    """A reservation row has `zotero_key = ''` until the POST lands.

    run_triage handed that empty key to add_tags, which GETs `/items/` -- the
    item LIST endpoint, not an item -- and crashed on the list body, which main
    recorded as a capture-bootstrap-error. There is no item to tag yet.
    """
    init_db(tmp_db)
    canon = canonicalize("https://fixturehost.org/pending")
    assert reserve_url(tmp_db, canon, date(2026, 1, 1), pending_key="PENDKEY1")
    z = MagicMock()

    rc = cli.run_triage(url="https://fixturehost.org/pending", db_path=tmp_db, zotero=z)

    z.add_tags.assert_not_called()
    assert rc == 2
    assert canon in capsys.readouterr().err

    # Positive control: once the item exists, the same row is triaged.
    assert set_zotero_key(tmp_db, canon, "PENDKEY1", pending_key="PENDKEY1")
    rc = cli.run_triage(url="https://fixturehost.org/pending", db_path=tmp_db, zotero=z)
    assert rc == 0
    z.add_tags.assert_called_once_with("PENDKEY1", ["triaged"])


# --- 3. the worker deadline override crashed the detached worker --------------


@pytest.mark.parametrize(
    "raw",
    [
        "²",  # str.isdigit() is True, int() refuses it
        "①",
        "9" * 5000,  # past int()'s 4300-digit limit
        "99999999999",  # signal.alarm takes a C int
        str(2**31),
        str(2**32),
    ],
)
def test_an_unusable_deadline_override_falls_back_to_the_default(raw, monkeypatch) -> None:
    """Read in the worker, AFTER the hook has returned.

    A ValueError or OverflowError there is not the OSError main() catches
    around `_detach()`, so the worker died with a traceback and the citation
    was lost with nothing recorded.
    """
    monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", raw)
    deadline = cli._worker_deadline()
    assert deadline == cli.WORKER_DEADLINE_S
    # Real execution at the boundary: the value must be one signal.alarm takes.
    signal.alarm(deadline)
    assert signal.alarm(0) > 0


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("5", 5),
        ("٥", 5),  # a Unicode decimal digit int() accepts: unchanged behaviour
        ("2147483647", 2**31 - 1),  # the largest value signal.alarm takes
        ("", cli.WORKER_DEADLINE_S),
        ("0", cli.WORKER_DEADLINE_S),
        ("-5", cli.WORKER_DEADLINE_S),
        (" 5", cli.WORKER_DEADLINE_S),
        ("+5", cli.WORKER_DEADLINE_S),
        ("5_0", cli.WORKER_DEADLINE_S),
        ("abc", cli.WORKER_DEADLINE_S),
    ],
)
def test_a_deadline_override_is_honoured_exactly_when_usable(raw, expected, monkeypatch) -> None:
    monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", raw)
    assert cli._worker_deadline() == expected
    signal.alarm(expected)
    signal.alarm(0)


# --- 4. the detach path read stdin before any guard ---------------------------


def _strict_utf8_stdin(data: bytes) -> io.TextIOWrapper:
    # What a UTF-8 locale gives a pipe: strict decoding.
    return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="strict")


@pytest.mark.parametrize("flags", [["--detach"], []], ids=["detached", "inline"])
def test_one_undecodable_byte_costs_that_byte_not_the_message(
    flags, configured, fake_zotero, capture_spy, monkeypatch
) -> None:
    """With --detach the message is read before main's try; one bad byte
    raised UnicodeDecodeError out of main (a traceback in capture.log, the
    whole message lost). Inline it was caught, but the message was still lost.
    """
    monkeypatch.setattr(cli, "_detach", lambda: False)  # act as the worker
    monkeypatch.setattr(
        sys, "stdin", _strict_utf8_stdin(b"bad \xff byte, then https://fixturehost.org/a")
    )
    rc = cli.main(["--message-from-stdin", *flags])
    assert rc == 0
    assert len(capture_spy) == 1, "the message never reached capture"
    assert "https://fixturehost.org/a" in capture_spy[0]
    assert "�" in capture_spy[0]

    # Positive control: valid UTF-8, non-ASCII included, arrives unchanged.
    capture_spy.clear()
    monkeypatch.setattr(
        sys, "stdin", _strict_utf8_stdin("Straße https://fixturehost.org/ä".encode())
    )
    assert cli.main(["--message-from-stdin", "--detach"]) == 0
    assert capture_spy == ["Straße https://fixturehost.org/ä"]


def test_a_closed_stdin_is_an_empty_message_not_a_crash(
    configured, fake_zotero, capture_spy, monkeypatch
) -> None:
    """`python ... <&-` leaves sys.stdin as None; `.read()` raised
    AttributeError out of main on the detach path."""
    monkeypatch.setattr(cli, "_detach", lambda: False)
    monkeypatch.setattr(sys, "stdin", None)
    assert cli.main(["--message-from-stdin", "--detach"]) == 0
    assert capture_spy == [""]

    # Positive control: an inline --message never needs stdin at all.
    capture_spy.clear()
    assert cli.main(["--message", "https://fixturehost.org/a"]) == 0
    assert capture_spy == ["https://fixturehost.org/a"]


# --- 5. a SIGTERM before the guard escaped as a traceback ---------------------


def test_a_sigterm_while_loading_config_is_recorded_not_raised(
    configured, fake_zotero, capture_spy, monkeypatch
) -> None:
    """The handler is installed first thing, but the try that catches
    HookTerminated began after load_config: a `timeout` landing there escaped
    main as an uncaught BaseException (a traceback health reads as an
    unreadable log) instead of the `hook-terminated` refusal it is.
    """
    real_load = cli.load_config

    def load_then_get_killed():
        config = real_load()
        os.kill(os.getpid(), signal.SIGTERM)  # the real signal, the real handler
        return config

    monkeypatch.setattr(cli, "load_config", load_then_get_killed)
    monkeypatch.setattr(sys, "stdin", io.StringIO("https://fixturehost.org/a"))

    rc = cli.main(["--message-from-stdin"])

    assert rc == 0
    assert capture_spy == []
    assert [e["event"] for e in _events(configured) if "event" in e] == ["hook-terminated"]

    # Positive control: without the signal the same invocation captures.
    monkeypatch.setattr(cli, "load_config", real_load)
    monkeypatch.setattr(sys, "stdin", io.StringIO("https://fixturehost.org/a"))
    assert cli.main(["--message-from-stdin"]) == 0
    assert capture_spy == ["https://fixturehost.org/a"]


def test_a_configuration_error_keeps_its_own_event_and_exit_codes(
    configured, fake_zotero, capture_spy, monkeypatch
) -> None:
    """Widening the guard must not swallow the ConfigError path into a generic one."""
    monkeypatch.delenv("ZOTERO_API_KEY")
    monkeypatch.setattr(sys, "stdin", io.StringIO("https://fixturehost.org/a"))
    assert cli.main(["--message-from-stdin"]) == 0
    assert cli.main(["--triage", "https://fixturehost.org/a"]) == 1
    events = [e["event"] for e in _events(configured) if "event" in e]
    assert events == ["configuration-error", "configuration-error"]
    assert capture_spy == []


# --- real processes: the hook's own entry point, a real pipe, a real fork -----

_MAIN = Path(__file__).resolve().parent.parent / "scripts" / "zotero_capture_main.py"


def _run_main(args: list[str], stdin: bytes, state: Path):
    import subprocess

    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("ZOTERO_", "CLAUDE_CODE_")) and k != "PYTHONIOENCODING"
    }
    env.update(
        ZOTERO_CAPTURE_STATE_DIR=str(state),
        ZOTERO_API_KEY="k",
        ZOTERO_LIBRARY_ID="1",
        ZOTERO_WEBSOURCES_COLLECTION_KEY="C",
        ZOTERO_LIBRARY_TYPE="user",
        ZOTERO_CAPTURE_PROJECT="proj",
        # Nothing listens here: any request this run made would be refused locally.
        ZOTERO_API_BASE="http://127.0.0.1:9",
        # A UTF-8 locale's pipe decoding is strict.
        PYTHONIOENCODING="utf-8",
    )
    return subprocess.run(
        [sys.executable, str(_MAIN), *args],
        input=stdin,
        capture_output=True,
        env=env,
        timeout=60,
    )


def _wait_for_capture_line(state: Path, timeout_s: float = 30.0) -> dict:
    import time

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        lines = [e for e in _events(state) if "urls_seen" in e]
        if lines:
            return lines[-1]
        time.sleep(0.05)  # polling a condition, not standing in for one
    raise AssertionError(f"the detached worker wrote no capture line: {_events(state)}")


def test_the_hook_entry_point_survives_an_undecodable_byte_under_detach(tmp_path) -> None:
    """The hook's own invocation, over a real pipe. On 0.66.0 the hook process
    exited 1 with a UnicodeDecodeError traceback and never forked the worker."""
    bad = _run_main(["--message-from-stdin", "--detach"], b"bad \xff byte", tmp_path / "bad")
    assert bad.returncode == 0, bad.stderr.decode(errors="replace")
    assert b"Traceback" not in bad.stderr
    assert _wait_for_capture_line(tmp_path / "bad")["errors"] == []

    # Positive control: a clean message takes the same path to the same end.
    good = _run_main(["--message-from-stdin", "--detach"], "Straße".encode(), tmp_path / "good")
    assert good.returncode == 0, good.stderr.decode(errors="replace")
    assert _wait_for_capture_line(tmp_path / "good")["errors"] == []


def test_the_triage_command_with_no_argument_exits_non_zero(tmp_path) -> None:
    """commands/triage.md runs `--triage "$ARGUMENTS"`; with no argument that is
    `--triage ""`, which on 0.66.0 ran a capture and exited 0 ("tag added")."""
    empty = _run_main(["--triage", ""], b"", tmp_path)
    assert empty.returncode == 2, empty.stderr.decode(errors="replace")
    assert b"no URL" in empty.stderr
    assert [e for e in _events(tmp_path) if "urls_seen" in e] == [], "a capture ran"

    # Positive control: a URL that was never captured says so, as documented.
    missing = _run_main(["--triage", "https://fixturehost.org/x"], b"", tmp_path)
    assert missing.returncode == 2
    assert b"URL not found in capture cache:" in missing.stderr

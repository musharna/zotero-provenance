"""Table-driven invariants of cli.py.

hypothesis is not a dev dependency (see LESSONS.md, 2026-12-08), so each
invariant is held over an explicit table of edge inputs instead: empty, None,
unicode, line separators, lone surrogates, very large, negative, duplicates.
No test here touches the network or a real Zotero library.
"""

from __future__ import annotations

import io
import json
import signal
import sys
import unicodedata
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import zotero_capture.cli as cli
from zotero_capture.capture import CaptureFailure, CaptureResult
from zotero_capture.config import ConfigError
from zotero_capture.sqlite_cache import bind_identity, init_db, insert_url
from zotero_capture.url_processing import canonicalize


@pytest.fixture(autouse=True)
def _restore_signals():
    term = signal.getsignal(signal.SIGTERM)
    alrm = signal.getsignal(signal.SIGALRM)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGTERM, term)
    signal.signal(signal.SIGALRM, alrm)


# Strings that have broken line-oriented JSON logs somewhere: separators JSON
# leaves alone in some encoders, a lone surrogate (what surrogateescape makes of
# a bad byte), NUL, RTL marks, astral code points, a very long value.
AWKWARD = [
    "",
    "plain",
    "line\nbreak",
    "carriage\rreturn",
    "unicode line separator",
    "paragraph separator",
    "lone \ud800 surrogate",
    "nul\x00byte",
    "rtl ‮ mark",
    "astral \U0001f600",
    "Straße/ä/日本語",
    '"quoted" \\ back',
    "x" * 100_000,
]


# --- _surface: a total, ordered classification --------------------------------


@pytest.mark.parametrize(
    "env, expected",
    [
        ({}, "local"),
        ({"CLAUDE_CODE_REMOTE": "true"}, "remote"),
        ({"CLAUDE_CODE_REMOTE": "True"}, "local"),  # exact value, as documented
        ({"CLAUDE_CODE_REMOTE": "1"}, "local"),
        ({"CLAUDE_CODE_REMOTE": ""}, "local"),
        ({"CLAUDE_CODE_BRIDGE_SESSION_ID": "b"}, "bridged"),
        ({"CLAUDE_CODE_BRIDGE_SESSION_ID": ""}, "local"),
        ({"CLAUDE_CODE_BRIDGE_SESSION_ID": "b", "CLAUDE_CODE_REMOTE": "true"}, "bridged"),
        ({"CLAUDE_CODE_BRIDGE_SESSION_ID": "", "CLAUDE_CODE_REMOTE": "true"}, "remote"),
    ],
)
def test_surface_is_bridged_before_remote_before_local(env, expected) -> None:
    assert cli._surface(env) == expected


# --- _worker_deadline: total over every numeric code point ---------------------


def _numeric_code_points() -> list[str]:
    return [
        chr(c)
        for c in range(sys.maxunicode + 1)
        if not 0xD800 <= c <= 0xDFFF and (chr(c).isdigit() or chr(c).isnumeric())
    ]


def test_worker_deadline_is_total_over_every_numeric_code_point(monkeypatch) -> None:
    """Every code point str.isdigit/isnumeric admits, alone and repeated: the
    result is always an int signal.alarm accepts, and a single decimal digit
    (other than zero) is honoured as its value."""
    chars = _numeric_code_points()
    assert len(chars) > 1000  # the table is what it claims to be
    for ch in chars:
        for raw in (ch, ch * 3):
            monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", raw)
            got = cli._worker_deadline()
            assert isinstance(got, int) and 1 <= got <= cli._ALARM_MAX_S, (raw, got)
            if raw == ch and ch.isdecimal() and unicodedata.decimal(ch) > 0:
                assert got == unicodedata.decimal(ch), raw
            elif not raw.isdecimal():
                assert got == cli.WORKER_DEADLINE_S, raw


@pytest.mark.parametrize("n", [1, 2, 9, 10, 11])
def test_worker_deadline_bounds_by_digit_count(n, monkeypatch) -> None:
    """Below the alarm limit by length is honoured; past it, the default."""
    raw = "9" * n
    monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", raw)
    expected = int(raw) if int(raw) <= cli._ALARM_MAX_S else cli.WORKER_DEADLINE_S
    assert cli._worker_deadline() == expected


def test_the_deadline_handler_raises_hook_terminated_naming_the_deadline(monkeypatch) -> None:
    monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", "7")
    with pytest.raises(cli.HookTerminated, match="worker deadline 7s"):
        cli._on_deadline(signal.SIGALRM, None)
    with pytest.raises(cli.HookTerminated, match=f"signal {int(signal.SIGTERM)}"):
        cli._on_terminate(signal.SIGTERM, None)
    # Not an Exception: the per-URL loop's `except Exception` must not see it.
    assert not issubclass(cli.HookTerminated, Exception)


# --- _emit_log: exactly one parseable line per capture, whatever the content ---


def _log_lines(path: Path) -> list[str]:
    return path.read_bytes().decode("ascii").splitlines()


@pytest.mark.parametrize("text", AWKWARD, ids=range(len(AWKWARD)))
def test_emit_log_writes_one_ascii_json_line_per_call(text, tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_BRIDGE_SESSION_ID", raising=False)
    log = tmp_path / "deep" / "dir" / "capture.log"  # parents are created
    result = CaptureResult(
        urls_seen=3,
        urls_new=1,
        urls_recurring=1,
        urls_excluded=1,
        claims_recorded=2,
        errors=[CaptureFailure(url=text, code="unexpected", message=text)] * 2,  # duplicates
    )
    for _ in range(2):
        cli._emit_log(
            log,
            project=text,
            context=text,
            result=result,
            latency_ms=5,
            identity={"library_id": "L", "collection_key": "C"},
            pinned_root=None,
            incident_id="i",
            session=text,
        )
    lines = _log_lines(log)  # ASCII: independent of the locale's encoding
    assert len(lines) == 2
    for line in lines:
        obj = json.loads(line)
        assert obj["project"] == text and obj["context"] == text
        assert obj["errors"] == [{"url": text, "code": "unexpected", "message": text}] * 2
        assert (obj["urls_seen"], obj["urls_new"], obj["claims_recorded"]) == (3, 1, 2)
        assert (obj["library"], obj["collection"]) == ("L", "C")
        assert obj["pin_observation"] == "unknown" and "pinned_root" not in obj
        assert ("session" in obj) is bool(text)


@pytest.mark.parametrize(
    "kwargs, present, absent",
    [
        ({}, {"pin_observation"}, {"incident_id", "session", "pinned_root", "refused"}),
        (
            {"incident_id": "abc", "session": "s", "pinned_root": "/r"},
            {"incident_id", "session", "pinned_root"},
            {"pin_observation", "refused", "refused_kind"},
        ),
        (
            {"incident_id": "", "session": "", "pinned_root": ""},
            {"pin_observation"},
            {"incident_id", "session", "pinned_root"},
        ),
    ],
)
def test_emit_log_optional_fields_appear_exactly_when_set(
    kwargs, present, absent, tmp_path
) -> None:
    log = tmp_path / "capture.log"
    cli._emit_log(log, project="p", context=None, result=CaptureResult(), latency_ms=0, **kwargs)
    obj = json.loads(_log_lines(log)[0])
    assert present <= obj.keys()
    assert not (absent & obj.keys())
    assert (obj["library"], obj["collection"]) == ("", "")  # identity=None


def test_emit_log_carries_a_refusal_and_its_class(tmp_path) -> None:
    log = tmp_path / "capture.log"
    result = CaptureResult(refused="stale root", refused_kind="stale-root-refused")
    cli._emit_log(log, project="p", context="c", result=result, latency_ms=0)
    obj = json.loads(_log_lines(log)[0])
    assert (obj["refused"], obj["refused_kind"]) == ("stale root", "stale-root-refused")


# --- _emit_bootstrap_event: bounded, parseable, and never raises ---------------


@pytest.mark.parametrize("text", AWKWARD, ids=range(len(AWKWARD)))
def test_bootstrap_event_is_one_json_line_with_a_bounded_detail(
    text, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path / "state"))
    cli._emit_bootstrap_event("capture-bootstrap-error", text)
    lines = (tmp_path / "state" / "capture.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    obj = json.loads(lines[0])
    assert obj["event"] == "capture-bootstrap-error"
    assert obj["detail"] == text[:500]
    assert obj["version"] == cli.__version__


def test_a_failing_bootstrap_reporter_says_so_on_stderr_and_does_not_raise(
    tmp_path, monkeypatch, capsys
) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    # The state dir is UNDER a regular file: mkdir fails whatever the uid.
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(blocker / "state"))
    cli._emit_bootstrap_event("configuration-error", "x")
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1
    obj = json.loads(err[0])
    assert obj["event"] == "capture-bootstrap-error"
    assert "could not record configuration-error" in obj["detail"]

    # Positive control: a usable state dir records the event itself.
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path / "ok"))
    cli._emit_bootstrap_event("configuration-error", "x")
    assert capsys.readouterr().err == ""
    assert '"configuration-error"' in (tmp_path / "ok" / "capture.log").read_text()


def test_bootstrap_reporter_survives_even_a_broken_stderr(tmp_path, monkeypatch) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(blocker / "state"))
    broken = MagicMock()
    broken.write.side_effect = OSError("EPIPE")
    monkeypatch.setattr(sys, "stderr", broken)
    cli._emit_bootstrap_event("configuration-error", "x")  # must not raise
    broken.write.assert_called_once()


# --- _observed_pinned_root: bookkeeping never breaks a capture -----------------


def test_an_unresolvable_pin_is_none_not_an_exception(monkeypatch) -> None:
    import zotero_capture.registry as registry

    def boom(**_kw):
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(registry, "resolve_pinned", boom)
    assert cli._observed_pinned_root() is None
    monkeypatch.setattr(registry, "resolve_pinned", lambda **_kw: (Path("/pinned"), None))
    assert cli._observed_pinned_root() == str(Path("/pinned"))
    monkeypatch.setattr(registry, "resolve_pinned", lambda **_kw: (None, None))
    assert cli._observed_pinned_root() is None


# --- run_capture: which text is the message -----------------------------------


@pytest.mark.parametrize(
    "message, from_stdin, expected",
    [
        ("inline", False, "inline"),
        ("", False, ""),  # an empty inline message is a message, not "absent"
        (None, False, "from stdin"),
        (None, True, "from stdin"),
        ("inline", True, "from stdin"),  # the flag names the source
    ],
)
def test_run_capture_takes_the_message_from_the_named_source(
    message, from_stdin, expected, tmp_path, monkeypatch
) -> None:
    seen: list[str] = []

    def spy(*, message, **_kw):
        seen.append(message)
        return CaptureResult()

    monkeypatch.setattr(cli, "capture_message", spy)
    monkeypatch.setattr(sys, "stdin", io.StringIO("from stdin"))
    cli.run_capture(
        message=message,
        project="p",
        context=None,
        today=date(2026, 1, 1),
        db_path=tmp_path / "idx.db",
        zotero=MagicMock(),
        title_fetcher=lambda u, **kw: u,
        log_path=tmp_path / "capture.log",
        ledger_path=tmp_path / "health.db",
        message_from_stdin=from_stdin,
    )
    assert seen == [expected]
    assert len(_log_lines(tmp_path / "capture.log")) == 1


# --- run_triage: every refusal leaves the library untouched -------------------

IDENTITY = {
    "api_origin": "https://api.zotero.org",
    "library_type": "user",
    "library_id": "1",
    "collection_key": "C",
}


@pytest.fixture
def indexed(tmp_db: Path) -> Path:
    init_db(tmp_db)
    bind_identity(tmp_db, **IDENTITY)
    insert_url(tmp_db, canonicalize("https://fixturehost.org/a"), "KEY1", date(2026, 1, 1))
    return tmp_db


@pytest.mark.parametrize(
    "url, identity, stale, expected_rc",
    [
        ("https://fixturehost.org/a", IDENTITY, "", 0),
        ("https://FIXTUREHOST.org/a#frag", IDENTITY, "", 0),  # canonicalised first
        ("https://fixturehost.org/a", None, "", 0),  # no identity: not checked
        ("https://fixturehost.org/a", {**IDENTITY, "collection_key": "OTHER"}, "", 2),
        ("https://fixturehost.org/a", {**IDENTITY, "library_id": "2"}, "", 2),
        ("https://fixturehost.org/a", IDENTITY, "running 0.1, 0.2 installed", 3),
        ("https://fixturehost.org/missing", IDENTITY, "", 2),
        ("", IDENTITY, "", 2),
        ("not a url", IDENTITY, "", 2),
    ],
)
def test_run_triage_tags_only_on_success(
    url, identity, stale, expected_rc, indexed, monkeypatch
) -> None:
    monkeypatch.setattr(cli, "stale_reason", lambda *_a: stale)
    z = MagicMock()
    rc = cli.run_triage(url=url, db_path=indexed, zotero=z, identity=identity)
    assert rc == expected_rc
    if rc == 0:
        z.add_tags.assert_called_once_with("KEY1", ["triaged"])
    else:
        z.add_tags.assert_not_called()


# --- main: the exit-code contract ----------------------------------------------


class _FakeClient:
    def __init__(self) -> None:
        self.add_tags = MagicMock(return_value=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ZOTERO_API_KEY", "k")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "1")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "C")
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "user")
    monkeypatch.setenv("ZOTERO_CAPTURE_PROJECT", "proj")
    monkeypatch.delenv("ZOTERO_CAPTURE_DISABLE", raising=False)
    monkeypatch.setattr(cli, "build_client", lambda config, **kw: _FakeClient())
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    return tmp_path


def _fail_with(exc: BaseException):
    def raiser(**_kw):
        raise exc

    return raiser


@pytest.mark.parametrize(
    "failure, event, capture_rc, triage_rc",
    [
        (None, None, 0, 2),  # triage of an uncaptured URL: not found
        (RuntimeError("boom"), "capture-bootstrap-error", 0, 1),
        (OSError("disk"), "capture-bootstrap-error", 0, 1),
        (cli.HookTerminated("terminated by signal 15"), "hook-terminated", 0, 1),
    ],
)
def test_main_never_fails_a_capture_and_reports_every_triage_failure(
    failure, event, capture_rc, triage_rc, configured, monkeypatch
) -> None:
    """A hook path (capture) exits 0 whatever happens: a turn must never be
    blocked. A person's triage exits non-zero on anything but success, a
    termination included: /triage reads exit 0 as "the tag was added"."""
    if failure is not None:
        monkeypatch.setattr(cli, "run_capture", _fail_with(failure))
        monkeypatch.setattr(cli, "run_triage", _fail_with(failure))
    else:
        monkeypatch.setattr(cli, "run_capture", lambda **_kw: CaptureResult())
    db = str(configured / "idx.db")
    assert cli.main(["--message", "m", "--db-path", db]) == capture_rc
    assert cli.main(["--triage", "https://fixturehost.org/a", "--db-path", db]) == triage_rc
    log = configured / "capture.log"
    events = (
        [json.loads(x).get("event") for x in log.read_text().splitlines()] if log.exists() else []
    )
    assert events == ([event, event] if event else [])


def test_main_returns_at_once_when_disabled(monkeypatch) -> None:
    monkeypatch.setenv("ZOTERO_CAPTURE_DISABLE", "1")
    called = MagicMock()
    monkeypatch.setattr(cli, "build_parser", called)
    assert cli.main(["--triage", "x"]) == 0
    called.assert_not_called()


def test_main_on_a_configuration_error_never_builds_a_client(configured, monkeypatch) -> None:
    monkeypatch.setattr(cli, "load_config", _fail_with(ConfigError("no key")))
    built = MagicMock()
    monkeypatch.setattr(cli, "build_client", built)
    assert cli.main(["--message", "m"]) == 0
    assert cli.main(["--triage", "https://fixturehost.org/a"]) == 1
    built.assert_not_called()


def test_the_hook_process_returns_at_once_after_a_detach(configured, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_detach", lambda: True)
    monkeypatch.setattr(cli, "load_config", _fail_with(AssertionError("hook did the work")))
    monkeypatch.setattr(sys, "stdin", io.StringIO("https://fixturehost.org/a"))
    assert cli.main(["--message-from-stdin", "--detach"]) == 0
    assert sys.stdin.read() == "", "the message was read before the fork"


def test_triage_never_detaches(configured, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_detach", _fail_with(AssertionError("triage forked")))
    for url in ("https://fixturehost.org/a", ""):
        assert cli.main(["--triage", url, "--detach"]) == 2


# --- build_client: the timeout is an override, never a silent default --------


@pytest.mark.parametrize("timeout", [None, 0.5, 60.0])
def test_build_client_passes_a_timeout_only_when_given(timeout, monkeypatch) -> None:
    seen: dict = {}

    def fake_client(**kw):
        seen.update(kw)
        return "client"

    monkeypatch.setattr(cli, "ZoteroClient", fake_client)
    config = MagicMock(api_key="k", library_id="1", library_type="user", collection_key="C")
    assert cli.build_client(config, timeout=timeout) == "client"
    assert ("timeout" in seen) is (timeout is not None)
    if timeout is not None:
        assert seen["timeout"] == timeout
    assert seen["web_sources_collection_key"] == "C"

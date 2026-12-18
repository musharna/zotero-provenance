"""Edge inputs that took the whole health check down, and its invariants.

Each defect here was one bad value -- an environment variable, one log record,
one argv id, one `--limit` -- that raised out of `main()`. The hook turns any
crash into "the health check itself failed", so one bad item hid every real
warning beside it, at every session start, because the log is replayed each
time. Every test pairs the bad item with a good one and checks the good one is
still reported.

No Zotero or network call is reachable from this module; the plugin registry
read is replaced with "do not guess" so nothing outside tmp_path is consulted.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from conftest import PLUGIN_ROOT

sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))

from zotero_capture import health, health_cli  # noqa: E402
from zotero_capture.health_ledger import mutation_id, open_incident  # noqa: E402

CHECKER = PLUGIN_ROOT / "scripts" / "zotero_capture_health.py"


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "state"
    d.mkdir()
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(d))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raising=False)
    monkeypatch.setattr(health_cli, "resolve_pinned", lambda own_root=None: (None, None))
    return d


class _Strict:
    """A stdout like a terminal's under en_US.UTF-8: `errors="strict"`.

    pytest's capsys would do, but its strictness is an implementation detail;
    this states the property being tested.
    """

    def __init__(self, encoding: str = "utf-8") -> None:
        self.buffer = io.BytesIO()
        self.stream = io.TextIOWrapper(self.buffer, encoding=encoding, errors="strict")

    def text(self) -> str:
        self.stream.flush()
        return self.buffer.getvalue().decode(self.stream.encoding)


def _main(monkeypatch: pytest.MonkeyPatch, *argv: str, encoding: str = "utf-8"):
    out, err = _Strict(encoding), _Strict(encoding)
    monkeypatch.setattr(sys, "stdout", out.stream)
    monkeypatch.setattr(sys, "stderr", err.stream)
    rc = health_cli.main(list(argv))
    return rc, out.text(), err.text()


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


def _capture(**fields) -> dict:
    """A 0.15-0.18 capture record that proves a stale write (root != its pin)."""
    record = {
        "ts": "2026-08-25T11:40:00-0400",
        "version": "0.3.0",
        "root": "/c/0.3.0",
        "pinned_root": "/c/0.19.0",
        "project": "p",
        "urls_seen": 1,
        "urls_new": 1,
        "urls_recurring": 0,
        "errors": [],
    }
    record.update(fields)
    return record


def _write_log(state: Path, *records: dict) -> None:
    # json.dumps escapes a lone surrogate as \\udcXX, exactly what the CLI's
    # own writer does with a surrogateescape-decoded path.
    (state / "capture.log").write_text("".join(json.dumps(r) + "\n" for r in records))


def _rows(state: Path) -> list[dict]:
    conn = sqlite3.connect(state / "health.db")
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM incidents ORDER BY incident_id")]
    finally:
        conn.close()


def _seed(state: Path, *ids: str) -> None:
    for n, i in enumerate(ids):
        open_incident(
            state / "health.db",
            incident_id=i,
            url=f"https://fixturehost.org/{n}",
            root="/c/0.3.0",
            pinned_root="/c/0.19.0",
            kind="stale",
            ts=f"2026-08-25T11:{n:02d}:00-04:00",
        )


# --- ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS --------------------------------------

# raw value -> the window it must produce ("MAX" is health_cli.MAX_WINDOW).
# `abc` already fell back to the default; `nan`, `inf` and anything a timedelta
# cannot hold raised. A window that fits a timedelta but reaches past year 1
# (1e8, 2e10) is kept as asked: health._cutoff clamps `now - window`, and the
# report names the window the user set.
WINDOW_TABLE = [
    (None, timedelta(hours=24)),
    ("", timedelta(hours=24)),
    ("abc", timedelta(hours=24)),
    ("nan", timedelta(hours=24)),
    ("-nan", timedelta(hours=24)),
    ("NaN", timedelta(hours=24)),
    ("48", timedelta(hours=48)),
    (" 12 ", timedelta(hours=12)),
    ("0", timedelta(0)),
    ("-5", timedelta(0)),
    ("-inf", timedelta(0)),
    ("0.5", timedelta(minutes=30)),
    ("1e6", timedelta(hours=1e6)),
    ("inf", "MAX"),
    ("Infinity", "MAX"),
    ("1e8", timedelta(hours=1e8)),
    ("2e10", timedelta(hours=2e10)),
    ("2.4e10", "MAX"),
    ("1e300", "MAX"),
    ("1e400", "MAX"),
]


@pytest.mark.parametrize(("raw", "expected"), WINDOW_TABLE)
def test_window_value_table(monkeypatch: pytest.MonkeyPatch, raw, expected) -> None:
    if raw is None:
        monkeypatch.delenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raising=False)
    else:
        monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raw)
    if expected == "MAX":
        expected = health_cli.MAX_WINDOW
    assert health_cli._window() == expected


@pytest.mark.parametrize("raw", ["nan", "inf", "1e300", "2e10", "1e8"])
def test_a_bad_window_does_not_blind_the_check(
    state: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """Seen failing: ValueError (nan) or OverflowError (the rest) out of main().

    "abc" already fell back to the default; a value float() accepts but
    timedelta or `now - window` cannot represent raised instead, and the error
    replaced the report it was meant to scope.
    """
    _write_log(
        state,
        {"ts": _now(), "urls_seen": 1, "errors": [{"code": "E1", "message": "m", "url": "u"}]},
    )
    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raw)

    rc, out, _ = _main(monkeypatch)

    assert rc == 0
    assert "1 capture error(s)" in out, out
    assert "E1 (m) for u" in out, out


def test_window_property_any_float_spelling_is_usable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invariant: whatever the variable holds, the window is within
    [0, MAX_WINDOW] and its cutoff is a datetime, which is the one thing
    evaluate() derives from it."""
    spellings = [
        "",
        "x",
        "1",
        "-1",
        "1e-320",
        "5e-324",
        "1.7976931348623157e308",
        "-1.7976931348623157e308",
        "nan",
        "+inf",
        "-inf",
        "1_000",
        "0x10",
        "١٢",  # Arabic-Indic digits: float() accepts them
        "\x7f",
        "9" * 5000,
    ]
    spellings += [f"{m}e{e}" for m, e in itertools.product(("1", "-1", "9.99"), range(0, 320, 7))]
    now = datetime.now().astimezone()
    for raw in spellings:
        monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raw)
        window = health_cli._window()
        assert timedelta(0) <= window <= health_cli.MAX_WINDOW, raw
        assert isinstance(health._cutoff(now, window), datetime), raw


# --- one malformed log record must not stop the migration ---------------------

BAD_RECORDS = [
    pytest.param({"url": {"a": 1}}, id="url-object"),
    pytest.param({"url": ["https://fixturehost.org/x"]}, id="url-list"),
    pytest.param({"url": "https://fixturehost.org/\ud800"}, id="url-lone-surrogate"),
    pytest.param({"root": "/c/caf\udce9"}, id="root-surrogateescape-path"),
    pytest.param({"incident_id": "id-\ud800"}, id="incident-id-lone-surrogate"),
]


@pytest.mark.parametrize("bad", BAD_RECORDS)
def test_one_malformed_record_does_not_take_down_the_migration(
    state: Path, monkeypatch: pytest.MonkeyPatch, bad: dict
) -> None:
    """Seen failing: sqlite3.ProgrammingError (object/list url) or
    UnicodeEncodeError (lone surrogate) out of main(), in EVERY mode -- even
    --ack, so the user could not clear anything -- and at every start, because
    the log is replayed each time."""
    good = _capture(root="/c/0.4.0")
    _write_log(state, good, _capture(**bad))

    rc, out, _ = _main(monkeypatch, "--list-incidents")

    assert rc == 0
    rows = _rows(state)
    # Positive control: the well-formed record beside it is still imported.
    assert any(r["root"] == "/c/0.4.0" for r in rows), rows
    # And the malformed one is not dropped: it still proves a stale write.
    assert len(rows) == 2, rows
    assert len(out.strip().splitlines()) == 2, out
    # The stored text is valid UTF-8 a person can read back.
    for r in rows:
        for value in r.values():
            if isinstance(value, str):
                value.encode("utf-8")


def test_a_malformed_record_imports_under_a_stable_key(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replay must land on the SAME row, or an acknowledged incident reopens."""
    _write_log(state, _capture(root="/c/caf\udce9", incident_id="id-\ud800", url={"k": 1}))

    assert _main(monkeypatch)[0] == 0
    (row,) = _rows(state)
    assert _main(monkeypatch, "--ack", row["incident_id"])[0] == 0
    assert _main(monkeypatch)[0] == 0

    (again,) = _rows(state)
    assert again["incident_id"] == row["incident_id"]
    assert again["status"] == "acknowledged"
    assert again["root"] == "/c/caf\\udce9"


def test_a_well_formed_record_keeps_the_key_the_writer_would_use(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive control for the normalisation: valid text is untouched, so an
    un-journalled record still imports under `mutation_id(id, None)`."""
    _write_log(state, _capture(incident_id="café-中", url="https://fixturehost.org/é"))

    assert _main(monkeypatch)[0] == 0

    (row,) = _rows(state)
    assert row["incident_id"] == mutation_id("café-中", None)
    assert row["url"] == "https://fixturehost.org/é"


# --- output: log text a strict stdout cannot encode ---------------------------


def test_an_unencodable_log_message_does_not_hide_the_report(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen failing: UnicodeEncodeError at print(). The error message came from
    a log record, so a lone surrogate in it replaced the WHOLE report --
    including the open incident beside it -- with "the health check itself
    failed"."""
    _seed(state, "aaa")
    _write_log(
        state,
        {
            "ts": _now(),
            "urls_seen": 1,
            "errors": [{"code": "E1", "message": "bad \ud800", "url": "u"}],
        },
    )

    rc, out, _ = _main(monkeypatch)

    assert rc == 0
    assert "open integrity incident(s)" in out and "aaa" in out, out
    assert "bad \\ud800" in out, out


def test_list_incidents_on_a_non_utf8_stdout(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen failing: UnicodeEncodeError listing a non-ASCII url on an ASCII
    stdout (LANG=C with locale coercion off)."""
    open_incident(
        state / "health.db",
        incident_id="bbb",
        url="https://fixturehost.org/café",
        root="/c/0.3.0",
        pinned_root=None,
        kind="stale",
        ts="2026-08-25T11:40:00-04:00",
    )
    _seed(state, "aaa")

    rc, out, _ = _main(monkeypatch, "--list-incidents", encoding="ascii")

    assert rc == 0
    assert "aaa" in out and "bbb" in out, out
    assert "caf\\xe9" in out, out


def test_unencodable_report_through_the_real_shim(tmp_path: Path) -> None:
    """Real execution: the shim the hook runs, a real process, a real pipe.

    Seen failing: exit 1 with a UnicodeEncodeError traceback, which the hook
    reports as "the health check itself failed" instead of the incident.
    """
    state = tmp_path / "state"
    state.mkdir()
    _seed(state, "aaa")
    _write_log(
        state,
        {
            "ts": _now(),
            "urls_seen": 1,
            "errors": [{"code": "E1", "message": "bad \ud800", "url": "u"}],
        },
        _capture(url={"not": "a string"}),
    )
    env = {**os.environ, "ZOTERO_CAPTURE_STATE_DIR": str(state), "HOME": str(tmp_path / "h")}
    env.pop("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", None)

    proc = subprocess.run(
        [sys.executable, str(CHECKER)], env=env, capture_output=True, text=True, timeout=60
    )

    assert proc.returncode == 0, proc.stderr
    assert "aaa" in proc.stdout, proc.stdout
    assert "bad \\ud800" in proc.stdout, proc.stdout


# --- --ack with an id that is not text ----------------------------------------


def test_ack_with_an_undecodable_id_still_resolves_the_good_one(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen failing: UnicodeEncodeError, and the transaction rolled back, so the
    valid id beside the typo was not acknowledged either.

    argv bytes that are not UTF-8 reach Python as lone surrogates
    (surrogateescape); no incident id can contain one."""
    _seed(state, "aaa", "bbb")

    rc, out, err = _main(monkeypatch, "--ack", "aaa", "\udcff")

    assert rc == 1
    assert "resolved aaa" in out, out
    assert "no open incident with id \\udcff" in err, err
    status = {r["incident_id"]: r["status"] for r in _rows(state)}
    assert status == {"aaa": "acknowledged", "bbb": "open"}


def test_ack_with_undecodable_argv_bytes_through_the_real_shim(tmp_path: Path) -> None:
    """Real execution: raw bytes in argv, as a shell passes them."""
    state = tmp_path / "state"
    state.mkdir()
    _seed(state, "aaa")
    env = {**os.environ, "ZOTERO_CAPTURE_STATE_DIR": str(state), "HOME": str(tmp_path / "h")}

    proc = subprocess.run(
        [os.fsencode(sys.executable), os.fsencode(CHECKER), b"--ack", b"aaa", b"\xff"],
        env=env,
        capture_output=True,
        timeout=60,
    )

    assert proc.returncode == 1, proc.stderr
    assert b"resolved aaa" in proc.stdout, proc.stdout
    assert b"Traceback" not in proc.stderr, proc.stderr
    assert [r["status"] for r in _rows(state)] == ["acknowledged"]


# --- --limit -----------------------------------------------------------------


@pytest.mark.parametrize("limit", [2**63, 10**30])
def test_a_limit_past_sqlite_int64_lists_everything(
    state: Path, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """Seen failing: sqlite3.IntegrityError "datatype mismatch" -- SQLite reads
    a LIMIT past int64 as a REAL. Someone asking for "all of them" got a
    traceback."""
    _seed(state, "aaa", "bbb")

    rc, out, _ = _main(monkeypatch, "--list-incidents", "--limit", str(limit))

    assert rc == 0
    assert [line.split()[0] for line in out.splitlines()] == ["aaa", "bbb"], out


# --- invariants (table-driven; hypothesis is not a dev dependency) -------------


@pytest.mark.parametrize("n", [0, 1, 2, 5])
def test_list_incidents_accounts_for_every_open_incident(
    state: Path, monkeypatch: pytest.MonkeyPatch, n: int
) -> None:
    """shown + "N more" == open count, for every limit; nothing is hidden."""
    ids = [f"id{i:02d}" for i in range(n)]
    _seed(state, *ids)
    for limit in sorted({-5, 0, 1, max(n - 1, 0), n, n + 1, 2**62, 2**63}):
        rc, out, _ = _main(monkeypatch, "--list-incidents", "--limit", str(limit))
        assert rc == 0
        lines = out.splitlines()
        if n == 0:
            assert lines == ["zotero-provenance: no open integrity incidents"]
            continue
        listed = [line.split()[0] for line in lines if not line.startswith("...")]
        more = [line for line in lines if line.startswith("...")]
        expect = min(max(limit, 1), n)
        assert listed == ids[:expect], (limit, out)
        hidden = int(more[0].split()[1]) if more else 0
        assert len(listed) + hidden == n, (limit, out)


ACK_CASES = [
    ["aaa"],
    ["aaa", "aaa"],
    ["aaa", "bbb", "ccc"],
    ["zzz"],
    ["aaa", "zzz"],
    [""],
    ["\udcff"],
    ["aaa", "\udcff", "bbb"],
    ["café"],
    ["AAA"],
    [" aaa"],
]


@pytest.mark.parametrize("ack", ACK_CASES, ids=[repr(c) for c in ACK_CASES])
def test_ack_resolves_exactly_the_open_ids_named(
    state: Path, monkeypatch: pytest.MonkeyPatch, ack: list[str]
) -> None:
    """Exit 0 iff every named id was open; exactly those become acknowledged;
    nothing else changes; every name is reported once as resolved or unknown."""
    open_ids = {"aaa", "bbb", "ccc"}
    _seed(state, *sorted(open_ids))

    rc, out, err = _main(monkeypatch, "--ack", *ack)

    named_open = {i for i in ack if i in open_ids}
    unknown = [i for i in ack if i not in open_ids]
    assert rc == (0 if not unknown else 1), (out, err)
    status = {r["incident_id"]: r["status"] for r in _rows(state)}
    assert {i for i, s in status.items() if s == "acknowledged"} == named_open
    assert out.count("resolved ") == len(named_open), out
    assert err.count("no open incident with id") == len(unknown), err


def test_migration_is_idempotent_and_total_over_field_shapes(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invariant: any combination of field shapes imports without raising, and
    a replay adds no row and reopens nothing."""
    urls = [None, "", "https://fixturehost.org/x", "\ud800", 7, 1.5, True, [], {"u": 1}]
    roots = ["/c/0.3.0", "/c/\udce9", "/c/café", "/" + "r" * 4096]
    ids = [None, "", "abc", "\ud800x", 12, ["l"], {"d": 1}]
    records = [
        _capture(url=u, root=r, incident_id=i, ts=f"2026-08-25T11:{n % 60:02d}:00-0400")
        for n, (u, r, i) in enumerate(itertools.product(urls, roots, ids))
    ]
    _write_log(state, *records)

    assert _main(monkeypatch)[0] == 0
    first = _rows(state)
    assert first, "nothing was imported"
    assert _main(monkeypatch, "--ack-all")[0] == 0
    assert _main(monkeypatch)[0] == 0

    again = _rows(state)
    assert [r["incident_id"] for r in again] == [r["incident_id"] for r in first]
    assert all(r["status"] == "acknowledged" for r in again)


# --- the rest of main(), covered in-process ------------------------------------


def test_queue_and_unfinished_operation_warnings(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real writers' layouts: a queued retry and a run killed mid-step
    (entered and stepped, never exited -- what SIGKILL leaves)."""
    from zotero_capture.opjournal import OperationJournal
    from zotero_capture.sqlite_cache import enqueue_retry

    db = state / "url_index.db"
    enqueue_retry(
        db,
        url_canonical="https://fixturehost.org/q",
        project="p",
        context=None,
        seen_date="2026-08-25",
        error="boom",
        now="2026-08-25T11:40:00-04:00",
    )
    killed = OperationJournal(db, "retire").__enter__()
    killed.step(target="https://t/", action="retire")
    finished = OperationJournal(db, "repair")
    with finished:
        finished.step(target="https://done/", action="repair")

    rc, out, _ = _main(monkeypatch)

    assert rc == 0
    assert "1 capture(s) failed and are queued for retry" in out, out
    assert "a `retire` run started " in out, out
    assert "never finished (1 step(s); last touched https://t/)" in out, out
    assert "repair" not in out, "a run that ended was reported as unfinished"


def test_healthy_state_prints_nothing(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_log(state, {"ts": _now(), "urls_seen": 1, "errors": []})
    assert _main(monkeypatch) == (0, "", "")


def test_ack_all_reports_the_count(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(state, "aaa", "bbb")
    assert _main(monkeypatch, "--ack-all") == (0, "zotero-provenance: resolved 2 incident(s)\n", "")
    assert _main(monkeypatch, "--ack-all") == (0, "zotero-provenance: resolved 0 incident(s)\n", "")


def test_a_crash_under_python_m_exits_3_not_0(tmp_path: Path) -> None:
    """`python -m zotero_capture.health_cli` must not let a crash read as health.

    A directory where health.db belongs makes SQLite raise OperationalError,
    which is not an OSError and so is not one of the evidence failures the
    check reports itself; the module's own `__main__` guard turns it into exit
    3 with the traceback. Positive control: the same command on a sound state
    directory exits 0 and prints nothing.
    """
    env = {**os.environ, "HOME": str(tmp_path / "h"), "PYTHONPATH": str(PLUGIN_ROOT / "scripts")}
    env.pop("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", None)
    cmd = [sys.executable, "-m", "zotero_capture.health_cli"]

    sound = tmp_path / "sound"
    sound.mkdir()
    ok = subprocess.run(
        cmd,
        env={**env, "ZOTERO_CAPTURE_STATE_DIR": str(sound)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (ok.returncode, ok.stdout) == (0, ""), ok.stderr

    broken = tmp_path / "broken"
    (broken / "health.db").mkdir(parents=True)
    _write_log(broken, _capture())
    proc = subprocess.run(
        cmd,
        env={**env, "ZOTERO_CAPTURE_STATE_DIR": str(broken)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 3, (proc.returncode, proc.stdout, proc.stderr)
    assert "sqlite3.OperationalError" in proc.stderr, proc.stderr

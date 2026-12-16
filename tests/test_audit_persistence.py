"""Persistence audit: state written by one run (or version) and read by another.

What this covers, and why each case is here:

* The URL index is migrated in place, one ALTER at a time, on whatever file is
  on disk. A run interrupted partway through MIGRATIONS leaves a half-migrated
  index, and the next open must complete it with the DOCUMENTED "never"
  defaults rather than invent values.
* A file at the index path that is not a SQLite database must be refused, never
  replaced: it may be the only copy of thousands of rows.
* The health ledger, truncated to zero bytes, opens as a valid empty SQLite
  database. "Unreadable means unknown, and unknown is not zero"
  (test_ledger_faults.py) must hold for that shape too, not only for a header
  overwritten with NULs.
* The append-only JSONL files (the operation journal, capture.log) are read by
  a later process. A torn final line is the documented shape of an
  interruption; what the NEXT writer does with it decides whether its own
  record survives.
* The plugin registry is another program's file, read on every capture and
  every session start.

Every Zotero and network call is mocked. Nothing here reaches a real library.

Tests marked `xfail(strict=True)` reproduce a defect in the current code; each
names the exception it fails with, so it counts as xfail only for the stated
reason, and flips to an XPASS failure the moment the defect is fixed.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from conftest import PLUGIN_ROOT, clean_env
from zotero_capture import sqlite_cache
from zotero_capture.capture import capture_message
from zotero_capture.health import evaluate
from zotero_capture.opjournal import OperationJournal, journal_path, unfinished_operations
from zotero_capture.registry import resolve_pinned
from zotero_capture.sqlite_cache import (
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    retry_queue_entries,
    row_for_url,
)
from zotero_capture.zotero_client import ZoteroError

CHECKER = PLUGIN_ROOT / "scripts" / "zotero_capture_health.py"
SEEN = date(2026, 5, 5)
URL_A = "https://fixturehost.org/alpha"
URL_B = "https://fixturehost.org/beta"


def _run_checker(state: Path, *args: str) -> subprocess.CompletedProcess:
    """The real SessionStart checker, in a process that reads nothing of this machine."""
    return subprocess.run(
        [sys.executable, str(CHECKER), *args],
        env=clean_env(state),
        capture_output=True,
        text=True,
        timeout=60,
    )


# --- the URL index: half-migrated, foreign, and recreated files --------------

# url_index as it stood after the first four migrations and before the rest:
# what an index looks like when the process applying MIGRATIONS was killed
# between the `hashed_at` ALTER and the `last_outcome` one.
HALF_MIGRATED = """
CREATE TABLE url_index (
    url_canonical TEXT PRIMARY KEY,
    zotero_key    TEXT NOT NULL,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    pending_key   TEXT NOT NULL DEFAULT '',
    claimed_at    TEXT NOT NULL DEFAULT '',
    content_hash  TEXT NOT NULL DEFAULT '',
    hashed_at     TEXT NOT NULL DEFAULT ''
);
"""


def test_a_half_migrated_index_is_completed_with_the_documented_never_values(
    tmp_path: Path,
) -> None:
    """Every column added after the interruption must read as "never recorded".

    The defaults ARE the migration (sqlite_cache.py's MIGRATIONS comments): -1
    bytes means the length was never recorded, '' means never verified / never
    redirected / no sketch. A default of 0 bytes would claim a zero-byte
    document for a row that was hashed in full.
    """
    db = tmp_path / "half.db"
    with sqlite3.connect(db) as raw:
        raw.executescript(HALF_MIGRATED)
        raw.execute(
            "INSERT INTO url_index VALUES (?, 'KEY1AAAA', '2026-05-01', '2026-05-03',"
            " '', '', 'abc123', '2026-05-02T00:00:00+00:00')",
            (URL_A,),
        )

    row = row_for_url(db, URL_A)

    # Positive control: what was already on disk survives the completion exactly.
    assert {k: row[k] for k in ("zotero_key", "first_seen", "last_seen", "content_hash")} == {
        "zotero_key": "KEY1AAAA",
        "first_seen": "2026-05-01",
        "last_seen": "2026-05-03",
        "content_hash": "abc123",
    }
    assert row["hashed_at"] == "2026-05-02T00:00:00+00:00"
    # The columns the interrupted run never reached, at their "never" values.
    original = (
        "url_canonical",
        "zotero_key",
        "first_seen",
        "last_seen",
        "pending_key",
        "claimed_at",
        "content_hash",
        "hashed_at",
    )
    assert {k: row[k] for k in row if k not in original} == {
        "last_outcome": "",
        "last_attempt_at": "",
        "final_url": "",
        "hash_bytes": -1,
        "hash_truncated": 0,
        "verified_at": "",
        "verify_outcome": "",
        "stable_digest": "",
        "stable_bytes": -1,
        "stable_algo": "",
        "content_sketch": "",
        "content_sketch_algo": "",
    }
    # And the tables SCHEMA adds are there to write into.
    assert enqueue_retry(
        db,
        url_canonical=URL_A,
        project="p",
        context=None,
        seen_date="2026-05-05",
        error="e",
        now="2026-05-05T00:00:00+00:00",
    )
    assert [e["url_canonical"] for e in retry_queue_entries(db)] == [URL_A]


def test_a_file_that_is_not_an_index_is_refused_and_left_byte_for_byte(
    tmp_path: Path,
) -> None:
    """Opening must never "repair" a foreign file into an empty index.

    The deployed index holds thousands of rows. If a later version answered a
    damaged header by recreating the file, the loss would be silent and total.
    """
    # Positive control: a zero-byte file IS a valid empty SQLite database, and
    # opening it yields a fully usable index rather than an error.
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    insert_url(empty, URL_A, "KEY1AAAA", SEEN)
    assert lookup_url(empty, URL_A) == {
        "url_canonical": URL_A,
        "zotero_key": "KEY1AAAA",
        "first_seen": "2026-05-05",
        "last_seen": "2026-05-05",
        "pending_key": "",
        "claimed_at": "",
    }

    foreign = tmp_path / "foreign.db"
    payload = b"this is a capture log, not an index\n" * 200
    foreign.write_bytes(payload)

    with pytest.raises(sqlite3.DatabaseError, match="file is not a database"):
        lookup_url(foreign, URL_A)
    with pytest.raises(sqlite3.DatabaseError, match="file is not a database"):
        insert_url(foreign, URL_A, "KEY1AAAA", SEEN)

    assert foreign.read_bytes() == payload
    assert str(foreign) not in sqlite_cache._SCHEMA_READY, (
        "a failed open must not be remembered as schema-ready"
    )


@pytest.mark.xfail(
    strict=True,
    raises=sqlite3.OperationalError,
    reason="_SCHEMA_READY caches by path for the process, so an index file removed "
    "and recreated in-process is opened with no tables: 'no such table: url_index'",
)
def test_an_index_recreated_inside_one_process_is_opened_with_its_schema(
    tmp_path: Path,
) -> None:
    """`_connect` promises "there is no way to open this index and see a stale one".

    `bind_identity`'s own refusal tells the user to "delete this index to
    rebuild it", and a maintenance pass or the detached worker can be running
    when they do. The next open recreates an EMPTY file, but the path is still
    in the per-process `_SCHEMA_READY` set, so no table is created and every
    call fails until the process exits.
    """
    db = tmp_path / "index.db"
    init_db(db)
    insert_url(db, URL_A, "KEY1AAAA", SEEN)
    # Positive control: the index as first opened works.
    assert lookup_url(db, URL_A)["zotero_key"] == "KEY1AAAA"

    db.unlink()

    # A fresh index has no rows: None, not an exception.
    assert lookup_url(db, URL_A) is None
    insert_url(db, URL_B, "KEY2BBBB", SEEN)
    assert lookup_url(db, URL_B)["zotero_key"] == "KEY2BBBB"


# --- the retry queue under two writers ---------------------------------------


class _InterleavedConnection:
    """A real connection that lets another session try to commit at one point.

    Simulates the interleaving two hook workers produce when one Zotero outage
    fails the same recurring URL for both: B's enqueue arrives between A's
    existence check and A's INSERT. B does not wait (timeout=0): if A holds the
    write lock there, B records that it was shut out and enqueues for real once
    A is done, which is what B's busy timeout does in production.
    """

    def __init__(self, conn: sqlite3.Connection, db: Path, url: str, state: dict):
        self._conn = conn
        self._db = db
        self._url = url
        self._state = state

    def execute(self, sql, *params):
        cursor = self._conn.execute(sql, *params)
        if not self._state["fired"] and sql.startswith("SELECT attempts FROM retry_queue"):
            self._state["fired"] = True
            other = sqlite3.connect(self._db, timeout=0)
            try:
                with other:
                    other.execute(
                        "INSERT INTO retry_queue (url_canonical, project, context, seen_date,"
                        " first_failed, last_failed, attempts, last_error)"
                        " VALUES (?, 'other-session', NULL, '2026-05-05',"
                        " '2026-05-05T09:00:00+00:00', '2026-05-05T09:00:00+00:00', 1, 'outage')",
                        (self._url,),
                    )
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc):
                    raise
                self._state["shut_out"] = True
            finally:
                other.close()
        return cursor

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _recurring_index(db: Path) -> None:
    init_db(db)
    insert_url(db, URL_A, "KEYAAAAA", date(2026, 5, 1))


def _zotero_failing_on_a() -> MagicMock:
    z = MagicMock()
    z.post_webpage_item.return_value = "KEYBBBBB"

    def add_tags(key, tags, **_kwargs):
        if key == "KEYAAAAA":
            raise ZoteroError("simulated 503")
        return True

    z.add_tags.side_effect = add_tags
    return z


def _capture(db: Path, zotero: MagicMock):
    return capture_message(
        message=f"See {URL_A} and {URL_B}.",
        project_slug="proj",
        context=None,
        today=SEEN,
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda url: "A title",
    )


def test_two_sessions_queueing_one_url_count_an_attempt_and_finish_the_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`enqueue_retry` promises a re-queue "updates it in place and counts an attempt".

    It used to read `SELECT attempts` and then INSERT, with nothing holding the
    two together. When another session queued the same URL in between, the
    INSERT hit the PRIMARY KEY, and because that happens inside capture's
    `except ZoteroError` handler the IntegrityError escaped `capture_message`:
    the URL's own failure was not recorded and every later URL in the message
    (URL_B here) was never captured. The read and the write now share one
    write transaction, so the other session is shut out until A commits.
    """
    # Positive control: the same message, no concurrent writer.
    calm = tmp_path / "calm.db"
    _recurring_index(calm)
    zotero = _zotero_failing_on_a()
    result = _capture(calm, zotero)
    assert [(e.url, e.code) for e in result.errors] == [(URL_A, "zotero_error")]
    assert result.urls_new == 1
    assert [(e["url_canonical"], e["attempts"]) for e in retry_queue_entries(calm)] == [(URL_A, 1)]
    assert lookup_url(calm, URL_B)["zotero_key"] == "KEYBBBBB"

    raced = tmp_path / "raced.db"
    _recurring_index(raced)
    state = {"fired": False, "shut_out": False}
    real_connect = sqlite_cache._connect
    monkeypatch.setattr(
        sqlite_cache,
        "_connect",
        lambda path: _InterleavedConnection(real_connect(path), raced, URL_A, state),
    )

    result = _capture(raced, _zotero_failing_on_a())
    monkeypatch.setattr(sqlite_cache, "_connect", real_connect)

    assert state["fired"], "the interleaving under test never happened"
    assert state["shut_out"], "the other session wrote between A's read and A's write"
    # The other session's enqueue, once A has released the lock.
    assert enqueue_retry(
        raced,
        url_canonical=URL_A,
        project="other-session",
        context=None,
        seen_date="2026-05-05",
        error="outage",
        now="2026-05-05T09:00:00+00:00",
    )
    assert [(e.url, e.code) for e in result.errors] == [(URL_A, "zotero_error")]
    assert result.urls_new == 1
    assert lookup_url(raced, URL_B)["zotero_key"] == "KEYBBBBB"
    assert [(e["url_canonical"], e["attempts"]) for e in retry_queue_entries(raced)] == [(URL_A, 2)]


# --- the health ledger truncated to nothing ----------------------------------


def test_a_ledger_truncated_to_zero_bytes_is_not_reported_as_healthy(tmp_path: Path) -> None:
    """Zero bytes is a valid, EMPTY SQLite database, with no `incidents` table.

    test_ledger_faults.py pins the rule for a ledger whose pages were
    overwritten. A zero-length ledger is the other shape a torn write leaves,
    and it is the one a tempting fix ("no such table means no incidents")
    would silently turn into a clean bill of health, because SQLite opens it
    without complaint.
    """
    # Positive control: no ledger at all is a healthy install and stays silent.
    ok_state = tmp_path / "ok" / "state"
    ok_state.mkdir(parents=True)
    ok = _run_checker(ok_state)
    assert (ok.returncode, ok.stdout) == (0, ""), ok

    bad_state = tmp_path / "bad" / "state"
    bad_state.mkdir(parents=True)
    (bad_state / "health.db").write_bytes(b"")
    bad = _run_checker(bad_state)
    assert not (bad.returncode == 0 and bad.stdout == ""), (
        "a truncated ledger produced the same silence as a healthy install"
    )

    listed = _run_checker(bad_state, "--list-incidents")
    assert "no open integrity incidents" not in listed.stdout, listed
    assert listed.returncode != 0, listed


# --- append-only JSONL written by one run and read by the next ---------------


def test_an_undecodable_byte_in_the_journal_does_not_hide_an_interrupted_run(
    tmp_path: Path,
) -> None:
    """A journal is read back by a later process that did not write it.

    A byte that is not UTF-8 (a disk error, a foreign editor) must cost at most
    the line it is on: an interrupted run elsewhere in the file is the finding.
    """
    db = tmp_path / "index.db"
    done = OperationJournal(db, "prune")
    with done:
        done.step(target="KDONE", action="trash")
    # Positive control: a run that ended is not reported.
    assert unfinished_operations(db) == []

    with journal_path(db).open("ab") as fh:
        fh.write(b'{"event": "note", "op_id": "x", "detail": "\xff\xfe"}\n')
    interrupted = OperationJournal(db, "repair", args="--apply")
    interrupted.__enter__()
    interrupted.step(target="https://fixturehost.org/old", action="rewrite")

    ops = unfinished_operations(db)

    assert [(o["command"], o["args"], o["steps"], o["last_target"]) for o in ops] == [
        ("repair", "--apply", 1, "https://fixturehost.org/old")
    ]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="OperationJournal._write appends after a torn final line without a "
    "separator, so the next run's start record merges into it and is lost",
)
def test_a_run_after_a_torn_journal_tail_is_still_reported_when_interrupted(
    tmp_path: Path,
) -> None:
    """read_events skips a torn line, correctly. The writer then breaks the NEXT one.

    A run killed mid-append leaves `{"event": "step", "seq": 2, "tar` with no
    newline. The next run opens the file for append and writes its start record
    straight onto that fragment, so the merged line is unparseable and the new
    run's `start` is gone. If that run is interrupted too, `unfinished_operations`
    -- and the health check that prints it -- cannot see it at all.
    """
    # Positive control: two interrupted runs with no torn line are both reported.
    clean = tmp_path / "clean" / "index.db"
    first = OperationJournal(clean, "prune")
    first.__enter__()
    first.step(target="K1", action="trash")
    second = OperationJournal(clean, "repair")
    second.__enter__()
    second.step(target="U2", action="rewrite")
    assert {(o["command"], o["last_target"]) for o in unfinished_operations(clean)} == {
        ("prune", "K1"),
        ("repair", "U2"),
    }

    torn = tmp_path / "torn" / "index.db"
    first = OperationJournal(torn, "prune")
    first.__enter__()
    first.step(target="K1", action="trash")
    with journal_path(torn).open("a", encoding="utf-8") as fh:
        fh.write('{"event": "step", "seq": 2, "tar')  # killed mid-append
    second = OperationJournal(torn, "repair")
    second.__enter__()
    second.step(target="U2", action="rewrite")

    assert {(o["command"], o["last_target"]) for o in unfinished_operations(torn)} == {
        ("prune", "K1"),
        ("repair", "U2"),
    }


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="cli._emit_bootstrap_event appends after a torn capture.log line without "
    "a separator; the refusal it records merges into the fragment and health never sees it",
)
def test_a_refusal_logged_after_a_torn_capture_log_line_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """health._each calls a torn FINAL line ordinary, and it is -- while it is final.

    The writer was killed mid-append (the hook's `timeout`, a SIGKILL). The next
    record -- here a `configuration-error` refusal, the event a fresh install
    with no credentials emits on every cited URL -- is appended directly onto the
    fragment. The merged line parses as nothing, so the health check reports
    "no readable records" and never names the refusal. `cli._emit_log`
    (cli.py:338) appends the same way.
    """
    from zotero_capture.cli import _emit_bootstrap_event

    def warnings_for(state: Path) -> list[str]:
        with (state / "capture.log").open(encoding="utf-8") as lines:
            return evaluate(
                lines,
                pinned_root=None,
                now=datetime.now().astimezone(),
                window=timedelta(hours=24),
            )

    prefix = "1 refusal(s) recorded in the last 24 hours (configuration-error; newest "

    # Positive control: the same event on a log with no torn line is reported.
    clean = tmp_path / "clean"
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(clean))
    _emit_bootstrap_event("configuration-error", "missing ZOTERO_API_KEY")
    clean_warnings = warnings_for(clean)
    assert len(clean_warnings) == 1 and clean_warnings[0].startswith(prefix), clean_warnings

    torn = tmp_path / "torn"
    torn.mkdir()
    (torn / "capture.log").write_text('{"ts": "2026-12-01T10:00:00+0000", "even', "utf-8")
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(torn))
    _emit_bootstrap_event("configuration-error", "missing ZOTERO_API_KEY")
    torn_warnings = warnings_for(torn)

    assert any(w.startswith(prefix) for w in torn_warnings), torn_warnings


# --- the plugin registry: another program's file ------------------------------


def _write_registry(home: Path, install_path: str) -> Path:
    registry = home / ".claude" / "plugins" / "installed_plugins.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "zotero-provenance@fixture-market": [
                        {
                            "scope": "user",
                            "installPath": install_path,
                            "version": "0.66.0",
                            "lastUpdated": "2026-12-01T00:00:00.000Z",
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    return registry


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="registry.resolve_pinned catches only OSError around Path.resolve(); a NUL "
    "in installPath raises ValueError, and the SessionStart health check crashes on it",
)
def test_a_registry_path_with_a_nul_byte_resolves_to_do_not_guess(tmp_path: Path) -> None:
    """`resolve_pinned` documents (None, None) as its answer to any registry it
    cannot use, and wraps `Path(raw).resolve()` in `except OSError` for exactly
    that. A NUL in `installPath` (valid JSON: "\\u0000") makes `resolve()` raise
    ValueError instead -- the class LESSONS.md records for `inet_aton` and
    `Path.exists`. capture and staleness wrap the call in `except Exception`;
    the health checker does not, so every session start prints a traceback and
    exits non-zero instead of reporting the log.
    """
    # Positive control: a well-formed registry, through the real checker.
    ok_state = tmp_path / "ok" / "state"
    ok_state.mkdir(parents=True)
    root = tmp_path / "cache-root"
    root.mkdir()
    registry = _write_registry(ok_state / ".home", str(root))
    assert resolve_pinned(own_root=None, registry_path=registry) == (
        root.resolve(),
        datetime.fromisoformat("2026-12-01T00:00:00+00:00"),
    )
    ok = _run_checker(ok_state)
    assert (ok.returncode, ok.stdout, ok.stderr) == (0, "", ""), ok

    bad_state = tmp_path / "bad" / "state"
    bad_state.mkdir(parents=True)
    bad_registry = _write_registry(bad_state / ".home", str(root) + "\x00evil")
    bad = _run_checker(bad_state)
    assert (bad.returncode, bad.stdout) == (0, ""), (
        f"the health check crashed on a registry it should decline to read: {bad.stderr!r}"
    )
    assert resolve_pinned(own_root=None, registry_path=bad_registry) == (None, None)

"""Defects found by a correctness review of `sqlite_cache`, one test per defect.

Each test below was run against the unfixed module and seen to fail for the
reason its docstring states; each carries a positive control showing the
legitimate path still works. No test here touches Zotero or the network: the
module under test is the local index only.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from zotero_capture import sqlite_cache as sc
from zotero_capture.sqlite_cache import (
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    retry_queue_entries,
    rows_needing_hash,
    rows_with_hash,
    set_content_hash,
    update_last_seen,
)

# --- a failed open must not leak its connection -------------------------------


def _track_connections(monkeypatch) -> list[sqlite3.Connection]:
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def tracking(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sc.sqlite3, "connect", tracking)
    return opened


def _is_closed(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("SELECT 1")
    except sqlite3.ProgrammingError:  # "Cannot operate on a closed database."
        return True
    except sqlite3.DatabaseError:  # open, on a file that is not a database
        return False
    return False


def test_an_index_that_cannot_be_opened_does_not_leak_its_connection(
    tmp_path: Path, monkeypatch
) -> None:
    """`_connect` opened the connection and then ran the PRAGMA and the schema
    on it with nothing to close it if either raised. A file that is not a
    database (or a migration that times out on the write lock) raised out of
    `_connect` with the connection still open: one leaked file descriptor per
    attempt, in a worker that opens the index once per URL."""
    opened = _track_connections(monkeypatch)

    good = tmp_path / "good.db"
    assert lookup_url(good, "https://example.org/a") is None  # positive control
    assert opened and all(_is_closed(c) for c in opened)

    opened.clear()
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a database\n" * 200)
    with pytest.raises(sqlite3.DatabaseError, match="not a database"):
        lookup_url(bad, "https://example.org/a")
    assert len(opened) == 1
    assert _is_closed(opened[0]), "the connection to the unreadable index was left open"


# --- enqueue_retry is check-then-act across two processes -----------------------


class _Interleaved:
    """A connection that lets another writer act once, right after this one's
    first statement touching `table` -- the window two capture processes share
    when both fail on the same URL at once."""

    def __init__(self, conn: sqlite3.Connection, table: str, competitor) -> None:
        self._conn = conn
        self._table = table
        self._competitor = competitor
        self._fired = False

    def execute(self, sql, params=()):
        cursor = self._conn.execute(sql, params)
        if not self._fired and self._table in sql:
            self._fired = True
            self._competitor()
        return cursor

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_two_processes_queueing_one_url_at_once_do_not_crash(tmp_path: Path, monkeypatch) -> None:
    """enqueue_retry read whether the URL was queued, then INSERTed, on an
    autocommit connection. A second process enqueueing the same URL between
    the two made the INSERT raise IntegrityError -- out of capture's
    `except ZoteroError` handler, so the whole message was lost, not just the
    URL whose write had failed."""
    db = tmp_path / "i.db"
    init_db(db)
    url = "https://example.org/race"
    common = dict(project="p", context=None, seen_date="2026-12-01")

    # Positive control: the sequential path queues and counts.
    assert enqueue_retry(
        db, url_canonical="https://example.org/solo", error="e", now="T0", **common
    )
    assert [e["attempts"] for e in retry_queue_entries(db)] == [1]

    deferred: list[bool] = []

    def other_process() -> None:
        other = sqlite3.connect(db, timeout=0, isolation_level=None)
        try:
            other.execute(
                "INSERT INTO retry_queue (url_canonical, project, context, seen_date,"
                " first_failed, last_failed, attempts, last_error)"
                " VALUES (?, 'p', NULL, '2026-12-01', 'T1', 'T1', 1, 'theirs')",
                (url,),
            )
        except sqlite3.OperationalError as e:
            # The other process is made to wait for our write, as it would be
            # in production (busy_timeout); it retries once we are done.
            assert "locked" in str(e)
            deferred.append(True)
        finally:
            other.close()

    real_connect = sc._connect
    monkeypatch.setattr(
        sc, "_connect", lambda p: _Interleaved(real_connect(p), "retry_queue", other_process)
    )
    try:
        assert enqueue_retry(db, url_canonical=url, error="ours", now="T2", **common)
    except sqlite3.IntegrityError as e:  # the defect
        pytest.fail(f"a concurrent enqueue of the same URL crashed this one: {e}")
    monkeypatch.setattr(sc, "_connect", real_connect)
    assert deferred, "the other writer got in between this call's read and its write"
    assert enqueue_retry(db, url_canonical=url, error="theirs", now="T3", **common)

    rows = {e["url_canonical"]: e for e in retry_queue_entries(db)}
    assert set(rows) == {url, "https://example.org/solo"}
    assert rows[url]["attempts"] == 2, "both failures must be counted, neither lost"


# --- only_host must be a boundary on the HOST, not on the URL string -----------

_HOST_CASES = [
    # (url, in scope of "wikipedia.org")
    ("https://wikipedia.org/a", True),  # positive control
    ("https://en.wikipedia.org", True),  # positive control: subdomain, site root
    ("https://wikipedia.org:8443/b", True),  # a port: was silently skipped
    ("https://en.wikipedia.org:8443", True),  # a port on a site root
    ("https://user@en.wikipedia.org/c", True),  # userinfo: storable, kept by canonicalize
    ("https://evil.test/x.wikipedia.org/y", False),  # the name inside a PATH
    ("https://evil.test/r?u=https://a.wikipedia.org", False),  # inside a QUERY
    ("https://evil.test/x.wikipedia.org", False),  # path that ENDS like the host
    ("https://wikipedia.org@evil.test/", False),  # the host is evil.test
    ("https://notwikipedia.org/a", False),  # existing control
    ("https://wikipedia.org.evil.test/a", False),  # existing control
]


@pytest.mark.parametrize("url,in_scope", _HOST_CASES)
def test_only_host_is_decided_by_the_host_of_the_url(
    tmp_path: Path, url: str, in_scope: bool
) -> None:
    """`_host_boundary` built LIKE patterns, and `%` in `https://%.host/%`
    matches ANY run of characters, `/` and `?` included. So a scoped re-run of
    wikipedia.org also fetched evil.test whenever the name appeared, dot-led, in
    a path or query, while a port (`:8443`) after the host matched no pattern
    and those rows were skipped. Both directions report a scoped run that is not
    the scope asked for."""
    db = tmp_path / "i.db"
    insert_url(db, url, "KEYAAAAA", date(2026, 5, 5))
    insert_url(db, "https://wikipedia.org/control", "KEYBBBBB", date(2026, 5, 5))
    for u in (url, "https://wikipedia.org/control"):
        set_content_hash(
            db,
            u,
            content_hash="h",
            hashed_at="T",
            covers_bytes=1,
            complete=True,
            sketch="",
            sketch_algo="",
        )
    got = {r["url_canonical"] for r in rows_with_hash(db, only_host="wikipedia.org")}
    # The control row is in scope, so a filter matching nothing cannot pass.
    assert "https://wikipedia.org/control" in got
    assert (url in got) is in_scope


@pytest.mark.parametrize("url,in_scope", _HOST_CASES)
def test_only_host_on_the_hashing_path_agrees(tmp_path: Path, url: str, in_scope: bool) -> None:
    """`rows_needing_hash` shares the clause; the same table must hold there."""
    db = tmp_path / "i.db"
    insert_url(db, url, "KEYAAAAA", date(2026, 5, 5))
    insert_url(db, "https://wikipedia.org/control", "KEYBBBBB", date(2026, 5, 5))
    got = {r["url_canonical"] for r in rows_needing_hash(db, only_host="wikipedia.org")}
    assert "https://wikipedia.org/control" in got
    assert (url in got) is in_scope


# --- last_seen is the LATEST sighting -------------------------------------------


def test_last_seen_never_moves_backwards(tmp_path: Path) -> None:
    """A drain replays a queued URL with the date it was SEEN (drain_queue.py
    passes `today=date.fromisoformat(entry["seen_date"])`), and the recurring
    branch of capture then calls update_last_seen with that date. A URL queued
    on Dec 1 and cited again successfully on Dec 3 therefore had last_seen
    rewound to Dec 1 by the Dec 4 drain -- and could end up before first_seen."""
    db = tmp_path / "i.db"
    url = "https://example.org/a"
    insert_url(db, url, "KEYAAAAA", date(2026, 12, 1))

    update_last_seen(db, url, date(2026, 12, 3))  # positive control: advances
    assert lookup_url(db, url)["last_seen"] == "2026-12-03"

    update_last_seen(db, url, date(2026, 12, 2))  # an older replayed sighting
    assert lookup_url(db, url)["last_seen"] == "2026-12-03"

    with pytest.raises(KeyError):  # a missing row is still reported
        update_last_seen(db, "https://example.org/missing", date(2026, 12, 9))


# --- a limit SQLite cannot hold is a usage error, not a database error ----------


def test_a_limit_past_int64_is_refused_as_a_value_error(tmp_path: Path) -> None:
    """`_limit_clause` refused a negative limit with ValueError but passed any
    large one through, and SQLite reads an integer literal past 2**63-1 as a
    REAL: `LIMIT 100000000000000000000` raised sqlite3.IntegrityError
    ("datatype mismatch") out of every listing a CLI could pass `--limit` to."""
    db = tmp_path / "i.db"
    insert_url(db, "https://example.org/a", "KEYAAAAA", date(2026, 5, 5))
    # Positive control: the largest limit SQLite can hold works and means "all".
    assert len(rows_needing_hash(db, limit=2**63 - 1)) == 1
    for listing in (rows_needing_hash, rows_with_hash, retry_queue_entries):
        with pytest.raises(ValueError, match="limit"):
            listing(db, limit=2**63)

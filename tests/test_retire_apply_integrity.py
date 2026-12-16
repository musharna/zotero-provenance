"""apply_retire must destroy exactly the row it planned, and record exactly that.

The plan is a snapshot; the apply runs later, one Zotero round trip per step, so
by step N the index has had N network calls' worth of time to change under it.
Each test below changes the index inside that window and checks two things in
the same test: that the change survived (the defect), and that the planned work
still happened (the positive control).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

from zotero_capture.retire import apply_retire, journal_path, plan_retire
from zotero_capture.sqlite_cache import (
    init_db,
    queue_pending_tags,
    release_url,
    reserve_url,
)

JUNK = "https://files.rcsb.org/download/{ID}.pdb"
OTHER_JUNK = "https://ftp.ebi.ac.uk/pub/${VERSION}/interproscan.tar.gz"


def _connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _insert(db: Path, url: str, key: str, *, first_seen: str = "2026-01-01") -> None:
    with closing(_connect(db)) as conn:
        conn.execute(
            "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
            " VALUES (?, ?, ?, ?)",
            (url, key, first_seen, first_seen),
        )


def _rows(db: Path) -> list[dict]:
    with closing(_connect(db)) as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT url_canonical, zotero_key, pending_key, claimed_at FROM url_index"
            )
        ]


def _index(db: Path) -> dict[str, dict]:
    with closing(_connect(db)) as conn:
        return {r["url_canonical"]: dict(r) for r in conn.execute("SELECT * FROM url_index")}


def _journal(db: Path) -> list[dict]:
    path = journal_path(db)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class _Zotero:
    """Trashes by recording, and can run a callback inside the round trip."""

    def __init__(self, during=None) -> None:
        self.trashed: list[str] = []
        self._during = during

    def trash_item(self, key: str, *, expect_url: str | None = None) -> bool:
        if self._during is not None:
            self._during(key, expect_url)
        self.trashed.append(key)
        return True


def test_a_row_only_step_does_not_delete_a_claim_taken_since_the_plan(tmp_path: Path) -> None:
    """The compare-and-swap checked the key, and "" matches a live claim too.

    plan_retire leaves an empty key WITH a pending_key alone: that is capture's
    reservation between reserve_url() and the POST, and deleting it strands the
    item the POST creates. But the apply re-checked only `zotero_key = ''`, so
    a legacy row planned as row-only, dropped and re-reserved before the apply
    reached it, had the live claim deleted in its place.
    """
    db = tmp_path / "idx.db"
    init_db(db)
    _insert(db, JUNK, "")  # a legacy row: no key, no claim
    _insert(db, OTHER_JUNK, "")
    steps = plan_retire(_rows(db))
    assert sorted(s.url for s in steps) == sorted([JUNK, OTHER_JUNK])
    assert all(not s.zotero_key for s in steps)

    # Between plan and apply: the row goes and capture reserves the URL afresh.
    assert release_url(db, JUNK)
    assert reserve_url(db, JUNK, date(2026, 12, 1), pending_key="LIVECLAIM")

    counts = apply_retire(steps, db_path=db, zotero=_Zotero(), connect=_connect)

    left = _index(db)
    assert JUNK in left, "a live reservation was deleted as if it were the planned row"
    assert left[JUNK]["pending_key"] == "LIVECLAIM"
    # Nor is the claim written down as retired: the journal holds removed rows.
    claimed = [e for e in _journal(db) if (e["row"] or {}).get("pending_key") == "LIVECLAIM"]
    assert claimed == [], f"a live claim was journalled as retired: {claimed}"
    # Positive control: the row that was NOT touched since the plan still goes.
    assert OTHER_JUNK not in left
    # And the summary says so: one row dropped, one step refused. Counting the
    # refused step as "dropped without an item" told the operator the unsafe
    # thing had happened (PR #82 review).
    assert counts == {"trashed": 0, "row_only": 1, "failed": 0, "skipped": 1}


def test_the_journal_never_records_a_replacement_row_as_retired(tmp_path: Path) -> None:
    """The journal read selected by URL alone, the delete by URL and key.

    So when the row was replaced between plan and apply, the delete correctly
    refused, but the journal had already recorded the REPLACEMENT's row and its
    queued sightings under "retired_at": a recovery record for a row this run
    never removed, under a key it never planned.
    """
    db = tmp_path / "idx.db"
    init_db(db)
    _insert(db, JUNK, "K1")
    _insert(db, OTHER_JUNK, "K3")
    steps = plan_retire(_rows(db))
    assert sorted(s.zotero_key for s in steps) == ["K1", "K3"]

    with closing(_connect(db)) as conn:
        conn.execute(
            "UPDATE url_index SET zotero_key = 'K2', first_seen = '2026-11-30'"
            " WHERE url_canonical = ?",
            (JUNK,),
        )
    queue_pending_tags(db, JUNK, ["project:k2-owner"])

    zotero = _Zotero()
    counts = apply_retire(steps, db_path=db, zotero=zotero, connect=_connect)

    # The replaced step's row was refused, so that step is not completed work,
    # whatever happened to its item; the log line names the trashed item.
    assert sorted(zotero.trashed) == ["K1", "K3"]
    assert counts == {"trashed": 1, "row_only": 0, "failed": 0, "skipped": 1}
    by_url = {(e["row"] or {}).get("url_canonical"): e for e in _journal(db)}
    replaced = [e for e in _journal(db) if e["row"] is not None and e["row"]["zotero_key"] == "K2"]
    assert replaced == [], f"K2's row was journalled as retired: {replaced}"
    assert all("project:k2-owner" not in e["pending_tags"] for e in _journal(db))
    # And K2's row and sighting are untouched.
    assert _index(db)[JUNK]["zotero_key"] == "K2"
    # Positive control: the row that was removed is journalled in full.
    assert by_url[OTHER_JUNK]["row"]["zotero_key"] == "K3"
    assert OTHER_JUNK not in _index(db)


def test_a_sighting_queued_during_the_trash_is_not_destroyed_unrecorded(tmp_path: Path) -> None:
    """The tags were read for the journal, then deleted by URL after the trash.

    The trash is a network round trip. A sighting queued against the URL inside
    it was in neither the journal nor the index afterwards: the one record the
    journal exists to keep, destroyed without being written down.
    """
    db = tmp_path / "idx.db"
    init_db(db)
    _insert(db, JUNK, "K1")
    queue_pending_tags(db, JUNK, ["project:early"])
    steps = plan_retire(_rows(db))

    def _late_sighting(_key, _url):
        queue_pending_tags(db, JUNK, ["project:late"])

    counts = apply_retire(steps, db_path=db, zotero=_Zotero(_late_sighting), connect=_connect)

    with closing(_connect(db)) as conn:
        remaining = [r[0] for r in conn.execute("SELECT tag FROM pending_tags")]
    journalled = [t for e in _journal(db) for t in e["pending_tags"]]
    assert "project:late" in remaining + journalled, "a queued sighting was lost"
    # Positive control: what was journalled is what was removed.
    assert journalled == ["project:early"]
    assert "project:early" not in remaining
    assert counts["trashed"] == 1 and JUNK not in _index(db)


def test_every_connection_the_pass_opens_is_closed(tmp_path: Path) -> None:
    """`with connect(...) as conn` commits; it does not close.

    sqlite3's context manager ends a transaction and leaves the connection open,
    so every step left two connections for the garbage collector, and Python
    3.13 reports each one as an unclosed-database ResourceWarning.
    """
    db = tmp_path / "idx.db"
    init_db(db)
    _insert(db, JUNK, "K1")
    _insert(db, OTHER_JUNK, "")
    opened: list[sqlite3.Connection] = []

    def connect(path):
        conn = _connect(path)
        opened.append(conn)
        return conn

    counts = apply_retire(plan_retire(_rows(db)), db_path=db, zotero=_Zotero(), connect=connect)

    assert opened, "the pass opened no connection at all"
    still_open = []
    for conn in opened:
        try:
            conn.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            continue
        still_open.append(conn)
    assert still_open == [], f"{len(still_open)} of {len(opened)} connections left open"
    # Positive control: closing them did not lose the writes.
    assert counts == {"trashed": 1, "row_only": 1, "failed": 0, "skipped": 0}
    assert _index(db) == {}


class _LockedOnDelete:
    """A connection whose url_index DELETE fails, as a busy index would."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def execute(self, sql, params=()):
        if sql.lstrip().startswith("DELETE FROM url_index"):
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(sql, params)

    def executemany(self, sql, seq):
        return self._conn.executemany(sql, seq)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return self._conn.__exit__(*exc)


def test_a_step_is_counted_once_even_when_its_row_drop_fails(tmp_path: Path) -> None:
    """`trashed` was counted the moment Zotero answered, before the row went.

    So a drop that then raised counted the same step as trashed AND failed: the
    counts summed to more steps than the plan held, and the summary claimed a
    completed retirement for a row still in the index (PR #82 review).
    """
    db = tmp_path / "idx.db"
    init_db(db)
    _insert(db, JUNK, "K1")
    _insert(db, OTHER_JUNK, "K3")
    steps = plan_retire(_rows(db))

    def connect(path):
        conn = _connect(path)
        # Only the step for JUNK hits a busy index.
        return _LockedOnDelete(conn) if connect.busy else conn

    connect.busy = False
    calls: list[str] = []

    def _during(key, _url):
        calls.append(key)
        connect.busy = key == "K1"

    counts = apply_retire(steps, db_path=db, zotero=_Zotero(_during), connect=connect)

    assert sum(counts.values()) == len(steps), f"a step was counted twice: {counts}"
    assert counts == {"trashed": 1, "row_only": 0, "failed": 1, "skipped": 0}
    left = _index(db)
    assert JUNK in left  # the failed step's row is still there...
    # ...and the positive control: the other step completed and is counted.
    assert OTHER_JUNK not in left and sorted(calls) == ["K1", "K3"]

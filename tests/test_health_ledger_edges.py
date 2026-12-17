"""Edge inputs the incident ledger used to answer with a crash or a stray file.

Each test below was run against the unfixed module and seen to fail for the
reason its docstring gives, and each carries a positive control that the
ordinary path still works on the same code.

- A READ could create the ledger. The readers checked `path.exists()` and then
  called `sqlite3.connect`, which creates a missing file. A ledger removed in
  between came back as a zero-byte database with no `incidents` table, which
  every later reader reports as unreadable: one race turned "absent, so
  silent" into a permanent fault on a healthy install.
- A connection whose schema step raised was never closed. `open_incident` on
  a corrupt ledger left the handle to the garbage collector, and the capture
  worker journals once per URL.
- `--limit` above SQLite's 64-bit range crashed the listing with
  `IntegrityError: datatype mismatch`; a limit larger than the row count
  means "all of them".
- One `--ack` id with no UTF-8 form -- a lone surrogate, which is how Python
  decodes a non-UTF-8 byte on the command line -- raised `UnicodeEncodeError`
  out of the batch and rolled back every valid id acknowledged before it.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import PLUGIN_ROOT, clean_env
from zotero_capture import health_ledger
from zotero_capture.health_ledger import (
    acknowledge,
    acknowledge_all,
    count_open,
    open_incident,
    open_incidents,
    roots_recorded,
)

CHECKER = PLUGIN_ROOT / "scripts" / "zotero_capture_health.py"


def _open(db: Path, incident_id: str, *, ts: str = "2026-08-26", root: str = "/c/OLD") -> None:
    open_incident(
        db,
        incident_id=incident_id,
        url=f"https://fixturehost.org/{incident_id}",
        root=root,
        pinned_root="/c/NEW",
        kind="stale",
        ts=ts,
    )


# Every entry point that must not create the ledger, and what it answers when
# there is none.
READERS = [
    ("open_incidents", lambda db: open_incidents(db), []),
    ("open_incidents_limited", lambda db: open_incidents(db, limit=5), []),
    ("count_open", lambda db: count_open(db), 0),
    ("roots_recorded", lambda db: roots_recorded(db), frozenset()),
    ("acknowledge", lambda db: acknowledge(db, ["a1"]), []),
    ("acknowledge_all", lambda db: acknowledge_all(db), 0),
]


@pytest.mark.parametrize(("name", "read", "empty"), READERS, ids=[r[0] for r in READERS])
def test_a_ledger_removed_mid_read_is_absent_not_recreated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name, read, empty
) -> None:
    """The window between the existence check and the open, made deterministic.

    The ledger exists when the reader looks for it and is gone by the time the
    reader opens it. The unfixed module created a zero-byte database there and
    then raised `no such table: incidents` -- and the file it left made every
    later read raise the same error.
    """
    live = tmp_path / "live.db"
    _open(live, "a1")
    assert read(live) != empty, f"positive control: {name} must read a present ledger"

    db = tmp_path / "health.db"
    _open(db, "a1")
    real_connect = sqlite3.connect

    def deleted_before_open(*args, **kwargs):
        db.unlink(missing_ok=True)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(health_ledger.sqlite3, "connect", deleted_before_open)

    assert read(db) == empty
    assert not db.exists(), f"{name} created the ledger it was asked to read"


def test_a_ledger_path_with_uri_metacharacters_is_still_read(tmp_path: Path) -> None:
    """Readers open by URI; a path is not a URI until it is escaped."""
    odd = tmp_path / "state ?#%& ü" / "health.db"
    _open(odd, "a1")

    assert count_open(odd) == 1
    assert [i["incident_id"] for i in open_incidents(odd)] == ["a1"]
    assert roots_recorded(odd) == frozenset({"/c/OLD"})
    assert acknowledge(odd, ["a1"]) == ["a1"]
    assert count_open(odd) == 0
    assert not (tmp_path / "state ").exists(), "the path was cut at a URI metacharacter"


def test_an_unreadable_existing_ledger_still_raises_rather_than_reading_as_absent(
    tmp_path: Path,
) -> None:
    """The fix for the race must not turn 'cannot open' into 'not there'."""
    blocked = tmp_path / "health.db"
    blocked.mkdir()  # exists, but SQLite cannot open a directory as a database

    with pytest.raises(sqlite3.OperationalError):
        count_open(blocked)
    with pytest.raises(sqlite3.OperationalError):
        open_incidents(blocked)

    absent = tmp_path / "absent.db"
    assert count_open(absent) == 0, "positive control: a missing ledger is still silence"


def _tracking_connect(monkeypatch: pytest.MonkeyPatch) -> list[sqlite3.Connection]:
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def tracked(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(health_ledger.sqlite3, "connect", tracked)
    return opened


def _is_closed(conn: sqlite3.Connection) -> bool:
    # Not a query: on a corrupt file a query raises whether or not the handle
    # is open. Reading `total_changes` touches no page and raises only once
    # the connection is closed.
    try:
        conn.total_changes
    except sqlite3.ProgrammingError:
        return True
    return False


def test_a_connection_whose_schema_step_fails_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = _tracking_connect(monkeypatch)

    _open(tmp_path / "ok.db", "a1")
    assert len(opened) == 1 and _is_closed(opened[0]), (
        "positive control: a successful journal write closes its connection"
    )

    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database " * 64)
    with pytest.raises(sqlite3.DatabaseError, match="not a database"):
        _open(bad, "a2")

    assert len(opened) == 2
    assert _is_closed(opened[1]), "the connection was leaked when the schema step raised"


@pytest.mark.parametrize("limit", [2**63 - 1, 2**63, 10**30])
def test_a_limit_beyond_sqlite_range_lists_everything(tmp_path: Path, limit: int) -> None:
    db = tmp_path / "health.db"
    for n in range(4):
        _open(db, f"a{n}")

    assert len(open_incidents(db, limit=2)) == 2, "positive control: a limit still bounds"
    assert [i["incident_id"] for i in open_incidents(db, limit=limit)] == [
        "a0",
        "a1",
        "a2",
        "a3",
    ]


def test_a_negative_limit_below_sqlite_range_means_what_minus_one_means(
    tmp_path: Path,
) -> None:
    """SQLite reads any negative LIMIT as none; out of range must not crash."""
    db = tmp_path / "health.db"
    for n in range(3):
        _open(db, f"a{n}")

    assert open_incidents(db, limit=-(2**70)) == open_incidents(db, limit=-1)


def test_one_id_with_no_utf8_form_does_not_void_the_batch(tmp_path: Path) -> None:
    db = tmp_path / "health.db"
    for n in range(3):
        _open(db, f"a{n}")

    resolved = acknowledge(db, ["a0", "\udcff", "a2"], now="2026-12-15")

    assert resolved == ["a0", "a2"]
    assert [i["incident_id"] for i in open_incidents(db)] == ["a1"]
    assert acknowledge(db, ["\udcff"]) == [], "an unencodable id names no incident"


def _state(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir(parents=True)
    (state / "capture.log").write_text(
        json.dumps({"ts": "2026-08-26T00:00:00-04:00", "event": "noop"}) + "\n"
    )
    for n in range(3):
        _open(state / "health.db", f"a{n}")
    return state


def _run(state: Path, *args: str | bytes) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CHECKER), *args],
        env=clean_env(state),
        capture_output=True,
        timeout=60,
    )


def test_the_checker_lists_every_incident_under_an_enormous_limit(tmp_path: Path) -> None:
    """The real CLI: an argparse `int` has no upper bound, so this reaches the module."""
    state = _state(tmp_path)

    small = _run(state, "--list-incidents", "--limit", "1")
    assert small.returncode == 0 and b"2 more" in small.stdout, (
        f"positive control: a small limit lists one and counts the rest: {small!r}"
    )

    big = _run(state, "--list-incidents", "--limit", str(2**63))
    assert big.returncode == 0, big.stderr.decode(errors="replace")
    assert all(f"a{n}".encode() in big.stdout for n in range(3)), big.stdout
    assert b"more" not in big.stdout


def test_the_checker_resolves_valid_ids_beside_a_non_utf8_one(tmp_path: Path) -> None:
    """A byte that is not UTF-8 reaches `acknowledge` as a lone surrogate."""
    state = _state(tmp_path)

    done = _run(state, b"--ack", b"a0", b"\xff", b"a2")

    assert b"resolved a0" in done.stdout and b"resolved a2" in done.stdout, done
    assert b"no open incident with id" in done.stderr, done
    assert done.returncode == 1, "an unknown id in the batch is still reported as a failure"
    assert [i["incident_id"] for i in open_incidents(state / "health.db")] == ["a1"]

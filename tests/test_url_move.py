"""`move_url` must leave the two stores agreeing, or refuse before it writes.

`test_two_stores.py` holds the incident and the "no one-store verb" guard. This
file holds the operation's own contract, edge by edge:

  * every refusal that can be decided from the index is decided BEFORE the
    item is written. The item write is the one that cannot be taken back by
    this module, so a check that runs after it can only report a half-move, not
    prevent one;
  * the index row and its queued tags move in one transaction, so a failure
    between them cannot strand sightings under an address no row holds;
  * a race the preflight cannot see (another session writing between the item
    PATCH and the index UPDATE) still ends in the documented recoverable state:
    item moved, index unchanged.

Zotero is never contacted: the client is the real `ZoteroClient` over an
`httpx.MockTransport` serving an in-memory library, so `_patch_item_url`'s own
checks run for real. The index is a real SQLite file built by `init_db`.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from zotero_capture.sqlite_cache import init_db
from zotero_capture.url_move import move_url
from zotero_capture.zotero_client import ZoteroClient, ZoteroError

OLD = "https://forge.invalid/wiki/Aestivation_(botany"
NEW = "https://forge.invalid/wiki/Aestivation_(botany)"
SEEN = date(2026, 5, 5).isoformat()


# --- a library that is only ever in memory -----------------------------------


class FakeLibrary:
    """Items by key, served over the Zotero web API's GET/PATCH shapes."""

    def __init__(self, items: dict[str, dict[str, Any]] | None = None) -> None:
        self.items = items or {}
        self.versions = {k: 7 for k in self.items}
        self.patches: list[tuple[str, dict[str, Any]]] = []
        # Runs after the GET and before the PATCH lands: the window another
        # session can write in.
        self.before_patch: Callable[[], None] | None = None

    def handler(self, req: httpx.Request) -> httpx.Response:
        key = req.url.path.rsplit("/", 1)[-1]
        if key not in self.items:
            return httpx.Response(404)
        if req.method == "GET":
            return httpx.Response(
                200,
                headers={"Last-Modified-Version": str(self.versions[key])},
                json={"key": key, "version": self.versions[key], "data": dict(self.items[key])},
            )
        if req.method == "PATCH":
            if self.before_patch is not None:
                self.before_patch()
            body = json.loads(req.content)
            self.patches.append((key, body))
            self.items[key].update(body)
            self.versions[key] += 1
            return httpx.Response(204)
        raise AssertionError(f"unexpected {req.method} {req.url}")

    def client(self) -> ZoteroClient:
        return ZoteroClient(
            api_key="fake",
            library_id="0000",
            library_type="user",
            web_sources_collection_key="COLL1",
            transport=httpx.MockTransport(self.handler),
        )


def _connect(path: Path):
    """The factory the maintenance CLIs hand to repair: autocommit, closed after."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def _db(tmp_path: Path, rows: list[tuple[str, str]], pending: list[tuple[str, str]] = ()) -> Path:
    db = tmp_path / "url_index.db"
    init_db(db)
    with _connect(db) as conn:
        for url, key in rows:
            conn.execute(
                "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
                " VALUES (?, ?, ?, ?)",
                (url, key, SEEN, SEEN),
            )
        for url, tag in pending:
            conn.execute("INSERT INTO pending_tags (url_canonical, tag) VALUES (?, ?)", (url, tag))
    return db


def _rows(db: Path) -> dict[str, str]:
    with _connect(db) as conn:
        return {r[0]: r[1] for r in conn.execute("SELECT url_canonical, zotero_key FROM url_index")}


def _pending(db: Path) -> set[tuple[str, str]]:
    with _connect(db) as conn:
        return {(r[0], r[1]) for r in conn.execute("SELECT url_canonical, tag FROM pending_tags")}


def _dump(db: Path) -> list[str]:
    with _connect(db) as conn:
        return list(conn.iterdump())


def _move(
    db: Path, lib: FakeLibrary, *, key: str = "K1", old: str = OLD, new: str = NEW, connect=_connect
) -> str:
    with lib.client() as z:
        return move_url(db, z, zotero_key=key, old=old, new=new, connect=connect)


# --- refusals the index can decide are decided before the item is written ----


def test_a_destination_another_row_holds_is_refused_before_the_item_moves(tmp_path: Path) -> None:
    """The plan said rewrite; by apply time another session had captured NEW.

    `url_canonical` is the PRIMARY KEY, so the index UPDATE could never succeed.
    It used to be tried anyway, AFTER the item PATCH: the item moved to NEW, the
    UPDATE raised IntegrityError, and the library now held two items at NEW
    while the index still filed this one under OLD -- the desync this module
    exists to make impossible, produced by the module itself.
    """
    lib = FakeLibrary({"K1": {"url": OLD, "title": "t"}, "K2": {"url": NEW, "title": "u"}})
    db = _db(tmp_path, [(OLD, "K1"), (NEW, "K2")], pending=[(OLD, "seen:2026-05-05")])
    before = _dump(db)

    reason = _move(db, lib)

    assert reason, "a move onto an occupied primary key reported success"
    assert lib.patches == [], "the item was moved although the index could not follow"
    assert lib.items["K1"]["url"] == OLD
    assert _dump(db) == before, "the index changed on a refused move"

    # Positive control: with the destination free the same move goes through.
    lib2 = FakeLibrary({"K1": {"url": OLD, "title": "t"}})
    db2 = _db(tmp_path / "free", [(OLD, "K1")], pending=[(OLD, "seen:2026-05-05")])
    assert _move(db2, lib2) == ""
    assert lib2.items["K1"]["url"] == NEW
    assert _rows(db2) == {NEW: "K1"}
    assert _pending(db2) == {(NEW, "seen:2026-05-05")}


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([], id="row-gone"),
        pytest.param([(OLD, "K9")], id="row-now-another-items"),
    ],
)
def test_a_source_row_that_is_no_longer_this_items_is_refused_before_the_item_moves(
    tmp_path: Path, rows: list[tuple[str, str]]
) -> None:
    """Every caller plans from a snapshot. If the row was dropped or recaptured
    for another item before the call, the index has nothing of THIS item's to
    move -- and writing the item first then reporting "index row was replaced"
    leaves the item at an address no row names, which is how stranded items
    become duplicates (0.42.0, `verify_index`: 30 of 49)."""
    lib = FakeLibrary({"K1": {"url": OLD, "title": "t"}})
    db = _db(tmp_path, rows)
    before = _dump(db)

    reason = _move(db, lib)

    assert reason == "index row was replaced"
    assert lib.patches == [], "the item was moved although the index could not follow"
    assert lib.items["K1"]["url"] == OLD
    assert _dump(db) == before

    # Positive control: the row this item owns is moved.
    db2 = _db(tmp_path / "owned", [(OLD, "K1")])
    lib2 = FakeLibrary({"K1": {"url": OLD, "title": "t"}})
    assert _move(db2, lib2) == ""
    assert _rows(db2) == {NEW: "K1"}


@pytest.mark.parametrize("new", ["", "   ", "\t\n"])
def test_a_blank_destination_is_refused_before_anything_is_written(
    tmp_path: Path, new: str
) -> None:
    """Moving to "" erases the captured address from BOTH stores at once: the
    item's url field is blanked and the index primary key becomes "". That is
    the outcome the docstring calls unrecoverable, reached through the one API
    that exists to prevent it."""
    lib = FakeLibrary({"K1": {"url": OLD, "title": "t"}})
    db = _db(tmp_path, [(OLD, "K1")])
    before = _dump(db)

    reason = _move(db, lib, new=new)

    assert reason
    assert lib.patches == []
    assert lib.items["K1"]["url"] == OLD
    assert _dump(db) == before

    # Positive control.
    assert _move(db, lib) == ""
    assert lib.items["K1"]["url"] == NEW


# --- the index row and its queued tags move together --------------------------


class _FailOn:
    """A connection that fails one statement, the way a locked index does."""

    def __init__(self, conn: sqlite3.Connection, prefix: str) -> None:
        self._conn = conn
        self._prefix = prefix

    def execute(self, sql: str, *args: Any):
        if sql.lstrip().upper().startswith(self._prefix):
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def _connect_failing(prefix: str):
    def connect(path: Path):
        conn = sqlite3.connect(path, isolation_level=None)
        conn.row_factory = sqlite3.Row

        class _Ctx:
            def __enter__(self):
                return _FailOn(conn, prefix)

            def __exit__(self, *exc):
                conn.close()
                return False

        return _Ctx()

    return connect


@pytest.mark.parametrize(
    "prefix", ["INSERT OR IGNORE INTO PENDING_TAGS", "DELETE FROM PENDING_TAGS"]
)
def test_a_failure_moving_the_queue_does_not_strand_it(tmp_path: Path, prefix: str) -> None:
    """The row UPDATE and the queue move were separate autocommit statements.

    A lock timeout on the queue move left the row at NEW and its sightings at
    OLD -- an address no index row holds, so nothing would ever drain them (the
    very fault the queue move was written to prevent). A failed DELETE after a
    successful INSERT left the tags under BOTH addresses. Now it is one
    transaction: the failure rolls the row back too, which is the documented
    recoverable state (item moved, index unchanged), and the error is raised so
    the caller counts a failure, not a repair.
    """
    lib = FakeLibrary({"K1": {"url": OLD, "title": "t"}})
    db = _db(tmp_path, [(OLD, "K1")], pending=[(OLD, "seen:2026-05-05"), (OLD, "proj:x")])

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        _move(db, lib, connect=_connect_failing(prefix))

    assert _rows(db) == {OLD: "K1"}, "the row moved without its queue"
    assert _pending(db) == {(OLD, "seen:2026-05-05"), (OLD, "proj:x")}
    assert lib.items["K1"]["url"] == NEW  # the recoverable half: item ahead of index

    # Positive control: the same index, no fault, moves the row and the queue.
    assert _move(db, FakeLibrary({"K1": {"url": OLD, "title": "t"}})) == ""
    assert _rows(db) == {NEW: "K1"}
    assert _pending(db) == {(NEW, "seen:2026-05-05"), (NEW, "proj:x")}


# --- races the preflight cannot see still end recoverable ---------------------


def test_a_row_replaced_during_the_item_write_is_left_alone(tmp_path: Path) -> None:
    lib = FakeLibrary({"K1": {"url": OLD, "title": "t"}})
    db = _db(tmp_path, [(OLD, "K1")], pending=[(OLD, "seen:2026-05-05")])

    def replace_row() -> None:
        with _connect(db) as conn:
            conn.execute("UPDATE url_index SET zotero_key = 'K9' WHERE url_canonical = ?", (OLD,))

    lib.before_patch = replace_row
    reason = _move(db, lib)

    assert reason == "index row was replaced"
    assert _rows(db) == {OLD: "K9"}, "another item's row was moved"
    assert _pending(db) == {(OLD, "seen:2026-05-05")}, "another item's queue was moved"


def test_a_destination_taken_during_the_item_write_raises_and_rolls_back(tmp_path: Path) -> None:
    lib = FakeLibrary({"K1": {"url": OLD, "title": "t"}})
    db = _db(tmp_path, [(OLD, "K1")], pending=[(OLD, "seen:2026-05-05")])

    def take_destination() -> None:
        with _connect(db) as conn:
            conn.execute(
                "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
                " VALUES (?, 'K2', ?, ?)",
                (NEW, SEEN, SEEN),
            )

    lib.before_patch = take_destination
    with pytest.raises(sqlite3.IntegrityError):
        _move(db, lib)

    assert _rows(db) == {OLD: "K1", NEW: "K2"}
    assert _pending(db) == {(OLD, "seen:2026-05-05")}


def test_an_item_api_error_leaves_the_index_untouched(tmp_path: Path) -> None:
    db = _db(tmp_path, [(OLD, "K1")], pending=[(OLD, "seen:2026-05-05")])
    before = _dump(db)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(
                200,
                headers={"Last-Modified-Version": "7"},
                json={"key": "K1", "version": 7, "data": {"url": OLD}},
            )
        return httpx.Response(412, text="precondition failed")

    client = ZoteroClient(
        api_key="fake",
        library_id="0000",
        library_type="user",
        web_sources_collection_key="COLL1",
        transport=httpx.MockTransport(handler),
    )
    with client as z:
        with pytest.raises(ZoteroError, match="412"):
            move_url(db, z, zotero_key="K1", old=OLD, new=NEW, connect=_connect)
    assert _dump(db) == before


# --- the cheap refusals --------------------------------------------------------


@pytest.mark.parametrize("key", ["", None])
def test_a_row_without_a_key_is_refused_without_touching_anything(tmp_path: Path, key) -> None:
    lib = FakeLibrary({"K1": {"url": OLD, "title": "t"}})
    db = _db(tmp_path, [(OLD, "")])
    before = _dump(db)
    assert _move(db, lib, key=key) == "row has no zotero key"
    assert lib.patches == []
    assert _dump(db) == before


def test_a_move_to_the_same_url_is_refused_without_touching_anything(tmp_path: Path) -> None:
    lib = FakeLibrary({"K1": {"url": OLD, "title": "t"}})
    db = _db(tmp_path, [(OLD, "K1")])
    before = _dump(db)
    assert _move(db, lib, new=OLD) == "already at that url"
    assert lib.patches == []
    assert _dump(db) == before


def test_an_unresolved_title_follows_the_url(tmp_path: Path) -> None:
    """title == url is how an unresolved title is recognised; moving one
    without the other would hide the item from every later title pass."""
    lib = FakeLibrary({"K1": {"url": OLD, "title": OLD}})
    db = _db(tmp_path, [(OLD, "K1")])
    assert _move(db, lib) == ""
    assert lib.items["K1"] == {"url": NEW, "title": NEW}


def test_the_index_is_not_locked_while_the_item_is_written(tmp_path: Path) -> None:
    """The preflight reads on the connection that is held across the PATCH.

    A cursor left open there keeps a read transaction, and with a rollback
    journal that blocks every other session's capture for the whole Zotero
    round trip. Seen failing by adding an unfinished multi-row cursor to the
    preflight (a single-row lookup runs to completion inside `fetchone`, which
    is why the index here holds a second row).
    """
    lib = FakeLibrary({"K1": {"url": OLD, "title": "t"}})
    db = _db(tmp_path, [(OLD, "K1"), ("https://bystander.invalid/", "K7")])
    wrote: list[bool] = []

    def another_session_captures() -> None:
        with closing(sqlite3.connect(db, isolation_level=None, timeout=0)) as other:
            other.execute(
                "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
                " VALUES ('https://other.invalid/', 'K5', ?, ?)",
                (SEEN, SEEN),
            )
        wrote.append(True)

    lib.before_patch = another_session_captures
    assert _move(db, lib) == ""
    assert wrote == [True]
    assert _rows(db) == {
        NEW: "K1",
        "https://bystander.invalid/": "K7",
        "https://other.invalid/": "K5",
    }


class _CommitRolledBack(_FailOn):
    """COMMIT fails after SQLite has already rolled back, as on SQLITE_IOERR."""

    def execute(self, sql: str, *args: Any):
        if sql.strip().upper() == "COMMIT":
            self._conn.execute("ROLLBACK")
            raise sqlite3.OperationalError("disk I/O error")
        return self._conn.execute(sql, *args)


def test_a_commit_that_already_rolled_back_raises_its_own_error(tmp_path: Path) -> None:
    """A second ROLLBACK there would raise "no transaction is active" and hide
    the error that actually happened."""
    lib = FakeLibrary({"K1": {"url": OLD, "title": "t"}})
    db = _db(tmp_path, [(OLD, "K1")], pending=[(OLD, "seen:2026-05-05")])

    def connect(path: Path):
        conn = sqlite3.connect(path, isolation_level=None)

        class _Ctx:
            def __enter__(self):
                return _CommitRolledBack(conn, "")

            def __exit__(self, *exc):
                conn.close()
                return False

        return _Ctx()

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        _move(db, lib, connect=connect)
    assert _rows(db) == {OLD: "K1"}
    assert _pending(db) == {(OLD, "seen:2026-05-05")}

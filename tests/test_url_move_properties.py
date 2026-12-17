"""`move_url`'s invariants, held over a table of edge inputs and store states.

hypothesis is not a dev dependency of this project, so the generator is a
product of hand-picked axes rather than a search. Each axis holds the edges a
URL or a store can actually be in: unicode and IDN, SQL and LIKE metacharacters,
a 100 kB URL, case- and whitespace-only differences, an embedded NUL; a row that
is this item's, gone, another item's, or a destination already taken; an item
that matches, has drifted, is trashed or is gone; a queue that is empty, holds
the row's sightings, or overlaps sightings already queued at the destination;
and every connection flavour a caller hands in.

The invariants, for every case:

  1. the result is the reason a small model of the contract predicts;
  2. a refusal changes NOTHING in the index and sends no PATCH;
  3. a success leaves the item at `new`, the row (and nothing else) at `new`,
     and the union of both addresses' queues at `new` with none left at `old`;
  4. a second identical call is refused and changes nothing (idempotence);
  5. moving back restores the index exactly (round trip).
"""

from __future__ import annotations

import itertools
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from zotero_capture import sqlite_cache
from zotero_capture.url_move import move_url
from test_url_move import SEEN, FakeLibrary, _dump, _pending, _rows

LONG = "https://long.invalid/" + "a" * 100_000

URL_PAIRS = [
    pytest.param("https://h.invalid/p_(x", "https://h.invalid/p_(x)", id="truncated-paren"),
    pytest.param(
        "https://bücher.invalid/straße", "https://xn--bcher-kva.invalid/stra%C3%9Fe", id="idn"
    ),
    pytest.param("https://h.invalid/é", "https://h.invalid/é", id="nfc-vs-nfd"),
    pytest.param("https://h.invalid/🦀**", "https://h.invalid/🦀", id="emoji"),
    pytest.param(
        "https://h.invalid/a'; DROP TABLE url_index;--", "https://h.invalid/a", id="sql-meta"
    ),
    pytest.param("https://h.invalid/%_%", "https://h.invalid/%25_", id="like-wildcards"),
    pytest.param("HTTPS://H.INVALID/A", "https://h.invalid/A", id="case-only"),
    pytest.param("https://h.invalid/a ", "https://h.invalid/a", id="trailing-space"),
    pytest.param("https://h.invalid/a\x00b", "https://h.invalid/a", id="embedded-nul"),
    pytest.param(LONG + ")", LONG, id="100kB"),
    pytest.param("https://h.invalid/same", "https://h.invalid/same", id="same"),
    pytest.param("https://h.invalid/x", "", id="blank-new"),
    pytest.param("", "https://h.invalid/x", id="blank-old"),
]

INDEX_STATES = ["owned", "gone", "other-item", "destination-taken"]
ITEM_STATES = ["matches", "drifted", "trashed", "gone"]
QUEUES = ["empty", "at-old", "overlapping"]


def _closing_autocommit(path: Path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return closing(conn)


@contextmanager
def _legacy_with_conn(path: Path):
    """`with conn:` on a default-isolation connection: commits on exit only."""
    conn = sqlite3.connect(path)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _package_connect(path: Path):
    return closing(sqlite_cache._connect(path))


CONNECTS = {
    "closing-autocommit": _closing_autocommit,
    "legacy-with-conn": _legacy_with_conn,
    "package-connect": _package_connect,
}

KEY = "K1"


def _expected(old: str, new: str, index: str, item: str) -> str:
    """The contract, written as a decision list rather than as the code."""
    if not new.strip():
        return "no url to move to"
    if old == new:
        return "already at that url"
    if index in ("gone", "other-item"):
        return "index row was replaced"
    if index == "destination-taken":
        return "another row already holds that url"
    if item != "matches":
        return "item is gone, trashed, or no longer the one selected"
    return ""


def _build(tmp_path: Path, old: str, new: str, index: str, item: str, queue: str):
    db = tmp_path / "url_index.db"
    sqlite_cache.init_db(db)
    rows = {"owned": [(old, KEY)], "gone": [], "other-item": [(old, "K9")]}.get(
        index, [(old, KEY), (new, "K2")]
    )
    # A bystander that no move may touch.
    rows.append(("https://bystander.invalid/", "K7"))
    pending = {
        "empty": [],
        "at-old": [(old, "seen:2026-05-05"), (old, "proj:a")],
        "overlapping": [(old, "seen:2026-05-05"), (new, "seen:2026-05-05"), (new, "proj:b")],
    }[queue] + [("https://bystander.invalid/", "seen:2026-01-01")]
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        for url, key in rows:
            conn.execute(
                "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
                " VALUES (?, ?, ?, ?)",
                (url, key, SEEN, SEEN),
            )
        for url, tag in pending:
            conn.execute(
                "INSERT OR IGNORE INTO pending_tags (url_canonical, tag) VALUES (?, ?)", (url, tag)
            )
    items = {
        "matches": {KEY: {"url": old, "title": "a title"}},
        "drifted": {KEY: {"url": old + "/elsewhere", "title": "a title"}},
        "trashed": {KEY: {"url": old, "title": "a title", "deleted": 1}},
        "gone": {},
    }[item]
    return db, FakeLibrary(items)


def _call(db: Path, lib: FakeLibrary, old: str, new: str, connect) -> str:
    with lib.client() as z:
        return move_url(db, z, zotero_key=KEY, old=old, new=new, connect=connect)


# Every URL pair crosses every index and item state; the queue and the
# connection flavour cycle rather than multiply, so each still meets every
# (index, item) pair across the URL axis without a 1,000-case run.
CASES = [
    (
        f"{pair.id}-{index}-{item}-{QUEUES[n % len(QUEUES)]}",
        *pair.values,
        index,
        item,
        QUEUES[n % len(QUEUES)],
        list(CONNECTS)[(n // len(QUEUES)) % len(CONNECTS)],
    )
    for n, (pair, index, item) in enumerate(
        (pair, index, item)
        for pair, index, item in itertools.product(URL_PAIRS, INDEX_STATES, ITEM_STATES)
        # One primary key cannot hold two rows: no such store exists.
        if not (index == "destination-taken" and pair.values[0] == pair.values[1])
    )
]


def _each(cases, tmp_path: Path, check) -> None:
    """Run `check` on every case and report every case that broke, by id.

    One test per property rather than one per case: the README states the
    suite's size and a guard holds it to ten percent, and 200 rows of one table
    are one property, not 200 tests. Every failure is still named.
    """
    broken = []
    for case_id, *args in cases:
        case_dir = tmp_path / str(len(broken)) / case_id.replace("/", "_")[:80]
        case_dir.mkdir(parents=True)
        try:
            check(case_dir, *args)
        except AssertionError as e:
            broken.append(f"{case_id}: {e}")
        except Exception as e:  # noqa: BLE001 - a crash is a broken case, named like the rest
            broken.append(f"{case_id}: raised {type(e).__name__}: {e}")
    assert not broken, f"{len(broken)} of {len(cases)} cases broke:\n" + "\n".join(broken)


def _both_stores_or_neither(tmp_path, old, new, index, item, queue, connect) -> None:
    db, lib = _build(tmp_path, old, new, index, item, queue)
    rows_before, pending_before, dump_before = _rows(db), _pending(db), _dump(db)

    reason = _call(db, lib, old, new, CONNECTS[connect])

    assert isinstance(reason, str)
    assert reason == _expected(old, new, index, item), reason
    if reason:
        assert lib.patches == [], "a refused move wrote the item"
        assert _dump(db) == dump_before, "a refused move changed the index"
        return

    assert [k for k, _ in lib.patches] == [KEY] and lib.items[KEY]["url"] == new
    expected_rows = dict(rows_before)
    del expected_rows[old]
    expected_rows[new] = KEY
    assert _rows(db) == expected_rows, "a row other than this item's moved"
    moved = {(new, t) for u, t in pending_before if u in (old, new)}
    kept = {(u, t) for u, t in pending_before if u not in (old, new)}
    assert _pending(db) == moved | kept, "the queue did not follow the row"


def test_both_stores_or_neither(tmp_path: Path) -> None:
    _each(CASES, tmp_path, _both_stores_or_neither)


SUCCESSES = [p for p in URL_PAIRS if _expected(*p.values, "owned", "matches") == ""]
# Moving back needs the reverse to be a legal move too; "" never is.
REVERSIBLE = [p for p in SUCCESSES if _expected(*reversed(p.values), "owned", "matches") == ""]


def _repeated_move(tmp_path, old, new) -> None:
    db, lib = _build(tmp_path, old, new, "owned", "matches", "at-old")
    assert _call(db, lib, old, new, _closing_autocommit) == ""
    dump, patches = _dump(db), list(lib.patches)

    assert _call(db, lib, old, new, _closing_autocommit) == "index row was replaced"
    assert _dump(db) == dump
    assert lib.patches == patches, "a repeated move wrote the item again"


def test_a_repeated_move_is_refused_and_changes_nothing(tmp_path: Path) -> None:
    _each([(p.id, *p.values) for p in SUCCESSES], tmp_path, _repeated_move)


def _round_trip(tmp_path, old, new) -> None:
    db, lib = _build(tmp_path, old, new, "owned", "matches", "at-old")
    # Sorted: the queue's rows are re-inserted, so their rowid order changes
    # and iterdump follows rowid. The CONTENT must be identical.
    before = sorted(_dump(db))

    assert _call(db, lib, old, new, _closing_autocommit) == ""
    assert _call(db, lib, new, old, _closing_autocommit) == ""

    assert sorted(_dump(db)) == before
    assert lib.items[KEY]["url"] == old


def test_moving_back_restores_the_index(tmp_path: Path) -> None:
    _each([(p.id, *p.values) for p in REVERSIBLE], tmp_path, _round_trip)


def test_the_table_reaches_every_outcome() -> None:
    """A generator that never produced a success, or never one refusal, would
    hold every invariant vacuously."""
    outcomes = {_expected(*c[1:5]) for c in CASES}
    assert {c[5] for c in CASES} == set(QUEUES)
    assert {c[6] for c in CASES} == set(CONNECTS)
    assert len(SUCCESSES) >= 10 and len(REVERSIBLE) >= 9
    assert outcomes == {
        "",
        "no url to move to",
        "already at that url",
        "index row was replaced",
        "another row already holds that url",
        "item is gone, trashed, or no longer the one selected",
    }

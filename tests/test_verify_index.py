"""scripts/verify_index.py: the two-direction check between the index and the library.

Every Zotero call here goes through a real `ZoteroClient` whose transport is an
`httpx.MockTransport`, so the paging, the JSON decoding and the client's own
error handling are the code under test; nothing reaches the network and no
library is written. The index is a real SQLite file in `tmp_path`.
"""

from __future__ import annotations

import json
import random
import sqlite3
import subprocess
import sys
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

import verify_index
from conftest import PLUGIN_ROOT, clean_env
from zotero_capture.capture import STALE_CLAIM_S
from zotero_capture.config import load_config
from zotero_capture.sqlite_cache import init_db
from zotero_capture.zotero_client import ZoteroClient, ZoteroError

NOW = datetime(2026, 9, 6, 12, 0, tzinfo=timezone.utc)


# --- harness -------------------------------------------------------------------


def _row(url: str, key: str = "", pending: str = "", claimed_at: str = "") -> dict:
    return {
        "url_canonical": url,
        "zotero_key": key,
        "pending_key": pending,
        "first_seen": "2026-05-05",
        "claimed_at": claimed_at,
    }


def _item(key: str, url: str) -> dict:
    return {"key": key, "url": url, "title": "", "dateAdded": "2026-05-05T00:00:00Z"}


def _api_item(key: str, url: str, title: str = "t") -> dict:
    return {
        "key": key,
        "data": {"key": key, "url": url, "title": title, "dateAdded": "2026-05-05T00:00:00Z"},
    }


def _write_index(db: Path, rows: list[dict]) -> None:
    init_db(db)
    conn = sqlite3.connect(db)
    try:
        conn.executemany(
            "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen,"
            " pending_key, claimed_at) VALUES (?, ?, '2026-05-05', '2026-05-05', ?, ?)",
            [
                (r["url_canonical"], r["zotero_key"], r["pending_key"], r["claimed_at"])
                for r in rows
            ],
        )
        conn.commit()
    finally:
        conn.close()


class _Library:
    """A collection served over the Zotero web API's paging contract."""

    def __init__(self, items: list[dict], *, status: int = 200) -> None:
        self.items = items
        self.status = status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET", "verify_index must never write to the library"
        if self.status != 200:
            return httpx.Response(self.status, text="boom")
        start = int(request.url.params["start"])
        limit = int(request.url.params["limit"])
        return httpx.Response(200, json=self.items[start : start + limit])


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture):
    """main() against a real index file and a mock-transport Zotero client.

    The config is built by the real `load_config` from an environment that holds
    nothing from this machine, so the production index cannot be opened.
    """
    state = tmp_path / "state"
    env = {
        "ZOTERO_API_KEY": "k",
        "ZOTERO_LIBRARY_ID": "1",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "COLL",
        "ZOTERO_CAPTURE_STATE_DIR": str(state),
    }
    monkeypatch.setattr(verify_index, "load_config", lambda: load_config(env))

    def go(library: _Library, *argv: str) -> tuple[int, str]:
        def build(config, *, timeout=None):
            return ZoteroClient(
                api_key=config.api_key,
                library_id=config.library_id,
                library_type=config.library_type,
                web_sources_collection_key=config.collection_key,
                transport=httpx.MockTransport(library),
            )

        monkeypatch.setattr(verify_index, "build_client", build)
        code = verify_index.main(list(argv))
        return code, capsys.readouterr().out

    go.default_db = load_config(env).db_path  # type: ignore[attr-defined]
    return go


# --- defects -------------------------------------------------------------------


def test_a_mistyped_db_path_is_not_created_and_is_named(run, tmp_path: Path) -> None:
    """The module says "Read-only. Nothing here writes." It called `init_db`,
    which creates the file (and its parent directories) at whatever path it is
    given. A typo in `--db-path` therefore manufactured a fresh, empty index on
    disk and reported every item in the collection as stranded, with nothing in
    the output to say the index it read had not existed a moment before."""
    typo = tmp_path / "no-such-dir" / "indx.sqlite"
    library = _Library([_api_item("K1", "https://a.test/x")])

    code, out = run(library, "--db-path", str(typo))

    assert not typo.exists()
    assert not typo.parent.exists()
    assert code == 0  # the report's exit contract is unchanged; see the PR
    assert f"no index file at {typo}" in out
    assert "index rows: 0" in out

    # Positive control: an index that exists is read, not ignored.
    real = tmp_path / "real.sqlite"
    _write_index(real, [_row("https://a.test/x", key="K1")])
    before = real.read_bytes()
    code, out = run(library, "--db-path", str(real), "--strict")
    assert code == 0
    assert "index rows: 1    collection items: 1" in out
    assert "no index file" not in out
    assert "disagreements: 0" in out
    assert real.read_bytes() == before


def test_an_index_without_the_claim_columns_is_read_without_being_migrated(
    run, tmp_path: Path
) -> None:
    """`init_db` used to bring a pre-0.10.0 index up to date before reading it,
    which was the only reason the SELECT of `pending_key`/`claimed_at` worked on
    one. Read-only, the reader must cope with their absence itself."""
    db = tmp_path / "old.sqlite"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE url_index (url_canonical TEXT PRIMARY KEY, zotero_key TEXT NOT NULL,"
        " first_seen TEXT NOT NULL, last_seen TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO url_index VALUES ('https://a.test/x', 'K1', 'd', 'd')")
    conn.execute("INSERT INTO url_index VALUES ('https://a.test/y', '', 'd', 'd')")
    conn.commit()
    conn.close()
    before = db.read_bytes()

    code, out = run(_Library([_api_item("K1", "https://a.test/x")]), "--db-path", str(db))

    assert code == 0
    assert "index rows: 2    collection items: 1" in out
    assert "claimed before 0.10.0; no timestamp" in out
    assert db.read_bytes() == before


def test_a_path_cannot_rewrite_the_read_only_uri(run, tmp_path: Path) -> None:
    """The index is opened as a `file:` URI, where `?` starts the parameters and
    `#` ends the path. A directory named to look like `?mode=rwc` must be read as
    a directory, not as an instruction to open the file read-write."""
    odd = tmp_path / "ü %20#frag?mode=rwc&x=" / "idx.sqlite"
    odd.parent.mkdir()
    _write_index(odd, [_row("https://a.test/x", key="K1")])
    before = odd.read_bytes()
    listing = sorted(p.name for p in tmp_path.rglob("*"))

    code, out = run(_Library([_api_item("K1", "https://a.test/x")]), "--db-path", str(odd))

    assert code == 0
    assert "index rows: 1    collection items: 1" in out
    assert odd.read_bytes() == before
    assert sorted(p.name for p in tmp_path.rglob("*")) == listing


def test_a_file_with_no_url_index_table_reads_as_empty(run, tmp_path: Path) -> None:
    db = tmp_path / "blank.sqlite"
    sqlite3.connect(db).close()
    code, out = run(_Library([_api_item("K1", "https://a.test/x")]), "--db-path", str(db))
    assert code == 0
    assert "index rows: 0    collection items: 1" in out


def test_one_unreadable_claim_stamp_does_not_take_down_the_report(run, tmp_path: Path) -> None:
    """`claimed_at` is a TEXT column nothing validates, and `_resolve_claim` in
    capture already treats an unparseable one as a state that exists. Here it
    raised out of `claim_age_note` in the middle of printing, so one bad row cost
    the whole report -- including every section after it and the exit status."""
    db = tmp_path / "idx.sqlite"
    good = (datetime.now(timezone.utc) - timedelta(days=6)).isoformat()
    _write_index(
        db,
        [
            _row("https://a.test/bad", pending="KBAD", claimed_at="not-a-time"),
            _row("https://a.test/naive", pending="KNAV", claimed_at="2026-09-01T00:00:00"),
            _row("https://a.test/good", pending="KGOD", claimed_at=good),
            _row("https://a.test/kept", key="K1"),
        ],
    )
    code, out = run(_Library([]), "--db-path", str(db), "--strict")

    assert "claimed_at unreadable: 'not-a-time'" in out
    assert "claimed_at has no timezone: '2026-09-01T00:00:00'" in out
    # Positive control: the readable row beside them still gets its age.
    assert "claimed 6d ago; cut off -- drain_queue settles it" in out
    # And the report reaches its end, with the sections after this one.
    assert "index rows whose item is trashed or deleted" in out
    assert out.rstrip().endswith("disagreements: 1")
    assert code == 1


@pytest.mark.parametrize(
    ("stamp", "note"),
    [
        ("not-a-time", "claimed_at unreadable: 'not-a-time'"),
        ("2026-13-01T00:00:00+00:00", "claimed_at unreadable: '2026-13-01T00:00:00+00:00'"),
        ("2026-09-01T00:00:00", "claimed_at has no timezone: '2026-09-01T00:00:00'"),
        ("2026-09-01", "claimed_at has no timezone: '2026-09-01'"),
    ],
)
def test_claim_age_note_names_a_stamp_it_cannot_read(stamp: str, note: str) -> None:
    assert verify_index.claim_age_note({"claimed_at": stamp}, now=NOW) == note


def test_a_claim_stamped_in_the_future_is_not_given_a_negative_age() -> None:
    """A writer whose clock runs ahead stamps a claim "from the future". It was
    rendered `claimed -3600s ago; in flight`: a negative age, and "in flight" for
    a stamp whose age is not known at all."""
    ahead = {"claimed_at": (NOW + timedelta(hours=1)).isoformat()}
    assert verify_index.claim_age_note(ahead, now=NOW) == (
        "claimed_at is 1h in the future; check the writer's clock"
    )
    # Positive control: the boundary itself, age 0, is an ordinary young claim.
    assert verify_index.claim_age_note({"claimed_at": NOW.isoformat()}, now=NOW) == (
        "claimed 0s ago; in flight"
    )


def test_a_negative_show_is_refused(run, tmp_path: Path, capsys) -> None:
    """`hits[:-1]` printed all but the last example, then `len(hits) > -1` added
    "... and N+1 more" -- a count larger than the section it summarised."""
    db = tmp_path / "idx.sqlite"
    _write_index(db, [])
    library = _Library([_api_item(f"K{i}", f"https://a.test/{i}") for i in range(3)])

    with pytest.raises(SystemExit) as exc:
        run(library, "--db-path", str(db), "--show", "-1")
    assert exc.value.code == 2
    assert "--show" in capsys.readouterr().err
    assert library.requests == []  # refused before the library was paged

    # Positive controls: zero is a legitimate "counts only", and a positive
    # number truncates with an exact remainder.
    code, out = run(library, "--db-path", str(db), "--show", "0")
    assert code == 0
    assert "    3  items nothing indexes\n" in out
    assert "... and 3 more" in out
    code, out = run(library, "--db-path", str(db), "--show", "2")
    assert "... and 1 more" in out


def test_an_item_with_no_key_is_not_compared_against_unkeyed_rows() -> None:
    """`by_key` grouped every row, including the ones with an EMPTY zotero_key,
    under "". An item whose key was missing (main reads it with `.get("key", "")`)
    then "matched" every unfinished claim and was reported as that many URL
    disagreements, instead of as an item nothing indexes."""
    rows = [
        _row("https://a.test/1", pending="P1"),
        _row("https://a.test/2", pending="P2"),
    ]
    items = [_item("", "https://a.test/elsewhere")]

    found = verify_index.compare(rows, items)

    assert found["url_disagreement"] == []
    assert [i["url"] for i in found["orphan_stranded"]] == ["https://a.test/elsewhere"]
    assert len(found["row_no_key"]) == 2
    # Positive control: a keyed item is still matched to its row.
    found = verify_index.compare(
        [_row("https://a.test/1", key="K1")], [_item("K1", "https://a.test/other")]
    )
    assert len(found["url_disagreement"]) == 1


def test_a_padded_item_url_is_read_the_same_way_by_both_checks() -> None:
    """The disagreement check stripped the item's url and the duplicate check did
    not, so one item was "the same url" to the first and "a url nothing indexes"
    to the second: a duplicate filed as merely stranded."""
    rows = [_row("https://a.test/x", key="K1")]
    items = [_item("K1", "https://a.test/x"), _item("K2", "  https://a.test/x\n")]

    found = verify_index.compare(rows, items)

    assert [i["key"] for i in found["orphan_duplicate"]] == ["K2"]
    assert found["orphan_stranded"] == []
    assert found["url_disagreement"] == []


# --- end to end over the client ---------------------------------------------------


def test_report_pages_the_whole_collection_and_sorts_every_finding(run, tmp_path: Path) -> None:
    db = tmp_path / "idx.sqlite"
    fresh = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    _write_index(
        db,
        [
            _row("https://a.test/agree", key="KAGREE"),
            _row("https://a.test/old", key="KDRIFT"),
            _row("https://a.test/dup", key="KDUP1"),
            _row("https://a.test/gone", key="KGONE"),
            _row("https://a.test/claim", pending="KPEND", claimed_at=fresh),
        ],
    )
    filler = [_api_item(f"F{i:04}", f"https://a.test/f/{i}") for i in range(150)]
    items = [
        _api_item("KAGREE", "https://a.test/agree"),
        _api_item("KDRIFT", "https://a.test/new"),
        _api_item("KDUP1", "https://a.test/dup"),
        _api_item("KDUP2", "https://a.test/dup"),
        _api_item("KPEND", "https://a.test/claim"),
        *filler,
    ]
    library = _Library(items)

    code, out = run(library, "--db-path", str(db), "--show", "1")

    assert [int(r.url.params["start"]) for r in library.requests] == [0, 100]
    assert "index rows: 5    collection items: 155" in out
    assert "    1  index row and item hold DIFFERENT urls" in out
    assert "KDRIFT  index: https://a.test/old" in out
    assert "    1  items nothing indexes, whose url IS indexed elsewhere" in out
    assert "KDUP2  added 2026-05-05  https://a.test/dup" in out
    assert "  150  items nothing indexes\n" in out
    assert "... and 149 more" in out
    assert "    1  items held by an unresolved claim" in out
    assert "    1  index rows whose item is trashed or deleted" in out
    assert "KGONE       https://a.test/gone" in out
    assert "in flight" in out
    # The unresolved claim and the young claim are not counted as faults.
    assert out.rstrip().endswith("disagreements: 153")
    assert code == 0

    code, _ = run(library, "--db-path", str(db), "--strict")
    assert code == 1


def test_strict_passes_when_only_claims_are_outstanding(run, tmp_path: Path) -> None:
    """Positive control for --strict: a claim the protocol will complete is not a
    disagreement, so a strict run over one must still exit 0."""
    db = tmp_path / "idx.sqlite"
    _write_index(db, [_row("https://a.test/c", pending="KP", claimed_at=NOW.isoformat())])
    code, out = run(
        _Library([_api_item("KP", "https://a.test/c")]), "--db-path", str(db), "--strict"
    )
    assert code == 0
    assert "disagreements: 0" in out


def test_the_default_db_path_comes_from_config(run) -> None:
    db = run.default_db
    _write_index(db, [_row("https://a.test/x", key="K1")])
    code, out = run(_Library([_api_item("K1", "https://a.test/x")]))
    assert code == 0
    assert "index rows: 1    collection items: 1" in out


def test_a_failed_page_raises_instead_of_reporting_a_partial_sweep(run, tmp_path: Path) -> None:
    """A report over a collection it could not finish reading would call every
    unread item's row "trashed or deleted". It must not print a verdict."""
    db = tmp_path / "idx.sqlite"
    _write_index(db, [_row("https://a.test/x", key="K1")])
    with pytest.raises(ZoteroError, match="500"):
        run(_Library([], status=500), "--db-path", str(db))


def test_null_fields_in_an_api_item_do_not_break_the_listing(run, tmp_path: Path) -> None:
    db = tmp_path / "idx.sqlite"
    _write_index(db, [])
    raw = [{"key": "K1", "data": {"key": "K1", "url": None, "title": None}}, {"key": "K2"}]
    code, out = run(_Library(raw), "--db-path", str(db))
    assert code == 0
    assert "    2  items nothing indexes" in out


def test_the_script_refuses_a_negative_show_when_run_for_real(tmp_path: Path) -> None:
    """The real CLI boundary: the file run as a program, in an environment that
    holds no credentials. argparse refuses before config is read, so this cannot
    reach a library; the positive control is `--help`, which exits 0."""
    script = PLUGIN_ROOT / "scripts" / "verify_index.py"
    env = clean_env(tmp_path / "state")

    bad = subprocess.run(
        [sys.executable, str(script), "--show", "-3"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert bad.returncode == 2
    assert "--show: must be 0 or more, got -3" in bad.stderr

    ok = subprocess.run(
        [sys.executable, str(script), "--help"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ok.returncode == 0
    assert "--strict" in ok.stdout


# --- claim_age_note: every boundary --------------------------------------------------


@pytest.mark.parametrize(
    ("age_s", "note"),
    [
        (0, "claimed 0s ago; in flight"),
        (12, "claimed 12s ago; in flight"),
        (STALE_CLAIM_S - 1, f"claimed {int(STALE_CLAIM_S) - 1}s ago; in flight"),
        (STALE_CLAIM_S, "claimed 3m ago; cut off -- drain_queue settles it"),
        (3599, "claimed 59m ago; cut off -- drain_queue settles it"),
        (3600, "claimed 1h ago; cut off -- drain_queue settles it"),
        (86399, "claimed 23h ago; cut off -- drain_queue settles it"),
        (86400, "claimed 1d ago; cut off -- drain_queue settles it"),
        (400 * 86400, "claimed 400d ago; cut off -- drain_queue settles it"),
    ],
)
def test_claim_age_note_boundaries(age_s: float, note: str) -> None:
    stamp = (NOW - timedelta(seconds=age_s)).isoformat()
    assert verify_index.claim_age_note({"claimed_at": stamp}, now=NOW) == note


@pytest.mark.parametrize("missing", [{}, {"claimed_at": None}, {"claimed_at": ""}])
def test_claim_age_note_without_a_stamp(missing: dict) -> None:
    assert verify_index.claim_age_note(missing, now=NOW) == "claimed before 0.10.0; no timestamp"


def test_claim_age_note_reads_any_utc_offset() -> None:
    """The same instant written in another zone is the same age."""
    stamp = (NOW - timedelta(days=2)).astimezone(timezone(timedelta(hours=-7))).isoformat()
    assert verify_index.claim_age_note({"claimed_at": stamp}, now=NOW) == (
        "claimed 2d ago; cut off -- drain_queue settles it"
    )


# --- compare: invariants over generated stores ----------------------------------------
#
# hypothesis is not a dev dependency here, so these are table-driven: a seeded
# generator builds stores from a small vocabulary of keys and urls (so that
# collisions -- shared urls, shared keys, claims naming real items -- are
# common, not rare) and every invariant is checked against an independent
# restatement of what each bucket means.

KEYS = ["", "K1", "K2", "K3", "K4", "K5"]
URLS = ["https://a.test/1", "https://a.test/2", "https://a.test/3", " https://a.test/1", ""]


def _stores(seed: int) -> tuple[list[dict], list[dict]]:
    rng = random.Random(seed)
    rows: dict[str, dict] = {}
    for n in range(rng.randint(0, 6)):
        url = (
            f"https://a.test/{rng.randint(1, 4)}" if rng.random() < 0.8 else f"https://u.test/ü{n}"
        )
        key = rng.choice(KEYS)
        pending = rng.choice(KEYS) if not key else rng.choice(["", key])
        rows[url] = _row(url, key=key, pending=pending)  # url_canonical is the PRIMARY KEY
    items = [_item(rng.choice(KEYS[1:]), rng.choice(URLS)) for _ in range(rng.randint(0, 6))]
    return list(rows.values()), items


SEEDS = range(400)


def _for_every_seed(check) -> None:
    """One test per property, not per seed: the README's test count is checked
    against the collected total, and 400 near-identical ids would swamp it. A
    failure still names the seed that reproduces it."""
    for seed in SEEDS:
        try:
            check(seed)
        except AssertionError as e:
            raise AssertionError(f"seed {seed}: {e}") from e


def test_compare_invariants() -> None:
    _for_every_seed(_check_invariants)


def test_compare_does_not_depend_on_input_order() -> None:
    _for_every_seed(_check_order_free)


def test_two_stores_that_agree_report_nothing() -> None:
    """The negative control for every invariant: a library built FROM the index,
    one item per keyed row and holding its url, disagrees about nothing."""
    _for_every_seed(_check_agreement)


def _check_invariants(seed: int) -> None:
    rows, items = _stores(seed)
    rows_before, items_before = deepcopy(rows), deepcopy(items)

    found = verify_index.compare(rows, items)

    # Pure: neither input is touched, and the answer does not depend on the run.
    assert rows == rows_before and items == items_before
    assert found == verify_index.compare(deepcopy(rows), deepcopy(items))

    keyed = {r["zotero_key"] for r in rows if r["zotero_key"]}
    item_keys = {i["key"] for i in items}
    pending = {r["pending_key"] for r in rows if not r["zotero_key"] and r["pending_key"]}
    indexed = {r["url_canonical"] for r in rows}

    def ids(xs):
        return sorted(id(x) for x in xs)

    # Every item with no keyed row lands in EXACTLY one orphan bucket, and the
    # right one; every item with a keyed row lands in none.
    orphans = [i for i in items if i["key"] not in keyed]
    assert ids(found["orphan_pending_claim"]) == ids(i for i in orphans if i["key"] in pending)
    assert ids(found["orphan_duplicate"]) == ids(
        i for i in orphans if i["key"] not in pending and i["url"].strip() in indexed
    )
    assert ids(found["orphan_stranded"]) == ids(
        i for i in orphans if i["key"] not in pending and i["url"].strip() not in indexed
    )

    # Every row is in at most one row bucket, and the one its key says.
    assert ids(found["row_no_key"]) == ids(r for r in rows if not r["zotero_key"])
    assert ids(found["row_item_missing"]) == ids(
        r for r in rows if r["zotero_key"] and r["zotero_key"] not in item_keys
    )

    # A disagreement is exactly a (row, item) pair sharing a key with different urls.
    expected = sorted(
        (id(r), id(i))
        for i in items
        for r in rows
        if r["zotero_key"]
        and r["zotero_key"] == i["key"]
        and i["url"].strip() != r["url_canonical"]
    )
    assert sorted((id(r), id(i)) for r, i in found["url_disagreement"]) == expected


def _check_order_free(seed: int) -> None:
    rows, items = _stores(seed)
    found = verify_index.compare(rows, items)
    rng = random.Random(-seed)
    rows2, items2 = rows[:], items[:]
    rng.shuffle(rows2)
    rng.shuffle(items2)
    again = verify_index.compare(rows2, items2)

    def canon(v):
        return sorted(json.dumps(x, sort_keys=True) for x in v)

    assert {k: canon(v) for k, v in found.items()} == {k: canon(v) for k, v in again.items()}


def _check_agreement(seed: int) -> None:
    rows, _ = _stores(seed)
    by_key: dict[str, dict] = {}
    for r in rows:
        if r["zotero_key"]:
            by_key.setdefault(r["zotero_key"], r)
    rows = [r for r in rows if not r["zotero_key"] or by_key[r["zotero_key"]] is r]
    items = [_item(k, r["url_canonical"]) for k, r in by_key.items()]

    found = verify_index.compare(rows, items)

    for name in ("url_disagreement", "orphan_duplicate", "orphan_stranded", "row_item_missing"):
        assert found[name] == [], name

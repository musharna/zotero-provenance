"""Table-driven invariants of `sqlite_cache`.

hypothesis is not a dev dependency of this repo (adding it touches the lock),
so each invariant is checked over an explicit table of inputs chosen for the
edges: empty, unicode, NUL, very long, duplicates, boundaries. No Zotero API or
network is involved: the module is the local index only.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from zotero_capture import sqlite_cache as sc
from zotero_capture.sqlite_cache import (
    MIGRATIONS,
    RETRY_QUEUE_MAX,
    ZOTERO_KEY_ALPHABET,
    ZOTERO_KEY_RE,
    IndexIdentityMismatch,
    bind_identity,
    clear_pending_tags,
    drop_row,
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    new_zotero_key,
    peek_pending_tags,
    queue_pending_tags,
    read_identity,
    release_url,
    require_identity,
    reserve_url,
    retry_queue_depth,
    retry_queue_entries,
    row_for_url,
    rows_needing_hash,
    rows_with_hash,
    set_content_hash,
    set_content_sketch,
    set_fetch_outcome,
    set_stable_digest,
    set_verify_outcome,
    set_zotero_key,
    take_pending_tags,
    unverified_count,
    update_last_seen,
)

D = date(2026, 5, 5)

# Strings that have broken a text column somewhere: empty, non-ASCII in every
# plane, an embedded NUL, SQL and LIKE metacharacters, and one far past a page.
ODD_STRINGS = [
    "",
    "https://bücher.example/ü",
    "https://example.org/😀?q=☃",
    "https://example.org/a\x00b",
    "https://example.org/'; DROP TABLE url_index; --",
    "https://example.org/%_\\",
    "https://example.org/" + "x" * 100_000,
]


def _hash(db: Path, url: str, **kw) -> None:
    args = dict(
        content_hash="h",
        hashed_at="T",
        covers_bytes=10,
        complete=True,
        sketch="",
        sketch_algo="",
    )
    args.update(kw)
    assert set_content_hash(db, url, **args)


# --- keys -----------------------------------------------------------------------


def test_every_generated_key_is_a_valid_zotero_key() -> None:
    keys = {new_zotero_key() for _ in range(500)}
    assert all(ZOTERO_KEY_RE.fullmatch(k) for k in keys)
    assert len(keys) > 490, "keys must not collide in practice"
    for ambiguous in "01O":
        assert ambiguous not in ZOTERO_KEY_ALPHABET
    assert len(ZOTERO_KEY_ALPHABET) == len(set(ZOTERO_KEY_ALPHABET)) == 33
    assert not ZOTERO_KEY_RE.fullmatch("ABCDEFG0")  # negative control


# --- what goes in comes out ------------------------------------------------------


@pytest.mark.parametrize("url", ODD_STRINGS, ids=range(len(ODD_STRINGS)))
def test_a_url_round_trips_exactly(tmp_path: Path, url: str) -> None:
    db = tmp_path / "i.db"
    assert lookup_url(db, url) is None
    insert_url(db, url, "KEYAAAAA", D)
    row = lookup_url(db, url)
    assert row is not None and row["url_canonical"] == url
    assert row["zotero_key"] == "KEYAAAAA"
    assert row["first_seen"] == row["last_seen"] == "2026-05-05"
    assert row_for_url(db, url)["url_canonical"] == url
    # Exact match only: a prefix or the empty string is a different row.
    if url:
        assert lookup_url(db, url[:-1]) is None


def test_insert_is_first_writer_wins(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    insert_url(db, "u", "FIRSTKEY", date(2026, 1, 1))
    insert_url(db, "u", "SECONDKY", date(2026, 2, 2))
    assert lookup_url(db, "u")["zotero_key"] == "FIRSTKEY"
    assert lookup_url(db, "u")["first_seen"] == "2026-01-01"


# --- reservation protocol: at most one winner, and only the owner completes it ---

# Each step: (actor, op, expected return). Actor "A"/"B" own pending keys
# "AAAAAAAA"/"BBBBBBBB"; "-" acts without one (the legacy, non-CAS path).
_RESERVATION_SCRIPTS = {
    "loser cannot complete": [
        ("A", "reserve", True),
        ("B", "reserve", False),
        ("B", "set", False),
        ("A", "set", True),
    ],
    "loser cannot release": [
        ("A", "reserve", True),
        ("B", "release", False),
        ("A", "release", True),
        ("B", "reserve", True),
    ],
    "completed row cannot be released by anyone": [
        ("A", "reserve", True),
        ("A", "set", True),
        ("A", "release", False),
        ("-", "release", False),
        ("B", "reserve", False),
    ],
    "reaped claim: stale owner cannot stamp the successor": [
        ("A", "reserve", True),
        ("-", "release", True),  # a reaper releases A's abandoned claim
        ("B", "reserve", True),
        ("A", "set", False),
        ("A", "release", False),
        ("B", "set", True),
    ],
}


@pytest.mark.parametrize("script", list(_RESERVATION_SCRIPTS), ids=list(_RESERVATION_SCRIPTS))
def test_reservation_protocol(tmp_path: Path, script: str) -> None:
    db = tmp_path / "i.db"
    url = "https://example.org/claimed"
    keys = {"A": "AAAAAAAA", "B": "BBBBBBBB", "-": None}
    for actor, op, expected in _RESERVATION_SCRIPTS[script]:
        pk = keys[actor]
        if op == "reserve":
            got = reserve_url(db, url, D, pending_key=pk)
        elif op == "set":
            got = set_zotero_key(db, url, pk or "LEGACYKY", pending_key=pk)
        else:
            got = release_url(db, url, pending_key=pk)
        assert got is expected, (actor, op)
        row = lookup_url(db, url)
        # Invariant: a row with a key is never one whose key came from a loser.
        if row and row["zotero_key"]:
            assert row["zotero_key"] == row["pending_key"]


def test_a_reservation_records_its_claim(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    assert reserve_url(db, "u", D)
    row = lookup_url(db, "u")
    assert row["zotero_key"] == ""
    assert ZOTERO_KEY_RE.fullmatch(row["pending_key"])
    assert row["claimed_at"]


# --- last_seen is the max of every sighting ---------------------------------------

_SIGHTINGS = [
    [],
    [date(2026, 5, 6)],
    [date(2026, 5, 9), date(2026, 5, 7)],
    [date(2026, 5, 4)],  # before first_seen: does not rewind it either
    [date(2026, 5, 7), date(2026, 5, 7), date(2027, 1, 1), date(2026, 12, 31)],
    [date(1, 1, 1), date(9999, 12, 31), date(2026, 5, 5)],
]


@pytest.mark.parametrize("sightings", _SIGHTINGS)
def test_last_seen_is_the_latest_sighting(tmp_path: Path, sightings: list[date]) -> None:
    db = tmp_path / "i.db"
    insert_url(db, "u", "KEYAAAAA", D)
    for seen in sightings:
        update_last_seen(db, "u", seen)
    row = lookup_url(db, "u")
    assert row["last_seen"] == max([D, *sightings]).isoformat()
    assert row["first_seen"] == D.isoformat(), "first_seen is never touched"


# --- pending tags: a set per URL, cleared only by name ----------------------------


def test_pending_tags_behave_as_a_set_per_url(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    queue_pending_tags(db, "u", [])  # no-op
    assert peek_pending_tags(db, "u") == []
    tags = ["b", "a", "a", "ü-tag", "😀", "x" * 5000, "%", "_"]
    queue_pending_tags(db, "u", tags)
    queue_pending_tags(db, "v", ["other"])
    assert peek_pending_tags(db, "u") == sorted(set(tags))
    assert peek_pending_tags(db, "u") == peek_pending_tags(db, "u"), "peek does not consume"

    clear_pending_tags(db, "u", [])  # no-op
    clear_pending_tags(db, "u", ["a", "not-queued", "%"])
    assert peek_pending_tags(db, "u") == sorted(set(tags) - {"a", "%"})
    # A LIKE metacharacter is a literal tag, not a pattern.
    assert "_" in peek_pending_tags(db, "u")

    assert take_pending_tags(db, "u") == sorted(set(tags) - {"a", "%"})
    assert peek_pending_tags(db, "u") == []
    assert take_pending_tags(db, "u") == []
    assert peek_pending_tags(db, "v") == ["other"], "other URLs are untouched"


def test_drop_row_forgets_one_url_and_nothing_else(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    for url in ("u", "v"):
        insert_url(db, url, "KEYAAAAA", D)
        queue_pending_tags(db, url, ["t"])
    drop_row(db, "u")
    drop_row(db, "never-there")  # no-op, no error
    assert lookup_url(db, "u") is None and peek_pending_tags(db, "u") == []
    assert lookup_url(db, "v") is not None and peek_pending_tags(db, "v") == ["t"]


# --- the retry queue is bounded and counts attempts ------------------------------


def test_retry_queue_is_bounded_and_counts_attempts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sc, "RETRY_QUEUE_MAX", 3)
    db = tmp_path / "i.db"
    common = dict(project="p", context="c", seen_date="2026-12-01")
    accepted = []
    for i, url in enumerate(["a", "b", "a", "c", "d", "b", "e"]):
        accepted.append(enqueue_retry(db, url_canonical=url, error=f"e{i}", now=f"T{i}", **common))
        assert retry_queue_depth(db) <= 3
    # "d" and "e" arrive when full and are refused; repeats are always accepted.
    assert accepted == [True, True, True, True, False, True, False]
    entries = retry_queue_entries(db)
    assert [e["url_canonical"] for e in entries] == ["a", "b", "c"], "oldest first"
    assert {e["url_canonical"]: e["attempts"] for e in entries} == {"a": 2, "b": 2, "c": 1}
    a = entries[0]
    assert (a["first_failed"], a["last_failed"], a["last_error"]) == ("T0", "T2", "e2")
    assert a["context"] == "c" and a["seen_date"] == "2026-12-01"


def test_retry_queue_default_bound_is_the_documented_one() -> None:
    assert RETRY_QUEUE_MAX == 500


@pytest.mark.parametrize("error", ["", "ü" * 600, "x" * 499, "x" * 500, "x" * 501, "😀" * 10_000])
def test_a_queued_error_keeps_at_most_500_characters(tmp_path: Path, error: str) -> None:
    db = tmp_path / "i.db"
    kw = dict(project="p", context=None, seen_date="d", now="T")
    assert enqueue_retry(db, url_canonical="u", error=error, **kw)
    assert retry_queue_entries(db)[0]["last_error"] == error[:500]
    assert enqueue_retry(db, url_canonical="u", error=error[::-1], **kw)
    assert retry_queue_entries(db)[0]["last_error"] == error[::-1][:500]


def test_retry_entries_tie_break_on_url(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    for url in ("c", "a", "b"):
        enqueue_retry(
            db, url_canonical=url, project="p", context=None, seen_date="d", error="e", now="T"
        )
    assert [e["url_canonical"] for e in retry_queue_entries(db)] == ["a", "b", "c"]
    assert sc.dequeue_retry(db, "b") is True
    assert sc.dequeue_retry(db, "b") is False
    assert [e["url_canonical"] for e in retry_queue_entries(db)] == ["a", "c"]


def test_retry_queue_depth_of_a_missing_index_is_zero_and_creates_nothing(tmp_path: Path) -> None:
    db = tmp_path / "nested" / "i.db"
    assert retry_queue_depth(db) == 0
    assert not db.exists() and not db.parent.exists()


def test_retry_queue_depth_of_an_index_without_the_table_is_zero(tmp_path: Path) -> None:
    """The documented fallback for an index predating the table. Reachable when
    this process has already brought the path up to date and the table is gone
    underneath it."""
    db = tmp_path / "i.db"
    init_db(db)
    enqueue_retry(
        db, url_canonical="u", project="p", context=None, seen_date="d", error="e", now="T"
    )
    assert retry_queue_depth(db) == 1  # positive control
    with sqlite3.connect(db) as raw:
        raw.execute("DROP TABLE retry_queue")
    raw.close()
    assert retry_queue_depth(db) == 0


# --- every limit means "at most this many", and only representable ones pass ------


@pytest.mark.parametrize("n", [0, 1, 5])
@pytest.mark.parametrize("limit", [None, 0, 1, 3, 5, 10, 2**63 - 1])
def test_a_limit_caps_every_listing(tmp_path: Path, n: int, limit: int | None) -> None:
    db = tmp_path / "i.db"
    init_db(db)
    for i in range(n):
        url = f"https://example.org/{i}"
        insert_url(db, url, "KEYAAAAA", D)
        enqueue_retry(
            db, url_canonical=url, project="p", context=None, seen_date="d", error="e", now="T"
        )
    want = n if limit is None else min(n, limit)
    assert len(rows_needing_hash(db, limit=limit)) == want
    assert len(retry_queue_entries(db, limit=limit)) == want
    for i in range(n):
        _hash(db, f"https://example.org/{i}")
    assert len(rows_with_hash(db, limit=limit)) == want


@pytest.mark.parametrize("limit", [-1, -(2**63), 2**63, 10**30])
def test_an_unrepresentable_limit_is_a_value_error(tmp_path: Path, limit: int) -> None:
    db = tmp_path / "i.db"
    for listing in (rows_needing_hash, rows_with_hash, retry_queue_entries):
        with pytest.raises(ValueError, match="limit must be"):
            listing(db, limit=limit)


# --- host scope: a boundary on the parsed host --------------------------------------

# (only_host as typed, url, in scope)
_SCOPE_TABLE = [
    ("example.com", "https://example.com", True),
    ("example.com", "http://example.com/x", True),
    ("example.com", "https://example.com?q=1", True),
    ("example.com", "https://a.b.example.com/x", True),
    ("example.com", "https://example.com:8080", True),
    ("example.com", "https://u:p@example.com/x", True),
    ("EXAMPLE.COM", "https://www.example.com/x", True),
    ("  .example.com ", "https://example.com/x", True),
    ("example.com", "ftp://example.com/x", False),  # scheme out of scope, as before
    ("example.com", "https://example.co/x", False),
    ("example.com", "https://xexample.com/x", False),
    ("example.com", "https://example.com.evil.test", False),
    ("example.com", "https://evil.test/.example.com", False),
    ("example.com", "https://evil.test#.example.com", False),
    ("example.com", "https://example.com@evil.test", False),
    ("example.com", "https://[::1", False),  # unparseable: out, not an error
    ("example.com", "not a url", False),
    ("example.com", "", False),
    ("com", "https://example.com/x", True),  # a TLD is a host too
    ("[::1]", "http://[::1]:8080/x", True),
    ("::1", "http://[::1]/x", True),
    ("bücher.de", "https://bücher.de/x", True),
    ("bücher.de", "https://www.BÜCHER.de/x", True),
    ("%", "https://example.com/%", False),
    ("_", "https://_.example.com/", False),
    ("_.example.com", "https://_.example.com/", True),
    ("exampl_.com", "https://example.com/", False),
]


@pytest.mark.parametrize("only_host,url,in_scope", _SCOPE_TABLE)
def test_scope_table(tmp_path: Path, only_host: str, url: str, in_scope: bool) -> None:
    db = tmp_path / "i.db"
    insert_url(db, url, "KEYAAAAA", D)
    got = [r["url_canonical"] for r in rows_needing_hash(db, only_host=only_host)]
    assert (url in got) is in_scope
    assert len(got) == int(in_scope), "the filter takes exactly the rows in scope"


@pytest.mark.parametrize("bad", ["", "   ", ".", "..", "[]"])
def test_an_empty_scope_is_refused(tmp_path: Path, bad: str) -> None:
    db = tmp_path / "i.db"
    insert_url(db, "https://example.com", "KEYAAAAA", D)
    assert rows_needing_hash(db, only_host="example.com")  # positive control
    with pytest.raises(ValueError, match="only_host"):
        rows_needing_hash(db, only_host=bad)
    with pytest.raises(ValueError, match="only_host"):
        rows_with_hash(db, only_host=bad)


@pytest.mark.parametrize("value", [None, 1, 2.5, b"https://example.com"])
def test_the_scope_predicate_is_total(value) -> None:
    assert sc._host_in_scope(value, "example.com") is False
    assert sc._host_in_scope("https://example.com", value) is False
    assert sc._host_in_scope("https://example.com", "example.com") is True


# --- selection: which rows each pass sees -----------------------------------------


def test_rows_needing_hash_selection(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    insert_url(db, "https://e.org/new", "K1111111", date(2026, 1, 2))
    insert_url(db, "https://e.org/ok", "K2222222", date(2026, 1, 1))
    insert_url(db, "https://e.org/dead", "K3333333", date(2026, 1, 3))
    insert_url(db, "https://e.org/done", "K4444444", date(2026, 1, 4))
    reserve_url(db, "https://e.org/inflight", date(2026, 1, 1))
    set_fetch_outcome(db, "https://e.org/ok", outcome="ok", at="T", final_url="")
    set_fetch_outcome(db, "https://e.org/dead", outcome="gone", at="T", final_url="x")
    _hash(db, "https://e.org/done")

    def urls(**kw):
        return [r["url_canonical"] for r in rows_needing_hash(db, **kw)]

    assert urls() == ["https://e.org/ok", "https://e.org/new"], "oldest sighting first"
    assert urls(include_failed=True) == [
        "https://e.org/ok",
        "https://e.org/new",
        "https://e.org/dead",
    ]
    assert urls(only_outcome="gone") == ["https://e.org/dead"]
    assert urls(only_outcome="gone", include_failed=False) == ["https://e.org/dead"]
    assert urls(only_outcome="nonesuch") == []


def test_rows_with_hash_is_stalest_first_and_filters_on_verify_outcome(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    for url in ("https://e.org/a", "https://e.org/b", "https://e.org/c", "https://e.org/x"):
        insert_url(db, url, "KEYAAAAA", D)
    for url in ("https://e.org/a", "https://e.org/b", "https://e.org/c"):
        _hash(db, url)
    assert unverified_count(db) == 3
    assert set_verify_outcome(db, "https://e.org/a", outcome="same", at="2026-02")
    assert set_verify_outcome(db, "https://e.org/b", outcome="changed", at="2026-01")
    assert unverified_count(db) == 1
    got = [r["url_canonical"] for r in rows_with_hash(db)]
    assert got == ["https://e.org/c", "https://e.org/b", "https://e.org/a"]
    assert [r["url_canonical"] for r in rows_with_hash(db, only_outcome="changed")] == [
        "https://e.org/b"
    ]


# --- column rules: what each setter may and may not overwrite -----------------------


@pytest.mark.parametrize(
    "complete,covers,want_truncated",
    [(True, 0, 0), (True, 10**12, 0), (False, 1, 1), (False, -1, 1)],
)
def test_set_content_hash_records_what_it_covers(
    tmp_path: Path, complete: bool, covers: int, want_truncated: int
) -> None:
    db = tmp_path / "i.db"
    insert_url(db, "u", "KEYAAAAA", D)
    assert set_content_hash(
        db,
        "u",
        content_hash="abc",
        hashed_at="T",
        covers_bytes=covers,
        complete=complete,
        sketch="s",
        sketch_algo="alg",
    )
    row = row_for_url(db, "u")
    assert (row["hash_bytes"], row["hash_truncated"]) == (covers, want_truncated)
    assert (row["content_sketch"], row["content_sketch_algo"]) == ("s", "alg")


def test_a_fresh_row_carries_the_never_values(tmp_path: Path) -> None:
    """The migration defaults are findings, not conveniences: -1 bytes means
    never recorded, '' means never attempted/verified/derived."""
    db = tmp_path / "i.db"
    insert_url(db, "u", "KEYAAAAA", D)
    row = row_for_url(db, "u")
    assert row["hash_bytes"] == -1 and row["stable_bytes"] == -1
    assert row["hash_truncated"] == 0
    for col in ("content_hash", "final_url", "verified_at", "stable_digest", "content_sketch"):
        assert row[col] == ""


def test_the_sketch_is_write_once(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    insert_url(db, "u", "KEYAAAAA", D)
    assert set_content_sketch(db, "u", sketch="first", algo="a1")
    assert not set_content_sketch(db, "u", sketch="second", algo="a2")
    row = row_for_url(db, "u")
    assert (row["content_sketch"], row["content_sketch_algo"]) == ("first", "a1")


def test_a_stable_digest_is_replaced_only_by_another_method(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    insert_url(db, "u", "KEYAAAAA", D)
    assert set_stable_digest(db, "u", digest="d1", covers_bytes=5, algo="lines")
    assert not set_stable_digest(db, "u", digest="d2", covers_bytes=6, algo="lines")
    assert row_for_url(db, "u")["stable_digest"] == "d1"
    assert set_stable_digest(db, "u", digest="d3", covers_bytes=7, algo="cdc")
    row = row_for_url(db, "u")
    assert (row["stable_digest"], row["stable_bytes"], row["stable_algo"]) == ("d3", 7, "cdc")


def test_no_setter_creates_a_row(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    init_db(db)
    missing = "https://example.org/missing"
    assert not set_zotero_key(db, missing, "KEYAAAAA")
    assert not release_url(db, missing)
    assert not set_fetch_outcome(db, missing, outcome="ok", at="T", final_url="")
    assert not set_verify_outcome(db, missing, outcome="same", at="T")
    assert not set_content_sketch(db, missing, sketch="s", algo="a")
    assert not set_stable_digest(db, missing, digest="d", covers_bytes=1, algo="a")
    assert not set_content_hash(
        db,
        missing,
        content_hash="h",
        hashed_at="T",
        covers_bytes=1,
        complete=True,
        sketch="",
        sketch_algo="",
    )
    with pytest.raises(KeyError):
        update_last_seen(db, missing, D)
    assert row_for_url(db, missing) is None
    assert lookup_url(db, missing) is None


# --- identity: adopt, rebind when empty, refuse when populated ----------------------

X = dict(
    api_origin="https://api.zotero.org", library_type="user", library_id="1", collection_key="C1"
)
Y = dict(X, collection_key="C2")


@pytest.mark.parametrize("populated", [False, True])
@pytest.mark.parametrize("bound", [None, "X", "Y"])
def test_identity_rules(tmp_path: Path, populated: bool, bound: str | None) -> None:
    db = tmp_path / "i.db"
    init_db(db)
    if bound:
        bind_identity(db, **{"X": X, "Y": Y}[bound])
    if populated:
        insert_url(db, "u", "KEYAAAAA", D)

    # require_identity verifies and never adopts.
    must_refuse = populated and bound != "X"
    if must_refuse:
        with pytest.raises(IndexIdentityMismatch):
            require_identity(db, **X)
    else:
        require_identity(db, **X)
    assert read_identity(db) == ({"X": X, "Y": Y}[bound] if bound else None)

    # bind_identity adopts an unbound or empty index, refuses a populated other.
    if populated and bound == "Y":
        with pytest.raises(IndexIdentityMismatch, match="collection_key"):
            bind_identity(db, **X)
        assert read_identity(db) == Y
    else:
        bind_identity(db, **X)
        assert read_identity(db) == X


def test_identity_ignores_a_trailing_slash_on_the_origin(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    bind_identity(db, **dict(X, api_origin="https://api.zotero.org///"))
    insert_url(db, "u", "KEYAAAAA", D)
    assert read_identity(db) == X
    require_identity(db, **X)
    bind_identity(db, **X)


# --- the write transaction: all or nothing, and the lock is always released ----------


def test_a_failed_write_transaction_rolls_back_and_releases_the_lock(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    init_db(db)
    conn = sc._connect(db)
    try:
        with sc._write_transaction(conn):  # positive control: commits
            conn.execute("INSERT INTO pending_tags VALUES ('u', 'kept')")
        with pytest.raises(ZeroDivisionError):
            with sc._write_transaction(conn):
                conn.execute("INSERT INTO pending_tags VALUES ('u', 'rolled-back')")
                1 / 0
        assert not conn.in_transaction
    finally:
        conn.close()
    assert peek_pending_tags(db, "u") == ["kept"]
    other = sqlite3.connect(db, timeout=0)
    try:
        with other:  # would raise "database is locked" if the lock leaked
            other.execute("INSERT INTO pending_tags VALUES ('u', 'later')")
    finally:
        other.close()


# --- schema ------------------------------------------------------------------------


def test_the_schema_is_idempotent_and_complete(tmp_path: Path) -> None:
    db = tmp_path / "i.db"
    init_db(db)
    init_db(db)
    # Each migration names its table: "ALTER TABLE <table> ADD COLUMN <column> ...".
    added = {(stmt.split()[2], stmt.split()[5]) for stmt in MIGRATIONS}
    with sqlite3.connect(db) as raw:
        cols = {
            (table, r[1])
            for table in {t for t, _ in added}
            for r in raw.execute(f"PRAGMA table_info({table})")
        }
        tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    raw.close()
    assert added <= cols
    assert {"url_index", "index_identity", "pending_tags", "claim_link", "retry_queue"} <= tables


def test_a_migration_error_other_than_already_applied_is_raised(
    tmp_path: Path, monkeypatch
) -> None:
    db = tmp_path / "i.db"
    init_db(db)  # positive control: the real migrations re-apply cleanly
    monkeypatch.setattr(sc, "MIGRATIONS", ("ALTER TABLE no_such_table ADD COLUMN c TEXT",))
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        init_db(db)

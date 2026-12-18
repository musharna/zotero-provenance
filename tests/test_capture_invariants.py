"""Invariants of `capture_message`, checked over a table of messages.

Table-driven rather than property-based: hypothesis is not a dev dependency of
this project, and adding one is a lockfile change. Each row is a message chosen
to sit on an edge (empty, unicode, repeated spellings, many URLs, excluded-only,
mixed), and every invariant below is asserted for every row.

Every Zotero call goes to `FakeZotero`; the index is a real SQLite file.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import zotero_capture.capture as capture_mod
from zotero_capture.capture import (
    DEFAULT_CONTEXT,
    INDEX_IDENTITY_MISMATCH,
    STALE_CLAIM_S,
    CaptureResult,
    capture_message,
)
from zotero_capture.sqlite_cache import (
    RETRY_QUEUE_MAX,
    enqueue_retry,
    init_db,
    lookup_url,
    reserve_url,
    retry_queue_depth,
    retry_queue_entries,
)
from zotero_capture.url_processing import canonicalize, extract_urls, is_excluded
from zotero_capture.zotero_client import ZoteroError

TODAY = date(2026, 12, 15)
T0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)

IDENTITY = {
    "api_origin": "https://api.zotero.org",
    "library_type": "user",
    "library_id": "1",
    "collection_key": "COLLECT1",
}


class FakeZotero:
    """Holds items by key and records every request. `fail` names URLs whose
    POST or PATCH raises a ZoteroError."""

    def __init__(self, fail: frozenset[str] = frozenset()) -> None:
        self.fail = fail
        self.items: dict[str, str] = {}  # key -> url
        self.posts: list[dict] = []
        self.tagged: list[tuple[str, list[str]]] = []

    def post_webpage_item(self, *, url_canonical, title, access_date, tags, item_key):
        self.posts.append(
            {"url": url_canonical, "title": title, "date": access_date, "tags": list(tags)}
        )
        if url_canonical in self.fail:
            raise ZoteroError(f"POST /items failed: 503 for {url_canonical}")
        self.items[item_key] = url_canonical
        return item_key

    def item_exists(self, item_key: str) -> bool:
        return item_key in self.items

    def add_tags(self, item_key, new_tags, *, title_resolver=None, attempts=3):
        if self.items.get(item_key) in self.fail:
            raise ZoteroError(f"PATCH /items/{item_key} failed: 503")
        self.tagged.append((item_key, list(new_tags)))
        return True


def _capture(db: Path, z: FakeZotero, message: str, **kw) -> CaptureResult:
    args = dict(
        message=message,
        project_slug="proj",
        context=None,
        today=TODAY,
        db_path=db,
        zotero=z,
        title_fetcher=lambda u: f"Title of {u}",
        now=T0,
    )
    args.update(kw)
    return capture_message(**args)


def _expected_canonicals(message: str) -> list[str]:
    """The distinct, non-excluded canonical URLs, first spelling first -- the
    module's contract restated from its parts, not from its loop."""
    out: list[str] = []
    for raw in extract_urls(message):
        c = canonicalize(raw)
        if not is_excluded(c) and c not in out:
            out.append(c)
    return out


def _rows(db: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM url_index ORDER BY url_canonical").fetchall()
    finally:
        conn.close()


MANY = " ".join(f"https://fixturehost.org/page/{i}" for i in range(60))

MESSAGES = {
    "empty": "",
    "whitespace": "   \n\t  ",
    "no-urls": "Nothing cited here, only prose and a (parenthetical).",
    "one": "See https://fixturehost.org/a for details.",
    "markdown-link": "Read [the paper](https://fixturehost.org/paper) first.",
    "same-url-four-spellings": (
        "https://fixturehost.org/x and https://FIXTUREHOST.org/x/ and "
        "https://fixturehost.org/x#frag and https://fixturehost.org/x?utm_source=feed"
    ),
    "unicode-path": "See https://fixturehost.org/wiki/Café_au_lait and https://fixturehost.org/日本語",
    "excluded-only": "Local: http://localhost:8080/x and http://192.168.1.5/admin",
    "mixed-excluded": "http://localhost/x then https://fixturehost.org/kept then http://10.0.0.1/",
    "code-span-is-not-a-citation": "Shown, not cited: `https://fixturehost.org/shown`.",
    "many": MANY,
    "query-and-port": "https://fixturehost.org:8443/search?q=a%20b&lang=en",
}


@pytest.fixture
def db(tmp_db: Path) -> Path:
    init_db(tmp_db)
    return tmp_db


# --- invariants over every message -------------------------------------------


@pytest.mark.parametrize("message", MESSAGES.values(), ids=MESSAGES.keys())
def test_a_clean_capture_accounts_for_every_url_once(db: Path, message: str) -> None:
    z = FakeZotero()
    expected = _expected_canonicals(message)

    result = _capture(db, z, message)

    assert result.errors == []
    assert result.refused is None and result.refused_kind is None
    assert result.urls_seen == len(expected)
    assert result.urls_new + result.urls_recurring + len(result.urls_deferred) == result.urls_seen
    # One POST per distinct canonical URL, in citation order, none excluded.
    assert [p["url"] for p in z.posts] == expected
    for p in z.posts:
        assert not is_excluded(p["url"])
        assert canonicalize(p["url"]) == p["url"], "a stored URL is a canonical fixed point"
    # Every claim completed: no row is left holding an empty key.
    rows = _rows(db)
    assert sorted(r["url_canonical"] for r in rows) == sorted(expected)
    assert all(r["zotero_key"] for r in rows)
    assert retry_queue_depth(db) == 0


@pytest.mark.parametrize("message", MESSAGES.values(), ids=MESSAGES.keys())
def test_capturing_the_same_message_again_creates_nothing(db: Path, message: str) -> None:
    z = FakeZotero()
    first = _capture(db, z, message)
    posts_after_first = len(z.posts)
    rows_after_first = [tuple(r) for r in _rows(db)]

    again = _capture(db, z, message)

    assert len(z.posts) == posts_after_first, "a second sighting must not POST again"
    assert again.urls_new == 0
    assert again.urls_recurring == first.urls_new
    assert again.errors == []
    assert [tuple(r) for r in _rows(db)] == rows_after_first


@pytest.mark.parametrize("message", MESSAGES.values(), ids=MESSAGES.keys())
def test_every_new_item_carries_exactly_its_provenance_tags(db: Path, message: str) -> None:
    z = FakeZotero()
    _capture(db, z, message, context="lit-review")
    for p in z.posts:
        host = p["url"].split("://", 1)[1].split("/", 1)[0].split(":")[0].lower()
        assert sorted(p["tags"]) == sorted(
            [
                "context:lit-review",
                "project:proj",
                f"seen:{TODAY.isoformat()}",
                f"domain:{host}",
            ]
        )
        assert p["date"] == TODAY.isoformat()
        assert p["title"] == f"Title of {p['url']}"


@pytest.mark.parametrize("context", [None, ""], ids=["none", "empty"])
def test_a_missing_context_is_the_default_context(db: Path, context) -> None:
    z = FakeZotero()
    _capture(db, z, MESSAGES["one"], context=context)
    assert f"context:{DEFAULT_CONTEXT}" in z.posts[0]["tags"]


# --- one bad URL costs that URL, wherever it sits ----------------------------

FIVE = [f"https://fixturehost.org/five/{i}" for i in range(5)]


@pytest.mark.parametrize("bad", range(len(FIVE)))
@pytest.mark.parametrize("phase", ["new", "recurring"])
def test_a_failing_url_costs_only_itself(db: Path, bad: int, phase: str) -> None:
    message = " ".join(FIVE)
    z = FakeZotero()
    if phase == "recurring":
        _capture(db, z, message)
    z.fail = frozenset({FIVE[bad]})

    result = _capture(db, z, message)

    assert [(e.url, e.code) for e in result.errors] == [(FIVE[bad], "zotero_error")]
    good = len(FIVE) - 1
    assert (result.urls_new if phase == "new" else result.urls_recurring) == good
    assert [e["url_canonical"] for e in retry_queue_entries(db)] == [FIVE[bad]]
    # Positive control on the same index: the URL is captured once Zotero recovers.
    later = T0 + timedelta(seconds=STALE_CLAIM_S + 1)
    healed = _capture(db, FakeZotero(), FIVE[bad], now=later)
    assert healed.errors == []
    assert lookup_url(db, FIVE[bad])["zotero_key"]


@pytest.mark.parametrize("failures", [1, 2, 3, 4])
def test_each_real_failure_is_one_attempt(db: Path, failures: int) -> None:
    """k failed POSTs, each after the previous claim went stale, are k attempts."""
    url = FIVE[0]
    z = FakeZotero(fail=frozenset({url}))
    for k in range(failures):
        _capture(db, z, url, now=T0 + timedelta(seconds=k * (STALE_CLAIM_S + 1)))
    assert len(z.posts) == failures
    assert retry_queue_entries(db)[0]["attempts"] == failures


# --- who may write at all ----------------------------------------------------


@pytest.mark.parametrize(
    ("origin", "prefix"),
    [("assistant", ""), ("assistant", "  \n"), ("user", "")],
)
def test_the_no_capture_marker_is_honoured_only_leading_assistant_output(
    db: Path, origin: str, prefix: str
) -> None:
    from zotero_capture.url_processing import NO_CAPTURE_MARKER

    z = FakeZotero()
    marked = _capture(db, z, f"{prefix}{NO_CAPTURE_MARKER}\n{MESSAGES['one']}", origin=origin)
    if origin == "assistant":
        assert marked.urls_seen == 0 and z.posts == []
    else:
        assert marked.urls_new == 1, "a user cannot silence capture by quoting the marker"
    # Not leading: the marker merely discussed does not suppress the citation.
    other = FakeZotero()
    discussed = _capture(
        db, other, f"The marker {NO_CAPTURE_MARKER} is public. {MESSAGES['many']}", origin=origin
    )
    assert discussed.urls_seen == 60 and len(other.posts) == 60


def test_an_index_bound_to_another_library_refuses_before_any_write(db: Path) -> None:
    z = FakeZotero()
    ok = _capture(db, z, MESSAGES["one"], identity=IDENTITY)
    assert ok.urls_new == 1 and ok.refused is None

    other = dict(IDENTITY, collection_key="COLLECT2")
    z2 = FakeZotero()
    refused = _capture(db, z2, "https://fixturehost.org/b", identity=other)

    assert refused.refused_kind == INDEX_IDENTITY_MISMATCH
    assert refused.refused
    assert z2.posts == [] and refused.urls_seen == 0
    assert lookup_url(db, "https://fixturehost.org/b") is None


# --- claims that cannot be settled stay alone --------------------------------


@pytest.mark.parametrize(
    ("pending_key", "claimed_at"),
    [("", ""), ("ABCDEFGH", ""), ("", "2026-12-15T11:00:00+00:00"), ("ABCDEFGH", "not a time")],
    ids=["legacy", "no-stamp", "no-key", "garbage-stamp"],
)
def test_an_unjudgeable_claim_is_deferred_not_posted(
    db: Path, pending_key: str, claimed_at: str
) -> None:
    url = "https://fixturehost.org/legacy"
    conn = sqlite3.connect(db)
    with conn:
        conn.execute(
            "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen,"
            " pending_key, claimed_at) VALUES (?, '', '2026-12-01', '2026-12-01', ?, ?)",
            (url, pending_key, claimed_at),
        )
    conn.close()
    z = FakeZotero()

    result = _capture(db, z, f"See {url} and {FIVE[0]}")

    assert result.urls_deferred == [url]
    assert [p["url"] for p in z.posts] == [FIVE[0]], "only the unclaimed URL is posted"
    assert result.errors == []


def test_losing_the_reservation_race_defers_to_the_winner(db: Path, monkeypatch) -> None:
    """Between this run's lookup and its reserve, another session claims the URL."""
    url = FIVE[0]
    real_reserve = reserve_url

    def lose(db_path, url_canonical, first_seen, *, pending_key=None, now=None):
        assert real_reserve(db_path, url_canonical, first_seen, pending_key="WINNER22", now=now)
        return real_reserve(db_path, url_canonical, first_seen, pending_key=pending_key, now=now)

    monkeypatch.setattr(capture_mod, "reserve_url", lose)
    z = FakeZotero()

    result = _capture(db, z, url)

    assert z.posts == []
    assert result.urls_deferred == [url]
    assert lookup_url(db, url)["pending_key"] == "WINNER22"


# --- the claim annotation is secondary ---------------------------------------


def test_a_failed_claim_link_does_not_cost_the_capture(db: Path, monkeypatch) -> None:
    def broken(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(capture_mod, "record_claim", broken)
    z = FakeZotero()

    result = _capture(db, z, MESSAGES["one"])

    assert [(e.code, e.message) for e in result.errors] == [("claim_link", "disk I/O error")]
    assert result.claims_recorded == 0
    assert result.urls_new == 1 and len(z.posts) == 1


# --- a POST killed mid-flight with a full queue is at least logged -----------


def test_a_killed_post_with_a_full_queue_is_logged(db: Path, caplog) -> None:
    from zotero_capture.cli import HookTerminated

    for i in range(RETRY_QUEUE_MAX):
        enqueue_retry(
            db,
            url_canonical=f"https://fixturehost.org/q{i}",
            project="p",
            context=None,
            seen_date="2026-12-01",
            error="filler",
            now="2026-12-01T00:00:00+00:00",
        )

    class Killed(FakeZotero):
        def post_webpage_item(self, **kw):
            raise HookTerminated("terminated by signal 15")

    with caplog.at_level(logging.ERROR, logger="zotero_capture.capture"):
        with pytest.raises(HookTerminated):
            _capture(db, Killed(), FIVE[0])

    assert retry_queue_depth(db) == RETRY_QUEUE_MAX
    assert any("retry queue is full" in r.getMessage() for r in caplog.records)
    # The claim stands: the POST went out.
    assert lookup_url(db, FIVE[0])["pending_key"]


# --- the integrity journal ---------------------------------------------------


@pytest.mark.parametrize(
    ("running", "pinned", "kind"),
    [
        (None, None, None),
        ("", "/root/a", None),
        ("/root/a", None, "unverified"),
        ("/root/a", "/root/a", None),
        ("/root/a", "/root/b", "stale"),
    ],
)
def test_incident_kind_table(running, pinned, kind) -> None:
    assert capture_mod._incident_kind(running, pinned) == kind


def test_each_write_from_a_stale_root_is_journalled_before_it_happens(
    db: Path, tmp_path: Path
) -> None:
    from zotero_capture.health_ledger import open_incidents

    ledger = tmp_path / "health.db"
    pins = iter(["/root/new", "/root/new", "/root/old"])
    seen_at_post: list[int] = []

    class Journalled(FakeZotero):
        def post_webpage_item(self, **kw):
            # The intent is already on disk when the request goes out.
            seen_at_post.append(len(open_incidents(ledger)))
            return super().post_webpage_item(**kw)

    urls = FIVE[:3]
    result = _capture(
        db,
        Journalled(),
        " ".join(urls),
        incident_id="cap1",
        running_root="/root/old",
        ledger_path=ledger,
        observe_pin=lambda: next(pins),
    )

    assert result.urls_new == 3
    # Pinned to another root for the first two writes, then to this one: two
    # stale writes, each journalled with its own row before its own POST.
    assert seen_at_post == [1, 2, 2]
    rows = open_incidents(ledger)
    assert sorted(r["url"] for r in rows) == sorted(urls[:2])
    assert {r["kind"] for r in rows} == {"stale"}


def test_a_stale_claim_whose_item_exists_is_completed_not_reposted(db: Path) -> None:
    url = FIVE[0]
    z = FakeZotero()
    assert reserve_url(db, url, TODAY, pending_key="ABCDEFGH", now=T0)
    z.items["ABCDEFGH"] = url  # the cut-off POST had committed

    young = _capture(db, z, url, now=T0 + timedelta(seconds=STALE_CLAIM_S - 1))
    assert young.urls_deferred == [url] and z.posts == []

    old = _capture(db, z, url, now=T0 + timedelta(seconds=STALE_CLAIM_S + 1))
    assert z.posts == []
    assert old.urls_recurring == 1 and old.urls_deferred == []
    assert lookup_url(db, url)["zotero_key"] == "ABCDEFGH"
    assert z.tagged and z.tagged[-1][0] == "ABCDEFGH"

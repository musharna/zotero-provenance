"""Boundary-value audit: zero, one, the cap and one past it, empty and enormous
inputs, NaN, infinity and negative numbers, at the public entry points.

Test-only. Every Zotero API call goes through `httpx.MockTransport` or a stub
object, every page fetch through an injected hasher or a mock transport, and
every database, log and state directory lives under `tmp_path`. Nothing here
reaches the network or a real library.

Two kinds of test live here:

* Pins, which pass today. Each one sits ON an edge (the cap, and one past it),
  so an off-by-one in either direction fails it, and each was seen failing
  against a copy of the source with that comparison flipped.
* Reproductions of real bugs, marked `xfail(strict=True, raises=KnownDefect)`.
  Each states the bug in its reason, runs its positive control BEFORE the
  failing assertion (so the control is exercised on the broken code too), and
  wraps only the statement that reproduces the bug in `known_defect()`, so a
  positive control that breaks fails the run instead of reading as the bug.
  When a bug is fixed its test XPASSes, strict mode turns that red, and the
  marker comes off. The tests below with no marker were xfails when this file
  was written (each seen failing for its reason) and lost the marker when
  master or the PR merged beside it fixed the bug.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import linkify_it.main
import pytest

from conftest import KnownDefect, known_defect
from zotero_capture import health_cli, url_processing
from zotero_capture.backfill import backfill
from zotero_capture.claims import (
    CLAIM_MAX_CHARS,
    claim_for,
    record_claim,
    search_claims,
)
from zotero_capture.delta import bucket_items
from zotero_capture.doi_gate import doi_of
from zotero_capture.drain import drain
from zotero_capture.health import evaluate
from zotero_capture.health_ledger import open_incident, open_incidents
from zotero_capture.prune import prune
from zotero_capture.snapshot import (
    MIN_STABLE_COVERAGE,
    SKETCH_SIZE,
    PageRead,
    UnitRead,
    hash_page,
    sketch_of,
    snapshot,
    stable_digest,
    stable_similarity,
)
from zotero_capture.sqlite_cache import (
    RETRY_MAX_ATTEMPTS,
    enqueue_retry,
    init_db,
    insert_url,
    retry_queue_entries,
)
from zotero_capture.staleness import CURRENT, MISMATCH, UNKNOWN, classify
from zotero_capture.url_processing import (
    MIN_RESOURCE_TEXT_CHARS,
    canonicalize,
    document_is_a_gate,
    extract_urls,
    is_excluded,
    is_storable_url,
)
from zotero_capture.zotero_client import ZoteroClient, ZoteroError

NOW = "2026-12-01T12:00:00+00:00"


def _sketch(values) -> str:
    """A stored sketch holding exactly these 64-bit values, the way sketch_of writes it."""
    return ",".join(f"{v:016x}" for v in sorted(values))


def _digest(i: int) -> str:
    return hashlib.sha256(i.to_bytes(4, "big")).hexdigest()


def _refused(call, *exc_types):
    """(True, exc) if `call` raised one of `exc_types`, else (False, its return value).

    Lets a test name the refusal it expects without `pytest.raises`, so the
    failure message on the broken code can say what was returned instead.
    """
    try:
        return False, call()
    except exc_types as e:
        return True, e


# --- snapshot.stable_similarity: the exact/estimated switch at SKETCH_SIZE ----


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="stable_similarity sizes the bottom-k window by the SMALLER sketch, so a "
    "128-value sketch against a 10-value subset of it scores 1.0 instead of 10/128",
)
def test_similarity_does_not_jump_when_the_stored_sketch_reaches_sketch_size():
    """One more chunk in the stored document must not turn 0.08 into 1.0.

    Below SKETCH_SIZE both sketches are the whole sets and the answer is the
    real Jaccard. At SKETCH_SIZE the code switches to a bottom-k estimate but
    takes k from the smaller sketch: k = 10, the window is the 10 smallest of
    the union, all of which are in both, so 1.0 -- `stable_unchanged` for a
    document that kept 10 of its 128+ chunks. The bottom-128 of the union is
    the 128 stored values, 10 of them shared: 10/128, whether or not the stored
    sketch was truncated.
    """
    fresh = _sketch(range(10))
    # Positive control: 127 stored values, exact Jaccard, the true answer.
    assert stable_similarity(_sketch(range(SKETCH_SIZE - 1)), fresh) == pytest.approx(
        10 / (SKETCH_SIZE - 1)
    )
    # The edge: one more stored value.
    with known_defect():
        assert stable_similarity(_sketch(range(SKETCH_SIZE)), fresh) == pytest.approx(
            10 / SKETCH_SIZE
        )


def test_sketch_of_keeps_exactly_sketch_size_smallest_values():
    """Pin: the sketch is the SKETCH_SIZE smallest distinct values, no more, no fewer."""
    digests = [_digest(i) for i in range(SKETCH_SIZE + 1)]
    values = sorted(int(d[:16], 16) for d in digests)
    at_cap = sketch_of(digests[:SKETCH_SIZE])
    assert len(at_cap.split(",")) == SKETCH_SIZE
    past_cap = sketch_of(digests + digests)  # duplicates collapse
    assert past_cap == _sketch(values[:SKETCH_SIZE])
    assert sketch_of([]) == ""


def test_stable_digest_accepts_exactly_min_coverage_and_refuses_just_below():
    """Pin: agreed bytes / total bytes >= MIN_STABLE_COVERAGE, inclusive."""
    assert MIN_STABLE_COVERAGE == 0.90

    def read(units):
        return PageRead(
            digest="",
            final_url="https://site.org/a",
            covers_bytes=0,
            complete=True,
            units=tuple(units),
        )

    agreed = [UnitRead(_digest(i), 10) for i in range(9)]
    # 90 of 100 bytes agree: exactly the floor, accepted.
    at = stable_digest(
        read(agreed + [UnitRead(_digest(100), 10)]), read(agreed + [UnitRead(_digest(200), 10)])
    )
    assert at is not None and at.covers_bytes == 90
    # 90 of 101 bytes agree: 0.891, refused.
    below = stable_digest(
        read(agreed + [UnitRead(_digest(100), 11)]), read(agreed + [UnitRead(_digest(200), 11)])
    )
    assert below is None


# --- snapshot.hash_page: the byte cap ------------------------------------------


def _body_client(body: bytes, *, chunk: int | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if chunk is None:
            return httpx.Response(200, content=body, headers={"content-type": "text/plain"})
        parts = [body[i : i + chunk] for i in range(0, len(body), chunk)]
        return httpx.Response(200, content=iter(parts), headers={"content-type": "text/plain"})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_hash_page_cap_is_inclusive_and_independent_of_chunking():
    """Pin: a document of exactly max_bytes is complete; one byte more is a prefix."""
    body = b"0123456789"
    with _body_client(body) as one, _body_client(body, chunk=3) as split:
        exact = hash_page("https://site.org/a", client=one, max_bytes=10)
        assert (exact.covers_bytes, exact.complete) == (10, True)
        assert exact.digest == hashlib.sha256(body).hexdigest()
        short = hash_page("https://site.org/a", client=one, max_bytes=9)
        assert (short.covers_bytes, short.complete) == (9, False)
        assert short.digest == hashlib.sha256(body[:9]).hexdigest()
        assert hash_page("https://site.org/a", client=split, max_bytes=9).digest == short.digest
        zero = hash_page("https://site.org/a", client=one, max_bytes=0)
        assert (zero.covers_bytes, zero.complete) == (0, False)
        assert zero.digest == hashlib.sha256(b"").hexdigest()


def test_hash_page_refuses_a_negative_cap():
    """`snapshot_pages.py --max-bytes -1` reaches this unvalidated.

    The slice `chunk[: max_bytes - read]` with a negative bound counts from the
    END of whichever transport chunk crossed the cap, so the digest depends on
    chunking -- the exact property the docstring forbids -- and covers_bytes
    -1 is the value verify reads as "a legacy row of unknown length".
    """
    body = b"0123456789"
    with _body_client(body) as client:
        # Positive control: the smallest legal cap.
        assert hash_page("https://site.org/a", client=client, max_bytes=0).covers_bytes == 0
        refused, got = _refused(
            lambda: hash_page("https://site.org/a", client=client, max_bytes=-1), ValueError
        )
    assert refused, (
        f"max_bytes=-1 was accepted: covers_bytes={got.covers_bytes}, "
        f"digest of {'body[:9]' if got.digest == hashlib.sha256(body[:9]).hexdigest() else '?'}"
    )


# --- snapshot(): host pacing at sleep_s = 0, negative and NaN ------------------


def _two_rows_one_host(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = tmp_path / "index.db"
    init_db(db)
    insert_url(db, "https://host.org/a", "AAAAAAAA", date(2026, 1, 1))
    insert_url(db, "https://host.org/b", "BBBBBBBB", date(2026, 1, 2))
    return db


class _NoStamp:
    """A Zotero stand-in that refuses every hash stamp; snapshot then writes no hash."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def record_content_hash(self, key, digest, *, expect_url=None) -> bool:
        self.calls.append(key)
        return False


def _snapshot_after_a_429(db: Path, sleep_s: float):
    """Run snapshot over two rows on one host; the first answers 429.

    Returns (sleeps requested, urls fetched). The clock never moves, so any
    interval the pacer owes is requested in full.
    """
    sleeps: list[float] = []
    fetched: list[str] = []

    def hasher(url: str, max_bytes: int) -> PageRead:
        fetched.append(url)
        if len(fetched) == 1:
            request = httpx.Request("GET", url)
            raise httpx.HTTPStatusError(
                "429", request=request, response=httpx.Response(429, request=request)
            )
        return PageRead(digest="0" * 64, final_url=url, covers_bytes=1, complete=True)

    snapshot(
        db,
        zotero=_NoStamp(),
        hasher=hasher,
        clock=lambda: NOW,
        sleep_s=sleep_s,
        sleeper=sleeps.append,
        monotonic=lambda: 100.0,
    )
    return sleeps, fetched


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="_HostPacer.wait returns before stamping the host when the interval is 0, so "
    "with sleep_s=0 the request right after a 429 goes out with no delay",
)
def test_a_429_delays_the_next_request_when_the_base_interval_is_zero(tmp_path):
    """sleep_s=0 is snapshot()'s default. `penalise` has a 1.0 s floor for exactly
    this case, but `wait` returned early for the 429'd request without stamping
    it, so the next request finds no previous timestamp and does not wait. The
    comment above the stamp says it is "stamped unconditionally"; it is not.
    """
    # Positive control: a non-zero base interval, so the 429'd request is
    # stamped. 2.0 base + 2.0 penalty, all of it owed by a clock that stands still.
    sleeps, fetched = _snapshot_after_a_429(_two_rows_one_host(tmp_path / "control"), 2.0)
    assert fetched == ["https://host.org/a", "https://host.org/b"]
    assert sleeps == [4.0]
    # The edge: base interval zero. The penalty floor is 1.0 s.
    sleeps, fetched = _snapshot_after_a_429(_two_rows_one_host(tmp_path / "zero"), 0.0)
    assert fetched == ["https://host.org/a", "https://host.org/b"]
    with known_defect():
        assert sleeps == [1.0], f"after a 429 the next request waited {sleeps}"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="a negative or NaN sleep_s disables 429 backoff: penalise floors the penalty "
    "at sleep_s itself, so max(0, -1) and max(0, nan) both leave it at 0",
)
@pytest.mark.parametrize("sleep_s", [-1.0, math.nan], ids=["negative", "nan"])
def test_a_429_is_never_ignored_whatever_the_base_interval(tmp_path, sleep_s):
    """`snapshot_pages.py --sleep -1` and `--sleep nan` both parse. Either the
    value is refused before any fetch, or the host's 429 still slows the next
    request; what must not happen is a host saying "slow down" and nothing
    slowing."""
    sleeps, fetched = _snapshot_after_a_429(_two_rows_one_host(tmp_path / "control"), 2.0)
    assert sleeps == [4.0]  # positive control, as above
    refused, outcome = _refused(
        lambda: _snapshot_after_a_429(_two_rows_one_host(tmp_path / "edge"), sleep_s), ValueError
    )
    if refused:
        return
    sleeps, fetched = outcome
    assert fetched == ["https://host.org/a", "https://host.org/b"]
    with known_defect():
        assert sum(sleeps) > 0, f"sleep_s={sleep_s}: a 429 was followed by sleeps={sleeps}"


# --- prune / backfill: a sleep that cannot be slept, after the first write -----


class _Collection:
    """Two items, both selected by the pass under test; records each write."""

    def __init__(self, items):
        self._items = items
        self.writes: list[str] = []

    def iter_collection_items(self):
        yield from self._items

    def trash_item(self, key, *, expect_url=None) -> bool:
        self.writes.append(key)
        return True

    def add_tags(self, key, new_tags, *, title_resolver=None) -> bool:
        self.writes.append(key)
        return True


def _prune(zotero, sleep_s):
    return prune(zotero, sleep_s=sleep_s).trashed


def _backfill(zotero, sleep_s):
    return backfill(zotero, lambda url: "A real title", sleep_s=sleep_s).fixed


_EXCLUDED = [
    {"key": "K1", "data": {"url": "http://localhost/a"}},
    {"key": "K2", "data": {"url": "http://localhost/b"}},
]
_UNRESOLVED = [
    {"key": "K1", "data": {"url": "https://site.org/a", "title": "https://site.org/a"}},
    {"key": "K2", "data": {"url": "https://site.org/b", "title": "https://site.org/b"}},
]


@pytest.mark.parametrize("sleep_s", [-0.4, math.nan], ids=["negative", "nan"])
@pytest.mark.parametrize(
    "run, items", [(_prune, _EXCLUDED), (_backfill, _UNRESOLVED)], ids=["prune", "backfill"]
)
def test_an_unusable_sleep_is_refused_before_the_first_write(run, items, sleep_s):
    """`backfill_titles.py --sleep -1` (and `--prune`) reach these unvalidated.
    Refusing up front is fine; trashing one item and then dying is not."""
    control = _Collection(items)
    assert run(control, 0) == 2 and control.writes == ["K1", "K2"]  # positive control
    zotero = _Collection(items)
    refused, outcome = _refused(lambda: run(zotero, sleep_s), ValueError)
    if refused:
        assert zotero.writes == [], f"refused only after writing {zotero.writes}"
    else:
        assert outcome == 2 and zotero.writes == ["K1", "K2"]


# --- zotero_client: page size and attempt count at zero -----------------------


class _Runaway(Exception):
    """Raised by the mock server to stop a loop that would never end on its own."""


ITEMS = [{"key": f"KEY{i}", "data": {"url": f"https://site.org/{i}"}} for i in range(3)]


def _paging_client(requests: list[httpx.Request], *, budget: int = 10) -> ZoteroClient:
    """A collection of three items that honours `start` and `limit` like Zotero."""

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) > budget:
            raise _Runaway(f"{len(requests)} requests; last {request.url}")
        if request.method == "PATCH":
            return httpx.Response(204)
        if "/collections/" not in request.url.path and "/items/" in request.url.path:
            return httpx.Response(
                200,
                json={"key": "KEY0", "version": 1, "data": {"url": "https://site.org/0"}},
                headers={"Last-Modified-Version": "1"},
            )
        start = int(request.url.params["start"])
        limit = int(request.url.params["limit"])
        return httpx.Response(200, json=ITEMS[max(start, 0) : max(start, 0) + max(limit, 0)])

    return ZoteroClient(
        api_key="k",
        library_id="1",
        library_type="user",
        web_sources_collection_key="COLL",
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.parametrize("limit", [0, -1])
@pytest.mark.parametrize("method", ["iter_collection_items", "query_by_tag"])
def test_paging_terminates_for_a_page_size_of_zero_or_less(method, limit):
    def fetch(client, **kw):
        if method == "query_by_tag":
            return client.query_by_tag("seen:2026-01-01", **kw)
        return list(client.iter_collection_items(**kw))

    requests: list[httpx.Request] = []
    # Positive control: a page size of 2 over 3 items is two pages, no repeats.
    assert fetch(_paging_client(requests), limit=2) == ITEMS
    assert len(requests) == 2
    requests.clear()
    try:
        got = fetch(_paging_client(requests), limit=limit)
    except ValueError:
        got = None  # refusing the page size is an answer too
    except _Runaway as e:
        raise AssertionError(f"limit={limit} never stopped paging: {e}") from None
    assert got is None or got == ITEMS


def test_iter_collection_items_with_zero_attempts_raises_a_named_error():
    requests: list[httpx.Request] = []
    assert list(_paging_client(requests).iter_collection_items(attempts=1)) == ITEMS
    with pytest.raises((ValueError, ZoteroError)):
        list(_paging_client([]).iter_collection_items(attempts=0))


def test_add_tags_with_zero_attempts_raises_a_named_error():
    requests: list[httpx.Request] = []
    # Positive control: one attempt is a GET and a PATCH, and reports a write.
    assert _paging_client(requests).add_tags("KEY0", ["seen:2026-01-01"], attempts=1) is True
    assert [r.method for r in requests] == ["GET", "PATCH"]
    refused, got = _refused(
        lambda: _paging_client([]).add_tags("KEY0", ["seen:2026-01-01"], attempts=0),
        ValueError,
        ZoteroError,
    )
    assert refused, f"attempts=0 returned {got!r}"


# --- negative LIMIT in the two SQL builders that bypass _limit_clause ----------


def test_retry_queue_limit_zero_is_empty_and_negative_is_refused(tmp_path):
    """Pin: the shared _limit_clause, the behaviour the two below should match."""
    db = tmp_path / "index.db"
    init_db(db)
    for i in range(3):
        enqueue_retry(
            db,
            url_canonical=f"https://site.org/{i}",
            project="p",
            context=None,
            seen_date="2026-01-01",
            error="e",
            now=f"2026-01-0{i + 1}",
        )
    assert [e["url_canonical"] for e in retry_queue_entries(db, limit=1)] == ["https://site.org/0"]
    assert retry_queue_entries(db, limit=0) == []
    with pytest.raises(ValueError, match="limit must be >= 0"):
        retry_queue_entries(db, limit=-1)


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="health_ledger.open_incidents interpolates LIMIT itself, so limit=-1 is "
    "SQLite's 'no limit' and returns every incident instead of being refused",
)
def test_open_incidents_refuses_a_negative_limit(tmp_path):
    ledger = tmp_path / "health.db"
    for i in range(3):
        open_incident(
            ledger,
            incident_id=f"inc{i}",
            url=None,
            root="/r",
            pinned_root=None,
            kind="stale",
            ts=f"2026-01-0{i + 1}",
        )
    assert [r["incident_id"] for r in open_incidents(ledger, limit=1)] == ["inc0"]
    assert open_incidents(ledger, limit=0) == []
    refused, got = _refused(lambda: open_incidents(ledger, limit=-1), ValueError)
    with known_defect():
        assert refused, f"limit=-1 returned {len(got)} incidents"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="claims.search_claims binds LIMIT as a parameter with no check, so limit=-1 "
    "returns every match (show_claims.py --limit -1) instead of being refused",
)
def test_search_claims_refuses_a_negative_limit(tmp_path):
    db = tmp_path / "index.db"
    init_db(db)
    for i in range(3):
        assert record_claim(
            db,
            url_canonical=f"https://site.org/{i}",
            claim=f"claim {i}",
            project="p",
            context="c",
            origin="assistant",
            now=f"2026-01-0{i + 1}",
        )
    assert [r["claim"] for r in search_claims(db, "claim", limit=1)] == ["claim 2"]
    assert search_claims(db, "claim", limit=0) == []
    refused, got = _refused(lambda: search_claims(db, "claim", limit=-1), ValueError)
    with known_defect():
        assert refused, f"limit=-1 returned {len(got)} claims"


# --- drain: the attempt cap -----------------------------------------------------


def test_drain_replays_below_the_attempt_cap_and_abandons_at_it(tmp_path):
    """Pin: attempts == RETRY_MAX_ATTEMPTS - 1 is replayed, == RETRY_MAX_ATTEMPTS is not."""
    db = tmp_path / "index.db"
    init_db(db)
    for url, attempts in (
        ("https://site.org/under", RETRY_MAX_ATTEMPTS - 1),
        ("https://site.org/at", RETRY_MAX_ATTEMPTS),
    ):
        for _ in range(attempts):
            enqueue_retry(
                db,
                url_canonical=url,
                project="p",
                context=None,
                seen_date="2026-01-01",
                error="boom",
                now=NOW,
            )
    replayed: list[str] = []

    class Clean:
        errors: list = []
        urls_deferred: list = []

    def replay(entry):
        # A clean capture leaves the item indexed; drain() reads the index,
        # not the outcome, to call an entry recovered.
        replayed.append(entry["url_canonical"])
        insert_url(db, entry["url_canonical"], "KEYUNDER", date(2026, 1, 1))
        return Clean()

    result = drain(db, replay=replay)
    assert replayed == ["https://site.org/under"]
    assert result.recovered_urls == ["https://site.org/under"]
    assert result.abandoned_urls == ["https://site.org/at"]
    assert retry_queue_entries(db) == []


# --- health: the window, from the environment and in the report ---------------


def _health_env(monkeypatch, tmp_path: Path, window: str) -> Path:
    for name in [n for n in os.environ if n.startswith("ZOTERO_")]:
        monkeypatch.delenv(name)
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(state))
    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", window)
    recent = datetime.now(timezone.utc) - timedelta(minutes=5)
    (state / "capture.log").write_text(
        json.dumps({"ts": recent.isoformat(), "event": "stale-root-refused"}) + "\n"
    )
    return state


@pytest.mark.parametrize("window", ["nan", "inf", "1e300"])
def test_health_check_survives_a_non_finite_window(monkeypatch, tmp_path, capsys, window):
    # Positive control: an unparseable value falls back to the 24 h default.
    _health_env(monkeypatch, tmp_path / "control", "not-a-number")
    assert health_cli.main([]) == 0
    assert "1 refusal(s) recorded in the last 24 hours" in capsys.readouterr().out
    _health_env(monkeypatch, tmp_path / "edge", window)
    assert health_cli.main([]) == 0


def test_a_sub_hour_window_is_not_reported_as_zero_hours():
    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    line = json.dumps(
        {"ts": (now - timedelta(minutes=5)).isoformat(), "event": "stale-root-refused"}
    )
    one_day = evaluate([line + "\n"], pinned_root=None, now=now, window=timedelta(hours=24))
    assert len(one_day) == 1 and "1 refusal(s) recorded in the last 24 hours" in one_day[0]
    half = evaluate([line + "\n"], pinned_root=None, now=now, window=timedelta(minutes=30))
    assert len(half) == 1 and half[0].startswith("1 refusal(s) recorded in the last ")
    assert "in the last 0 hours" not in half[0], half[0]


# --- url_processing: ports, trailing dots, DOI digit counts -------------------


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="canonicalize tests `if parts.port:`, so port 0 is falsy and dropped: "
    "https://site.org:0/page is stored as https://site.org/page, a different address",
)
def test_canonicalize_keeps_port_zero():
    """extract_urls and is_storable_url accept ":0" (it parses, 0-65535), so a
    cited ":0" URL reaches canonicalize -- which rewrites it to the default port,
    an address that resolves, dedups against a real row, and was never cited."""
    assert canonicalize("https://Site.org:8443/page/") == "https://site.org:8443/page"
    assert extract_urls("see https://site.org:0/page now") == ["https://site.org:0/page"]
    with known_defect():
        assert canonicalize("https://site.org:0/page") == "https://site.org:0/page"


def test_port_bounds_are_storable_up_to_65535():
    """Pin: the last legal port is kept, one past it is refused, not raised."""
    assert is_storable_url("https://site.org:65535/x") is True
    assert canonicalize("https://site.org:65535/x") == "https://site.org:65535/x"
    assert is_storable_url("https://site.org:65536/x") is False
    assert canonicalize("https://site.org:65536/x") == "https://site.org:65536/x"


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost./admin",
        "http://127.0.0.1./admin",
        "https://example.com./page",
        "https://fixture.test./page",
        "https://box.tailnet.ts.net./page",
        "https://fonts.googleapis.com./css2",
    ],
)
def test_a_trailing_root_dot_does_not_defeat_exclusion(url):
    """A fully qualified name with its root dot names the same host; resolvers
    and HTTP clients treat them alike. canonicalize keeps the dot, so capture
    asks is_excluded about exactly this string."""
    bare = url.replace("./", "/", 1)
    assert bare != url
    assert is_excluded(bare) is True  # positive control: the dotless spelling
    assert canonicalize(url) == url
    assert is_excluded(url) is True


@pytest.mark.parametrize(
    "path, excluded",
    [
        ("10.123/abc", True),  # three registrant digits: not a DOI
        ("10.1234/abc", False),  # four: the minimum
        ("10.123456789/abc", False),  # nine: the maximum
        ("10.1234567890/abc", True),  # ten: not a DOI
        ("10.1234/", True),  # empty suffix
    ],
)
def test_doi_registrant_digit_bounds(path, excluded):
    """Pin: a doi.org path is a DOI only with 4-9 registrant digits and a suffix."""
    assert is_excluded("https://site.org/" + path) is False  # positive control: not doi.org
    assert is_excluded("https://doi.org/" + path) is excluded


def test_doi_of_matches_preprint_hosts_on_a_label_boundary():
    # Positive controls: the real hosts. The `v1` is the preprint's version,
    # not part of its DOI, so it is not sent.
    path = "/content/10.1101/2020.01.01.123456v1"
    assert doi_of("https://www.biorxiv.org" + path) == "10.1101/2020.01.01.123456"
    assert doi_of("https://biorxiv.org" + path) == "10.1101/2020.01.01.123456"
    assert doi_of("https://medrxiv.org" + path) == "10.1101/2020.01.01.123456"
    assert doi_of("https://notbiorxiv.org" + path) is None


# --- empty and very long input --------------------------------------------------


def test_extraction_of_empty_and_very_long_input():
    """Pin: empty text cites nothing; a long URL comes back whole, and one longer
    than the installed linkify will match comes back whole or not at all.

    linkify-it-py 2.2.2 stops a match 10,000 characters after the scheme
    (`linkify_it.main.MAX_LENGTH`); 2.2.0, the locked version, has no cap. CI's
    `pip install -e .[dev]` resolves the newer one, where this pin found the
    100 KB URL stored as its first 10,006 characters."""
    assert extract_urls("") == []
    assert extract_urls(" \n\t") == []
    assert canonicalize("") == ""
    assert is_storable_url("") is False
    assert is_excluded("") is True
    # Positive control: under any cap, a 9 KB URL is cited whole.
    under = "https://site.org/" + "a" * 9_000
    assert extract_urls(f"See {under} here.") == [under]
    long_url = "https://site.org/" + "a" * 100_000
    whole_or_nothing = [] if getattr(linkify_it.main, "MAX_LENGTH", None) else [long_url]
    assert extract_urls(f"See {long_url} here.") == whole_or_nothing
    assert extract_urls("word " * 200_000 + long_url) == whole_or_nothing


class _CappedLinkify:
    """The installed linkify, with linkify-it-py 2.2.2's match cap imposed.

    2.2.2 bounds each scheme match to `cap` characters after the colon, so on
    the locked 2.2.0 this is the only way to put the cap in front of
    `bare_urls`. The real cap is exercised by CI's unlocked install."""

    def __init__(self, real, cap: int) -> None:
        self._real, self._cap = real, cap

    def match(self, text: str):
        found = self._real.match(text) or []
        for m in found:
            m.last_index = min(m.last_index, text.index(":", m.index) + 1 + self._cap)
        return found


def test_a_url_cut_by_linkifys_cap_is_not_stored_as_its_prefix(monkeypatch):
    """A prefix of an address is not the address: `.../aaaa` cut at the cap
    resolves somewhere nobody cited, the harm the module's `{` and `(` rules
    already refuse. Where the match ran into the cap, its extent is unknown."""
    cap = 40
    monkeypatch.setattr(url_processing, "_LINKIFY", _CappedLinkify(url_processing._LINKIFY, cap))
    monkeypatch.setattr(url_processing, "_LINKIFY_CAP", cap, raising=False)
    short = "https://site.org/" + "b" * 10  # ends well inside the window
    exact = "https://site.org/" + "c" * (cap - len("//site.org/"))  # fills it, then a space
    long = "https://site.org/" + "a" * 200
    # Positive controls: URLs linkify saw to their end are cited whole, the one
    # that ends exactly at the cap included, and so is a long URL at the very
    # end of the text, which linkify's window reaches.
    assert extract_urls(f"See {short} and {exact} now.") == [short, exact]
    assert extract_urls(f"See {short}") == [short]
    assert extract_urls(exact) == [exact]
    # The edge: the run of URL text goes on past the window.
    assert extract_urls(f"See {long} here, and {short}.") == [short]


def test_claim_length_cap_is_inclusive():
    """Pin: a sentence of exactly CLAIM_MAX_CHARS is kept whole; one more is cut
    at a word boundary and marked, never silently shortened."""
    url = "https://site.org/x"
    head = f"Cited {url} because "
    exact = head + "y" * (CLAIM_MAX_CHARS - len(head))
    assert len(exact) == CLAIM_MAX_CHARS
    assert claim_for(exact, url) == exact
    over = exact + "z"
    assert claim_for(over, url) == f"Cited {url} because […]"
    assert claim_for(url, url) == ""  # a URL alone on its line is not a claim


def test_document_gate_threshold_is_exclusive():
    """Pin: fewer than MIN_RESOURCE_TEXT_CHARS of prose is a gate; exactly that many is not."""
    script = b"<script>" + b"x" * 5000 + b"</script>"

    def page(n: int) -> bytes:
        return b"<html><body>" + script + b"<p>" + b"a" * n + b"</p></body></html>"

    assert document_is_a_gate(page(MIN_RESOURCE_TEXT_CHARS - 1)) is True
    assert document_is_a_gate(page(MIN_RESOURCE_TEXT_CHARS)) is False
    assert document_is_a_gate(b"") is True


# --- delta: how many prior runs make a source recurring ------------------------


def test_bucket_boundaries_on_prior_run_count():
    """Pin: 0 prior runs is new, 1 is persisting, 2 is recurring; none today is dropped."""
    today = date(2026, 12, 1)

    def item(*days, triaged=False):
        tags = [{"tag": f"seen:{d.isoformat()}"} for d in days]
        if triaged:
            tags.append({"tag": "triaged"})
        return {"data": {"url": f"https://site.org/{len(days)}{triaged}", "tags": tags}}

    d1, d2 = date(2026, 11, 1), date(2026, 11, 15)
    new, persisting = item(today), item(d1, today)
    recurring, triaged = item(d1, d2, today), item(d1, d2, today, triaged=True)
    dropped, future = item(d1), item(date(2027, 1, 1))
    buckets = bucket_items(
        [new, persisting, recurring, triaged, dropped, future], run_started=today
    )
    assert buckets == {
        "new": [new],
        "persisting": [persisting],
        "recurring_untriaged": [recurring],
        "recurring_triaged": [triaged],
        "dropped": [dropped],
    }
    assert bucket_items([], run_started=today) == {k: [] for k in buckets}


# --- staleness: version strings at their edges ---------------------------------


def test_version_comparison_at_its_edges():
    """Pin: equal values are CURRENT however long or zero-padded; empty is UNKNOWN."""
    huge = "1." + "9" * 5000  # past CPython's int() digit limit
    assert classify(huge, huge) == CURRENT
    assert classify(huge, huge + "8") == MISMATCH
    assert classify("1.02.0", "1.2.0") == CURRENT
    assert classify("0", "0.0") == MISMATCH
    assert classify("", "") == UNKNOWN
    assert classify("1.", "1.") == UNKNOWN

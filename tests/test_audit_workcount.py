"""Work-count guards for the hot paths: how many requests, fetches, connections,
parses and bytes each operation costs, asserted as exact numbers.

Never wall-clock time. A timing budget cannot tell a slow CI host from a broken
loop; a count can. Every Zotero and page request here goes to an in-process
`httpx.MockTransport` (or a counting stand-in), and every DNS answer comes from a
fake resolver, so nothing reaches the network or a real library.

Each test carries its own positive control: the cheap path is shown to do the
work it exists to do, not merely to do little.

Tests marked `xfail(strict=True, raises=KnownDefect)` reproduce a defect that is
present today. Only the statement that shows the defect runs inside
`known_defect()`, so a failing positive control is a real failure, not an XFAIL.
When the defect is fixed the test XPASSes, strict mode turns that into a
failure, and the marker must come off.
"""

from __future__ import annotations

import ipaddress
import json
import os
import random
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from conftest import KnownDefect, known_defect

import zotero_capture.capture as capture_mod
import zotero_capture.claims as claims_mod
import zotero_capture.cli as cli
import zotero_capture.sqlite_cache as sqlite_mod
import zotero_capture.title_fetcher as tf
import zotero_capture.url_processing as up
from zotero_capture import backfill as backfill_mod
from zotero_capture import snapshot as snap
from zotero_capture.backfill import backfill
from zotero_capture.capture import MAX_REENRICH_PER_RUN, STALE_CLAIM_S, capture_message
from zotero_capture.drain import drain
from zotero_capture.prune import prune
from zotero_capture.sqlite_cache import (
    RETRY_MAX_ATTEMPTS,
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    reserve_url,
    retry_queue_entries,
    set_content_hash,
)
from zotero_capture.zotero_client import UNRESOLVED_TITLE_TAG, ZoteroClient, ZoteroError

PUBLIC_IP = ipaddress.ip_address("93.184.216.34")
TODAY = date(2026, 6, 1)
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def _resolve(_host: str):
    return [PUBLIC_IP]


# --- an in-memory Zotero ---------------------------------------------------------


class FakeZotero:
    """Just enough of the Zotero web API to drive the real ZoteroClient.

    Every request is recorded as (method, kind) so a test can count what one
    operation cost. `patch_statuses` is consumed one per PATCH before the item
    is actually written, which is how a concurrent writer (412) is simulated.
    """

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.patch_bodies: list[dict] = []
        self.patch_statuses: list[int] = []
        self.collection: list[dict] = []
        self.collection_faults: dict[int, int] = {}

    def add_item(self, key: str, url: str, *, title: str | None = None, tags=()) -> None:
        self.items[key] = {
            "url": url,
            "title": url if title is None else title,
            "tags": [{"tag": t} for t in tags],
            "deleted": 0,
            "version": 1,
        }

    def count(self, method: str, kind: str | None = None) -> int:
        return sum(1 for m, k in self.calls if m == method and (kind is None or k == kind))

    def client(self) -> ZoteroClient:
        return ZoteroClient(
            api_key="k",
            library_id="1",
            web_sources_collection_key="COLL",
            transport=httpx.MockTransport(self.handle),
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/collections/" in path:
            self.calls.append((request.method, "collection"))
            start = int(request.url.params["start"])
            if self.collection_faults.get(start, 0) > 0:
                self.collection_faults[start] -= 1
                raise httpx.ConnectTimeout("simulated", request=request)
            limit = int(request.url.params["limit"])
            return httpx.Response(200, json=self.collection[start : start + limit])
        if path.endswith("/items") and request.method == "POST":
            self.calls.append(("POST", "items"))
            (entry,) = json.loads(request.content)
            self.add_item(
                entry["key"],
                entry["url"],
                title=entry["title"],
                tags=[t["tag"] for t in entry["tags"]],
            )
            return httpx.Response(
                200, json={"successful": {"0": {"key": entry["key"]}}, "failed": {}}
            )
        key = path.rsplit("/", 1)[1]
        self.calls.append((request.method, "item"))
        item = self.items.get(key)
        if item is None:
            return httpx.Response(404)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"key": key, "version": item["version"], "data": item},
                headers={"Last-Modified-Version": str(item["version"])},
            )
        if request.method == "PATCH":
            body = json.loads(request.content)
            self.patch_bodies.append(body)
            if self.patch_statuses:
                return httpx.Response(self.patch_statuses.pop(0))
            item.update(body)
            item["version"] += 1
            return httpx.Response(204)
        raise AssertionError(f"unexpected {request.method} {path}")


class CountingFetcher:
    def __init__(self, title: str | None = "A Real Title") -> None:
        self.calls: list[str] = []
        self._title = title

    def __call__(self, url: str) -> str:
        self.calls.append(url)
        return url if self._title is None else self._title


def _capture(message: str, db: Path, zotero, fetcher, **kw):
    return capture_message(
        message=message,
        project_slug="proj",
        context=None,
        today=kw.pop("today", TODAY),
        db_path=db,
        zotero=zotero,
        title_fetcher=fetcher,
        now=kw.pop("now", NOW),
        **kw,
    )


# --- capture: one message, one bill ----------------------------------------------


def test_a_new_url_costs_one_title_fetch_and_one_post_however_often_it_is_cited(tmp_db):
    """Spellings of one source collapse BEFORE any network work is spent.

    Six mentions, three sources: a fetch or a POST per mention would be a
    duplicate item per mention, so the count here is also the dedup contract.
    """
    server, fetcher = FakeZotero(), CountingFetcher()
    message = (
        "First https://fixturehost.org/a is cited. Again https://fixturehost.org/a and "
        "https://FIXTUREHOST.org/a#section and https://fixturehost.org/a/ here. "
        "Then https://fixturehost.org/b and https://otherhost.org/c are cited."
    )
    with server.client() as z:
        result = _capture(message, tmp_db, z, fetcher)

    # Positive control: all three sources really were created and indexed.
    assert result.urls_new == 3 and result.errors == []
    assert sorted(i["url"] for i in server.items.values()) == [
        "https://fixturehost.org/a",
        "https://fixturehost.org/b",
        "https://otherhost.org/c",
    ]
    assert lookup_url(tmp_db, "https://fixturehost.org/a")["zotero_key"] in server.items
    # The bill.
    assert len(fetcher.calls) == 3
    assert server.count("POST") == 3
    assert server.count("GET") == 0
    assert server.count("PATCH") == 0


def test_a_recurring_url_costs_one_get_and_patches_only_when_a_tag_is_missing(tmp_db):
    server, fetcher = FakeZotero(), CountingFetcher()
    message = "Sources https://fixturehost.org/a and https://fixturehost.org/b are cited."
    with server.client() as z:
        _capture(message, tmp_db, z, fetcher)
        server.calls.clear()
        fetcher.calls.clear()

        # Next day: a new `seen:` tag is owed to each item.
        second = _capture(message, tmp_db, z, fetcher, today=TODAY + timedelta(days=1))
        assert second.urls_recurring == 2 and second.errors == []
        assert server.count("GET") == 2
        assert server.count("PATCH") == 2
        assert server.count("POST") == 0
        assert fetcher.calls == []  # titles are resolved; nothing to re-fetch
        tags = {t["tag"] for t in server.items[next(iter(server.items))]["tags"]}
        assert "seen:2026-06-02" in tags  # positive control: the PATCH landed
        server.calls.clear()

        # Same day again: every tag is already there, so the read is the whole bill.
        third = _capture(message, tmp_db, z, fetcher, today=TODAY + timedelta(days=1))
        assert third.urls_recurring == 2
        assert server.count("GET") == 2
        assert server.count("PATCH") == 0
        assert server.count("POST") == 0
        assert fetcher.calls == []


def test_title_refetches_for_recurring_urls_stop_at_the_per_run_budget(tmp_db):
    """Five recurring items still carry the URL as their title. Each could cost
    a live fetch; the run may spend exactly MAX_REENRICH_PER_RUN of them."""
    server, fetcher = FakeZotero(), CountingFetcher("Recovered Title")
    urls = [f"https://fixturehost.org/p{i}" for i in range(5)]
    for i, url in enumerate(urls):
        key = f"KEY{i}ABCD"
        server.add_item(key, url, tags=[UNRESOLVED_TITLE_TAG])
        insert_url(tmp_db, url, key, first_seen=date(2026, 1, 1))

    with server.client() as z:
        result = _capture("Cited: " + " and ".join(urls) + " today.", tmp_db, z, fetcher)

    assert MAX_REENRICH_PER_RUN == 3
    assert result.urls_recurring == 5 and result.errors == []
    assert len(fetcher.calls) == MAX_REENRICH_PER_RUN
    assert server.count("GET") == 5
    assert server.count("PATCH") == 5  # every item was owed its seen/context tags
    assert sum(1 for b in server.patch_bodies if "title" in b) == MAX_REENRICH_PER_RUN
    # Positive control: the budgeted fetches really resolved titles.
    titles = Counter(i["title"] for i in server.items.values())
    assert titles["Recovered Title"] == MAX_REENRICH_PER_RUN


def test_only_a_stale_claim_costs_an_existence_check(tmp_db):
    """A claim older than STALE_CLAIM_S is settled with ONE GET; a young one is
    another session's POST in flight and must cost nothing at all."""
    server, fetcher = FakeZotero(), CountingFetcher()
    init_db(tmp_db)
    stale, young = "https://fixturehost.org/stale", "https://fixturehost.org/young"
    reserve_url(
        tmp_db,
        stale,
        TODAY,
        pending_key="STALEKEY",
        now=NOW - timedelta(seconds=STALE_CLAIM_S + 1),
    )
    reserve_url(tmp_db, young, TODAY, pending_key="YOUNGKEY", now=NOW - timedelta(seconds=10))

    with server.client() as z:
        result = _capture(f"See {stale} and {young} for this.", tmp_db, z, fetcher)

    # The stale claim: one GET (404: never created), released, then re-created.
    assert [c for c in server.calls if c == ("GET", "item")] == [("GET", "item")]
    assert server.count("POST") == 1
    assert fetcher.calls == [stale]
    # The young claim: deferred with no request spent on it.
    assert result.urls_deferred == [young]
    # Positive control: the stale URL was really recovered into a live item.
    assert result.urls_new == 1
    assert lookup_url(tmp_db, stale)["zotero_key"] in server.items


def test_a_message_that_cites_nothing_capturable_costs_no_requests(tmp_db):
    server, fetcher = FakeZotero(), CountingFetcher()
    report = up.NO_CAPTURE_MARKER + "\nSee https://fixturehost.org/report-only for detail."
    with server.client() as z:
        generated = _capture(report, tmp_db, z, fetcher)
        excluded = _capture("See https://example.com/x for this.", tmp_db, z, fetcher)
        assert generated.urls_seen == 0
        assert excluded.urls_excluded == 1
        assert server.calls == [] and fetcher.calls == []

        # Positive control: the same shape with a capturable URL does cost work.
        cited = _capture("See https://fixturehost.org/real for this.", tmp_db, z, fetcher)
    assert cited.urls_new == 1
    assert server.count("POST") == 1 and len(fetcher.calls) == 1


def test_the_pin_is_observed_exactly_once_per_write(tmp_db):
    """`observe_pin` reads the plugin registry from disk. It is read before each
    mutation by design, so the right count is one per write -- not per URL seen,
    and not zero for a deferral that writes nothing."""
    server, fetcher = FakeZotero(), CountingFetcher()
    init_db(tmp_db)
    server.add_item("RECURKEY", "https://fixturehost.org/old")
    insert_url(tmp_db, "https://fixturehost.org/old", "RECURKEY", first_seen=date(2026, 1, 1))
    reserve_url(tmp_db, "https://fixturehost.org/held", TODAY, pending_key="HELDKEY1", now=NOW)
    observed: list[int] = []

    def observe_pin():
        observed.append(1)
        return "/plugin/root"

    message = (
        "New https://fixturehost.org/n1 and https://fixturehost.org/n2, old "
        "https://fixturehost.org/old, held https://fixturehost.org/held."
    )
    with server.client() as z:
        result = _capture(message, tmp_db, z, fetcher, observe_pin=observe_pin)

    assert (result.urls_new, result.urls_recurring) == (2, 1)
    assert result.urls_deferred == ["https://fixturehost.org/held"]
    assert server.count("POST") + server.count("PATCH") == 3  # three writes
    assert len(observed) == 3


@pytest.mark.parametrize("k", [1, 3])
def test_index_connections_grow_by_a_constant_per_url(tmp_db, monkeypatch, k):
    """Each index helper opens its own connection. What must not happen is a
    per-URL cost that depends on anything but the URL: five connections for a
    new URL (claim, lookup, reserve, complete, pending-tag peek), four for a
    recurring one, plus one for `init_db` per message."""
    opened: list[str] = []
    real = sqlite_mod._connect

    def counting(path):
        opened.append(str(path))
        return real(path)

    monkeypatch.setattr(sqlite_mod, "_connect", counting)
    monkeypatch.setattr(claims_mod, "_connect", counting)
    server, fetcher = FakeZotero(), CountingFetcher()
    message = " ".join(f"Source https://fixturehost.org/p{i} is cited." for i in range(k))
    with server.client() as z:
        first = _capture(message, tmp_db, z, fetcher)
        new_cost = len(opened)
        opened.clear()
        second = _capture(message, tmp_db, z, fetcher, today=TODAY + timedelta(days=1))

    assert (first.urls_new, second.urls_recurring) == (k, k)  # positive control
    assert new_cost == 1 + 5 * k
    assert len(opened) == 1 + 4 * k


# --- the Zotero client ------------------------------------------------------------


def test_add_tags_is_one_read_and_at_most_one_write():
    server = FakeZotero()
    server.add_item("ITEMKEY1", "https://fixturehost.org/a", title="Real", tags=["a", "b"])
    with server.client() as z:
        assert z.add_tags("ITEMKEY1", ["a", "b"]) is False
        assert (server.count("GET"), server.count("PATCH")) == (1, 0)
        server.calls.clear()
        assert z.add_tags("ITEMKEY1", ["a", "c"]) is True
        assert (server.count("GET"), server.count("PATCH")) == (1, 1)
    assert {t["tag"] for t in server.items["ITEMKEY1"]["tags"]} == {"a", "b", "c"}


def test_a_contended_patch_refetches_per_attempt_but_resolves_the_title_once():
    server = FakeZotero()
    server.add_item("ITEMKEY1", "https://fixturehost.org/a", tags=[UNRESOLVED_TITLE_TAG])
    resolver = CountingFetcher("Found Once")

    # Lost every race: exactly `attempts` read-modify-writes, one title fetch.
    server.patch_statuses = [412, 412, 412]
    with server.client() as z:
        with pytest.raises(ZoteroError, match="concurrent write after 3 attempts"):
            z.add_tags("ITEMKEY1", ["seen:x"], title_resolver=resolver)
    assert (server.count("GET"), server.count("PATCH")) == (3, 3)
    assert len(resolver.calls) == 1
    assert all(b.get("title") == "Found Once" for b in server.patch_bodies)

    # Positive control: one lost race, then success, still one title fetch.
    server.calls.clear()
    resolver.calls.clear()
    server.patch_statuses = [412]
    with server.client() as z:
        assert z.add_tags("ITEMKEY1", ["seen:x"], title_resolver=resolver) is True
    assert (server.count("GET"), server.count("PATCH")) == (2, 2)
    assert len(resolver.calls) == 1
    assert server.items["ITEMKEY1"]["title"] == "Found Once"


def _collection(n: int) -> list[dict]:
    return [
        {"key": f"K{i:07d}", "data": {"url": f"https://fixturehost.org/{i}", "tags": []}}
        for i in range(n)
    ]


def test_the_collection_walk_costs_one_request_per_page_plus_one_retry_per_fault():
    server = FakeZotero()
    server.collection = _collection(250)
    with server.client() as z:
        keys = [item["key"] for item in z.iter_collection_items(retry_sleep_s=0)]
    assert len(set(keys)) == 250  # positive control: nothing skipped or repeated
    assert server.count("GET", "collection") == 3

    server.calls.clear()
    server.collection_faults = {100: 1}  # page two times out once
    with server.client() as z:
        keys = [item["key"] for item in z.iter_collection_items(retry_sleep_s=0)]
    assert len(set(keys)) == 250
    assert server.count("GET", "collection") == 4

    server.calls.clear()
    server.collection_faults = {0: 99}  # page one never answers
    with server.client() as z:
        with pytest.raises(ZoteroError, match="after 3 attempts"):
            list(z.iter_collection_items(retry_sleep_s=0))
    assert server.count("GET", "collection") == 3


# --- unattended passes over the collection ----------------------------------------


def _unresolved_collection(n: int, *, resolved: int = 0) -> list[dict]:
    items = []
    for i in range(n):
        url = f"https://fixturehost.org/{i}"
        title = f"Real {i}" if i < resolved else url
        items.append({"key": f"K{i:07d}", "data": {"url": url, "title": title, "tags": []}})
    return items


def test_backfill_spends_one_get_and_one_fetch_per_unresolved_item_only(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(backfill_mod.time, "sleep", sleeps.append)
    server = FakeZotero()
    server.collection = _unresolved_collection(5, resolved=3)
    for item in server.collection:
        server.add_item(item["key"], item["data"]["url"], title=item["data"]["title"])
    fetcher = CountingFetcher("Now Resolved")

    with server.client() as z:
        result = backfill(z, fetcher, sleep_s=0.25)

    assert (result.examined, result.fixed) == (2, 2)  # positive control
    assert server.count("GET", "collection") == 1
    assert server.count("GET", "item") == 2
    assert server.count("PATCH") == 2
    assert fetcher.calls == ["https://fixturehost.org/3", "https://fixturehost.org/4"]
    assert sleeps == [0.25, 0.25]  # paced per item worked, never per item skipped


@pytest.mark.parametrize("which", ["backfill", "prune"])
def test_a_limited_pass_does_not_fetch_a_page_it_will_not_read(monkeypatch, which):
    """The limit is met the moment the last wanted item is examined. Testing it
    only when the NEXT item arrives pulled that item from the generator, which is
    a fresh page GET whenever the limit falls on a page boundary, and `--limit 0`
    cost a page for nothing. Written as a strict xfail on 0.66.0; fixed on master
    by the backfill and prune correctness passes."""
    monkeypatch.setattr(backfill_mod.time, "sleep", lambda _s: None)
    server = FakeZotero()
    server.collection = _unresolved_collection(250)
    for item in server.collection:
        server.add_item(item["key"], item["data"]["url"])

    def run(limit: int):
        server.calls.clear()
        with server.client() as z:
            if which == "backfill":
                return backfill(z, lambda u: u, limit=limit, sleep_s=0).examined
            return prune(z, dry_run=True, limit=limit, sleep_s=0).examined

    # Positive control: a limit inside a page reads that page once and stops.
    assert run(50) == 50
    assert server.count("GET", "collection") == 1
    # A limit equal to a page's worth needs exactly that page, and none for zero.
    assert run(100) == 100
    assert server.count("GET", "collection") == 1
    assert run(0) == 0
    assert server.count("GET", "collection") == 0


def test_drain_replays_each_live_entry_once_and_abandoned_entries_never(tmp_db):
    init_db(tmp_db)
    for i, url in enumerate(["https://fixturehost.org/a", "https://fixturehost.org/b"]):
        enqueue_retry(
            tmp_db,
            url_canonical=url,
            project="p",
            context=None,
            seen_date="2026-01-01",
            error="e",
            now=f"2026-01-0{i + 1}T00:00:00",
        )
    dead = "https://fixturehost.org/dead"
    for _ in range(RETRY_MAX_ATTEMPTS):
        enqueue_retry(
            tmp_db,
            url_canonical=dead,
            project="p",
            context=None,
            seen_date="2026-01-01",
            error="e",
            now="2026-01-03T00:00:00",
        )
    replayed: list[str] = []

    def replay(entry):
        # A clean replay is one that leaves a Zotero item indexed for the URL;
        # drain checks the index, not merely the absence of an error.
        replayed.append(entry["url_canonical"])
        insert_url(tmp_db, entry["url_canonical"], "REPLAYED", first_seen=date(2026, 1, 1))
        return capture_mod.CaptureResult(urls_seen=1, urls_new=1)

    assert drain(tmp_db, replay=replay, dry_run=True).would_retry == 2
    assert replayed == []  # a dry run replays nothing
    assert drain(tmp_db, replay=replay, limit=1).recovered == 1
    assert replayed == ["https://fixturehost.org/a"]
    replayed.clear()
    result = drain(tmp_db, replay=replay)
    assert replayed == ["https://fixturehost.org/b"]
    assert (result.recovered, result.abandoned) == (1, 1)  # positive control
    assert retry_queue_entries(tmp_db) == []


# --- the title fetcher: bytes and parses -------------------------------------------


class _EndlessBody(httpx.SyncByteStream):
    """A body that never ends on its own, counting every chunk handed out."""

    def __init__(self, head: bytes, chunk: bytes) -> None:
        self.head, self.chunk, self.pulled = head, chunk, 0

    # A reader whose cap regressed away would otherwise hang the suite instead
    # of failing it, so the stream gives up long after any bound tested here.
    RUNAWAY = 4096

    def __iter__(self):
        self.pulled += 1
        yield self.head
        while self.pulled < self.RUNAWAY:
            self.pulled += 1
            yield self.chunk
        raise RuntimeError(f"read {self.pulled} chunks: the byte cap did not stop the reader")


def _fetch_client(handler) -> httpx.Client:
    return tf.build_fetch_client(transport=httpx.MockTransport(handler), resolve=_resolve)


def _html(stream) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/html"}, stream=stream)


def test_a_title_read_stops_at_the_gate_window_once_the_title_is_whole():
    body = _EndlessBody(b"<html><head><title>Early</title></head><body>", b"x" * 1024)
    with _fetch_client(lambda r: _html(body)) as client:
        assert tf.fetch_title("https://fixturehost.org/a", client=client) == "Early"
    # 1 head chunk + 63 KiB chunks reach GATE_SCAN_BYTES (64 KiB) and stop.
    assert tf.GATE_SCAN_BYTES == 64 * 1024
    assert body.pulled == 1 + (tf.GATE_SCAN_BYTES - len(body.head)) // 1024 + 1


def test_a_page_with_no_title_is_read_to_max_bytes_and_no_further():
    body = _EndlessBody(b"<html><body>", b"y" * 1024)
    with _fetch_client(lambda r: _html(body)) as client:
        url = "https://fixturehost.org/untitled"
        assert tf.fetch_title(url, client=client) == url  # the failure sentinel
    assert tf.MAX_BYTES == 256 * 1024
    assert body.pulled == 1 + (tf.MAX_BYTES - len(body.head)) // 1024 + 1


def test_a_whole_page_is_parsed_twice_and_a_cut_page_once(monkeypatch):
    """Two parses for a document read whole (the gate verdict, then the title);
    a document cut at the byte budget is never judged, so one."""
    parses: list[int] = []
    real = tf.BeautifulSoup

    def counting(markup, *a, **kw):
        parses.append(len(markup))
        return real(markup, *a, **kw)

    monkeypatch.setattr(tf, "BeautifulSoup", counting)
    monkeypatch.setattr(up, "BeautifulSoup", counting)
    prose = b"<p>" + b"plenty of readable prose words here " * 60 + b"</p>"
    whole = b"<html><head><title>Whole</title></head><body>" + prose + b"</body></html>"
    with _fetch_client(
        lambda r: httpx.Response(200, headers={"content-type": "text/html"}, content=whole)
    ) as client:
        assert tf.fetch_title("https://fixturehost.org/w", client=client) == "Whole"
    assert parses == [len(whole), len(whole)]

    parses.clear()
    body = _EndlessBody(b"<html><head><title>Cut</title></head><body>", prose)
    with _fetch_client(lambda r: _html(body)) as client:
        assert tf.fetch_title("https://fixturehost.org/c", client=client) == "Cut"
    assert len(parses) == 1


def test_an_identifier_host_costs_one_request_and_a_failed_lookup_two():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Host"])
        if request.headers["Host"] == "doi.org" and "ok" in request.url.path:
            return httpx.Response(200, json={"title": "A Paper"})
        if request.headers["Host"] == "doi.org":
            return httpx.Response(404)
        raise AssertionError(request.url)

    with _fetch_client(handler) as client:
        assert tf.fetch_title("https://doi.org/10.1/ok", client=client) == "A Paper"
        assert seen == ["doi.org"]
        seen.clear()
        # Positive control that the fallback is real: the API refused, so the
        # page itself is asked once (and also 404s, leaving the sentinel).
        assert tf.fetch_title("https://doi.org/10.1/missing", client=client) == (
            "https://doi.org/10.1/missing"
        )
        assert seen == ["doi.org", "doi.org"]


def test_the_address_guard_resolves_once_per_hop():
    lookups: list[str] = []

    def resolve(host: str):
        lookups.append(host)
        return [PUBLIC_IP]

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.headers["Host"]
        if host == "first.fixturehost.org":
            return httpx.Response(302, headers={"Location": "https://second.fixturehost.org/p"})
        page = b"<html><head><title>Landed</title></head><body>" + b"words " * 300 + b"</body>"
        return httpx.Response(200, headers={"content-type": "text/html"}, content=page)

    client = tf.build_fetch_client(transport=httpx.MockTransport(handler), resolve=resolve)
    with client:
        assert tf.fetch_title("https://first.fixturehost.org/a", client=client) == "Landed"
    assert lookups == ["first.fixturehost.org", "second.fixturehost.org"]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="the capture CLI builds a new HTTP client (connection pool) for every cited URL",
)
def test_one_capture_builds_one_fetch_client_for_all_its_urls(tmp_path, monkeypatch):
    """cli.py:517 passes bare `fetch_title`, whose docstring asks batch callers
    for a shared client; with none, `_fetch_title_raw` (title_fetcher.py:371-372)
    builds and closes a client per URL, so three links to one host pay for three
    pools and three TCP/TLS handshakes instead of one."""
    for name in [k for k in os.environ if k.startswith("ZOTERO_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ZOTERO_SECRETS_FILE", str(tmp_path / "no-secrets.env"))
    monkeypatch.setenv("ZOTERO_API_KEY", "k")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "1")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "COLL")
    monkeypatch.setattr(cli, "install_termination_handler", lambda: None)
    monkeypatch.setattr(cli, "configure_hook_logging", lambda *a, **k: None)
    server = FakeZotero()
    monkeypatch.setattr(cli, "build_client", lambda config, timeout=None: server.client())

    pages: list[str] = []
    built: list[int] = []
    real_builder = tf.build_fetch_client

    def page(request: httpx.Request) -> httpx.Response:
        pages.append(str(request.url))
        body = b"<html><head><title>T</title></head><body>" + b"prose words " * 200 + b"</body>"
        return httpx.Response(200, headers={"content-type": "text/html"}, content=body)

    def counting_builder(**_kw):
        built.append(1)
        return real_builder(transport=httpx.MockTransport(page), resolve=_resolve)

    monkeypatch.setattr(tf, "build_fetch_client", counting_builder)
    message = (
        "See https://fixturehost.org/a, https://fixturehost.org/b and https://fixturehost.org/c."
    )
    assert cli.main(["--project", "p", "--message", message]) == 0

    # Positive control: the real pipeline ran -- three pages read, three items.
    assert len(pages) == 3
    assert server.count("POST") == 3
    with known_defect():
        assert built == [1]


# --- snapshot / verify --------------------------------------------------------------


def test_hash_page_stops_pulling_the_body_at_the_cap():
    body = _EndlessBody(b"", b"z" * 4096)
    with _fetch_client(lambda r: httpx.Response(200, stream=body)) as client:
        read = snap.hash_page("https://fixturehost.org/big", client=client, max_bytes=10_000)
    assert (read.covers_bytes, read.complete) == (10_000, False)
    assert body.pulled == 1 + 3  # the empty head, then 4 KiB x 3 crosses 10,000

    # Positive control: a document under the cap is read whole, and reported so.
    with _fetch_client(lambda r: httpx.Response(200, content=b"q" * 5000)) as client:
        small = snap.hash_page("https://fixturehost.org/small", client=client, max_bytes=10_000)
    assert (small.covers_bytes, small.complete) == (5000, True)


class _CountingGear:
    def __init__(self, table) -> None:
        self.table, self.lookups = table, 0

    def __getitem__(self, i):
        self.lookups += 1
        return self.table[i]


def test_the_chunker_hashes_each_byte_at_most_once_however_it_arrives(monkeypatch):
    """The rolling hash resumes where it stopped when a transport chunk ends. A
    re-scan from the unit start on every `update` would make 1-byte delivery
    cost O(unit^2) lookups instead of O(bytes)."""
    body = bytes((i * 131 + (i >> 7)) % 251 for i in range(20_000))
    gear = _CountingGear(snap._GEAR)
    monkeypatch.setattr(snap, "_GEAR", gear)

    whole = snap._ChunkDigester()
    whole.update(body)
    units_whole = whole.finish()
    lookups_whole, gear.lookups = gear.lookups, 0

    trickle = snap._ChunkDigester()
    for i in range(len(body)):
        trickle.update(body[i : i + 1])
    units_trickle = trickle.finish()

    assert units_whole == units_trickle and len(units_whole) > 10  # positive control
    assert gear.lookups == lookups_whole
    assert lookups_whole <= len(body)


class _TracedDigest(str):
    """A unit digest whose hash and comparisons run Python code.

    Work a C builtin does on digests -- a dict probe, `in` or `.index` on a
    list, a sort -- otherwise executes no line a tracer can see. Through this
    type every such step does, so the count below covers whatever mechanism
    `stable_digest` uses, not one library's internals.
    """

    __slots__ = ()

    def __hash__(self) -> int:
        return str.__hash__(self)

    def __eq__(self, other: object) -> bool:
        return str.__eq__(self, other)

    def __lt__(self, other: str) -> bool:
        return str.__lt__(self, other)


def _line_events(fn):
    """(Python line events executed anywhere while running fn, fn's result).

    Counted in every module, not in one: a probe scoped to difflib read 0 for
    any `stable_digest` that stopped calling difflib, quadratic or not.
    """
    count = 0

    def local(frame, event, arg):
        nonlocal count
        if event == "line":
            count += 1
        return local

    def tracer(frame, event, arg):
        return local

    previous = sys.gettrace()
    sys.settrace(tracer)
    try:
        result = fn()
    finally:
        sys.settrace(previous)
    return count, result


def _inner_loop_steps(fn) -> int:
    """Python lines executed while running fn -- a count, not a clock."""
    return _line_events(fn)[0]


def _read_of(body: bytes) -> snap.PageRead:
    digester = snap._ChunkDigester()
    digester.update(body)
    return snap.PageRead(
        digest="d",
        final_url="https://fixturehost.org/p",
        covers_bytes=len(body),
        complete=True,
        units=tuple(snap.UnitRead(_TracedDigest(u.digest), u.nbytes) for u in digester.finish()),
    )


def test_aligning_two_reads_costs_work_linear_in_their_chunks():
    """snapshot.py:301-303. verify() calls `stable_digest` whenever two reads of
    a page differ (a nonce is enough). With `autojunk=False`, a chunk that
    recurs R times makes `find_longest_match` walk all R positions for each of
    R occurrences: 402 chunks of a repeated table row cost 804,599 line events
    where 316 distinct chunks cost 8,166. Up to MAX_UNIT_DIGESTS (200,000)
    chunks are allowed, so a multi-megabyte page of repeated rows stalls verify
    for minutes to hours on one row.

    Work is every Python line run, digests included (`_TracedDigest`), so the
    bound holds whatever does the matching. Reads that agree on nothing are the
    third shape: a scan of the other read's list per unit is linear on the two
    above, where each match sits at its front, and quadratic only here."""
    row = b"<tr><td>same row of a big table, identical in every repetition</td></tr>\n"
    repeated = row * 400
    rng = random.Random(7)
    distinct = bytes(rng.getrandbits(8) for _ in range(len(repeated)))

    a, b = _read_of(distinct + b"nonce=1"), _read_of(distinct + b"nonce=2")
    distinct_steps = _inner_loop_steps(lambda: snap.stable_digest(a, b))
    n_distinct = len(a.units)
    # Positive control: on distinct chunks the alignment is linear and it agrees.
    assert snap.stable_digest(a, b) is not None
    assert distinct_steps <= 50 * n_distinct  # about 18 per chunk, measured

    other = bytes(rng.getrandbits(8) for _ in range(len(repeated)))
    a, b = _read_of(distinct), _read_of(other)
    assert snap.stable_digest(a, b) is None  # nothing agreed, and it says so
    assert _inner_loop_steps(lambda: snap.stable_digest(a, b)) <= 50 * len(a.units)

    a, b = _read_of(repeated + b"nonce=1"), _read_of(repeated + b"nonce=2")
    assert len(a.units) > 300 and snap.stable_digest(a, b) is not None
    steps = _inner_loop_steps(lambda: snap.stable_digest(a, b))
    with known_defect():
        assert steps <= 50 * len(a.units)


def _hashed_row(db: Path, url: str, digest: str) -> None:
    insert_url(db, url, "ITEMKEY1", first_seen=date(2026, 1, 1))
    set_content_hash(
        db,
        url,
        content_hash=digest,
        hashed_at="2026-01-01T00:00:00+00:00",
        covers_bytes=10,
        complete=True,
        sketch="",
        sketch_algo="",
    )


def test_verify_reads_an_unchanged_page_once_and_a_changed_one_twice(tmp_db):
    init_db(tmp_db)
    _hashed_row(tmp_db, "https://fixturehost.org/same", "D-SAME")
    _hashed_row(tmp_db, "https://fixturehost.org/moved", "D-OLD")
    reads: list[str] = []

    def hasher(url: str, max_bytes: int) -> snap.PageRead:
        reads.append(url)
        digest = "D-SAME" if url.endswith("/same") else "D-NEW"
        return snap.PageRead(digest=digest, final_url=url, covers_bytes=10, complete=True)

    result = snap.verify(tmp_db, hasher=hasher, clock=lambda: "2026-06-01T00:00:00+00:00")
    assert result.examined == 2 and result.unchanged == 1  # positive control
    assert Counter(reads) == {
        "https://fixturehost.org/same": 1,
        "https://fixturehost.org/moved": 2,
    }


def test_snapshot_reads_each_row_once_and_probes_only_a_404_with_a_parent(tmp_db):
    init_db(tmp_db)
    ok, deep, shallow = (
        "https://fixturehost.org/ok",
        "https://fixturehost.org/dir/missing",
        "https://fixturehost.org/missing",
    )
    for url in (ok, deep, shallow):
        insert_url(tmp_db, url, "ITEMKEY1", first_seen=date(2026, 1, 1))
    reads: list[str] = []
    probes: list[str] = []
    stamps: list[str] = []

    def hasher(url: str, max_bytes: int) -> snap.PageRead:
        reads.append(url)
        if url == ok:
            return snap.PageRead(digest="D", final_url=url, covers_bytes=1, complete=True)
        request = httpx.Request("GET", url)
        raise httpx.HTTPStatusError(
            "404", request=request, response=httpx.Response(404, request=request)
        )

    class Stamper:
        def record_content_hash(self, key, digest, *, expect_url=None):
            stamps.append(expect_url)
            return True

    def visible(url: str) -> bool:
        probes.append(url)
        return True

    result = snap.snapshot(
        tmp_db,
        zotero=Stamper(),
        hasher=hasher,
        clock=lambda: "2026-06-01T00:00:00+00:00",
        visible=visible,
    )
    assert result.hashed == 1 and result.by_outcome[snap.GONE] == 2  # positive control
    assert Counter(reads) == {ok: 1, deep: 1, shallow: 1}
    assert probes == ["https://fixturehost.org/dir"]
    assert stamps == [ok]


def _pacer(base: float):
    slept: list[float] = []
    clock = [0.0]

    def sleeper(s: float) -> None:
        slept.append(s)
        clock[0] += s

    return snap._HostPacer(base, sleeper=sleeper, monotonic=lambda: clock[0]), slept


def test_a_host_that_asked_for_room_gets_it_on_the_very_next_request():
    """snapshot.py:951-965. `wait()` returns before stamping `_last` whenever the
    interval is 0, so at `--sleep 0` no request time is ever recorded. After a
    429 with `Retry-After: 30`, the penalty makes the interval 30 s, but with no
    previous stamp there is nothing to measure from and the retry fires at once.
    `penalise` even floors the backoff at 1 s when the base is 0, so the zero
    base is meant to be supported."""
    # Positive control: with a base interval the penalty is honoured in full.
    pacer, slept = _pacer(2.0)
    pacer.wait("https://fixturehost.org/a")
    pacer.penalise("https://fixturehost.org/a", 30.0)
    pacer.wait("https://fixturehost.org/b")
    assert slept == [32.0]

    pacer, slept = _pacer(0.0)
    pacer.wait("https://fixturehost.org/a")
    pacer.penalise("https://fixturehost.org/a", 30.0)
    pacer.wait("https://fixturehost.org/b")
    with known_defect():
        assert slept == [30.0]

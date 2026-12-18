"""backfill: edge inputs and invariants, each driven through the real ZoteroClient.

Zotero is a stateful in-memory fake served over `httpx.MockTransport`, so the
client's paging, GET-before-PATCH and version check run for real; nothing here
can reach a live library. Every defect test was run against the unfixed module
and seen to fail for the reason in its docstring, and each holds a positive
control that the valid path still works.
"""

from __future__ import annotations

import itertools
import json
import math
from collections.abc import Callable

import httpx
import pytest

from zotero_capture import backfill as backfill_mod
from zotero_capture.backfill import BackfillResult, backfill
from zotero_capture.zotero_client import UNRESOLVED_TITLE_TAG, ZoteroClient, ZoteroError


class FakeZotero:
    """A collection served the way Zotero serves it: offset pages of `limit`.

    `fail_listing_at` makes the listing at that `start=` answer 500, the shape
    of a page fetch that never succeeds. `before_page` runs just before a page
    is served, which is where a concurrent writer lands between two pages.
    """

    def __init__(
        self,
        items: list[dict],
        *,
        fail_listing_at: int | None = None,
        before_page: Callable[[FakeZotero, int], None] | None = None,
    ) -> None:
        self.items = items
        self.fail_listing_at = fail_listing_at
        self.before_page = before_page
        self.listings: list[int] = []
        self.patches: list[tuple[str, dict]] = []

    def by_key(self, key: str) -> dict:
        return next(i for i in self.items if i["key"] == key)

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/items/top"):
            start = int(req.url.params.get("start", 0))
            size = int(req.url.params.get("limit", 100))
            self.listings.append(start)
            if self.before_page is not None:
                self.before_page(self, start)
            if start == self.fail_listing_at:
                return httpx.Response(500, text="listing unavailable")
            return httpx.Response(200, json=self.items[start : start + size])
        key = path.rsplit("/", 1)[-1]
        item = self.by_key(key)
        if req.method == "GET":
            return httpx.Response(
                200, headers={"Last-Modified-Version": str(item["version"])}, json=item
            )
        if req.method == "PATCH":
            body = json.loads(req.content)
            if req.headers.get("If-Unmodified-Since-Version") != str(item["version"]):
                return httpx.Response(412)
            self.patches.append((key, body))
            item["data"].update(body)
            item["version"] += 1
            return httpx.Response(204)
        return httpx.Response(405)

    def client(self) -> ZoteroClient:
        return ZoteroClient(
            api_key="fake",
            library_id="0000",
            library_type="user",
            web_sources_collection_key="COLL1",
            transport=httpx.MockTransport(self.handler),
        )


def unresolved(key: str, url: str) -> dict:
    return {"key": key, "version": 1, "data": {"key": key, "title": url, "url": url}}


def resolved(key: str, url: str) -> dict:
    return {"key": key, "version": 1, "data": {"key": key, "title": "Real", "url": url}}


def counting(title: str | None = "Recovered") -> tuple[Callable[[str], str], list[str]]:
    seen: list[str] = []

    def fetch(url: str) -> str:
        seen.append(url)
        return title  # type: ignore[return-value]

    return fetch, seen


# --- limit: the pass must stop when it reaches it, not one pull later ---------


def test_a_reached_limit_does_not_fetch_another_page_and_lose_the_run() -> None:
    """`limit` was checked at the top of the loop, so it was only noticed after
    the NEXT item had been pulled from the listing. When the limit fell on a
    page's last item that pull fetched another page; a failure there raised
    out of `backfill` and the counts of 100 items already repaired were lost
    with it. The run asked for 100 and had done 100 -- page 2 is none of its
    business."""
    fake = FakeZotero(
        [unresolved(f"K{i}", f"https://a.test/{i}") for i in range(101)],
        fail_listing_at=100,
    )
    result = backfill(fake.client(), lambda url: "Recovered", limit=100, sleep_s=0)

    assert fake.listings == [0], "only the one page the limit needed"
    assert result.fixed == 100
    assert result.examined == 100
    # Positive control: without a limit the same failing page is NOT hidden --
    # a sweep that cannot see the whole collection must still say so.
    fake = FakeZotero(
        [unresolved(f"K{i}", f"https://a.test/{i}") for i in range(101)],
        fail_listing_at=100,
    )
    with pytest.raises(ZoteroError, match="start=100|500"):
        backfill(fake.client(), lambda url: "Recovered", sleep_s=0)


@pytest.mark.parametrize("limit", [0, -1])
def test_a_limit_of_zero_or_less_asks_zotero_nothing(limit: int) -> None:
    """`--limit 0` paged the first 100 items in before noticing it had nothing
    to do (and a listing failure then aborted a run that does no work)."""
    fake = FakeZotero([unresolved("A", "https://a.test/x")], fail_listing_at=0)
    fetch, seen = counting()

    assert backfill(fake.client(), fetch, limit=limit, sleep_s=0) == BackfillResult()
    assert fake.listings == []
    assert seen == []
    # Positive control: a limit of one does the one item.
    fake = FakeZotero([unresolved("A", "https://a.test/x")])
    assert backfill(fake.client(), fetch, limit=1, sleep_s=0).fixed == 1


def test_no_pause_is_spent_after_the_last_item_a_limit_allows(monkeypatch) -> None:
    """`sleep_s` is the pause BETWEEN items; once the limit is reached there is
    no next item to be polite before."""
    sleeps: list[float] = []
    monkeypatch.setattr(backfill_mod.time, "sleep", sleeps.append)
    fake = FakeZotero([unresolved(f"K{i}", f"https://a.test/{i}") for i in range(5)])

    result = backfill(fake.client(), lambda url: "Recovered", limit=2, sleep_s=0.25)

    assert result.examined == 2
    assert sleeps == [0.25]


# --- hosts: a malformed stored URL is one item, not the whole pass -------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://[::1",  # unbalanced bracket: what the library once stored for IPv6
        "https://[not-an-ip]/x",  # bracketed, but not an address
        "https://ex℀ample.com/x",  # NFKC turns the netloc into one with a '/'
    ],
)
def test_an_unparseable_url_under_a_host_filter_is_skipped_not_fatal(bad_url: str) -> None:
    """The `hosts` check called bare `urlsplit`, which RAISES on these, outside
    the per-item `try`. One such item anywhere in the collection aborted a
    targeted `--host` sweep, items already repaired and all. It has no host, so
    it is on none of the named ones: skipped, like a URL with no authority."""
    fake = FakeZotero(
        [
            unresolved("BAD", bad_url),
            unresolved("GOOD", "https://en.wikipedia.org/wiki/X"),
        ]
    )
    fetch, seen = counting()

    result = backfill(fake.client(), fetch, sleep_s=0, hosts={"en.wikipedia.org"})

    assert seen == ["https://en.wikipedia.org/wiki/X"]
    assert [k for k, _ in fake.patches] == ["GOOD"]
    assert result == BackfillResult(examined=1, fixed=1)


def test_an_unparseable_url_without_a_host_filter_is_still_attempted() -> None:
    """With no filter there is no host question to ask, so the item is
    examined like any other; the fetcher is the one that decides it fails."""
    fake = FakeZotero([unresolved("BAD", "https://[::1")])
    fetch, seen = counting(title="https://[::1")  # the fetcher's failure sentinel

    result = backfill(fake.client(), fetch, sleep_s=0)

    assert seen == ["https://[::1"]
    assert result == BackfillResult(examined=1, still_unresolved=1)


def test_the_host_filter_is_case_insensitive_on_both_sides() -> None:
    """Hostnames are case-insensitive. The item's host was lowercased and the
    caller's `hosts` was compared as given, so `hosts={"En.Wikipedia.org"}`
    matched nothing and reported a clean pass over zero items. The CLI
    lowercases before calling, so only a library caller could hit it."""
    fake = FakeZotero(
        [
            unresolved("A", "https://EN.wikipedia.org/wiki/X"),
            unresolved("B", "https://academic.oup.com/y"),
        ]
    )
    fetch, seen = counting()

    result = backfill(fake.client(), fetch, sleep_s=0, hosts={"En.Wikipedia.org"})

    assert seen == ["https://EN.wikipedia.org/wiki/X"]
    assert result == BackfillResult(examined=1, fixed=1)


def test_an_empty_host_filter_is_a_pass_over_nothing_not_everything() -> None:
    """`hosts=set()` names no host. It must not read as "no filter"."""
    fake = FakeZotero([unresolved("A", "https://a.test/x")])
    fetch, seen = counting()

    assert backfill(fake.client(), fetch, sleep_s=0, hosts=set()) == BackfillResult()
    assert seen == []
    # Positive control: None is the unfiltered pass.
    assert backfill(fake.client(), fetch, sleep_s=0, hosts=None).fixed == 1


# --- sleep_s: refused before the first write, not after it ---------------------


@pytest.mark.parametrize("bad", [-1.0, -0.001, math.nan, math.inf])
def test_an_impossible_pause_is_refused_before_anything_is_written(bad: float) -> None:
    """`time.sleep` raises on a negative, NaN or infinite length, and it was
    first called AFTER the first item had been fetched and PATCHed. So
    `--sleep -1` wrote one item, then died with a traceback and no counts."""
    fake = FakeZotero([unresolved("A", "https://a.test/1"), unresolved("B", "https://a.test/2")])
    fetch, seen = counting()

    with pytest.raises(ValueError, match="sleep_s"):
        backfill(fake.client(), fetch, sleep_s=bad)
    assert fake.patches == []
    assert fake.listings == []
    assert seen == []
    # Positive control: zero is a valid pause and the pass runs.
    assert backfill(fake.client(), fetch, sleep_s=0).fixed == 2


# --- duplicates: an item seen twice in one walk is examined once ---------------


def _insert_at_front_before_page(at_start: int) -> Callable[[FakeZotero, int], None]:
    """A capture landing between two pages of a newest-first listing: every
    item shifts right by one, so the next page re-serves the previous page's
    last item."""

    def hook(fake: FakeZotero, start: int) -> None:
        if start == at_start:
            fake.items.insert(0, resolved("NEW", "https://new.test/"))

    return hook


def test_an_item_served_twice_by_offset_paging_is_examined_once() -> None:
    """Offset paging under a concurrent insert serves one item at the end of
    page 1 and again at the start of page 2. The pass fetched its title twice
    and counted it twice, so a dry run promised two repairs for one item and
    `examined` stopped being a count of items."""
    items = [unresolved(f"K{i:03}", f"https://a.test/{i}") for i in range(150)]
    fake = FakeZotero(items, before_page=_insert_at_front_before_page(100))
    seen: list[str] = []

    def fetch(url: str) -> str:  # every fetch fails, so nothing is written
        seen.append(url)
        return url

    result = backfill(fake.client(), fetch, dry_run=True, sleep_s=0)

    assert len(seen) == len(set(seen)) == 150
    assert result == BackfillResult(examined=150, still_unresolved=150)
    # Positive control: the walk still reached the end of the collection.
    assert "https://a.test/149" in seen


def test_a_duplicate_of_an_item_live_run_left_unresolved_is_not_refetched() -> None:
    """The live run, same walk: a title that failed once is not asked for
    again in the same pass, and the PATCH count is unchanged by the duplicate."""
    items = [unresolved(f"K{i:03}", f"https://a.test/{i}") for i in range(150)]
    fake = FakeZotero(items, before_page=_insert_at_front_before_page(100))
    seen: list[str] = []

    def fetch(url: str) -> str:
        seen.append(url)
        # Item 99 is the one served twice; leave it unresolved, fix the rest.
        return url if url.endswith("/99") else "Recovered"

    result = backfill(fake.client(), fetch, sleep_s=0)

    assert seen.count("https://a.test/99") == 1
    assert result == BackfillResult(examined=150, fixed=149, still_unresolved=1)
    assert len(fake.patches) == 149


def test_items_without_a_key_are_not_merged_into_one_by_the_duplicate_check() -> None:
    """The duplicate check is by key; an item that has none is not a duplicate
    of another that has none. (Zotero always sends one; this pins the guard.)"""

    class Listing:
        def iter_collection_items(self):
            for i in range(2):
                yield {"data": {"title": f"https://a.test/{i}", "url": f"https://a.test/{i}"}}

    fetch, seen = counting(title="https://a.test/0")
    result = backfill(Listing(), fetch, dry_run=True, sleep_s=0)  # type: ignore[arg-type]

    assert seen == ["https://a.test/0", "https://a.test/1"]
    assert result == BackfillResult(examined=2, would_fix=1, still_unresolved=1)


# --- dry run: it predicts the live run, item for item ---------------------------

# Every shape a title fetcher can hand back: a title, the failure sentinel
# (the URL itself), an empty string, None, and an exception.
_FETCHER_OUTCOMES: list[tuple[str, Callable[[str], str]]] = [
    ("title", lambda url: "Recovered"),
    ("url-back", lambda url: url),
    ("empty", lambda url: ""),
    ("none", lambda url: None),  # type: ignore[arg-type,return-value]
    ("raises", lambda url: (_ for _ in ()).throw(RuntimeError("boom"))),
]


@pytest.mark.parametrize("name,fetch", _FETCHER_OUTCOMES, ids=[n for n, _ in _FETCHER_OUTCOMES])
def test_a_dry_run_counts_exactly_what_the_live_run_then_repairs(
    name: str, fetch: Callable[[str], str]
) -> None:
    """The dry run exists to say how many items a live run would recover. It
    counted any answer other than the URL as a recovery, but the write path
    refuses an empty or missing title (it would erase the only label the item
    has), so a fetcher that answered "" got a dry run promising N repairs and
    a live run making none."""

    def collection() -> FakeZotero:
        return FakeZotero([unresolved(f"K{i}", f"https://a.test/{i}") for i in range(3)])

    dry = backfill(collection().client(), fetch, dry_run=True, sleep_s=0)
    live_fake = collection()
    live = backfill(live_fake.client(), fetch, sleep_s=0)

    assert dry.would_fix == live.fixed == len(live_fake.patches)
    assert dry.still_unresolved == live.still_unresolved
    assert dry.errors == live.errors
    assert dry.examined == live.examined == 3


# --- invariants, over a table of collections --------------------------------------


def _collection(spec: str) -> list[dict]:
    """One item per character: U unresolved, T tagged unresolved (title is the
    url), R resolved, N unresolved with no url, X unparseable url."""
    out: list[dict] = []
    for i, c in enumerate(spec):
        url = f"https://h{i % 3}.test/{i}"
        if c == "U":
            out.append(unresolved(f"K{i}", url))
        elif c == "T":
            item = unresolved(f"K{i}", url)
            item["data"]["tags"] = [{"tag": UNRESOLVED_TITLE_TAG}]
            out.append(item)
        elif c == "R":
            out.append(resolved(f"K{i}", url))
        elif c == "N":
            out.append({"key": f"K{i}", "version": 1, "data": {"key": f"K{i}", "title": ""}})
        elif c == "X":
            out.append(unresolved(f"K{i}", "https://[::1"))
    return out


_SPECS = ["", "R", "U", "N", "X", "URNUX", "RRRR", "UUUU", "TUTU", "NUXRTURN" * 3]
_FETCHERS = {
    "ok": lambda url: "Recovered",
    "fail": lambda url: url,
    "empty": lambda url: "",
    "alternate": lambda url: "Recovered" if int(url.rsplit("/", 1)[-1] or 0) % 2 else url,
    "raises-on-h1": lambda url: (
        (_ for _ in ()).throw(RuntimeError("x")) if "h1." in url else "Recovered"
    ),
}


def _eligible(items: list[dict], hosts: set[str] | None) -> list[str]:
    """Keys a correct pass examines: unresolved, with a url, on a named host."""
    keys = []
    for item in items:
        data = item["data"]
        url = data.get("url") or ""
        if not url or data.get("title") not in ("", url):
            continue
        if hosts is not None:
            host = "" if "[" in url else url.split("/")[2]
            if host not in hosts:
                continue
        keys.append(item["key"])
    return keys


def _run(spec: str, fetcher: str, dry_run: bool, hosts, limit):
    fake = FakeZotero(_collection(spec))
    fetched: list[str] = []

    def fetch(url: str) -> str:
        fetched.append(url)
        return _FETCHERS[fetcher](url)

    progress: list[BackfillResult] = []
    result = backfill(
        fake.client(),
        fetch,
        dry_run=dry_run,
        limit=limit,
        sleep_s=0,
        hosts=hosts,
        progress=lambda r: progress.append(BackfillResult(**vars(r))),
    )
    return result, fake, fetched, progress


def _check_invariants(spec: str, fetcher: str, hosts, limit) -> None:
    eligible = _eligible(_collection(spec), hosts)
    expected = eligible if limit is None else eligible[: max(limit, 0)]
    url_of = {i["key"]: i["data"]["url"] for i in _collection(spec) if "url" in i["data"]}
    runs = {dry: _run(spec, fetcher, dry, hosts, limit) for dry in (False, True)}

    for dry_run, (result, fake, fetched, progress) in runs.items():
        # Every examined item lands in exactly one outcome.
        assert result.examined == (
            result.fixed + result.would_fix + result.still_unresolved + result.errors
        )
        # Exactly the eligible items, each fetched once, in walk order, up to the limit.
        assert fetched == [url_of[k] for k in expected]
        assert result.examined == len(expected)
        # progress is told once per examined item, with a running count.
        assert [p.examined for p in progress] == list(range(1, result.examined + 1))
        if dry_run:
            # A dry run never writes.
            assert fake.patches == [] and result.fixed == 0
        else:
            assert result.would_fix == 0
            assert [k for k, _ in fake.patches] == [
                k for k in expected if k in {pk for pk, _ in fake.patches}
            ]
            assert len(fake.patches) == result.fixed
            assert set(k for k, _ in fake.patches) <= set(expected)

    # The dry run predicts the live run, outcome for outcome.
    live, dry = runs[False][0], runs[True][0]
    assert dry.would_fix == live.fixed
    assert dry.still_unresolved == live.still_unresolved
    assert dry.errors == live.errors


def test_backfill_invariants_over_a_table_of_collections() -> None:
    """Table-driven (hypothesis is not a dev dependency): every collection shape
    x fetcher behaviour x host filter x limit, dry and live. One test id so the
    README's test count stays a count of behaviours, not of table rows."""
    checked = 0
    for spec, fetcher, hosts, limit in itertools.product(
        _SPECS,
        sorted(_FETCHERS),
        [None, {"h0.test"}, {"h1.test", "h2.test"}, {"H0.TEST"}],
        [None, -1, 0, 1, 3],
    ):
        norm = None if hosts is None else {h.lower() for h in hosts}
        try:
            _check_invariants(spec, fetcher, hosts if norm is None else norm, limit)
            if hosts is not None and hosts != norm:
                # The filter as the caller spelled it selects the same items.
                a = _run(spec, fetcher, False, hosts, limit)[0]
                b = _run(spec, fetcher, False, norm, limit)[0]
                assert a == b
        except AssertionError as e:
            raise AssertionError(
                f"spec={spec!r} fetcher={fetcher} hosts={hosts} limit={limit}: {e}"
            ) from e
        checked += 1
    assert checked == len(_SPECS) * len(_FETCHERS) * 4 * 5

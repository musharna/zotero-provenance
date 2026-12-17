"""Scale audit: many items, long inputs and deep nesting, judged by work and memory.

Nothing here reads a clock. Each bound is a COUNT the code under test can be
made to report -- HTTP requests served, bytes pulled off a response stream,
title fetches spent, rows written, bytes allocated (tracemalloc), or line events
executed inside difflib -- so a slow CI host cannot fail a test and a fast one
cannot hide a regression.

Every Zotero call goes through the real `ZoteroClient` over `httpx.MockTransport`
into `FakeZotero`, an in-memory stand-in for the Web API; every page fetch goes
through the real `build_fetch_client` (address guard included) with an injected
resolver, so nothing touches the network or a real library.

Tests marked `xfail(strict=True)` reproduce a defect that is still present, and
a fix turns each into an XPASS that fails the run until the marker goes. Each
runs its positive control as a plain `assert` and expresses the defect through
an exception NOTHING ELSE in the test can raise: `KnownDefect` (raised only by
`defect_unless`) or, for the JSON-depth cases, the `RecursionError` the code
under test leaks. A broken control raises `AssertionError`, which the marker
does not expect, so it is reported as a failure instead of hiding inside the
known bug.

The JSON-depth cases run the decode on a thread with a FIXED stack. On 3.14
the decoder's depth limit comes from the C stack, not a counter, so the same
input raised `RecursionError` under an 8 MiB stack and decoded to a plain
`ValueError` under an unlimited one -- CI's 3.14 job passed while 3.11 and 3.13
failed. A fixed stack makes the input mean the same thing on every interpreter,
and `test_the_deep_input_overflows_the_decoder_on_a_bounded_stack` holds that
premise so a runtime that stops overflowing fails loudly instead of XPASSing.
"""

from __future__ import annotations

import ipaddress
import json
import os
import resource
import subprocess
import sys
import threading
import tracemalloc
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from conftest import SCRIPTS_DIR, clean_env
from zotero_capture import capture as cap
from zotero_capture import health, opjournal, snapshot, staleness, title_fetcher
from zotero_capture.capture import MAX_REENRICH_PER_RUN, capture_message
from zotero_capture.claims import CLAIM_MAX_CHARS, CLAIMS_PER_URL, claim_for, record_claim
from zotero_capture.doi_gate import run_ghostcite
from zotero_capture.prune import prune
from zotero_capture.registry import resolve_pinned
from zotero_capture.sqlite_cache import (
    RETRY_QUEUE_MAX,
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    retry_queue_depth,
    retry_queue_entries,
)
from zotero_capture.url_processing import extract_urls
from zotero_capture.zotero_client import UNRESOLVED_TITLE_TAG, ZoteroClient

TODAY = date(2026, 12, 15)
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
PUBLIC_IP = ipaddress.ip_address("93.184.216.34")

# Far past the depth CPython's json decoder survives on an 8 MiB stack: about
# 1,000 levels on 3.11, about 10,000 on 3.13, and under 100,000 on 3.14, where
# the limit is the C stack itself. Measured on 3.14 at 64 MiB: 100,000 decodes,
# 1,000,000 does not -- hence a million, with every decode on STACK_BYTES.
DEEP_JSON = "[" * 1_000_000
STACK_BYTES = 8 * 1024 * 1024


class KnownDefect(Exception):
    """The recorded bug is still present. Raised by `defect_unless` and nothing else.

    Deliberately not an AssertionError: a strict xfail matching AssertionError
    cannot tell its own positive control failing from the defect it tracks.
    """


def defect_unless(holds: bool, detail: str) -> None:
    if not holds:
        raise KnownDefect(detail)


def _on_a_bounded_stack(fn):
    """fn() on a thread with a STACK_BYTES stack; its result, or its exception re-raised."""
    outcome: dict = {}

    def run() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as e:  # carried to the caller, re-raised below
            outcome["error"] = e

    previous = threading.stack_size(STACK_BYTES)
    try:
        worker = threading.Thread(target=run)
        worker.start()
    finally:
        threading.stack_size(previous)
    worker.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def _bounded_stack_rlimit() -> None:
    """preexec_fn: give a child process's main thread the same fixed stack."""
    _soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
    limit = STACK_BYTES if hard == resource.RLIM_INFINITY else min(STACK_BYTES, hard)
    resource.setrlimit(resource.RLIMIT_STACK, (limit, hard))


# --- an in-memory Zotero ------------------------------------------------------


class FakeZotero:
    """Enough of the Zotero Web API v3 for capture, prune and paging.

    Listings page by OFFSET and leave out trashed items, as Zotero does. That
    is the behaviour that makes a sweep which trashes as it walks step over
    items, so a fake that ignored it could not see the defect class at all.
    """

    PREFIX = "/groups/1"

    def __init__(self, *, post_status: int = 200) -> None:
        self.items: dict[str, dict] = {}
        self.post_status = post_status
        self.calls: list[tuple[str, str]] = []

    def seed(self, key: str, *, url: str, title: str, tags: list[str]) -> None:
        self.items[key] = {
            "version": 1,
            "data": {
                "key": key,
                "itemType": "webpage",
                "url": url,
                "title": title,
                "tags": [{"tag": t} for t in tags],
                "collections": ["COLL"],
            },
        }

    def count(self, method: str, prefix: str) -> int:
        return sum(1 for m, p in self.calls if m == method and p.startswith(prefix))

    def client(self) -> ZoteroClient:
        return ZoteroClient(
            api_key="test-key",
            library_id="1",
            library_type="group",
            web_sources_collection_key="COLL",
            transport=httpx.MockTransport(self._handle),
        )

    def _view(self, key: str) -> dict:
        item = self.items[key]
        return {"key": key, "version": item["version"], "data": item["data"]}

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(self.PREFIX)
        self.calls.append((request.method, path))
        if request.method == "POST" and path == "/items":
            if self.post_status >= 400:
                return httpx.Response(self.post_status, text="unavailable")
            out = {}
            for i, obj in enumerate(json.loads(request.content)):
                data = {k: v for k, v in obj.items() if k not in ("key", "version")}
                self.items[obj["key"]] = {"version": 1, "data": {**data, "key": obj["key"]}}
                out[str(i)] = {"key": obj["key"]}
            return httpx.Response(200, json={"successful": out, "failed": {}})
        if request.method == "GET" and path == "/collections/COLL/items/top":
            live = [self._view(k) for k, v in self.items.items() if not v["data"].get("deleted")]
            start = int(request.url.params["start"])
            limit = int(request.url.params["limit"])
            return httpx.Response(200, json=live[start : start + limit])
        if path.startswith("/items/"):
            key = path.split("/")[2]
            if key not in self.items:
                return httpx.Response(404, text="not found")
            item = self.items[key]
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json=self._view(key),
                    headers={"Last-Modified-Version": str(item["version"])},
                )
            if request.method == "PATCH":
                if request.headers.get("If-Unmodified-Since-Version") != str(item["version"]):
                    return httpx.Response(412, text="precondition failed")
                item["data"].update(json.loads(request.content))
                item["version"] += 1
                return httpx.Response(204)
        return httpx.Response(500, text=f"FakeZotero has no route for {request.method} {path}")


@pytest.fixture(autouse=True)
def _default_api_base(monkeypatch):
    # The client's base URL comes from this variable; a value inherited from the
    # machine would move every path out from under FakeZotero's prefix.
    monkeypatch.delenv("ZOTERO_API_BASE", raising=False)


def _capture(message: str, db: Path, zotero: ZoteroClient, fetcher) -> cap.CaptureResult:
    return capture_message(
        message=message,
        project_slug="scale",
        context=None,
        today=TODAY,
        db_path=db,
        zotero=zotero,
        title_fetcher=fetcher,
        now=NOW,
    )


class CountingFetcher:
    def __init__(self, title_for=lambda url: url) -> None:
        self.urls: list[str] = []
        self._title_for = title_for

    def __call__(self, url: str) -> str:
        self.urls.append(url)
        return self._title_for(url)


# --- many items: paging, sweeps and per-URL work --------------------------------


def test_the_collection_walk_costs_one_request_per_page_and_streams():
    zot = FakeZotero()
    for i in range(1_050):
        zot.seed(f"K{i:07d}", url=f"https://host{i}.org/p", title=f"t{i}", tags=[])
    client = zot.client()

    walk = client.iter_collection_items()
    first = next(walk)
    # Streaming, not accumulating: the first item is in hand after ONE page.
    assert first["key"] == "K0000000"
    assert zot.count("GET", "/collections/") == 1
    keys = [first["key"], *(item["key"] for item in walk)]

    assert keys == [f"K{i:07d}" for i in range(1_050)]
    assert zot.count("GET", "/collections/") == 11  # ten full pages and one short

    # A collection that is an exact multiple of the page size needs one more,
    # empty, page to learn that it ended -- and no more than that.
    exact = FakeZotero()
    for i in range(1_000):
        exact.seed(f"E{i:07d}", url=f"https://e{i}.org/p", title="t", tags=[])
    assert sum(1 for _ in exact.client().iter_collection_items()) == 1_000
    assert exact.count("GET", "/collections/") == 11


def test_prune_over_many_pages_trashes_every_excluded_item_exactly_once():
    """Every fifth item is junk, spread over three offset pages.

    Zotero drops a trashed item from the listing, so a walk that trashed as it
    went would shift the next page left and step over junk. Exact counts on
    both sides are the check: 50 trashed, 200 untouched, none examined twice.
    """
    zot = FakeZotero()
    junk = set()
    for i in range(250):
        url = f"https://cdn{i}.org/app.css" if i % 5 == 0 else f"https://site{i}.org/paper"
        if i % 5 == 0:
            junk.add(f"K{i:07d}")
        zot.seed(f"K{i:07d}", url=url, title=f"t{i}", tags=[])

    result = prune(zot.client(), sleep_s=0)

    assert result.examined == 250
    assert result.trashed == 50
    assert (result.skipped, result.errors) == (0, 0)
    trashed = {k for k, v in zot.items.items() if v["data"].get("deleted")}
    assert trashed == junk
    assert zot.count("PATCH", "/items/") == 50
    assert zot.count("GET", "/collections/") == 3


def test_capturing_many_new_urls_costs_one_title_fetch_and_one_post_each(tmp_db):
    init_db(tmp_db)
    zot = FakeZotero()
    urls = [f"https://source{i}.org/article/{i}" for i in range(150)]
    message = "\n".join(f"- Finding {i} is reported in {u} today." for i, u in enumerate(urls))
    fetcher = CountingFetcher(lambda url: f"Title {url}")

    result = _capture(message, tmp_db, zot.client(), fetcher)

    assert result.errors == []
    assert (result.urls_seen, result.urls_new, result.urls_recurring) == (150, 150, 0)
    assert fetcher.urls == urls
    assert zot.count("POST", "/items") == 150
    assert all(lookup_url(tmp_db, u)["zotero_key"] for u in urls)
    # Citing the same 150 again is recurring work only: no new item, no fetch.
    again = CountingFetcher()
    second = _capture(message, tmp_db, zot.client(), again)
    assert (second.urls_new, second.urls_recurring) == (0, 150)
    assert again.urls == []
    assert zot.count("POST", "/items") == 150


def test_reenrichment_spends_the_per_run_budget_and_no_more_across_many_urls(tmp_db):
    """150 recurring items whose titles never resolved: three fetches, not 150."""
    init_db(tmp_db)
    zot = FakeZotero()
    urls = [f"https://stubborn{i}.org/x" for i in range(150)]
    for i, url in enumerate(urls):
        key = f"R{i:07d}"
        zot.seed(key, url=url, title=url, tags=[UNRESOLVED_TITLE_TAG])
        insert_url(tmp_db, url, key, first_seen=date(2026, 1, 1))
    fetcher = CountingFetcher(lambda url: f"Recovered {url}")

    result = _capture(" ".join(f"see {u} ." for u in urls), tmp_db, zot.client(), fetcher)

    assert result.errors == []
    assert result.urls_recurring == 150
    assert fetcher.urls == urls[:MAX_REENRICH_PER_RUN]
    recovered = [k for k, v in zot.items.items() if v["data"]["title"].startswith("Recovered ")]
    assert recovered == [f"R{i:07d}" for i in range(MAX_REENRICH_PER_RUN)]
    # Every item still got its sighting tag; only the fetch was rationed.
    assert all(
        {"tag": f"seen:{TODAY.isoformat()}"} in v["data"]["tags"] for v in zot.items.values()
    )


def test_a_full_retry_queue_refuses_new_failures_and_reports_each_one(tmp_db):
    init_db(tmp_db)
    for i in range(RETRY_QUEUE_MAX - 2):
        assert enqueue_retry(
            tmp_db,
            url_canonical=f"https://queued{i}.org/x",
            project="scale",
            context=None,
            seen_date="2026-12-01",
            error="earlier",
            now="2026-12-01T00:00:00+00:00",
        )
    zot = FakeZotero(post_status=503)
    urls = [f"https://failing{i}.org/x" for i in range(5)]

    result = _capture(" ".join(f"see {u} ." for u in urls), tmp_db, zot.client(), CountingFetcher())

    assert retry_queue_depth(tmp_db) == RETRY_QUEUE_MAX
    by_code: dict[str, list[str]] = {}
    for failure in result.errors:
        by_code.setdefault(failure.code, []).append(failure.url)
    assert by_code == {"zotero_error": urls, "retry_queue_full": urls[2:]}
    # The two that fitted are the two that were queued, not some other two.
    queued = {e["url_canonical"] for e in retry_queue_entries(tmp_db)}
    assert queued >= set(urls[:2])
    assert queued.isdisjoint(urls[2:])


def test_claims_per_url_stop_at_the_cap_and_a_repeat_still_counts(tmp_db):
    init_db(tmp_db)
    url = "https://popular.org/paper"
    stored = [
        record_claim(
            tmp_db,
            url_canonical=url,
            claim=f"Reason number {i} for citing it.",
            project="scale",
            context="general",
            origin="assistant",
            now=f"2026-12-15T00:00:{i % 60:02d}+00:00",
        )
        for i in range(CLAIMS_PER_URL + 10)
    ]
    assert stored == [True] * CLAIMS_PER_URL + [False] * 10
    # At the cap, a claim already held is one link seen again, not a new one.
    assert record_claim(
        tmp_db,
        url_canonical=url,
        claim="Reason number 0 for citing it.",
        project="scale",
        context="general",
        origin="assistant",
        now="2026-12-15T01:00:00+00:00",
    )


def test_a_claim_from_a_megabyte_of_unbroken_prose_is_bounded():
    url = "https://middle.org/paper"
    words = "lorem " * 100_000
    message = f"{words}see {url} for it {words}"
    claim = claim_for(message, url)
    assert claim.endswith(" […]")
    assert len(claim) <= CLAIM_MAX_CHARS + len(" […]")
    assert claim.startswith("lorem lorem")
    # Positive control: an ordinary sentence comes back whole.
    assert claim_for(f"Intro. The data is at {url} today. Next.", url) == (
        f"The data is at {url} today."
    )


def test_thousands_of_mentions_collapse_to_one_url_each_in_first_seen_order():
    urls = [f"https://site{i}.org/page" for i in range(50)]
    message = " ".join(f"see {urls[j % 50]} ." for j in range(5_000))
    assert extract_urls(message) == urls


# --- long responses: what a reader pulls off the wire ---------------------------


class CountingStream(httpx.SyncByteStream):
    """A response body that records how much of it the client actually pulled."""

    def __init__(self, body: bytes, chunk: int = 65_536) -> None:
        self._body = body
        self._chunk = chunk
        self.served = 0

    def __iter__(self):
        for i in range(0, len(self._body), self._chunk):
            piece = self._body[i : i + self._chunk]
            self.served += len(piece)
            yield piece


def _fetch_client(routes: dict[str, tuple[str, CountingStream]]) -> httpx.Client:
    """The production fetch client over a mock transport, routed by Host."""

    def handle(request: httpx.Request) -> httpx.Response:
        host = request.headers["Host"].partition(":")[0]
        ctype, stream = routes[host]
        return httpx.Response(200, headers={"content-type": ctype}, stream=stream)

    return title_fetcher.build_fetch_client(
        transport=httpx.MockTransport(handle), resolve=lambda host: [PUBLIC_IP]
    )


def test_hash_page_stops_pulling_at_the_byte_cap_and_says_how_much_it_covered():
    cap_bytes = 200_000
    big = CountingStream(os.urandom(3 * cap_bytes), chunk=16_384)
    small_body = os.urandom(cap_bytes // 2)
    small = CountingStream(small_body, chunk=16_384)
    client = _fetch_client({"big.org": ("text/html", big), "small.org": ("text/html", small)})

    whole = snapshot.hash_page("https://small.org/x", client=client, max_bytes=cap_bytes)
    assert (whole.covers_bytes, whole.complete) == (len(small_body), True)
    assert small.served == len(small_body)

    cut = snapshot.hash_page("https://big.org/x", client=client, max_bytes=cap_bytes)
    assert (cut.covers_bytes, cut.complete) == (cap_bytes, False)
    assert big.served <= cap_bytes + 16_384
    assert sum(u.nbytes for u in cut.units) == cap_bytes


def test_the_unit_digester_records_nothing_rather_than_a_prefix_past_its_cap():
    body = os.urandom(64 * 1024)
    bounded = snapshot._ChunkDigester(max_units=10)
    roomy = snapshot._ChunkDigester()
    for i in range(0, len(body), 4096):
        bounded.update(body[i : i + 4096])
        roomy.update(body[i : i + 4096])
    assert bounded.finish() is None
    units = roomy.finish()
    assert len(units) > 10
    assert sum(u.nbytes for u in units) == len(body)


# --- deep nesting ------------------------------------------------------------------


def test_the_deep_input_overflows_the_decoder_on_a_bounded_stack():
    """The premise every JSON-depth xfail below rests on, held where it can fail.

    If a runtime ever decodes DEEP_JSON without overflowing, those xfails would
    XPASS for a reason that has nothing to do with the readers being fixed.
    """
    with pytest.raises(json.JSONDecodeError):
        _on_a_bounded_stack(lambda: json.loads("[" * 10))
    with pytest.raises(RecursionError):
        _on_a_bounded_stack(lambda: json.loads(DEEP_JSON))


def _nested_list(levels: int, url: str) -> str:
    """A bullet outline `levels` deep whose innermost item cites `url`."""
    lines = [f"{'  ' * i}- level {i}" for i in range(levels - 1)]
    lines.append(f"{'  ' * (levels - 1)}- the source is {url}")
    return "\n".join(lines)


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="a markdown list nested 10 deep halts markdown-it's block parse (maxNesting=20), "
    "dropping that URL and every citation after it in the message",
)
def test_a_deeply_nested_outline_does_not_drop_the_citations_after_it():
    before, deep, after = (
        "https://before.org/a",
        "https://deep.org/b",
        "https://after.org/c",
    )

    def message(levels: int) -> str:
        return (
            f"First, {before} matters.\n\n{_nested_list(levels, deep)}\n\nFinally, {after} too.\n"
        )

    # Positive control: nine levels is parsed whole.
    assert extract_urls(message(9)) == [before, deep, after]
    # One level more, and the outline and everything after it vanish.
    found = extract_urls(message(10))
    defect_unless(found == [before, deep, after], f"10 levels extracted only {found}")


def _health_lines(*middle: str) -> list[str]:
    recent = (NOW - timedelta(minutes=5)).isoformat()
    refusal = json.dumps({"ts": recent, "event": "stale-root-refused", "detail": "x"})
    return [refusal + "\n", *(m + "\n" for m in middle), refusal + "\n"]


def _evaluate(lines: list[str]) -> list[str]:
    return health.evaluate(lines, pinned_root=None, now=NOW, window=timedelta(hours=24))


@pytest.mark.xfail(
    strict=True,
    raises=RecursionError,
    reason="health._each catches only ValueError/TypeError, so one deeply nested log line "
    "raises RecursionError and blinds the whole health check",
)
def test_one_deeply_nested_log_line_does_not_blind_the_health_check():
    baseline = _evaluate(_health_lines("not json at all"))
    # Positive control: both refusals are reported around an ordinary bad line.
    assert len(baseline) == 1
    assert baseline[0].startswith("2 refusal(s) recorded in the last 24 hours")
    assert _on_a_bounded_stack(lambda: _evaluate(_health_lines(DEEP_JSON))) == baseline


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="the health CLI exits 3 with a RecursionError traceback, reporting nothing, "
    "when capture.log holds one deeply nested line",
)
def test_the_health_cli_reports_refusals_around_a_deeply_nested_line(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    env = {**clean_env(state), "PYTHONPATH": str(SCRIPTS_DIR)}
    cmd = [sys.executable, "-m", "zotero_capture.health_cli"]

    def run(middle: str) -> subprocess.CompletedProcess:
        recent = (datetime.now().astimezone() - timedelta(minutes=5)).isoformat()
        refusal = json.dumps({"ts": recent, "event": "stale-root-refused"})
        (state / "capture.log").write_text(f"{refusal}\n{middle}\n{refusal}\n")
        return subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            preexec_fn=_bounded_stack_rlimit,
        )

    control = run("not json at all")
    assert control.returncode == 0, control.stderr
    assert "2 refusal(s) recorded" in control.stdout
    deep = run(DEEP_JSON)
    reported = "2 refusal(s) recorded" in deep.stdout
    defect_unless(
        (deep.returncode, reported) == (0, True),
        f"exit {deep.returncode}: {deep.stderr.splitlines()[-1:]}",
    )


def _journal_line(event: str, op: str, **extra) -> str:
    record = {"event": event, "op_id": op, "command": "prune", "ts": "2026-12-15T00:00:00+0000"}
    return json.dumps({**record, **extra}) + "\n"


@pytest.mark.xfail(
    strict=True,
    raises=RecursionError,
    reason="opjournal.read_events catches only ValueError, so one deeply nested journal line "
    "raises RecursionError out of unfinished_operations (and the health check)",
)
def test_a_deeply_nested_journal_line_does_not_hide_an_interrupted_run(tmp_path):
    db = tmp_path / "url_index.db"
    path = opjournal.journal_path(db)
    good = _journal_line("start", "open-op", args="") + _journal_line("start", "done-op")
    good += _journal_line("end", "done-op")

    path.write_text(good + "{not json\n")
    control = opjournal.unfinished_operations(db)
    assert [op["op_id"] for op in control] == ["open-op"]

    path.write_text(good + DEEP_JSON + "\n")
    unfinished = _on_a_bounded_stack(lambda: opjournal.unfinished_operations(db))
    assert [op["op_id"] for op in unfinished] == ["open-op"]


@pytest.mark.xfail(
    strict=True,
    raises=RecursionError,
    reason="run_ghostcite catches only ValueError from json.loads, so deeply nested ghostcite "
    "output raises RecursionError instead of setting `unavailable`",
)
def test_deeply_nested_ghostcite_output_is_reported_unavailable():
    class Proc:
        returncode = 0
        stderr = ""

        def __init__(self, stdout: str) -> None:
            self.stdout = stdout

    clean = run_ghostcite(
        ["10.1234/abcd"],
        runner=lambda *a, **k: Proc('{"findings": [], "summary": {"with_doi": 1}}'),
    )
    assert (clean.unavailable, clean.checked, clean.findings) == ("", 1, [])

    deep = _on_a_bounded_stack(
        lambda: run_ghostcite(["10.1234/abcd"], runner=lambda *a, **k: Proc(DEEP_JSON))
    )
    assert deep.unavailable != ""
    assert deep.findings == []


@pytest.mark.xfail(
    strict=True,
    raises=RecursionError,
    reason="registry.resolve_pinned catches only OSError/ValueError, so a deeply nested "
    "installed_plugins.json raises RecursionError instead of (None, None)",
)
def test_a_deeply_nested_registry_resolves_to_unknown(tmp_path):
    root = tmp_path / "plugin-root"
    root.mkdir()
    registry = tmp_path / "installed_plugins.json"
    registry.write_text(
        json.dumps(
            {"version": 2, "plugins": {"zotero-provenance@mkt": [{"installPath": str(root)}]}}
        )
    )
    assert resolve_pinned(own_root=None, registry_path=registry) == (root.resolve(), None)

    registry.write_text(DEEP_JSON)
    resolved = _on_a_bounded_stack(lambda: resolve_pinned(own_root=None, registry_path=registry))
    assert resolved == (None, None)


@pytest.mark.xfail(
    strict=True,
    raises=RecursionError,
    reason="staleness.installed_version catches only OSError/ValueError, so a deeply nested "
    "plugin.json raises RecursionError out of capture_message and the message is lost",
)
def test_a_deeply_nested_manifest_is_unknown_and_capture_proceeds(tmp_path, tmp_db, monkeypatch):
    manifest = tmp_path / "plugin.json"
    monkeypatch.setenv("ZOTERO_PROVENANCE_INSTALLED_MANIFEST", str(manifest))
    # The suite stubs this for every test; this one needs the real reader.
    monkeypatch.setattr(cap, "installed_version", staleness.installed_version)
    init_db(tmp_db)
    zot = FakeZotero()

    manifest.write_text(json.dumps({"version": cap.__version__}))
    first = _capture("See https://one.org/a today.", tmp_db, zot.client(), CountingFetcher())
    assert (first.refused, first.urls_new) == (None, 1)

    manifest.write_text(DEEP_JSON)
    # Unreadable means UNKNOWN, which does not refuse: the message is captured.
    second = _on_a_bounded_stack(
        lambda: _capture("See https://two.org/b today.", tmp_db, zot.client(), CountingFetcher())
    )
    assert (second.refused, second.urls_new) == (None, 1)
    assert _on_a_bounded_stack(staleness.installed_version) == ""


# --- unbounded reads and superlinear work ---------------------------------------

_RESOLVER_CASES = {
    "doi": (
        "https://doi.org/10.1234/abcd",
        "doi.org",
        "application/json",
        b'{"title": "A DOI Title", "pad": "',
        b'"}',
        "A DOI Title",
    ),
    "github": (
        "https://github.com/owner/repo",
        "api.github.com",
        "application/json",
        b'{"full_name": "owner/repo", "description": "a repo", "pad": "',
        b'"}',
        "owner/repo: a repo",
    ),
    "pubmed": (
        "https://pubmed.ncbi.nlm.nih.gov/12345/",
        "eutils.ncbi.nlm.nih.gov",
        "application/json",
        b'{"result": {"12345": {"title": "A PubMed Title"}}, "pad": "',
        b'"}',
        "A PubMed Title",
    ),
    "arxiv": (
        "https://arxiv.org/abs/2101.00001",
        "export.arxiv.org",
        "application/atom+xml",
        b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>An arXiv Title</title>'
        b"</entry><!-- ",
        b" --></feed>",
        "An arXiv Title",
    ),
}


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="the DOI/arXiv/PubMed/GitHub resolvers read the whole API response with client.get, "
    "uncapped, while the HTML path stops at MAX_BYTES",
)
@pytest.mark.parametrize("case", sorted(_RESOLVER_CASES))
def test_identifier_resolvers_read_no_more_than_the_page_path_does(case):
    url, api_host, ctype, head, tail, title = _RESOLVER_CASES[case]
    ceiling = title_fetcher.MAX_BYTES + 65_536

    # Positive control 1: a normal-sized API answer resolves the title.
    small = CountingStream(head + tail)
    client = _fetch_client({api_host: (ctype, small)})
    assert title_fetcher.fetch_title(url, client=client) == title

    # Positive control 2: the ordinary page path stops reading at its ceiling.
    huge_page = CountingStream(b"<html><head><title>Page</title></head><body>" + b"x" * 8_000_000)
    client = _fetch_client({"pages.example-host.net": ("text/html", huge_page)})
    title_fetcher.fetch_title("https://pages.example-host.net/p", client=client)
    assert huge_page.served <= ceiling

    # The defect: eight megabytes of API answer are all read into memory.
    huge_api = CountingStream(head + b"a" * 8_000_000 + tail)
    client = _fetch_client({api_host: (ctype, huge_api)})
    title_fetcher.fetch_title(url, client=client)
    defect_unless(huge_api.served <= ceiling, f"pulled {huge_api.served} bytes > {ceiling}")


class _OpenerWork:
    """Wraps the title stop-condition pattern and counts the work it is asked for.

    `re` exposes no step counter, so the count is a LOWER BOUND derived from the
    pattern's own shape, `<title[^>]*>.*?</title>` with DOTALL. A backtracking
    engine that finds no match must, for every `<title` opener in the buffer,
    let the lazy `.*?` walk forward to the end of the buffer looking for a closer
    -- so a call costs at least the sum, over openers, of the bytes after each.
    Plus one pass over the buffer for the scan itself. The real search still
    runs; only the bookkeeping is added.
    """

    def __init__(self, real) -> None:
        self.real = real
        self.work = 0

    def search(self, buffer, *args):
        found = self.real.search(buffer, *args)
        data = bytes(buffer).lower()
        limit = found.start() if found else len(data)
        pos = data.find(b"<title")
        while 0 <= pos < limit:
            self.work += len(data) - pos
            pos = data.find(b"<title", pos + 1)
        self.work += len(data)
        return found


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="the title stop condition rb'<title[^>]*>.*?</title>' is quadratic in unclosed "
    "<title> openers, and one search runs past the 1 s budget, which is checked only "
    "between chunks",
)
def test_the_title_stop_condition_is_linear_in_the_bytes_received(monkeypatch):
    counter = _OpenerWork(title_fetcher._TITLE_BYTES_RE)
    monkeypatch.setattr(title_fetcher, "_TITLE_BYTES_RE", counter)

    prose = b"<p>" + b"Ordinary prose about the subject. " * 2_000 + b"</p>"
    normal = b"<html><head><title>Normal Page</title></head><body>" + prose + b"</body></html>"
    client = _fetch_client({"normal.org": ("text/html", CountingStream(normal))})
    assert title_fetcher.fetch_title("https://normal.org/a", client=client) == "Normal Page"
    assert 0 < counter.work <= 8 * len(normal)

    counter.work = 0
    hostile = b"<html><head>" + b"<title>" * 4_000
    client = _fetch_client({"hostile.org": ("text/html", CountingStream(hostile))})
    assert title_fetcher.fetch_title("https://hostile.org/a", client=client) == (
        "https://hostile.org/a"
    )
    defect_unless(
        counter.work <= 8 * len(hostile),
        f"{counter.work} byte visits for {len(hostile)} bytes received",
    )


def _difflib_line_events(fn):
    """(line events executed inside difflib while running fn, fn's result)."""
    count = 0

    def local(frame, event, arg):
        nonlocal count
        if event == "line":
            count += 1
        return local

    def tracer(frame, event, arg):
        return local if frame.f_code.co_filename.endswith("difflib.py") else None

    previous = sys.gettrace()
    sys.settrace(tracer)
    try:
        result = fn()
    finally:
        sys.settrace(previous)
    return count, result


def _two_identical_reads(body: bytes) -> tuple[snapshot.PageRead, int]:
    digester = snapshot._ChunkDigester()
    for i in range(0, len(body), 4096):
        digester.update(body[i : i + 4096])
    units = digester.finish()
    read = snapshot.PageRead(
        digest="d", final_url="https://x.org/", covers_bytes=len(body), complete=True, units=units
    )
    return read, len(units)


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="stable_digest aligns units with difflib.SequenceMatcher(autojunk=False), which is "
    "quadratic when a document repeats one unit, e.g. a zero-filled file up to the 32 MiB cap",
)
def test_stable_digest_work_grows_linearly_with_a_repetitive_document():
    size = 200 * 1024
    varied, n_varied = _two_identical_reads(os.urandom(size))
    work, stable = _difflib_line_events(lambda: snapshot.stable_digest(varied, varied))
    assert stable.covers_bytes == size
    assert work <= 50 * n_varied  # about 14 per unit, measured

    uniform, n_uniform = _two_identical_reads(b"\x00" * size)
    assert n_uniform == size // snapshot.CHUNK_MAX
    work, stable = _difflib_line_events(lambda: snapshot.stable_digest(uniform, uniform))
    assert stable.covers_bytes == size
    defect_unless(work <= 50 * n_uniform, f"{work} difflib line events for {n_uniform} units")


def _peak_bytes(fn) -> tuple[int, object]:
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        result = fn()
        return tracemalloc.get_traced_memory()[1], result
    finally:
        tracemalloc.stop()


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="opjournal.read_events loads the whole operations journal (read_text, splitlines, "
    "every event) on each health check; memory grows with the journal's age",
)
def test_reading_a_long_journal_for_interrupted_runs_takes_bounded_memory(tmp_path):
    db = tmp_path / "url_index.db"
    path = opjournal.journal_path(db)
    with path.open("w", encoding="utf-8") as fh:
        for op in range(4_000):
            fh.write(_journal_line("start", f"op{op}", args="limit=None", pid=1))
            for seq in range(1, 5):
                fh.write(
                    _journal_line(
                        "step",
                        f"op{op}",
                        seq=seq,
                        target=f"KEY{seq:05d}",
                        action="trash",
                        before={"url": f"https://junk{op}-{seq}.org/app.css"},
                    )
                )
                fh.write(_journal_line("outcome", f"op{op}", seq=seq, state="done", detail=""))
            if op != 1_234:
                fh.write(_journal_line("end", f"op{op}", steps=4, failed=None))
    assert path.stat().st_size > 5_000_000
    bound = 2 * 1024 * 1024

    # Positive control: the repo's own streaming reader holds this file in far
    # less than the bound, so the bound is not what is out of reach.
    def stream_it():
        with path.open("r", errors="replace") as handle:
            return health.evaluate(handle, pinned_root=None, now=NOW, window=timedelta(hours=24))

    streamed_peak, _ = _peak_bytes(stream_it)
    assert streamed_peak <= bound

    peak, unfinished = _peak_bytes(lambda: opjournal.unfinished_operations(db))
    assert [(op["op_id"], op["steps"]) for op in unfinished] == [("op1234", 4)]
    defect_unless(peak <= bound, f"peak {peak} bytes > {bound}")

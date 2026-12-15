"""Audit: idempotency, resume-after-crash, and retry paths that end in exhaustion.

Every Zotero call goes to `FakeLibrary`, an in-memory Zotero Web API behind
`httpx.MockTransport`, driven through the REAL `ZoteroClient`. So the request
shapes, the version headers and the error wrapping under test are the shipped
ones; only the server is fake. Nothing here opens a socket.

Tests marked `xfail(strict=True)` reproduce a defect in the current code. Each
holds a positive control (the neighbouring legitimate path still works) placed
BEFORE the defect assertion, so the test fails on the defect and on nothing
else; `raises=AssertionError` keeps a crash from passing as the expected miss.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import httpx
import pytest

import zotero_capture.capture as cap
from zotero_capture.capture import STALE_CLAIM_S, capture_message
from zotero_capture.drain import drain
from zotero_capture.opjournal import OperationJournal, journal_path, unfinished_operations
from zotero_capture.snapshot import MAX_PENALTY_S, PageRead, _HostPacer, _paced_fetch
from zotero_capture.sqlite_cache import (
    RETRY_MAX_ATTEMPTS,
    RETRY_QUEUE_MAX,
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    retry_queue_depth,
    retry_queue_entries,
)
from zotero_capture.zotero_client import ZoteroClient, ZoteroError

URL = "https://fixturehost.org/paper"
OTHER = "https://fixturehost.org/other"
COLLECTION = "COLL2345"
TODAY = date(2026, 5, 5)
T0 = datetime(2026, 5, 5, 12, 0, 0, tzinfo=timezone.utc)
LATER = T0 + timedelta(seconds=STALE_CLAIM_S + 1)


# --- a fake Zotero server ---------------------------------------------------


Fault = Callable[["FakeLibrary", httpx.Request], "httpx.Response | None"]


class FakeLibrary:
    """Just enough of the Zotero Web API v3 for the client's write paths.

    `fault`, when set, sees every request first. It returns None to let the
    request through, a Response to answer in place of the library, or raises
    to simulate the transport failing. It can call `serve` itself and then
    raise, which is a write that committed and whose response was lost.
    """

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.order: list[str] = []
        self.version = 0
        self.log: list[tuple[str, str]] = []
        self.fault: Fault | None = None

    # -- helpers for tests
    def seed(self, key: str, url: str, *, title: str = "T", tags=()) -> None:
        self.version += 1
        self.items[key] = {
            "version": self.version,
            "data": {
                "key": key,
                "itemType": "webpage",
                "url": url,
                "title": title,
                "tags": [{"tag": t} for t in tags],
                "collections": [COLLECTION],
                "extra": "",
            },
        }
        self.order.append(key)

    def calls(self, method: str, suffix: str = "") -> int:
        return sum(1 for m, p in self.log if m == method and p.endswith(suffix))

    def tags(self, key: str) -> list[str]:
        return sorted(t["tag"] for t in self.items[key]["data"]["tags"])

    def client(self) -> ZoteroClient:
        return ZoteroClient(
            api_key="test-key",
            library_id="1",
            library_type="group",
            web_sources_collection_key=COLLECTION,
            transport=httpx.MockTransport(self.handler),
        )

    # -- the transport
    def handler(self, request: httpx.Request) -> httpx.Response:
        self.log.append((request.method, request.url.path))
        if self.fault is not None:
            answer = self.fault(self, request)
            if answer is not None:
                return answer
        return self.serve(request)

    def serve(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split("/")
        assert parts[1:3] == ["groups", "1"], request.url.path
        rest = parts[3:]
        if rest == ["items"] and request.method == "POST":
            return self._post(json.loads(request.content))
        if rest[:1] == ["items"] and len(rest) == 2:
            key = rest[1]
            if request.method == "GET":
                return self._get(key)
            if request.method == "PATCH":
                return self._patch(key, request)
            if request.method == "DELETE":
                return self._delete(key, request)
        if rest == ["collections", COLLECTION, "items", "top"] and request.method == "GET":
            start = int(request.url.params["start"])
            limit = int(request.url.params["limit"])
            live = [k for k in self.order if not self.items[k]["data"].get("deleted")]
            page = [self._body(k) for k in live[start : start + limit]]
            return httpx.Response(200, json=page)
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    def _body(self, key: str) -> dict:
        item = self.items[key]
        return {"key": key, "version": item["version"], "data": dict(item["data"])}

    def _get(self, key: str) -> httpx.Response:
        if key not in self.items:
            return httpx.Response(404, text="Not found")
        return httpx.Response(
            200,
            json=self._body(key),
            headers={"Last-Modified-Version": str(self.items[key]["version"])},
        )

    def _post(self, payload: list[dict]) -> httpx.Response:
        successful, failed = {}, {}
        for i, obj in enumerate(payload):
            key = obj["key"]
            if key in self.items:
                failed[str(i)] = {"key": key, "code": 412, "message": "Item already exists"}
                continue
            self.version += 1
            data = {k: v for k, v in obj.items() if k != "version"}
            self.items[key] = {"version": self.version, "data": data}
            self.order.append(key)
            successful[str(i)] = {"key": key, "version": self.version}
        return httpx.Response(200, json={"successful": successful, "failed": failed})

    def _patch(self, key: str, request: httpx.Request) -> httpx.Response:
        if key not in self.items:
            return httpx.Response(404, text="Not found")
        if request.headers.get("If-Unmodified-Since-Version") != str(self.items[key]["version"]):
            return httpx.Response(412, text="Item has been modified")
        self.version += 1
        self.items[key]["data"].update(json.loads(request.content))
        self.items[key]["version"] = self.version
        return httpx.Response(204)

    def _delete(self, key: str, request: httpx.Request) -> httpx.Response:
        if key not in self.items:
            return httpx.Response(404, text="Not found")
        if request.headers.get("If-Unmodified-Since-Version") != str(self.items[key]["version"]):
            return httpx.Response(412, text="Item has been modified")
        del self.items[key]
        self.order.remove(key)
        return httpx.Response(204)


def _when(method: str, then: Callable[["FakeLibrary", httpx.Request], httpx.Response | None]):
    """A fault that fires only for one HTTP method."""

    def fault(lib: FakeLibrary, request: httpx.Request):
        return then(lib, request) if request.method == method else None

    return fault


def _timeout(lib: FakeLibrary, request: httpx.Request):
    raise httpx.ReadTimeout("timed out", request=request)


def _commit_then_timeout(lib: FakeLibrary, request: httpx.Request):
    lib.serve(request)
    raise httpx.ReadTimeout("response lost after commit", request=request)


@pytest.fixture(autouse=True)
def _default_api_base(monkeypatch):
    # The client builds its base URL from this; a developer's override must not
    # change which paths the fake library is asked for.
    monkeypatch.delenv("ZOTERO_API_BASE", raising=False)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "url_index.db"
    init_db(path)
    return path


def _capture(db: Path, zotero, *, now: datetime = T0, message: str = f"See {URL}", title="Title"):
    return capture_message(
        message=message,
        project_slug="proj",
        context="lit",
        today=TODAY,
        db_path=db,
        zotero=zotero,
        title_fetcher=title if callable(title) else (lambda _u: title),
        now=now,
    )


def _replayer(db: Path, zotero, now: datetime, counter: list[int] | None = None):
    """What scripts/drain_queue.py builds, with the clock pinned."""

    def replay(entry):
        if counter is not None:
            counter[0] += 1
        return capture_message(
            message=entry["url_canonical"],
            project_slug=entry["project"],
            context=entry["context"],
            today=date.fromisoformat(entry["seen_date"]),
            db_path=db,
            zotero=zotero,
            title_fetcher=lambda _u: "Title",
            origin="assistant",
            now=now,
        )

    return replay


def _fill_queue(db: Path) -> None:
    for i in range(RETRY_QUEUE_MAX):
        enqueue_retry(
            db,
            url_canonical=f"https://fixturehost.org/filler/{i}",
            project="proj",
            context=None,
            seen_date="2026-05-01",
            error="filler",
            now="2026-05-01T00:00:00+00:00",
        )


# --- ZoteroClient: the paged walk retries, then gives up loudly -------------


def test_a_timed_out_page_is_retried_once_and_yields_no_duplicates(monkeypatch) -> None:
    lib = FakeLibrary()
    for i in range(150):
        lib.seed(f"K{i:07d}", f"https://fixturehost.org/{i}")
    slept: list[float] = []
    monkeypatch.setattr("zotero_capture.zotero_client.time.sleep", slept.append)
    failed_once = []

    def fault(lib: FakeLibrary, request: httpx.Request):
        if request.url.params.get("start") == "100" and not failed_once:
            failed_once.append(1)
            raise httpx.ReadTimeout("page timed out", request=request)
        return None

    lib.fault = fault
    with lib.client() as z:
        keys = [item["key"] for item in z.iter_collection_items(limit=100)]

    assert keys == [f"K{i:07d}" for i in range(150)]
    assert slept == [1.0]
    assert lib.calls("GET", "/items/top") == 3  # start=0, start=100 (lost), start=100


def test_a_page_that_never_answers_raises_after_the_backoff_schedule(monkeypatch) -> None:
    lib = FakeLibrary()
    for i in range(150):
        lib.seed(f"K{i:07d}", f"https://fixturehost.org/{i}")
    slept: list[float] = []
    monkeypatch.setattr("zotero_capture.zotero_client.time.sleep", slept.append)

    def fault(lib: FakeLibrary, request: httpx.Request):
        if request.url.params.get("start") == "100":
            raise httpx.ConnectTimeout("no route", request=request)
        return None

    lib.fault = fault
    seen: list[str] = []
    with lib.client() as z:
        with pytest.raises(
            ZoteroError,
            match=r"^GET collection items at start=100 failed after 3 attempts: ConnectTimeout",
        ):
            for item in z.iter_collection_items(limit=100, attempts=3, retry_sleep_s=0.5):
                seen.append(item["key"])

    # Positive control: the first page was delivered whole before the failure.
    assert seen == [f"K{i:07d}" for i in range(100)]
    # Linear backoff between attempts, none after the last one.
    assert slept == [0.5, 1.0]
    assert lib.calls("GET", "/items/top") == 4


# --- ZoteroClient: add_tags under contention ---------------------------------


def test_add_tags_gives_up_after_three_lost_races_and_resolves_the_title_once() -> None:
    lib = FakeLibrary()
    lib.seed("ITEM2345", URL, title=URL, tags=["title:unresolved"])
    lib.fault = _when("PATCH", lambda lib, r: httpx.Response(412, text="moved"))
    resolved: list[str] = []

    def resolver(url: str) -> str:
        resolved.append(url)
        return "A Real Title"

    with lib.client() as z:
        with pytest.raises(ZoteroError) as exc:
            z.add_tags("ITEM2345", ["seen:2026-05-05"], title_resolver=resolver)

    assert str(exc.value) == (
        "PATCH /items/ITEM2345 kept losing to a concurrent write after 3 attempts"
    )
    assert lib.calls("GET", "/items/ITEM2345") == 3
    assert lib.calls("PATCH", "/items/ITEM2345") == 3
    assert resolved == [URL], "the live title fetch must be spent once per call, not per retry"
    assert lib.tags("ITEM2345") == ["title:unresolved"], "a lost race must write nothing"


def test_add_tags_wins_on_the_retry_and_keeps_the_concurrent_writers_tag() -> None:
    """Positive control for the exhaustion test above."""
    lib = FakeLibrary()
    lib.seed("ITEM2345", URL, title=URL, tags=["title:unresolved"])
    raced: list[int] = []

    def fault(lib: FakeLibrary, request: httpx.Request):
        if request.method == "PATCH" and not raced:
            raced.append(1)
            # Another session lands its own tag between our GET and our PATCH.
            lib.items["ITEM2345"]["data"]["tags"].append({"tag": "seen:2026-05-04"})
            lib.version += 1
            lib.items["ITEM2345"]["version"] = lib.version
        return None

    lib.fault = fault
    with lib.client() as z:
        assert z.add_tags("ITEM2345", ["seen:2026-05-05"], title_resolver=lambda u: "Real") is True

    assert lib.tags("ITEM2345") == ["seen:2026-05-04", "seen:2026-05-05"]
    assert lib.items["ITEM2345"]["data"]["title"] == "Real"
    assert lib.calls("PATCH", "/items/ITEM2345") == 2


# --- ZoteroClient: the same write twice --------------------------------------


def test_add_tags_twice_writes_once() -> None:
    lib = FakeLibrary()
    lib.seed("ITEM2345", URL, tags=["context:lit"])
    with lib.client() as z:
        first = z.add_tags("ITEM2345", ["seen:2026-05-05", "context:lit"])
        version_after_first = lib.items["ITEM2345"]["version"]
        second = z.add_tags("ITEM2345", ["seen:2026-05-05", "context:lit"])

    assert (first, second) == (True, False)
    assert lib.calls("PATCH") == 1
    assert lib.items["ITEM2345"]["version"] == version_after_first
    assert lib.tags("ITEM2345") == ["context:lit", "seen:2026-05-05"]


def test_recording_a_hash_twice_keeps_one_hash_line_and_the_users_notes() -> None:
    lib = FakeLibrary()
    lib.seed("ITEM2345", URL)
    lib.items["ITEM2345"]["data"]["extra"] = "my note\nContent-SHA256: old"
    with lib.client() as z:
        assert z.record_content_hash("ITEM2345", "abc", expect_url=URL) is True
        assert z.record_content_hash("ITEM2345", "abc", expect_url=URL) is True
        assert lib.items["ITEM2345"]["data"]["extra"] == "my note\nContent-SHA256: abc"
        assert z.record_content_hash("ITEM2345", "def", expect_url=URL) is True

    assert lib.items["ITEM2345"]["data"]["extra"] == "my note\nContent-SHA256: def"


def test_trashing_twice_reports_done_both_times_and_deleting_twice_reports_gone() -> None:
    lib = FakeLibrary()
    lib.seed("ITEM2345", URL)
    lib.seed("GONE2345", OTHER)
    with lib.client() as z:
        assert z.trash_item("ITEM2345", expect_url=URL) is True
        assert z.trash_item("ITEM2345", expect_url=URL) is True
        assert lib.items["ITEM2345"]["data"]["deleted"] == 1
        assert z.delete_item("GONE2345") is True
        assert z.delete_item("GONE2345") is False

    assert "GONE2345" not in lib.items
    assert lib.calls("DELETE") == 1


def test_posting_the_same_key_twice_is_refused_not_duplicated() -> None:
    lib = FakeLibrary()
    with lib.client() as z:
        kwargs = dict(
            url_canonical=URL,
            title="T",
            access_date="2026-05-05",
            tags=["seen:2026-05-05"],
            item_key="ABCD2345",
        )
        assert z.post_webpage_item(**kwargs) == "ABCD2345"
        with pytest.raises(ZoteroError, match=r"^POST /items had failed entries: .*'code': 412"):
            z.post_webpage_item(**kwargs)

    assert list(lib.items) == ["ABCD2345"]


# --- capture: the same message twice -----------------------------------------


def test_capturing_the_same_message_twice_creates_one_item(db: Path) -> None:
    lib = FakeLibrary()
    with lib.client() as z:
        first = _capture(db, z)
        key = lookup_url(db, URL)["zotero_key"]
        second = _capture(db, z, now=T0 + timedelta(minutes=5))

    assert (first.urls_new, first.urls_recurring, first.errors) == (1, 0, [])
    assert (second.urls_new, second.urls_recurring, second.errors) == (0, 1, [])
    assert list(lib.items) == [key]
    assert lib.calls("POST") == 1
    assert lib.tags(key) == [
        "context:lit",
        "domain:fixturehost.org",
        "project:proj",
        "seen:2026-05-05",
    ]
    assert retry_queue_depth(db) == 0


# --- capture: a crash mid-way, then the resume ------------------------------


def test_a_post_that_committed_and_lost_its_response_is_settled_by_the_drain(db: Path) -> None:
    lib = FakeLibrary()
    lib.fault = _when("POST", _commit_then_timeout)
    with lib.client() as z:
        first = _capture(db, z)
    pending = lookup_url(db, URL)["pending_key"]

    assert [(e.code, e.message) for e in first.errors] == [
        ("unexpected", "response lost after commit")
    ]
    assert list(lib.items) == [pending], "the fake must have committed the item"
    assert lookup_url(db, URL)["zotero_key"] == "", "the claim stays: the POST went out"
    [entry] = retry_queue_entries(db)
    assert (entry["attempts"], entry["last_error"], entry["seen_date"]) == (
        1,
        "interrupted after the POST was issued",
        "2026-05-05",
    )

    lib.fault = None
    with lib.client() as z:
        result = drain(db, replay=_replayer(db, z, LATER))

    assert result.recovered_urls == [URL]
    assert lib.calls("POST") == 1, "a committed item was posted a second time"
    assert list(lib.items) == [pending]
    assert lookup_url(db, URL)["zotero_key"] == pending
    assert retry_queue_depth(db) == 0


def test_a_post_that_never_committed_is_posted_once_more_by_the_drain(db: Path) -> None:
    lib = FakeLibrary()
    lib.fault = _when("POST", _timeout)
    with lib.client() as z:
        _capture(db, z)
    first_key = lookup_url(db, URL)["pending_key"]
    assert lib.items == {}

    lib.fault = None
    with lib.client() as z:
        result = drain(db, replay=_replayer(db, z, LATER))

    row = lookup_url(db, URL)
    assert result.recovered_urls == [URL]
    assert lib.calls("GET", f"/items/{first_key}") == 1, "recovery must ask before reposting"
    assert lib.calls("POST") == 2
    assert list(lib.items) == [row["zotero_key"]]
    assert row["zotero_key"] != first_key, "the released claim's key was reused"
    assert retry_queue_depth(db) == 0


def test_a_drain_inside_the_claim_window_defers_without_spending_an_attempt(db: Path) -> None:
    lib = FakeLibrary()
    lib.fault = _when("POST", _timeout)
    with lib.client() as z:
        _capture(db, z)
    lib.fault = None
    requests_before = len(lib.log)

    with lib.client() as z:
        early = drain(db, replay=_replayer(db, z, T0 + timedelta(seconds=10)))
    assert early.still_failing_urls == [URL]
    assert len(lib.log) == requests_before, "a claim inside its window was questioned"
    assert retry_queue_entries(db)[0]["attempts"] == 1

    # Positive control: once the window has passed, the same entry recovers.
    with lib.client() as z:
        late = drain(db, replay=_replayer(db, z, LATER))
    assert late.recovered_urls == [URL]
    assert retry_queue_depth(db) == 0


def test_an_interrupt_before_the_post_releases_the_claim_and_queues_nothing(db: Path) -> None:
    lib = FakeLibrary()

    def interrupted(_url: str) -> str:
        raise KeyboardInterrupt

    with lib.client() as z:
        with pytest.raises(KeyboardInterrupt):
            _capture(db, z, title=interrupted)
    assert lookup_url(db, URL) is None
    assert retry_queue_depth(db) == 0
    assert lib.log == []

    # The resume: an ordinary re-run creates exactly one item.
    with lib.client() as z:
        again = _capture(db, z)
    assert (again.urls_new, again.errors) == (1, [])
    assert list(lib.items) == [lookup_url(db, URL)["zotero_key"]]


def test_a_crash_on_the_second_url_does_not_repost_the_first_on_resume(db: Path) -> None:
    lib = FakeLibrary()
    message = f"See {URL} and {OTHER}"

    def kill_on_other(lib: FakeLibrary, request: httpx.Request):
        if request.method == "POST" and json.loads(request.content)[0]["url"] == OTHER:
            lib.serve(request)
            raise KeyboardInterrupt  # SIGINT after the bytes left
        return None

    lib.fault = kill_on_other
    with lib.client() as z:
        with pytest.raises(KeyboardInterrupt):
            _capture(db, z, message=message)
    first_key = lookup_url(db, URL)["zotero_key"]
    other_pending = lookup_url(db, OTHER)["pending_key"]
    assert first_key and lookup_url(db, OTHER)["zotero_key"] == ""
    assert [e["url_canonical"] for e in retry_queue_entries(db)] == [OTHER]

    lib.fault = None
    with lib.client() as z:
        resumed = _capture(db, z, message=message, now=LATER)

    assert (resumed.urls_new, resumed.urls_recurring, resumed.errors) == (0, 2, [])
    assert lib.calls("POST") == 2
    assert sorted(lib.items) == sorted([first_key, other_pending])
    assert lookup_url(db, OTHER)["zotero_key"] == other_pending


def test_draining_twice_replays_nothing_the_second_time(db: Path) -> None:
    lib = FakeLibrary()
    lib.fault = _when("POST", _timeout)
    with lib.client() as z:
        _capture(db, z)
    lib.fault = None
    replays = [0]
    with lib.client() as z:
        first = drain(db, replay=_replayer(db, z, LATER, replays))
        second = drain(db, replay=_replayer(db, z, LATER, replays))

    assert (first.examined, first.recovered) == (1, 1)
    assert (second.examined, second.recovered) == (0, 0)
    assert replays == [1]
    assert len(lib.items) == 1


# --- snapshot pacer: backoff saturates and decays -----------------------------


def test_backoff_doubles_to_the_cap_and_decays_back_to_nothing() -> None:
    clock = [0.0]
    pacer = _HostPacer(0.0, sleeper=lambda s: None, monotonic=lambda: clock[0])
    url = "https://throttled.example/x"

    def throttled(u: str, max_bytes: int) -> PageRead:
        request = httpx.Request("GET", u)
        raise httpx.HTTPStatusError(
            "429", request=request, response=httpx.Response(429, request=request)
        )

    def ok(u: str, max_bytes: int) -> PageRead:
        return PageRead(digest="D", final_url=u, covers_bytes=1, complete=True)

    grown = []
    for _ in range(10):
        with pytest.raises(httpx.HTTPStatusError):
            _paced_fetch(pacer, throttled, url, 0)
        grown.append(pacer.interval_for(url))
    assert grown == [
        1.0,
        2.0,
        4.0,
        8.0,
        16.0,
        32.0,
        64.0,
        MAX_PENALTY_S,
        MAX_PENALTY_S,
        MAX_PENALTY_S,
    ]
    # Positive control: another host was never slowed.
    assert pacer.interval_for("https://calm.example/") == 0.0

    decayed = []
    for _ in range(8):
        _paced_fetch(pacer, ok, url, 0)
        decayed.append(pacer.interval_for(url))
    assert decayed == [60.0, 30.0, 15.0, 7.5, 3.75, 1.875, 0.9375, 0.0]


@pytest.mark.parametrize(
    ("header", "penalty"),
    [
        ("5", 5.0),
        ("86400", MAX_PENALTY_S),
        ("-3", 1.0),
        ("nan", 1.0),
        ("Wed, 21 Oct 2026 07:28:00 GMT", 1.0),
    ],
)
def test_retry_after_is_obeyed_capped_or_ignored(header: str, penalty: float) -> None:
    pacer = _HostPacer(0.0, sleeper=lambda s: None, monotonic=lambda: 0.0)
    url = "https://throttled.example/x"

    def throttled(u: str, max_bytes: int) -> PageRead:
        request = httpx.Request("GET", u)
        response = httpx.Response(429, request=request, headers={"Retry-After": header})
        raise httpx.HTTPStatusError("429", request=request, response=response)

    with pytest.raises(httpx.HTTPStatusError):
        _paced_fetch(pacer, throttled, url, 0)
    assert pacer.interval_for(url) == penalty


# --- defects, each reproduced -------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="one failed POST is queued twice, so it spends 2 of the RETRY_MAX_ATTEMPTS attempts",
)
def test_one_failed_post_counts_one_attempt(db: Path) -> None:
    lib = FakeLibrary()
    # Positive control: a failure on the recurring path counts exactly one.
    lib.seed("ITEM2345", OTHER)
    insert_url(db, OTHER, "ITEM2345", date(2026, 5, 1))
    lib.fault = _when("PATCH", lambda lib, r: httpx.Response(500, text="boom"))
    with lib.client() as z:
        _capture(db, z, message=f"See {OTHER}")
    assert [(e["url_canonical"], e["attempts"]) for e in retry_queue_entries(db)] == [(OTHER, 1)]

    lib.fault = _when("POST", lambda lib, r: httpx.Response(500, text="boom"))
    with lib.client() as z:
        result = _capture(db, z)
    assert [e.code for e in result.errors] == ["zotero_error"]
    attempts = {e["url_canonical"]: e["attempts"] for e in retry_queue_entries(db)}
    assert attempts == {OTHER: 1, URL: 1}, attempts


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="a URL whose POST keeps failing is abandoned after 3 POSTs, not RETRY_MAX_ATTEMPTS",
)
def test_a_failing_post_gets_the_full_attempt_budget_before_it_is_abandoned(db: Path) -> None:
    lib = FakeLibrary()
    lib.fault = _when("POST", lambda lib, r: httpx.Response(500, text="boom"))
    with lib.client() as z:
        _capture(db, z)
        abandoned_on = None
        for i in range(1, RETRY_MAX_ATTEMPTS + 3):
            result = drain(
                db, replay=_replayer(db, z, T0 + i * timedelta(seconds=STALE_CLAIM_S + 1))
            )
            if result.abandoned_urls:
                abandoned_on = i
                break

    # Positive control: the bound is enforced at all.
    assert abandoned_on is not None and retry_queue_depth(db) == 0
    assert lib.calls("POST") == RETRY_MAX_ATTEMPTS, lib.calls("POST")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="a full queue silently drops a URL whose POST timed out after it was issued",
)
def test_overflow_after_an_issued_post_times_out_is_reported(db: Path, tmp_path: Path) -> None:
    # Positive control: the same overflow on a ZoteroError IS reported.
    control = tmp_path / "control.db"
    init_db(control)
    _fill_queue(control)
    lib = FakeLibrary()
    lib.fault = _when("POST", lambda lib, r: httpx.Response(500, text="boom"))
    with lib.client() as z:
        reported = _capture(control, z)
    assert [e.code for e in reported.errors] == ["zotero_error", "retry_queue_full"]

    _fill_queue(db)
    lib = FakeLibrary()
    lib.fault = _when("POST", _timeout)
    with lib.client() as z:
        result = _capture(db, z)
    assert URL not in {e["url_canonical"] for e in retry_queue_entries(db)}
    assert [e.code for e in result.errors] == ["unexpected", "retry_queue_full"], result.errors


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="drain dequeues and reports as recovered a replay that capture refused",
)
def test_a_refused_replay_is_not_reported_as_recovered(db: Path, monkeypatch) -> None:
    lib = FakeLibrary()
    for url in (OTHER, URL):
        enqueue_retry(
            db,
            url_canonical=url,
            project="proj",
            context="lit",
            seen_date="2026-05-05",
            error="simulated 500",
            now="2026-05-05T00:00:00+00:00",
        )
    # Positive control: a replay that writes is a recovery.
    with lib.client() as z:
        ok = drain(db, replay=_replayer(db, z, T0), limit=1)
    assert ok.recovered_urls == [OTHER] and lib.calls("POST") == 1

    # The session's plugin is now stale, so capture refuses to write anything.
    monkeypatch.setattr(cap, "installed_version", lambda: "99.0.0")
    with lib.client() as z:
        result = drain(db, replay=_replayer(db, z, T0))
    assert lib.calls("POST") == 1, "the refused replay wrote"
    assert result.recovered_urls == [], "nothing was written, yet the drain says recovered"
    assert [e["url_canonical"] for e in retry_queue_entries(db)] == [URL]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="a Zotero timeout on a recurring URL's tag write is neither applied nor queued",
)
def test_a_timed_out_tag_write_is_queued_like_a_rejected_one(db: Path, tmp_path: Path) -> None:
    # Positive control: a 412-exhausted tag write (a ZoteroError) is queued.
    control = tmp_path / "control.db"
    init_db(control)
    insert_url(control, URL, "ITEM2345", date(2026, 5, 1))
    lib = FakeLibrary()
    lib.seed("ITEM2345", URL)
    lib.fault = _when("PATCH", lambda lib, r: httpx.Response(412, text="moved"))
    with lib.client() as z:
        _capture(control, z)
    assert [(e["url_canonical"], e["attempts"]) for e in retry_queue_entries(control)] == [(URL, 1)]

    insert_url(db, URL, "ITEM2345", date(2026, 5, 1))
    lib = FakeLibrary()
    lib.seed("ITEM2345", URL)
    lib.fault = _when("PATCH", _timeout)
    with lib.client() as z:
        result = _capture(db, z)
    assert [(e.code, e.message) for e in result.errors] == [("unexpected", "timed out")]
    assert lib.tags("ITEM2345") == [], "the sighting was not written"
    assert [(e["url_canonical"], e["attempts"]) for e in retry_queue_entries(db)] == [(URL, 1)]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="a queued URL whose replay keeps timing out is retried forever, never abandoned",
)
def test_a_replay_that_keeps_timing_out_is_abandoned_at_the_bound(db: Path, tmp_path: Path) -> None:
    def run(path: Path, fault) -> tuple[int, list[str]]:
        insert_url(path, URL, "ITEM2345", date(2026, 5, 1))
        enqueue_retry(
            path,
            url_canonical=URL,
            project="proj",
            context="lit",
            seen_date="2026-05-05",
            error="first failure",
            now="2026-05-05T00:00:00+00:00",
        )
        lib = FakeLibrary()
        lib.seed("ITEM2345", URL)
        lib.fault = _when("PATCH", fault)
        replays = [0]
        abandoned: list[str] = []
        with lib.client() as z:
            for _ in range(RETRY_MAX_ATTEMPTS + 3):
                abandoned += drain(path, replay=_replayer(path, z, T0, replays)).abandoned_urls
        return replays[0], abandoned

    # Positive control: a replay failing with a 500 is given up on at the bound.
    control = tmp_path / "control.db"
    init_db(control)
    assert run(control, lambda lib, r: httpx.Response(500, text="boom")) == (
        RETRY_MAX_ATTEMPTS - 1,
        [URL],
    )

    replays, abandoned = run(db, _timeout)
    assert abandoned == [URL], f"still queued after {replays} replays"
    assert replays == RETRY_MAX_ATTEMPTS - 1


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="a torn journal tail swallows the next run's start record, hiding its interruption",
)
def test_a_torn_tail_does_not_hide_the_next_interrupted_run(tmp_path: Path) -> None:
    def interrupted_run(db: Path) -> OperationJournal:
        journal = OperationJournal(db, "repair")
        journal.__enter__()
        journal.step(target="ITEM2345", action="rewrite", before={"url": URL})
        return journal  # SIGKILL: __exit__ never runs

    # Positive control: on a clean journal the interrupted run is reported.
    clean = tmp_path / "clean" / "index.db"
    control = interrupted_run(clean)
    assert [(o["op_id"], o["steps"], o["last_target"]) for o in unfinished_operations(clean)] == [
        (control.op_id, 1, "ITEM2345")
    ]

    # A previous run was killed mid-write: its last line has no newline.
    torn = tmp_path / "torn" / "index.db"
    journal_path(torn).parent.mkdir(parents=True)
    journal_path(torn).write_text(
        '{"event": "step", "op_id": "dead", "target": "K', encoding="utf-8"
    )
    journal = interrupted_run(torn)
    assert [(o["op_id"], o["steps"], o["last_target"]) for o in unfinished_operations(torn)] == [
        (journal.op_id, 1, "ITEM2345")
    ]

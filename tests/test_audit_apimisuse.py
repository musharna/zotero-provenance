"""API-misuse audit: calls in the wrong order, twice, with the wrong types, after close.

The question for each case is whether a caller who gets the API wrong is told so
clearly, or whether the mistake is written into the library, the index or the
journal and read back later as truth.

Every Zotero call goes to `FakeZotero` through httpx's MockTransport, so the
real `ZoteroClient` code builds and sends each request and nothing leaves the
process. No test writes to a real library.

Strict xfails are reproduced defects. Each one runs its positive control before
the assertion that fails, and each is `raises=AssertionError`, so a crash for an
unrelated reason is reported as a failure rather than counted as the bug.
"""

from __future__ import annotations

import json
import re
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from conftest import KnownDefect, known_defect

from zotero_capture.capture import STALE_CLAIM_S, capture_message
from zotero_capture.opjournal import OperationJournal, read_events, unfinished_operations
from zotero_capture.prune import prune
from zotero_capture.sqlite_cache import (
    _connect,
    dequeue_retry,
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    peek_pending_tags,
    queue_pending_tags,
    release_url,
    reserve_url,
    retry_queue_entries,
    row_for_url,
    set_content_hash,
    set_fetch_outcome,
    set_zotero_key,
    update_last_seen,
)
from zotero_capture.url_move import move_url
from zotero_capture.url_processing import is_excluded
from zotero_capture.zotero_client import ZoteroClient

URL = "https://fixturehost.org/paper"
URL_B = "https://fixturehost.org/other"
COLLECTION = "COLL2345"
KEY = "AAAA2222"
TODAY = date(2026, 12, 15)


class FakeZotero:
    """A minimal Zotero Web API v3 for one group library, held in memory.

    Enough of the API to drive the real client: GET/PATCH one item with
    optimistic versioning, POST items under a client-chosen key, and list a
    collection's top-level items. `fail_posts` makes the next N POSTs answer 500
    after the request has been sent, which is the "issued, outcome unknown" case
    the reservation protocol exists for.
    """

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.versions: dict[str, int] = {}
        self.requests: list[tuple[str, str]] = []
        self.posted: list[dict] = []
        self.fail_posts = 0
        self.interrupt_on_patch = False

    def add(self, key: str, data: dict) -> None:
        self.items[key] = dict(data)
        self.versions[key] = 1

    def tags(self, key: str) -> list[str]:
        return sorted(t["tag"] for t in self.items[key].get("tags", []))

    def client(self) -> ZoteroClient:
        return ZoteroClient(
            api_key="fake",
            library_id="0000",
            library_type="group",
            web_sources_collection_key=COLLECTION,
            transport=httpx.MockTransport(self.handler),
        )

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.requests.append((req.method, path))
        prefix = "/groups/0000"
        assert path.startswith(prefix), path
        path = path[len(prefix) :]

        if req.method == "GET" and path == f"/collections/{COLLECTION}/items/top":
            start = int(req.url.params.get("start", "0"))
            limit = int(req.url.params.get("limit", "100"))
            page = [
                {"key": k, "version": self.versions[k], "data": d}
                for k, d in sorted(self.items.items())
                if not d.get("deleted")
            ][start : start + limit]
            return httpx.Response(200, json=page)

        m = re.fullmatch(r"/items/([A-Z0-9]{8})", path)
        if m and req.method == "GET":
            key = m.group(1)
            if key not in self.items:
                return httpx.Response(404, text="Not found")
            v = self.versions[key]
            return httpx.Response(
                200,
                json={"key": key, "version": v, "data": self.items[key]},
                headers={"Last-Modified-Version": str(v)},
            )
        if m and req.method == "PATCH":
            key = m.group(1)
            if self.interrupt_on_patch:
                # A signal landing while the write is in flight: not an
                # Exception, so no per-item handler in the pass catches it.
                raise KeyboardInterrupt("killed mid-pass")
            if key not in self.items:
                return httpx.Response(404, text="Not found")
            if req.headers.get("If-Unmodified-Since-Version") != str(self.versions[key]):
                return httpx.Response(412, text="Precondition failed")
            self.items[key].update(json.loads(req.content))
            self.versions[key] += 1
            return httpx.Response(204)

        if req.method == "POST" and path == "/items":
            body = json.loads(req.content)
            if self.fail_posts:
                self.fail_posts -= 1
                return httpx.Response(500, text="Internal Server Error")
            successful = {}
            for i, obj in enumerate(body):
                self.posted.append(obj)
                data = {k: v for k, v in obj.items() if k not in ("key", "version")}
                self.add(obj["key"], data)
                successful[str(i)] = {"key": obj["key"], "version": 1}
            return httpx.Response(200, json={"successful": successful, "failed": {}})

        return httpx.Response(400, text=f"unhandled {req.method} {path}")


def _item(url: str = URL, *, title: str = "A real title", tags=("seen:2026-01-01",)) -> dict:
    return {
        "itemType": "webpage",
        "url": url,
        "title": title,
        "tags": [{"tag": t} for t in tags],
        "collections": [COLLECTION],
    }


def _capture(db: Path, z: ZoteroClient, message: str, **kw):
    args = dict(
        message=message,
        project_slug="home",
        context=None,
        today=TODAY,
        db_path=db,
        zotero=z,
        title_fetcher=lambda url: "A fetched title",
    )
    args.update(kw)
    return capture_message(**args)


# --------------------------------------------------------------------------
# After close, and twice
# --------------------------------------------------------------------------


def test_a_closed_client_refuses_clearly_and_sends_nothing() -> None:
    fake = FakeZotero()
    fake.add(KEY, _item())
    client = fake.client()

    # Positive control: the open client reads and writes.
    assert client.item_exists(KEY) is True
    assert client.add_tags(KEY, ["context:general"]) is True
    assert fake.tags(KEY) == ["context:general", "seen:2026-01-01"]
    sent = len(fake.requests)

    client.close()
    client.close()  # closing twice is not an error

    for call in (
        lambda: client.item_exists(KEY),
        lambda: client.add_tags(KEY, ["project:home"]),
        lambda: client.trash_item(KEY),
        lambda: client.post_webpage_item(
            url_canonical=URL_B, title="t", access_date="2026-12-15", tags=["x:y"]
        ),
    ):
        with pytest.raises(RuntimeError, match=r"client has been closed"):
            call()
    assert len(fake.requests) == sent, "a closed client must not reach the transport"
    assert fake.tags(KEY) == ["context:general", "seen:2026-01-01"]
    assert fake.items[KEY].get("deleted") is None

    # The context-manager form closes on exit, and says so the same way.
    with fake.client() as scoped:
        assert scoped.item_exists(KEY) is True
    with pytest.raises(RuntimeError, match=r"client has been closed"):
        scoped.item_exists(KEY)


def test_capturing_the_same_message_twice_creates_one_item_and_writes_once(tmp_db: Path) -> None:
    fake = FakeZotero()
    with fake.client() as z:
        first = _capture(tmp_db, z, f"See {URL} for details.")
        second = _capture(tmp_db, z, f"See {URL} for details.")

    assert (first.urls_new, first.urls_recurring, first.errors) == (1, 0, [])
    assert (second.urls_new, second.urls_recurring, second.errors) == (0, 1, [])
    assert len(fake.posted) == 1
    (key,) = fake.items
    assert fake.tags(key) == [
        "context:general",
        "domain:fixturehost.org",
        "project:home",
        "seen:2026-12-15",
    ]
    # The second capture read the item and found nothing missing: no PATCH.
    assert [m for m, _ in fake.requests] == ["POST", "GET"]
    assert fake.versions[key] == 1
    assert lookup_url(tmp_db, URL)["zotero_key"] == key


# --------------------------------------------------------------------------
# The reservation protocol, called out of order
# --------------------------------------------------------------------------


def test_reservation_calls_out_of_order_are_refused_and_change_nothing(tmp_db: Path) -> None:
    init_db(tmp_db)

    # Completing a claim that was never taken.
    assert set_zotero_key(tmp_db, URL, KEY, pending_key="PEND2222") is False
    assert set_zotero_key(tmp_db, URL, KEY) is False
    assert lookup_url(tmp_db, URL) is None

    # Releasing a claim that was never taken.
    assert release_url(tmp_db, URL) is False

    # Positive control: the documented order works.
    assert reserve_url(tmp_db, URL, TODAY, pending_key="PEND2222") is True
    # Taking it twice: the second caller loses and the first claim is intact.
    assert reserve_url(tmp_db, URL, TODAY, pending_key="PEND3333") is False
    assert lookup_url(tmp_db, URL)["pending_key"] == "PEND2222"

    # Completing or releasing with someone else's key.
    assert set_zotero_key(tmp_db, URL, KEY, pending_key="PEND3333") is False
    assert release_url(tmp_db, URL, pending_key="PEND3333") is False
    assert lookup_url(tmp_db, URL)["zotero_key"] == ""

    assert set_zotero_key(tmp_db, URL, KEY, pending_key="PEND2222") is True

    # Releasing AFTER completion must not strand the item.
    assert release_url(tmp_db, URL) is False
    assert release_url(tmp_db, URL, pending_key="PEND2222") is False
    row = lookup_url(tmp_db, URL)
    assert (row["zotero_key"], row["first_seen"]) == (KEY, "2026-12-15")


def test_index_calls_with_a_missing_row_or_a_wrong_type_fail_loudly(tmp_db: Path) -> None:
    init_db(tmp_db)

    # Positive controls.
    insert_url(tmp_db, URL, KEY, first_seen=TODAY)
    update_last_seen(tmp_db, URL, date(2026, 12, 16))
    assert lookup_url(tmp_db, URL)["last_seen"] == "2026-12-16"
    assert (
        set_fetch_outcome(tmp_db, URL, outcome="ok", at="2026-12-16T00:00:00+00:00", final_url=URL)
        is True
    )

    # Touching a row that is not there is an error, not a silent no-op.
    with pytest.raises(KeyError, match=re.escape(repr(URL_B))):
        update_last_seen(tmp_db, URL_B, TODAY)

    # A date given as a string is refused before anything is written.
    with pytest.raises(AttributeError, match="isoformat"):
        insert_url(tmp_db, URL_B, "BBBB2222", first_seen="2026-12-15")  # type: ignore[arg-type]
    assert lookup_url(tmp_db, URL_B) is None

    # The provenance fields that must not default are required.
    with pytest.raises(TypeError, match="final_url"):
        set_fetch_outcome(tmp_db, URL, outcome="ok", at="x")  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="covers_bytes"):
        set_content_hash(  # type: ignore[call-arg]
            tmp_db, URL, content_hash="h", hashed_at="t", complete=True, sketch="", sketch_algo=""
        )
    assert row_for_url(tmp_db, URL)["final_url"] == URL
    assert row_for_url(tmp_db, URL)["content_hash"] == ""

    # Dequeuing twice: the second says it did nothing.
    assert enqueue_retry(
        tmp_db,
        url_canonical=URL,
        project="home",
        context=None,
        seen_date="2026-12-15",
        error="boom",
        now="2026-12-15T00:00:00+00:00",
    )
    assert dequeue_retry(tmp_db, URL) is True
    assert dequeue_retry(tmp_db, URL) is False
    assert retry_queue_entries(tmp_db) == []


def test_move_url_refuses_misuse_before_any_request(tmp_db: Path) -> None:
    init_db(tmp_db)
    insert_url(tmp_db, URL, KEY, first_seen=TODAY)
    fake = FakeZotero()
    fake.add(KEY, _item())

    def connect(p: Path):
        return closing(_connect(p))

    with fake.client() as z:
        assert (
            move_url(tmp_db, z, zotero_key="", old=URL, new=URL_B, connect=connect)
            == "row has no zotero key"
        )
        assert (
            move_url(tmp_db, z, zotero_key=KEY, old=URL, new=URL, connect=connect)
            == "already at that url"
        )
        assert fake.requests == [], "a refused move must not touch the library"

        # Positive control: a real move writes both stores.
        assert move_url(tmp_db, z, zotero_key=KEY, old=URL, new=URL_B, connect=connect) == ""
        assert fake.requests, "the positive control must reach the library"
        # And repeating it is refused: no index row holds the old URL any more,
        # so the move is refused by the preflight, before the item is touched.
        requests_before_repeat = list(fake.requests)
        assert (
            move_url(tmp_db, z, zotero_key=KEY, old=URL, new=URL_B, connect=connect)
            == "index row was replaced"
        )
        assert fake.requests == requests_before_repeat, "a repeated move must not touch the library"
    assert fake.items[KEY]["url"] == URL_B
    assert lookup_url(tmp_db, URL) is None
    assert lookup_url(tmp_db, URL_B)["zotero_key"] == KEY


# --------------------------------------------------------------------------
# A single string where a list of tags is expected
#
# `str` is iterable, so each of these walks the string and writes one tag per
# CHARACTER. Nothing raises. No caller in this repo passes a bare string today;
# the defect is that the mistake is silent and lands in the shared library.
# --------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="ZoteroClient.add_tags(key, 'tag') writes one tag per character to the item",
)
def test_add_tags_given_one_string_does_not_write_its_characters() -> None:
    fake = FakeZotero()
    fake.add(KEY, _item())
    client = fake.client()

    # Positive control: a list adds exactly its members.
    assert client.add_tags(KEY, ["context:general"]) is True
    before = set(fake.tags(KEY))
    assert before == {"context:general", "seen:2026-01-01"}

    try:
        client.add_tags(KEY, "project:home")  # type: ignore[arg-type]
    except (TypeError, ValueError):
        pass
    written = set(fake.tags(KEY)) - before
    # Either refused, or read as the one tag it names. Never its letters.
    with known_defect():
        assert written in (set(), {"project:home"}), f"wrote {sorted(written)}"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="ZoteroClient.post_webpage_item(tags='tag') creates the item with one tag per character",
)
def test_post_webpage_item_given_one_string_does_not_post_its_characters() -> None:
    fake = FakeZotero()
    client = fake.client()

    # Positive control.
    client.post_webpage_item(
        url_canonical=URL,
        title="t",
        access_date="2026-12-15",
        tags=["seen:2026-12-15"],
        item_key="AAAA3333",
    )
    assert fake.tags("AAAA3333") == ["seen:2026-12-15"]

    try:
        client.post_webpage_item(
            url_canonical=URL_B,
            title="t",
            access_date="2026-12-15",
            tags="seen:2026-12-15",  # type: ignore[arg-type]
            item_key="BBBB3333",
        )
    except (TypeError, ValueError):
        pass
    posted = fake.tags("BBBB3333") if "BBBB3333" in fake.items else []
    with known_defect():
        assert posted in ([], ["seen:2026-12-15"]), f"posted {posted}"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="sqlite_cache.queue_pending_tags(db, url, 'tag') queues one tag per character",
)
def test_queue_pending_tags_given_one_string_does_not_queue_its_characters(tmp_db: Path) -> None:
    init_db(tmp_db)

    # Positive control.
    queue_pending_tags(tmp_db, URL, ["seen:2026-12-15", "project:home"])
    assert peek_pending_tags(tmp_db, URL) == ["project:home", "seen:2026-12-15"]

    try:
        queue_pending_tags(tmp_db, URL_B, "seen:2026-12-15")  # type: ignore[arg-type]
    except (TypeError, ValueError):
        pass
    queued = peek_pending_tags(tmp_db, URL_B)
    with known_defect():
        assert queued in ([], ["seen:2026-12-15"]), f"queued {queued}"


# --------------------------------------------------------------------------
# Clock arguments of the wrong kind
# --------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "capture_message(today=<datetime>) is accepted (datetime subclasses date) and "
        "writes 'seen:<timestamp>' tags, a timestamp accessDate and first_seen"
    ),
)
def test_capture_given_a_datetime_for_today_does_not_write_a_timestamp(tmp_db: Path) -> None:
    fake = FakeZotero()
    with fake.client() as z:
        # Positive control: a date is filed under that day.
        ok = _capture(tmp_db, z, f"See {URL}.", today=TODAY)
        assert (ok.urls_new, ok.errors) == (1, [])
        assert lookup_url(tmp_db, URL)["first_seen"] == "2026-12-15"

        try:
            _capture(
                tmp_db,
                z,
                f"See {URL_B}.",
                today=datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc),
            )
        except (TypeError, ValueError):
            pass

    seen = {
        t for obj in fake.posted for t in (x["tag"] for x in obj["tags"]) if t.startswith("seen:")
    }
    access = {obj["accessDate"] for obj in fake.posted}
    rows = {u: lookup_url(tmp_db, u) for u in (URL, URL_B)}
    first_seen = {r["first_seen"] for r in rows.values() if r is not None}
    with known_defect():
        assert seen == {"seen:2026-12-15"}, f"seen tags {sorted(seen)}"
    assert access == {"2026-12-15"}, f"accessDate {sorted(access)}"
    assert first_seen == {"2026-12-15"}, f"first_seen {sorted(first_seen)}"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "capture_message(now=<naive datetime>) stores a naive claimed_at; every later "
        "capture of that URL fails 'unexpected' in _resolve_claim and the claim never settles"
    ),
)
def test_a_claim_taken_with_a_naive_now_can_still_be_settled(tmp_db: Path) -> None:
    fake = FakeZotero()
    later = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
    assert (
        later - datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
    ).total_seconds() > STALE_CLAIM_S

    with fake.client() as z:
        # Run 1: both POSTs go out and come back 500, so both claims stand,
        # owned by a request whose outcome is unknown. URL_B is the positive
        # control (aware clock); URL is the misuse (naive clock).
        fake.fail_posts = 2
        r1b = _capture(
            tmp_db, z, f"See {URL_B}.", now=datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
        )
        assert [e.code for e in r1b.errors] == ["zotero_error"]
        try:
            r1a = _capture(tmp_db, z, f"See {URL}.", now=datetime(2026, 12, 15, 9, 0))
        except (TypeError, ValueError):
            # Refusing a naive clock up front is an acceptable fix: no claim.
            assert lookup_url(tmp_db, URL) is None
            fake.fail_posts = 0
        else:
            assert [e.code for e in r1a.errors] == ["zotero_error"]
            assert lookup_url(tmp_db, URL)["claimed_at"] == "2026-12-15T09:00:00"
            assert lookup_url(tmp_db, URL)["zotero_key"] == ""

        # Run 2, an hour later on an aware clock as the hook runs it: both
        # claims are stale and Zotero says neither item exists, so each should
        # be released and posted afresh.
        r2 = _capture(tmp_db, z, f"See {URL_B} and {URL}.", now=later)

    # Positive control holds first.
    assert lookup_url(tmp_db, URL_B)["zotero_key"] in fake.items
    assert [e for e in r2.errors if e.url == URL_B] == []
    # The misuse.
    errors_a = [(e.code, e.message) for e in r2.errors if e.url == URL]
    with known_defect():
        assert errors_a == [], f"run 2 for the naive claim: {errors_a}"
    assert lookup_url(tmp_db, URL)["zotero_key"] in fake.items


# --------------------------------------------------------------------------
# The operation journal, used twice or not entered
# --------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "re-entering one OperationJournal reuses its op_id, so an interrupted second run "
        "reads as ended and unfinished_operations never reports it"
    ),
)
def test_a_journal_reused_for_a_second_run_still_reports_that_run_interrupted(
    tmp_db: Path,
) -> None:
    # Positive control: a fresh journal killed mid-run (its exit handler
    # never runs) is reported.
    killed = OperationJournal(tmp_db, "prune")
    killed.__enter__()
    killed.step(target="K0", action="trash")
    assert [(o["command"], o["last_target"]) for o in unfinished_operations(tmp_db)] == [
        ("prune", "K0")
    ]
    tmp_db.with_name(f"{tmp_db.name}.operations.jsonl").unlink()

    journal = OperationJournal(tmp_db, "prune")
    with journal:
        journal.step(target="K1", action="trash")
    assert unfinished_operations(tmp_db) == []

    # The same object again, killed after one step.
    try:
        journal.__enter__()
    except RuntimeError:
        return  # refusing to be reused is an acceptable fix
    journal.step(target="K2", action="trash")

    unfinished = unfinished_operations(tmp_db)
    with known_defect():
        assert [(o["last_target"], o["steps"]) for o in unfinished] == [("K2", 1)], unfinished


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "OperationJournal.step() works without __enter__, so prune/apply_repair given an "
        "un-entered journal record steps with no start and a killed pass is never reported"
    ),
)
def test_a_pass_given_an_unentered_journal_is_still_reported_when_killed(tmp_db: Path) -> None:
    excluded = "http://localhost/admin"
    assert is_excluded(excluded)
    assert not is_excluded(URL)

    def killed_prune(journal: OperationJournal) -> None:
        fake = FakeZotero()
        fake.add("AAAA4444", _item(excluded))
        fake.add("AAAA5555", _item(URL))
        fake.interrupt_on_patch = True
        with fake.client() as z, pytest.raises(KeyboardInterrupt):
            prune(z, sleep_s=0, journal=journal)
        assert fake.items["AAAA4444"].get("deleted") is None

    # Positive control: an entered journal whose pass is killed before its
    # exit handler runs is reported, naming the item it was trashing.
    entered = OperationJournal(tmp_db, "prune")
    entered.__enter__()
    killed_prune(entered)
    assert [(o["command"], o["last_target"]) for o in unfinished_operations(tmp_db)] == [
        ("prune", "AAAA4444")
    ]
    tmp_db.with_name(f"{tmp_db.name}.operations.jsonl").unlink()

    # The misuse: the journal is constructed and handed over, never entered.
    unentered = OperationJournal(tmp_db, "prune")
    try:
        killed_prune(unentered)
    except RuntimeError:
        return  # refusing a step outside the frame is an acceptable fix
    steps = [e for e in read_events(tmp_db) if e.get("event") == "step"]
    assert [s["target"] for s in steps] == ["AAAA4444"], "the step was journalled"
    with known_defect():
        assert [(o["command"], o["last_target"]) for o in unfinished_operations(tmp_db)] == [
            ("prune", "AAAA4444")
        ], "a killed pass with a journalled step must be reported"

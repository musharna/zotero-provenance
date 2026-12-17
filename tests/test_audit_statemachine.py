"""State-machine audit: every lifecycle a row, an entry or a run moves through.

The stateful things in this codebase, and the states each one can be in:

  * an index row (`url_index`): absent -> claimed (key '', pending_key P)
    -> completed (key K) | released (absent again) | dropped (absent again).
  * a retry-queue entry: absent -> queued (attempts n) -> recovered (dequeued)
    | still failing (attempts n+1) | deferred (unchanged) | abandoned (dequeued).
  * a pending-tag sighting: queued -> applied and cleared.
  * a maintenance run in the operation journal: start -> step -> outcome ... -> end.
  * an integrity incident: open -> acknowledged, never back to open.

Each test drives a transition, a repeated event or an illegal transition, and
asserts the exact resulting state. Every Zotero client here is a fake that
records what it was asked; nothing in this file reaches the network or a real
library. Tests marked `xfail(strict=True)` reproduce a defect found by this
audit: they fail today for the stated reason, and will turn the suite red (an
XPASS) once the defect is fixed, so the marker has to come off with the fix.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import KnownDefect, known_defect

import zotero_capture.capture as cap
from zotero_capture.capture import STALE_CLAIM_S, capture_message
from zotero_capture.drain import drain, format_drain_report
from zotero_capture.health_ledger import (
    acknowledge,
    acknowledge_all,
    count_open,
    mutation_id,
    open_incident,
    open_incidents,
)
from zotero_capture.opjournal import OperationJournal, read_events, unfinished_operations
from zotero_capture.repair import RepairStep, apply_repair
from zotero_capture.retire import apply_retire, plan_retire
from zotero_capture.sqlite_cache import (
    RETRY_MAX_ATTEMPTS,
    RETRY_QUEUE_MAX,
    _connect,
    clear_pending_tags,
    drop_row,
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    peek_pending_tags,
    queue_pending_tags,
    release_url,
    reserve_url,
    retry_queue_depth,
    retry_queue_entries,
    set_zotero_key,
    take_pending_tags,
    update_last_seen,
)
from zotero_capture.zotero_client import ItemGone, ZoteroError

URL = "https://fixturehost.org/state"
OTHER = "https://fixturehost.org/other"
TODAY = date(2026, 8, 22)
T0 = datetime(2026, 8, 22, 12, 0, 0, tzinfo=timezone.utc)
# A template placeholder: retire's HARD tier, so a plan always includes it.
JUNK_URL = "https://files.rcsb.org/download/{ID}.pdb"


class FakeZotero:
    """Records every call; holds the set of item keys that "exist" remotely.

    `post_error`, when set, is raised by post_webpage_item AFTER the item has
    been committed -- the case the reservation protocol is built around: a
    request that went out and whose response was lost.
    """

    def __init__(self, *, items=(), post_error: BaseException | None = None):
        self.items: set[str] = set(items)
        self.post_error = post_error
        self.add_tags_error: BaseException | None = None
        self.posts: list[tuple[str, str]] = []
        self.existence_checks: list[str] = []
        self.tagged: list[tuple[str, list[str]]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post_webpage_item(self, *, url_canonical, title, access_date, tags, item_key):
        self.posts.append((url_canonical, item_key))
        self.items.add(item_key)
        if self.post_error is not None:
            raise self.post_error
        return item_key

    def item_exists(self, item_key: str) -> bool:
        self.existence_checks.append(item_key)
        return item_key in self.items

    def add_tags(self, item_key, new_tags, *, title_resolver=None, attempts=3):
        if self.add_tags_error is not None:
            raise self.add_tags_error
        self.tagged.append((item_key, list(new_tags)))
        return True


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "url_index.db"
    init_db(path)
    return path


def _capture(db: Path, zotero, *, now: datetime = T0, message: str = f"See {URL}", **kw):
    return capture_message(
        message=message,
        project_slug="p",
        context="c",
        today=TODAY,
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda _u: "Title",
        now=now,
        **kw,
    )


def _enqueue(db: Path, url: str = URL, *, now: str = "2026-08-22T00:00:00+00:00", error="e"):
    return enqueue_retry(
        db,
        url_canonical=url,
        project="p",
        context="c",
        seen_date="2026-08-20",
        error=error,
        now=now,
    )


# --- index row: claimed -> completed / released ------------------------------


def test_a_completed_row_rejects_every_later_claim_transition(db: Path) -> None:
    """claimed -> completed is one-way: no release, no re-reserve, no foreign CAS."""
    assert reserve_url(db, URL, TODAY, pending_key="AAAA2222", now=T0) is True
    claimed = lookup_url(db, URL)
    assert claimed is not None
    assert (claimed["zotero_key"], claimed["pending_key"]) == ("", "AAAA2222")
    assert claimed["claimed_at"] == T0.isoformat()

    # Illegal: completing someone else's claim.
    assert set_zotero_key(db, URL, "BBBB3333", pending_key="BBBB3333") is False
    assert lookup_url(db, URL)["zotero_key"] == ""

    # Legal: the owner completes it.
    assert set_zotero_key(db, URL, "AAAA2222", pending_key="AAAA2222") is True
    assert lookup_url(db, URL)["zotero_key"] == "AAAA2222"

    # Illegal after completion: releasing (scoped or not) and re-reserving.
    assert release_url(db, URL, pending_key="AAAA2222") is False
    assert release_url(db, URL) is False
    assert reserve_url(db, URL, TODAY, pending_key="CCCC4444", now=T0) is False
    row = lookup_url(db, URL)
    assert (row["zotero_key"], row["pending_key"]) == ("AAAA2222", "AAAA2222")


def test_release_is_owner_scoped_and_a_released_url_can_be_claimed_again(db: Path) -> None:
    assert reserve_url(db, URL, TODAY, pending_key="AAAA2222", now=T0) is True

    # A stranger's release is refused and leaves the live claim intact.
    assert release_url(db, URL, pending_key="ZZZZ9999") is False
    assert lookup_url(db, URL)["pending_key"] == "AAAA2222"

    assert release_url(db, URL, pending_key="AAAA2222") is True
    assert lookup_url(db, URL) is None
    # Repeated event: the second release is a reported no-op.
    assert release_url(db, URL, pending_key="AAAA2222") is False

    later = T0 + timedelta(minutes=5)
    assert reserve_url(db, URL, TODAY, pending_key="DDDD5555", now=later) is True
    row = lookup_url(db, URL)
    assert (row["zotero_key"], row["pending_key"], row["claimed_at"]) == (
        "",
        "DDDD5555",
        later.isoformat(),
    )


def test_completing_a_claim_whose_row_was_dropped_reports_failure(db: Path) -> None:
    """The CAS must say False when the row is gone, never resurrect it."""
    assert reserve_url(db, OTHER, TODAY, pending_key="EEEE6666", now=T0) is True
    assert set_zotero_key(db, OTHER, "EEEE6666", pending_key="EEEE6666") is True  # control

    assert reserve_url(db, URL, TODAY, pending_key="AAAA2222", now=T0) is True
    drop_row(db, URL)
    assert set_zotero_key(db, URL, "AAAA2222", pending_key="AAAA2222") is False
    assert lookup_url(db, URL) is None
    assert lookup_url(db, OTHER)["zotero_key"] == "EEEE6666"


def test_update_last_seen_on_a_missing_row_raises_keyerror(db: Path) -> None:
    insert_url(db, OTHER, "KKKK7777", date(2026, 1, 1))
    update_last_seen(db, OTHER, TODAY)
    assert lookup_url(db, OTHER)["last_seen"] == "2026-08-22"

    with pytest.raises(KeyError, match="url_canonical not found in cache"):
        update_last_seen(db, URL, TODAY)
    assert lookup_url(db, URL) is None


# --- pending tags: queued -> applied -> cleared ------------------------------


def test_pending_tags_dedupe_and_clear_only_what_was_applied(db: Path) -> None:
    queue_pending_tags(db, URL, ["seen:2026-08-22", "project:p"])
    # Repeated sighting: the same tags queued again collapse onto one copy.
    queue_pending_tags(db, URL, ["seen:2026-08-22", "project:p"])
    assert peek_pending_tags(db, URL) == ["project:p", "seen:2026-08-22"]

    applied = peek_pending_tags(db, URL)
    # Another session queues its own sighting between the peek and the clear.
    queue_pending_tags(db, URL, ["project:q"])
    clear_pending_tags(db, URL, applied)
    assert peek_pending_tags(db, URL) == ["project:q"]

    assert take_pending_tags(db, URL) == ["project:q"]
    # Repeated drain: nothing left, and nothing raised.
    assert take_pending_tags(db, URL) == []
    clear_pending_tags(db, URL, [])
    assert peek_pending_tags(db, URL) == []


# --- retry queue entry: queued -> requeued -> recovered/abandoned ------------


def test_a_full_queue_still_counts_an_attempt_for_an_entry_it_holds(db: Path) -> None:
    for i in range(RETRY_QUEUE_MAX - 1):
        assert _enqueue(db, f"https://fixturehost.org/{i}") is True
    assert _enqueue(db, URL, error="first") is True
    assert retry_queue_depth(db) == RETRY_QUEUE_MAX

    # A NEW url is refused at the bound...
    assert _enqueue(db, OTHER) is False
    # ...but an entry already held is updated in place, not refused.
    assert _enqueue(db, URL, now="2026-08-23T00:00:00+00:00", error="second") is True
    assert retry_queue_depth(db) == RETRY_QUEUE_MAX
    entry = next(e for e in retry_queue_entries(db) if e["url_canonical"] == URL)
    assert (entry["attempts"], entry["last_error"]) == (2, "second")
    assert entry["first_failed"] == "2026-08-22T00:00:00+00:00"
    assert entry["last_failed"] == "2026-08-23T00:00:00+00:00"


def test_drain_abandons_at_the_attempt_limit_and_replays_just_below_it(db: Path) -> None:
    for _ in range(RETRY_MAX_ATTEMPTS - 1):
        _enqueue(db, OTHER, now="2026-08-01T00:00:00+00:00")
    for _ in range(RETRY_MAX_ATTEMPTS):
        _enqueue(db, URL, now="2026-08-02T00:00:00+00:00")

    # Dry run: reports the abandonment, changes nothing.
    dry = drain(db, replay=lambda e: pytest.fail("a dry run replayed"), dry_run=True)
    assert (dry.would_retry, dry.abandoned_urls) == (1, [URL])
    assert retry_queue_depth(db) == 2

    replayed: list[str] = []

    class Clean:
        errors: list = []
        urls_deferred: list = []

    def replay(entry):
        # A real recovery files the item: drain counts a replay as recovered
        # only when the index then holds a Zotero item for the URL.
        replayed.append(entry["url_canonical"])
        insert_url(db, entry["url_canonical"], "KKKK7777", TODAY)
        return Clean()

    result = drain(db, replay=replay)
    assert replayed == [OTHER]
    assert (result.recovered_urls, result.abandoned_urls) == ([OTHER], [URL])
    assert retry_queue_depth(db) == 0
    # Repeated drain over an empty queue is a no-op.
    again = drain(db, replay=replay)
    assert (again.examined, replayed) == (0, [OTHER])


def test_a_deferred_replay_leaves_the_entry_exactly_as_it_was(db: Path) -> None:
    _enqueue(db, URL, error="original")
    _enqueue(db, OTHER, error="original")
    before = {e["url_canonical"]: e for e in retry_queue_entries(db)}

    class Outcome:
        def __init__(self, deferred):
            self.errors = []
            self.urls_deferred = deferred

    def replay(entry):
        if entry["url_canonical"] == URL:
            return Outcome([URL])
        # The clean replay files its item, which is what makes it a recovery.
        insert_url(db, entry["url_canonical"], "KKKK7777", TODAY)
        return Outcome([])

    result = drain(db, replay=replay)
    assert result.still_failing_urls == [URL]
    assert result.recovered_urls == [OTHER]  # positive control
    after = {e["url_canonical"]: e for e in retry_queue_entries(db)}
    assert list(after) == [URL]
    assert after[URL] == before[URL], "a deferral must not count an attempt"
    body = "\n".join(format_drain_report(result, dry_run=False))
    assert f"still failing: {URL}" in body and f"recovered: {OTHER}" in body


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="capture.py:450+551 enqueue_retry twice for one failed POST, so attempts=2 "
    "per failure and the drain abandons a URL after 3 tries, not RETRY_MAX_ATTEMPTS",
)
def test_one_failed_post_counts_one_attempt_toward_abandonment(db: Path) -> None:
    # Positive control: a failed write on the RECURRING branch is queued once.
    insert_url(db, OTHER, "KKKK7777", date(2026, 1, 1))
    z = FakeZotero()
    z.add_tags_error = ZoteroError("simulated 500 on tag")
    _capture(db, z, message=f"See {OTHER}")
    assert [(e["url_canonical"], e["attempts"]) for e in retry_queue_entries(db)] == [(OTHER, 1)]
    from zotero_capture.sqlite_cache import dequeue_retry

    assert dequeue_retry(db, OTHER) is True

    # Defect: the same failure on the NEW-item branch is counted twice.
    z = FakeZotero(post_error=ZoteroError("simulated 500"))
    z.items.clear()
    _capture(db, z)
    entries = retry_queue_entries(db)
    assert [e["url_canonical"] for e in entries] == [URL]
    assert entries[0]["seen_date"] == TODAY.isoformat()
    with known_defect():
        assert entries[0]["attempts"] == 1, "one failed POST was counted as two attempts"

    # Consequence: every replay fails the same way; count POSTs to abandonment.
    now = T0
    for _ in range(RETRY_MAX_ATTEMPTS + 2):
        if not retry_queue_depth(db):
            break
        now += timedelta(seconds=STALE_CLAIM_S + 1)
        z.items.clear()  # the failed POST left nothing behind remotely
        drain(
            db,
            replay=lambda e, n=now: capture_message(
                message=e["url_canonical"],
                project_slug=e["project"],
                context=e["context"],
                today=date.fromisoformat(e["seen_date"]),
                db_path=db,
                zotero=z,
                title_fetcher=lambda _u: "Title",
                now=n,
            ),
        )
    assert len(z.posts) == RETRY_MAX_ATTEMPTS


# --- the real drain CLI (scripts/drain_queue.py) -----------------------------


def _run_drain_queue(monkeypatch, tmp_path: Path, zotero: FakeZotero) -> int:
    """Drive scripts/drain_queue.main with every network seam replaced."""
    import drain_queue

    state = tmp_path / "state"
    for name in ("ZOTERO_API_KEY", "ZOTERO_LIBRARY_ID", "ZOTERO_WEBSOURCES_COLLECTION_KEY"):
        monkeypatch.setenv(name, "FAKE0000")
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "user")
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(state))
    monkeypatch.setattr(drain_queue, "build_client", lambda config, timeout: zotero)

    class _NoHttp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(drain_queue, "build_fetch_client", lambda timeout: _NoHttp())
    monkeypatch.setattr(drain_queue, "fetch_title", lambda url, client: "Title")
    # Its handler would outlive the test on the package logger and change what
    # test_cli_logging sees; logging is not the boundary under test here.
    monkeypatch.setattr(drain_queue, "configure_cli_logging", lambda: None)
    monkeypatch.setattr("sys.argv", ["drain-queue"])
    return drain_queue.main()


def _state_db(tmp_path: Path) -> Path:
    path = tmp_path / "state" / "url_index.db"
    init_db(path)
    return path


def test_a_refused_replay_is_not_reported_as_recovered(monkeypatch, tmp_path, capsys):
    # Positive control: a current root replays, POSTs once and dequeues.
    db = _state_db(tmp_path)
    _enqueue(db, OTHER)
    z = FakeZotero()
    assert _run_drain_queue(monkeypatch, tmp_path, z) == 0
    assert [u for u, _k in z.posts] == [OTHER]
    assert retry_queue_depth(db) == 0
    assert f"recovered: {OTHER}" in capsys.readouterr().out

    # Defect: a stale root refuses every write, but the drain dequeues anyway.
    _enqueue(db, URL)
    monkeypatch.setattr(cap, "installed_version", lambda: "999.0.0")
    z = FakeZotero()
    assert _run_drain_queue(monkeypatch, tmp_path, z) == 0
    out = capsys.readouterr().out
    assert z.posts == []  # nothing was written: the refusal held
    assert retry_queue_depth(db) == 1, "the only record of the owed write was deleted"
    assert f"recovered: {URL}" not in out, out


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="drain_queue.py:85-98 replays the bare URL as prose, so a queued autolink URL "
    "holding a literal '&amp;' is re-extracted as '&' and a different URL is written",
)
def test_drain_replays_exactly_the_url_that_was_queued(monkeypatch, tmp_path) -> None:
    from zotero_capture.url_processing import canonicalize, extract_urls

    # How capture stores a URL cited as a CommonMark autolink, whose content is
    # the URL verbatim (test_extraction_ast pins this: `&amp;` is URL data here).
    queued = [canonicalize(u) for u in extract_urls("<https://fixturehost.org/?x=a&amp;b>")]
    assert queued == ["https://fixturehost.org?x=a&amp;b"]
    db = _state_db(tmp_path)
    _enqueue(db, OTHER)  # positive control: a plain URL round-trips
    _enqueue(db, queued[0], now="2026-08-23T00:00:00+00:00")

    z = FakeZotero()
    assert _run_drain_queue(monkeypatch, tmp_path, z) == 0
    assert z.posts[0][0] == OTHER
    assert lookup_url(db, OTHER) is not None
    with known_defect():
        assert [u for u, _k in z.posts] == [OTHER, queued[0]], "a different URL was written"
    assert lookup_url(db, queued[0]) is not None


# --- capture: the claim lifecycle across sessions and time -------------------


def test_a_claim_is_questioned_exactly_at_the_stale_boundary(db: Path) -> None:
    """age < STALE_CLAIM_S: deferred, untouched. age == STALE_CLAIM_S: resolved."""
    assert reserve_url(db, URL, TODAY, pending_key="AAAA2222", now=T0) is True
    z = FakeZotero(items={"AAAA2222"})

    young = _capture(db, z, now=T0 + timedelta(seconds=STALE_CLAIM_S - 0.001))
    assert young.urls_deferred == [URL]
    assert (young.urls_new, young.urls_recurring, young.errors) == (0, 0, [])
    assert z.existence_checks == [] and z.posts == []
    assert lookup_url(db, URL)["zotero_key"] == ""
    queued = peek_pending_tags(db, URL)
    assert queued == ["context:c", "project:p", "seen:2026-08-22"]

    # Repeated deferral of the same sighting queues nothing new.
    _capture(db, z, now=T0 + timedelta(seconds=STALE_CLAIM_S - 0.001))
    assert peek_pending_tags(db, URL) == queued

    stale = _capture(db, z, now=T0 + timedelta(seconds=STALE_CLAIM_S))
    assert z.existence_checks == ["AAAA2222"]
    assert z.posts == [], "the item existed; posting again makes a duplicate"
    assert (stale.urls_new, stale.urls_recurring, stale.urls_deferred) == (0, 1, [])
    assert lookup_url(db, URL)["zotero_key"] == "AAAA2222"
    # The deferred sighting reached the item and left the queue.
    assert z.tagged[-1][0] == "AAAA2222"
    assert set(queued) <= set(z.tagged[-1][1])
    assert peek_pending_tags(db, URL) == []


def test_a_stale_claim_with_no_item_is_released_reposted_once_then_recurring(db: Path) -> None:
    assert reserve_url(db, URL, TODAY, pending_key="AAAA2222", now=T0) is True
    z = FakeZotero()  # the abandoned claim never created anything

    first = _capture(db, z, now=T0 + timedelta(seconds=STALE_CLAIM_S + 1))
    assert z.existence_checks == ["AAAA2222"]
    assert (first.urls_new, first.urls_recurring, first.errors) == (1, 0, [])
    assert len(z.posts) == 1
    new_key = z.posts[0][1]
    assert new_key != "AAAA2222"
    row = lookup_url(db, URL)
    assert (row["zotero_key"], row["pending_key"]) == (new_key, new_key)

    # Repeated citation: completed row -> recurring, never a second POST.
    second = _capture(db, z, now=T0 + timedelta(seconds=STALE_CLAIM_S + 2))
    assert (second.urls_new, second.urls_recurring) == (0, 1)
    assert len(z.posts) == 1
    assert z.existence_checks == ["AAAA2222"]


def test_an_interrupted_post_is_held_queued_and_settled_without_a_duplicate(db: Path) -> None:
    z = FakeZotero(post_error=RuntimeError("connection reset reading the response"))
    first = _capture(db, z)
    assert [e.code for e in first.errors] == ["unexpected"]
    assert len(z.posts) == 1
    pending = z.posts[0][1]
    row = lookup_url(db, URL)
    assert (row["zotero_key"], row["pending_key"]) == ("", pending)
    entries = retry_queue_entries(db)
    assert [(e["url_canonical"], e["attempts"]) for e in entries] == [(URL, 1)]
    assert entries[0]["last_error"] == "interrupted after the POST was issued"

    z.post_error = None

    def replay_at(when):
        return lambda e: capture_message(
            message=e["url_canonical"],
            project_slug=e["project"],
            context=e["context"],
            today=date.fromisoformat(e["seen_date"]),
            db_path=db,
            zotero=z,
            title_fetcher=lambda _u: "Title",
            now=when,
        )

    # Inside the window: deferred, entry untouched, nothing asked of Zotero.
    inside = drain(db, replay=replay_at(T0 + timedelta(seconds=10)))
    assert inside.still_failing_urls == [URL]
    assert retry_queue_entries(db)[0]["attempts"] == 1
    assert z.existence_checks == []

    # Past the window: Zotero is asked, the committed item completes the claim.
    after = drain(db, replay=replay_at(T0 + timedelta(seconds=STALE_CLAIM_S + 1)))
    assert after.recovered_urls == [URL]
    assert z.existence_checks == [pending]
    assert len(z.posts) == 1, "the committed POST was re-issued"
    assert lookup_url(db, URL)["zotero_key"] == pending
    assert retry_queue_depth(db) == 0


def test_item_gone_drops_the_row_and_its_queue_then_the_next_citation_recreates(
    db: Path,
) -> None:
    insert_url(db, URL, "GONE2222", date(2026, 1, 1))
    queue_pending_tags(db, URL, ["project:orphan"])
    z = FakeZotero()
    z.add_tags_error = ItemGone("404 for GONE2222")

    gone = _capture(db, z)
    assert [(e.url, e.code) for e in gone.errors] == [(URL, "item_gone")]
    assert lookup_url(db, URL) is None
    assert peek_pending_tags(db, URL) == []
    assert retry_queue_depth(db) == 0, "a permanent 404 must not be queued for retry"

    z.add_tags_error = None
    again = _capture(db, z)
    assert (again.urls_new, again.errors) == (1, [])
    assert lookup_url(db, URL)["zotero_key"] == z.posts[0][1]


def test_a_transient_failure_on_a_recurring_url_keeps_the_sighting_queued(db: Path) -> None:
    insert_url(db, URL, "KKKK7777", date(2026, 1, 1))
    queue_pending_tags(db, URL, ["project:other"])
    z = FakeZotero()
    z.add_tags_error = ZoteroError("503")

    failed = _capture(db, z)
    assert [e.code for e in failed.errors] == ["zotero_error"]
    assert peek_pending_tags(db, URL) == ["project:other"]
    assert lookup_url(db, URL)["last_seen"] == "2026-01-01"
    assert [e["attempts"] for e in retry_queue_entries(db)] == [1]

    z.add_tags_error = None
    ok = _capture(db, z)
    assert (ok.urls_recurring, ok.errors) == (1, [])
    assert "project:other" in z.tagged[-1][1]
    assert peek_pending_tags(db, URL) == []
    assert lookup_url(db, URL)["last_seen"] == "2026-08-22"


# --- retire / repair: destructive passes against live claims and interruption --


def _rows(db: Path) -> list[dict]:
    with closing(_connect(db)) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM url_index ORDER BY url_canonical")]


class _Trasher:
    def __init__(self):
        self.trashed: list[str] = []

    def trash_item(self, key, *, expect_url=None):
        self.trashed.append(key)
        return True


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="retire.py:296-299 drops a row_only step by (url, zotero_key='') alone, so a "
    "claim taken after planning is deleted and its POST becomes an unindexed orphan",
)
def test_retire_does_not_delete_a_claim_taken_after_planning(tmp_path: Path) -> None:
    # Positive control: a legacy keyless row with no claim is dropped.
    control = tmp_path / "control.db"
    init_db(control)
    with closing(_connect(control)) as conn:
        conn.execute(
            "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
            " VALUES (?, '', '2026-01-01', '2026-01-01')",
            (JUNK_URL,),
        )
    counts = apply_retire(
        plan_retire(_rows(control)), db_path=control, zotero=_Trasher(), connect=_connect
    )
    assert counts["row_only"] == 1 and _rows(control) == []

    # The plan sees the same legacy row; between plan and apply the row is
    # dropped and capture claims the URL afresh (a live, in-flight POST).
    db = tmp_path / "idx.db"
    init_db(db)
    with closing(_connect(db)) as conn:
        conn.execute(
            "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
            " VALUES (?, '', '2026-01-01', '2026-01-01')",
            (JUNK_URL,),
        )
    steps = plan_retire(_rows(db))
    assert [(s.url, s.zotero_key) for s in steps] == [(JUNK_URL, "")]
    drop_row(db, JUNK_URL)
    assert reserve_url(db, JUNK_URL, TODAY, pending_key="LIVE2222", now=T0) is True

    trasher = _Trasher()
    apply_retire(steps, db_path=db, zotero=trasher, connect=_connect)
    assert trasher.trashed == []
    row = lookup_url(db, JUNK_URL)
    with known_defect():
        assert row is not None, "retire deleted another session's live reservation"
    assert set_zotero_key(db, JUNK_URL, "LIVE2222", pending_key="LIVE2222") is True


def test_retire_records_an_interrupted_run_as_failed_not_clean(tmp_path: Path) -> None:
    db = tmp_path / "idx.db"
    init_db(db)
    insert_url(db, JUNK_URL, "K1", date(2026, 1, 1))

    class Interrupting:
        def trash_item(self, key, *, expect_url=None):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        apply_retire(plan_retire(_rows(db)), db_path=db, zotero=Interrupting(), connect=_connect)
    events = read_events(db)
    assert [e["event"] for e in events] == ["start", "step", "end"]
    assert events[-1]["failed"] == "KeyboardInterrupt: "
    assert lookup_url(db, JUNK_URL)["zotero_key"] == "K1"


def test_repair_records_an_interrupted_run_as_failed_not_clean(tmp_path: Path) -> None:
    db = tmp_path / "idx.db"
    init_db(db)
    old, new = "https://fixturehost.org/a**", "https://fixturehost.org/a"
    insert_url(db, old, "K1", date(2026, 1, 1))

    class Interrupting:
        def __getattr__(self, name):
            def boom(*a, **k):
                raise KeyboardInterrupt

            return boom

    # Positive control: an uninterrupted empty run ends cleanly.
    apply_repair([], db_path=db, zotero=Interrupting(), connect=lambda p: closing(_connect(p)))
    assert [e["event"] for e in read_events(db)] == ["start", "end"]
    assert read_events(db)[-1]["failed"] is None

    with pytest.raises(KeyboardInterrupt):
        apply_repair(
            [RepairStep(old, "K1", "rewrite", new)],
            db_path=db,
            zotero=Interrupting(),
            connect=lambda p: closing(_connect(p)),
        )
    events = [e for e in read_events(db) if e["op_id"] == read_events(db)[-1]["op_id"]]
    assert [e["event"] for e in events] == ["start", "step", "end"]
    assert lookup_url(db, old)["zotero_key"] == "K1"
    assert events[-1]["failed"] == "KeyboardInterrupt: ", "the interrupted run reads as clean"


# --- operation journal: start -> step -> outcome -> end ----------------------


def test_journal_run_states_finished_failed_and_unfinished(tmp_path: Path) -> None:
    db = tmp_path / "idx.db"

    with OperationJournal(db, "prune", args="limit=1") as ok:
        seq = ok.step(target="K1", action="trash", before={"url": URL})
        ok.outcome(seq, "done")
    with pytest.raises(ValueError, match="boom"):
        with OperationJournal(db, "repair") as bad:
            bad.step(target="K2", action="rewrite")
            raise ValueError("boom")
    open_run = OperationJournal(db, "retire")
    open_run.__enter__()
    open_run.step(target="K3", action="trash")
    open_run.step(target="K4", action="row_only")

    events = read_events(db)
    assert [(e["command"], e["event"]) for e in events] == [
        ("prune", "start"),
        ("prune", "step"),
        ("prune", "outcome"),
        ("prune", "end"),
        ("repair", "start"),
        ("repair", "step"),
        ("repair", "end"),
        ("retire", "start"),
        ("retire", "step"),
        ("retire", "step"),
    ]
    ends = {e["op_id"]: e for e in events if e["event"] == "end"}
    assert ends[ok.op_id]["failed"] is None and ends[ok.op_id]["steps"] == 1
    assert ends[bad.op_id]["failed"] == "ValueError: boom"

    unfinished = unfinished_operations(db)
    assert [(u["op_id"], u["command"], u["steps"], u["last_target"]) for u in unfinished] == [
        (open_run.op_id, "retire", 2, "K4")
    ]
    # Ending the open run clears it.
    open_run.__exit__(None, None, None)
    assert unfinished_operations(db) == []
    # A torn final line is skipped by the reader, not fatal to it.
    with Path(f"{db}.operations.jsonl").open("a") as fh:
        fh.write('{"event": "step", "op_id": "')
    assert len(read_events(db)) == len(events) + 1


def test_an_interrupted_run_after_a_torn_tail_is_still_reported(tmp_path: Path) -> None:
    # Positive control: on a clean journal an interrupted run is reported.
    clean = tmp_path / "clean.db"
    run = OperationJournal(clean, "retire")
    run.__enter__()
    run.step(target="K1", action="trash")
    assert [u["op_id"] for u in unfinished_operations(clean)] == [run.op_id]

    # A previous run died mid-write (power cut between write and fsync, ENOSPC),
    # leaving a torn final line -- the case read_events documents and skips.
    db = tmp_path / "idx.db"
    with OperationJournal(db, "prune") as earlier:
        earlier.step(target="K0", action="trash")
    with Path(f"{db}.operations.jsonl").open("a") as fh:
        fh.write('{"event": "step", "op_id": "dead", "tar')

    later = OperationJournal(db, "retire")
    later.__enter__()
    later.step(target="K1", action="trash")
    # `later` never ends: it is the interruption the journal exists to report.
    starts = [e["op_id"] for e in read_events(db) if e["event"] == "start"]
    assert starts == [earlier.op_id, later.op_id], "the later run's start record was lost"
    assert [u["op_id"] for u in unfinished_operations(db)] == [later.op_id]


# --- integrity incidents: open -> acknowledged, never reopened ---------------


def test_incident_lifecycle_is_idempotent_and_one_way(tmp_path: Path) -> None:
    ledger = tmp_path / "health.db"
    # Acknowledging against a ledger that does not exist creates nothing.
    assert acknowledge(ledger, ["nope"]) == []
    assert acknowledge_all(ledger) == 0
    assert not ledger.exists()

    a, b = mutation_id("cap-1", URL), mutation_id("cap-1", OTHER)
    assert a != b and a == mutation_id("cap-1", URL)
    for incident_id, url in ((a, URL), (b, OTHER), (a, URL)):  # `a` repeated
        open_incident(
            ledger,
            incident_id=incident_id,
            url=url,
            root="/old",
            pinned_root="/new",
            kind="stale",
            ts="2026-08-22",
        )
    assert count_open(ledger) == 2
    assert [i["incident_id"] for i in open_incidents(ledger)] == sorted([a, b])

    assert acknowledge(ledger, [a, "typo"]) == [a]
    assert acknowledge(ledger, [a]) == [], "a second acknowledgement is not a resolution"
    # A replayed write must not reopen what a person closed.
    open_incident(
        ledger,
        incident_id=a,
        url=URL,
        root="/old",
        pinned_root="/new",
        kind="stale",
        ts="2026-08-23",
    )
    assert [i["incident_id"] for i in open_incidents(ledger)] == [b]
    with closing(sqlite3.connect(ledger)) as conn:
        assert conn.execute(
            "SELECT status FROM incidents WHERE incident_id = ?", (a,)
        ).fetchone() == ("acknowledged",)

    assert acknowledge_all(ledger, now="2026-08-24") == 1
    assert acknowledge_all(ledger) == 0
    assert count_open(ledger) == 0


def test_capture_from_a_superseded_root_opens_one_incident_per_url_once(db: Path) -> None:
    ledger = db.parent / "health.db"
    z = FakeZotero()
    msg = f"See {URL} and {OTHER}"
    kw = dict(
        message=msg,
        ledger_path=ledger,
        incident_id="cap-9",
        running_root="/plugins/0.65.0",
        pinned_root="/plugins/0.66.0",
    )
    first = _capture(db, z, **kw)
    assert (first.urls_new, first.errors) == (2, [])
    expected = sorted([mutation_id("cap-9", URL), mutation_id("cap-9", OTHER)])
    assert [i["incident_id"] for i in open_incidents(ledger)] == expected
    assert {i["kind"] for i in open_incidents(ledger)} == {"stale"}

    # Replaying the same capture id (recurring now) adds no rows.
    second = _capture(db, z, **kw)
    assert second.urls_recurring == 2
    assert count_open(ledger) == 2

    # Positive control: a capture from the pinned root opens nothing.
    healthy = tmp_ledger = db.parent / "healthy.db"
    _capture(
        db,
        z,
        message=msg,
        ledger_path=tmp_ledger,
        incident_id="cap-10",
        running_root="/plugins/0.66.0",
        pinned_root="/plugins/0.66.0",
    )
    assert not healthy.exists()
    assert json.dumps(open_incidents(healthy)) == "[]"

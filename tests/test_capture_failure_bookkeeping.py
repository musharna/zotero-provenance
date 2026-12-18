"""What capture records about a failure must be right, and must stay with that URL.

Three defects in `capture_message`'s failure handling, each reproduced on 0.66.0
before the fix (2026-12-15 review of capture.py):

* One failed POST counted as TWO retry attempts. The POST's own `except
  BaseException` queued the URL, re-raised, and the per-URL `except
  ZoteroError` queued it again, so `RETRY_MAX_ATTEMPTS` (5) gave up after three
  real failures. The same split let a cut-off POST that raised anything other
  than a ZoteroError overflow the queue in silence: only the per-URL handler
  reported overflow, and it never queued that case.
* Recording one URL's failure was not inside any per-URL guard. When
  `enqueue_retry` or `drop_row` raised (a locked or full index), the exception
  left the loop: every URL after it in the message was skipped, and
  `run_capture` never wrote the run's log line.
* After a claim was lost mid-POST, `_flush_pending` still ran against the
  orphan item. The tags it applied and CLEARED were sightings queued for the
  claim the row now holds, so the item the index points at never got them.

Every Zotero call is a fake; the index is a real SQLite file in tmp_path.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import zotero_capture.capture as capture_mod
from zotero_capture.capture import STALE_CLAIM_S, capture_message
from zotero_capture.sqlite_cache import (
    RETRY_QUEUE_MAX,
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    peek_pending_tags,
    queue_pending_tags,
    release_url,
    reserve_url,
    retry_queue_entries,
)
from zotero_capture.zotero_client import ItemGone, ZoteroError

URL = "https://fixturehost.org/failing"
LATER = "https://fixturehost.org/later"
TODAY = date(2026, 12, 15)
T0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_db: Path) -> Path:
    init_db(tmp_db)
    return tmp_db


def _capture(db: Path, zotero, *, message: str = f"See {URL}", now: datetime = T0):
    return capture_message(
        message=message,
        project_slug="home",
        context="review",
        today=TODAY,
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda _u: "T",
        now=now,
    )


def _fill_queue(db: Path) -> None:
    for i in range(RETRY_QUEUE_MAX):
        assert enqueue_retry(
            db,
            url_canonical=f"https://fixturehost.org/q{i}",
            project="home",
            context=None,
            seen_date="2026-12-01",
            error="filler",
            now="2026-12-01T00:00:00+00:00",
        )


# --- one failure is one attempt ------------------------------------------------


def test_one_failed_post_counts_one_retry_attempt(db: Path) -> None:
    z = MagicMock()
    z.post_webpage_item.side_effect = ZoteroError("POST /items failed: 503")
    z.item_exists.return_value = False

    result = _capture(db, z)

    assert [e.code for e in result.errors] == ["zotero_error"]
    entries = retry_queue_entries(db)
    assert [e["url_canonical"] for e in entries] == [URL]
    assert entries[0]["attempts"] == 1, "one POST failed once; the queue counted it twice"

    # Positive control: a SECOND real failure is still counted. The claim from
    # the first POST stands until it is stale, then _resolve_claim asks Zotero,
    # finds nothing, releases it, and the re-POST fails again.
    later = T0 + timedelta(seconds=STALE_CLAIM_S + 1)
    _capture(db, z, now=later)
    assert z.post_webpage_item.call_count == 2
    assert retry_queue_entries(db)[0]["attempts"] == 2


def test_a_cut_off_post_reports_a_full_queue(db: Path) -> None:
    """A POST that died on a transport error (not a ZoteroError: httpx's own
    exceptions are not wrapped) is queued like any other. When the queue is
    full, that must be said, exactly as it is for a ZoteroError."""
    _fill_queue(db)
    z = MagicMock()
    z.post_webpage_item.side_effect = RuntimeError("connection reset")

    result = _capture(db, z)

    assert [e.code for e in result.errors] == ["unexpected", "retry_queue_full"]
    # The claim stands: the POST went out, so Zotero may hold the item.
    row = lookup_url(db, URL)
    assert row is not None and row["zotero_key"] == "" and row["pending_key"]


def test_a_cut_off_post_is_queued_once_with_its_own_error(db: Path) -> None:
    """Positive control for the test above, with room in the queue. The queued
    error keeps its old prefix and now also names the cause."""
    z = MagicMock()
    z.post_webpage_item.side_effect = RuntimeError("connection reset")

    result = _capture(db, z)

    assert [e.code for e in result.errors] == ["unexpected"]
    entries = retry_queue_entries(db)
    assert [(e["url_canonical"], e["attempts"]) for e in entries] == [(URL, 1)]
    assert entries[0]["last_error"].startswith("interrupted after the POST was issued")
    assert "connection reset" in entries[0]["last_error"]


def test_a_failure_before_the_post_is_not_queued(db: Path) -> None:
    """Nothing went out, so the claim is released and there is nothing to
    settle. Queueing here would be new behaviour, not a fix."""
    z = MagicMock()

    def boom(_url: str) -> str:
        raise RuntimeError("title fetch failed before anything was sent")

    result = capture_message(
        message=f"See {URL}",
        project_slug="home",
        context=None,
        today=TODAY,
        db_path=db,
        zotero=z,
        title_fetcher=boom,
        now=T0,
    )
    assert [e.code for e in result.errors] == ["unexpected"]
    assert retry_queue_entries(db) == []
    assert lookup_url(db, URL) is None
    z.post_webpage_item.assert_not_called()


# --- one URL's bookkeeping cannot take the rest of the message with it --------


def _locked(*_a, **_k):
    raise sqlite3.OperationalError("database is locked")


@pytest.mark.parametrize(
    ("tag_error", "bookkeeping", "expected_codes"),
    [
        (ZoteroError("PATCH failed: 503"), "enqueue_retry", ["zotero_error", "unexpected"]),
        (ItemGone("item AAAAAAAA no longer exists"), "drop_row", ["unexpected"]),
    ],
    ids=["queueing-a-zotero-error", "dropping-a-gone-row"],
)
def test_a_fault_while_recording_one_failure_costs_only_that_url(
    db: Path, monkeypatch, tag_error, bookkeeping, expected_codes
) -> None:
    insert_url(db, URL, "AAAAAAAA", first_seen=date(2026, 12, 1))
    z = MagicMock()
    z.add_tags.side_effect = tag_error
    z.post_webpage_item.return_value = "BBBBBBBB"
    monkeypatch.setattr(capture_mod, bookkeeping, _locked)

    result = _capture(db, z, message=f"See {URL} and then {LATER}")

    # The second URL was still captured.
    assert z.post_webpage_item.call_count == 1
    assert result.urls_new == 1
    assert lookup_url(db, LATER)["zotero_key"] == "BBBBBBBB"
    # And the first URL's failure is on the record, including the fault.
    assert [e.url for e in result.errors] == [URL] * len(expected_codes)
    assert [e.code for e in result.errors] == expected_codes
    assert "database is locked" in result.errors[-1].message


def test_with_working_bookkeeping_the_same_failures_are_recorded_normally(db: Path) -> None:
    """Positive control: without the injected fault, a ZoteroError is queued and
    an ItemGone drops the row, and neither stops the next URL."""
    insert_url(db, URL, "AAAAAAAA", first_seen=date(2026, 12, 1))
    z = MagicMock()
    z.add_tags.side_effect = ZoteroError("PATCH failed: 503")
    z.post_webpage_item.return_value = "BBBBBBBB"
    result = _capture(db, z, message=f"See {URL} and then {LATER}")
    assert [e.code for e in result.errors] == ["zotero_error"]
    assert [e["url_canonical"] for e in retry_queue_entries(db)] == [URL]
    assert result.urls_new == 1

    z.add_tags.side_effect = ItemGone("item AAAAAAAA no longer exists")
    result = _capture(db, z, message=f"See {URL}")
    assert [e.code for e in result.errors] == ["item_gone"]
    assert lookup_url(db, URL) is None


# --- a lost claim must not consume the successor's queued sightings -----------


def test_a_lost_claim_leaves_the_successors_queued_tags_alone(db: Path) -> None:
    z = MagicMock()

    def post(**kw):
        # While this POST is in flight the claim is reaped and re-taken by
        # another session, and a third session queues its sighting against it.
        release_url(db, URL)
        assert reserve_url(db, URL, TODAY, pending_key="SUCCESS2", now=T0)
        queue_pending_tags(db, URL, ["context:other-session"])
        return kw["item_key"]

    z.post_webpage_item.side_effect = post

    result = _capture(db, z)

    assert [e.code for e in result.errors] == ["claim_lost"]
    assert z.add_tags.call_count == 0, "the successor's sighting was written onto the orphan"
    assert peek_pending_tags(db, URL) == ["context:other-session"], (
        "and then cleared, so the item the index points at never gets it"
    )


def test_a_claim_still_held_flushes_tags_queued_during_its_post(db: Path) -> None:
    """Positive control: the flush itself is right when the claim is ours."""
    z = MagicMock()

    def post(**kw):
        queue_pending_tags(db, URL, ["context:other-session"])
        return kw["item_key"]

    z.post_webpage_item.side_effect = post

    result = _capture(db, z)

    assert result.errors == []
    key = lookup_url(db, URL)["zotero_key"]
    z.add_tags.assert_called_once_with(key, ["context:other-session"])
    assert peek_pending_tags(db, URL) == []

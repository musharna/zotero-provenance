"""Defects found by a correctness review of `snapshot.py`, each seen failing first.

Every test here pairs the defect assertion with a positive control on the same
run, so a test cannot pass by everything being refused:

  * a Zotero error on ONE stamp ended the whole snapshot pass. `backfill` and
    `prune` already scope a failure to the item; `snapshot` let it escape, so a
    412 on one item (someone edited it mid-run) discarded the rest of a
    multi-hour pass and its report.
  * a stored `https://[::1` -- what the library once wrote for every IPv6
    citation -- raised `ValueError` out of the host pacer before httpx could
    say `InvalidURL`, so the row was logged as OUR bug on every pass instead of
    being recorded `malformed` once.
  * `_sketch_values` read `0x...`, `-...`, `+...`, padded and underscored parts
    as numbers, because `int(part, 16)` accepts all of them. A corrupt stored
    sketch then produced a similarity instead of "cannot be read".
  * `hash_page` with a negative cap sliced from the END of the first chunk and
    recorded a digest of most of it as covering `-1` bytes.

Nothing here touches the network or a real Zotero library: fetches go through
`httpx.MockTransport` and the stamper is a stand-in.
"""

from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path

import httpx
import pytest

from zotero_capture.snapshot import (
    MALFORMED,
    OK,
    PageRead,
    _HostPacer,
    hash_page,
    sketch_of,
    snapshot,
    stable_similarity,
    verify,
)
from zotero_capture.sqlite_cache import (
    init_db,
    insert_url,
    row_for_url,
    rows_needing_hash,
    rows_with_hash,
    set_content_hash,
)
from zotero_capture.zotero_client import ZoteroError

GOOD = "https://fixturehost.org/good"
BAD_AUTHORITY = "https://[::1"
BODY = b"<html><title>T</title>the body</html>"
DIGEST = hashlib.sha256(BODY).hexdigest()


@pytest.fixture
def db(tmp_db: Path) -> Path:
    init_db(tmp_db)
    return tmp_db


def _reads(url: str, max_bytes: int) -> PageRead:
    return PageRead(digest=DIGEST, final_url=url, covers_bytes=len(BODY), complete=True)


class _Stamper:
    """Stamps every key except those told to fail, and records what it stamped."""

    def __init__(self, failures: dict[str, BaseException]) -> None:
        self.failures = failures
        self.stamped: list[str] = []

    def record_content_hash(self, item_key, digest, *, expect_url=None):
        if item_key in self.failures:
            raise self.failures[item_key]
        self.stamped.append(item_key)
        return True


# --- one failed stamp must not end the pass ----------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        ZoteroError("PATCH /items/K1 (extra) failed: 412 version conflict"),
        httpx.ReadTimeout("zotero did not answer"),
    ],
    ids=["zotero-error", "zotero-timeout"],
)
def test_a_failed_stamp_is_scoped_to_its_row(db: Path, failure: BaseException) -> None:
    insert_url(db, "https://fixturehost.org/one", "K1", date(2026, 5, 5))
    insert_url(db, GOOD, "K2", date(2026, 5, 6))
    zotero = _Stamper({"K1": failure})

    result = snapshot(db, zotero=zotero, hasher=_reads, clock=lambda: "NOW")

    assert result.stamp_failed_urls == ["https://fixturehost.org/one"]
    assert result.stamp_failed == 1
    # A Zotero failure is not OUR bug and must not be filed as one.
    assert result.internal_errors == 0
    # The failed row holds no hash, so the next pass retries it.
    needing = [r["url_canonical"] for r in rows_needing_hash(db)]
    assert needing == ["https://fixturehost.org/one"]
    # Positive control: the row after it was still read, stamped and indexed.
    assert zotero.stamped == ["K2"]
    assert result.hashed_urls == [GOOD]
    assert [r["url_canonical"] for r in rows_with_hash(db)] == [GOOD]


def test_a_bug_in_the_stamp_is_ours_and_still_scoped(db: Path) -> None:
    """A TypeError is not a Zotero answer. It is counted as OUR bug -- never as
    a stamp failure -- and the pass still goes on."""
    insert_url(db, "https://fixturehost.org/one", "K1", date(2026, 5, 5))
    insert_url(db, GOOD, "K2", date(2026, 5, 6))
    zotero = _Stamper({"K1": TypeError("record_content_hash() got an unexpected keyword")})

    result = snapshot(db, zotero=zotero, hasher=_reads, clock=lambda: "NOW")

    assert result.internal_error_urls == ["https://fixturehost.org/one"]
    assert result.stamp_failed == 0
    assert result.hashed_urls == [GOOD]


def test_the_report_names_a_failed_stamp(db: Path) -> None:
    from zotero_capture.snapshot import format_snapshot_report

    insert_url(db, "https://fixturehost.org/one", "K1", date(2026, 5, 5))
    result = snapshot(
        db, zotero=_Stamper({"K1": ZoteroError("500")}), hasher=_reads, clock=lambda: "NOW"
    )
    lines = format_snapshot_report(result, dry_run=False)

    assert "  stamp failed: https://fixturehost.org/one  (Zotero error; retried next pass)" in lines
    assert "stamp failed  : 1" in lines
    # Positive control: a clean run does not print the line at all.
    clean = format_snapshot_report(type(result)(), dry_run=False)
    assert not any(line.startswith("stamp failed") for line in clean)


# --- an unparseable authority is OUR RECORD, not our bug ---------------------


def _real_hasher(body: bytes = BODY):
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        return httpx.Response(200, content=body)

    http = httpx.Client(transport=httpx.MockTransport(handler))

    def hasher(url: str, max_bytes: int) -> PageRead:
        return hash_page(url, client=http, max_bytes=max_bytes)

    return hasher, calls, http


@pytest.mark.parametrize("sleep_s", [0.0, 2.0])
def test_an_unparseable_authority_is_recorded_malformed(db: Path, sleep_s: float) -> None:
    insert_url(db, BAD_AUTHORITY, "K1", date(2026, 5, 5))
    insert_url(db, GOOD, "K2", date(2026, 5, 6))
    hasher, calls, http = _real_hasher()
    slept: list[float] = []
    with http:
        result = snapshot(
            db,
            zotero=_Stamper({}),
            hasher=hasher,
            clock=lambda: "NOW",
            sleep_s=sleep_s,
            sleeper=slept.append,
        )

    assert result.internal_errors == 0, result.internal_error_urls
    assert result.by_outcome.get(MALFORMED) == 1
    assert row_for_url(db, BAD_AUTHORITY)["last_outcome"] == MALFORMED
    # Recorded, so the default pass does not ask again.
    assert [r["url_canonical"] for r in rows_needing_hash(db)] == []
    # Positive control: the parseable row was fetched and hashed normally.
    assert calls == [GOOD]
    assert result.by_outcome.get(OK) == 1
    assert result.hashed_urls == [GOOD]
    assert slept == [], "two different hosts never wait on each other"


def test_verify_records_an_unparseable_authority_as_malformed(db: Path) -> None:
    for url in (BAD_AUTHORITY, GOOD):
        insert_url(db, url, "K", date(2026, 5, 5))
        set_content_hash(
            db,
            url,
            content_hash=DIGEST,
            hashed_at="THEN",
            covers_bytes=len(BODY),
            complete=True,
            sketch="",
            sketch_algo="",
        )
    hasher, calls, http = _real_hasher()
    with http:
        result = verify(db, hasher=hasher, clock=lambda: "NOW", sleep_s=2.0, sleeper=lambda s: None)

    assert result.internal_errors == 0
    assert result.by_outcome == {MALFORMED: 1}
    assert row_for_url(db, BAD_AUTHORITY)["verify_outcome"] == MALFORMED
    # Positive control.
    assert result.unchanged == 1
    assert calls == [GOOD]


def test_the_pacer_still_spaces_a_parseable_host() -> None:
    """Positive control for the pacer change: an unparseable URL is not paced,
    and a parseable one still is."""
    now = [0.0]
    slept: list[float] = []
    pacer = _HostPacer(2.0, sleeper=slept.append, monotonic=lambda: now[0])
    pacer.wait(BAD_AUTHORITY)
    pacer.wait(BAD_AUTHORITY)
    pacer.penalise(BAD_AUTHORITY)
    pacer.relax(BAD_AUTHORITY)
    assert slept == []
    assert pacer.interval_for(BAD_AUTHORITY) == 2.0

    pacer.wait(GOOD)
    now[0] = 0.5
    pacer.wait(GOOD)
    assert slept == [1.5]


# --- a stored sketch that is not lowercase hex cannot be read ---------------


@pytest.mark.parametrize(
    "part",
    [
        "0x00000000000001",  # int(..., 16) accepts the prefix
        "-000000000000001",  # ...and a sign
        "+000000000000001",
        " 00000000000001 ",  # ...and surrounding whitespace
        "0000_0000_0000_1",  # ...and digit separators
        "00000000000000١٢",  # ...and non-ASCII digits
    ],
)
def test_a_sketch_part_that_is_not_hex_is_unreadable(part: str) -> None:
    assert len(part) == 16
    good = sketch_of([hashlib.sha256(b"x").hexdigest()])

    assert stable_similarity(part, good) is None
    assert stable_similarity(good, part) is None
    # Positive control: the same sketch beside itself is readable and agrees.
    assert stable_similarity(good, good) == 1.0


# --- a negative cap is refused before anything is sent ----------------------


def test_a_negative_cap_is_refused_before_a_request() -> None:
    hasher, calls, http = _real_hasher(b"abcdef")
    with http:
        with pytest.raises(ValueError, match="max_bytes"):
            hasher("https://fixturehost.org/x", -1)
        assert calls == []

        # Positive controls at the boundary: 0 is a real (empty) prefix, and a
        # cap inside the body still covers exactly what it says.
        zero = hasher("https://fixturehost.org/x", 0)
        assert (zero.covers_bytes, zero.complete) == (0, False)
        assert zero.digest == hashlib.sha256(b"").hexdigest()
        five = hasher("https://fixturehost.org/x", 5)
        assert (five.covers_bytes, five.complete) == (5, False)
        assert five.digest == hashlib.sha256(b"abcde").hexdigest()


def test_a_negative_cap_records_nothing(db: Path) -> None:
    insert_url(db, GOOD, "K1", date(2026, 5, 5))
    hasher, calls, http = _real_hasher()
    with http:
        result = snapshot(db, zotero=_Stamper({}), hasher=hasher, clock=lambda: "NOW", max_bytes=-1)
    assert calls == []
    assert result.internal_error_urls == [GOOD]
    assert rows_with_hash(db) == []
    assert row_for_url(db, GOOD)["last_outcome"] in (None, "")

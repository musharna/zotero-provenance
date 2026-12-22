"""The drain reports "recovered" only for a URL the index now actually holds.

`drain` judged a replay clean when it carried no error and no deferral for the
URL. Three outcomes satisfy that while nothing was written for the queued URL,
and each one dequeued the only record that a capture was owed:

  * a REFUSED replay -- a stale plugin root, an index bound to another library.
    `capture_message` returns before extracting anything, so there are no errors
    to find. Every entry in the queue was dropped as "recovered" by one drain run
    from an outdated root.
  * a replay that captured a DIFFERENT URL. The queue stores the canonical form;
    the drain replays it as a bare message, and extraction trims trailing
    punctuation that a markdown link destination had kept. `.../a.` was queued,
    `.../a` was written, `.../a.` was dequeued as recovered.
  * a replay that saw no URL at all.

Separately, the attempt bound only held for failures `capture_message` re-queues
itself (a Zotero API error). A replay that raised, or failed for any other
reason, left `attempts` untouched, so the entry was retried by every drain for
ever and never reached `RETRY_MAX_ATTEMPTS` -- the failure mode the bound exists
to prevent.

Every Zotero call here is a MagicMock; nothing touches a real library.
"""

from __future__ import annotations

import itertools
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import zotero_capture.capture as cap
from zotero_capture.capture import capture_message
from zotero_capture.drain import DrainResult, drain, format_drain_report
from zotero_capture.sqlite_cache import (
    RETRY_MAX_ATTEMPTS,
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    reserve_url,
    retry_queue_depth,
    retry_queue_entries,
)
from zotero_capture.zotero_client import ZoteroError

A = "https://fixturehost.org/a"
B = "https://fixturehost.org/b"
SEEN = "2026-05-05"


@pytest.fixture
def db(tmp_db: Path) -> Path:
    init_db(tmp_db)
    return tmp_db


@pytest.fixture
def zotero():
    z = MagicMock()
    z.post_webpage_item.return_value = "NEWKEY"
    z.add_tags.return_value = True
    return z


def _enqueue(db: Path, url: str, *, attempts: int = 1, first: int = 0) -> None:
    for i in range(attempts):
        assert enqueue_retry(
            db,
            url_canonical=url,
            project="home",
            context=None,
            seen_date=SEEN,
            error="boom",
            now=f"2026-05-{5 + first:02d}T00:00:{i:02d}+00:00",
        )


def _attempts(db: Path) -> dict[str, int]:
    return {e["url_canonical"]: e["attempts"] for e in retry_queue_entries(db)}


def _real_replay(db: Path, zotero, *, title_fetcher=lambda url: "T", now=None):
    """What scripts/drain_queue.py does, with the Zotero client mocked."""

    def replay(entry):
        return capture_message(
            message=entry["url_canonical"],
            project_slug=entry["project"],
            context=entry["context"],
            today=date.fromisoformat(entry["seen_date"]),
            db_path=db,
            zotero=zotero,
            title_fetcher=title_fetcher,
            now=now,
        )

    return replay


# --- a refused replay wrote nothing ------------------------------------------


def test_a_refused_replay_keeps_the_entry_queued(db: Path, zotero, monkeypatch) -> None:
    """A drain run from a stale root dequeued the whole queue as recovered."""
    _enqueue(db, A)
    monkeypatch.setattr(cap, "installed_version", lambda: "0.0.1")

    result = drain(db, replay=_real_replay(db, zotero))

    zotero.post_webpage_item.assert_not_called()
    assert result.recovered_urls == [], "a refused replay was reported as recovered"
    assert result.still_failing_urls == [A]
    assert _attempts(db) == {A: 1}, "a refusal is the root's fault, not the entry's"

    # Positive control: from a current root the same entry is recovered.
    monkeypatch.setattr(cap, "installed_version", lambda: cap.__version__)
    result = drain(db, replay=_real_replay(db, zotero))

    assert result.recovered_urls == [A]
    assert zotero.post_webpage_item.call_count == 1
    assert retry_queue_depth(db) == 0


def test_a_refusal_over_an_already_indexed_url_is_not_recovered(
    db: Path, zotero, monkeypatch
) -> None:
    """The index check alone would pass here (the row has a key from an
    earlier capture), so the refusal must be read from the outcome itself."""
    insert_url(db, A, "OLDKEY", date(2026, 5, 1))
    _enqueue(db, A)  # a re-tag that failed
    monkeypatch.setattr(cap, "installed_version", lambda: "0.0.1")

    result = drain(db, replay=_real_replay(db, zotero))

    zotero.add_tags.assert_not_called()
    assert result.recovered_urls == []
    assert retry_queue_depth(db) == 1


# --- a replay that captured some other URL -----------------------------------


def test_a_replay_that_captured_a_different_url_is_not_recovered(db: Path, zotero) -> None:
    """`[x](https://fixturehost.org/a.)` canonicalises to `.../a.`; replayed as
    a bare message, extraction trims the dot and captures `.../a`."""
    dotted = A + "."
    _enqueue(db, dotted)
    _enqueue(db, B, first=1)

    result = drain(db, replay=_real_replay(db, zotero))

    written = [c.kwargs["url_canonical"] for c in zotero.post_webpage_item.call_args_list]
    assert written == [A, B], written  # the replay really did write the other URL
    assert dotted not in result.recovered_urls, "a URL nobody wrote was reported recovered"
    assert dotted in result.still_failing_urls
    assert dotted in _attempts(db), "the only record of the owed capture was dropped"
    # Positive control: a URL that survives the replay is recovered in the same pass.
    assert result.recovered_urls == [B]
    assert B not in _attempts(db)


def test_a_held_claim_is_not_an_indexed_item(db: Path, zotero) -> None:
    """The usual shape of a queued URL: its POST was cut off, so the index has
    a row for it with a pending claim and no Zotero key. A row is not an item."""
    dotted = A + "."
    long_ago = datetime(2026, 5, 5, tzinfo=timezone.utc)
    assert reserve_url(db, dotted, date(2026, 5, 5), pending_key="PENDING1", now=long_ago)
    _enqueue(db, dotted)

    result = drain(db, replay=_real_replay(db, zotero))

    assert lookup_url(db, dotted)["zotero_key"] == ""
    assert result.recovered_urls == []
    assert dotted in _attempts(db)


def test_an_error_about_another_url_is_not_a_recovery(db: Path) -> None:
    _enqueue(db, A + ".")

    def replay(entry):
        failure = SimpleNamespace(url=A, code="zotero_error", message="503")
        return SimpleNamespace(errors=[failure], urls_deferred=[], refused=None)

    result = drain(db, replay=replay)

    assert result.still_failing_urls == [A + "."]
    assert _attempts(db) == {A + ".": 2}


def test_a_replay_that_saw_no_url_is_not_recovered(db: Path) -> None:
    _enqueue(db, A)

    result = drain(db, replay=lambda entry: SimpleNamespace(errors=[], urls_deferred=[]))

    assert result.recovered_urls == []
    assert result.still_failing_urls == [A]
    assert A in _attempts(db)


def test_a_url_that_has_since_become_excluded_is_dropped_not_reported_recovered(
    db: Path, zotero
) -> None:
    """Documented in scripts/drain_queue.py: an excluded URL is dropped rather
    than forced in. The index check must not turn that into a permanent entry,
    and the report must not call it recovered: nothing was written for it."""
    excluded = "http://localhost/x"
    _enqueue(db, excluded)
    _enqueue(db, A, first=1)

    result = drain(db, replay=_real_replay(db, zotero))

    # Positive control in the same pass: the ordinary entry is written and recovered.
    assert [c.kwargs["url_canonical"] for c in zotero.post_webpage_item.call_args_list] == [A]
    assert result.recovered_urls == [A]
    # The excluded one is dequeued, under an outcome of its own.
    assert result.dropped_urls == [excluded]
    assert (result.recovered, result.dropped, result.still_failing) == (1, 1, 0)
    assert retry_queue_depth(db) == 0
    report = format_drain_report(result, dry_run=False)
    assert f"  recovered: {excluded}" not in report
    assert f"  dropped: {excluded}  (now excluded; nothing written)" in report
    assert "dropped       : 1" in report


# --- the attempt bound holds for every kind of failure ------------------------


def test_a_replay_that_keeps_raising_is_eventually_abandoned(db: Path) -> None:
    _enqueue(db, A)

    def boom(entry):
        raise RuntimeError("network down")

    for expected in range(2, RETRY_MAX_ATTEMPTS + 1):
        result = drain(db, replay=boom)
        assert result.still_failing_urls == [A]
        assert _attempts(db) == {A: expected}, "a failed retry was not counted"

    result = drain(db, replay=boom)

    assert result.abandoned_urls == [A], "retried for ever: the bound never held"
    assert retry_queue_depth(db) == 0


def test_an_unexpected_capture_error_is_counted_once(db: Path, zotero) -> None:
    """capture_message does not re-queue an `unexpected` failure, so nothing
    counted it."""
    _enqueue(db, A)

    def title_fetcher(url):
        raise RuntimeError("parser bug")

    result = drain(db, replay=_real_replay(db, zotero, title_fetcher=title_fetcher))

    assert result.still_failing_urls == [A]
    assert _attempts(db) == {A: 2}
    assert lookup_url(db, A) is None  # the unissued claim was released


def test_a_zotero_error_is_not_counted_twice(db: Path, zotero) -> None:
    """Positive control for the counting: capture_message re-queues a Zotero
    API error itself, which already counts the attempt.

    The re-tag path, because it re-queues exactly once. A failed POST is
    re-queued twice by capture_message itself (once as "interrupted after the
    POST was issued", once as the ZoteroError); that is capture's to fix, and
    the drain must add nothing on top of either."""
    insert_url(db, A, "OLDKEY", date(2026, 5, 1))
    _enqueue(db, A)
    zotero.add_tags.side_effect = ZoteroError("503")

    result = drain(db, replay=_real_replay(db, zotero))

    assert result.still_failing_urls == [A]
    assert _attempts(db) == {A: 2}, "the drain counted an attempt capture had already counted"


def test_a_deferred_entry_is_not_counted(db: Path, zotero) -> None:
    """Another session's claim is inside its window: no attempt was made."""
    _enqueue(db, A)
    now = datetime.now(timezone.utc)
    assert reserve_url(db, A, date(2026, 5, 5), pending_key="OTHER123", now=now)

    result = drain(db, replay=_real_replay(db, zotero, now=now + timedelta(seconds=1)))

    zotero.post_webpage_item.assert_not_called()
    assert result.still_failing_urls == [A]
    assert _attempts(db) == {A: 1}


def test_an_entry_re_queued_by_a_new_failure_is_not_counted_again(db: Path) -> None:
    """If something else touched the entry while the replay ran, the drain
    does not stack its own count on top of a fresher record."""
    _enqueue(db, A)

    def replay(entry):
        _enqueue(db, A)  # a concurrent session failed on the same URL
        raise RuntimeError("down")

    drain(db, replay=replay)

    assert _attempts(db) == {A: 2}


def test_a_failing_entry_dequeued_during_the_pass_is_not_resurrected(db: Path) -> None:
    from zotero_capture.sqlite_cache import dequeue_retry

    _enqueue(db, A)

    def replay(entry):
        dequeue_retry(db, A)
        raise RuntimeError("down")

    drain(db, replay=replay)

    assert retry_queue_depth(db) == 0


# --- invariants, table-driven ------------------------------------------------
#
# hypothesis is not a dev dependency here, so the invariants run over a seeded
# table of mixed queues rather than a generated one.

KINDS = ("clean", "error", "deferred", "refused", "raises", "unseen", "abandon", "excluded")


def _scripted_replay(db: Path, kinds: dict[str, str], calls: list[str]):
    def replay(entry):
        url = entry["url_canonical"]
        calls.append(url)
        kind = kinds[url]
        if kind == "raises":
            raise RuntimeError("down")
        if kind == "clean":
            insert_url(db, url, "K" + str(len(calls)), date(2026, 5, 5))
            return SimpleNamespace(errors=[], urls_deferred=[], refused=None)
        if kind == "error":
            return SimpleNamespace(
                errors=[SimpleNamespace(url=url)], urls_deferred=[], refused=None
            )
        if kind == "deferred":
            return SimpleNamespace(errors=[], urls_deferred=[url], refused=None)
        if kind == "refused":
            return SimpleNamespace(errors=[], urls_deferred=[], refused="stale")
        if kind == "excluded":
            # What capture returns for a URL the rules now refuse: no error,
            # nothing written, the URL counted as excluded and not as seen.
            return SimpleNamespace(
                errors=[], urls_deferred=[], refused=None, urls_seen=0, urls_excluded=1
            )
        return SimpleNamespace(errors=[], urls_deferred=[], refused=None)  # unseen

    return replay


def _cases():
    rng = random.Random(20261215)
    for n in range(0, 9):
        for _ in range(6):
            kinds = [rng.choice(KINDS) for _ in range(n)]
            limit = rng.choice([None, 0, 1, n, n + 3, max(n - 2, 0)])
            yield kinds, limit
    # Every kind alone and every ordered pair, so no single kind is left to chance.
    for kind in KINDS:
        yield [kind], None
    for pair in itertools.product(KINDS, repeat=2):
        yield list(pair), None


CASES = list(_cases())


def _build(db: Path, kinds: list[str]) -> dict[str, str]:
    by_url = {}
    for i, kind in enumerate(kinds):
        url = f"https://fixturehost.org/p{i}/%C3%BC?q={i}"
        _enqueue(db, url, attempts=RETRY_MAX_ATTEMPTS if kind == "abandon" else 1, first=i)
        by_url[url] = kind
    return by_url


def _each_case(tmp_path: Path, cases, check) -> None:
    """Run `check` on a fresh index per case, naming the case on failure.

    One test over the whole table rather than one per row: the README states
    the suite's size, and a hundred rows of one invariant are one test."""
    for n, (kinds, limit) in enumerate(cases):
        db = tmp_path / f"case{n}.db"
        init_db(db)
        try:
            check(db, kinds, limit)
        except AssertionError as e:
            raise AssertionError(f"case {n}: kinds={kinds} limit={limit}: {e}") from e


def test_drain_invariants(tmp_path: Path) -> None:
    _each_case(tmp_path, CASES, _check_drain)


def _check_drain(db: Path, kinds: list[str], limit: int | None) -> None:
    by_url = _build(db, kinds)
    before = _attempts(db)
    order = [e["url_canonical"] for e in retry_queue_entries(db)]
    calls: list[str] = []

    result = drain(db, replay=_scripted_replay(db, by_url, calls), limit=limit)

    examined = order if limit is None else order[:limit]
    after = _attempts(db)
    # Every examined URL lands under exactly one outcome, and the counts agree.
    buckets = (
        result.recovered_urls
        + result.dropped_urls
        + result.still_failing_urls
        + result.abandoned_urls
    )
    assert sorted(buckets) == sorted(examined)
    assert result.examined == len(examined)
    assert result.recovered == len(result.recovered_urls)
    assert result.dropped == len(result.dropped_urls)
    assert result.still_failing == len(result.still_failing_urls)
    assert result.abandoned == len(result.abandoned_urls)
    assert result.would_retry == 0
    # Oldest first, and an entry at the attempt limit is never replayed.
    assert calls == [u for u in examined if by_url[u] != "abandon"]
    for url in order:
        kind = by_url[url]
        if url not in examined:
            assert after[url] == before[url], "an entry past the limit was touched"
        elif kind == "clean":
            assert url in result.recovered_urls and url not in after
            assert lookup_url(db, url)["zotero_key"]
        elif kind == "abandon":
            assert url in result.abandoned_urls and url not in after
        elif kind == "excluded":
            # Dropped on purpose, and never reported as a recovery.
            assert url in result.dropped_urls and url not in after
            assert lookup_url(db, url) is None
        else:
            # Nothing that wrote no item for this URL is ever dequeued.
            assert url in result.still_failing_urls and url in after
            counted = kind in ("error", "raises", "unseen")
            assert after[url] == before[url] + counted, (kind, before[url], after[url])
    # The report names each URL under the outcome it had, once.
    body = format_drain_report(result, dry_run=False)
    for url in examined:
        tagged = [line for line in body if line.split(": ", 1)[-1].split("  ")[0] == url]
        assert len(tagged) == 1, (url, body)


def test_a_dry_run_never_replays_or_writes(tmp_path: Path) -> None:
    _each_case(tmp_path, CASES, _check_dry_run)


def _check_dry_run(db: Path, kinds: list[str], limit: int | None) -> None:
    by_url = _build(db, kinds)
    before = retry_queue_entries(db)

    def unreachable(entry):
        raise AssertionError("a dry run must not replay")

    result = drain(db, replay=unreachable, dry_run=True, limit=limit)

    assert retry_queue_entries(db) == before
    examined = before if limit is None else before[:limit]
    abandon = [e["url_canonical"] for e in examined if by_url[e["url_canonical"]] == "abandon"]
    assert result.examined == len(examined)
    assert result.abandoned_urls == abandon
    assert result.would_retry == len(examined) - len(abandon)
    assert result.recovered == result.still_failing == 0
    body = "\n".join(format_drain_report(result, dry_run=True))
    assert f"would retry   : {result.would_retry}" in body
    assert "recovered" not in body and "still failing" not in body


# --- the report --------------------------------------------------------------


def test_the_report_for_an_empty_pass() -> None:
    lines = format_drain_report(DrainResult(), dry_run=False)
    assert lines == [
        "examined      : 0",
        "recovered     : 0",
        "still failing : 0",
        "abandoned     : 0",
    ]


def test_the_report_explains_abandonment_only_when_there_was_some() -> None:
    quiet = "\n".join(format_drain_report(DrainResult(), dry_run=True))
    loud = "\n".join(
        format_drain_report(DrainResult(abandoned=1, abandoned_urls=[A]), dry_run=True)
    )

    assert "no longer queued" not in quiet
    assert f"would abandon: {A}" in loud
    # A dry run removed nothing, so it must not say the entries are gone.
    assert "no longer queued" not in loud
    assert "Nothing was removed." in loud
    live = "\n".join(
        format_drain_report(DrainResult(abandoned=1, abandoned_urls=[A]), dry_run=False)
    )
    assert "no longer queued" in live


def test_a_live_abandonment_is_logged_with_its_last_error(db: Path, caplog) -> None:
    _enqueue(db, A, attempts=RETRY_MAX_ATTEMPTS)

    with caplog.at_level("WARNING", logger="zotero_capture.drain"):
        result = drain(db, replay=lambda entry: pytest.fail("abandoned entries are not replayed"))

    assert result.abandoned_urls == [A]
    assert any(A in r.getMessage() and "boom" in r.getMessage() for r in caplog.records)
    body = "\n".join(format_drain_report(result, dry_run=False))
    assert f"abandoned: {A}  (after {RETRY_MAX_ATTEMPTS} attempts)" in body

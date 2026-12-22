"""Work the retry queue, so recovery does not depend on a re-citation.

Until now a failed Zotero write was logged and dropped. Both recovery paths in
capture need the URL to be cited AGAIN -- an unissued claim is released so a
later run can retry it, and an issued one is settled by `_resolve_claim` on the
next citation -- so a source cited once, which failed once, was gone. For a tool
whose whole job is to record what was actually consulted, that is the worst kind
of loss: silent, and invisible to the person relying on the library.

The README said the queue was inert "precisely so a queue nothing drains cannot
grow forever". That reasoning was right, and it is why this ships WITH its
drain and with two bounds rather than as a queue alone.

A drain never issues a write of its own. It replays the URL through
`capture_message`, the same function the hook calls, so it inherits the
reservation, the claim resolution and the dedup that already exist to answer
"did that POST commit?" -- and the original sighting date, so a recovered source
is filed under the day it was cited rather than the day the retry ran.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from .sqlite_cache import (
    RETRY_MAX_ATTEMPTS,
    RetryEntry,
    dequeue_retry,
    enqueue_retry,
    lookup_url,
    retry_queue_entries,
)
from .url_processing import canonicalize

logger = logging.getLogger(__name__)

# What one replay amounted to, for the URL that was queued.
_RECOVERED = "recovered"
# Not attempted: deferred to another session's claim, or refused outright.
_WAITING = "waiting"
# Attempted and not recovered.
_FAILED = "failed"
# The URL has since been excluded: dequeued on purpose, with nothing written.
_DROPPED = "dropped"


@dataclass
class DrainResult:
    examined: int = 0
    recovered: int = 0
    dropped: int = 0
    still_failing: int = 0
    abandoned: int = 0
    would_retry: int = 0
    # Split by outcome. A single list of "everything the drain touched" is the
    # shape that let prune report refused items as trashed.
    recovered_urls: list[str] = field(default_factory=list)
    dropped_urls: list[str] = field(default_factory=list)
    still_failing_urls: list[str] = field(default_factory=list)
    abandoned_urls: list[str] = field(default_factory=list)


def drain(
    db_path,
    *,
    replay: Callable[[RetryEntry], object],
    dry_run: bool = False,
    limit: int | None = None,
) -> DrainResult:
    """Retry each queued URL, oldest failure first.

    `replay` is injected rather than built here so this stays testable without a
    Zotero client, and so the caller owns the credentials. It returns what
    `capture_message` returns; an entry counts as recovered only when that
    outcome is clean for the URL AND the index now holds a Zotero item for it.

    An entry that has already been attempted `RETRY_MAX_ATTEMPTS` times is given
    up on and removed. Retrying forever is the failure mode a bounded queue
    exists to prevent, and an entry that has failed five times is not going to
    succeed on the sixth because a person ran the command again -- it needs a
    human to look at why. Abandoning is reported, never silent.
    """
    result = DrainResult()
    for entry in retry_queue_entries(db_path, limit=limit):
        result.examined += 1
        url = entry["url_canonical"]

        if entry["attempts"] >= RETRY_MAX_ATTEMPTS:
            if dry_run:
                result.abandoned += 1
                result.abandoned_urls.append(url)
                continue
            logger.warning(
                "giving up on %s after %d attempts; last error: %s",
                url,
                entry["attempts"],
                entry["last_error"],
            )
            dequeue_retry(db_path, url)
            result.abandoned += 1
            result.abandoned_urls.append(url)
            continue

        if dry_run:
            result.would_retry += 1
            continue

        try:
            outcome = replay(entry)
        except Exception as e:  # one bad entry must not abort the pass
            logger.warning("retry raised for %s: %s", url, e)
            verdict, why = _FAILED, f"retry raised: {e}"
        else:
            # An entry queued before capture encoded non-ASCII is written, and
            # indexed, under today's spelling of the same address.
            verdict, why = _judge(db_path, canonicalize(url), outcome)

        if verdict == _RECOVERED:
            dequeue_retry(db_path, url)
            result.recovered += 1
            result.recovered_urls.append(url)
            continue
        if verdict == _DROPPED:
            dequeue_retry(db_path, url)
            result.dropped += 1
            result.dropped_urls.append(url)
            continue
        if verdict == _FAILED:
            # Counted now, not after the pass: an interrupt later in the pass
            # must not discard an attempt this entry has already spent.
            _count_attempt(db_path, entry, why)
        result.still_failing += 1
        result.still_failing_urls.append(url)

    return result


def _judge(db_path, url: str, outcome: object) -> tuple[str, str]:
    """What one replay amounted to for `url`, and why, when it was not recovered.

    "No error reported for this URL" is not evidence that it was written. A
    refused capture returns before extracting anything, and a replay can file a
    different URL than the one queued (the drain replays the canonical form as
    a bare message, and extraction may trim it), so both read as clean while
    nothing owed was written. Recovered therefore needs the index to hold a
    Zotero item for this exact URL.
    """
    errors = getattr(outcome, "errors", None) or []
    deferred = getattr(outcome, "urls_deferred", None) or []
    refused = getattr(outcome, "refused", None)
    if url in deferred:
        # A deferral is not a failure and not a recovery: the claim is inside
        # its window and will be settled by a later pass. Leaving the entry
        # alone (no attempt counted) is the only honest move.
        return _WAITING, ""
    if refused:
        # Nothing was attempted, and the cause is the running root or the
        # index binding, not this entry: counting it would let one drain from a
        # stale root walk the whole queue to abandonment. capture_message has
        # already logged the reason.
        return _WAITING, ""
    for e in errors:
        if getattr(e, "url", None) == url:
            # capture_message logged it already.
            return _FAILED, str(getattr(e, "message", "") or getattr(e, "code", ""))
    if getattr(outcome, "urls_seen", None) == 0 and getattr(outcome, "urls_excluded", 0):
        # The URL has since been excluded. Dropping it is deliberate: a drain
        # must not force in a source the rules now refuse. It is not a
        # recovery, though: nothing was written, and the report says so.
        return _DROPPED, ""
    row = lookup_url(db_path, url)
    if row is None or not row["zotero_key"]:
        why = "the replay reported no error, but no Zotero item is indexed for this URL"
        logger.warning("retry did not recover %s: %s", url, why)
        return _FAILED, why
    return _RECOVERED, ""


def _count_attempt(db_path, entry: RetryEntry, why: str) -> None:
    """Count the attempt for a failed replay, unless something else counted it.

    capture_message re-queues a Zotero API error itself, which increments the
    entry, but not a replay that raised, an unexpected error, or a replay that
    wrote nothing for the URL. Those were retried by every drain for ever and
    never reached RETRY_MAX_ATTEMPTS. An entry whose count already moved, or
    that is no longer queued, was settled by someone else and is left alone.

    It runs as soon as the replay is judged. Deferred to the end of the pass, a
    Ctrl-C on a later entry discarded every count before it, so a drain that
    was always cut short never abandoned anything.
    """
    url = entry["url_canonical"]
    current = {e["url_canonical"]: e["attempts"] for e in retry_queue_entries(db_path)}
    if current.get(url) != entry["attempts"]:
        return
    enqueue_retry(
        db_path,
        url_canonical=url,
        project=entry["project"],
        context=entry["context"],
        seen_date=entry["seen_date"],
        error=why or entry["last_error"],
        now=datetime.now(timezone.utc).isoformat(),
    )


def format_drain_report(result: DrainResult, *, dry_run: bool) -> list[str]:
    """Each URL under the outcome it actually had."""
    lines: list[str] = []
    if dry_run:
        lines.append(f"  would retry: {result.would_retry}")
        lines += [f"  would abandon: {url}" for url in result.abandoned_urls]
    else:
        lines += [f"  recovered: {url}" for url in result.recovered_urls]
        lines += [
            f"  dropped: {url}  (now excluded; nothing written)" for url in result.dropped_urls
        ]
        lines += [f"  still failing: {url}" for url in result.still_failing_urls]
        lines += [
            f"  abandoned: {url}  (after {RETRY_MAX_ATTEMPTS} attempts)"
            for url in result.abandoned_urls
        ]

    lines.append(f"examined      : {result.examined}")
    if dry_run:
        lines.append(f"would retry   : {result.would_retry}")
    else:
        lines.append(f"recovered     : {result.recovered}")
        if result.dropped:
            lines.append(f"dropped       : {result.dropped}")
        lines.append(f"still failing : {result.still_failing}")
    lines.append(f"abandoned     : {result.abandoned}")
    if result.abandoned:
        lines.append("")
        if dry_run:
            # A dry run removes nothing, so the sentence below would be false.
            lines.append(
                f"Entries it would abandon have failed {RETRY_MAX_ATTEMPTS} times;"
                " a drain without --dry-run removes them. Nothing was removed."
            )
        else:
            lines.append(
                "Abandoned entries are no longer queued. They failed "
                f"{RETRY_MAX_ATTEMPTS} times; the last error for each is in the log."
            )
    return lines

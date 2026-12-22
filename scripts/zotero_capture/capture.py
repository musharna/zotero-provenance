"""Top-level capture orchestrator — wires extract -> exclude -> dedup -> POST/PATCH."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import __version__
from .claims import claim_for, record_claim
from .health_ledger import mutation_id, open_incident
from .staleness import installed_version, stale_reason
from .sqlite_cache import (
    RETRY_QUEUE_MAX,
    IndexIdentityMismatch,
    bind_identity,
    drop_row,
    enqueue_retry,
    init_db,
    new_zotero_key,
    queue_pending_tags,
    lookup_url,
    release_url,
    reserve_url,
    set_zotero_key,
    clear_pending_tags,
    peek_pending_tags,
    update_last_seen,
)
from .url_processing import (
    NO_CAPTURE_MARKER,
    canonicalize,
    extract_urls,
    is_excluded,
)
from .zotero_client import ItemGone, UNRESOLVED_TITLE_TAG, ZoteroClient, ZoteroError

logger = logging.getLogger(__name__)

DEFAULT_CONTEXT = "general"

# Most title re-fetches to attempt in a single capture run. Each costs one live
# HTTP request inside the Stop hook's few-second budget; unspent retries simply
# happen on a later run, since an unresolved title stays marked until it resolves.
MAX_REENRICH_PER_RUN = 3

# How long a reservation must sit untouched before another run may question it.
# Capture runs in a detached worker that can live for cli.WORKER_DEADLINE_S
# (120 s), so this must exceed that with a margin, or a POST that is merely slow
# is mistaken for one that was abandoned. test_reservation_recovery holds the
# invariant; the old bound, the hook's 10 s timeout, went away with the worker.
STALE_CLAIM_S = 180.0


@dataclass
class CaptureFailure:
    url: str
    code: str  # "zotero_error" or "unexpected"
    message: str


@dataclass
class CaptureResult:
    urls_seen: int = 0
    urls_new: int = 0
    urls_recurring: int = 0
    urls_excluded: int = 0
    # Claim links written to the LOCAL index. Never sent anywhere: see claims.py.
    claims_recorded: int = 0
    errors: list[CaptureFailure] = field(default_factory=list)
    # URLs this run did NOT write because another claim on them is still
    # inside its window. Not an error -- the other session may land it -- but
    # not a clean run for that URL either: a drain that read "no errors" as
    # "recovered" dequeued the only record that anything was owed (0.58.0).
    urls_deferred: list[str] = field(default_factory=list)
    # Why this run wrote nothing, when the reason was a deliberate refusal
    # rather than an absence of URLs. Without it a refusal is byte-identical to
    # a healthy message that cited nothing, which is how the health check came
    # to count the plugin's most deliberate failures as successes.
    refused: str | None = None
    # The CLASS of refusal, as a short closed label. `refused` is prose written
    # for a human and is unbounded; a summary that groups or counts refusals
    # needs something it can compare. Feeding it the prose instead is how the
    # health line came to render three distinct incidents as three copies of
    # one truncated fragment naming no version at all. Set only by `_refuse`.
    refused_kind: str | None = None


# Refusal classes. Short, closed, and comparable -- everything the prose is not.
STALE_ROOT_REFUSED = "stale-root-refused"
INDEX_IDENTITY_MISMATCH = "index-identity-mismatch"


def _refuse(result: CaptureResult, kind: str, reason: str) -> CaptureResult:
    """Record a deliberate refusal: what class it was, and why, together.

    One place on purpose. Two fields that must agree cannot be assigned at two
    sites without eventually drifting apart, and a refusal whose kind is missing
    is not a smaller problem than one whose reason is missing -- it is the one
    the summary cannot name. Four stale-second-copy defects have shipped in this
    repository against zero missing guards, so the copy is what gets removed.
    """
    result.refused = reason
    result.refused_kind = kind
    return result


def _domain(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _is_generated_report(message: str, origin: str) -> bool:
    """True for one of this plugin's own reports, which must not be re-captured.

    Two restrictions, both because the marker is a public string that anyone can
    type. It is honoured only in assistant output — a user prompt is not a
    generated report, and honouring it there let anyone silence capture for a
    whole message by quoting it. And it must LEAD the message, the way
    emit_markdown writes it, so that merely discussing the marker does not
    suppress the citations in the same turn.

    This is the backup layer. The structural rule — a report shows each URL in a
    code span, which extraction reads as displayed rather than cited — is what
    normally does the work.
    """
    return origin == "assistant" and message.lstrip().startswith(NO_CAPTURE_MARKER)


def _as_utc(moment: datetime) -> datetime:
    """Place a claim stamp, or the clock it is judged by, on the UTC timeline.

    `reserve_url` stores whatever `now` it is handed, so a caller's naive clock
    leaves a naive stamp on disk, and naive minus aware is a TypeError. Every
    writer in this package stamps UTC, so a naive value is read as UTC.
    """
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _resolve_claim(
    row: dict,
    *,
    url: str,
    db_path: Path,
    zotero: ZoteroClient,
    now: datetime,
) -> dict | None:
    """Settle a reservation that never completed. None means "claim it afresh".

    An abandoned claim is ambiguous on its face — the POST may have committed
    before the response was lost — so a timeout alone cannot decide it. Because
    the key was chosen before the request went out, Zotero can be asked directly:
    if the item is there the claim completes, and if it is not the claim is
    released so this run can retry.

    A claim younger than STALE_CLAIM_S is left strictly alone. That is another
    session's POST still in flight, inside the worker's own deadline, and
    questioning it is how two items get created for one URL.

    "Younger" is a distance in either direction. A stamp ahead of `now` by
    less than STALE_CLAIM_S is a claim taken after a frozen `now` within one
    run (which lasts at most the worker's deadline); one further ahead was
    written by a clock that was wrong, has no age, and is questioned like an
    old one rather than trusted as in flight until the wall clock catches up.
    """
    claimed_at = row.get("claimed_at") or ""
    pending_key = row.get("pending_key") or ""
    if not claimed_at or not pending_key:
        # Predates the recoverable protocol; nothing to ask Zotero about.
        return row
    try:
        age = (_as_utc(now) - _as_utc(datetime.fromisoformat(claimed_at))).total_seconds()
    except ValueError:
        return row
    if abs(age) < STALE_CLAIM_S:
        return row
    if zotero.item_exists(pending_key):
        logger.info("recovered %s: item %s exists, completing claim", url, pending_key)
        set_zotero_key(db_path, url, pending_key, pending_key=pending_key)
        return lookup_url(db_path, url)
    logger.info("releasing stale claim on %s: %s was never created", url, pending_key)
    # Scoped to the key we just asked Zotero about. Between the lookup and here
    # another session may have taken the claim over, and releasing by URL alone
    # would delete a live reservation on the strength of a stale reading.
    release_url(db_path, url, pending_key=pending_key)
    return None


def _flush_pending(db_path: Path, url: str, key: str, zotero) -> None:
    """Apply any tags another session queued against this URL, then clear them.

    Peek, write, THEN clear — a destructive read would lose the sighting to a
    transient error, which is the same defect this pass fixed in the recurring
    branch.
    """
    queued = peek_pending_tags(db_path, url)
    if not queued:
        return
    zotero.add_tags(key, queued)
    clear_pending_tags(db_path, url, queued)


def _incident_kind(running_root: str | None, pinned_root: str | None) -> str | None:
    """Is a write from here an integrity incident, decided BEFORE the write?

    None for a healthy capture, so a correct install never accumulates ledger
    rows for ordinary work.
    """
    if not running_root:
        return None
    if pinned_root is None:
        return "unverified"
    return "stale" if running_root != pinned_root else None


def _record_intent(
    *,
    ledger_path,
    incident_id,
    url,
    running_root,
    pinned_root,
    ts,
) -> None:
    """Write the incident BEFORE the mutation it describes.

    An intent for a mutation that never happens is a false positive someone can
    close in one command. A mutation with no intent is corruption nobody can
    find.

    So this does NOT swallow failures. Letting the write proceed when the
    incident could not be recorded — a read-only state directory, a full disk, a
    permission error — reproduces exactly the condition this journal exists to
    prevent, and does so silently. The exception is caught by the per-URL
    handler, which releases the reservation and records the failure, so the
    citation is skipped rather than written blind. A skipped citation is
    recoverable; an unrecorded mutation is not.

    A healthy capture opens no incident and never reaches the write below, so a
    broken ledger cannot stop ordinary work.

    `incident_id` names the CAPTURE. The row names ONE write of ONE url, and
    keying it on the capture collapsed every URL in a message onto a single row
    -- keeping the first and discarding the rest -- because the id is the
    table's primary key and the insert says DO NOTHING on conflict. The row
    carries its own derived id; the capture id stays in the log line, which is
    the thing that really is per capture.
    """
    kind = _incident_kind(running_root, pinned_root)
    if not (kind and ledger_path and incident_id and running_root):
        return
    open_incident(
        ledger_path,
        incident_id=mutation_id(incident_id, url),
        url=url,
        root=running_root,
        pinned_root=pinned_root,
        kind=kind,
        ts=ts,
    )


def capture_message(
    *,
    message: str,
    project_slug: str,
    context: str | None,
    today: date,
    db_path: Path,
    zotero: ZoteroClient,
    title_fetcher: Callable[[str], str],
    origin: str = "assistant",
    now: datetime | None = None,
    identity: dict[str, str] | None = None,
    incident_id: str | None = None,
    pinned_root: str | None = None,
    running_root: str | None = None,
    ledger_path: Path | None = None,
    observe_pin: Callable[[], str | None] | None = None,
) -> CaptureResult:
    """Process one message: extract URLs, then create or re-tag each in Zotero."""
    # `today` names a DAY: it becomes the seen: tag, the item's accessDate and
    # the row's first_seen. A datetime IS a date by subclassing, so one passed
    # here was accepted and wrote its timestamp into all three.
    if isinstance(today, datetime):
        raise TypeError("today must be a date, not a datetime")
    result = CaptureResult()
    # The pin AUTHORISES each write, so it is read immediately before each one
    # rather than once for the message. A capture spans several seconds of
    # network I/O per URL, and an upgrade landing inside that window left every
    # write after it running from a root the registry no longer pinned --
    # recorded as healthy, because the authorisation had been cached before it
    # went stale. Callers that already hold a fixed observation (the tests, and
    # anything reconstructing a past capture) pass it as `pinned_root` and get
    # the old behaviour.
    if observe_pin is None:

        def observe_pin() -> str | None:
            return pinned_root

    # Before anything is written: is this root even allowed to write? A session
    # keeps the plugin version it resolved at its own start, and an old one
    # applies rules that have since been corrected — v0.3.0 put eight URLs into
    # the collection on 2026-08-23 that every release since v0.8 would refuse.
    reason = stale_reason(__version__, installed_version())
    if reason:
        logger.error("%s", reason)
        return _refuse(result, STALE_ROOT_REFUSED, reason)
    init_db(db_path)
    # Claims read the clock when they are taken and when they are judged, not
    # once per message: URLs run one after another for up to the worker's
    # deadline, and a claim stamped with the run's start was born that many
    # seconds old -- stale to a concurrent session while its POST was still
    # ahead of it. A caller-supplied `now` freezes the clock (tests, replays).
    # Every timestamp this run writes comes from here, the failure times and
    # the identity binding included.
    frozen_now = now

    def clock() -> datetime:
        return frozen_now or datetime.now(timezone.utc)

    # Before any row is read or written: is this index an index of the library
    # we are about to write to? Keyed by URL alone, it cannot tell otherwise,
    # and pointing it at a different collection splits the sources in half while
    # reporting success for both.
    if identity is not None:
        try:
            bind_identity(db_path, **identity, now=clock())
        except IndexIdentityMismatch as e:
            logger.error("%s", e)
            return _refuse(result, INDEX_IDENTITY_MISMATCH, str(e))
    now = clock()
    if _is_generated_report(message, origin):
        return result
    raw_urls = extract_urls(message)
    canonicals: list[str] = []
    seen_canonicals: set[str] = set()
    # The claim is found by locating the URL AS WRITTEN, which canonicalisation
    # has already changed by the time the list is built. First spelling wins:
    # the first mention is the one whose sentence introduced the source.
    raw_by_canonical: dict[str, str] = {}
    for raw in raw_urls:
        c = canonicalize(raw)
        if is_excluded(c):
            result.urls_excluded += 1
            continue
        if c in seen_canonicals:
            continue
        seen_canonicals.add(c)
        canonicals.append(c)
        raw_by_canonical[c] = raw
    result.urls_seen = len(canonicals)

    # What each URL was cited FOR, recorded locally before any network call --
    # this is the one part of a capture that does not depend on Zotero being
    # reachable, and it should survive a run in which every write fails.
    #
    # A fault here is reported, not raised: losing the library capture (the
    # primary record) because a secondary annotation failed is the worse
    # outcome, and `errors` puts it in the log either way.
    for canonical in canonicals:
        try:
            if record_claim(
                db_path,
                url_canonical=canonical,
                claim=claim_for(message, raw_by_canonical[canonical]),
                project=project_slug,
                context=context or DEFAULT_CONTEXT,
                origin=origin,
                now=now.isoformat(),
                seen_date=today.isoformat(),
            ):
                result.claims_recorded += 1
        except Exception as e:
            result.errors.append(CaptureFailure(url=canonical, code="claim_link", message=str(e)))

    today_iso = today.isoformat()
    seen_tag = f"seen:{today_iso}"
    context_tag = f"context:{context or DEFAULT_CONTEXT}"
    project_tag = f"project:{project_slug}"

    # Re-enrichment spends a live HTTP fetch, so bound it per run: the Stop hook
    # has seconds, and a message can cite many permanently-unfetchable URLs.
    reenrich_budget = [MAX_REENRICH_PER_RUN]

    def make_title_resolver(url: str) -> Callable[[str], str]:
        """Resolve the title of the url add_tags is actually writing to.

        Returning the url means "still unresolved", so an exhausted budget simply
        defers the retry to a later run rather than spending hook time now.

        The url argument comes from the item as add_tags just fetched it, and it
        wins over the one captured here: closing over the caller's url is how a
        title for one source got written onto another.
        """

        def resolve(current_url: str = "") -> str:
            target = current_url or url
            if reenrich_budget[0] <= 0:
                return target
            reenrich_budget[0] -= 1
            return title_fetcher(target)

        return resolve

    def settle_failure(url: str, e: Exception, *, cut_off: bool) -> None:
        """Record why one URL failed, and queue it when a drain can settle it.

        The ONE place a per-URL failure is queued. The POST's own handler used to
        queue a cut-off POST as well and re-raise, so a ZoteroError was queued
        twice -- one failure counted as two of RETRY_MAX_ATTEMPTS -- while any
        other cut-off overflowed the queue in silence, because only this handler
        ever reported overflow.
        """
        if isinstance(e, ItemGone):
            # A person trashed or deleted the item. The row now points at
            # nothing, and leaving it there made every future citation of this
            # URL repeat the same 404 forever — the source silently stopped
            # being recorded, with no way to notice.
            #
            # The row is dropped rather than tombstoned, so the index says only
            # what the library actually holds. The cost is honest and worth
            # stating: citing that URL again recreates the item. Someone who
            # wants a source gone for good should exclude its host, not rely on
            # a deletion that capture is designed to undo.
            logger.warning("item for %s is gone (%s); dropping the stale row", url, e)
            drop_row(db_path, url)
            result.errors.append(CaptureFailure(url=url, code="item_gone", message=str(e)))
            return
        if isinstance(e, ZoteroError):
            logger.error("Zotero API error for %s: %s", url, e)
            result.errors.append(CaptureFailure(url=url, code="zotero_error", message=str(e)))
            error = str(e)
        else:
            # The type too: str(KeyError("key")) is only "'key'".
            what = f"{type(e).__name__}: {e}"
            logger.error("Unexpected error for %s: %s", url, what)
            result.errors.append(CaptureFailure(url=url, code="unexpected", message=what))
            if cut_off:
                error = f"interrupted after the POST was issued: {what}"
            elif isinstance(e, httpx.TransportError):
                # A Zotero request that got no answer at all -- a timeout, a
                # reset connection. ZoteroClient raises ZoteroError only for an
                # answer it refuses and lets these through, but the write failed
                # all the same and a retry may well land it. Only a ZoteroError
                # used to be queued, so every timed-out sighting was lost.
                error = what
            else:
                return
        # Queue it, because every other recovery path here needs the URL to
        # be cited AGAIN: an unissued claim is released so a later run can
        # retry, and an issued one is settled by _resolve_claim on the next
        # citation. A source cited once, which fails once, was simply lost.
        owe(url, error)

    def owe(url: str, error: str) -> None:
        """Queue `url` for a drain to replay, and report a full queue.

        The queue stores the inputs, not the write. A drain replays the URL
        through this same function, so it inherits the reservation and the
        claim resolution that already exist to answer "did that POST commit?"
        -- re-posting blind is how duplicates are made.
        """
        if not enqueue_retry(
            db_path,
            url_canonical=url,
            project=project_slug,
            context=context,
            seen_date=today_iso,
            error=error,
            now=clock().isoformat(),
        ):
            # Overflow is reported, never swallowed. Dropping it quietly
            # would rebuild "logged and dropped" one level up, which is the
            # behaviour this exists to replace.
            result.errors.append(
                CaptureFailure(
                    url=url,
                    code="retry_queue_full",
                    message=(
                        f"the retry queue is full ({RETRY_QUEUE_MAX} entries); "
                        f"this URL was dropped. Drain it to make room."
                    ),
                )
            )

    # Note: result.errors may include URLs already counted in urls_new/urls_recurring
    # (the Zotero call succeeded but the local SQLite write failed).
    for url in canonicals:
        # Per URL: True once a POST for THIS url went out and failed, so its
        # outcome is unknowable from here and only a drain can settle it.
        cut_off = False
        try:
            existing = lookup_url(db_path, url)
            if existing is not None and not existing["zotero_key"]:
                existing = _resolve_claim(
                    existing, url=url, db_path=db_path, zotero=zotero, now=clock()
                )
            if existing is None:
                pending_key = new_zotero_key()
                if reserve_url(db_path, url, today, pending_key=pending_key, now=clock()):
                    # Claimed before the network call, so a second session cannot
                    # also decide this URL is new while the POST is in flight and
                    # create a duplicate item that dedup could never see again.
                    issued = False
                    try:
                        title = title_fetcher(url)
                        tags = [
                            context_tag,
                            project_tag,
                            seen_tag,
                            f"domain:{_domain(url)}",
                        ]
                        if title == url:
                            tags.append(UNRESOLVED_TITLE_TAG)
                        _record_intent(
                            ledger_path=ledger_path,
                            incident_id=incident_id,
                            url=url,
                            running_root=running_root,
                            pinned_root=observe_pin(),
                            ts=today_iso,
                        )
                        # Set AFTER the journal and immediately before the
                        # request, because it means exactly one thing: a POST
                        # has gone out and its outcome is unknowable from here.
                        # Set before _record_intent, a refused journal -- a
                        # read-only state dir, a full disk -- left the claim
                        # held for a write that never happened, so every other
                        # session skipped the URL for the whole stale-claim
                        # window while nothing existed to complete it.
                        issued = True
                        key = zotero.post_webpage_item(
                            url_canonical=url,
                            title=title,
                            access_date=today_iso,
                            tags=tags,
                            item_key=pending_key,
                        )
                        # Inside the same try as the POST: until the index
                        # records the key, the item exists behind a claim that
                        # only a drain will revisit. A deadline landing here --
                        # waiting on another session's write lock, or between
                        # any two bytecodes -- is a POST cut off like any other.
                        claimed = set_zotero_key(db_path, url, key, pending_key=pending_key)
                    except BaseException as exc:
                        # Release only while it is certain nothing was created.
                        # Once the request has gone out, a failure says nothing
                        # about whether Zotero committed it, and releasing then
                        # is what produced duplicates: the claim stays, and
                        # _resolve_claim settles it later by asking Zotero.
                        #
                        # A cleanup that fails must not replace what it is
                        # cleaning up after. A release that raised here turned
                        # the worker deadline (HookTerminated) into an ordinary
                        # Exception, which the per-URL handler swallowed, and
                        # the run went on past its own deadline.
                        try:
                            if not issued:
                                release_url(db_path, url, pending_key=pending_key)
                            elif isinstance(exc, Exception):
                                # The POST went out and was cut off. The claim
                                # stands (Zotero may have committed it), but
                                # nothing would ever revisit it: _resolve_claim
                                # runs only when the URL is cited AGAIN, and two
                                # live rows sat that way for five and six days.
                                # settle_failure queues it, so a drain replays it
                                # through the reservation and settles it by
                                # asking Zotero. Queued THERE, not also here.
                                cut_off = True
                            # Killed mid-POST (HookTerminated). This is not an
                            # Exception, so settle_failure never sees it, and
                            # this is the only place it can be queued.
                            # The result is unwinding, so overflow can only
                            # be logged.
                            elif not enqueue_retry(
                                db_path,
                                url_canonical=url,
                                project=project_slug,
                                context=context,
                                seen_date=today_iso,
                                error="interrupted after the POST was issued",
                                now=clock().isoformat(),
                            ):
                                logger.error(
                                    "the retry queue is full (%d entries); %s was "
                                    "interrupted after its POST and was dropped",
                                    RETRY_QUEUE_MAX,
                                    url,
                                )
                        except Exception as fault:
                            logger.error(
                                "could not settle the claim on %s after %s: %s: %s",
                                url,
                                type(exc).__name__,
                                type(fault).__name__,
                                fault,
                            )
                        raise
                    if claimed:
                        # Another session may have queued its own sighting
                        # against this claim while the POST was in flight.
                        # Nothing else will ever come back for it: the
                        # recurring branch only runs on a LATER citation, and a
                        # URL cited once, simultaneously, by two sessions would
                        # silently lose one session's record.
                        #
                        # Only while the claim is still ours. Once it is lost,
                        # the queued tags belong to whichever claim the row now
                        # holds; flushing them here wrote them onto the orphan
                        # and CLEARED them, so the item the index points at
                        # never received them.
                        _flush_pending(db_path, url, key, zotero)
                    else:
                        # set_zotero_key is a compare-and-swap and its result
                        # was thrown away. It returns False exactly when the
                        # claim is no longer ours -- taken over, or the row
                        # deleted underneath us by a retire pass -- which means
                        # the item now exists in Zotero with nothing in the
                        # index pointing at it. Dedup will never see it again,
                        # so every future citation of this URL makes another
                        # copy. Silence here was the one moment the system could
                        # have noticed.
                        logger.error(
                            "item %s was created for %s but no index row claims "
                            "it; the claim was lost while the POST was in flight",
                            key,
                            url,
                        )
                        result.errors.append(
                            CaptureFailure(
                                url=url,
                                code="claim_lost",
                                message=(f"item {key} exists in Zotero but no index row claims it"),
                            )
                        )
                    result.urls_new += 1
                    continue
                existing = lookup_url(db_path, url)

            key = (existing or {}).get("zotero_key") or ""
            if not key:
                # Another session holds the claim and its POST has not landed
                # yet. There is no item to tag, and creating one is the very
                # duplicate the claim exists to prevent — but the sighting is
                # real, so queue its provenance for whoever completes the item.
                logger.debug("%s is claimed by another session; deferring", url)
                queue_pending_tags(db_path, url, [seen_tag, context_tag, project_tag])
                result.urls_deferred.append(url)
                # The claim was read above and the tags queued after it, and the
                # holder may have recorded its key and flushed the queue in
                # between -- leaving these tags where nothing will look again.
                # Read the claim once more now that they are queued: the holder
                # sets its key BEFORE it flushes, so either it sees them, or
                # this read sees its key and the sighting is owed to a drain.
                #
                # Owed, not written here. `urls_deferred` means "this run did
                # NOT write it", and drain reads a deferral as nothing written
                # and leaves the entry queued; a deferral that had written
                # behind that word would be counted as never having happened.
                # The replay finds the completed row, takes the recurring path,
                # and applies these queued tags along with its own.
                if (lookup_url(db_path, url) or {}).get("zotero_key"):
                    owe(url, "its claim completed while this sighting was queued")
                continue
            # Peek, write, THEN clear. take_pending_tags() commits its DELETE
            # before add_tags is even called, so a transient Zotero error used
            # to destroy the very sighting queue_pending_tags exists to keep.
            # Applying a tag twice is harmless -- add_tags is idempotent -- so
            # at-least-once is the right trade for provenance.
            queued = peek_pending_tags(db_path, url)
            _record_intent(
                ledger_path=ledger_path,
                incident_id=incident_id,
                url=url,
                running_root=running_root,
                pinned_root=observe_pin(),
                ts=today_iso,
            )
            zotero.add_tags(
                key,
                [seen_tag, context_tag, project_tag, *queued],
                title_resolver=make_title_resolver(url),
            )
            clear_pending_tags(db_path, url, queued)
            result.urls_recurring += 1
            update_last_seen(db_path, url, today)
        except Exception as e:
            try:
                settle_failure(url, e, cut_off=cut_off)
            except Exception as fault:
                # Recording a failure writes to the index too (the retry queue,
                # the row a gone item leaves behind), and it can fail the same
                # way: a locked or full disk. Raised from inside an `except`,
                # that left the loop -- every URL after this one was skipped,
                # and run_capture wrote no log line for the run at all.
                logger.error("could not record the failure for %s: %s", url, fault)
                result.errors.append(
                    CaptureFailure(
                        url=url,
                        code="unexpected",
                        message=f"recording {type(e).__name__} failed: {fault}",
                    )
                )
    return result

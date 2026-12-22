"""Retire index rows that can never be a source, and the items behind them.

Repair and retirement are different verbs and they need different predicates.
`repair` corrects a URL that was damaged on the way in — there is a right answer
and it recovers it. Retirement is for a row where there is no right answer. The
repair pass deliberately SKIPS these rather than guessing a correction, which is
right, but skipping leaves them in the library for good.

Retirement asks repair first. That is not merely ordering: "https://cloud.r-
project.org\\" fails the address test outright — a backslash is not a hostname
character — yet the citation behind it is recoverable, and judging it alone
would have trashed a real source for a reason that reads convincingly in a log.

Two tiers, because they are two different claims:

  HARD    proof the text cannot be an address at all. A template placeholder, a
          control byte, a name the standards reserve, a host no resolver could
          look up. Applied by default.

  POLICY  a real address this collection chooses not to keep: a page asset, a
          font CDN or DoH endpoint, an intranet or private name. These CAN
          resolve — for whoever is on that network — so retiring them is a
          product decision rather than a fact, and it needs --policy. An
          external audit drew this distinction and it was a fair one: declining
          to capture something going forward is a far weaker claim than reaching
          back and trashing what is already stored.

What "reversible" covers, precisely. Trashing is `deleted: 1`, recoverable from
any Zotero client. Dropping the index row is NOT recoverable that way — Zotero's
trash does not hold `first_seen`, `last_seen` or queued provenance tags — so
every applied run writes the rows it removed to a JSONL journal beside the index
before destroying anything. Earlier wording here claimed the whole operation was
reversible from any client. Only its Zotero half is.

Everything else is left alone, including rows that merely look odd. A wildcard
like "https://lepanthes.example/lepanthes*.htm" is not retired for its asterisk:
"*" is a legal sub-delimiter, and a rule keyed on it would take real URLs with
it. Such rows qualify, if at all, on the address test instead.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .opjournal import OperationJournal
from .repair import repair_for_row, repaired_url
from .url_processing import (
    EXCLUDE_HOSTS_EXACT,
    EXCLUDE_INFRA_HOSTS,
    TS_NET_SUFFIX,
    _is_asset_path,
    _is_real_hostname,
    _is_reserved_name,
    is_excluded,
    is_unsafe_address,
    parse_ip_literal,
    split_url,
)
from .zotero_client import ZoteroClient

logger = logging.getLogger(__name__)

# A brace never appears unencoded in a real address, so it means a template.
# httpx would percent-encode it into something fetchable, which is exactly the
# danger rather than a reason to keep it: "…/download/{ID}.pdb" becomes a URL
# that resolves to a directory nobody cited.
PLACEHOLDER_RE = re.compile(r"[{}]")

# C0, DEL and C1. An ESC arrives as the head of an ANSI sequence.
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")

HARD = "hard"
POLICY = "policy"

# The reserved-name set splits in two, and the tiers are exactly why that
# matters. HARD asserts "proof the text cannot be an address at all" -- but
# these five resolve perfectly well for whoever is on the right network:
# localhost is guaranteed to reach loopback, .local answers over mDNS, .onion
# answers through Tor, .internal is a private delegation, and .arpa resolves
# but is never a document. Filing them as PROOF meant a bare `--apply`, with no
# `--policy` flag, reached back and trashed a source that was real to the person
# who cited it. The set is derived from the tier's own definition rather than
# from the names anyone happened to notice.
#
# `_is_reserved_name` itself is deliberately untouched: capture uses it to keep
# another project's fixture URLs out of the library, and that exclusion is right
# for every one of these names. Only the DESTRUCTIVE tier assignment was wrong.
RESOLVES_IN_CONTEXT = frozenset({"localhost", "local", "onion", "internal", "arpa"})


def classify(url: str, first_seen: str | None = None) -> tuple[str, str]:
    """Return (tier, reason) for a row, or ("", "") to leave it alone.

    Without `first_seen`, a row repair might take is left to it.
    """
    if repaired_url(url) if first_seen is None else repair_for_row(url, first_seen):
        return "", ""  # repair has a real address to recover; not ours to judge
    if PLACEHOLDER_RE.search(url):
        return HARD, "template placeholder, not an address"
    if CONTROL_RE.search(url):
        return HARD, "control character, from pasted terminal output"

    # An authority `urlsplit` cannot parse is not a reason to abort the sweep,
    # and not the HARD proof an empty host is: "https://[::1" is what the old
    # "]" truncation stored for every IPv6 URL, so a real address may stand
    # behind it, and "[::1" itself is loopback, POLICY when it parses (#53).
    parts = split_url(url)
    if parts is None:
        return POLICY, "unparseable authority (truncated IPv6?); the source may be recoverable"
    host = (parts.hostname or "").lower()
    if not host:
        return HARD, "no host at all"
    if host.rpartition(".")[2] in RESOLVES_IN_CONTEXT:
        return POLICY, "resolves only in context (loopback, mDNS, Tor, private zone)"
    if _is_reserved_name(host):
        return HARD, "a name the standards reserve (RFC 2606/6761)"

    ip = parse_ip_literal(host)
    if ip is None and not _is_real_hostname(host):
        return HARD, "not a hostname any resolver could look up"

    if _is_asset_path(parts.path or ""):
        return POLICY, "a page asset rather than a document"
    if host in EXCLUDE_INFRA_HOSTS:
        return POLICY, "infrastructure (font CDN, DNS-over-HTTPS)"
    if host in EXCLUDE_HOSTS_EXACT or host.endswith(TS_NET_SUFFIX):
        return POLICY, "reachable only from this machine or tailnet"
    if ip is not None and is_unsafe_address(ip):
        return POLICY, "a private address, not globally addressable"
    if "." not in host:
        # Not "can never identify a document" — a local DNS zone, /etc/hosts or
        # a corporate proxy can make "https://wiki/runbook" perfectly real for
        # whoever is on that network. It is excluded because this collection
        # tracks globally addressable sources: a policy, not a fact.
        return POLICY, "a single-label name, not globally addressable"

    # Anything the CAPTURE path would refuse today that no branch above named.
    #
    # Without this the rules live in two copies and this is the stale one: a rule
    # added to `is_excluded` protects new captures but can never reach the rows
    # already in the library. That is not hypothetical. 0.31.0 added the
    # malformed-DOI rule and its release notes said prune would sweep the junk
    # rows it described; six of them sat in the live collection afterwards,
    # refused by capture and invisible to every maintenance tool, because
    # `classify` had never heard of the rule. Guarding the specific case would
    # leave the mechanism in place for whichever rule is added next.
    #
    # POLICY rather than HARD, deliberately. This predicate is open-ended by
    # construction, and reaching back to trash a row on the strength of a rule
    # written after it was captured is a product decision, not a proof about the
    # address. It needs --policy, and the dry run names every row it would take.
    if is_excluded(url):
        return POLICY, "the capture path would refuse this URL today"
    return "", ""


def retire_reason(url: str) -> str:
    """Why this row should go, or "" to leave it alone. Tier-agnostic."""
    return classify(url)[1]


@dataclass
class RetireStep:
    url: str
    zotero_key: str
    reason: str
    tier: str = HARD


def plan_retire(rows: list[dict], *, include_policy: bool = False) -> list[RetireStep]:
    """Decide what to retire, touching nothing.

    A row with no Zotero key AND no outstanding claim never had an item to
    trash; the row is still dropped so the index stops carrying it.

    An empty key with a `pending_key` is a different thing entirely, and this
    used to read them as the same: it is the normal state between reserve_url()
    and the POST returning. Deleting it let capture's POST land against a row
    that no longer existed, so set_zotero_key matched nothing and the item sat
    in Zotero with nothing in the index pointing at it -- invisible to dedup
    forever, which is the exact failure the reservation protocol exists to
    prevent. Whether such a claim is live or abandoned is not answerable from
    the index; capture's _resolve_claim settles it by asking Zotero. So this
    leaves it alone.
    """
    steps: list[RetireStep] = []
    for row in rows:
        if not row["zotero_key"] and row.get("pending_key"):
            continue
        tier, reason = classify(row["url_canonical"], row.get("first_seen"))
        if not reason:
            continue
        if tier == POLICY and not include_policy:
            continue
        steps.append(RetireStep(row["url_canonical"], row["zotero_key"], reason, tier))
    return steps


def journal_path(db_path: Path) -> Path:
    """Where removed rows are recorded so the index half stays recoverable."""
    return db_path.with_name(f"{db_path.name}.retired.jsonl")


# The row the plan judged, and no other; bound to (url, key). The URL alone
# matches whatever holds it now, and the key alone cannot tell the planned
# row-only row from a claim taken since, because both read "". So an empty key
# also requires no claim: the line plan_retire draws, redrawn at the moment of
# destruction rather than trusted from the snapshot. Written out in full in
# each statement rather than formatted in, so no SQL is ever built from parts.
_SELECT_PLANNED = (
    "SELECT * FROM url_index WHERE url_canonical = ? AND zotero_key = ?"
    " AND (zotero_key <> '' OR pending_key = '')"
)
_DELETE_PLANNED = (
    "DELETE FROM url_index WHERE url_canonical = ? AND zotero_key = ?"
    " AND (zotero_key <> '' OR pending_key = '')"
)


def apply_retire(
    steps: list[RetireStep],
    *,
    db_path: Path,
    zotero: ZoteroClient,
    connect,
    clock=None,
) -> dict[str, int]:
    """Carry out a plan: journal the row, trash the item, then drop the row.

    Framed by an OperationJournal like every other destructive pass, so
    `unfinished_operations` can see a retire that died halfway; the per-row
    journal below is the RECOVERY record (the full row), and the operation
    journal is the PROGRESS record. `clock` is read per row: one stamp per
    run wrote the run's start into every `retired_at` (0.61.0).
    """
    counts = {"trashed": 0, "row_only": 0, "failed": 0, "skipped": 0}
    clock = clock or (lambda: datetime.now(timezone.utc).isoformat())
    journal = journal_path(db_path)
    with OperationJournal(db_path, "retire") as ops:
        _retire_steps(
            steps,
            db_path=db_path,
            zotero=zotero,
            connect=connect,
            clock=clock,
            journal=journal,
            ops=ops,
            counts=counts,
        )
    return counts


def _retire_steps(steps, *, db_path, zotero, connect, clock, journal, ops, counts) -> None:
    for step in steps:
        seq = ops.step(
            target=step.url,
            action="trash" if step.zotero_key else "row_only",
            before={"zotero_key": step.zotero_key, "reason": step.reason},
        )
        planned = (step.url, step.zotero_key)
        try:
            # Journal BEFORE anything is destroyed. Zotero's trash restores the
            # item but not the sighting history, so without this the index half
            # of the operation is a one-way door.
            #
            # The PLANNED row only. Selected by URL alone, a row replaced since
            # the plan went into this record as "retired" under a key the run
            # never judged, along with its new owner's queued sightings.
            #
            # `closing` as well as `conn`: sqlite3's own context manager ends
            # the transaction and leaves the connection open.
            with closing(connect(db_path)) as conn, conn:
                row = conn.execute(_SELECT_PLANNED, planned).fetchone()
                tags = (
                    []
                    if row is None
                    else [
                        r[0]
                        for r in conn.execute(
                            "SELECT tag FROM pending_tags WHERE url_canonical = ?",
                            (step.url,),
                        )
                    ]
                )
            with journal.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "retired_at": clock(),
                            "reason": step.reason,
                            "tier": step.tier,
                            "row": dict(row) if row is not None else None,
                            "pending_tags": tags,
                        }
                    )
                    + "\n"
                )
            if step.zotero_key:
                # expect_url: the plan can be minutes old, and an item that has
                # become something else is no longer the one that was judged.
                if not zotero.trash_item(step.zotero_key, expect_url=step.url):
                    ops.outcome(seq, "refused", "no longer the planned item")
                    counts["skipped"] += 1
                    continue
            # Nothing is counted until the row is gone. Counted when Zotero
            # answered, a refused drop still read as completed work and a drop
            # that raised counted one step twice, as trashed AND failed. The
            # counts now say what the operation journal says: done, refused or
            # failed, once per step.
            #
            # Compare-and-swap on the pair that was PLANNED. Deleting by URL
            # alone deleted whatever row held that URL now -- and between the
            # plan and here, another session can drop this row and capture can
            # recreate the URL under a different key. The old code trashed K1
            # and then deleted K2's row, leaving K2 in the library with nothing
            # indexing it.
            with closing(connect(db_path)) as conn, conn:
                dropped = conn.execute(_DELETE_PLANNED, planned).rowcount
                if dropped:
                    # Only the sightings the journal holds. Deleting by URL also
                    # took any queued during the trash round trip, which were in
                    # neither the journal nor the index afterwards. Left queued,
                    # they stay on record against the URL instead of vanishing.
                    conn.executemany(
                        "DELETE FROM pending_tags WHERE url_canonical = ? AND tag = ?",
                        [(step.url, tag) for tag in tags],
                    )
            if not dropped:
                # Skipped: the step did not complete. Its item, if it had one,
                # is in Zotero's trash all the same, so the log says so by key.
                logger.warning(
                    "%s, but the index row for %s was replaced or claimed since the plan;"
                    " leaving the new row alone and counting the step as skipped",
                    f"trashed item {step.zotero_key}" if step.zotero_key else "no item to trash",
                    step.url,
                )
                ops.outcome(seq, "refused", "row replaced")
                counts["skipped"] += 1
                continue
            ops.outcome(seq, "done")
            counts["trashed" if step.zotero_key else "row_only"] += 1
        except Exception as e:  # noqa: BLE001 - one bad row must not stop the pass
            logger.error("retire failed for %s: %s", step.url, e)
            ops.outcome(seq, "failed", str(e))
            counts["failed"] += 1

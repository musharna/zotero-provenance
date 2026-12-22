"""Repair index rows whose URL carries markdown that the old extractor kept.

The extractor used to trim trailing punctuation from markdown it had never
parsed, so a bolded link kept its emphasis: `**[text](url)**` stored the URL with
a trailing `**`. Such a URL can never resolve a title, so the item degrades to
the URL-as-title junk this plugin exists to remove. 116 of ~4,900 rows in the
deployed index are stored that way.

The extractor rewrite stops new damage; it cannot repair what is already there.

Three kinds of damage turn up, and only one of them is safely repairable:

  REWRITE  trailing markdown emphasis on an otherwise ordinary URL. Strip it,
           correct the item's URL, and move the index row.
  MERGE    the same, but the corrected URL is already in the index. The mangled
           item is a duplicate: carry its tags onto the survivor, then trash it.
  SKIP     everything else, listed but never touched:
           - a wildcard or regex the extractor mistook for a URL, such as
             "https://data\\.gramene\\.org/v69/genes.*". Stripping its trailing
             ".*" would invent a URL nobody cited. A different defect, reported
             rather than guessed at, and removed by the retirement pass instead.
           - a query that gained an "=" from the old canonicaliser. "?a=1&b=" and
             "?a=1&b" are not distinguishable after the fact, and both are valid,
             so rewriting would be a guess with no upside.

Rows also arrive with a tail the old blacklist tokenizer swallowed — a shell
backslash, a table pipe, an ANSI reset. Those ARE repairable, because RFC 3986
permits none of them unencoded, so the address plainly ends where the tail
begins. The exception is a tail with URL text after it ("{ID}.pdb"): cutting
there manufactures a real directory nobody cited, so those go to retirement.

Trashing is `deleted: 1`, which is recoverable from any Zotero client.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .opjournal import OperationJournal
from .sqlite_cache import lookup_url
from .url_move import move_url
from .url_processing import _TEMPLATE_RE

from .url_processing import (
    canonicalize,
    is_storable_url,
    split_url,
    strip_ansi,
    strip_illegal_tail,
)
from .zotero_client import UNRESOLVED_TITLE_TAG, ZoteroClient

logger = logging.getLogger(__name__)

Action = Literal["rewrite", "merge", "skip"]

# Only a run of TWO OR MORE asterisks is repaired, and "_" is never touched.
#
# Both are legal URL characters — RFC 3986 makes "_" unreserved and "*" a
# sub-delimiter — so stripping them on sight corrupts real URLs. The live index
# holds "https://foo.example/release_", which legitimately ends in one, and an
# earlier cut of this repair proposed to "fix" it. A trailing "**" is bold
# emphasis with no realistic alternative reading; a single trailing "*" has one,
# and the six rows carrying it are wildcards and regexes rather than damage.
EMPHASIS_RUN_RE = re.compile(r"\*{2,}$")

# The day 0.11.0 let a parser decide where a URL ends. From then on a stored
# trailing "**" or ")" is what was cited ("<https://foo.example/s?q=**>"), not
# damage. The day itself counts as the parser's: which release wrote a row that
# day is not recorded, and a wrong rewrite moves a real citation.
PARSER_SINCE = "2026-08-22"


@dataclass
class RepairStep:
    url: str
    zotero_key: str
    action: Action
    corrected: str = ""
    reason: str = ""


def correct_url(url: str) -> str:
    """Strip trailing bold emphasis, drop an EXCESS closing paren, re-canonicalize.

    One direction only, and the asymmetry is the point. This works from the
    stored string, and a string does not carry what was cut off it: appending
    ")" to ".../S0092-8674(16" yields a different address that was never cited,
    and for ".../Moneymaker_tomato_plant_(Solanum_lycopersicum" that guess 404s
    live while the real address returns 200. Restoring a MISSING closer is not a
    string operation and is not attempted here -- `unbalanced_brackets` marks
    those rows instead, so they stop being reported as dead links.

    Order matters, and getting it wrong is what caused the damage: the old code
    trimmed punctuation first, so a URL ending "…)**" still ended in "*" when the
    paren rule ran, and the paren rule never fired.

    Canonicalizing at the end matters too. Stripping "**" off ".../bios/**"
    leaves a trailing slash, and a row that is not in canonical form never
    matches a future lookup — the repair would leave behind a second permanent
    near-duplicate instead of removing one.

    And the whole sequence repeats until nothing changes, because each strip can
    uncover work for one that already ran. "…)**|" from an unpadded table cell
    still ended in "|" when the emphasis rule looked at it, so a single pass
    stopped at "…)**", which then read as a wildcard and was skipped for good.
    With a colour reset in place of the pipe it was worse: retire, told there
    was nothing to recover, filed the row as HARD junk and trashed it. Repeating
    is also what makes a second run of the pass a no-op: the result is a fixed
    point.
    """
    out = url
    while True:
        stripped = _strip_markup_once(out)
        if stripped == out:
            return out
        out = canonicalize(stripped)


def _strip_markup_once(url: str) -> str:
    """One pass of the three strips, in the order correct_url() explains."""
    out = _cut_at_illegal_tail(EMPHASIS_RUN_RE.sub("", url))
    while out.endswith(")") and out.count("(") < out.count(")"):
        out = out[:-1]
    return out


def _cut_at_illegal_tail(url: str) -> str:
    """Drop a tail the old blacklist tokenizer swallowed, when there is one.

    Only the TAIL, and only via the same helper capture uses. Cutting at the
    first illegal character wherever it sits manufactures an address: repair
    turned "…/filter[name]|" into "…/filter", a shorter URL that resolves and
    that nobody cited. An illegal character in the middle means the row is a
    literal, and repaired_url() then refuses it rather than inventing something.

    Escape sequences are removed rather than cut at, because they wrap a URL
    instead of ending one: "…/a\x1b[31mcontinued" is a single address wearing a
    colour code.

    A template is refused outright — cutting "…/download/{ID}.pdb" at the brace
    manufactures "…/download/", a real fetchable directory nobody cited.
    """
    url = strip_ansi(url)
    if _TEMPLATE_RE.search(url):
        return url
    cut = strip_illegal_tail(url)
    # "]" is illegal everywhere but one place: closing an IPv6 literal. An
    # authority-only address ends in it, and cutting it there stored the
    # "https://[::1" truncation #53 was about. Kept only when the address with
    # it is one capture would store, so a stray "]" after a path still goes.
    if url[len(cut) : len(cut) + 1] == "]" and is_storable_url(cut + "]"):
        return cut + "]"
    return cut


def repaired_url(url: str) -> str:
    """The address this row should hold, or "" when there is nothing to recover.

    The emptiness cases are as load-bearing as the corrections. Cutting
    "https://\x1b[0m" at the escape leaves "https://" — no host, not an address,
    and rewriting the item to it would replace junk with worse junk while
    reporting a repair. Retirement handles those; this returns "" so it can.
    """
    if _is_not_a_url(url):
        return ""
    out = correct_url(url)
    if out == url:
        return ""
    # An authority urlsplit cannot parse is no host either, and must not raise
    # out of retire's first question about a stored row (#53).
    parts = split_url(out)
    if parts is None or not parts.hostname:
        return ""
    # The same question capture asks. Repair used to emit addresses the
    # tokenizer would have rejected — "…/filter[name]" among them — so a
    # "successful" repair could store something capture would never accept.
    if not is_storable_url(out):
        return ""
    return out


def repair_for_row(url: str, first_seen: object) -> str:
    """`repaired_url` for a stored row, which also carries when it was stored.

    A valid address is repaired only when the row predates PARSER_SINCE. One
    that is not valid as stored (a pipe or an escape on the end) is damage
    whatever its date: capture has no way to mean it.
    """
    predates_parser = isinstance(first_seen, str) and first_seen < PARSER_SINCE
    if not predates_parser and is_storable_url(url):
        return ""
    return repaired_url(url)


def _is_not_a_url(url: str) -> bool:
    """True for a pattern the extractor mistook for a URL.

    An asterisk anywhere but a trailing bold run means a wildcard, like
    "https://*.example.com/*", whose "correction" would be an address nobody
    ever cited.

    A backslash used to disqualify a row outright, on the reasoning that it
    means a regex. That was too broad: it also skipped "https://cloud.r-project
    .org\\", where the backslash is a shell line-continuation swept up by the old
    tokenizer and the address in front of it is real. _cut_at_illegal_tail now
    draws the line properly — it recovers a trailing tail and refuses one that
    has URL text after it, which is what actually distinguishes the two.

    The question is asked of the CORRECTED string, not of the stored one with
    only a final bold run removed: in "…/p**|" the run is not final until the
    pipe is cut, and judging it before that called a bold link a wildcard.
    """
    return "*" in correct_url(url)


def plan_repair(rows: list[dict]) -> list[RepairStep]:
    """Decide what to do with every row, touching nothing."""
    known = {r["url_canonical"] for r in rows}
    steps: list[RepairStep] = []
    for row in rows:
        url = row["url_canonical"]
        key = row["zotero_key"]
        # The column is `TEXT PRIMARY KEY` without NOT NULL, and SQLite lets a
        # non-integer primary key hold NULL and a BLOB keep its type. Either one
        # raised out of the string tests below and cost the plan for every row.
        if not isinstance(url, str):
            steps.append(RepairStep(url, key, "skip", reason="no text URL stored"))
            continue
        if _is_not_a_url(url):
            steps.append(RepairStep(url, key, "skip", reason="not a URL (regex or wildcard)"))
            continue
        corrected = repair_for_row(url, row["first_seen"])
        if not corrected:
            continue
        if not key:
            steps.append(RepairStep(url, key, "skip", corrected, "claim never completed"))
            continue
        action: Action = "merge" if corrected in known else "rewrite"
        # A rewrite TAKES the corrected URL, the index's primary key. A second
        # damaged copy of the same address is then a duplicate of the first, and
        # planning it as a rewrite too moved its Zotero item before the index
        # UPDATE hit the key -- a failure that left the two stores disagreeing.
        known.add(corrected)
        steps.append(RepairStep(url, key, action, corrected))
    return steps


def apply_repair(
    steps: list[RepairStep],
    *,
    db_path: Path,
    zotero: ZoteroClient,
    connect,
    journal: OperationJournal | None = None,
) -> dict[str, int]:
    """Carry out a plan. `connect` yields a sqlite connection to the index.

    Every rewrite is journalled with the URL it is about to replace. This is the
    one maintenance path whose damage is not recoverable by a human who
    disagrees with it: a trashed item sits in Zotero's trash and a retired row
    sits in the retire journal, but an overwritten URL was recorded nowhere at
    all — it existed only in this plan, in memory, and on stdout.
    """
    if journal is not None:
        return _apply_repair(
            steps, db_path=db_path, zotero=zotero, connect=connect, journal=journal
        )
    # A `with`, not __enter__ and a `finally: __exit__(None, None, None)`: that
    # wrote a clean end record for a run a KeyboardInterrupt or SystemExit had
    # ended, and the journal exists to tell those two apart.
    with OperationJournal(db_path, "repair") as owned:
        return _apply_repair(steps, db_path=db_path, zotero=zotero, connect=connect, journal=owned)


def _apply_repair(
    steps: list[RepairStep],
    *,
    db_path: Path,
    zotero: ZoteroClient,
    connect,
    journal: OperationJournal,
) -> dict[str, int]:
    counts = {"rewrite": 0, "merge": 0, "skip": 0, "failed": 0}
    for step in steps:
        if step.action == "skip":
            counts["skip"] += 1
            continue
        seq = journal.step(
            target=step.zotero_key,
            action=step.action,
            # What is about to be destroyed, not what replaces it. The corrected
            # URL is derivable from the stored one; the stored one is not
            # derivable from anything once it is gone.
            before={"url": step.url, "corrected": step.corrected},
        )
        try:
            if step.action == "rewrite":
                # Both stores or neither. This sequence used to live here, and
                # living here is what let a one-off script do half of it: the
                # pairing was a convention in one function's body rather than an
                # operation anyone could reach for. It is now `move_url`, whose
                # signature cannot be satisfied without a db_path.
                reason = move_url(
                    db_path,
                    zotero,
                    zotero_key=step.zotero_key,
                    old=step.url,
                    new=step.corrected,
                    connect=connect,
                )
                if reason:
                    journal.outcome(seq, "refused", reason)
                    counts["skip"] += 1
                    continue
                journal.outcome(seq, "done")
                counts["rewrite"] += 1
            else:
                survivor = lookup_url(db_path, step.corrected)
                survivor_key = survivor["zotero_key"] if survivor else ""
                # A merge trashes this row's item on the promise that the
                # corrected URL already has one. If it does not, that promise is
                # false and the trash destroys the only real item, leaving an
                # orphan row pointing at nothing. plan_repair() cannot settle
                # this, because it only sees that the corrected URL is present
                # in the index — not whether that row's claim ever completed —
                # and a plan can go stale between the dry run and the apply.
                #
                # Skip, never fall back to a rewrite: the corrected URL already
                # occupies the primary key, so the UPDATE would fail AFTER the
                # Zotero item had been changed, leaving remote and local
                # disagreeing. An unfinished claim is the reservation protocol's
                # to settle, not this pass's.
                if not survivor_key or not zotero.item_exists(survivor_key):
                    logger.warning(
                        "skipping merge of %s: %s has no item to merge into",
                        step.url,
                        step.corrected,
                    )
                    journal.outcome(seq, "refused", "survivor has no item")
                    counts["skip"] += 1
                    continue
                # Provenance moves; state does not. "title:unresolved" describes
                # the DUPLICATE's own title, and carrying it onto a survivor that
                # already has a real one marks a healthy item as junk — and
                # permanently, because title_is_unresolved() trusts the tag over
                # the title it can see.
                tags = [
                    t for t in zotero.get_item_tags(step.zotero_key) if t != UNRESOLVED_TITLE_TAG
                ]
                # The duplicate's row is about to be deleted, so anything still
                # queued against it has nowhere to go. Apply it to the survivor
                # now rather than dropping a sighting on the floor.
                with connect(db_path) as conn:
                    queued = [
                        r[0]
                        for r in conn.execute(
                            "SELECT tag FROM pending_tags WHERE url_canonical = ?",
                            (step.url,),
                        )
                    ]
                    dup = conn.execute(
                        "SELECT first_seen, last_seen FROM url_index WHERE url_canonical = ?",
                        (step.url,),
                    ).fetchone()
                tags = sorted(set(tags) | set(queued))
                # Trash FIRST, then move the tags. The other order left the
                # duplicate's tags on the survivor when the compare-and-swap
                # refused -- half a merge, with the duplicate still live.
                if not zotero.trash_item(step.zotero_key, expect_url=step.url):
                    logger.warning(
                        "skipping merge of %s: it is no longer the item that was planned",
                        step.url,
                    )
                    journal.outcome(seq, "refused", "no longer the planned item")
                    counts["skip"] += 1
                    continue
                if tags:
                    zotero.add_tags(survivor_key, tags)
                with connect(db_path) as conn:
                    merged = conn.execute(
                        "DELETE FROM url_index WHERE url_canonical = ? AND zotero_key = ?",
                        (step.url, step.zotero_key),
                    ).rowcount
                    if merged:
                        conn.execute(
                            "DELETE FROM pending_tags WHERE url_canonical = ?",
                            (step.url,),
                        )
                        # Two rows described ONE source, so the source was first
                        # seen on the earlier of the two dates and last seen on
                        # the later. Keeping only the survivor's own dates threw
                        # away the half of the history the duplicate carried.
                        if dup is not None:
                            conn.execute(
                                "UPDATE url_index SET"
                                " first_seen = MIN(first_seen, ?),"
                                " last_seen = MAX(last_seen, ?)"
                                " WHERE url_canonical = ?",
                                (dup["first_seen"], dup["last_seen"], step.corrected),
                            )
                if not merged:
                    logger.warning(
                        "merged item %s but its index row was replaced; leaving the new row alone",
                        step.zotero_key,
                    )
                journal.outcome(seq, "done" if merged else "refused")
                counts["merge"] += 1
        except Exception as e:  # noqa: BLE001 - one bad row must not stop the pass
            journal.outcome(seq, "failed", str(e))
            logger.error("repair failed for %s: %s", step.url, e)
            counts["failed"] += 1
    return counts

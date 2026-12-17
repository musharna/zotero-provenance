"""Moving a URL, which means moving it in BOTH stores or in neither.

A captured URL is held twice: `item.url` in the Zotero library, and
`url_canonical` in the index, where it is the PRIMARY KEY. They are one
identity with two copies, and changing one alone silently desynchronises them.

That is not hypothetical. On 2026-08-22 a one-off script in a scratch directory
did exactly this to 24 rows:

    with build_client(load_config(), timeout=30.0) as z:
        for o in reps:
            z.update_url(o["key"], o["new"])      # the item. and nothing else.

The library became right and the index stayed wrong. Nine days later `snapshot`
fetched the stale index strings, got 404s, and recorded `gone` -- so a repair
manufactured the link rot the tool exists to report truthfully.

`repair.py` had always done both writes, in the right order, with the right
guards. But that was a CONVENTION living in one function's body, and a
convention cannot bind a script somebody writes at 2am against the client
directly. So the pairing moved here, into an operation whose signature cannot be
satisfied without both stores, and the client's one-store URL write became
private. The next scratch script that reaches for the obvious API gets this one,
because it is the only one there is.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)


def move_url(
    db_path: Path,
    zotero: Any,
    *,
    zotero_key: str,
    old: str,
    new: str,
    connect: Callable[[Path], Any],
) -> str:
    """Move a URL in the library and the index. "" on success, else the reason.

    The item is written FIRST and the index only if that succeeded. The order is
    load-bearing and the failure is asymmetric:

      * item written, index not  -> the index points at a URL the library has
        moved past. Recoverable: the item of record still holds the truth, and
        the row can be made to follow it. This is what actually happened, and
        repairing it in 0.41.0 was bookkeeping.
      * index written, item not  -> the index claims a URL with nothing behind
        it, and the address that WAS captured is gone from both stores. Nothing
        can recover it.

    So the write that can be undone goes first, and everything the index can
    already say no to is asked BEFORE it: a check that runs after the item write
    can only report a half-move, not prevent one. A refusal returns a reason
    rather than raising: every caller is a bulk pass over many rows, and one
    row's stale plan must not end the run. An error (the API, a locked index)
    still raises, after the index has been left exactly as it was.
    """
    if not zotero_key:
        return "row has no zotero key"
    if not new or not new.strip():
        # Both stores would agree afterwards -- on nothing. The captured address
        # would be gone from each, which is the unrecoverable outcome above.
        return "no url to move to"
    if old == new:
        return "already at that url"

    with connect(db_path) as conn:
        # Every caller plans from a snapshot, so both facts the index UPDATE
        # depends on are read again here, before the item is touched.
        row = conn.execute(
            "SELECT zotero_key FROM url_index WHERE url_canonical = ?", (old,)
        ).fetchone()
        if row is None or row[0] != zotero_key:
            logger.warning("not moving %s: its index row is no longer item %s's", old, zotero_key)
            return "index row was replaced"
        if conn.execute("SELECT 1 FROM url_index WHERE url_canonical = ?", (new,)).fetchone():
            # url_canonical is the PRIMARY KEY: the UPDATE below could only
            # raise, and it used to -- after the item had already moved.
            logger.warning("not moving %s: %s is already in the index", old, new)
            return "another row already holds that url"

        # expect_url is carried HERE rather than left to callers. Every caller
        # selects from a snapshot and writes later by key, and optimistic
        # versioning does not cover that gap -- it stops a write racing the
        # final GET, not an edit that landed before it.
        if not zotero._patch_item_url(zotero_key, new, expect_url=old):
            # NOT success. Rewriting the index row anyway would leave it
            # claiming a corrected URL with nothing behind it, and the pass
            # would report a repair that did not happen.
            logger.warning(
                "not moving %s: item %s is gone, trashed, or no longer that item",
                old,
                zotero_key,
            )
            return "item is gone, trashed, or no longer the one selected"

        # The row and its queue move in ONE transaction. As separate statements
        # a failure between them left the row at `new` and its sightings under
        # `old`, an address no row holds and so nothing ever drains. IMMEDIATE
        # takes the write lock up front, so a concurrent capture waits rather
        # than slipping a statement in between.
        conn.execute("BEGIN IMMEDIATE")
        try:
            # ...AND zotero_key: the preflight above cannot see a session that
            # replaced this row while the item was being written, and
            # rewriting by URL alone would move a row that belongs to a
            # different item.
            moved = conn.execute(
                "UPDATE url_index SET url_canonical = ? WHERE url_canonical = ? AND zotero_key = ?",
                (new, old, zotero_key),
            ).rowcount
            if moved:
                # The queue is keyed by URL and the row just moved out from
                # under it. Left behind, those sightings sit under an address no
                # index row will ever revisit: the recurring branch only runs
                # for a URL that is in the index, and this one no longer is.
                conn.execute(
                    "INSERT OR IGNORE INTO pending_tags (url_canonical, tag)"
                    " SELECT ?, tag FROM pending_tags WHERE url_canonical = ?",
                    (new, old),
                )
                conn.execute("DELETE FROM pending_tags WHERE url_canonical = ?", (old,))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    if not moved:
        logger.warning(
            "moved item %s but its index row was replaced; leaving the new row alone",
            zotero_key,
        )
        return "index row was replaced"
    return ""

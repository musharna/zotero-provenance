"""One-off repair pass over items already in the collection.

Capture only re-attempts a title when its URL is cited again, so items that failed
before this existed would wait indefinitely for a recurrence that may never come.
This walks the collection and gives each unresolved item the same retry the
recurrence path performs.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass

from .url_processing import split_url
from .zotero_client import ZoteroClient, title_is_unresolved

logger = logging.getLogger(__name__)

# Zotero asks for a courteous request rate; the wall-clock cost is irrelevant here
# because this runs once, unattended.
DEFAULT_SLEEP_S = 0.4


@dataclass
class BackfillResult:
    examined: int = 0
    fixed: int = 0
    would_fix: int = 0
    still_unresolved: int = 0
    errors: int = 0


def backfill(
    zotero: ZoteroClient,
    title_fetcher: Callable[[str], str],
    *,
    dry_run: bool = False,
    limit: int | None = None,
    sleep_s: float = DEFAULT_SLEEP_S,
    hosts: set[str] | None = None,
    progress: Callable[[BackfillResult], None] | None = None,
) -> BackfillResult:
    """Re-attempt the title of every unresolved item in the collection.

    `hosts` restricts the pass to those hostnames. Most of the backlog is
    structurally unfetchable (publisher WAFs, dead links), so after a fix that
    only helps one host, re-fetching everything spends thousands of requests to
    change a few dozen items.

    `limit` caps the items examined, and the walk stops the moment it is
    reached: pulling one more item from the listing can fetch a whole page,
    and a failure there would throw away the counts of the work already done.
    `sleep_s` is checked before anything is read or written, not on the first
    pause after a write.

    Each item is examined at most once per pass. The listing pages by offset,
    so a capture landing between two pages re-serves an item; fetching it
    again spends a request to learn nothing and counts one item twice.
    """
    if not (math.isfinite(sleep_s) and sleep_s >= 0):
        raise ValueError(f"sleep_s must be a finite number of seconds >= 0, got {sleep_s!r}")
    # Hostnames are case-insensitive; the item side is lowercased below.
    wanted = None if hosts is None else {h.lower() for h in hosts}
    result = BackfillResult()
    if limit is not None and limit <= 0:
        return result
    examined_keys: set[str] = set()
    for item in zotero.iter_collection_items():
        data = item.get("data", {})
        tags = {t["tag"] for t in data.get("tags", [])}
        if not title_is_unresolved(data, tags):
            continue
        url = data.get("url") or ""
        if not url:
            continue
        if wanted is not None and _host(url) not in wanted:
            continue
        key = item.get("key")
        if key is not None:
            if key in examined_keys:
                continue
            examined_keys.add(key)
        result.examined += 1
        try:
            if dry_run:
                # Still spend the fetch — the point of a dry run is to learn how
                # many would actually be recovered, not merely how many are marked.
                # The same acceptance the write path applies: an empty title is
                # not a recovery, it would erase the item's only label.
                title = title_fetcher(url)
                if title and title != url:
                    result.would_fix += 1
                else:
                    result.still_unresolved += 1
            else:
                # Not closed over the snapshot url: add_tags passes the
                # item's CURRENT url, so a title can never land on an item that
                # has become a different source since the walk.
                patched = zotero.add_tags(item["key"], [], title_resolver=title_fetcher)
                if patched:
                    result.fixed += 1
                else:
                    result.still_unresolved += 1
        except Exception as e:  # a bad item must not abort the whole pass
            logger.warning("backfill failed for %s: %s", url, e)
            result.errors += 1
        if progress is not None:
            progress(result)
        if limit is not None and result.examined >= limit:
            break
        if sleep_s:
            time.sleep(sleep_s)
    return result


def _host(url: str) -> str:
    """The url's lowercased hostname, or "" when its authority cannot be parsed.

    A stored URL is not one this module built: `urlsplit` raises on an
    unbalanced or non-address bracket, and that raised out of the whole pass
    from outside the per-item `try`. No host is on no named host.
    """
    parts = split_url(url)
    return "" if parts is None else (parts.hostname or "").lower()

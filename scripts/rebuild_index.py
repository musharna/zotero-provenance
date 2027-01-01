#!/usr/bin/env python3
"""Add the collection's items to an index that does not know them.

Each machine keeps its own index. One that starts empty (a second machine, a lost
state directory) takes every source already in the collection for new and files it
again. This reads the collection and adds a row for each item the index lacks.
It writes the index only: nothing in Zotero changes, and existing rows stay as
they are.

    python scripts/rebuild_index.py            # what it would add
    python scripts/rebuild_index.py --apply    # add it
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from verify_index import _rows as read_index  # noqa: E402
from zotero_capture.cli import build_client  # noqa: E402
from zotero_capture.config import ConfigError, load_config  # noqa: E402
from zotero_capture.delta import seen_dates  # noqa: E402
from zotero_capture.logging_setup import configure_cli_logging  # noqa: E402
from zotero_capture.sqlite_cache import (  # noqa: E402
    FoundRow,
    IndexIdentityMismatch,
    bind_identity,
    insert_found_rows,
)
from zotero_capture.url_processing import canonicalize, is_excluded  # noqa: E402
from zotero_capture.zotero_client import api_base, recorded_content_hash  # noqa: E402


def _found_row(item: dict) -> FoundRow:
    """The row this item would have had. Dates come from its `seen:` tags."""
    data = item["data"]
    seen = [d.isoformat() for d in seen_dates(item)] or [data["dateAdded"][:10]]
    return FoundRow(
        url_canonical=canonicalize(data.get("url") or ""),
        zotero_key=data["key"],
        first_seen=seen[0],
        last_seen=seen[-1],
        content_hash=recorded_content_hash(data),
    )


def plan(rows: list[dict], items: list[dict]) -> tuple[list[FoundRow], Counter[str]]:
    """What to add, and a count of every item by what happens to it.

    Where a link has several items and no row, the one seen first gets the row:
    it holds the history. Where the link has a row, its other items are counted
    and left alone, because choosing between them is a decision about the library.
    """
    keys = {r["zotero_key"] for r in rows} | {r["pending_key"] for r in rows}
    urls = {r["url_canonical"] for r in rows}
    add: list[FoundRow] = []
    counts: Counter[str] = Counter()
    for row in sorted(map(_found_row, items), key=lambda r: (r.first_seen, r.zotero_key)):
        if row.zotero_key in keys:
            counts["indexed"] += 1
        elif not row.url_canonical or is_excluded(row.url_canonical):
            counts["no_source"] += 1
        elif row.url_canonical in urls:
            counts["duplicate"] += 1
        else:
            counts["add"] += 1
            urls.add(row.url_canonical)
            add.append(row)
    return add, counts


def main(argv: list[str] | None = None) -> int:
    configure_cli_logging()
    p = argparse.ArgumentParser(prog="rebuild-index")
    p.add_argument("--apply", action="store_true", help="add the rows")
    p.add_argument("--db-path", default=None)
    args = p.parse_args(argv)

    try:
        config = load_config()
    except ConfigError as e:
        print(f"{p.prog}: {e}", file=sys.stderr)
        return 1
    db_path = Path(args.db_path) if args.db_path else config.db_path

    with build_client(config, timeout=60.0) as zotero:
        items = list(zotero.iter_collection_items())
    # Read after the listing, which takes a minute on a large collection: an item
    # a capture files meanwhile has its row by now.
    rows = read_index(db_path) if db_path.is_file() else []
    add, counts = plan(rows, items)

    print(f"index rows: {len(rows)}    collection items: {len(items)}")
    print(f"{counts['indexed']:6}  already indexed")
    print(f"{counts['add']:6}  to add ({sum(bool(r.content_hash) for r in add)} with a page hash)")
    print(f"{counts['duplicate']:6}  second items for a link that has a row; left alone")
    print(f"{counts['no_source']:6}  without a link capture would store; left alone")
    if not args.apply:
        print("\nDry run. Nothing was changed. Re-run with --apply to carry this out.")
        return 0

    try:
        bind_identity(
            db_path,
            api_origin=api_base(),
            library_type=config.library_type,
            library_id=config.library_id,
            collection_key=config.collection_key,
        )
    except IndexIdentityMismatch as e:
        print(f"refusing to apply: {e}", file=sys.stderr)
        return 2
    print(f"\nadded: {insert_found_rows(db_path, add)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

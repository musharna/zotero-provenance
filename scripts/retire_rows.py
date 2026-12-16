#!/usr/bin/env python3
"""Retire index rows that can never be a source, trashing the items behind them.

Dry run by default: it prints the plan, grouped by reason, and changes nothing.
Pass --apply to carry it out. Retiring uses Zotero's trash, which is recoverable
from any client, never the permanent DELETE.

    python scripts/retire_rows.py            # show the plan
    python scripts/retire_rows.py --apply    # do it

The companion pass is scripts/repair_urls.py, and the two are deliberately not
one tool: repair recovers a URL that has a right answer, retirement removes one
that has none. Sharing a predicate between them is how a repairable row would
get thrown away instead of fixed.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from zotero_capture.cli import build_client  # noqa: E402
from zotero_capture.config import load_config  # noqa: E402
from zotero_capture.retire import (  # noqa: E402
    apply_retire,
    journal_path,
    plan_retire,
)
from zotero_capture.sqlite_cache import (  # noqa: E402
    IndexIdentityMismatch,
    init_db,
    require_identity,
)
from zotero_capture.zotero_client import api_base  # noqa: E402
from zotero_capture.logging_setup import configure_cli_logging  # noqa: E402


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def _connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    """A connection whose `with` commits AND closes.

    `apply_retire` opens one per read and one per write as `with connect(...)`.
    A sqlite3 connection's own `with` only commits, so passing `_connect`
    left two open handles per row for the garbage collector to find.
    """
    with closing(_connect(db_path)) as conn, conn:
        yield conn


_COLUMNS = ("url_canonical", "zotero_key", "pending_key", "claimed_at")


class _Undecodable:
    """Stands in for a TEXT value that is not UTF-8."""


_UNDECODABLE = _Undecodable()


def _decode(raw: bytes) -> str | _Undecodable:
    # A text_factory that raises aborts the whole result set, which is the
    # failure this exists to scope to one row.
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return _UNDECODABLE


def _read_index(db_path: Path) -> tuple[list[dict], int]:
    """The rows the planner can judge, and how many it cannot read.

    One row that is not UTF-8 text made sqlite3 raise for the WHOLE query, and
    a BLOB or NULL key reached the planner as bytes or None and raised there:
    either way, no row could be retired until someone found the bad one by
    hand. An unreadable row is counted and left alone; a destructive tool does
    not act on what it cannot read.
    """
    rows: list[dict] = []
    unreadable = 0
    with closing(_connect(db_path)) as conn:
        conn.text_factory = _decode
        # pending_key and claimed_at are NOT decoration: an empty
        # zotero_key is also the normal state of a claim in flight, and
        # without these columns the planner cannot tell that apart from a
        # row that never had an item. It deleted both.
        for r in conn.execute(
            "SELECT url_canonical, zotero_key, pending_key, claimed_at FROM url_index"
        ):
            row = dict(r)
            if all(isinstance(row[c], str) for c in _COLUMNS):
                rows.append(row)
            else:
                unreadable += 1
    return rows, unreadable


def _read_rows(db_path: Path) -> list[dict]:
    return _read_index(db_path)[0]


def _shown(text: str) -> str:
    """`text` as it may safely be written to a terminal.

    The plan is the review step of a destructive tool, and the rows it lists
    include ones retired FOR holding pasted terminal output. Printed raw, an
    ESC sequence could erase its own plan line or write the reader's
    clipboard, and a bidi override could show a different address from the one
    --apply trashes. Anything `str.isprintable` rejects is shown as its Python
    escape; printable non-ASCII, which a real IRI holds, is left as written.
    """
    return "".join(
        c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text
    )


def main(argv: list[str] | None = None) -> int:
    configure_cli_logging()
    p = argparse.ArgumentParser(prog="retire-rows")
    p.add_argument("--apply", action="store_true", help="carry out the plan")
    p.add_argument(
        "--policy",
        action="store_true",
        help="also retire rows excluded by policy rather than by proof — page\nassets, infrastructure, intranet and private names. These CAN resolve for\nwhoever is on that network, so reaching back and trashing them is a product\ndecision and is opt-in.",
    )
    p.add_argument("--db-path", default=None)
    p.add_argument("--limit", type=int, default=None, help="only the first N steps")
    args = p.parse_args(argv)
    # `if args.limit:` -- 0 is falsy, so the cap on a bulk DESTRUCTIVE run
    # inverted into "no cap" at exactly the value someone reaches for when they
    # want to be careful. A negative one is worse than useless: steps[:-1] is
    # every step but the last.
    if args.limit is not None and args.limit < 0:
        p.error("--limit must not be negative")

    config = load_config()
    db_path = Path(args.db_path) if args.db_path else config.db_path
    init_db(db_path)
    rows, unreadable = _read_index(db_path)
    steps = plan_retire(rows, include_policy=args.policy)
    # Counted against the PLAN, before the slice: computed after `--limit`
    # truncated `steps`, "N more are policy exclusions" reported the rows the
    # limit held back as if policy had.
    held = 0 if args.policy else len(plan_retire(rows, include_policy=True)) - len(steps)
    if args.limit is not None:
        steps = steps[: args.limit]

    by_reason = Counter(s.reason for s in steps)
    if not args.policy:
        if held:
            print(f"({held} more are policy exclusions; pass --policy to include them)")
    if unreadable:
        print(f"({unreadable} could not be read as text and are left alone)")
    total = len(rows) + unreadable
    print(f"index rows: {total}")
    print(f"to retire:  {len(steps)}  ({total - len(steps)} left alone)")
    for reason, n in by_reason.most_common():
        print(f"  {n:4}  {reason}")

    for reason, _ in by_reason.most_common():
        print(f"\n-- {reason}")
        for s in steps:
            if s.reason == reason:
                marker = _shown(s.zotero_key) if s.zotero_key else "(no item)"
                print(f"  {marker:12} {_shown(s.url)}")

    if not args.apply:
        print("\nDry run. Nothing was changed. Re-run with --apply to carry this out.")
        print(
            "Applied runs journal every removed row to "
            f"{journal_path(db_path).name} first: Zotero's trash restores the item, "
            "not the sighting history."
        )
        return 0

    # Verify -- never adopt -- before anything is destroyed. Zotero item keys
    # are library-wide, so a client aimed at another collection still finds and
    # trashes this one's items; the mismatch does not announce itself by
    # failing. Gated on the APPLY, not the plan: showing a plan destroys
    # nothing, and a person diagnosing a mismatch wants to see what it would
    # have done.
    try:
        require_identity(
            db_path,
            api_origin=api_base(),
            library_type=config.library_type,
            library_id=config.library_id,
            collection_key=config.collection_key,
        )
    except IndexIdentityMismatch as e:
        print(f"refusing to apply: {e}", file=sys.stderr)
        return 2

    with build_client(config, timeout=30.0) as zotero:
        counts = apply_retire(steps, db_path=db_path, zotero=zotero, connect=_connection)
    print(
        f"\ntrashed {counts['trashed']}, rows dropped without an item "
        f"{counts['row_only']}, skipped {counts['skipped']}, "
        f"failed {counts['failed']}"
    )
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Repair items captured before title re-enrichment existed.

Capture only retries a title when its URL is cited again, so items that failed
earlier would otherwise wait for a recurrence that may never come. Run this once:

    python3 scripts/backfill_titles.py --dry-run --limit 100   # measure first
    python3 scripts/backfill_titles.py                         # then repair

Pass --host to target a single host after a fix that only helps that host,
instead of re-fetching a backlog that is mostly unfetchable:

    python3 scripts/backfill_titles.py --host en.wikipedia.org --host commons.wikimedia.org

Credentials come from the usual secrets file. Set GITHUB_TOKEN to lift GitHub's
anonymous 60-requests/hour limit before repairing a large repo backlog.
"""

from __future__ import annotations

import argparse
import ipaddress
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit


sys.path.insert(0, str(Path(__file__).resolve().parent))

from zotero_capture.backfill import backfill  # noqa: E402
from zotero_capture.cli import build_client  # noqa: E402
from zotero_capture.config import ConfigError, load_config  # noqa: E402
from zotero_capture.opjournal import OperationJournal  # noqa: E402
from zotero_capture.prune import format_prune_report, prune  # noqa: E402
from zotero_capture.title_fetcher import (  # noqa: E402
    build_fetch_client,
    fetch_title,
)
from zotero_capture.logging_setup import configure_cli_logging  # noqa: E402

# The Stop hook's 1s budget exists to keep a turn snappy. This runs unattended,
# so give slow identifier APIs room to answer instead of failing them for speed.
BACKFILL_TIMEOUT_S = 8.0

# Paging a large collection is the slowest thing here, and Zotero gets slower
# under sustained traffic. The interactive 5s default aborted whole sweeps
# (observed 2026-08-21), so this pass waits instead.
ZOTERO_TIMEOUT_S = 30.0


# Each argument below is checked at parse time, before Zotero is contacted.
# `--sleep -1` used to be accepted: the first item was REPAIRED and only then did
# `time.sleep` raise, so the run died with a traceback after a write and printed
# no report. A value the run cannot use is refused before the run can start.


def _sleep_seconds(value: str) -> float:
    """A pause `time.sleep` will take: not negative, and not past the platform's bound.

    `isfinite` is not that test. `time.sleep` converts to nanoseconds and
    overflows past ~9.2e9 s, a finite value, so `--sleep 1e10` passed an
    `isfinite` guard and still raised after the first write.
    `threading.TIMEOUT_MAX` is the bound the platform publishes for that same
    conversion; `not <=` also refuses NaN.
    """
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if seconds < 0 or not seconds <= threading.TIMEOUT_MAX:
        raise argparse.ArgumentTypeError(
            f"must be a number of seconds from 0 to {threading.TIMEOUT_MAX:.0f}, got {value!r}"
        )
    return seconds


def _limit(value: str) -> int:
    """`--limit` is a count. 0 is a real value; a negative one examined nothing."""
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {value!r}") from None
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {value!r}")
    return n


def _hostname(value: str) -> str:
    """A `--host` value some stored URL can actually have, lowercased.

    backfill() compares it against `urlsplit(url).hostname.lower()`. A value that
    can never equal that (a URL, a port, userinfo, whitespace, brackets) used to
    run the whole walk and report "examined: 0" -- a clean-looking pass over
    nothing. The test is the comparison itself: build a URL on the value and ask
    whether urlsplit reports the value back as its host.
    """
    host = value.lower()
    try:
        # A bare IPv6 literal is how .hostname reports one: unbracketed.
        ipaddress.IPv6Address(host)
        netloc = f"[{host}]"
    except ValueError:
        netloc = host
    try:
        reported = urlsplit(f"http://{netloc}/").hostname
    except ValueError:
        reported = None
    if not host or reported != host or any(c.isspace() for c in host):
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a hostname (want e.g. en.wikipedia.org: no scheme, "
            "port, path or brackets)"
        )
    return host


def main() -> int:
    configure_cli_logging()
    p = argparse.ArgumentParser(prog="backfill-titles")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch titles and report what would be fixed, without writing",
    )
    p.add_argument("--limit", type=_limit, default=None, help="stop after N items")
    p.add_argument(
        "--sleep", type=_sleep_seconds, default=0.4, help="seconds between items (be polite)"
    )
    p.add_argument(
        "--prune",
        action="store_true",
        help="instead of repairing titles, move every item the exclusion rules "
        "reject to the Zotero trash (recoverable). Pair with --dry-run first.",
    )
    p.add_argument(
        "--host",
        action="append",
        dest="hosts",
        type=_hostname,
        metavar="HOSTNAME",
        help="only repair items on this host (repeatable); default is every host",
    )
    args = p.parse_args()
    # Refuse loudly rather than ignore quietly. prune() has no host filter, so
    # `--prune --host X` trashed every excluded item on EVERY host while the
    # operator believed the sweep was scoped to X.
    if args.prune and args.hosts:
        p.error("--host cannot be combined with --prune (prune sweeps every host)")
    hosts = set(args.hosts) if args.hosts else None

    try:
        config = load_config()
    except ConfigError as e:
        print(f"{p.prog}: {e}", file=sys.stderr)
        return 1
    started = time.monotonic()

    if args.prune:
        return _run_prune(config, dry_run=args.dry_run, limit=args.limit, sleep_s=args.sleep)

    def report(r) -> None:
        if r.examined % 25:
            return
        done = r.fixed + r.would_fix
        rate = r.examined / max(time.monotonic() - started, 1e-9)
        print(
            f"  {r.examined} examined | {done} resolved | "
            f"{r.still_unresolved} still unresolved | {r.errors} errors "
            f"| {rate:.1f}/s",
            file=sys.stderr,
            flush=True,
        )

    with (
        # Guarded like every other fetch path: this pass walks thousands of
        # stored URLs unattended, which is exactly where a redirect into a
        # private address would go unnoticed.
        build_fetch_client(timeout=BACKFILL_TIMEOUT_S) as http,
        build_client(config, timeout=ZOTERO_TIMEOUT_S) as zotero,
    ):
        result = backfill(
            zotero,
            lambda url: fetch_title(url, client=http),
            dry_run=args.dry_run,
            limit=args.limit,
            sleep_s=args.sleep,
            hosts=hosts,
            progress=report,
        )

    verb = "would fix" if args.dry_run else "fixed"
    count = result.would_fix if args.dry_run else result.fixed
    print(f"examined         : {result.examined}")
    print(f"{verb:<17}: {count}")
    print(f"still unresolved : {result.still_unresolved}")
    print(f"errors           : {result.errors}")
    return 0


def _run_prune(config, *, dry_run: bool, limit: int | None, sleep_s: float) -> int:
    """Sweep the exclusion rules back over items captured before they existed."""
    with build_client(config, timeout=ZOTERO_TIMEOUT_S) as zotero:
        if dry_run:
            result = prune(zotero, dry_run=True, limit=limit, sleep_s=sleep_s)
        else:
            # Journalled only when it writes. A dry run destroys nothing, and a
            # journal of runs that changed nothing buries the ones that did.
            with OperationJournal(config.db_path, "prune", args=f"limit={limit}") as journal:
                result = prune(zotero, limit=limit, sleep_s=sleep_s, journal=journal)

    for line in format_prune_report(result, dry_run=dry_run):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

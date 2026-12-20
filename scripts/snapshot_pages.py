#!/usr/bin/env python3
"""Hash captured pages, and later ask whether they still say what they said.

A captured item is a URL and a title. If the page is edited, paywalled or taken
down, nothing in the library can show what was actually consulted — the one
thing a provenance record exists to do.

    python3 scripts/snapshot_pages.py --dry-run     # how many lack a hash
    python3 scripts/snapshot_pages.py --limit 200   # hash them
    python3 scripts/snapshot_pages.py --verify      # what has changed since

Unattended by design. `fetch_title` stops reading at `</title>`, so a hash means
reading the whole document, and the Stop hook's budget is the reason the title
fetch is capped at a second in the first place.

A verify pass never rewrites a stored hash. The stored hash is the evidence of
what was consulted; replacing it with what the page says today would destroy the
finding at the moment it was made.
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from zotero_capture.cli import build_client  # noqa: E402
from zotero_capture.config import ConfigError, load_config  # noqa: E402
from zotero_capture.snapshot import (  # noqa: E402
    format_snapshot_report,
    format_verify_report,
    HASH_MAX_BYTES,
    MAX_PENALTY_S,
    _HostPacer,
    hash_page,
    page_is_visible,
    snapshot,
    verify,
)
from zotero_capture.sqlite_cache import _host_boundary  # noqa: E402
from zotero_capture.title_fetcher import build_fetch_client  # noqa: E402
from zotero_capture.logging_setup import configure_cli_logging  # noqa: E402

FETCH_TIMEOUT_S = 15.0
ZOTERO_TIMEOUT_S = 30.0
# Per HOST, not per page. The corpus spans ~960 hosts, so a per-run delay would
# wait between unrelated sites for nothing while still letting a burst of pages
# from one small site go out back to back.
DEFAULT_SLEEP_S = 2.0
# The longest `--sleep` a run can keep. `time.sleep` converts its argument to
# nanoseconds and overflows past ~9.2e9 s -- a FINITE value, so `isfinite` was
# not the test -- and the pacer sleeps up to this plus the largest penalty a
# host can ask for. `threading.TIMEOUT_MAX` is the bound the platform publishes
# for that same conversion.
MAX_SLEEP_S = threading.TIMEOUT_MAX - MAX_PENALTY_S


def main() -> int:
    configure_cli_logging()
    p = argparse.ArgumentParser(prog="snapshot-pages")
    p.add_argument("--dry-run", action="store_true", help="count, do not fetch")
    p.add_argument(
        "--verify",
        action="store_true",
        help="re-read hashed pages and report which have changed",
    )
    p.add_argument("--limit", type=int, default=None, help="only the first N rows")
    p.add_argument(
        "--retry-failed",
        action="store_true",
        help="also re-attempt rows whose last read failed (blocked, timed out, "
        "rate-limited); by default a recorded failure is left alone",
    )
    p.add_argument(
        "--sleep",
        type=float,
        default=DEFAULT_SLEEP_S,
        help="minimum seconds between two requests to the SAME host (be polite)",
    )
    p.add_argument(
        "--only-host",
        help="re-attempt only rows on this host and its subdomains (e.g."
        " 'wikipedia.org' takes en.wikipedia.org but not notwikipedia.org), so a"
        " fix that affects one host family can be proved on it before a wide re-run",
    )
    p.add_argument(
        "--only-outcome",
        help="re-attempt only rows whose last read ended this way (e.g. 'gone'),"
        " so a change to one classification can be re-run without disturbing"
        " hosts that have nothing to do with it",
    )
    p.add_argument(
        "--max-bytes",
        type=int,
        default=HASH_MAX_BYTES,
        help="how much of each document to hash (default %(default)s). A page"
        " larger than this is hashed to exactly its first N bytes and recorded"
        " as covering only that, never as a whole-document hash",
    )
    args = p.parse_args()

    # Refuse loudly rather than ignore quietly. `--dry-run` and `--retry-failed`
    # describe the snapshot pass and have no meaning for a re-read; accepting
    # them here would repeat, in the other direction, the silence that let
    # `--only-host` be dropped on this path for a whole release.
    if args.verify:
        unusable = [
            flag
            for flag, given in (("--dry-run", args.dry_run), ("--retry-failed", args.retry_failed))
            if given
        ]
        if unusable:
            p.error(f"{', '.join(unusable)} cannot be combined with --verify")

    # Refused here for the message; sqlite_cache refuses it again for the
    # mechanism. `if args.limit:` is the wrong test -- 0 is a real value.
    if args.limit is not None and args.limit < 0:
        p.error("--limit must be >= 0")

    # 0 read nothing and stamped sha256("") onto the item as its provenance; a
    # negative cap sliced `chunk[:max_bytes - read]` from the END of whichever
    # chunk came first and recorded the span as negative. Neither is a cap.
    if args.max_bytes < 1:
        p.error("--max-bytes must be >= 1")

    # `time.sleep` refuses a negative or NaN delay and overflows on any delay
    # it cannot convert to nanoseconds, infinite or merely huge. The probe below
    # is the first thing to call it -- at the first corroborated 404, hours into
    # a run, taking the unprinted report with it -- and the pacer, under a
    # host's backoff, overflows on less than the probe does. Written so NaN
    # fails it: every comparison with NaN is false.
    if not 0 <= args.sleep <= MAX_SLEEP_S:
        p.error(f"--sleep must be between 0 and {MAX_SLEEP_S:.0f} seconds")

    # The engine refuses a filter that names no host, as a ValueError after
    # both clients are built. Asked of the engine's own rule, not a copy of it.
    if args.only_host is not None:
        try:
            _host_boundary(args.only_host)
        except ValueError as e:
            p.error(f"--only-host: {e}")

    try:
        config = load_config()
    except ConfigError as e:
        print(f"{p.prog}: {e}", file=sys.stderr)
        return 1
    db_path = config.db_path

    # Read per page inside the loop: `hashed_at` is when THAT page was read,
    # and a run over the whole corpus takes hours.
    def clock() -> str:
        return datetime.now(timezone.utc).isoformat()

    # Every request this CLI sends, page or probe, goes out through this. The
    # engine paces the pages it asks for, but it never sees the probe below, so
    # on its own it timed the next request to that host from the 404 and sent
    # it the moment the probe returned. One `_HostPacer`, stamped where the
    # requests actually leave, rather than a second copy of the rule.
    sent = _HostPacer(args.sleep, sleeper=time.sleep, monotonic=time.monotonic)

    with build_fetch_client(timeout=FETCH_TIMEOUT_S) as http:

        def hasher(url: str, max_bytes: int):
            sent.wait(url)
            return hash_page(url, client=http, max_bytes=max_bytes)

        def visible(url: str) -> bool:
            """Is this URL visible to an anonymous reader? Used only to decide
            whether a 404 is evidence of absence -- see `absence_is_corroborated`.

            Sleeps first: this is always a second request to the SAME host as the
            one that just 404'd, so firing it immediately would break the spacing
            the run promises. Any error other than a clean 404/410 answers False,
            because the question is "did we SEE it", and a timeout did not.

            The full delay is kept even when `sent` would wait less: a 404 that
            came through a redirect was served by the host probed here, which
            `sent` knows only by the name that was asked for.
            """
            if args.sleep:
                time.sleep(args.sleep)
            sent.wait(url)
            return page_is_visible(url, client=http)

        if args.verify:
            for line in format_verify_report(
                verify(
                    db_path,
                    hasher=hasher,
                    clock=clock,
                    limit=args.limit,
                    sleep_s=args.sleep,
                    max_bytes=args.max_bytes,
                    only_outcome=args.only_outcome,
                    only_host=args.only_host,
                )
            ):
                print(line)
            return 0

        if args.dry_run:
            for line in format_snapshot_report(
                snapshot(
                    db_path,
                    zotero=None,
                    hasher=hasher,
                    clock=clock,
                    dry_run=True,
                    limit=args.limit,
                    include_failed=args.retry_failed,
                    only_outcome=args.only_outcome,
                    only_host=args.only_host,
                    sleep_s=args.sleep,
                    max_bytes=args.max_bytes,
                ),
                dry_run=True,
            ):
                print(line)
            return 0

        with build_client(config, timeout=ZOTERO_TIMEOUT_S) as zotero:
            result = snapshot(
                db_path,
                zotero=zotero,
                hasher=hasher,
                clock=clock,
                limit=args.limit,
                include_failed=args.retry_failed,
                only_outcome=args.only_outcome,
                only_host=args.only_host,
                sleep_s=args.sleep,
                max_bytes=args.max_bytes,
                visible=visible,
            )

    for line in format_snapshot_report(result, dry_run=False):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

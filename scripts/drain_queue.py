#!/usr/bin/env python3
"""Retry the captures whose Zotero write failed.

A failed write used to be logged and dropped. Both of capture's own recovery
paths need the URL to be cited AGAIN, so a source cited once, which failed once,
was lost — silently, from a library whose whole purpose is to record what was
actually consulted.

    python3 scripts/drain_queue.py --dry-run    # what is queued
    python3 scripts/drain_queue.py              # work it

Nothing here issues a write of its own: each URL is replayed through
`capture_message`, the same function the Stop hook calls, under its ORIGINAL
sighting date. So a recovered source is filed under the day it was cited, and
the reservation and claim-resolution machinery that already answers "did that
POST commit?" is what answers it here too.

It is the hook's call in the parts that guard a write, not only in name: the
index identity is passed, so a drain under a reconfigured library is refused
exactly as a capture would be. Two outcomes `drain()` cannot see are turned
into a failure of that one entry, which keeps it queued:

  * a REFUSAL (a stale root, an index of another library) returns no errors
    and no deferrals, which reads as a clean run. The plugin declined on
    purpose; the citation it declined is still owed.
  * a URL that no message gives back unchanged. The queue holds canonical
    forms, and canonicalising drops a fragment that can leave a character
    bare-text extraction trims (`https://h/a:#x` is queued as `https://h/a:`,
    which reads back as `https://h/a`). Replaying that writes a different URL
    and dequeues the cited one.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from zotero_capture.capture import capture_message  # noqa: E402
from zotero_capture.cli import build_client  # noqa: E402
from zotero_capture.config import _state_dir, load_config  # noqa: E402
from zotero_capture.drain import drain, format_drain_report  # noqa: E402
from zotero_capture.sqlite_cache import RetryEntry, retry_queue_depth  # noqa: E402
from zotero_capture.title_fetcher import build_fetch_client, fetch_title  # noqa: E402
from zotero_capture.logging_setup import configure_cli_logging  # noqa: E402
from zotero_capture.url_processing import canonicalize, extract_urls  # noqa: E402
from zotero_capture.zotero_client import api_base  # noqa: E402

# Unattended, like the other maintenance passes: give the slow identifier APIs
# room to answer rather than failing them for the hook's interactive budget.
FETCH_TIMEOUT_S = 8.0
ZOTERO_TIMEOUT_S = 30.0

# How the URL is put to capture, in order. Bare first: it is what every entry
# that round-trips was always replayed as. An autolink keeps a trailing `:` `;`
# `!` that prose extraction trims; quotes keep some an autolink re-encodes.
# Each is accepted only if extraction gives back exactly the queued URL.
_FRAMINGS = (("", ""), ("<", ">"), ('"', '"'))


class ReplayRefused(RuntimeError):
    """capture declined the replay as a whole; nothing was written."""


class UnreplayableURL(ValueError):
    """No message makes capture extract exactly this queued URL."""


def replay_message(url: str) -> str:
    """A message from which capture extracts `url` and nothing else."""
    for prefix, suffix in _FRAMINGS:
        message = prefix + url + suffix
        if [canonicalize(u) for u in extract_urls(message)] == [url]:
            return message
    raise UnreplayableURL(
        f"no message reads back as {url!r}; replaying it would write a different "
        "URL, so it stays queued for a person to look at"
    )


def check_replayed(outcome):
    """Raise on a refusal, which `drain()` would otherwise count as recovered."""
    if getattr(outcome, "refused", None):
        raise ReplayRefused(outcome.refused)
    return outcome


def main() -> int:
    configure_cli_logging()
    p = argparse.ArgumentParser(prog="drain-queue")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="report what is queued without retrying anything",
    )
    p.add_argument("--limit", type=int, default=None, help="only the first N entries")
    args = p.parse_args()

    # Refused here for the message; sqlite_cache refuses it again for the
    # mechanism. `if args.limit:` is the wrong test -- 0 is a real value.
    if args.limit is not None and args.limit < 0:
        p.error("--limit must be >= 0")

    config = load_config()
    db_path = config.db_path
    # From the ENVIRONMENT, as cli.py does. `_state_dir({})` resolved to the
    # production directory no matter what the caller set, so an isolated drain
    # journalled its incidents into the live ledger (0.60.0).
    ledger_path = _state_dir(os.environ) / "health.db"
    # The same four fields cli.py binds the index to before a capture writes.
    identity = {
        "api_origin": api_base(),
        "library_type": config.library_type,
        "library_id": config.library_id,
        "collection_key": config.collection_key,
    }

    depth = retry_queue_depth(db_path)
    if not depth:
        print("the retry queue is empty")
        return 0
    print(f"queued: {depth}")

    if args.dry_run:
        for line in format_drain_report(
            drain(db_path, replay=_unreachable, dry_run=True, limit=args.limit),
            dry_run=True,
        ):
            print(line)
        return 0

    with (
        build_fetch_client(timeout=FETCH_TIMEOUT_S) as http,
        build_client(config, timeout=ZOTERO_TIMEOUT_S) as zotero,
    ):

        def replay(entry: RetryEntry):
            # The message is the URL alone. capture_message extracts, excludes
            # and canonicalises it exactly as it would from an assistant turn,
            # so a URL that has since become excluded is dropped here too rather
            # than being forced in by a path that skipped the rules.
            #
            # Both checks raise, which drain() scopes to this entry: it is
            # reported still failing and stays queued, and the pass goes on.
            return check_replayed(
                capture_message(
                    message=replay_message(entry["url_canonical"]),
                    project_slug=entry["project"],
                    context=entry["context"],
                    today=date.fromisoformat(entry["seen_date"]),
                    db_path=db_path,
                    zotero=zotero,
                    title_fetcher=lambda url: fetch_title(url, client=http),
                    origin="assistant",
                    identity=identity,
                    ledger_path=ledger_path,
                )
            )

        result = drain(db_path, replay=replay, limit=args.limit)

    for line in format_drain_report(result, dry_run=False):
        print(line)
    return 0


def _unreachable(entry: RetryEntry):  # pragma: no cover - a dry run never replays
    raise AssertionError("a dry run must not replay")


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Ask GitHub whether the repos we call dead actually exist. Dry run by default.

GitHub 404s a private repository on purpose, so anonymously "deleted" and "not
yours to see" are the same answer. 0.39.0 discriminated the rows whose immediate
parent is itself hidden, but a repo ROOT's parent is a public profile page, which
is visible either way -- leaving rows that assert the owner's own private
repositories are dead links.

A credential settles it, and this is the ONLY place one is used. Capture and
snapshot stay credential-free; nothing here fetches, hashes, or stores repository
content, and the only thing it can change is an outcome label on a URL the
library already holds.

It can only DOWNGRADE. `gone` becomes `not_visible` when the repo is there. A
404 -- even with a token -- stays exactly as it was, because a credential that
cannot see it either has proved nothing about the resource.

    python scripts/corroborate_github.py            # show what it would change
    python scripts/corroborate_github.py --apply
"""

from __future__ import annotations

import argparse
import math
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))

from zotero_capture.config import ConfigError, load_config  # noqa: E402
from zotero_capture.github_visibility import (  # noqa: E402
    UNKNOWN,
    VISIBLE,
    read_token,
    repo_slug,
    repo_visibility,
)
from zotero_capture.logging_setup import configure_cli_logging  # noqa: E402
from zotero_capture.title_fetcher import UnsafeHostError, build_fetch_client  # noqa: E402
from zotero_capture.opjournal import OperationJournal  # noqa: E402
from zotero_capture.snapshot import GONE, NOT_VISIBLE  # noqa: E402
from zotero_capture.sqlite_cache import init_db, row_for_url  # noqa: E402
from zotero_capture.url_processing import split_url  # noqa: E402

# "Could not ask" is not an answer about the repository, and it is per row: a
# timeout on one repo used to raise out of the loop and cost every row GitHub
# HAD confirmed, because the writes come after it. UnsafeHostError is the
# address guard's "api.github.com does not resolve" -- the offline case.
_COULD_NOT_ASK = (httpx.HTTPError, UnsafeHostError)


def _seconds(text: str) -> float:
    """A pause `time.sleep` will take: finite and not negative.

    `float` alone accepted `-1`, `nan` and `inf`, and the run then read the
    token, made its first API call, and only then died in `time.sleep`.
    """
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of seconds: {text!r}") from None
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"must be finite and >= 0, got {text!r}")
    return value


def _repo_root(url: str) -> tuple[str, str] | None:
    """The owner/repo this row names, or None.

    `repo_slug` splits the URL bare, and `https://[::1` -- what the library once
    stored for every IPv6 URL (#53) -- raised out of the candidate listing, so
    one such row meant no row was asked about at all. A URL whose authority
    cannot be parsed names no repository.
    """
    if split_url(url) is None:
        return None
    return repo_slug(url)


def _downgrade(db: Path, row: dict, *, at: str) -> bool:
    """`gone` -> `not_visible` for this row, only if it is still what was read.

    The rows are read once, then every repo is asked -- `--sleep` apart, so
    minutes for a large index -- and a snapshot run may record a newer outcome
    for the same URL meanwhile. Writing blind overwrote that: an `ok` became
    `not_visible`, which is not a downgrade of `gone` at all, and a re-recorded
    `final_url` was replaced by the stale one. Compare and set in ONE statement,
    so there is no window between the check and the write.

    This is `set_fetch_outcome`'s UPDATE with a guard; that function has no way
    to say "only if unchanged", and this is the one caller that needs it.
    """
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.execute("PRAGMA busy_timeout = 5000")
        cursor = conn.execute(
            "UPDATE url_index SET last_outcome = ?, last_attempt_at = ?, final_url = ?"
            " WHERE url_canonical = ? AND last_outcome = ?"
            " AND last_attempt_at IS ? AND final_url IS ?",
            (
                NOT_VISIBLE,
                at,
                row["final_url"] or "",
                row["url_canonical"],
                GONE,
                row["last_attempt_at"],
                row["final_url"],
            ),
        )
    return cursor.rowcount == 1


def main(argv: list[str] | None = None, *, clock=None) -> int:
    configure_cli_logging()
    # Read per ROW inside the loop. One value taken before the loop stamped
    # every downgrade with the run's start -- the `hashed_at` shape (0.61.0).
    clock = clock or (lambda: datetime.now(timezone.utc).isoformat())
    p = argparse.ArgumentParser(prog="corroborate-github")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--db-path", default=None)
    p.add_argument(
        "--sleep",
        type=_seconds,
        default=0.7,
        help="seconds between API calls (GitHub rate limits)",
    )
    args = p.parse_args(argv)

    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"{p.prog}: {e}", file=sys.stderr)
        return 1
    db = Path(args.db_path) if args.db_path else cfg.db_path
    init_db(db)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    with closing(conn):
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT url_canonical, last_outcome, last_attempt_at, final_url FROM url_index"
                " WHERE last_outcome = ?",
                (GONE,),
            )
        ]

    candidates = [(r, _repo_root(r["url_canonical"])) for r in rows]
    candidates = [(r, s) for r, s in candidates if s]
    print(f"{len(rows)} rows marked {GONE}; {len(candidates)} of them name a repo root")
    if not candidates:
        return 0

    token = read_token()
    if not token:
        print("\nNo GitHub token (set GITHUB_TOKEN or run `gh auth login`).")
        print("Nothing is assumed without one -- every answer would be 'unknown'.")
        return 2

    changed, unknown = [], []
    with build_fetch_client(timeout=20.0) as client:
        for r, slug in candidates:
            label = ""
            try:
                v = repo_visibility(slug, client=client, token=token)
            except _COULD_NOT_ASK as e:
                v, label = UNKNOWN, f"could not ask ({type(e).__name__}), unchanged"
            (changed if v == VISIBLE else unknown).append((r, slug))
            label = label or ("EXISTS -> not_visible" if v == VISIBLE else "unknown, unchanged")
            print(f"  {label:22} {slug[0]}/{slug[1]}")
            time.sleep(args.sleep)

    print(f"\nwould downgrade {len(changed)}; leaving {len(unknown)} unchanged")
    if not args.apply:
        print("Dry run. Nothing changed. Re-run with --apply.")
        return 0

    done = refused = 0
    with OperationJournal(db, "corroborate-github", args="--apply") as J:
        for r, slug in changed:
            seq = J.step(
                target=f"{slug[0]}/{slug[1]}",
                action="downgrade",
                # Everything the write replaces. The attempt time is
                # overwritten, so it is recorded here or nowhere.
                before={
                    "url": r["url_canonical"],
                    "outcome": r["last_outcome"],
                    "last_attempt_at": r["last_attempt_at"],
                },
            )
            # final_url is KEPT. '' means "we never found out where the request
            # ended"; the fetch that produced this row's outcome did find out,
            # and downgrading the outcome must not erase the host that
            # answered. Until 0.61.0 this wrote '' over a recorded address.
            if _downgrade(db, r, at=clock()):
                J.outcome(seq, "done")
                done += 1
            else:
                refused += 1
                now = row_for_url(db, r["url_canonical"])
                J.outcome(
                    seq,
                    "refused",
                    "row disappeared"
                    if now is None
                    else f"row changed since it was read (now {now['last_outcome']})",
                )
    print(f"downgraded: {done}")
    if refused:
        print(f"refused: {refused} (changed or deleted since read; see the operations journal)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Ask what a captured source was actually cited FOR.

    python3 scripts/show_claims.py                                 # coverage summary
    python3 scripts/show_claims.py --url https://doi.org/10.1/abc   # one source's claims
    python3 scripts/show_claims.py --search "retract"               # search the claims

The library answers "was this consulted". This answers "for what" -- the
question an audit of your own bibliography actually asks, six months after the
conversation that produced the citation.

LOCAL ONLY. Claim text is stored in the sqlite index on this machine and is
never written to Zotero, never tagged, never synced. The claim is a fragment of
a conversation; the library is not.

Read-only: it never writes a claim, and it does not create an index that is not
there -- a missing index is reported with its path, so a mistyped state
directory cannot pass for an index with nothing in it. (Opening an index that
exists brings its schema current, as every reader of it does.)

Claim text is printed as stored, with two exceptions made at the terminal and
nowhere else: control characters (ESC, BEL, C1) and bidi overrides are shown
escaped, because a claim is a sentence lifted from a conversation that can quote
coloured terminal output or a hostile page; and a character the terminal's
encoding cannot hold is escaped rather than ending the listing.
"""

from __future__ import annotations

import argparse
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from zotero_capture.claims import (  # noqa: E402
    CLAIMS_PER_URL,
    claim_counts,
    claims_for_url,
    format_claims,
    search_claims,
)
from zotero_capture.config import ConfigError, load_config  # noqa: E402
from zotero_capture.logging_setup import configure_cli_logging  # noqa: E402
from zotero_capture.url_processing import canonicalize  # noqa: E402

# SQLite integers are signed 64-bit. A --limit at or past this is larger than
# any table can be, and asking for one more row than it would not fit.
_SQLITE_INT_MAX = 2**63 - 1

# Embedding, override and isolate controls: they reorder what follows them on
# the line, so a claim could display as a different sentence than it is.
_BIDI_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _shown(text: str, encoding: str | None) -> str:
    """`text` as it is safe to put on a terminal writing `encoding`.

    Control characters and bidi controls become their escape spelling, so a
    reader sees that something was there without the terminal acting on it.
    Whatever `encoding` cannot hold is escaped too: one claim in a script the
    terminal lacks must cost that character, not the rest of the listing.
    """
    escaped = "".join(
        c.encode("unicode_escape").decode("ascii")
        if unicodedata.category(c) == "Cc" or c in _BIDI_CONTROLS
        else c
        for c in text
    )
    enc = encoding or "utf-8"
    return escaped.encode(enc, "backslashreplace").decode(enc)


def _emit(line: str = "") -> None:
    print(_shown(line, getattr(sys.stdout, "encoding", None)))


def main() -> int:
    configure_cli_logging()
    p = argparse.ArgumentParser(prog="show-claims")
    p.add_argument(
        "--url",
        default="",
        help="URL to explain: its canonical form, or as cited (host case, a trailing"
        " slash, a fragment and tracking parameters are normalised)",
    )
    p.add_argument("--search", default="", help="substring of a claim or URL")
    p.add_argument(
        "--limit", type=int, default=50, help="most matches to show for --search (negative: all)"
    )
    args = p.parse_args()

    # On POSIX an argv byte that is not UTF-8 arrives as a lone surrogate. No
    # stored claim or URL can contain one, and sqlite refuses to bind it.
    for flag, value in (("--url", args.url), ("--search", args.search)):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            p.error(f"{flag} is not valid UTF-8 text")

    try:
        db_path = load_config().db_path
    except ConfigError as e:
        print(f"show-claims: {e}", file=sys.stderr)
        return 1

    # Opening the index creates it. Checked first so a tool that only reads
    # cannot leave an empty index (and its directories) wherever the
    # configuration happened to point.
    if not db_path.exists():
        _emit(f"no claim index at {db_path}")
        _emit("(nothing has been captured with this state directory; it was not created)")
        return 0

    if args.url:
        # The exact spelling first, so a row keyed under an older
        # canonicalisation is still found; then the form capture stores.
        rows = claims_for_url(db_path, args.url)
        canonical = canonicalize(args.url)
        if not rows and canonical != args.url:
            rows = claims_for_url(db_path, canonical)
            if rows:
                _emit(f"claims for {canonical}")
        if not rows:
            # Distinguishable from "no such URL": this tool cannot tell the two
            # apart and must not imply it can.
            _emit(f"no claims recorded for {args.url}")
            _emit("(the URL may be captured but only ever cited without context)")
            return 0
        for line in format_claims(rows, show_url=False):
            _emit(line)
        if len(rows) >= CLAIMS_PER_URL:
            _emit()
            _emit(
                f"at the cap of {CLAIMS_PER_URL} distinct claims -- newer ones"
                " for this URL are NOT being recorded"
            )
        return 0

    if args.search:
        # One row past the limit is how a cut is told from an exact fit. A
        # negative --limit means all of them, which search_claims spells None.
        unbounded = args.limit < 0 or args.limit >= _SQLITE_INT_MAX
        rows = search_claims(db_path, args.search, limit=None if unbounded else args.limit + 1)
        cut = not unbounded and len(rows) > args.limit
        if cut:
            rows = rows[: args.limit]
        for line in format_claims(rows):
            _emit(line)
        _emit()
        if cut:
            _emit(
                f"the {len(rows)} most recent claim(s) matching {args.search!r}"
                " -- more match; raise --limit to see them"
            )
        else:
            _emit(f"{len(rows)} claim(s) matching {args.search!r}")
        return 0

    links, urls = claim_counts(db_path)
    _emit(f"claim links  : {links}")
    _emit(f"URLs covered : {urls}")
    if not links:
        _emit()
        _emit("Nothing recorded yet. Claims are captured going forward only:")
        _emit("there is no way to recover the sentence around a URL that was")
        _emit("cited before this was built -- the conversation is not kept.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

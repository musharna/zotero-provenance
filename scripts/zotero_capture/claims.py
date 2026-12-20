"""What a captured URL was cited FOR, kept on this machine and nowhere else.

The library records that a source was consulted. It cannot say what the source
was consulted *for* -- which is the question anyone auditing a bibliography
actually asks, and the one a list of URLs cannot answer six months later.

**This never leaves the machine.** The claim is the surrounding sentence of a
conversation, and the Zotero library SYNCS. Three designs were possible: a child
note, a quote in `extra`, or local-only. Local-only is the one where fragments of
conversations do not get pushed to a third party's servers, and it is the
reversible one -- a local row can be promoted to a note later, but a note that
has already synced cannot be recalled. Nothing in this module talks to Zotero,
and `test_claims.py` asserts the text of a claim appears in NO outbound payload
of a real capture, because a privacy property that rests on nobody adding the
wrong import later is a convention, not a guarantee.

The extraction is deliberately dumb: the sentence around the URL, as written. It
does not summarise, infer, or ask a model what the claim "really" was. A stored
sentence can be read and judged by a person; a generated paraphrase is one more
thing that can be wrong about a source, filed under provenance.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from array import array
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from markdown_it.common.entities import entities as _MD_ENTITIES
from markdown_it.common.utils import isValidEntityCode, unescapeAll

from .sqlite_cache import _connect, _limit_clause

# Long enough for a real sentence, short enough that the index does not become a
# copy of the conversation. Truncation is marked, so a reader can see that what
# they are looking at is not the whole of what was said.
CLAIM_MAX_CHARS = 400

# Distinct claims kept per URL. A URL cited fifty times for fifty DIFFERENT
# reasons is vanishingly rare -- repeats collapse onto one row -- so this is a
# runaway bound, not a retention policy. At the cap new claims are REFUSED
# rather than the oldest evicted, which is the same choice the retry queue
# makes, and it keeps the earliest reason a source entered the library: that is
# the provenance, and a later mention is not a better record of it.
CLAIMS_PER_URL = 50

# A sentence ends at .!? followed by space, or at a line break. Bullets and
# headings are therefore their own claims, which is what they are. Abbreviations
# ("e.g.", "Fig. 2") split early; the cost is a short claim, not a wrong one, and
# a heuristic that reads a stored sentence is preferable to one that guesses.
_LEFT_BOUNDARY = re.compile(r"[.!?]\s|\n")
_HAS_WORD = re.compile(r"\w")
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")

# Where a written URL may be said to END. A character from _URL_BODY straight
# after it means the URL goes on (`.../2101.00001` inside `.../2101.00001v2`);
# sentence punctuation means it goes on only if a URL character follows the run
# (`.../x.pdf`, `...?q=1`) and not if prose does (`.../x.`, `(.../x)`). Before
# it, an ASCII URL character means it is the tail of another URL, as the
# original is inside a Wayback link.
_URL_BODY = re.compile(r"[\w/\-~%#=&+@$]")
_URL_BEFORE = re.compile(r"[A-Za-z0-9_/\-~%#=&+@$.]")
_PROSE_TAIL = re.compile(r"""[.,;:!?'")\]}*]+""")

# The rewrites markdown-it applies to a link destination before capture sees
# it: entity references are decoded, a backslash before ASCII punctuation is
# dropped, characters outside its safe set are percent-encoded (a `%` is kept
# only before two hex digits), and an IDN host is punycoded. A bare URL found
# in prose is decoded but not encoded.
_ENTITY = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")
_ASCII_PUNCT = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
_HEX = frozenset("0123456789abcdefABCDEF")
_ENCODER_KEEPS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789;/?:@&=+$,-_.!~*'()#"
)
_PUNYCODE_LABEL = re.compile(r"(?i)(?<![\w-])xn--[a-z0-9-]+")


def _encoded(unit: str, following: str) -> str:
    """`unit` as markdown-it's link encoder writes it; `following` is the text after."""
    out: list[str] = []
    for k, char in enumerate(unit):
        ahead = (unit[k + 1 :] + following)[:2]
        if char in _ENCODER_KEEPS or (char == "%" and len(ahead) == 2 and set(ahead) <= _HEX):
            out.append(char)
        else:
            try:
                out.append(quote(char, safe=""))
            except UnicodeError:  # a lone surrogate has no UTF-8 spelling
                out.append(char)
    return "".join(out)


def _decoded_reference(reference: str, in_destination: bool) -> str:
    """A character reference (`&amp;`, `&#11;`) as markdown-it reads it.

    Its rules, not the HTML parser's: `html.unescape` turns a control or
    noncharacter reference into "", and a unit that decodes to nothing leaves
    an offset with no character behind it, so every later span is misplaced.
    markdown-it never drops one: a link destination keeps an invalid reference
    as written, and prose reads it as U+FFFD.
    """
    if in_destination:
        return unescapeAll(reference)
    name = reference[1:-1]
    if name.startswith("#"):
        code = int(name[2:], 16) if name[1] in "xX" else int(name[1:])
        return chr(code) if isValidEntityCode(code) else "\ufffd"
    return _MD_ENTITIES.get(name, reference)


# Where a URL was written decides how the extractor spells it: in prose,
# references and backslash escapes are decoded; in a link destination, decoded
# and then encoded; in an autolink `<...>`, taken literally and then encoded.
# Each pair is (decode, encode).
_WRITTEN_AS = ((True, False), (True, True), (False, True))


@lru_cache(maxsize=len(_WRITTEN_AS))
def _rewritten(message: str, decode: bool, encode: bool) -> tuple[str, array[int]]:
    """`message` as the extractor would spell it, and where each part came from.

    Returns the rewritten text and, for each of its indices (and its end), the
    index in `message` that a unit starting there came from, or -1 inside a
    unit (one written character can become several). Built once per message,
    and only when a URL is not written verbatim, so each lookup is a `find`.
    """
    out: list[str] = []
    offsets: array[int] = array("q")
    i = 0
    while i < len(message):
        char, width = message[i], 1
        entity = _ENTITY.match(message, i) if decode and char == "&" else None
        if entity is not None:
            char, width = _decoded_reference(entity.group(), encode), entity.end() - i
        elif decode and char == "\\" and i + 1 < len(message) and message[i + 1] in _ASCII_PUNCT:
            char, width = message[i + 1], 2
        if encode:
            char = _encoded(char, message[i + width : i + width + 2])
        offsets.append(i)
        offsets.extend([-1] * (len(char) - 1))
        out.append(char)
        i += width
    offsets.append(len(message))
    return "".join(out), offsets


def _authority_end(raw: str, host_start: int) -> int:
    """Index of the first `/`, `?` or `#` at or after `host_start`, else len(raw)."""
    ends = [found for found in (raw.find(stop, host_start) for stop in "/?#") if found >= 0]
    return min(ends, default=len(raw))


def _decode_punycode(raw: str) -> str:
    """`raw` with each punycoded host label written back in Unicode."""
    scheme_end = raw.find("://")
    if scheme_end < 0:
        return raw
    host_start = scheme_end + 3
    host_end = _authority_end(raw, host_start)

    def decoded(label: re.Match[str]) -> str:
        try:
            return label.group()[4:].encode("ascii").decode("punycode")
        except UnicodeError:
            return label.group()

    host = _PUNYCODE_LABEL.sub(decoded, raw[host_start:host_end])
    return raw[:host_start] + host + raw[host_end:]


def _is_whole(message: str, start: int, end: int) -> bool:
    """True if the URL written at [start, end) is not part of a longer one."""
    if start > 0 and _URL_BEFORE.match(message, start - 1):
        return False
    if end >= len(message):
        return True
    if _URL_BODY.match(message, end):
        return False
    tail = _PROSE_TAIL.match(message, end)
    if tail is None:
        return True
    return tail.end() >= len(message) or not _URL_BODY.match(message, tail.end())


def _locate(message: str, raw_url: str) -> tuple[int, int] | None:
    """The span where `raw_url` is first written as a URL of its own.

    Capture hands over the URL as the extractor SPELLED it, which is not always
    a substring of the message, and a plain substring search also finds it
    inside a longer URL written earlier. A verbatim mention is looked for
    first; only if none is a whole URL is the message rewritten the way the
    extractor rewrites a URL and searched again. If no mention is a whole URL,
    the first one found is used, as before.
    """
    first: tuple[int, int] | None = None
    at = message.find(raw_url)
    while at >= 0:
        end = at + len(raw_url)
        if _is_whole(message, at, end):
            return at, end
        first = first or (at, end)
        at = message.find(raw_url, at + 1)
    scheme_end = raw_url.find("://")
    spellings = list(dict.fromkeys([raw_url, _decode_punycode(raw_url)]))
    # Scheme and host are written as they are spelled (an IDN host in Unicode),
    # so a message that writes neither cannot hold the URL in any spelling.
    if scheme_end <= 0 or not any(
        spelling[: _authority_end(spelling, scheme_end + 3)] in message for spelling in spellings
    ):
        return first

    # The encoded text percent-encodes an IDN host where the extractor
    # punycoded it, so it is searched for the decoded host encoded the same
    # way; the encoder keeps an existing escape, so the path is unchanged.
    by_text = {
        False: spellings,
        True: list(dict.fromkeys([*spellings, _encoded(spellings[-1], "")])),
    }
    whole: list[tuple[int, int]] = []
    rewritten: list[tuple[int, int]] = []
    for decode, encode in _WRITTEN_AS:
        text, offsets = _rewritten(message, decode, encode)
        for spelling in by_text[encode]:
            at = text.find(spelling)
            while at >= 0:
                start, end = offsets[at], offsets[at + len(spelling)]
                if start >= 0 and end >= 0:
                    if _is_whole(message, start, end):
                        whole.append((start, end))
                        break
                    rewritten.append((start, end))
                at = text.find(spelling, at + 1)
    if whole:
        return min(whole)
    return first or min(rewritten, default=None)


def claim_for(message: str, raw_url: str) -> str:
    """The sentence `raw_url` appears in, or "" if it appears without one.

    `raw_url` is found as it is written, which may differ from how the
    extractor spells it (`café` for `caf%C3%A9`, `&amp;` for `&`), and as a
    URL of its own rather than the head of a longer one. An empty `raw_url`
    appears in no sentence.

    Scanning never enters the URL's own span -- a URL is full of dots and would
    otherwise be split into a "sentence" of its own tail.
    """
    span = _locate(message, raw_url) if raw_url else None
    if span is None:
        return ""
    start, end = span

    left = 0
    for match in _LEFT_BOUNDARY.finditer(message, 0, start):
        left = match.end()
    right = len(message)
    for match in _LEFT_BOUNDARY.finditer(message, end):
        right = match.start() + 1 if message[match.start()] != "\n" else match.start()
        break

    # Half of a surrogate pair (JSON can carry one: an emoji cut in two) cannot
    # be encoded for storage, and would cost the whole claim; it is marked.
    sentence = _LONE_SURROGATE.sub("\ufffd", " ".join(message[left:right].split()))
    # A URL on a line by itself is not a claim about anything. Storing the bare
    # URL back as its own justification would fill the table with rows that
    # answer the question with the question. Both spellings are removed: a
    # markdown link whose label is the URL is written one way and parsed another.
    without_url = f"{message[left:start]} {message[end:right]}"
    for spelling in (raw_url, message[start:end]):
        without_url = without_url.replace(spelling, " ")
    if not _HAS_WORD.search(without_url):
        return ""
    if len(sentence) > CLAIM_MAX_CHARS:
        cut = sentence.rfind(" ", 0, CLAIM_MAX_CHARS)
        sentence = sentence[: cut if cut > 0 else CLAIM_MAX_CHARS].rstrip() + " […]"
    return sentence


def record_claim(
    db_path: Path,
    *,
    url_canonical: str,
    claim: str,
    project: str,
    context: str,
    origin: str,
    now: str,
    seen_date: str = "",
) -> bool:
    """Store one claim link. Returns False if it was refused at the cap.

    The same sentence citing the same URL again is one link seen twice, not two
    links: `times_seen` counts, and `last_seen` moves -- forward only. Sessions
    read their clocks before they write, so an earlier sighting can land later;
    it widens `first_seen` back instead of moving `last_seen` back.

    `now` is an instant (capture's clock is UTC); `seen_date` is the DAY the
    sighting is filed under, the same date its `seen:` tag and accessDate carry.
    They differ for an evening capture west of UTC, so the day is stored rather
    than read off the instant, and moves with `last_seen`. "" records no day.

    The cap check and the write are ONE statement. A write statement takes
    SQLite's write lock before it reads, so two sessions cannot both see room
    for the last slot; as two statements in autocommit, they could.
    """
    if not claim:
        return False
    with closing(_connect(db_path)) as conn:
        cursor = conn.execute(
            """
            INSERT INTO claim_link (url_canonical, claim, project, context,
                                    origin, first_seen, last_seen, times_seen,
                                    last_seen_date)
            SELECT ?, ?, ?, ?, ?, ?, ?, 1, ?
            WHERE EXISTS (SELECT 1 FROM claim_link WHERE url_canonical = ? AND claim = ?)
               OR (SELECT COUNT(*) FROM claim_link WHERE url_canonical = ?) < ?
            ON CONFLICT(url_canonical, claim) DO UPDATE SET
                first_seen = MIN(first_seen, excluded.first_seen),
                last_seen  = MAX(last_seen, excluded.last_seen),
                last_seen_date = CASE WHEN excluded.last_seen >= last_seen
                                      THEN excluded.last_seen_date
                                      ELSE last_seen_date END,
                times_seen = times_seen + 1
            """,
            (
                url_canonical,
                claim,
                project,
                context,
                origin,
                now,
                now,
                seen_date,
                url_canonical,
                claim,
                url_canonical,
                CLAIMS_PER_URL,
            ),
        )
        return cursor.rowcount > 0


def claims_for_url(db_path: Path, url_canonical: str) -> list[sqlite3.Row]:
    with closing(_connect(db_path)) as conn:
        return list(
            conn.execute(
                "SELECT * FROM claim_link WHERE url_canonical = ? ORDER BY last_seen DESC",
                (url_canonical,),
            )
        )


def search_claims(db_path: Path, term: str, *, limit: int | None = 50) -> list[sqlite3.Row]:
    """Claims whose text or URL contains `term`. The point of storing them.

    A substring, not a pattern: `%` and `_` in `term` match only themselves.
    ASCII letters match either case, as LIKE does. `limit=None` is every match;
    a negative limit is refused, by the rule every LIMIT in the index follows.
    """
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    sql = (
        "SELECT * FROM claim_link"
        " WHERE claim LIKE ? ESCAPE '\\' OR url_canonical LIKE ? ESCAPE '\\'"
        " ORDER BY last_seen DESC"
    )
    sql += _limit_clause(limit)
    with closing(_connect(db_path)) as conn:
        return list(conn.execute(sql, (pattern, pattern)))


def claim_counts(db_path: Path) -> tuple[int, int]:
    """(claim links, URLs carrying at least one) -- what coverage looks like."""
    with closing(_connect(db_path)) as conn:
        (links,) = conn.execute("SELECT COUNT(*) FROM claim_link").fetchone()
        (urls,) = conn.execute("SELECT COUNT(DISTINCT url_canonical) FROM claim_link").fetchone()
    return links, urls


# Characters that reorder how the rest of a line is DISPLAYED (embeddings,
# overrides, isolates): the bidi controls of CVE-2021-42574.
_BIDI_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _shown(text: str) -> str:
    """`text` with each control character written as an escape.

    A claim is a sentence of conversation, and whitespace folding keeps ESC and
    BEL: printed raw, a stored OSC sequence retitles the terminal or writes the
    clipboard when the claims are merely listed. Escaped, not dropped, so the
    reader can see that something was there.
    """
    return "".join(
        (f"\\x{ord(c):02x}" if ord(c) < 0x100 else f"\\u{ord(c):04x}")
        if unicodedata.category(c) == "Cc" or c in _BIDI_CONTROLS
        else c
        for c in text
    )


def format_claims(rows: list[sqlite3.Row], *, show_url: bool = True) -> list[str]:
    """Rows as terminal lines. Stored text is shown with controls escaped.

    A row is dated by the day its last sighting was filed under. A row written
    before that day was stored has only the instant, and shows its date.
    """
    lines: list[str] = []
    for row in rows:
        if show_url:
            lines.append(_shown(row["url_canonical"]))
        seen = row["last_seen_date"] or row["last_seen"][:10]
        if row["times_seen"] > 1:
            seen += f" (x{row['times_seen']})"
        lines.append(_shown(f"  {seen}  [{row['project']}] {row['claim']}"))
    return lines

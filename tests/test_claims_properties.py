"""Invariants of `claims.py`, checked over generated tables of inputs.

hypothesis is not a dev dependency of this repo, so the generators below are a
seeded `random.Random`: the same cases every run, many more of them than a
hand-written table, and each failure names the case that broke. Every property
states what the module promises its callers, and each test carries a positive
control so it cannot pass by checking nothing.
"""

from __future__ import annotations

import random
import unicodedata
from pathlib import Path

import pytest

from zotero_capture import claims
from zotero_capture.claims import (
    CLAIM_MAX_CHARS,
    CLAIMS_PER_URL,
    claim_counts,
    claim_for,
    claims_for_url,
    format_claims,
    record_claim,
    search_claims,
)
from zotero_capture.sqlite_cache import init_db
from zotero_capture.url_processing import extract_urls

MARKER = " […]"

# Prose, punctuation and the characters the extractor rewrites or that sit on a
# sentence boundary. Generated messages are built from these.
WORDS = [
    "ants", "recruit", "nestmates", "Fig.", "e.g.", "Résumé", "蚂蚁", "naïve",
    "50%", "a_b", "x\\y", "&amp;", "&#x41;", "&#11;", "&#x7f;", "&#xfdd0;", "&bogus;",
    "(see", "below)", "—", "it's",
    "\u202eflip", "\x1bbad", "\x07", "🐜", "?", "!", ".", ",", ";", ":",
]  # fmt: skip
SEPARATORS = [" ", " ", " ", "  ", "\t", "\n", ". ", "! ", "? ", ".\n", "\n\n", "\r\n"]
URL_PATHS = [
    "paper", "paper-v2", "a.b/c.html", "café", "a?x=1&y=2", "x_y", "Mercury_(planet)",
    "2101.00001", "2101.00001v2", "%41", "~u/doc", "a,b", "a&#11;b", "a&#x41;b", "",
]  # fmt: skip
URL_FORMS = [
    "{u}", "[the study]({u})", "<{u}>", "**[label]({u})**", "({u})", "{u}.", '"{u}"',
    '<a href="{u}">t</a>',
]  # fmt: skip


def _url(rng: random.Random) -> str:
    host = rng.choice(["fixturehost.org", "sub.fixturehost.org", "café.fixturehost.org"])
    return f"https://{host}/{rng.choice(URL_PATHS)}"


def _message(rng: random.Random) -> str:
    parts: list[str] = []
    for _ in range(rng.randint(0, 40)):
        roll = rng.random()
        if roll < 0.15:
            parts.append(rng.choice(URL_FORMS).format(u=_url(rng)))
        elif roll < 0.2:
            parts.append(rng.choice(WORDS) * rng.randint(20, 80))  # a long run
        else:
            parts.append(rng.choice(WORDS))
        parts.append(rng.choice(SEPARATORS))
    return "".join(parts)


MESSAGES = [_message(random.Random(seed)) for seed in range(400)]
EDGE_MESSAGES = [
    "",
    " ",
    "\n\n\n",
    "https://fixturehost.org/paper",
    "x" * 10_000 + " https://fixturehost.org/paper " + "y" * 10_000,
    "See https://fixturehost.org/" + "p" * 5_000 + " for details.",
    "\ud800 lone surrogate near https://fixturehost.org/paper.",
    "https://fixturehost.org/paper" * 50,
    ". . . https://fixturehost.org/paper ! ? .",
]
EDGE_URLS = ["", " ", "https://", "https://fixturehost.org/paper", "not a url", "\ud800", "é"]


def _cases():
    for message in MESSAGES + EDGE_MESSAGES:
        for raw in extract_urls(message):
            yield message, raw, True
        for raw in EDGE_URLS:
            yield message, raw, False


CASES = list(_cases())


def test_the_generated_table_exercises_every_branch_of_interest() -> None:
    """Positive control for the properties below: they mean something only if
    the table holds claims, truncated claims, bare URLs, and rewritten URLs."""
    results = [(m, r, claim_for(m, r)) for m, r, _ in CASES]
    claims_found = [c for _, _, c in results if c]
    assert len(claims_found) > 200
    assert any(c.endswith(MARKER) for c in claims_found)
    assert any(not c for m, r, c in results if r and r in m)
    assert any(c for m, r, c in results if r and r not in m), "a rewritten URL found"


def test_a_claim_is_one_bounded_line_of_folded_text() -> None:
    """Whatever the input, a claim is "" or one line: no line break, no
    leading/trailing/double whitespace, and at most CLAIM_MAX_CHARS plus the
    truncation marker, and it can be stored (encodes as UTF-8). It never raises."""
    for message, raw, _ in CASES:
        claim = claim_for(message, raw)
        assert isinstance(claim, str)
        if not claim:
            continue
        claim.encode("utf-8")  # raises, naming the character, if it cannot be stored
        assert claim == " ".join(claim.split()), (message, raw, claim)
        assert len(claim) <= CLAIM_MAX_CHARS + len(MARKER), (message, raw)
        if len(claim) > CLAIM_MAX_CHARS:
            assert claim.endswith(MARKER)


def _extracted_from(written: str) -> set[str]:
    """What the real extractor makes of `written` as prose, a link and an autolink.

    An oracle that shares nothing with `claims._locate`: if `_locate` picks a
    span that is not the URL, the extractor will not read `raw` out of it."""
    return {
        written,
        *extract_urls(written),
        *extract_urls(f"<{written}>"),
        *extract_urls(f"[x](<{written}>)"),
        *extract_urls(f"[x]({written})"),
    }


def test_the_located_span_is_the_url_as_the_extractor_reads_it() -> None:
    """Checked against the extractor, not against `_locate` itself: the text
    `_locate` returns for an extracted URL reads back as that URL."""
    checked = rewritten = 0
    for message, raw, extracted in CASES:
        if not extracted:
            continue
        span = claims._locate(message, raw)
        assert span is not None, (message, raw)
        written = message[span[0] : span[1]]
        assert raw in _extracted_from(written), (message, raw, written)
        checked += 1
        rewritten += written != raw
    # Positive controls: many spans checked, and many of them found only by
    # rewriting, which is where an offset error would show.
    assert checked > 500 and rewritten > 100, (checked, rewritten)


def test_the_rewritten_text_maps_every_unit_back_to_the_message() -> None:
    """`_rewritten`'s offsets have one entry per rewritten character plus its
    end, start at 0, end at len(message), and the unit edges increase strictly:
    a unit that decoded to nothing would break the first rule."""
    for message in MESSAGES + EDGE_MESSAGES:
        for decode, encode in claims._WRITTEN_AS:
            text, offsets = claims._rewritten(message, decode, encode)
            assert len(offsets) == len(text) + 1, (message, encode)
            edges = [o for o in offsets if o >= 0]
            assert offsets[-1] == len(message)
            if message:
                assert offsets[0] == 0
            assert edges == sorted(set(edges)), (message, encode)


def test_an_untruncated_claim_contains_the_url_as_written_and_is_a_fixed_point() -> None:
    """The claim is the sentence the URL is IN: it holds the URL as the message
    wrote it, and finding the claim of the claim gives the claim back. The span
    used here is checked against the extractor by the test above."""
    checked = 0
    for message, raw, extracted in CASES:
        claim = claim_for(message, raw)
        if not claim or claim.endswith(MARKER) or not extracted or "\ufffd" in claim:
            continue
        span = claims._locate(message, raw)
        assert span is not None
        written = " ".join(message[span[0] : span[1]].split())
        assert written in claim, (message, raw, claim)
        assert claim_for(claim, raw) == claim, (message, raw, claim)
        checked += 1
    assert checked > 100  # positive control


def test_a_claim_never_reaches_across_a_line_break() -> None:
    """A bullet or heading is its own claim: the claim's text is all on the
    line the URL is written on."""
    checked = 0
    for message, raw, _ in CASES:
        claim = claim_for(message, raw)
        if not claim or claim.endswith(MARKER) or "\ufffd" in claim:
            continue
        start, end = claims._locate(message, raw)
        line_start = message.rfind("\n", 0, start) + 1
        line_end = message.find("\n", end)
        line = " ".join(message[line_start : None if line_end < 0 else line_end].split())
        assert claim in line, (message, raw, claim)
        checked += 1
    assert checked > 100


def test_a_url_and_nothing_else_is_never_a_claim() -> None:
    for form in URL_FORMS:
        for path in URL_PATHS:
            url = f"https://fixturehost.org/{path}"
            line = form.format(u=url)
            for message in (line, f"Intro.\n{line}\nOutro.", f"{line}\n{line}"):
                for raw in extract_urls(message):
                    claim = claim_for(message, raw)
                    # `[the study](url)` and `<a ...>t</a>` carry a label, and a
                    # label is a claim; nothing else here does.
                    has_label = "the study" in line or "label" in line or ">t<" in line
                    assert bool(claim) == has_label, (message, raw, claim)


# --- storage ------------------------------------------------------------------


@pytest.fixture
def db(tmp_db: Path) -> Path:
    init_db(tmp_db)
    return tmp_db


@pytest.mark.parametrize("seed", range(4))
def test_storage_matches_a_model_of_the_cap_and_the_clock(db, seed) -> None:
    """Over a random sequence of sightings, the table holds exactly what a
    plain-Python model of the documented rules holds: per URL, the first
    CLAIMS_PER_URL distinct claims and no others; for each, times_seen counts
    its accepted sightings, first_seen is the earliest and last_seen the latest
    of them; and record_claim returns True exactly when it stored or counted."""
    rng = random.Random(seed)
    urls = [f"https://fixturehost.org/{i}" for i in range(3)]
    model: dict[tuple[str, str], dict] = {}
    for _ in range(600):
        url = rng.choice(urls)
        claim = "" if rng.random() < 0.1 else f"Claim {rng.randint(0, 70)}."
        now = f"2026-08-{rng.randint(1, 28):02d}T{rng.randint(0, 23):02d}:00:00+00:00"
        distinct = sum(1 for u, _ in model if u == url)
        accepted = bool(claim) and ((url, claim) in model or distinct < CLAIMS_PER_URL)
        got = record_claim(
            db, url_canonical=url, claim=claim, project="p", context="c", origin="o", now=now
        )
        assert got is accepted
        if accepted:
            row = model.setdefault((url, claim), {"times": 0, "first": now, "last": now})
            row["times"] += 1
            row["first"] = min(row["first"], now)
            row["last"] = max(row["last"], now)

    stored = {}
    for url in urls:
        rows = claims_for_url(db, url)
        assert len(rows) <= CLAIMS_PER_URL
        assert [r["last_seen"] for r in rows] == sorted(
            (r["last_seen"] for r in rows), reverse=True
        )
        for r in rows:
            stored[(url, r["claim"])] = {
                "times": r["times_seen"],
                "first": r["first_seen"],
                "last": r["last_seen"],
            }
    assert stored == model
    assert claim_counts(db) == (len(model), len({u for u, _ in model}))
    # Positive control: the sequence really reached the cap on some URL.
    assert any(sum(1 for u, _ in model if u == url) == CLAIMS_PER_URL for url in urls)


SEARCH_CLAIMS = [
    "Efficacy was 50% at the higher dose.",
    "Efficacy was 50 mg.",
    "See the var_name field.",
    "See the varxname field.",
    "A backslash \\ here.",
    "Quote ' and \" here.",
    "Résumé of ÉTUDE results.",
    "蚂蚁 recruit nestmates.",
    "Percent %% twice.",
]
SEARCH_TERMS = [
    "", "%", "_", "\\", "50%", "var_name", "' and \"", "%%", "efficacy", "EFFICACY",
    "étude", "ÉTUDE", "蚂蚁", "fixturehost.org/s1", "x", "'; DROP TABLE claim_link; --",
]  # fmt: skip


def _ascii_fold(s: str) -> str:
    return "".join(c.lower() if c.isascii() else c for c in s)


def test_search_is_an_ascii_case_insensitive_substring_match(db) -> None:
    """Model: a row matches iff `term` is a substring of its claim or URL,
    folding only ASCII case (what LIKE folds). Nothing in `term` is a pattern."""
    for i, claim in enumerate(SEARCH_CLAIMS):
        record_claim(
            db,
            url_canonical=f"https://fixturehost.org/s{i}",
            claim=claim,
            project="p",
            context="c",
            origin="o",
            now=f"2026-08-27T00:00:{i:02d}",
        )
    for term in SEARCH_TERMS:
        got = {r["claim"] for r in search_claims(db, term, limit=1000)}
        want = {
            c
            for i, c in enumerate(SEARCH_CLAIMS)
            if _ascii_fold(term) in _ascii_fold(c)
            or _ascii_fold(term) in _ascii_fold(f"https://fixturehost.org/s{i}")
        }
        assert got == want, term
    # Positive control: the table is still there after the injection-shaped term.
    assert claim_counts(db) == (len(SEARCH_CLAIMS), len(SEARCH_CLAIMS))
    assert len(search_claims(db, "", limit=3)) == 3


def _is_control(c: str) -> bool:
    return (
        unicodedata.category(c) == "Cc"
        or c in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
    )


def test_formatted_lines_carry_no_control_characters(db) -> None:
    """Over every claim the generated table produces, stored and listed back,
    no printed line holds a control character; a claim with none prints as
    stored."""
    stored = 0
    for k, (message, raw, _) in enumerate(CASES):
        claim = claim_for(message, raw)
        if claim and record_claim(
            db,
            url_canonical=f"https://fixturehost.org/{k % 40}",
            claim=claim,
            project="p",
            context="c",
            origin="o",
            now="2026-08-27T00:00:00",
        ):
            stored += 1
    rows = [r for k in range(40) for r in claims_for_url(db, f"https://fixturehost.org/{k}")]
    lines = format_claims(rows)
    assert stored > 100 and len(lines) == 2 * len(rows)
    escaped = 0
    for row, line in zip(rows, lines[1::2]):
        assert not any(_is_control(c) for c in line), repr(line)
        if any(_is_control(c) for c in row["claim"]):
            escaped += 1
        else:
            assert line.endswith(f"[p] {row['claim']}")
    assert escaped > 0  # positive control: the table did hold control characters

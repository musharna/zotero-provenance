"""Edge inputs on which `claims.py` recorded the wrong thing, or nothing.

Each test here was run against the code before its fix and seen to fail for the
reason in its docstring; each carries the positive control that the ordinary
path still works, in the same test.

Every URL below is located the way capture locates it: the spelling comes from
the real `extract_urls`, not from a hand-written string, because the bug class
these tests exist for is "the extractor's spelling is not the text's spelling".
"""

from __future__ import annotations

import sqlite3
import threading
import unicodedata
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from zotero_capture import claims
from zotero_capture.capture import capture_message
from zotero_capture.claims import (
    CLAIMS_PER_URL,
    claim_for,
    claims_for_url,
    format_claims,
    record_claim,
    search_claims,
)
from zotero_capture.sqlite_cache import _connect, init_db
from zotero_capture.url_processing import extract_urls


@pytest.fixture
def db(tmp_db: Path) -> Path:
    init_db(tmp_db)
    return tmp_db


def _record(db: Path, claim: str, *, url: str = "https://fixturehost.org/p", now: str) -> bool:
    return record_claim(
        db,
        url_canonical=url,
        claim=claim,
        project="home",
        context="general",
        origin="assistant",
        now=now,
    )


def _claims_by_url(message: str) -> dict[str, str]:
    """What capture would store for each URL in `message`."""
    return {raw: claim_for(message, raw) for raw in extract_urls(message)}


# --- a URL that is a prefix of another URL ----------------------------------


@pytest.mark.parametrize(
    ("message", "short", "long_"),
    [
        # An arXiv version suffix: the unversioned id is a prefix of v2's.
        (
            "The v2 https://arxiv.org/abs/2101.00001v2 fixes the sign error.\n"
            "Originally https://arxiv.org/abs/2101.00001 claimed the opposite.",
            "https://arxiv.org/abs/2101.00001",
            "https://arxiv.org/abs/2101.00001v2",
        ),
        # A disambiguated Wikipedia title extends the bare one.
        (
            "Mercury https://en.wikipedia.org/wiki/Mercury_(planet) is a planet. "
            "The element https://en.wikipedia.org/wiki/Mercury is a metal.",
            "https://en.wikipedia.org/wiki/Mercury",
            "https://en.wikipedia.org/wiki/Mercury_(planet)",
        ),
        # A parent path is a prefix of its child.
        (
            "The index https://fixturehost.org/docs/api lists every call. "
            "Retries are described at https://fixturehost.org/docs for clients.",
            "https://fixturehost.org/docs",
            "https://fixturehost.org/docs/api",
        ),
    ],
)
def test_a_url_that_prefixes_another_gets_its_own_sentence(message, short, long_) -> None:
    """`message.find(raw)` matched the short URL INSIDE the longer one written
    first, so the short URL was filed under the other source's sentence -- a
    wrong provenance record, not a missing one."""
    got = _claims_by_url(message)
    assert set(got) == {short, long_}, "the extractor must see both URLs"
    # Each claim is the sentence its own URL is in, and not the other's.
    assert short in got[short]
    assert long_ not in got[short]
    # Positive control: the longer URL, found first, keeps its own sentence.
    assert long_ in got[long_]
    assert got[short] != got[long_]


def test_a_url_embedded_in_an_archive_link_gets_its_own_sentence() -> None:
    """A Wayback URL carries the original URL as its tail; the original's
    first raw occurrence is inside the archive link."""
    archive = "https://web.archive.org/web/2020/https://fixturehost.org/paper"
    original = "https://fixturehost.org/paper"
    message = (
        f"An archived copy is at {archive} for safety.\nThe live {original} says the dose is 5 mg."
    )
    got = _claims_by_url(message)
    assert set(got) == {archive, original}
    assert got[original] == f"The live {original} says the dose is 5 mg."
    assert got[archive] == f"An archived copy is at {archive} for safety."


def test_the_only_mention_still_wins_when_no_mention_is_clean() -> None:
    """Positive control for the boundary rule: when the URL is never written as
    a token of its own, the first mention is still used, as before, rather than
    losing the claim."""
    url = "https://fixturehost.org/paper"
    message = f"Read {url}x today."
    assert claim_for(message, url) == message


# --- a URL the extractor spells differently from the text ------------------


@pytest.mark.parametrize(
    "written",
    [
        "[the café paper](https://fixturehost.org/café)",  # non-ASCII path
        "[the paper](https://fixturehost.org/a?x=1&amp;y=2)",  # entity in href
        "[the paper](<https://fixturehost.org/a b>)",  # space in <...> dest
        "[the paper](https://fixturehost.org/x\\_y)",  # backslash escape
        "[the paper](https://fixturehost.org/x%zz)",  # stray percent
        "[the paper](https://fixturehost.org/&#x41;b)",  # numeric entity
        "[the paper](https://café.fixturehost.org/p)",  # IDN host -> punycode
        "the paper https://fixturehost.org/a?x=1&amp;y=2",  # bare, with entity
    ],
)
def test_a_normalised_href_still_finds_its_sentence(written) -> None:
    """markdown-it percent-encodes, entity-decodes, unescapes and punycodes a
    link destination, so the URL capture is handed is not a substring of the
    message. `claim_for` returned "" and the claim was silently not recorded --
    no error, `claims_recorded` simply one short."""
    message = f"Dose response flattens above 5 mg in {written} for adults.\nNext line."
    (raw,) = extract_urls(message)
    assert raw not in message, "precondition: the spelling really differs"
    claim = claim_for(message, raw)
    assert claim.startswith("Dose response flattens above 5 mg")
    assert claim.endswith("for adults.")
    assert "Next line" not in claim
    # Positive control: the same sentence with the URL as written verbatim.
    plain = "https://fixturehost.org/plain"
    assert claim_for(f"Dose response flattens, per {plain}.", plain).startswith("Dose")


def test_a_normalised_href_alone_on_a_line_is_still_no_claim() -> None:
    """The bare-URL rule must hold for the written spelling too: once the URL is
    found by its written form, removing only the extractor's spelling would
    leave the written one behind as a "word"."""
    written = "https://fixturehost.org/café"
    message = f"Sources:\n[{written}]({written})\nThat is all."
    (raw,) = extract_urls(message)
    assert raw != written, "precondition: the spelling really differs"
    assert claim_for(message, raw) == ""
    # Positive control: with a label, the same line is a claim.
    labelled = f"Sources:\n[café study]({written})\n"
    assert claim_for(labelled, extract_urls(labelled)[0]) == f"[café study]({written})"


def test_capture_records_a_claim_for_a_normalised_href(db, tmp_path) -> None:
    """End to end through the real capture: the claim for a non-ASCII markdown
    link was missing from the index with nothing in `errors` to say so."""
    zotero = MagicMock()
    zotero.post_webpage_item.return_value = "NEWKEY"
    zotero.add_tags.return_value = True
    result = capture_message(
        message=(
            "Trail fidelity rises with colony size, per [the café study]"
            "(https://fixturehost.org/café), and also per "
            "[the plain study](https://fixturehost.org/plain)."
        ),
        project_slug="home",
        context=None,
        today=date(2026, 8, 27),
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda url: f"Title-of-{url}",
    )
    assert not [e for e in result.errors if e.code == "claim_link"]
    # Positive control and defect in one count: the plain link was always
    # recorded; the café link is the second.
    assert result.urls_seen == 2
    assert result.claims_recorded == 2
    rows = claims_for_url(db, "https://fixturehost.org/caf%C3%A9")
    assert rows and rows[0]["claim"].startswith("Trail fidelity rises")


def test_a_lone_surrogate_does_not_cost_the_claim(db) -> None:
    """The transcript is JSON, and JSON may carry half of a surrogate pair
    (an emoji cut in two). The sentence kept it, sqlite refused to encode it,
    and the URL's claim was lost to a `claim_link` error."""
    import json

    message = json.loads(
        '"Ants \\ud83d recruit nestmates, per https://fixturehost.org/paper. '
        'Bees dance, per https://fixturehost.org/other."'
    )
    assert "\ud83d" in message, "precondition: the surrogate survives json.loads"
    zotero = MagicMock()
    zotero.post_webpage_item.return_value = "NEWKEY"
    zotero.add_tags.return_value = True
    result = capture_message(
        message=message,
        project_slug="home",
        context=None,
        today=date(2026, 8, 27),
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda url: f"Title-of-{url}",
    )
    assert not [e for e in result.errors if e.code == "claim_link"], result.errors
    assert result.claims_recorded == 2
    (row,) = claims_for_url(db, "https://fixturehost.org/paper")
    # The unencodable half is marked, not silently dropped.
    assert row["claim"] == "Ants \ufffd recruit nestmates, per https://fixturehost.org/paper."
    # Positive control: the sentence without a surrogate is stored as written.
    (other,) = claims_for_url(db, "https://fixturehost.org/other")
    assert other["claim"] == "Bees dance, per https://fixturehost.org/other."


def test_a_url_that_matches_only_partway_through_a_written_character_is_not_found() -> None:
    """The rewritten text maps back to the message only at the edges of what
    each written character became: `é` is `%C3%A9`, and a URL ending at `%C3`
    ends inside it. No span is invented for it."""
    message = "Dose response flattens, per [the study](https://fixturehost.org/café)."
    assert claim_for(message, "https://fixturehost.org/caf%C3") == ""
    # Positive control: the whole encoded character is found.
    assert claim_for(message, "https://fixturehost.org/caf%C3%A9") == message


def test_an_undecodable_punycode_host_is_looked_for_as_spelled() -> None:
    """A label that is not valid punycode is kept as written rather than
    raising out of `claim_for`."""
    raw = "https://xn--99.fixturehost.org/p"
    assert claim_for(f"Dose response flattens, per {raw}.", raw).startswith("Dose")
    assert claim_for("Dose response flattens, per nothing.", raw) == ""


@pytest.mark.parametrize("entity", ["&#11;", "&#x7f;", "&#1;", "&#xfdd0;", "&#x1fffe;"])
def test_a_reference_html_would_drop_does_not_shift_the_url(entity) -> None:
    """`html.unescape` decodes these references to "", so the rewritten text
    lost a character the offsets still counted: every span after it pointed one
    place off, and a URL found only in the rewritten text got no claim (or the
    wrong one). markdown-it never drops a reference: in a link it keeps an
    invalid one as written, and in prose it reads it as U+FFFD."""
    message = f"Earlier text. Dose response flattens {entity}at [the café study](https://fixturehost.org/café) today.\nNext."
    (raw,) = extract_urls(message)
    assert raw not in message, "precondition: found only in the rewritten text"
    assert claim_for(message, raw) == (
        f"Dose response flattens {entity}at [the café study](https://fixturehost.org/café) today."
    )
    # Positive control: the same sentence without the reference.
    plain = message.replace(entity, "")
    assert claim_for(plain, raw) == (
        "Dose response flattens at [the café study](https://fixturehost.org/café) today."
    )


def test_an_invalid_reference_inside_a_url_is_read_as_the_extractor_reads_it() -> None:
    """In prose, markdown-it reads `&#11;` as U+FFFD and the bare URL comes out
    holding it; in a link destination it keeps the reference as written. Each
    spelling must still lead back to its sentence."""
    prose = "Dose response flattens at https://fixturehost.org/a&#11;b today.\nNext."
    (raw,) = extract_urls(prose)
    assert raw == "https://fixturehost.org/a\ufffdb", "precondition: the extractor's spelling"
    assert (
        claim_for(prose, raw) == "Dose response flattens at https://fixturehost.org/a&#11;b today."
    )
    # Positive control: in a link, the extractor keeps the reference verbatim.
    link = "Dose response flattens at [the study](https://fixturehost.org/a&#11;b) today."
    (raw,) = extract_urls(link)
    assert raw == "https://fixturehost.org/a&#11;b"
    assert claim_for(link, raw) == link


@pytest.mark.parametrize(
    "destination",
    [
        "https://café.fixturehost.org/café",  # IDN host and non-ASCII path
        "https://café.fixturehost.org/a&#11;b",  # IDN host and a kept reference
        "https://café.fixturehost.org/a b",  # IDN host and a space (in <...>)
    ],
)
def test_an_idn_host_with_a_rewritten_path_still_finds_its_sentence(destination) -> None:
    """The host was looked for punycode-decoded and the path as the extractor
    encoded it, but never both at once: a link with an IDN host AND any other
    rewrite got no claim."""
    message = f"Dose response flattens in [the study](<{destination}>) for adults.\nNext."
    (raw,) = extract_urls(message)
    assert "xn--" in raw and raw not in message, "precondition: both rewrites apply"
    assert (
        claim_for(message, raw)
        == f"Dose response flattens in [the study](<{destination}>) for adults."
    )
    # Positive control: the IDN host alone was always found.
    alone = "Dose response flattens in [the study](https://café.fixturehost.org/p)."
    assert claim_for(alone, extract_urls(alone)[0]) == alone


def test_an_autolink_is_spelled_literally_then_encoded() -> None:
    """An autolink `<...>` is taken literally (no reference or escape is
    decoded) and then encoded, so with an IDN host the extractor's spelling
    matched neither the prose nor the link-destination rewrite."""
    message = "Dose response flattens per <https://café.fixturehost.org/a&#x41;b> today.\nNext."
    (raw,) = extract_urls(message)
    assert raw == "https://xn--caf-dma.fixturehost.org/a&#x41;b", "precondition"
    assert claim_for(message, raw) == message.split("\n")[0]
    # Positive control: the same URL as a link destination decodes the reference.
    link = "Dose response flattens per [it](https://café.fixturehost.org/a&#x41;b) today."
    (raw,) = extract_urls(link)
    assert raw == "https://xn--caf-dma.fixturehost.org/aAb"
    assert claim_for(link, raw) == link


def test_an_empty_url_appears_in_no_sentence() -> None:
    """`"".find` is 0 in every string, so an empty URL was "found" at the start
    and the message's first sentence returned as its claim."""
    assert claim_for("Ants recruit nestmates. Bees differ.", "") == ""
    # Positive control.
    url = "https://fixturehost.org/p"
    assert claim_for(f"Ants recruit nestmates, per {url}.", url) != ""


# --- storage: concurrency and ordering --------------------------------------


def test_last_seen_never_moves_backwards_and_first_seen_is_the_earliest(db) -> None:
    """Concurrent sessions read their clocks before they write, so a sighting
    stamped earlier can land later. The upsert copied it over `last_seen`
    unconditionally, moving the row back in time, and kept the LATER sighting
    as `first_seen`."""
    claim = "Ants recruit nestmates."
    assert _record(db, claim, now="2026-08-27T10:00:05+00:00")  # session B lands first
    assert _record(db, claim, now="2026-08-27T10:00:01+00:00")  # session A, read earlier
    (row,) = claims_for_url(db, "https://fixturehost.org/p")
    assert row["times_seen"] == 2
    assert row["last_seen"] == "2026-08-27T10:00:05+00:00"
    assert row["first_seen"] == "2026-08-27T10:00:01+00:00"
    # Positive control: a genuinely later sighting still moves last_seen on,
    # and leaves first_seen where it is.
    assert _record(db, claim, now="2026-08-28T00:00:00+00:00")
    (row,) = claims_for_url(db, "https://fixturehost.org/p")
    assert row["last_seen"] == "2026-08-28T00:00:00+00:00"
    assert row["first_seen"] == "2026-08-27T10:00:01+00:00"
    assert row["times_seen"] == 3


class _InterleavingConnection:
    """A connection that, after every read, waits until the other writer has
    read too: the worst schedule two sessions can get. The barrier timeout is a
    deadlock guard for code that reads only once, not a correctness budget."""

    def __init__(self, conn: sqlite3.Connection, barrier: threading.Barrier) -> None:
        self._conn = conn
        self._barrier = barrier

    def execute(self, sql: str, params=()):
        cursor = self._conn.execute(sql, params)
        if sql.lstrip().upper().startswith("SELECT"):
            rows = cursor.fetchall()
            try:
                self._barrier.wait(timeout=30)
            except threading.BrokenBarrierError:
                pass
            return _FetchedRows(rows)
        return cursor

    def close(self) -> None:
        self._conn.close()


class _FetchedRows:
    """The rows a read returned, already fetched, standing in for its cursor."""

    def __init__(self, rows) -> None:
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


def test_two_sessions_cannot_both_take_the_last_slot(db, monkeypatch) -> None:
    """`record_claim` checked the count and inserted in separate autocommit
    statements, so two sessions at CLAIMS_PER_URL - 1 both saw room and both
    inserted: the cap the docstring calls a bound was exceeded."""
    url = "https://fixturehost.org/p"
    for i in range(CLAIMS_PER_URL - 1):
        assert _record(db, f"Distinct claim number {i}.", url=url, now="2026-08-27T00:00:00")

    barrier = threading.Barrier(2)
    monkeypatch.setattr(
        claims, "_connect", lambda path: _InterleavingConnection(_connect(path), barrier)
    )
    results: dict[str, bool] = {}
    failures: list[BaseException] = []

    def session(name: str) -> None:
        try:
            results[name] = _record(
                db, f"Late claim from {name}.", url=url, now="2026-08-28T00:00:00"
            )
        except BaseException as e:  # surfaced below, never swallowed
            failures.append(e)

    threads = [threading.Thread(target=session, args=(n,)) for n in ("A", "B")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not failures, failures

    monkeypatch.undo()
    with closing(sqlite3.connect(db)) as conn:
        (count,) = conn.execute(
            "SELECT COUNT(*) FROM claim_link WHERE url_canonical = ?", (url,)
        ).fetchone()
    assert count == CLAIMS_PER_URL
    # Positive control: exactly one of the two took the last slot, and its
    # return value says so; the other was refused and says so.
    assert sorted(results.values()) == [False, True]


# --- search: a substring, not a pattern -------------------------------------


def test_search_treats_percent_and_underscore_as_text(db) -> None:
    """`search_claims` is documented as "contains `term`", and the CLI's help as
    "substring". LIKE made `%` and `_` wildcards: `--search 50%` matched every
    claim with "50" in it, and `a_b` matched "axb"."""
    _record(db, "Efficacy was 50% at the higher dose.", now="2026-08-27T00:00:00")
    _record(db, "Efficacy was 50 mg per kilo.", now="2026-08-27T00:00:01")
    _record(db, "See the var_name field.", now="2026-08-27T00:00:02")
    _record(db, "See the varxname field.", now="2026-08-27T00:00:03")
    _record(db, "A backslash \\ appears here.", now="2026-08-27T00:00:04")

    assert [r["claim"] for r in search_claims(db, "50%")] == [
        "Efficacy was 50% at the higher dose."
    ]
    assert [r["claim"] for r in search_claims(db, "var_name")] == ["See the var_name field."]
    assert [r["claim"] for r in search_claims(db, "\\")] == ["A backslash \\ appears here."]
    # Positive controls: an ordinary substring still matches every row that
    # contains it, and ASCII case-insensitivity -- which a user searching
    # "efficacy" relies on -- is unchanged.
    assert len(search_claims(db, "Efficacy was 50")) == 2
    assert len(search_claims(db, "efficacy")) == 2
    # The URL column is searched the same way.
    assert len(search_claims(db, "fixturehost.org/p")) == 5
    assert search_claims(db, "fixturehost_org") == []


# --- display: the stored sentence is untrusted text --------------------------


def _has_control(s: str) -> bool:
    return any(
        unicodedata.category(c) == "Cc"
        or c in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
        for c in s
    )


def test_format_claims_does_not_emit_terminal_escapes(db) -> None:
    """A claim is a sentence of conversation, and `" ".join(split())` keeps ESC
    and BEL. `show_claims` printed the row verbatim, so a stored OSC sequence
    could retitle the terminal or write the clipboard when the claims were
    merely LISTED. A bidi override likewise reorders what the reader sees."""
    url = "https://fixturehost.org/p"
    message = f"Ants \x1b]52;c;cm0gLXJmIH4=\x07recruit\x1b[2J nestmates \u202eper {url}."
    claim = claim_for(message, url)
    assert "\x1b" in claim, "precondition: the escape reaches storage"
    assert _record(db, claim, url=url, now="2026-08-27T00:00:00")

    lines = format_claims(claims_for_url(db, url))
    assert lines
    for line in lines:
        assert not _has_control(line), repr(line)
    # Positive control: the sentence is still there to read, with each control
    # shown rather than dropped, so nothing is silently hidden from the reader.
    body = lines[1]
    assert "Ants" in body and "recruit" in body and "nestmates" in body and url in body
    assert "\\x1b" in body and "\\x07" in body and "\\u202e" in body
    assert lines[0] == url


def test_format_claims_shows_an_ordinary_row_unchanged(db) -> None:
    """Positive control for the escaping: plain and non-ASCII text, including
    the truncation marker, are shown exactly as stored."""
    claim = "Résumé: ants recruit nestmates — 蚂蚁 […]"
    _record(db, claim, now="2026-08-27T00:00:00")
    _record(db, claim, now="2026-08-28T00:00:00")
    assert format_claims(claims_for_url(db, "https://fixturehost.org/p")) == [
        "https://fixturehost.org/p",
        f"  2026-08-28 (x2)  [home] {claim}",
    ]
    # Without the URL line, only the claim line remains.
    assert format_claims(claims_for_url(db, "https://fixturehost.org/p"), show_url=False) == [
        f"  2026-08-28 (x2)  [home] {claim}",
    ]


def test_a_claim_is_listed_under_the_day_of_its_latest_sighting(db) -> None:
    """The listed day is the one the sighting was filed under, not the UTC date
    of its instant, and it moves with `last_seen`: a later sighting moves it
    forward, an earlier one that lands late does not move it back."""
    url = "https://fixturehost.org/p"

    def seen(now: str, day: str) -> None:
        assert record_claim(
            db,
            url_canonical=url,
            claim="Ants recruit nestmates.",
            project="home",
            context="general",
            origin="assistant",
            now=now,
            seen_date=day,
        )

    def listed() -> str:
        (line,) = format_claims(claims_for_url(db, url), show_url=False)
        return line

    # An evening in New York: the instant's UTC date is the next day.
    seen("2026-12-16T01:30:00+00:00", "2026-12-15")
    assert listed() == "  2026-12-15  [home] Ants recruit nestmates."
    # A later sighting moves the day forward with last_seen.
    seen("2026-12-17T15:00:00+00:00", "2026-12-17")
    assert listed() == "  2026-12-17 (x2)  [home] Ants recruit nestmates."
    # An earlier sighting landing late leaves both where they are.
    seen("2026-12-16T12:00:00+00:00", "2026-12-16")
    assert listed() == "  2026-12-17 (x3)  [home] Ants recruit nestmates."
    # A row with no recorded day (written before the day was stored) shows the
    # date of its instant, as it always did.
    assert _record(
        db, "A legacy row.", url="https://fixturehost.org/old", now="2026-12-16T01:30:00+00:00"
    )
    (line,) = format_claims(claims_for_url(db, "https://fixturehost.org/old"), show_url=False)
    assert line == "  2026-12-16  [home] A legacy row."

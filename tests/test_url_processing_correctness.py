"""Correctness review of `url_processing`: six defects, each reproduced first.

Every parametrized case below was run against the unfixed module and seen to
fail on its own for the reason in its test's docstring (one case per test id, so
no assertion hides behind an earlier one). Each test also holds a positive
control, so a "fix" that answers by refusing everything fails it too.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from zotero_capture.capture import capture_message
from zotero_capture.sqlite_cache import init_db
from zotero_capture.url_processing import (
    _trim_prose_url,
    bare_urls,
    declared_base,
    document_disowns,
    extract_urls,
    is_excluded,
    site_of,
)

V6 = "https://[2606:4700::1111]"
V6_PORT = "https://[2606:4700::1111]:8443"


# --- 1. a bracketed IPv6 URL's extent was decided by a character class -------
#
# The module header records why the extent of a bare URL is linkify's to decide:
# the IRI character range crossed visible word boundaries and absorbed closing
# quotes. The IPv6 branch still decided its own extent with exactly that range,
# so those corruptions survived there. The fix is parity: an IPv6 URL ends
# wherever the same text with a named host would.

NAMED = "https://fixturehost.org"


@pytest.mark.parametrize(
    "template, expected_tail",
    [
        ("see {}/x　next", "/x"),  # ideographic space
        ("see {}/x next", "/x"),  # thin space
        ("see {}/x next", "/x"),  # line separator
        ("“{}/x” said", "/x"),
        ("«{}/x» said", "/x"),
        ("「{}/x」 said", "/x"),
        ("'{}/x' said", "/x"),
        ("(see {}/a.)", "/a"),
        # A brace touching the end means a template, and the linkify branch
        # declines it; the IPv6 branch stored the prefix.
        ("{}/download/x}}.pdb", None),
        # An unbalanced "(" right after the match: a prefix, not the address.
        ("{}/File:a_(b", None),
    ],
    ids=[
        "ideographic-space",
        "thin-space",
        "line-separator",
        "curly-quotes",
        "guillemets",
        "corner-brackets",
        "apostrophe-pair",
        "dot-paren",
        "brace",
        "open-paren",
    ],
)
def test_an_ipv6_url_ends_where_a_named_url_would(template: str, expected_tail: str | None):
    """The old IPv6 branch kept the space and the next word, the closing quote,
    the "." before the paren, and the prefix of a template or of a cut "(" --
    each where the named-host form of the same text gave the answer below."""
    expected = [] if expected_tail is None else [V6 + expected_tail]
    assert bare_urls(template.format(V6)) == expected
    named = [u.replace(NAMED, V6) for u in bare_urls(template.format(NAMED))]
    assert named == expected
    # Positive controls: legal data after the bracket is kept whole.
    assert bare_urls(f"see {V6_PORT}/a(b)c now") == [f"{V6_PORT}/a(b)c"]
    assert bare_urls(f"see {V6}/People's_Republic now") == [f"{V6}/People's_Republic"]
    assert bare_urls(f"{V6}") == [V6]


def test_bare_urls_come_out_in_document_order():
    """The IPv6 branch ran first, so a later IPv6 citation was listed before an
    earlier named one, and capture's "first spelling wins" saw them reversed."""
    text = f"first https://en.wikipedia.org/wiki/A then {V6}/b"
    assert bare_urls(text) == ["https://en.wikipedia.org/wiki/A", f"{V6}/b"]


# --- 2. sentence punctuation before a stripped paren survived ----------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("https://en.wikipedia.org/wiki/A.)", "https://en.wikipedia.org/wiki/A"),
        ("https://en.wikipedia.org/wiki/A,).", "https://en.wikipedia.org/wiki/A"),
        ("https://en.wikipedia.org/wiki/A;))", "https://en.wikipedia.org/wiki/A"),
    ],
    ids=["dot-paren", "comma-paren-dot", "semi-paren-paren"],
)
def test_trailing_punctuation_is_trimmed_whatever_its_order(raw: str, expected: str):
    """`rstrip` ran once and the paren rule once, so whichever came second left
    the other's character on the end: "…/A.)" became "…/A."."""
    assert _trim_prose_url(raw) == expected
    # Positive controls: a balanced paren, and a dot inside one, are data.
    assert (
        _trim_prose_url("https://en.wikipedia.org/wiki/A_(b)")
        == "https://en.wikipedia.org/wiki/A_(b)"
    )
    assert (
        _trim_prose_url("https://en.wikipedia.org/wiki/A_(b.)")
        == "https://en.wikipedia.org/wiki/A_(b.)"
    )


# --- 3. a trailing root dot walked past every host rule ----------------------
#
# "localhost." is the fully qualified spelling of "localhost": the same name, and
# an HTTP client resolves it the same way. Every host rule compared the dotted
# form literally, so each one was bypassed by adding one character.


@pytest.mark.parametrize(
    "url, plain",
    [
        ("http://localhost./admin", "http://localhost/admin"),
        ("http://localhost.:8080/", "http://localhost:8080/"),
        ("https://box.tail1234.ts.net./private", "https://box.tail1234.ts.net/private"),
        ("https://fixture.test./", "https://fixture.test/"),
        ("https://example.com./", "https://example.com/"),
        ("https://fonts.googleapis.com./css2", "https://fonts.googleapis.com/css2"),
        ("https://doi.org./10.x", "https://doi.org/10.x"),
        ("http://prometheus.:9090/graph", "http://prometheus:9090/graph"),
        ("http://127.0.0.1./", "http://127.0.0.1/"),
        ("http://10.0.0.1./", "http://10.0.0.1/"),
    ],
)
def test_a_fully_qualified_spelling_is_excluded_like_the_plain_one(url: str, plain: str):
    """Each of these returned False (captured) on the old code, while the same
    URL without the trailing dot returned True."""
    assert is_excluded(url) is True
    assert is_excluded(plain) is True
    # Positive control: the FQDN spelling of a real source is still a source.
    assert is_excluded("https://en.wikipedia.org./wiki/Zotero") is False
    assert is_excluded("https://en.wikipedia.org/wiki/Zotero") is False


def test_a_tailnet_host_written_fully_qualified_never_reaches_zotero(tmp_db: Path):
    """Through the real capture loop, Zotero mocked: on the old code the tailnet
    host was POSTed to the library alongside the real citation. A link
    destination, because that is the form whose extent the parser decides."""
    init_db(tmp_db)
    zotero = MagicMock()
    zotero.post_webpage_item.return_value = "NEWKEY"
    zotero.add_tags.return_value = True

    capture_message(
        message="The [dashboard](https://box.tail1234.ts.net./private) and docs at https://fixturehost.org/bar.",
        project_slug="home",
        context=None,
        today=date(2026, 12, 15),
        db_path=tmp_db,
        zotero=zotero,
        title_fetcher=lambda url: f"Title-of-{url}",
    )

    posted = [c.kwargs["url_canonical"] for c in zotero.post_webpage_item.call_args_list]
    assert posted == ["https://fixturehost.org/bar"]


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            "see https://en.wikipedia.org./wiki/Zotero now",
            ["https://en.wikipedia.org./wiki/Zotero"],
        ),
        (
            "see https://en.wikipedia.org.:443/wiki/Zotero now",
            ["https://en.wikipedia.org.:443/wiki/Zotero"],
        ),
        ("see https://en.wikipedia.org./?q=1 now", ["https://en.wikipedia.org./?q=1"]),
        (
            "see https://user@en.wikipedia.org./wiki/Zotero now",
            ["https://user@en.wikipedia.org./wiki/Zotero"],
        ),
    ],
    ids=["path", "port", "query", "userinfo"],
)
def test_a_fully_qualified_host_in_prose_is_not_cut_to_the_site_root(
    text: str, expected: list[str]
):
    """linkify ends a match at a host's trailing dot, so each of these was
    stored as "https://en.wikipedia.org": the site's front page, a real address
    that resolves to a real title, and not the one that was cited."""
    assert extract_urls(text) == expected
    # Positive controls: a dot that ends the sentence is still punctuation.
    assert extract_urls("see https://en.wikipedia.org.") == ["https://en.wikipedia.org"]
    assert extract_urls("see https://en.wikipedia.org/wiki/Zotero.") == [
        "https://en.wikipedia.org/wiki/Zotero"
    ]


# --- 4. a raw HTML anchor's href was read by a regex that misread it ---------


@pytest.mark.parametrize(
    "html, expected",
    [
        # "href" inside another attribute's NAME was taken for the href.
        (
            '<a data-href="https://tracker.fixturehost.org/x" href="https://fixturehost.org/y">t</a>',
            ["https://fixturehost.org/y"],
        ),
        # An apostrophe in a double-quoted value ended it: the very
        # "People's_Republic_of_China" -> "People" corruption the header records.
        (
            '<a href="https://en.wikipedia.org/wiki/People\'s_Republic_of_China">PRC</a>',
            ["https://en.wikipedia.org/wiki/People's_Republic_of_China"],
        ),
        # An attribute value's entities are decoded by every browser; "&amp;" kept
        # literally names a query field called "amp;b" that nobody cited.
        (
            '<a href="https://fixturehost.org/?a=1&amp;b=2">q</a>',
            ["https://fixturehost.org/?a=1&b=2"],
        ),
    ],
    ids=["data-href", "apostrophe", "entity"],
)
def test_an_html_anchor_cites_exactly_its_href(html: str, expected: list[str]):
    assert extract_urls(html) == expected
    # Positive controls: single quotes, upper case and other attributes.
    assert extract_urls("<a href='https://fixturehost.org/s'>s</a>") == [
        "https://fixturehost.org/s"
    ]
    assert extract_urls('<a class="c" HREF="https://fixturehost.org/u">u</a>') == [
        "https://fixturehost.org/u"
    ]


def test_an_anchor_and_a_markdown_link_to_the_same_source_agree():
    """Both forms decode their entities, so they dedup to one citation."""
    md = "[q](https://fixturehost.org/?a=1&amp;b=2)"
    html = '<a href="https://fixturehost.org/?a=1&amp;b=2">q</a>'
    assert extract_urls(md) == extract_urls(html) == ["https://fixturehost.org/?a=1&b=2"]


# --- 5. site_of read the userinfo as the host --------------------------------


@pytest.mark.parametrize(
    "answered_by",
    ["https://user@example.org/a", "https://user:secret@example.org/a"],
    ids=["user", "user-password"],
)
def test_userinfo_does_not_make_a_page_disown_itself(answered_by: str):
    """`site_of` split the NETLOC at ":", so "user:secret@example.org" was the
    site "user" and "user@example.org" the site "user@example.org": a same-site
    <base> was reported as foreign, a manufactured refusal."""
    assert document_disowns(b'<base href="https://www.example.org/">', answered_by) == ""
    # Positive control: a genuinely foreign base is still caught.
    challenge = "https://www.google.com/recaptcha/challengepage/"
    assert document_disowns(f'<base href="{challenge}">'.encode(), answered_by) == challenge


def test_site_of_an_ipv6_host_is_the_address():
    """The old split at ":" made every IPv6 site "[2606" -- one site for a
    whole allocation."""
    assert site_of("https://[2606:4700::1111]:8443/x") == "2606:4700::1111"
    assert site_of("https://user@Example.ORG:8443/x") == "example.org"
    # Positive control: unchanged for an ordinary host and a port.
    assert site_of("https://en.wikipedia.org:443/wiki/X") == "wikipedia.org"


# --- 6. a <base> that is not an element was read as the document's own -------


@pytest.mark.parametrize(
    "head",
    [
        b'<!-- <base href="https://other.example.net/"> --><title>t</title>',
        b"<script>document.write('<base href=\"https://other.example.net/\">')</script>",
        b'<style>/* <base href="https://other.example.net/"> */</style>',
        b'<template><base href="https://other.example.net/"></template>',
        b'<basefont href="https://other.example.net/">',
    ],
    ids=["comment", "script", "style", "template", "basefont"],
)
def test_a_base_that_is_not_an_element_declares_nothing(head: bytes):
    """Each returned "https://other.example.net/" on the old code, so a page that
    merely MENTIONED a base tag was refused as a challenge."""
    assert declared_base(head) == ""
    # Positive control: a real base after the mention is the one that counts.
    assert declared_base(head + b'<base href="https://real.example.net/">') == (
        "https://real.example.net/"
    )


def test_a_base_href_holding_an_apostrophe_is_read_whole():
    """The old pattern stopped at either quote character, in either quoting."""
    head = b'<base href="https://other.example.net/it\'s/">'
    assert declared_base(head) == "https://other.example.net/it's/"
    assert (
        declared_base(b"<base href='https://other.example.net/a'>") == "https://other.example.net/a"
    )


def test_an_unterminated_comment_hides_everything_after_it():
    """HTML reads to the end of the input as comment, so nothing after it is a base."""
    assert declared_base(b'<!-- <base href="https://other.example.net/">') == ""
    assert declared_base(b'<script>x = 1; <base href="https://other.example.net/">') == ""


# --- PR #77 review and CI round ----------------------------------------------


@pytest.mark.parametrize(
    "query",
    ["a=1&region=us", "a=1&copy=2", "a=1&not=3", "a=1&para=4&sect=5"],
    ids=["region", "copy", "not", "para-sect"],
)
def test_an_anchor_href_keeps_a_field_that_spells_a_legacy_entity(query: str):
    """The first fix decoded the href with `html.unescape`, which also decodes a
    LEGACY reference with no ";": "&region=us" became "®ion=us", a field nobody
    cited. A reference is decoded only with its ";", as markdown-it decodes a
    link destination, so the anchor and the markdown link stay one row."""
    url = f"https://fixturehost.org/?{query}"
    assert extract_urls(f'<a href="{url}">x</a>') == [url]
    assert extract_urls(f"[x]({url})") == [url]
    # Positive control: a terminated reference is still decoded.
    assert extract_urls('<a href="https://fixturehost.org/?a=1&amp;b=2">x</a>') == [
        "https://fixturehost.org/?a=1&b=2"
    ]


def test_an_anchor_with_an_empty_href_cites_nothing_and_raises_nothing():
    """Reported in review as a TypeError (`"" or None`). Not reproducible:
    `re.findall` gives "" for a group that did not take part, never None. Kept
    as a guard, with the decoder now choosing the participating group by
    position rather than by truthiness."""
    assert extract_urls("<a href=\"\">x</a> <a href=''>y</a>") == []
    # Positive control: the next anchor in the same message is still read.
    assert extract_urls('<a href="">x</a> <a href="https://fixturehost.org/z">z</a>') == [
        "https://fixturehost.org/z"
    ]


@pytest.mark.parametrize(
    "mine, theirs",
    [
        ("https://192.168.5.1/x", "https://10.3.5.1/"),
        ("https://[::ffff:192.168.5.1]/x", "https://[::ffff:10.3.5.1]/"),
    ],
    ids=["ipv4", "ipv4-mapped-ipv6"],
)
def test_two_ip_addresses_are_two_sites(mine: str, theirs: str):
    """The last-two-labels rule cut a dotted address to its last two octets,
    so both of these were the site "5.1" and the foreign base was missed."""
    assert site_of(mine) != site_of(theirs)
    assert document_disowns(f'<base href="{theirs}">'.encode(), mine) == theirs
    # Positive control: the same address is the same site.
    assert document_disowns(f'<base href="{mine}">'.encode(), mine) == ""


def test_a_quoted_gt_does_not_end_the_base_tag():
    """The tag's end was found with a plain search for ">", so a quoted ">"
    cut the attribute window short and the href was not read at all."""
    head = b'<base href="https://other.example.net/?a=1>2">'
    assert declared_base(head) == "https://other.example.net/?a=1>2"
    # Positive controls: a ">" in another attribute, and an unterminated quote.
    assert declared_base(b'<base title="a>b" href="https://other.example.net/">') == (
        "https://other.example.net/"
    )
    assert declared_base(b'<base href="https://other.example.net/') == ""

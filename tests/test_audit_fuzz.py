"""Fuzz audit: every parser and decoder of external input, driven by seeded
random input.

Seeded `random.Random`, not hypothesis: hypothesis is not a dev dependency and
CI does not install it, so a property test written against it would be skipped
everywhere it matters. A fixed seed makes every failure reproducible from the
test id alone.

Two kinds of test live here:

* Guards, which pass today. Each fuzzes one parser for unexpected exception
  types and unstable output, and opens with exact-value positive controls, so
  a parser that "survives" by refusing everything fails too.
* Strict xfails, one per defect, each pinned to the exception type or wrong
  value the defect produces (`raises=`), so a test that starts failing for a
  different reason is reported rather than absorbed. Each was run against
  this tree and seen to fail for the stated reason.

No test here talks to the network or to Zotero: HTTP goes through
`httpx.MockTransport` behind the real `GuardedTransport`, with the DNS seam
injected, so the address guard runs but resolves nothing for real.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import random
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from zotero_capture import claims, delta, doi_gate, health, opjournal, registry, staleness
from zotero_capture import github_visibility, repair, retire, snapshot, title_fetcher
from zotero_capture import url_processing as up

from conftest import clean_env, known_defect, KnownDefect, PLUGIN_ROOT

# --- input generators ----------------------------------------------------------

# Fragments chosen for the parsers' known fault lines: brackets and IPv6,
# ports, percent-escapes, entities, templates, quotes, terminal escapes,
# non-ASCII and lone surrogates, NUL, and the hosts with their own branches.
_PIECES = (
    "a",
    "Z",
    "0",
    "9",
    ".",
    "..",
    "/",
    "//",
    ":",
    "::",
    "[",
    "]",
    "[::1]",
    "(",
    ")",
    "{",
    "}",
    "@",
    "%",
    "%7B",
    "%2F",
    "%zz",
    "#",
    "?",
    "&",
    "=",
    "&amp;",
    "_",
    "-",
    "~",
    "*",
    "**",
    "'",
    '"',
    "`",
    "|",
    "\\",
    " ",
    "\t",
    "\n",
    "\x00",
    "\x1b[31m",
    "\x1b]8;;",
    " ",  # U+00A0 no-break space (ruff format writes it literally)
    "—",  # U+2014 em dash
    "“",  # U+201C and U+201D, curly quotes
    "”",
    "é",
    "ü",
    "日",
    "\udc80",
    ":0",
    ":99999",
    ":8443",
    "xn--",
    "10.1101/",
    "10.1234/x",
    "doi.org",
    "github.com",
    "localhost",
    "127.0.0.1",
    "0x7f.1",
    "fixturehost.org",
    "utm_source=x",
    ".git@v1",
    ".png",
    "/wiki/",
    "https://",
    "http://",
)

# Well-formed starting points. Mutating these reaches deep branches that pure
# noise rarely gets past the scheme check to see.
_SEED_URLS = (
    "https://fixturehost.org/a/b?x=1&utm_source=y#frag",
    "http://[2606:4700:4700::1111]:8443/p/q",
    "https://doi.org/10.1234/abc.def",
    "https://github.com/octo/widget",
    "https://www.biorxiv.org/content/10.1101/2024.01.01.123456v1",
    "https://de.wikipedia.org/wiki/München_(Stadt)",
    "https://user:pw@fixturehost.org:443/x/",
)


def _mutate(rng: random.Random, text: str) -> str:
    for _ in range(rng.randint(1, 4)):
        op = rng.randrange(3)
        i = rng.randint(0, len(text))
        j = rng.randint(i, min(len(text), i + 6))
        if op == 0:
            text = text[:i] + rng.choice(_PIECES) + text[i:]
        elif op == 1:
            text = text[:i] + text[j:]
        else:
            text = text[:i] + rng.choice(_PIECES) + text[j:]
    return text


def fuzz_urls(seed: int, n: int) -> list[str]:
    """n URL-shaped strings: half mutated seeds, half scheme plus noise."""
    rng = random.Random(seed)
    out = []
    for k in range(n):
        if k % 2:
            out.append(_mutate(rng, rng.choice(_SEED_URLS)))
        else:
            noise = "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 10)))
            out.append(rng.choice(("https://", "http://", "HTTPS://", "")) + noise)
    return out


def fuzz_messages(seed: int, n: int) -> list[str]:
    """n message-shaped strings: prose and markdown wrapped around fuzzed URLs."""
    rng = random.Random(seed)
    urls = fuzz_urls(seed + 1, n * 2)
    shapes = (
        "see {u} for details.",
        "[label]({u}) and {v}",
        "**[x]({u})** then `{v}`",
        '<a href="{u}">x</a> ({v})',
        "'{u}' “{v}”",
        "```\n{u}\n```\n{v}",
        "> {u}\n- {v}\n",
        "{u}{v}",
    )
    return [rng.choice(shapes).format(u=urls[2 * k], v=urls[2 * k + 1]) for k in range(n)]


def fuzz_json(rng: random.Random, depth: int = 0):
    """A random JSON value, weighted toward the shapes that break `.get` chains."""
    leaves = (
        None,
        True,
        False,
        0,
        -1,
        7,
        2**53,
        1.5,
        -0.0,
        "",
        "x",
        "2026-12-01",
        "2026-12-01T10:00:00+00:00",
        "seen:2026-12-01",
        "/r/0.1",
        "start",
        "step",
        "end",
    )
    roll = rng.random()
    if depth >= 3 or roll < 0.5:
        return rng.choice(leaves)
    if roll < 0.75:
        return [fuzz_json(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    keys = (
        "ts",
        "root",
        "pinned_root",
        "incident_id",
        "urls_new",
        "urls_seen",
        "event",
        "refused",
        "errors",
        "op_id",
        "command",
        "target",
        "findings",
        "summary",
        "installPath",
        "lastUpdated",
        "plugins",
        "tag",
        "title",
        "url",
    )
    return {rng.choice(keys): fuzz_json(rng, depth + 1) for _ in range(rng.randint(0, 5))}


# --- HTTP plumbing (mocked; the real guard runs) ----------------------------------

PUBLIC_IP = ipaddress.ip_address("93.184.216.34")
PROSE = "<p>" + "Real article prose for the gate. " * 40 + "</p>"


def fetch_client(handler) -> httpx.Client:
    """The production fetch client, with the transport and resolver mocked.

    The guard pins each request to the checked address, so a handler routes on
    the Host header, not on `request.url.host` (which is the IP by then).
    """
    return title_fetcher.build_fetch_client(
        transport=httpx.MockTransport(handler), resolve=lambda host: [PUBLIC_IP]
    )


def html_page(title_markup: str, *, head_extra: str = "", body_extra: str = "") -> bytes:
    return (
        f"<html><head>{head_extra}{title_markup}</head><body>{body_extra}{PROSE}</body></html>"
    ).encode()


def title_of(url: str, body: bytes, content_type: str = "text/html") -> str:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": content_type}, content=body)

    with fetch_client(handler) as client:
        return title_fetcher.fetch_title(url, client=client)


# --- url_processing and the predicates built on it --------------------------------


def test_url_predicates_answer_every_fuzzed_url():
    """Every predicate over a stored or cited URL promises an answer, not an
    exception: capture runs them over a whole message, and retire and repair
    over the whole index, so one raise costs every other URL in the pass."""
    # Positive controls: the exact answers on well-formed input.
    assert up.canonicalize("HTTPS://FixtureHost.ORG/a/?utm_source=x&b=1#frag") == (
        "https://fixturehost.org/a?b=1"
    )
    assert up.is_storable_url("https://fixturehost.org/a") is True
    assert up.is_storable_url("https://fixturehost.org/{ID}") is False
    assert up.is_excluded("https://fixturehost.org/a") is False
    assert up.is_excluded("https://localhost/a") is True
    assert up.is_excluded("https://0x7f.1/a") is True
    assert up.site_of("https://www.fixturehost.org/a") == "fixturehost.org"
    assert retire.classify("https://fixturehost.org/{ID}.pdb") == (
        retire.HARD,
        "template placeholder, not an address",
    )
    assert retire.classify("https://fixturehost.org/a") == ("", "")
    assert repair.repaired_url("https://fixturehost.org/a)**") == "https://fixturehost.org/a"
    assert doi_gate.doi_of("https://doi.org/10.1234/abc") == "10.1234/abc"

    for url in fuzz_urls(seed=20261215, n=2500):
        canon = up.canonicalize(url)
        assert isinstance(canon, str)
        assert type(up.is_storable_url(url)) is bool
        assert type(up.is_excluded(url)) is bool
        assert type(up.is_excluded(canon)) is bool
        assert isinstance(up.site_of(url), str)
        assert type(up.unbalanced_brackets(url)) is bool
        assert type(up.is_vcs_requirement(url)) is bool
        tier, reason = retire.classify(url)
        assert tier in ("", retire.HARD, retire.POLICY)
        assert bool(tier) == bool(reason)
        fixed = repair.repaired_url(url)
        assert fixed == "" or up.is_storable_url(fixed), (url, fixed)
        doi = doi_gate.doi_of(url)
        assert doi is None or doi.startswith("10."), (url, doi)
        # Stable: a pure function answers the same twice.
        assert up.canonicalize(url) == canon


def test_canonicalize_is_a_fixed_point_on_every_storable_fuzzed_url():
    """The dedup key must be stable under its own function, or the second
    sighting of a source files a second row. Storable in, storable out."""
    # Positive controls, exact.
    for raw, key in (
        ("https://FIXTUREHOST.org/x/?utm_medium=m", "https://fixturehost.org/x"),
        ("https://fixturehost.org/a?b=1&fbclid=z&c", "https://fixturehost.org/a?b=1&c"),
        ("http://[2606:4700:4700::1111]:8443/p/", "http://[2606:4700:4700::1111]:8443/p"),
    ):
        assert up.canonicalize(raw) == key
        assert up.canonicalize(key) == key

    checked = 0
    for url in fuzz_urls(seed=7, n=2500):
        if not up.is_storable_url(url):
            continue
        canon = up.canonicalize(url)
        assert up.canonicalize(canon) == canon, (url, canon)
        assert "#" not in canon, (url, canon)
        checked += 1
    # The fuzz must actually reach the property, not filter everything away.
    assert checked > 300


def test_extract_urls_emits_only_storable_urls_on_fuzzed_messages():
    """The capture loop's input. Whatever the message, every emitted URL is
    one capture can store, appears once, and survives the rest of the loop
    (canonicalize, is_excluded, claim_for) without raising."""
    message = (
        "See [the paper](https://fixturehost.org/p) and https://fixturehost.org/q. "
        "Not `https://fixturehost.org/shown`."
    )
    assert up.extract_urls(message) == ["https://fixturehost.org/p", "https://fixturehost.org/q"]
    assert claims.claim_for(message, "https://fixturehost.org/q") == (
        "See [the paper](https://fixturehost.org/p) and https://fixturehost.org/q."
    )

    emitted = 0
    for text in fuzz_messages(seed=31, n=1500):
        urls = up.extract_urls(text)
        assert len(urls) == len(set(urls)), (text, urls)
        assert up.extract_urls(text) == urls
        for url in urls:
            assert up.is_storable_url(url), (text, url)
            canon = up.canonicalize(url)
            assert up.canonicalize(canon) == canon, (text, url, canon)
            assert type(up.is_excluded(canon)) is bool
            claim = claims.claim_for(text, url)
            assert len(claim) <= claims.CLAIM_MAX_CHARS + len(" […]")
            assert "\n" not in claim
            emitted += 1
    assert emitted > 300


def test_site_of_is_the_host_not_the_authority():
    """`site_of` cut `netloc` at its first colon, so userinfo became the site
    and an IPv6 literal became "[2606". Found by the base-href fuzz below once
    it checked its answers against an oracle instead of the function's own
    two return values."""
    # Positive controls: the ordinary shapes, which never changed.
    assert up.site_of("https://www.fixturehost.org/a") == "fixturehost.org"
    assert up.site_of("https://FixtureHost.ORG:8443/a") == "fixturehost.org"
    assert up.site_of("https://localhost/a") == "localhost"
    assert up.site_of("https://[::1") == ""
    # The host, whatever the authority carries around it.
    assert up.site_of("https://user:pw@fixturehost.org:443/x/") == "fixturehost.org"
    assert up.site_of("https://www.google.com@fixturehost.org/") == "fixturehost.org"
    assert up.site_of("http://doi.org@/") == ""
    assert up.site_of("http://[2606:4700:4700::1111]:8443/p") == "2606:4700:4700::1111"
    assert up.site_of("http://[2606:4700:4700::11]/p") != up.site_of(
        "http://[2606:4700:4700::1111]/p"
    )
    # The caller it decides for: a same-site base is not a foreign claim, and a
    # foreign one still is, whatever userinfo the answering address carried.
    answered = "https://user:pw@fixturehost.org:443/x/"
    assert up.document_disowns(b'<base href="https://fixturehost.org/a/">', answered) == ""
    assert (
        up.document_disowns(b'<base href="https://www.google.com/recaptcha/x/">', answered)
        == "https://www.google.com/recaptcha/x/"
    )


def _site_oracle(url: str) -> str:
    """The last two labels of the URL's host, written apart from `site_of` so
    the fuzz below checks the rule rather than restating it."""
    from urllib.parse import urlsplit

    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    labels = [x for x in host.split(".") if x]
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def test_document_disowns_answers_every_fuzzed_base_href():
    """The bot-wall check reads a `<base href>` out of bytes a server sent.
    Whatever is in it, the answer is "" or the declared address."""
    assert (
        up.document_disowns(
            b'<head><base href="https://www.google.com/recaptcha/x/"></head>',
            "https://fixturehost.org/a",
        )
        == "https://www.google.com/recaptcha/x/"
    )
    assert (
        up.document_disowns(b'<base href="https://fixturehost.org/">', "https://fixturehost.org/a")
        == ""
    )
    assert up.document_disowns(b"<head></head>", "https://fixturehost.org/a") == ""

    # Each answer against the rule itself, not just its range: `document_disowns`
    # can only return "" or the declared base, so checking that it returned one
    # of the two would pass with the site comparison inverted or deleted.
    outcomes = {"disowned": 0, "kept": 0}
    for k, href in enumerate(fuzz_urls(seed=99, n=1500)):
        quoted = href.replace('"', "").replace("'", "")
        head = f'<head><base target=x href="{quoted}"></head>'.encode("utf-8", "surrogatepass")
        answered = _SEED_URLS[k % len(_SEED_URLS)]
        base = up.declared_base(head)
        theirs = _site_oracle(base) if base else ""
        expected = "" if not theirs or theirs == _site_oracle(answered) else base
        assert up.document_disowns(head, answered) == expected, (href, answered, expected)
        outcomes["disowned" if expected else "kept"] += 1
    # Both answers are exercised, so neither can be the one the loop never asks.
    assert min(outcomes.values()) > 300, outcomes


# --- strict xfail: bare urlsplit in a function that promises None -----------------


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="repo_slug calls bare urlsplit and raises ValueError on a bracket-damaged URL "
    "instead of returning None (github_visibility.py:62)",
)
def test_repo_slug_answers_none_for_every_bracket_damaged_url():
    """`repo_slug` promises "the owner/repo a URL names, or None". On a stored
    `https://[::1` (the old IPv6 truncation, which the library holds) or any
    other bracket urlsplit rejects, it raises `ValueError` instead, and
    `corroborate_github` builds its candidate list over every row, so one such
    row aborts the run. Also reported in #111 (#15) and fixed in #100; found
    again here by the fuzz below."""
    assert github_visibility.repo_slug("https://github.com/octo/widget") == ("octo", "widget")
    assert github_visibility.repo_slug("https://github.com/octo/widget.git") == ("octo", "widget")
    assert github_visibility.repo_slug("https://github.com/octo/widget/issues/1") is None
    assert github_visibility.repo_slug("https://fixturehost.org/octo/widget") is None

    damaged = [u for u in fuzz_urls(seed=3, n=2000) if up.split_url(u) is None]
    assert len(damaged) > 20, "the fuzz must reach urlsplit's refusals"
    for url in ["https://[::1", "https://[/", "https://github.com[/o/r"] + damaged:
        with known_defect(ValueError):
            assert github_visibility.repo_slug(url) is None, url


# --- title_fetcher: the HTML and JSON decoders ---------------------------------


def test_fetch_title_answers_a_string_for_every_fuzzed_response():
    """`fetch_title`'s contract is "URL-as-fallback on any failure". Any
    status, content type, body or identifier-API payload yields a str: the URL
    itself, or a non-empty one-line title."""
    assert title_of("https://fixturehost.org/a", html_page("<title> A  real\n title </title>")) == (
        "A real title"
    )
    assert title_of("https://fixturehost.org/a", b"\x00\xff garbage") == "https://fixturehost.org/a"

    rng = random.Random(4242)
    urls = (
        "https://fixturehost.org/p",
        "https://doi.org/10.1234/abc",
        "https://arxiv.org/abs/2401.12345",
        "https://pubmed.ncbi.nlm.nih.gov/123456/",
        "https://github.com/octo/widget",
        "https://www.biorxiv.org/content/10.1101/2024.01.01.123456v1",
    )
    for _ in range(400):
        status = rng.choice((200, 200, 200, 203, 204, 404, 500))
        ctype = rng.choice(
            (
                "text/html",
                "text/html; charset=utf-8",
                "text/html; charset=bogus",
                "application/json",
                "application/atom+xml",
                "",
            )
        )
        kind = rng.randrange(4)
        if kind == 0:
            body = bytes(rng.randrange(256) for _ in range(rng.randint(0, 300)))
        elif kind == 1:
            body = json.dumps(fuzz_json(rng)).encode()
        elif kind == 2:
            inner = "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 12)))
            body = (f"<html><head><title>{inner}</title></head><body>{PROSE}</body></html>").encode(
                "utf-8", "surrogatepass"
            )
        else:
            body = (
                '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><title>'
                + "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 8))).replace("<", "")
                + "</title></entry></feed>"
            ).encode("utf-8", "surrogatepass")
        url = rng.choice(urls)

        def handler(request: httpx.Request, body=body, status=status, ctype=ctype):
            return httpx.Response(status, headers={"content-type": ctype}, content=body)

        with fetch_client(handler) as client:
            got = title_fetcher.fetch_title(url, client=client)
        assert isinstance(got, str)
        if got != url:
            assert got and got == got.strip() and "\n" not in got, (url, body[:80], got)


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="an inline SVG's <title> (an icon label) is stored as the page title "
    "(title_fetcher.py:458, soup.find('title'))",
)
def test_an_svg_icon_label_is_not_the_document_title():
    """HTML's document title is the first `<title>` in the HTML namespace. An
    `<svg><title>` is an accessibility label for one graphic. `html.parser`
    has no namespaces, so `soup.find("title")` takes the first one of either
    kind, and a page with no HTML title of its own is filed under its menu
    icon's label. That is a confident, wrong title, and it clears
    `title:unresolved`, so nothing revisits the item. The URL sentinel is the
    contract's answer for "no title"."""
    url = "https://fixturehost.org/article"
    svg = '<svg viewBox="0 0 8 8"><title>Close menu</title><path d="M0 0"/></svg>'
    # Positive controls: a real HTML title wins over a later SVG label, and a
    # page with no title at all falls back to the URL.
    assert title_of(url, html_page("<title>Real Article</title>", body_extra=svg)) == "Real Article"
    assert title_of(url, html_page("")) == url
    # The defect: the icon's label becomes the citation's title.
    with known_defect():
        assert title_of(url, html_page("", body_extra=svg)) == url


# Titles in scripts whose legacy encodings decode to plausible-looking Latin
# mojibake rather than failing, so nothing downstream notices.
_LEGACY_TITLES = (
    ("koi8-r", "Привет мир"),
    ("windows-1251", "Новости дня"),
    ("shift_jis", "日本語のタイトル"),
    ("iso-8859-7", "Ελληνικά νέα"),
    ("euc-kr", "한국어 제목"),
)


@pytest.mark.parametrize("charset,title", _LEGACY_TITLES, ids=[c for c, _ in _LEGACY_TITLES])
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="the charset in the HTTP Content-Type header is ignored when decoding the "
    "title, so a header-only legacy encoding is stored as mojibake (title_fetcher.py:457)",
)
def test_a_charset_declared_only_in_the_http_header_decodes_the_title(charset, title):
    """`_fetch_title_raw` hands raw bytes to `BeautifulSoup(body, "html.parser")`
    and never passes the response's declared charset, so bs4 guesses. Without
    a `<meta charset>` in the page, a KOI8-R, Windows-1251, Shift_JIS,
    ISO-8859-7 or EUC-KR title is decoded as Windows-1252 and stored as, e.g.,
    "ðÒÉ×ÅÔ ÍÉÒ". The header is
    the HTTP-level declaration a server sends precisely so the client need not
    guess."""
    url = "https://fixturehost.org/news"
    body = html_page(f"<title>{title}</title>").decode().encode(charset)
    meta = html_page(f"<title>{title}</title>", head_extra=f'<meta charset="{charset}">')
    # Positive controls: the same bytes decode exactly when the page says its
    # charset in a <meta>, and UTF-8 needs no declaration at all.
    assert title_of(url, meta.decode().encode(charset)) == title
    assert title_of(url, html_page(f"<title>{title}</title>")) == title
    # The defect: the header says it, and the title is mojibake.
    with known_defect():
        assert title_of(url, body, f"text/html; charset={charset}") == title


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="every github.com/<owner>/<repo>/... deep link (issue, PR, file) is titled with "
    "the repository's name and description (title_fetcher.py:302, unanchored path regex)",
)
def test_a_github_deep_link_is_not_titled_as_its_repository():
    """`_github_title` matches `^/([^/]+)/([^/]+)` with no end anchor, so an
    issue, a pull request and a source file are all resolved through
    `/repos/{owner}/{repo}` and stored under the repository's title. Two
    different issues of one repo become indistinguishable items. The repo's
    own `github_visibility.repo_slug` draws this line ("Only a repo ROOT ... a
    URL that is merely hosted on github.com ... must not be asked about as
    one"), and `test_a_gate_carries_no_resource.py` expects an issue URL to
    carry the issue page's title, which it gets only because its mock serves
    HTML to the API call too."""
    repo_title = "octo/widget: A widget library"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "api.github.com":
            assert request.url.path == "/repos/octo/widget"
            return httpx.Response(
                200, json={"full_name": "octo/widget", "description": "A widget library"}
            )
        page = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=html_page(f"<title>Page {page} · octo/widget</title>"),
        )

    with fetch_client(handler) as client:
        # Positive control: the repository root IS the repository.
        assert (
            title_fetcher.fetch_title("https://github.com/octo/widget", client=client) == repo_title
        )
        issue = title_fetcher.fetch_title("https://github.com/octo/widget/issues/12", client=client)
        blob = title_fetcher.fetch_title(
            "https://github.com/octo/widget/blob/main/parse.py", client=client
        )
    # The defect: both deep links come back as the repository (one assert, so
    # neither case hides behind the other).
    with known_defect():
        assert repo_title not in (issue, blob), (issue, blob)


# --- snapshot: the hasher and its stored fingerprints ------------------------------


def _hash_in_chunks(body: bytes, cuts: list[int], max_bytes: int) -> snapshot.PageRead:
    pieces = [body[a:b] for a, b in zip([0, *cuts], [*cuts, len(body)])]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, content=iter(pieces))

    with fetch_client(handler) as client:
        return snapshot.hash_page("https://fixturehost.org/p", client=client, max_bytes=max_bytes)


def test_hash_page_does_not_depend_on_how_the_transport_chunks_the_body():
    """Chunk sizes belong to the transport. A digest, a covered span or a unit
    list that moved with them would report our own network as the source
    changing. Random bodies, random cut points, random caps: one answer."""
    body = b"<html><body>" + b"stable provenance " * 500 + b"</body></html>"
    whole = _hash_in_chunks(body, [], 10**9)
    # Positive controls, exact.
    assert whole.digest == hashlib.sha256(body).hexdigest()
    assert (whole.covers_bytes, whole.complete) == (len(body), True)
    assert sum(u.nbytes for u in whole.units) == len(body)
    capped = _hash_in_chunks(body, [], 1000)
    assert capped.digest == hashlib.sha256(body[:1000]).hexdigest()
    assert (capped.covers_bytes, capped.complete) == (1000, False)

    rng = random.Random(1789)
    for _ in range(60):
        size = rng.randint(0, 6000)
        body = bytes(rng.choice(b"ab <>/\n\x00\xff") for _ in range(size))
        cap = rng.choice((10**9, rng.randint(1, 7000)))
        reference = _hash_in_chunks(body, [], cap)
        cuts = (
            sorted(rng.sample(range(1, size), min(size - 1, rng.randint(1, 40))))
            if size > 1
            else []
        )
        assert _hash_in_chunks(body, cuts, cap) == reference, (size, cap, cuts[:5])
        assert reference.covers_bytes == min(size, cap)
        assert reference.digest == hashlib.sha256(body[:cap]).hexdigest()


def test_stable_similarity_answers_every_fuzzed_sketch():
    """Stored sketches are read back from the index. Unreadable is None, never
    a raise and never a number outside [0, 1]; a readable sketch agrees with
    itself and the measure is symmetric."""
    a = snapshot.sketch_of(hashlib.sha256(str(i).encode()).hexdigest() for i in range(10))
    b = snapshot.sketch_of(hashlib.sha256(str(i).encode()).hexdigest() for i in range(5, 15))
    assert snapshot.stable_similarity(a, a) == 1.0
    assert snapshot.stable_similarity(a, b) == 5 / 15
    assert snapshot.stable_similarity("", a) is None
    assert snapshot.stable_similarity("not,a,sketch", a) is None

    rng = random.Random(55)
    hexes = "0123456789abcdef"
    samples = [a, b]
    for _ in range(600):
        parts = []
        for _ in range(rng.randint(0, 6)):
            part = "".join(rng.choice(hexes) for _ in range(16))
            if rng.random() < 0.3:
                part = _mutate(rng, part)
            parts.append(part)
        samples.append(rng.choice((",", ", ", ";")).join(parts))
    for s in samples:
        for t in (a, s):
            got = snapshot.stable_similarity(s, t)
            assert got is None or 0.0 <= got <= 1.0, (s, t, got)
            assert snapshot.stable_similarity(t, s) == got
        mine = snapshot.stable_similarity(s, s)
        assert mine is None or mine == 1.0, (s, mine)

    # Full sketches take the bottom-k branch, which the short ones above never
    # reach: overlapping pools of 150-400 digests, cut to SKETCH_SIZE values.
    def full(ids) -> str:
        return snapshot.sketch_of(hashlib.sha256(b"%d" % i).hexdigest() for i in ids)

    assert snapshot.stable_similarity(full(range(300)), full(range(300))) == 1.0
    assert snapshot.stable_similarity(full(range(300)), full(range(1000, 1300))) == 0.0

    # Exact: the shared value 300 lies outside the 128 smallest of the union,
    # so bottom-k sees no overlap. Counting the shared values of either sketch
    # instead would answer 1/128.
    def stored(values) -> str:
        return ",".join(f"{v:016x}" for v in sorted(values))

    x = stored([*range(1, 128), 300])
    y = stored([*range(128, 255), 300])
    assert snapshot.stable_similarity(x, y) == snapshot.stable_similarity(y, x) == 0.0
    for _ in range(40):
        lo, hi = rng.randint(0, 200), rng.randint(150, 400)
        x, y = full(range(0, hi)), full(range(lo, lo + hi))
        got = snapshot.stable_similarity(x, y)
        assert got is not None and 0.0 <= got <= 1.0
        assert snapshot.stable_similarity(y, x) == got, (lo, hi)


# --- staleness: version strings from a manifest on disk ----------------------------


def test_version_classify_answers_every_fuzzed_version_pair():
    """Two versions from two files on disk. Three answers, total, symmetric,
    and reflexive on anything it can read."""
    assert staleness.classify("0.66.0", "0.66.0") == staleness.CURRENT
    assert staleness.classify("0.66.0", "0.066.0") == staleness.CURRENT
    assert staleness.classify("0.66.0", "0.66.1") == staleness.MISMATCH
    assert staleness.classify("0.66.0", "v0.66.0") == staleness.UNKNOWN

    rng = random.Random(66)
    pieces = ("0", "1", "66", "007", ".", "..", "-", "v", " ", "١", "²", "9" * 5000, "a", "")
    versions = ["".join(rng.choice(pieces) for _ in range(rng.randint(0, 6))) for _ in range(800)]
    for x, y in zip(versions, reversed(versions)):
        got = staleness.classify(x, y)
        assert got in (staleness.CURRENT, staleness.MISMATCH, staleness.UNKNOWN)
        assert staleness.classify(y, x) == got
        assert staleness.classify(x, x) in (staleness.CURRENT, staleness.UNKNOWN)


# --- doi_gate: another program's JSON on stdout -----------------------------------


class _Proc:
    def __init__(self, stdout: str) -> None:
        self.stdout, self.stderr, self.returncode = stdout, "", 0


def test_ghostcite_output_of_any_shape_is_a_result_or_unavailable():
    """ghostcite's stdout is parsed, not trusted. Any payload yields a
    GateResult and a printable report; a shape it cannot read is
    "unavailable", never an empty findings list that reads as clean."""
    good = json.dumps(
        {
            "findings": [{"doi": "10.1/x", "tier": "retracted", "message": "m"}],
            "summary": {"with_doi": 1, "retraction_source": "rw"},
        }
    )
    result = doi_gate.run_ghostcite(["10.1/x"], runner=lambda *a, **k: _Proc(good))
    assert (result.checked, result.unavailable, len(result.findings)) == (1, "", 1)
    assert doi_gate.format_gate_report(result, by_url={"10.1/x": "https://doi.org/10.1/x"})[:2] == [
        "  [retracted] https://doi.org/10.1/x",
        "          m",
    ]
    bad = doi_gate.run_ghostcite(["10.1/x"], runner=lambda *a, **k: _Proc("[]"))
    assert bad.unavailable == "ghostcite output did not have the expected shape"

    rng = random.Random(1101)
    for _ in range(1500):
        payload = fuzz_json(rng)
        if rng.random() < 0.5:
            payload = {"findings": fuzz_json(rng), "summary": fuzz_json(rng)}
        result = doi_gate.run_ghostcite(
            ["10.1/x"], runner=lambda *a, p=payload, **k: _Proc(json.dumps(p))
        )
        lines = doi_gate.format_gate_report(result, by_url={})
        assert all(isinstance(line, str) for line in lines)
        if not result.unavailable:
            assert isinstance(result.findings, list) and result.checked >= 0
        else:
            assert result.findings == []


# --- registry: another program's JSON file -----------------------------------------


def test_resolve_pinned_answers_every_fuzzed_registry(tmp_path: Path):
    """`installed_plugins.json` is written by the plugin manager. Whatever is
    in it, the resolver answers (path, when) or (None, None): the caller is a
    staleness guard and a health check that must not crash on it."""
    root = tmp_path / "plugins" / "0.66.0"
    root.mkdir(parents=True)
    path = tmp_path / "installed_plugins.json"
    path.write_text(
        json.dumps(
            {
                "plugins": {
                    "zotero-provenance@m": [
                        {"installPath": str(root), "lastUpdated": "2026-12-01T00:00:00Z"}
                    ]
                }
            }
        )
    )
    assert registry.resolve_pinned(own_root=None, registry_path=path) == (
        root.resolve(),
        datetime(2026, 12, 1, tzinfo=timezone.utc),
    )

    rng = random.Random(2026)
    for _ in range(600):
        doc = fuzz_json(rng)
        if rng.random() < 0.6:
            entries = [
                {
                    rng.choice(("installPath", "lastUpdated", "installedAt")): rng.choice(
                        (str(root), "", "Z", "2026-12-01T00:00:00", "2026-12-01T00:00:00Z", 5, None)
                    )
                    for _ in range(rng.randint(0, 3))
                }
                for _ in range(rng.randint(0, 3))
            ]
            key = rng.choice(("zotero-provenance@m", "zotero-provenance", "x@y", ""))
            doc = {"plugins": {key: entries}}
        path.write_text(json.dumps(doc))
        pinned, when = registry.resolve_pinned(own_root=None, registry_path=path)
        if pinned is None:
            assert when is None, doc
        else:
            # Not `== root`: an entry naming a directory that does not exist
            # ("Z") is still a candidate here and is skipped by the shell's
            # `cd`. #95 lists that divergence as an owner decision, so this
            # guard asserts only the resolver's own contract.
            assert isinstance(pinned, Path) and pinned.is_absolute(), doc
        assert when is None or when.tzinfo is not None


# --- delta: Zotero item tags ---------------------------------------------------------


def test_seen_dates_reads_only_well_formed_seen_tags():
    """Tag strings are free text in the library (anyone can type a tag). Only
    a real calendar date under `seen:` counts, and the result is sorted."""
    item = {
        "data": {
            "tags": [
                {"tag": "seen:2026-12-01"},
                {"tag": "seen:2026-02-30"},
                {"tag": "seen:2026-11-30"},
                {"tag": "triaged"},
            ]
        }
    }
    assert delta.seen_dates(item) == [date(2026, 11, 30), date(2026, 12, 1)]

    rng = random.Random(3011)
    for _ in range(1500):
        tags = []
        for _ in range(rng.randint(0, 5)):
            # Newlines left out: SEEN_RE ends in `$`, so "seen:2026-12-01\n"
            # also counts. Harmless (capture never writes one), not a finding.
            text = rng.choice(("seen:", "seen: ", "SEEN:", "")) + _mutate(rng, "2026-12-01")
            tags.append({"tag": text.replace("\n", "")})
        dates = delta.seen_dates({"data": {"tags": tags}})
        expected = []
        for t in tags:
            if re.fullmatch(r"seen:[0-9]{4}-[0-9]{2}-[0-9]{2}", t["tag"]):
                try:
                    expected.append(date.fromisoformat(t["tag"][5:]))
                except ValueError:
                    pass
        assert dates == sorted(expected), tags


# --- health: the capture log another process wrote ----------------------------------

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
STALE_OK = {
    "ts": "2026-12-01T10:00:00+00:00",
    "root": "/plugins/0.65.0",
    "pinned_root": "/plugins/0.66.0",
    "incident_id": "ok-1",
    "urls_seen": 1,
    "urls_new": 1,
}
STALE_OK_INCIDENT = {
    "id": "ok-1",
    "url": None,
    "ts": "2026-12-01T10:00:00+00:00",
    "kind": "stale",
    "root": "/plugins/0.65.0",
    "project": "?",
}


def test_health_log_parser_answers_every_fuzzed_log():
    """`_each` promises that one corrupt line cannot blind the rest. Finite
    fuzzed records (the infinite counter is its own xfail below) never raise
    out of evaluate or incidents, and a valid record still counts after any
    amount of junk."""
    ok = json.dumps(STALE_OK) + "\n"
    assert health.incidents([ok], pinned_root=None) == [STALE_OK_INCIDENT]
    assert health.evaluate([ok], pinned_root=None, now=NOW, window=timedelta(hours=24)) == []
    assert health.evaluate(["junk\n"], pinned_root=None, now=NOW, window=timedelta(hours=24)) == [
        "the capture log has 1 line(s) but no readable records — it cannot be assessed, "
        "which is not the same as healthy"
    ]

    rng = random.Random(777)
    for _ in range(800):
        lines = []
        for _ in range(rng.randint(0, 6)):
            if rng.random() < 0.7:
                record = fuzz_json(rng)
                if isinstance(record, dict) and rng.random() < 0.6:
                    record.setdefault(
                        "ts",
                        rng.choice(
                            (
                                "2026-12-01T10:00:00+00:00",
                                "2026-12-01T10:00:00-0400",
                                "2099-01-01T00:00:00Z",
                                "9999-12-31T23:59:59-23:59",
                                "0001-01-01T00:00:00+23:59",
                                "2026-12-01",
                            )
                        ),
                    )
                lines.append(json.dumps(record, allow_nan=False) + "\n")
            else:
                lines.append(_mutate(rng, ok))
        warnings = health.evaluate(
            lines, pinned_root="/plugins/0.66.0", now=NOW, window=timedelta(hours=24)
        )
        assert all(isinstance(w, str) for w in warnings)
        found = health.incidents([ok, *lines], pinned_root=None, require_id=False)
        assert found[0] == STALE_OK_INCIDENT, lines


@pytest.mark.parametrize("counter", ["Infinity", "-Infinity", "1e999"])
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="a capture.log counter that parses to inf raises OverflowError out of "
    "health._wrote, which catches only TypeError/ValueError (health.py:145)",
)
def test_an_infinite_write_counter_is_unreadable_not_a_crash(counter):
    """`json.loads` accepts `Infinity` and `1e999` (the latter is RFC-valid
    JSON) as `float('inf')`, and `int(inf)` raises `OverflowError`. One such
    line ends `incidents()`, and with it every valid incident after it. Also
    reported in #129."""
    ok = json.dumps(STALE_OK) + "\n"
    assert health.incidents([ok], pinned_root=None) == [STALE_OK_INCIDENT]
    nan = json.dumps({**STALE_OK, "incident_id": "nan-1", "urls_new": float("nan")})
    assert health.incidents([ok, nan], pinned_root=None) == [STALE_OK_INCIDENT]
    bad = json.dumps({**STALE_OK, "incident_id": "inf-1"}).replace(
        '"urls_new": 1', f'"urls_new": {counter}'
    )
    with known_defect(OverflowError):
        assert health.incidents([ok, bad], pinned_root=None)[0] == STALE_OK_INCIDENT


def _health_check(state: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(PLUGIN_ROOT / "scripts" / "zotero_capture_health.py")],
        env=clean_env(state),
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="the SessionStart health check exits 1 with a traceback on a capture.log line "
    "whose counter is 1e999 (health.py:145, reached unguarded from health_cli._migrate_legacy)",
)
def test_the_health_check_process_survives_an_infinite_counter(tmp_path: Path):
    """Real process, real log file. `_migrate_legacy` replays the whole log on
    every start and catches only OSError, so the OverflowError leaves the
    shim with exit 1, and `hooks/session-health.sh` prints only "the health
    check itself failed": every real warning (open incidents, the retry
    queue, interrupted runs) is lost on every session start until someone
    edits the log by hand. Also reported in #129."""
    ok = json.dumps(STALE_OK) + "\n"
    good_state = tmp_path / "good"
    good_state.mkdir()
    (good_state / "capture.log").write_text(ok)
    run = _health_check(good_state)
    # Positive control: the valid log is read and its incident reported.
    assert run.returncode == 0, run.stderr
    assert "1 open integrity incident(s) [stale]" in run.stdout

    bad_state = tmp_path / "bad"
    bad_state.mkdir()
    bad = json.dumps({**STALE_OK, "incident_id": "inf-1"}).replace(
        '"urls_new": 1', '"urls_new": 1e999'
    )
    (bad_state / "capture.log").write_text(ok + bad + "\n")
    run = _health_check(bad_state)
    with known_defect():
        assert run.returncode == 0, run.stderr[-300:]
    assert "1 open integrity incident(s) [stale]" in run.stdout


# --- opjournal: the operations journal on disk ------------------------------------

_START = {"event": "start", "op_id": "op-1", "ts": "2026-12-01T10:00:00", "command": "retire"}
_JOURNAL_CASES = {
    "json-array-line": "[]",
    "json-null-line": "null",
    "json-number-line": "42",
    "step-without-target": json.dumps({"event": "step", "op_id": "op-1", "seq": 1}),
    "unhashable-op-id": json.dumps({"event": "start", "op_id": ["op-2"], "ts": "x"}),
    "int-ts-beside-str-ts": json.dumps({"event": "start", "op_id": "op-2", "ts": 5}),
}


def test_journal_reader_answers_every_fuzzed_well_shaped_event(tmp_path: Path):
    """Events with the shapes the writer produces, in any order and with any
    field values, never raise and always report the run that did not end."""
    db = tmp_path / "x.db"
    path = opjournal.journal_path(db)
    path.write_text(json.dumps(_START) + "\n")
    expected = [
        {
            "op_id": "op-1",
            "command": "retire",
            "started": "2026-12-01T10:00:00",
            "args": "",
            "steps": 0,
            "last_target": None,
        }
    ]
    assert opjournal.unfinished_operations(db) == expected

    rng = random.Random(161)
    for _ in range(300):
        events = [_START]
        for _ in range(rng.randint(0, 6)):
            kind = rng.choice(("start", "step", "outcome", "end"))
            event = {
                "event": kind,
                "op_id": rng.choice(("op-2", "op-3", "")),
                "seq": rng.randint(0, 9),
                "ts": "2026-12-0%dT00:00:00" % rng.randint(1, 9),
                "command": "c",
            }
            if kind == "step":
                event["target"] = _mutate(rng, "https://fixturehost.org/a")
            events.append(event)
        lines = [json.dumps(e) for e in events]
        if rng.random() < 0.5:
            # A torn line, kept invalid as JSON: valid non-object JSON is the
            # separate case in the test below, not this guard's subject.
            torn = "#" + _mutate(rng, lines[0])[: rng.randint(0, 40)]
            lines.insert(rng.randint(0, len(lines)), torn)
        path.write_text("\n".join(lines) + "\n", errors="surrogateescape")
        ops = opjournal.unfinished_operations(db)
        assert {"op-1"} <= {o["op_id"] for o in ops}, lines


@pytest.mark.parametrize("case", sorted(_JOURNAL_CASES))
def test_one_odd_journal_line_does_not_hide_the_unfinished_run(tmp_path: Path, case: str):
    """`read_events` skips a line that is not JSON ("treating the whole
    journal as unreadable is not" right), but keeps any JSON value, and
    `unfinished_operations` then assumes each is a dict with a hashable
    `op_id`, a `target` on every step and comparable `ts`. Each case here
    raises on its own. Also reported in #111 (#6) and fixed in #91."""
    db = tmp_path / "x.db"
    path = opjournal.journal_path(db)
    path.write_text(json.dumps(_START) + "\nnot json\n")
    assert [o["op_id"] for o in opjournal.unfinished_operations(db)] == ["op-1"]
    path.write_text(json.dumps(_START) + "\n" + _JOURNAL_CASES[case] + "\n")
    assert "op-1" in [o["op_id"] for o in opjournal.unfinished_operations(db)]

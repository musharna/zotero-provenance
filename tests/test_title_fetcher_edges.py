"""title_fetcher regressions found by a correctness review of the module alone.

Every defect test below was run against the module as it stood before its fix
and seen to fail for the reason its docstring states; each carries a positive
control showing the legitimate path still returns a real title. No test here
touches the network: the transport is mocked and every resolver is injected,
except the two `_resolve` checks, which drive the real `socket.getaddrinfo` on
inputs that never leave the host (`localhost`, and a label glibc refuses
locally).
"""

from __future__ import annotations

import ipaddress
import time

import httpx
import pytest

import zotero_capture.title_fetcher as tf
from zotero_capture.title_fetcher import (
    MAX_BYTES,
    GuardedTransport,
    UnsafeHostError,
    _clean_title,
    _resolve,
    fetch_title,
)

URL = "https://fixturehost.org/page"

# Enough prose that a complete document is not judged an access gate (0.54.0).
_PROSE = b"<body><p>" + b"A sentence of ordinary page content. " * 30 + b"</p></body>"


class _Chunks(httpx.SyncByteStream):
    def __init__(self, *parts: bytes):
        self._parts = parts

    def __iter__(self):
        return iter(self._parts)


def _html(*parts: bytes, status: int = 200) -> httpx.MockTransport:
    return httpx.MockTransport(
        lambda req: httpx.Response(
            status, headers={"content-type": "text/html"}, stream=_Chunks(*parts)
        )
    )


def _fetch(transport: httpx.BaseTransport, url: str = URL) -> str:
    with httpx.Client(transport=transport, follow_redirects=True) as client:
        return fetch_title(url, client=client)


def _best_of(fn, repeats: int = 3) -> float:
    """The fastest of a few runs: noise only ever adds time, never removes it."""
    best = float("inf")
    for _ in range(repeats):
        start = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - start)
    return best


# --- 1. scanning remote bytes must be linear in their length ---------------
#
# These compare two inputs of the SAME length rather than holding either to a
# wall-clock budget: a slow host slows both alike, so only the shape of the
# work can move the ratio. Before the fix the ratio was in the thousands.

_RATIO_LIMIT = 50


def test_a_page_of_unclosed_title_openers_costs_what_any_page_of_its_size_does():
    """The stop condition was `<title[^>]*>.*?</title>` searched over the
    whole buffer after every chunk. With no closing tag, every `<title` in the
    buffer starts a lazy scan to its end: quadratic in the page, and a regex
    cannot be interrupted, so the 1 s deadline was never consulted. Measured on
    the old code: 64 KiB of `<title>` took 2.0 s for ONE search, 256 KiB (one
    gzip-inflated chunk) about 32 s.
    """
    size = 64 * 1024
    hostile = b"<html><head>" + b"<title>" * (size // 7)
    benign = b"<html><head>" + b"x" * (len(hostile) - 12)

    hostile_s = _best_of(lambda: _fetch(_html(hostile)))
    benign_s = _best_of(lambda: _fetch(_html(benign)))

    assert _fetch(_html(hostile)) == URL, "no closing tag: there is no title"
    assert hostile_s < benign_s * _RATIO_LIMIT, (hostile_s, benign_s)
    # Positive control: the linear scan still finds a real title.
    assert _fetch(_html(b"<html><head><title>Fine</title></head>" + _PROSE)) == "Fine"


def test_cleaning_a_title_full_of_unclosed_markup_is_linear():
    """`_MARKUP_RE` ended in `[^>]*>`: every `<sup` with no `>` after it scanned
    to the end of the title, so a 240 KB scraped title took 5 s to clean, after
    the read deadline had already passed. A tag cannot contain `<`, so the scan
    now stops at the next one.
    """
    n = 16 * 1024
    hostile = "<sup" * n
    benign = "abcd" * n

    hostile_s = _best_of(lambda: _clean_title(hostile))
    benign_s = _best_of(lambda: _clean_title(benign))

    assert _clean_title(hostile) == hostile, "an unclosed `<sup` is not markup"
    assert hostile_s < max(benign_s, 1e-4) * _RATIO_LIMIT, (hostile_s, benign_s)
    # Positive control: real markup is still removed.
    assert _clean_title("H<sub>2</sub>O and <i>E. coli</i>") == "H2O and E. coli"


def test_checking_for_the_title_after_every_chunk_is_linear_in_the_page(monkeypatch):
    """The read loop asked "has a whole title arrived?" after every chunk by
    rescanning the buffer from byte 0, so many small chunks were quadratic:
    measured before the fix, 8x the bytes in 64-byte chunks cost 52x the time
    (2.8 ms -> 146 ms). Bounded today by the deadline and MAX_BYTES, but it is
    the shape this file exists to remove. The clock is frozen so the deadline
    cannot cut the larger read short and flatter the ratio.
    """

    class _Frozen:
        def monotonic(self):
            return 0.0

    monkeypatch.setattr(tf, "time", _Frozen())

    def read(n: int) -> tuple[str, float]:
        doc = b"<html><head><title>" + b"x" * n  # an opener that never closes
        parts = [doc[i : i + 64] for i in range(0, len(doc), 64)]
        got = _fetch(_html(*parts))
        return got, _best_of(lambda: _fetch(_html(*parts)))

    small_got, small_s = read(32 * 1024)
    big_got, big_s = read(MAX_BYTES - 64)
    assert small_got == big_got == URL
    # 8x the bytes: linear work is ~8x; the rescan was ~50x.
    assert big_s < small_s * 20, (small_s, big_s)
    # Positive control: a title dribbled in the same small chunks is still found.
    whole = b"<html><head><title>Dribbled</title></head>" + _PROSE
    assert _fetch(_html(*[whole[i : i + 64] for i in range(0, len(whole), 64)])) == "Dribbled"


# --- 2. an internationalised host is checked and pinned as itself ----------


def _record_hops(hops: list[tuple[str, str, str | None]]):
    def handler(request: httpx.Request) -> httpx.Response:
        hops.append(
            (
                request.url.host,
                request.headers["Host"],
                request.extensions.get("sni_hostname"),
            )
        )
        return httpx.Response(200)

    return handler


@pytest.mark.parametrize(
    "url, a_label",
    [
        # IDNA 2008 (httpx, browsers) and IDNA 2003 (Python's "idna" codec,
        # which socket.getaddrinfo and ssl apply to a str host) disagree on the
        # deviation characters. faß.de and fass.de are separate registrations.
        ("https://faß.de/x", "xn--fa-hia.de"),
        ("https://βόλος.com/x", "xn--nxasmm1c.com"),
        # Where the two agree, the guard still asks in the A-label form, which
        # is what the DNS query carries anyway.
        ("https://münchen.de/x", "xn--mnchen-3ya.de"),
        # Positive control: an ASCII name passes through unchanged.
        ("https://cdn.test-host/x", "cdn.test-host"),
    ],
)
def test_the_guard_resolves_and_pins_the_host_the_url_names(url: str, a_label: str):
    """The guard handed `url.host`, the Unicode form, to the resolver and to
    TLS. Python encodes a str host with IDNA 2003, which maps `ß` to `ss`: the
    check resolved fass.de, the connection was pinned to fass.de's address and
    its certificate was verified for fass.de, while the Host header (from httpx,
    IDNA 2008) named xn--fa-hia.de. The title of one site was fetched for
    another's URL.
    """
    asked: list[str] = []
    hops: list[tuple[str, str, str | None]] = []

    def resolver(host: str):
        asked.append(host)
        return [ipaddress.ip_address("93.184.216.34")]

    transport = GuardedTransport(httpx.MockTransport(_record_hops(hops)), resolve=resolver)
    with httpx.Client(transport=transport) as client:
        assert client.get(url).status_code == 200

    assert asked == [a_label], "the guard resolved a different name than the URL's"
    connected_to, host_header, sni = hops[0]
    assert connected_to == "93.184.216.34"
    assert host_header == a_label
    assert sni == a_label, "TLS would verify the certificate of a different name"


def test_the_stdlib_codec_really_does_name_a_different_host():
    """Why the test above matters, executed rather than asserted from memory:
    the codec socket and ssl apply to a str host maps faß.de onto fass.de,
    while the URL itself (httpx, IDNA 2008) names xn--fa-hia.de."""
    assert "faß.de".encode("idna") == b"fass.de"
    assert httpx.URL("https://faß.de/").raw_host == b"xn--fa-hia.de"


def test_the_real_resolver_answers_an_ascii_name():
    """Positive control at the real boundary: `_resolve` drives the real
    `socket.getaddrinfo`, and localhost answers from the hosts file offline."""
    addresses = _resolve("localhost")
    assert addresses and all(a.is_loopback for a in addresses)


def test_a_name_the_codec_cannot_encode_is_refused_as_unresolvable():
    """A 64-character label is a valid httpx URL, but Python's idna codec
    raises UnicodeError on it before any lookup. That is not an OSError, so it
    escaped the guard as a bare UnicodeError instead of UnsafeHostError, and
    any caller that handles refusals by type saw a crash. Resolving the
    A-label as bytes skips the codec; glibc rejects the label itself.
    """
    host = "a" * 64 + ".invalid"
    with pytest.raises(OSError):
        _resolve(host)

    hops: list[tuple[str, str, str | None]] = []
    transport = GuardedTransport(httpx.MockTransport(_record_hops(hops)))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(UnsafeHostError, match="does not resolve"):
            client.get(f"https://{host}/x")
    assert hops == []


# --- 3. the title judged whole must be the title that is returned ----------


def test_a_title_straddling_the_read_cap_is_not_returned_cut_short():
    """The closing tag arrived, so the read loop judged the title whole, but
    the body was then cut to MAX_BYTES before parsing, which dropped the closing
    tag, and BeautifulSoup returned the unclosed fragment. "Real Tit" is the
    exact harm the closing-tag rule exists to prevent: it clears
    title:unresolved and nothing revisits the item.
    """
    pre, post = b"<html><head><script>", b"</script>"
    pad = MAX_BYTES - len(pre) - len(post) - len(b"<title>Real Tit")
    straddling = pre + b"x" * pad + post + b"<title>Real Title</title></head>" + _PROSE
    assert straddling[MAX_BYTES - 15 : MAX_BYTES] == b"<title>Real Tit"

    assert _fetch(_html(straddling)) == URL

    # Positive control: the same page with the title wholly inside the cap.
    inside = pre + b"x" * (pad - 100) + post + b"<title>Real Title</title></head>" + _PROSE
    assert _fetch(_html(inside)) == "Real Title"


def test_a_commented_out_title_does_not_vouch_for_a_cut_off_one(monkeypatch):
    """The read loop's "whole title arrived" test matched a `<title>` inside a
    comment, while BeautifulSoup (correctly) skips comments and took the real
    one, which the deadline had cut. Two different elements were being judged
    and returned. The returned title must itself be closed.
    """
    calls = {"n": 0}

    class _Clock:
        def monotonic(self):
            calls["n"] += 1
            return 0.0 if calls["n"] == 1 else 999.0  # blown after the first chunk

    monkeypatch.setattr(tf, "time", _Clock())
    first = b"<html><head><!-- <title>old</title> --><title>Real Tit"
    assert _fetch(_html(first, b"le</title></head>" + _PROSE)) == URL

    # Positive control: the whole title in the first chunk is still taken.
    calls["n"] = 0
    whole = b"<html><head><!-- <title>old</title> --><title>Real Title</title>"
    assert _fetch(_html(whole, b"</head>" + _PROSE)) == "Real Title"


# --- 4. a scraped title is decoded once, not twice -------------------------


@pytest.mark.parametrize(
    "source, expected",
    [
        # MDN's own page titles for HTML elements. The tag is written escaped,
        # so it is text, and it IS the subject of the page.
        (
            b"&lt;sup&gt;: The Superscript element - HTML | MDN",
            "<sup>: The Superscript element - HTML | MDN",
        ),
        (b"&lt;i&gt;: The Idiomatic Text element", "<i>: The Idiomatic Text element"),
        # A page that shows a literal entity reference in its title.
        (b"AT&amp;amp;T", "AT&amp;T"),
        (b"Escaping &amp;nbsp; in HTML", "Escaping &nbsp; in HTML"),
    ],
)
def test_an_escaped_title_keeps_the_text_the_page_shows(source: bytes, expected: str):
    """BeautifulSoup already decodes the title's entities. `fetch_title` then
    ran `_clean_title` on that text, which strips "markup" and unescapes AGAIN:
    `&lt;sup&gt;` became "<sup>" and was then deleted, and `&amp;amp;` became
    "&". The title is now taken from the element's source, so the one cleaning
    pass sees literal tags as tags and escaped ones as text.
    """
    page = b"<html><head><title>" + source + b"</title></head>" + _PROSE
    assert _fetch(_html(page)) == expected


@pytest.mark.parametrize(
    "source, expected",
    [
        # Positive controls: what the cleaning pass is FOR still happens.
        (b"foo <span>bar</span>", "foo bar"),
        (b"Genes &amp; Development", "Genes & Development"),
        (b"Cost &lt; 5% of baseline", "Cost < 5% of baseline"),
        (b"  Spread\n  over\tlines  ", "Spread over lines"),
        (b"Caf\xc3\xa9 &#8211; Menu", "Café – Menu"),
    ],
)
def test_a_title_is_still_cleaned_once(source: bytes, expected: str):
    page = b'<html><head><meta charset="utf-8"><title>' + source + b"</title></head>" + _PROSE
    assert _fetch(_html(page)) == expected


# --- 4b. html.parser's (line, column) maps back to the right index ---------
#
# `_title_source` turns bs4's (sourceline, sourcepos) into an index with its
# own line counting. These cases put the <title> past line 1, after the line
# endings and encodings a real head carries, so an off-by-one in that arithmetic
# has somewhere to show.

_HEADS = {
    "lf": "<!doctype html>\n<html>\n<head>\n  <meta x>\n  <TITLE lang=en>{t}</TITLE>\n",
    "crlf": "<!doctype html>\r\n<html>\r\n<head>\r\n  <title>{t}</title>\r\n",
    "lone-cr": "<html>\r<head>\r<title>{t}</title>\r",
    "bom": "﻿<html>\n<head>\n<title>{t}</title>\n",
    "non-ascii-before": "<html>\n<!-- café 日本 \U0001f600 -->\n<head><title>{t}</title>\n",
    "deep": "\n" * 500 + "<head>" + " " * 300 + "<title>{t}</title>",
}


def _start_tag_positions(text: str) -> list[tuple[str, int, int]]:
    """Every start tag with the (line, column) the real html.parser reports."""
    from html.parser import HTMLParser

    seen: list[tuple[str, int, int]] = []

    class _Recorder(HTMLParser):
        def handle_starttag(self, tag, attrs):
            seen.append((tag, *self.getpos()))

    parser = _Recorder()
    parser.feed(text)
    parser.close()
    return seen


@pytest.mark.parametrize("name", sorted(_HEADS))
def test_every_position_html_parser_reports_maps_to_its_tag(name: str):
    """Checked against the real html.parser, not against a belief about how it
    counts: every start tag it reports, the offset must land on that tag's `<`."""
    text = _HEADS[name].format(t="Real") + "<body><p>x</p><br></body>"
    positions = _start_tag_positions(text)
    # Off line 1, or (lone CR, which html.parser does not count) far along it.
    assert any(t == "title" and (line > 1 or col > 0) for t, line, col in positions), positions
    for tag, line, column in positions:
        offset = tf._source_offset(text, line, column)
        assert text[offset : offset + 1 + len(tag)].lower() == f"<{tag}", (tag, line, column)


# The same heads, served: a commented-out decoy title sits both on the line
# above the real one and earlier on its own line, so an offset that lands even
# one line early is caught taking the decoy rather than passing by luck.
_DECOY = "<!-- <title>Decoy</title> -->"


@pytest.mark.parametrize("name", sorted(_HEADS))
@pytest.mark.parametrize("charset", ["utf-8", "iso-8859-1"])
def test_a_title_past_the_first_line_is_found_in_every_encoding(name: str, charset: str):
    head = _HEADS[name].format(t="Caf\u00e9 &amp; Menu")
    if charset != "utf-8":
        head = head.replace(" \u65e5\u672c \U0001f600", "")  # not encodable in latin-1
        head = head.lstrip("\ufeff")  # a UTF-8 BOM is not a latin-1 one
    eol = "\r\n" if name == "crlf" else "\r" if name == "lone-cr" else "\n"
    lines = head.split(eol)
    at = next(i for i, line in enumerate(lines) if "<title" in line.lower())
    opener = lines[at].lower().index("<title")
    lines[at] = lines[at][:opener] + _DECOY + lines[at][opener:]
    lines.insert(at, "    " + _DECOY)
    doc = eol.join(lines).replace("<head>", f'<head><meta charset="{charset}">', 1)
    page = doc.encode(charset) + b"</head>" + _PROSE
    assert page.count(b"Decoy") == 2

    assert _fetch(_html(page)) == "Caf\u00e9 & Menu"


# --- 5. only a success is a page --------------------------------------------


@pytest.mark.parametrize("status", [300, 302, 303])
def test_a_redirect_that_was_not_followed_is_not_the_page(status: int):
    """`>= 400` let every 3xx through. A 3xx with no Location is returned to us
    unfollowed, and its body is the server's notice ("300 Multiple Choices",
    "Object moved"), whose <title> was stored as the cited work's title.
    """
    notice = b"<html><head><title>Object moved</title></head>" + _PROSE
    assert _fetch(_html(notice, status=status)) == URL

    # Positive control: the same document served as a 200 is a page.
    assert _fetch(_html(notice, status=200)) == "Object moved"


# --- 6. the edges of the resolver and decoding fixes (fixwave, 2026-12-19) ----


_ATOM = (
    '<feed xmlns="http://www.w3.org/2005/Atom"><title>query</title>'
    "<entry><title>{}</title></entry></feed>"
)


@pytest.mark.parametrize(
    "path,arxiv_id",
    [
        ("/abs/1706.03762", "1706.03762"),
        ("/abs/hep-th/9711200", "hep-th/9711200"),
        ("/pdf/hep-th/9711200v2", "hep-th/9711200"),
        ("/abs/math.GT/0309136", "math.GT/0309136"),
        ("/abs/cond-mat/0102536v1", "cond-mat/0102536"),
    ],
)
def test_both_arxiv_id_shapes_reach_the_export_api(path: str, arxiv_id: str):
    """Old-style ids carry an archive, a hyphen or a subject class, and a slash.
    The pattern took only YYMM.NNNNN, so these never reached the export API."""
    asked: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params.get("id_list"))
        return httpx.Response(200, text=_ATOM.format(f"Paper {arxiv_id}"))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert tf._arxiv_title(client, f"https://arxiv.org{path}") == f"Paper {arxiv_id}"
    assert asked == [arxiv_id]


def _doi_answer_of(size: int) -> bytes:
    head, tail = b'{"title": "Capped", "pad": "', b'"}'
    return head + b"a" * (size - len(head) - len(tail)) + tail


def test_an_identifier_answer_is_read_up_to_the_cap_and_no_further():
    """Exactly MAX_BYTES is a whole answer; one byte more is not read whole, so
    there is no document to parse and the resolver gives way to the scrape."""

    def client_for(body: bytes) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))
        )

    at_cap, over_cap = _doi_answer_of(MAX_BYTES), _doi_answer_of(MAX_BYTES + 1)
    assert (len(at_cap), len(over_cap)) == (MAX_BYTES, MAX_BYTES + 1)
    with client_for(at_cap) as client:
        assert tf._doi_title(client, "https://doi.org/10.1234/x") == "Capped"
    with client_for(over_cap) as client:
        assert tf._doi_title(client, "https://doi.org/10.1234/x") is None


def test_a_github_description_that_is_not_text_is_left_out():
    """A resolver returns a str: a JSON object in `description` was formatted
    into the title as its Python repr."""

    def client_for(payload: dict) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload))
        )

    with client_for({"full_name": "o/r", "description": "A repo"}) as client:
        assert tf._github_title(client, "https://github.com/o/r") == "o/r: A repo"
    with client_for({"full_name": "o/r", "description": {"text": "A repo"}}) as client:
        assert tf._github_title(client, "https://github.com/o/r") == "o/r"


def test_a_mathml_title_is_not_the_document_title():
    """Like `<svg>`, `<math>` is foreign content: a `<title>` in it is not HTML's."""
    math = b"<math><title>x squared</title><mi>x</mi></math>"
    assert _fetch(_html(b"<html><head><title>Real</title></head>" + math + _PROSE)) == "Real"
    assert _fetch(_html(b"<html><head></head>" + math + _PROSE)) == URL


def test_a_header_charset_no_codec_knows_falls_back_to_the_guess():
    """The header charset is tried first, never trusted blindly: a name no codec
    knows is skipped and the page decodes as it did before."""
    page = "<html><head><title>Caf\u00e9</title></head>".encode() + _PROSE

    def served_as(ctype: str) -> httpx.MockTransport:
        return httpx.MockTransport(
            lambda r: httpx.Response(200, headers={"content-type": ctype}, content=page)
        )

    assert _fetch(served_as("text/html; charset=utf-8")) == "Caf\u00e9"
    assert _fetch(served_as("text/html; charset=no-such-codec")) == "Caf\u00e9"


def test_an_unpaired_surrogate_is_replaced_and_a_real_astral_character_kept():
    """`json.loads` hands back a lone surrogate as-is; it has no UTF-8 encoding,
    so the item POST could not be built."""
    assert _clean_title("Caf\u00e9 \U0001f98a study") == "Caf\u00e9 \U0001f98a study"
    assert _clean_title("Caf\u00e9 \ud83d study") == "Caf\u00e9 \ufffd study"
    assert _clean_title("\udc00 tail") == "\ufffd tail"

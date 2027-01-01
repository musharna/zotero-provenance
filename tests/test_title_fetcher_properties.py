"""Invariants of title_fetcher, checked over tables and seeded random inputs.

hypothesis is not a dev dependency of this repo, so the generated cases come
from `random.Random` with fixed seeds: every run checks the same inputs, and a
failure names the seed and case that broke. The invariants:

1. `_whole_title_span` gives the same verdict and span as the regex it replaced,
   `<title[^>]*>(.*?)</title>` (IGNORECASE | DOTALL), on str and on bytes.
2. `_clean_title` yields one line: no edge whitespace, no whitespace runs, no
   whitelisted markup left from markup-only input, never longer than its input.
3. `fetch_title` is total, and returns the URL exactly or a clean one-line title.
4. The title does not depend on how the bytes were chunked on the wire.
5. The address guard refuses every non-public answer before the transport is
   reached, admits every public one, and leaves the request addressed by name.
6. Identifier resolvers turn every malformed payload into "no title", never an
   exception, and an unknown host is never sent to an API.

Every test runs offline: transports are mocked and resolvers injected.
"""

from __future__ import annotations

import ipaddress
import random
import re

import httpx
import pytest

import zotero_capture.title_fetcher as tf
from zotero_capture.title_fetcher import (
    GuardedTransport,
    UnsafeHostError,
    _clean_title,
    _identifier_title,
    _whole_title_span,
    build_fetch_client,
    fetch_title,
)

URL = "https://fixturehost.org/page"
_PROSE = b"<body><p>" + b"A sentence of ordinary page content. " * 30 + b"</p></body>"


class _Chunks(httpx.SyncByteStream):
    def __init__(self, parts):
        self._parts = list(parts)

    def __iter__(self):
        return iter(self._parts)


def _serve(parts, *, status: int = 200, ctype: str = "text/html") -> httpx.MockTransport:
    return httpx.MockTransport(
        lambda req: httpx.Response(status, headers={"content-type": ctype}, stream=_Chunks(parts))
    )


def _fetch(transport: httpx.BaseTransport, url: str = URL) -> str:
    with httpx.Client(transport=transport, follow_redirects=True) as client:
        return fetch_title(url, client=client)


def _is_clean_line(s: str) -> bool:
    return s == s.strip() and not re.search(r"\s\s", s) and not re.search(r"[\n\r\t\f\v]", s)


# --- 1. the linear title scan agrees with the regex it replaced -----------

_OLD_STR = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_OLD_BYTES = re.compile(rb"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

# Fragments chosen to collide: openers in both cases, stray closers, lone `>`
# and `<`, a closer missing its `>`, and the prefix `<titlex` that the old
# pattern also counted as an opener.
_FRAGMENTS = [
    "<title",
    "<TITLE",
    "<Title",
    ">",
    "<",
    "</title>",
    "</TITLE>",
    "</title",
    "x",
    " ",
    "\n",
    "title",
    "<titlex",
    "/",
    "é",
]


def _random_doc(rng: random.Random) -> str:
    return "".join(rng.choice(_FRAGMENTS) for _ in range(rng.randint(0, 14)))


@pytest.mark.parametrize("seed", range(8))
def test_the_linear_scan_matches_the_old_regex_exactly(seed: int):
    rng = random.Random(seed)
    for case in range(500):
        doc = _random_doc(rng)
        old = _OLD_STR.search(doc)
        want = (old.start(1), old.end(1)) if old else None
        assert _whole_title_span(doc) == want, (seed, case, doc)

        raw = doc.encode("utf-8")
        old_b = _OLD_BYTES.search(raw)
        want_b = (old_b.start(1), old_b.end(1)) if old_b else None
        assert _whole_title_span(raw) == want_b, (seed, case, raw)
        assert _whole_title_span(bytearray(raw)) == want_b, (seed, case, raw)


@pytest.mark.parametrize("seed", range(4))
def test_the_resumable_check_agrees_with_a_fresh_scan_at_every_chunk(seed: int):
    """`_TitleArrival` resumes where it stopped; it must never disagree with
    scanning the whole buffer afresh, however the bytes are split, including
    an opener or closer cut across chunks."""
    rng = random.Random(3000 + seed)
    for case in range(300):
        doc = _random_doc(rng).encode()
        arrival, buffer = tf._TitleArrival(), bytearray()
        i = 0
        while i < len(doc):
            step = rng.randint(1, 4)
            buffer += doc[i : i + step]
            i += step
            want = _whole_title_span(buffer) is not None
            assert arrival.complete(buffer) == want, (seed, case, bytes(buffer))
            if want:
                break


@pytest.mark.parametrize(
    "doc, span",
    [
        ("<title>a</title>", (7, 8)),
        ("<title lang=en>a</title>", (15, 16)),
        ("<TITLE>a</TiTlE>", (7, 8)),
        ("<title></title>", (7, 7)),
        ("</title><title>a</title>", (15, 16)),  # a stray closer before any opener
        ("<title>a", None),  # opener, no closer
        ("<title", None),  # opener, tag never ends
        ("<title</title>", None),  # the closer's `>` ends the OPENING tag
        ("", None),
    ],
)
def test_the_linear_scan_on_named_cases(doc: str, span):
    assert _whole_title_span(doc) == span
    assert _whole_title_span(doc.encode()) == span


def test_the_scan_starts_where_it_is_told():
    doc = "<title>one</title><title>two</title>"
    first = _whole_title_span(doc)
    second = _whole_title_span(doc, 1)
    assert doc[first[0] : first[1]] == "one"
    assert doc[second[0] : second[1]] == "two"


# --- 2. cleaning yields one line ------------------------------------------

_CLEAN_FRAGMENTS = [
    "<sup>",
    "</sup>",
    "<i>",
    "</i>",
    "<b class='x'>",
    "<br/>",
    "<mml:mi>",
    "<span",  # unclosed: text, not markup
    "<",
    ">",
    "&amp;",
    "&lt;",
    "&#8211;",
    "&nbsp;",
    "&bogus;",
    " ",
    "\n",
    "\t",
    " ",
    "word",
    "é",
    "5%",
]


@pytest.mark.parametrize("seed", range(4))
def test_a_cleaned_title_is_one_tidy_line(seed: int):
    rng = random.Random(1000 + seed)
    for case in range(500):
        raw = "".join(rng.choice(_CLEAN_FRAGMENTS) for _ in range(rng.randint(0, 12)))
        out = _clean_title(raw)
        assert _is_clean_line(out), (seed, case, raw, out)
        assert len(out) <= len(raw), (seed, case, raw, out)


@pytest.mark.parametrize(
    "markup",
    ["<sup>", "</sup>", "<i>", "</I>", "<b class='x'>", "<br/>", "<mml:mi>", "<SCP>", "<p>"],
)
def test_whitelisted_markup_alone_cleans_to_nothing(markup: str):
    assert _clean_title(markup * 3) == ""
    # Positive control: text around it survives.
    assert _clean_title(f"a{markup}b") == "ab"


@pytest.mark.parametrize("text", ["a < b", "x<y", "Cost < 5%", "<a href=x>link</a>", "<div>"])
def test_markup_outside_the_whitelist_is_text(text: str):
    assert _clean_title(text) == text


# --- 3. fetch_title is total ------------------------------------------------

_BODY_FRAGMENTS = [
    b"<html>",
    b"<head>",
    b"<title>",
    b"</title>",
    b"<TITLE lang=x>",
    b"A Title",
    b"&amp;",
    b"&lt;i&gt;",
    b"<i>",
    b"</i>",
    b"<!-- <title>decoy</title> -->",
    b"<script>var s='</title>';</script>",
    b'<base href="https://elsewhere.example/">',
    b"\xff\xfe",
    b"\n",
    _PROSE,
]


@pytest.mark.parametrize("seed", range(4))
def test_fetch_title_returns_the_url_or_a_clean_title(seed: int):
    rng = random.Random(2000 + seed)
    for case in range(60):
        body = b"".join(rng.choice(_BODY_FRAGMENTS) for _ in range(rng.randint(0, 10)))
        status = rng.choice([200, 200, 200, 203, 301, 404, 500])
        ctype = rng.choice(["text/html", "text/html; charset=utf-8", "application/xhtml+xml", ""])
        got = _fetch(_serve([body], status=status, ctype=ctype))
        assert got == URL or (got and _is_clean_line(got)), (seed, case, body, got)
        if not 200 <= status < 300 or "html" not in ctype:
            assert got == URL, (seed, case, status, ctype)


_GOOD_PAGE = b"<html><head><title>A Real Page</title></head>" + _PROSE


@pytest.mark.parametrize(
    "status", [100, 199, 200, 201, 204, 206, 299, 300, 301, 304, 399, 404, 599]
)
def test_only_a_success_status_is_read(status: int):
    with httpx.Client(transport=_serve([_GOOD_PAGE], status=status)) as client:
        got = fetch_title(URL, client=client)
    assert got == ("A Real Page" if 200 <= status < 300 else URL)


# --- 4. chunking does not change the answer ---------------------------------

_DOCS = [
    b"<html><head><title>Plain</title></head>" + _PROSE,
    b"<html><head><TITLE>Upper &amp; Entity</TITLE></head>" + _PROSE,
    b"<html><head><script>x='</title>'</script><title>After Script</title></head>" + _PROSE,
    b"<html><head><!-- <title>decoy</title> --><title>Real</title></head>" + _PROSE,
    b"<html><head><title>&lt;sup&gt;: element</title></head>" + _PROSE,
    b"<html><head><title>never closed" + _PROSE,
    b"<html><body>no title at all</body></html>",
]


def _split(body: bytes, rng: random.Random) -> list[bytes]:
    cuts = sorted(rng.sample(range(1, len(body)), k=min(len(body) - 1, rng.randint(1, 12))))
    return [body[a:b] for a, b in zip([0, *cuts], [*cuts, len(body)])]


@pytest.mark.parametrize("doc", _DOCS)
def test_the_title_does_not_depend_on_chunking(doc: bytes):
    whole = _fetch(_serve([doc]))
    rng = random.Random(len(doc))
    for _ in range(20):
        assert _fetch(_serve(_split(doc, rng))) == whole
    assert _fetch(_serve([bytes([b]) for b in doc])) == whole


# --- 5. the address guard ---------------------------------------------------

_UNSAFE = [
    "127.0.0.1",
    "10.1.2.3",
    "172.16.0.1",
    "192.168.1.1",
    "169.254.169.254",
    "0.0.0.0",
    "224.0.0.1",
    "240.0.0.1",
    "::1",
    "fe80::1",
    "fc00::1",
    "::",
    "::ffff:127.0.0.1",
]
_PUBLIC = ["93.184.216.34", "8.8.8.8", "2606:2800:220:1:248:1893:25c8:1946"]


def _guarded(answers: list[str], seen: list[httpx.Request]):
    def resolver(host: str):
        return [ipaddress.ip_address(a) for a in answers]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    return GuardedTransport(httpx.MockTransport(handler), resolve=resolver)


@pytest.mark.parametrize("bad", _UNSAFE)
def test_any_non_public_answer_is_refused_and_a_public_one_admitted(bad: str):
    seen: list[httpx.Request] = []
    for answers in ([bad], [_PUBLIC[0], bad], [bad, _PUBLIC[0]]):
        with httpx.Client(transport=_guarded(answers, seen)) as client:
            with pytest.raises(UnsafeHostError, match="not public"):
                client.get("https://name.test-host/x")
    assert seen == [], "a refused host reached the transport"

    for good in _PUBLIC:
        with httpx.Client(transport=_guarded([good], seen)) as client:
            assert client.get("https://name.test-host/x").status_code == 200
    assert len(seen) == len(_PUBLIC)


@pytest.mark.parametrize("literal", ["127.0.0.1", "[::1]", "2130706433", "0x7f000001"])
def test_a_non_public_literal_is_refused_without_a_lookup(literal: str):
    asked: list[str] = []

    def resolver(host: str):
        asked.append(host)
        return [ipaddress.ip_address(_PUBLIC[0])]

    transport = GuardedTransport(
        httpx.MockTransport(lambda r: httpx.Response(200)), resolve=resolver
    )
    with httpx.Client(transport=transport) as client:
        with pytest.raises(UnsafeHostError):
            client.get(f"http://{literal}/x")
        # Positive control: a public literal goes through, also unresolved.
        assert client.get(f"http://{_PUBLIC[0]}/x").status_code == 200
    assert asked == []


def test_an_empty_answer_is_refused():
    seen: list[httpx.Request] = []
    with httpx.Client(transport=_guarded([], seen)) as client:
        with pytest.raises(UnsafeHostError, match="resolves to nothing"):
            client.get("https://name.test-host/x")
    assert seen == []


def test_the_request_is_addressed_by_name_again_after_the_call():
    """The pin is for the connection only; httpx reads the request afterwards."""
    seen: list[httpx.Request] = []
    transport = _guarded([_PUBLIC[0]], seen)
    request = httpx.Request("GET", "https://name.test-host:8443/x")
    transport.handle_request(request)
    assert request.url == httpx.URL("https://name.test-host:8443/x")
    assert request.headers["Host"] == "name.test-host:8443"


def test_the_inner_transport_defaults_to_a_real_one_and_is_closed():
    closed: list[bool] = []

    class _Inner(httpx.MockTransport):
        def close(self) -> None:
            closed.append(True)

    default = GuardedTransport()
    assert isinstance(default._inner, httpx.HTTPTransport)
    default.close()

    GuardedTransport(_Inner(lambda r: httpx.Response(200))).close()
    assert closed == [True]


# --- 6. identifier resolvers --------------------------------------------------

_MALFORMED_JSON = [
    [],
    "a string",
    None,
    123,
    {"title": None},
    {"title": ""},
    {"title": "   "},
    {"title": []},
    {"title": [None]},
    {"title": [["nested"]]},
    {"title": {"no": "str"}},
    {"result": []},
    {"result": {"12345": []}},
    {"result": {"12345": {"title": 7}}},
    {"full_name": None},
    {"full_name": ""},
]

_IDENTIFIER_URLS = [
    "https://doi.org/10.1371/journal.pcbi.1009935",
    "https://pubmed.ncbi.nlm.nih.gov/12345/",
    "https://www.biorxiv.org/content/10.1101/2025.05.30.656746v1",
    "https://github.com/owner/repo",
]


@pytest.mark.parametrize("url", _IDENTIFIER_URLS)
def test_a_malformed_payload_is_no_title_never_an_exception(url: str):
    for payload in _MALFORMED_JSON:
        transport = httpx.MockTransport(lambda r, p=payload: httpx.Response(200, json=p))
        with httpx.Client(transport=transport) as client:
            assert _identifier_title(client, url) is None, (url, payload)

    for body in (b"not json", b"", b"{"):
        transport = httpx.MockTransport(lambda r, b=body: httpx.Response(200, content=b))
        with httpx.Client(transport=transport) as client:
            assert _identifier_title(client, url) is None, (url, body)


@pytest.mark.parametrize(
    "url, status",
    [(u, s) for u in [*_IDENTIFIER_URLS, "https://arxiv.org/abs/1706.03762"] for s in (404, 503)],
)
def test_an_api_error_status_is_no_title(url: str, status: int):
    transport = httpx.MockTransport(lambda r: httpx.Response(status, json={"title": "x"}))
    unresolved = url if "arxiv.org" in url else None  # arXiv's mirror was asked too
    with httpx.Client(transport=transport) as client:
        assert _identifier_title(client, url) == unresolved


@pytest.mark.parametrize(
    "url",
    [
        "https://arxiv.org/abs/no-new-style-id",
        "https://pubmed.ncbi.nlm.nih.gov/?term=cells",
        "https://www.biorxiv.org/content/early/recent",
        "https://github.com/",
        "https://github.com/only-owner",
    ],
)
def test_an_identifier_host_without_an_identifier_makes_no_request(url: str):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"title": "should not be asked"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert _identifier_title(client, url) is None
    assert seen == []


@pytest.mark.parametrize(
    "url",
    [
        "https://fixturehost.org/10.1101/2025.05.30.656746",
        "https://notgithub.com/owner/repo",
        "https://github.com.evil.example/owner/repo",
        "https:///nohost",
    ],
)
def test_a_host_that_serves_no_identifiers_is_never_sent_to_an_api(url: str):
    seen: list[str] = []
    with httpx.Client(transport=httpx.MockTransport(lambda r: seen.append(1))) as client:
        assert _identifier_title(client, url) is None
    assert seen == []


def test_identifier_hosts_match_case_insensitively():
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"title": "T"}))
    with httpx.Client(transport=transport) as client:
        assert _identifier_title(client, "https://DOI.ORG/10.1/x") == "T"


def test_a_resolver_that_raises_is_contained(monkeypatch):
    def boom(client, url):
        raise RuntimeError("resolver bug")

    monkeypatch.setitem(tf._RESOLVERS, "doi.org", boom)
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        assert _identifier_title(client, "https://doi.org/10.1/x") is None


def test_an_arxiv_feed_with_no_entry_is_no_title():
    feed = '<feed xmlns="http://www.w3.org/2005/Atom"><title>Query</title></feed>'
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=feed))
    with httpx.Client(transport=transport) as client:
        assert _identifier_title(client, "https://arxiv.org/abs/1706.03762") is None


def test_github_token_is_sent_only_when_set(monkeypatch):
    auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"full_name": "o/r", "description": "d"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        assert _identifier_title(client, "https://github.com/o/r.git") == "o/r: d"
        monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
        assert _identifier_title(client, "https://github.com/o/r") == "o/r: d"
    assert auth == [None, "Bearer t0ken"]


# --- fetch_title's remaining routes --------------------------------------------


def test_without_a_client_fetch_title_builds_and_closes_its_own(monkeypatch):
    built: list[httpx.Client] = []

    def fake_builder():
        client = httpx.Client(transport=_serve([b"<html><head><title>Own</title></head>" + _PROSE]))
        built.append(client)
        return client

    monkeypatch.setattr(tf, "build_fetch_client", fake_builder)
    assert fetch_title(URL) == "Own"
    assert len(built) == 1 and built[0].is_closed


def test_a_supplied_client_is_left_open():
    with httpx.Client(transport=_serve([b"<title>T</title>" + _PROSE])) as client:
        assert fetch_title(URL, client=client) == "T"
        assert not client.is_closed


def test_a_document_that_disowns_itself_yields_no_title():
    challenge = (
        b'<html><head><base href="https://www.google.com/recaptcha/challengepage/">'
        b"<title>Checking your browser</title></head>" + _PROSE
    )
    assert _fetch(_serve([challenge])) == URL
    # Positive control: the same page without the foreign base.
    ok = b"<html><head><title>Checking your browser</title></head>" + _PROSE
    assert _fetch(_serve([ok])) == "Checking your browser"


def test_a_whole_document_with_too_little_prose_yields_no_title():
    gate = b"<html><head><title>Sign in</title></head><body><p>Log in.</p></body></html>"
    assert _fetch(_serve([gate])) == URL
    assert _fetch(_serve([gate.replace(b"<p>Log in.</p>", _PROSE)])) == "Sign in"


def test_a_body_with_no_title_is_read_no_further_than_the_cap():
    """An endless stream with no title stops at MAX_BYTES, not at the deadline."""
    pulled = {"bytes": 0}
    chunk = b"<p>" + b"x" * 8189 + b"</p>"

    class _Endless(httpx.SyncByteStream):
        def __iter__(self):
            while True:
                pulled["bytes"] += len(chunk)
                yield chunk

    transport = httpx.MockTransport(
        lambda r: httpx.Response(200, headers={"content-type": "text/html"}, stream=_Endless())
    )
    assert _fetch(transport) == URL
    assert tf.MAX_BYTES <= pulled["bytes"] < tf.MAX_BYTES + len(chunk)


def test_an_undecodable_body_is_read_as_utf8(monkeypatch):
    class _NoMarkup:
        unicode_markup = None

        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(tf, "UnicodeDammit", _NoMarkup)
    page = "<html><head><title>Café</title></head>".encode() + _PROSE
    assert _fetch(_serve([page])) == "Café"


def test_a_parser_failure_falls_back_to_the_raw_scan(monkeypatch):
    def broken(*args, **kwargs):
        raise AssertionError("html.parser gave up")

    monkeypatch.setattr(tf, "BeautifulSoup", broken)
    page = b"<html><head><title>&lt;b&gt; Raw &amp; Ready</title></head>" + _PROSE
    # document_disowns and the gate test parse too; keep them out of the way.
    monkeypatch.setattr(tf, "document_disowns", lambda body, url: "")
    monkeypatch.setattr(tf, "document_is_a_gate", lambda body: False)
    assert _fetch(_serve([page])) == "<b> Raw & Ready"
    assert _fetch(_serve([b"<html><head><title>never closed" + _PROSE])) == URL


def test_an_unexpected_error_is_logged_and_the_url_returned(monkeypatch, caplog):
    def boom(client, url):
        raise RuntimeError("bug in our own code")

    monkeypatch.setattr(tf, "_identifier_title", boom)
    with caplog.at_level("WARNING", logger=tf.__name__):
        assert _fetch(_serve([b"<title>T</title>" + _PROSE])) == URL
    assert "unexpected title fetch error" in caplog.text


def test_a_transport_failure_is_quiet_and_returns_the_url(caplog):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with caplog.at_level("WARNING", logger=tf.__name__):
        assert _fetch(httpx.MockTransport(refuse)) == URL
    assert caplog.text == ""


def test_a_refused_address_through_the_real_builder_returns_the_url():
    """End to end through `build_fetch_client`: the guard's refusal is a failure
    like any other, so the caller gets its URL back, never an exception."""

    def private(host: str):
        return [ipaddress.ip_address("10.0.0.5")]

    def public(host: str):
        return [ipaddress.ip_address(_PUBLIC[0])]

    page = [b"<html><head><title>Reached</title></head>" + _PROSE]
    with build_fetch_client(transport=_serve(page), resolve=private) as client:
        assert fetch_title(URL, client=client) == URL
    with build_fetch_client(transport=_serve(page), resolve=public) as client:
        assert fetch_title(URL, client=client) == "Reached"

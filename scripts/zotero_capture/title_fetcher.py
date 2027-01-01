"""HTTP GET until </title>, parse it, 1s budget. URL-as-fallback on any failure."""

from __future__ import annotations

import html
import ipaddress
import json
import logging
import os
import re
import socket
import time
from collections.abc import Callable, Sequence
from urllib.parse import urlsplit
from defusedxml import ElementTree  # arXiv Atom is remote input

import httpx
from bs4 import BeautifulSoup, UnicodeDammit

from . import USER_AGENT
from .github_visibility import repo_slug
from .url_processing import (
    DOI_HOSTS,
    IPAddress,
    document_disowns,
    document_is_a_gate,
    is_unsafe_address,
    parse_ip_literal,
    visible_text_chars,
)

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 1.0
# Raised from 32 KiB after experian.com was measured putting <title> at byte
# 167,895, behind a long inline script. The read stops as soon as </title>
# arrives, so an ordinary page still reads about a kilobyte; only a page that
# buries its head pays for the larger ceiling.
MAX_BYTES = 256 * 1024

# The largest access gate measured is 51 KB (a Hugging Face login wall). Past
# this point a document cannot be one of them, so the read stops: the extra
# bytes cannot change the verdict, and before this the loop stopped at the
# closing </title> and never paid for them at all.
GATE_SCAN_BYTES = 64 * 1024


class UnsafeHostError(Exception):
    """Raised instead of connecting to an address a fetch must never reach."""


def _resolve(host: str) -> Sequence[IPAddress]:
    """Every address a connection to `host` (an A-label) could actually land on.

    Passed to getaddrinfo as BYTES. Given a str, Python first encodes it with its
    own "idna" codec, which is IDNA 2003: it maps the deviation characters (`ß`,
    `ς`, ZWJ, ZWNJ) onto other letters, so `faß.de` would be looked up as
    `fass.de`, a different registration, and it raises UnicodeError (not
    OSError) on a label over 63 characters, which escaped the guard untyped.
    """
    return [
        ipaddress.ip_address(info[4][0]) for info in socket.getaddrinfo(host.encode("ascii"), None)
    ]


def _a_label(url: httpx.URL) -> str:
    """The URL's host exactly as it goes on the wire: httpx's IDNA 2008 A-label.

    `url.host` is the Unicode form, for display. Anything that resolves or
    verifies the name must use this one, or it can name a different host than
    the Host header does.
    """
    return url.raw_host.decode("ascii")


def _pin_to_address(request: httpx.Request, ip: IPAddress) -> httpx.Request:
    """Send this request to `ip`, still addressed to the host it named.

    Three things have to stay true at once. httpcore connects to the URL's host,
    so that becomes the literal. Virtual hosts need the original name, so the
    Host header keeps it. And TLS must be negotiated and the certificate checked
    against the name, not the address, so it also goes in the sni_hostname
    extension — httpcore uses `sni_hostname or origin.host` as server_hostname.
    The SNI name is the A-label: `ssl` IDNA-2003-encodes a str hostname, which
    would verify `faß.de`'s connection against `fass.de`'s certificate.
    """
    hostname = _a_label(request.url)
    authority = request.headers.get("Host") or request.url.netloc.decode("ascii")
    request.url = request.url.copy_with(host=str(ip))
    request.headers["Host"] = authority
    request.extensions = {**request.extensions, "sni_hostname": hostname}
    return request


class GuardedTransport(httpx.BaseTransport):
    """Refuses any request whose host resolves to a non-public address.

    This lives at the transport rather than at the call sites because httpx
    re-enters the transport once per redirect hop. Checking the URL we were
    handed would miss the only case that matters: a public, innocuous-looking
    URL that 302s to 169.254.169.254 or a host on the loopback interface.

    The connection is then pinned to the address that was checked. Validating a
    name and passing the NAME onward is not a boundary at all: the inner
    transport resolves it again, and whoever controls that name's DNS can answer
    the two queries differently — public for the check, private for the connect.
    Alternating answers make that deterministic, not a race.
    """

    def __init__(
        self,
        inner: httpx.BaseTransport | None = None,
        *,
        resolve: Callable[[str], Sequence[IPAddress]] = _resolve,
    ) -> None:
        self._inner = inner if inner is not None else httpx.HTTPTransport()
        self._resolve = resolve

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = _a_label(request.url)
        literal = parse_ip_literal(host)
        candidates: Sequence[IPAddress]
        if literal is not None:
            candidates = [literal]
        else:
            try:
                candidates = self._resolve(host)
            except OSError as e:
                # A name that will not resolve cannot be a source, and treating
                # the failure as "allow" would make the guard fail open.
                raise UnsafeHostError(f"{host} does not resolve: {e}") from e
        if not candidates:
            raise UnsafeHostError(f"{host} resolves to nothing")
        for ip in candidates:
            if is_unsafe_address(ip):
                raise UnsafeHostError(f"{host} resolves to {ip}, which is not public")
        if literal is not None:
            return self._inner.handle_request(request)
        original_url = request.url
        _pin_to_address(request, candidates[0])
        try:
            return self._inner.handle_request(request)
        finally:
            # httpx resolves a relative Location against this request's URL and
            # copies its Host header onward. Left pinned, the next hop would be
            # addressed to a bare IP and miss a virtual-hosted site entirely.
            # Restoring the name also means each hop gets its own fresh lookup
            # and its own check, which is the property the guard exists for.
            request.url = original_url
            request.headers["Host"] = original_url.netloc.decode("ascii")

    def close(self) -> None:
        self._inner.close()


def build_fetch_client(
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    transport: httpx.BaseTransport | None = None,
    resolve: Callable[[str], Sequence[IPAddress]] = _resolve,
) -> httpx.Client:
    """The only outbound client this package makes: redirects on, addresses
    guarded, and identified.

    The User-Agent is set HERE, as a client default, rather than passed by each
    call site. Wikimedia rejects a UA carrying no way to contact the operator
    (verified 2026-08-21, and again 2026-08-31: "zotero-provenance" alone gets
    403 from en.wikipedia.org while the shared string gets 200), so getting it
    wrong is not cosmetic -- it is 53 rows in the live index recorded as
    `blocked` when the page was served happily to anyone who asked politely.

    Every call site used to pass the header itself, against a module-level
    constant, and there were two such constants: this module derived its from
    the package, and `snapshot.py` -- written six days after the consolidation
    that was supposed to end exactly this -- declared its own bare
    "zotero-provenance". A header every caller must remember is a rule kept in
    N places, and this codebase has now had four of those drift apart. A client
    default is kept in one place because httpx merges it into every request,
    and a caller cannot forget what it never had to write.

    `transport` exists so a test can exercise THIS builder against a mock rather
    than hand-rolling its own `httpx.Client`. That is not a convenience: a test
    that builds its own client is testing a client production never uses, and
    would have gone on passing while the real one lost its identity. It is
    wrapped in `GuardedTransport` like any other, so the address guard is
    exercised too rather than bypassed.

    `resolve` is the guard's DNS seam, passed through for the same reason. The
    guard resolves the host BEFORE the request reaches `transport`, with the
    real `socket.getaddrinfo`; a test that injects a mock transport but not a
    resolver still performs a live DNS lookup, and with no network the guard
    refuses the host before any request is made -- which is how the User-Agent
    test, "mocked" since 2026-08-21, turned out to need the internet.
    """
    return httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        transport=GuardedTransport(transport, resolve=resolve),
        headers={"User-Agent": USER_AGENT},
    )


# "A whole title has arrived" -- an opening <title ...> followed by a closing
# </title> -- decided in linear time. It was one regex, `<title[^>]*>.*?</title>`,
# searched over the whole buffer after every chunk: with no closing tag, every
# `<title` in the buffer starts a scan to its end, so 64 KiB of `<title>` took
# 2 s per search, a 433-byte gzip body inflating to one 256 KiB chunk took
# 29.9 s, and the deadline is only read between chunks. Only the FIRST opener
# needs examining: its tag ends at the first `>` after it, and any later
# opener's tag ends no earlier, so if no closer follows the first opener's tag,
# none follows any later one's. Same verdict and same span as that regex, one
# pass each.
_TITLE_OPEN_RE = re.compile(r"<title", re.IGNORECASE)
_TITLE_OPEN_BYTES_RE = re.compile(rb"<title", re.IGNORECASE)
_TAG_REST_RE = re.compile(r"[^>]*>")
_TAG_REST_BYTES_RE = re.compile(rb"[^>]*>")
_TITLE_CLOSE_RE = re.compile(r"</title>", re.IGNORECASE)
_TITLE_CLOSE_BYTES_RE = re.compile(rb"</title>", re.IGNORECASE)


def _whole_title_span(text: str | bytes | bytearray, pos: int = 0) -> tuple[int, int] | None:
    """(start, end) of the inner source of the first whole <title> element at
    or after `pos`, or None if no opening tag is followed by a closing one."""
    if isinstance(text, str):
        opener, rest, closer = _TITLE_OPEN_RE, _TAG_REST_RE, _TITLE_CLOSE_RE
    else:
        opener, rest, closer = _TITLE_OPEN_BYTES_RE, _TAG_REST_BYTES_RE, _TITLE_CLOSE_BYTES_RE
    start = opener.search(text, pos)
    if start is None:
        return None
    tag = rest.match(text, start.end())
    if tag is None:
        return None
    end = closer.search(text, tag.end())
    if end is None:
        return None
    return tag.end(), end.start()


class _TitleArrival:
    """`_whole_title_span(buffer) is not None`, kept up to date as the buffer grows.

    The read loop asks after every chunk. Asking `_whole_title_span` afresh
    rescans from byte 0 each time, which is quadratic in the chunk count: 256 KiB
    in 64-byte chunks cost 0.15 s against 2.8 ms for 32 KiB. This keeps where each
    of the three scans got to and resumes there, backing up only far enough to
    catch an opener or closer split across chunks. Same verdict, linear total.
    """

    _OPEN_LEN = len(b"<title")
    _CLOSE_LEN = len(b"</title>")

    def __init__(self) -> None:
        self._content_at: int | None = None  # just past the opener's `>`
        self._opener_end: int | None = None  # just past `<title`
        self._resume = 0

    def complete(self, buffer: bytes | bytearray) -> bool:
        if self._opener_end is None:
            m = _TITLE_OPEN_BYTES_RE.search(buffer, self._resume)
            if m is None:
                self._resume = max(0, len(buffer) - (self._OPEN_LEN - 1))
                return False
            self._opener_end = self._resume = m.end()
        if self._content_at is None:
            gt = buffer.find(b">", self._resume)
            if gt < 0:
                self._resume = len(buffer)
                return False
            self._content_at = self._resume = gt + 1
        if _TITLE_CLOSE_BYTES_RE.search(buffer, self._resume) is None:
            self._resume = max(self._content_at, len(buffer) - (self._CLOSE_LEN - 1))
            return False
        return True


def _source_offset(text: str, line: int, column: int) -> int:
    """html.parser's (line, column) position as an index into `text`.

    Lines are counted on "\n" alone, exactly as `HTMLParser.updatepos` counts them.
    """
    offset = 0
    for _ in range(line - 1):
        offset = text.index("\n", offset) + 1
    return offset + column


def _is_document_title(tag) -> bool:
    """HTML's document title: a `<title>` in the HTML namespace.

    `html.parser` has no namespaces, so an `<svg><title>` -- the accessible
    label of one graphic, often a menu icon -- is a `title` tag like any other.
    Inside `<svg>` or `<math>` it names that element, not the page.
    """
    return tag.name == "title" and tag.find_parent(("svg", "math")) is None


def _title_source(body: bytes, url: str, charset: str | None = None) -> str | None:
    """The source inside the document's <title> element, entity references and
    literal tags as written; None when it has no title or the title never closes.

    Not BeautifulSoup's text of the element. That text is already decoded, and
    `fetch_title` cleans every title once (strips inline markup, unescapes), so a
    scraped title was decoded twice: MDN's "&lt;sup&gt;: The Superscript element"
    lost its subject and "AT&amp;amp;T" became "AT&T". From the source, the one
    cleaning pass sees a literal tag as a tag and an escaped one as text, exactly
    as it does for a resolver's typeset title.

    bs4 still chooses WHICH element, because it skips comments and scripts and a
    scan of raw text cannot. That element must close in the source, or it is a
    fragment: the read loop's whole-title test can be satisfied by a commented
    out <title> while the real one is cut off by the deadline or the byte cap,
    and bs4 hands back an unclosed <title> as though it were whole.

    `charset` is the one the HTTP Content-Type header declared. It is tried
    before any guess: a server sends it so that a page with no `<meta charset>`
    need not be guessed at, and a guess reads KOI8-R or Shift_JIS as Latin
    mojibake. A name no codec knows is skipped and the guess goes on as before.
    """
    # Decoded here, as bs4 would decode the bytes itself, so that the positions
    # it reports index into a string this function holds.
    markup = UnicodeDammit(
        body, known_definite_encodings=[charset] if charset else [], is_html=True
    ).unicode_markup
    if markup is None:
        markup = body.decode("utf-8", errors="replace")
    try:
        tag = BeautifulSoup(markup, "html.parser").find(_is_document_title)
    except Exception as e:  # html.parser raises on some malformed markup
        logger.debug("bs4 parse failed for %s: %s", url, e)
        span = _whole_title_span(markup)
    else:
        if tag is None or tag.sourceline is None or tag.sourcepos is None:
            return None
        start = _source_offset(markup, tag.sourceline, tag.sourcepos)
        span = _whole_title_span(markup, start)
    if span is None:
        return None
    return markup[span[0] : span[1]]


# Some hosts serve identifiers, not web pages: a DOI, an arXiv id, a PMID, a repo
# path. Each has an authoritative metadata API, and the HTML behind it is slower
# and frequently bot-walled — pubmed and arxiv 403 a plain fetch outright. Ask the
# API instead of scraping whatever the identifier happens to land on.
_CSL_ACCEPT = "application/vnd.citationstyles.csl+json"


# Publisher metadata is typeset, not plain text: CSL JSON titles arrive carrying
# inline markup and the newlines of the source XML (observed live on
# 10.1101/2024.01.15.575765 -> "Combining RAS\n <sup>G12C</sup>\n (ON)").
# Only these tags are stripped, never a bare "<": a title may legitimately read
# "Cost < 5% of baseline", and eating that would corrupt real metadata.
# The attributes are `[^<>]*`, not `[^>]*`: a tag cannot contain `<`, and with
# `[^>]*` every unclosed `<sup` scanned to the end of the title, which made a
# title of them quadratic to clean (240 KB: 5 s, after the read deadline).
_MARKUP_RE = re.compile(
    r"</?(?:sup|sub|i|b|em|strong|span|scp|sc|inf|u|tt|small|br|p|mml:[a-z]+)\b[^<>]*>",
    re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")
# A surrogate code point is not a character and has no UTF-8 encoding. JSON can
# still spell one (`"\ud83d"`, half of a truncated emoji), and json.loads hands
# it back as-is; the Zotero POST then cannot be encoded at all. U+FFFD is what
# html.unescape and every decoder here already put in place of one.
_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _clean_title(title: str) -> str:
    """Flatten a typeset title into the single line a Zotero item should hold."""
    text = _MARKUP_RE.sub("", title)
    text = html.unescape(text)
    text = _SURROGATE_RE.sub("\ufffd", text)
    return _WS_RE.sub(" ", text).strip()


def _get_capped(client: httpx.Client, url: str, **kwargs) -> bytes | None:
    """GET an identifier API's answer, read no further than a page would be.

    None for an error status. ValueError for an answer larger than MAX_BYTES: a
    truncated JSON or Atom document cannot be parsed, so there is nothing to
    keep, and stopping the read is the point -- `client.get` buffered all of it.
    The two differ because a refusal is worth asking elsewhere about.
    """
    with client.stream("GET", url, **kwargs) as resp:
        if resp.status_code >= 400:
            return None
        body = bytearray()
        for chunk in resp.iter_bytes():
            body += chunk
            if len(body) > MAX_BYTES:
                raise ValueError(f"identifier API answer for {url} exceeds {MAX_BYTES} bytes")
    return bytes(body)


def _doi_title(client: httpx.Client, url: str) -> str | None:
    """Ask the DOI resolver for citation metadata. None if it can't be had."""
    try:
        body = _get_capped(
            client,
            url,
            headers={"Accept": _CSL_ACCEPT},
            follow_redirects=True,
        )
        if body is None:
            return None
        title = json.loads(body).get("title")
    except Exception as e:  # malformed JSON, transport failure, timeout
        logger.debug("DOI content negotiation failed for %s: %s", url, e)
        return None
    # CSL allows a list of title forms; the first is the primary one.
    if isinstance(title, list):
        title = title[0] if title else None
    if isinstance(title, str) and title.strip():
        return title.strip()
    return None


# Both shapes arXiv has minted: YYMM.NNNNN since 2007, and before that
# archive[.SUBJECT-CLASS]/YYMMNNN (hep-th/9711200, math.GT/0309136). The export
# API takes either in id_list.
_ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5}|[a-z]+(?:-[a-z]+)*(?:\.[A-Z]{2})?/\d{7})")


def _arxiv_title(client: httpx.Client, url: str) -> str | None:
    """Resolve an arXiv id through the export API, or its abstract page if that fails.

    The API answers 429 under load and can take longer than the client's timeout.
    A PDF link has no page to scrape after that, so the paper kept its URL as title.
    """
    m = _ARXIV_ID_RE.search(urlsplit(url).path)
    if not m:
        return None
    try:
        body = _get_capped(
            client,
            "http://export.arxiv.org/api/query",
            params={"id_list": m.group(1)},
            follow_redirects=True,
        )
    except httpx.TransportError as e:
        logger.debug("arXiv API gave no answer for %s: %s", url, e)
        body = None
    if body is None:
        # Instead of the page scrape, not ahead of it: the URL itself ends the
        # lookup as unresolved, so a dead arXiv still costs two requests, not three.
        return _arxiv_abstract_title(client, m.group(1)) or url
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    # Scope to <entry>: the feed carries its own <title> that is not the paper's.
    entry = ElementTree.fromstring(body).find("atom:entry/atom:title", ns)
    return entry.text.strip() if entry is not None and entry.text else None


def _pubmed_title(client: httpx.Client, url: str) -> str | None:
    """Resolve a PMID through E-utilities."""
    m = re.search(r"/(\d+)", urlsplit(url).path)
    if not m:
        return None
    pmid = m.group(1)
    body = _get_capped(
        client,
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi",
        params={"db": "pubmed", "id": pmid, "retmode": "json"},
        follow_redirects=True,
    )
    if body is None:
        return None
    title = json.loads(body).get("result", {}).get(pmid, {}).get("title")
    return title.strip() if isinstance(title, str) and title.strip() else None


# A preprint DOI is 10.1101/ plus either a dated identifier (2025.05.30.656746)
# or an older bare serial. What follows in the URL is the *version* — v1, v2.full,
# v1.full.pdf, v1.supplementary-material — and is not part of the DOI. Matching it
# greedily produced DOIs like 10.1101/2025.05.30.656746v1, which doi.org 404s,
# correctly. Anchoring the shape here is what keeps the version out.
# The registrant prefix is data, not a constant: bioRxiv minted 10.64898 for 2026
# papers alongside the long-standing 10.1101, so hardcoding one silently skips
# the other. Match any prefix and anchor on the suffix shape instead — a dated
# identifier (2026.02.05.703842) or an older bare serial (269415).
_PREPRINT_DOI_RE = re.compile(r"(10\.\d{4,9}/(?:\d{4}\.\d{2}\.\d{2}\.\d+|\d+))")


def _preprint_title(client: httpx.Client, url: str) -> str | None:
    """bioRxiv/medRxiv carry their DOI in the URL path; resolve that.

    Verified live 2026-08-21: the bare DOI returns 200 from doi.org content
    negotiation for papers whose versioned form 404s. bioRxiv's own
    api.biorxiv.org/details endpoint answers 200 with an empty body, so it is
    not a usable alternative.
    """
    m = _PREPRINT_DOI_RE.search(urlsplit(url).path)
    if not m:
        return None
    return _doi_title(client, f"https://doi.org/{m.group(1)}")


def _arxiv_abstract_title(client: httpx.Client, arxiv_id: str) -> str | None:
    """The title an abstract page states in its citation metadata.

    Asked of export.arxiv.org, the mirror arXiv keeps for programs. Not the page's
    `<title>`, which puts the id in front.
    """
    try:
        body = _get_capped(client, f"https://export.arxiv.org/abs/{arxiv_id}")
    except httpx.TransportError as e:
        logger.debug("arXiv mirror gave no answer for %s: %s", arxiv_id, e)
        return None
    if body is None:
        return None
    meta = BeautifulSoup(body, "html.parser").find("meta", attrs={"name": "citation_title"})
    title = meta.get("content") if meta is not None else None
    return title.strip() if isinstance(title, str) else None


def _github_title(client: httpx.Client, url: str) -> str | None:
    """Resolve a repo through the GitHub API.

    Roughly half of captured GitHub URLs are dead or private repos that 404 here;
    those correctly stay unresolved rather than getting an invented title.
    `GITHUB_TOKEN` lifts the anonymous 60/hour rate limit when one is available.

    Only a repository ROOT is a repository: `repo_slug` is the one place that
    decides that, and it refuses deep links (an issue is not its repo), names
    GitHub cannot hold, and the `.`/`..` segments httpx would collapse out of
    `/repos/`, which sent the token to whatever endpoint the cited URL named.
    The token is stripped as `github_visibility.read_token` strips it: blank is
    no token, not `Bearer   `.
    """
    slug = repo_slug(url)
    if slug is None:
        return None
    owner, repo = slug
    headers = {"Accept": "application/vnd.github+json"}
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = _get_capped(
        client,
        f"https://api.github.com/repos/{owner}/{repo}",
        headers=headers,
        follow_redirects=True,
    )
    if body is None:
        return None
    data = json.loads(body)
    name, desc = data.get("full_name"), data.get("description")
    # The payload is remote input: a resolver returns a str or None, never
    # whatever type the JSON happened to hold.
    if not isinstance(name, str) or not name.strip():
        return None
    return f"{name}: {desc}" if isinstance(desc, str) and desc else name


_RESOLVERS: dict[str, Callable[[httpx.Client, str], str | None]] = {
    **{host: _doi_title for host in DOI_HOSTS},
    "arxiv.org": _arxiv_title,
    "www.arxiv.org": _arxiv_title,
    "pubmed.ncbi.nlm.nih.gov": _pubmed_title,
    "biorxiv.org": _preprint_title,
    "www.biorxiv.org": _preprint_title,
    "medrxiv.org": _preprint_title,
    "www.medrxiv.org": _preprint_title,
    "github.com": _github_title,
    "www.github.com": _github_title,
}


def _identifier_title(client: httpx.Client, url: str) -> str | None:
    """Resolve via an identifier API when the host serves identifiers, else None.

    The URL itself means unresolved with nothing left to ask: the page is not scraped.
    """
    resolver = _RESOLVERS.get((urlsplit(url).hostname or "").lower())
    if resolver is None:
        return None
    try:
        return resolver(client, url)
    except Exception as e:  # malformed payload, transport failure, timeout
        logger.debug("identifier resolution failed for %s: %s", url, e)
        return None


def fetch_title(url: str, *, client: httpx.Client | None = None) -> str:
    """Fetch <title> with 1s wall-clock budget. Return URL on any failure.

    Whatever route produced the title, it is normalised once here rather than in
    each resolver, so a new resolver cannot forget to do it. The URL sentinel is
    returned untouched — callers detect failure by comparing against the URL.

    Designed for the Stop hook (T8) — URL-as-fallback is the contract;
    callers distinguish "got real title" from "got URL back" by string equality.

    For batch use (≥2 URLs per Stop turn), pass a shared `httpx.Client`
    to amortize TCP/TLS handshake — caller owns lifecycle.
    """
    title = _fetch_title_raw(url, client=client)
    if title == url:
        return url
    return _clean_title(title) or url


def _fetch_title_raw(url: str, *, client: httpx.Client | None = None) -> str:
    owns_client = client is None
    try:
        if client is None:
            client = build_fetch_client()
        deadline = time.monotonic() + DEFAULT_TIMEOUT_S
        identifier_title = _identifier_title(client, url)
        if identifier_title:
            return identifier_title
        # Identifier resolution is an optimisation, not a new point of failure:
        # fall through and scrape the page as before.
        with client.stream("GET", url) as resp:
            answered_by = str(resp.url)
            # Only a success is the page. A redirect reaches here only when it
            # was not followed (no Location, or a 300 offering a choice), and its
            # body is the server's notice, whose <title> -- "Object moved",
            # "300 Multiple Choices" -- names no cited work.
            if not resp.is_success:
                return url
            ctype = resp.headers.get("content-type", "")
            if "html" not in ctype.lower():
                return url
            buffer = bytearray()
            arrival = _TitleArrival()
            complete = False
            whole_document = False
            for chunk in resp.iter_bytes():
                buffer += chunk
                # A title counts only once its CLOSING tag has arrived. Anything
                # short of that is a fragment, and BeautifulSoup will hand back
                # an unclosed <title> as though it were the real thing — so
                # "Real Tit" got stored as resolved metadata, which is worse
                # than storing the URL: it clears title:unresolved, and nothing
                # revisits the item afterwards.
                #
                # Matching the whole element rather than the closing bytes also
                # settles two smaller bugs: the search is case-insensitive, so
                # </TITLE> stops the read, and a stray "</title>" inside a script
                # cannot stop it early, because there is no opening tag in front
                # of it to complete the pattern.
                if not complete and arrival.complete(buffer):
                    complete = True
                # Reading does not stop at the title any more. Whether these
                # bytes are the resource at all is decided from how much prose
                # the document carries, and that is in the body -- but only a
                # document read WHOLE may be judged, so the loop must be able
                # to tell "the stream ended" from "we stopped".
                if complete and len(buffer) >= GATE_SCAN_BYTES:
                    break
                if len(buffer) >= MAX_BYTES:
                    break
                # A blown deadline stops the read rather than discarding what
                # arrived — but what arrived is only used if the title in it is
                # whole, which the flag above decides.
                if time.monotonic() > deadline:
                    break
            else:
                # for/else: no `break` fired, so the response ended on its own
                # and what is in the buffer is the entire document.
                whole_document = True
            if not complete:
                return url
            body = bytes(buffer[:MAX_BYTES])
            # A 200 is not proof these bytes are the resource. A bot challenge
            # serves one, and its <title> is not a weak title -- it is a false
            # statement about the cited source, in the field a reader trusts
            # most. 54 items in the live library read "Checking your browser -
            # reCAPTCHA", dated 2026-05-28 to 2026-09-02.
            #
            # The URL sentinel is this function's existing contract for "could
            # not get a title", and it is the honest answer: it says we failed,
            # and it leaves `title:unresolved` set so something revisits the
            # item. A confidently wrong title clears that flag forever.
            disowned = document_disowns(body, answered_by)
            if disowned:
                logger.info(
                    "%s answered with a document declaring %s; no title taken",
                    url,
                    disowned,
                )
                return url
            # The same question one step further: a wall that declares nothing
            # is still not the resource. Only a document read WHOLE may be
            # judged -- a slow article cut off at the budget has little prose
            # SO FAR and would be condemned for being slow.
            if whole_document and document_is_a_gate(body):
                logger.info(
                    "%s answered with %d characters of prose; too little to be the "
                    "resource, so no title taken",
                    url,
                    visible_text_chars(body),
                )
                return url
        return _title_source(body, url, resp.charset_encoding) or url
    except (httpx.HTTPError, OSError) as e:
        logger.debug("title fetch failed for %s: %s", url, e)
        return url
    except Exception as e:
        logger.warning("unexpected title fetch error for %s: %s", url, e)
        return url
    finally:
        if owns_client and client is not None:
            client.close()

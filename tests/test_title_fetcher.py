"""title_fetcher tests — bs4-based <title> extraction with 1s timeout."""

from __future__ import annotations

import gzip
import ipaddress
from pathlib import Path

import httpx
import pytest

from zotero_capture import title_fetcher
from zotero_capture.title_fetcher import MAX_BYTES, build_fetch_client, fetch_title


# A document with a <title> and no body at all is not a page any host serves;
# it is a convenience of these fixtures, which exist to exercise TITLE PARSING
# (chunk splits, case, a closing tag inside a script) and never cared what came
# after the head. Since 0.54.0 a COMPLETE document carrying almost no prose is
# refused as an access gate, so a bare fixture now asserts, accidentally, that a
# content-free document yields a title -- the exact behaviour that release
# removes. The prose below makes each fixture a plausible page again; every
# assertion about the extracted title is unchanged.
_PROSE = b"<body><p>" + b"A sentence of ordinary page content. " * 30 + b"</p></body>"


def test_fetch_title_extracts_title_tag():
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html><head><title>Hello World</title></head>" + _PROSE + b"</html>",
        )
    )
    with httpx.Client(transport=transport) as client:
        assert fetch_title("https://fixturehost.org/foo", client=client) == "Hello World"


def test_fetch_title_falls_back_to_url_on_no_title():
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html><body>nothing</body></html>",
        )
    )
    with httpx.Client(transport=transport) as client:
        assert (
            fetch_title("https://fixturehost.org/foo", client=client)
            == "https://fixturehost.org/foo"
        )


def test_fetch_title_falls_back_to_url_on_timeout():
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("simulated timeout", request=req)

    transport = httpx.MockTransport(boom)
    with httpx.Client(transport=transport) as client:
        assert (
            fetch_title("https://fixturehost.org/foo", client=client)
            == "https://fixturehost.org/foo"
        )


def test_fetch_title_falls_back_on_non_html():
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            headers={"content-type": "application/pdf"},
            content=b"%PDF-1.4...",
        )
    )
    with httpx.Client(transport=transport) as client:
        assert (
            fetch_title("https://fixturehost.org/foo.pdf", client=client)
            == "https://fixturehost.org/foo.pdf"
        )


@pytest.mark.live
def test_fetch_title_real_well_known_url(live_client):
    """Real-execution check at the HTTP-fetch boundary (per global rule).

    Deliberately uses example.com even though capture excludes it: this probes
    fetch_title, which never consults is_excluded, and the page is the one URL
    on the web whose title is guaranteed stable by standard.

    Takes the shared generous client for the same reason the identifier tests
    do: on the hook's 1s budget this fails whenever the network is busy, which
    tests the budget rather than the scrape. The budget has its own mocked test.
    """
    title = fetch_title("https://example.com/", client=live_client)
    assert title == "Example Domain"


def test_fetch_title_handles_nested_tags_in_title():
    """Common case: news sites with inline branding. Was bug C2 (silent URL fallback)."""
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html><head><title>foo <span>bar</span></title></head>" + _PROSE + b"</html>",
        )
    )
    with httpx.Client(transport=transport) as client:
        assert fetch_title("https://fixturehost.org/", client=client) == "foo bar"


def test_fetch_title_truncates_large_body():
    """A <title> past the read cap falls back to the URL. The cap is still a cap.

    Written against MAX_BYTES rather than a literal, because it was written
    against a literal 32 KiB and silently became a test of the old cap when the
    ceiling was raised to 256 KiB for experian.com.
    """
    padding = b"<p>x</p>" * ((MAX_BYTES // 8) + 2000)
    body = b"<html><body>" + padding + b"<title>NeverSeen</title></body></html>"
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=body,
        )
    )
    with httpx.Client(transport=transport) as client:
        assert fetch_title("https://fixturehost.org/", client=client) == "https://fixturehost.org/"


def test_fetch_title_returns_url_on_4xx():
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            404, headers={"content-type": "text/html"}, content=b"<title>nope</title>"
        )
    )
    with httpx.Client(transport=transport) as client:
        assert (
            fetch_title("https://fixturehost.org/missing", client=client)
            == "https://fixturehost.org/missing"
        )


DOI_URL = "https://doi.org/10.1371/journal.pcbi.1009935"
CSL_ACCEPT = "application/vnd.citationstyles.csl+json"


def test_doi_is_resolved_by_content_negotiation_not_by_scraping():
    """A DOI is an identifier with a metadata API, not a web page."""
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("accept", ""))
        if CSL_ACCEPT in req.headers.get("accept", ""):
            return httpx.Response(200, json={"title": "Consistent standards"})
        return httpx.Response(
            200,
            content=b"<html><title>Publisher Landing Page</title>" + _PROSE + b"</html>",
            headers={"content-type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert fetch_title(DOI_URL, client=client) == "Consistent standards"
    assert any(CSL_ACCEPT in a for a in seen), "should have negotiated for CSL JSON"


def test_doi_csl_title_given_as_a_list_is_flattened():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"title": ["First Form", "Alt Form"]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert fetch_title(DOI_URL, client=client) == "First Form"


def test_doi_falls_back_to_html_when_negotiation_fails():
    """Content negotiation is an optimisation, not a new single point of failure."""

    def handler(req: httpx.Request) -> httpx.Response:
        if CSL_ACCEPT in req.headers.get("accept", ""):
            return httpx.Response(503)
        return httpx.Response(
            200,
            content=b"<html><title>Publisher Landing Page</title>" + _PROSE + b"</html>",
            headers={"content-type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert fetch_title(DOI_URL, client=client) == "Publisher Landing Page"


def test_non_doi_url_is_not_content_negotiated():
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("accept", ""))
        return httpx.Response(
            200,
            content=b"<html><title>Ordinary Page</title>" + _PROSE + b"</html>",
            headers={"content-type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert fetch_title("https://fixturehost.org/page", client=client) == "Ordinary Page"
    assert not any(CSL_ACCEPT in a for a in seen), "only DOIs should negotiate"


@pytest.fixture
def live_client():
    """Live identifier tests verify the API integration, not the hook's 1s budget.

    Sharing a generous client keeps a slow-but-working API from failing the suite;
    the 1s budget itself is covered by the mocked tests above.
    """
    with httpx.Client(timeout=8.0, follow_redirects=True) as c:
        yield c


@pytest.mark.live
def test_live_real_doi_resolves_to_its_article_title(live_client):
    """Real-execution check: the plugin's own User-Agent against the real DOI resolver."""
    title = fetch_title("https://doi.org/10.1371/journal.pcbi.1009935", client=live_client)
    assert "functional enrichment analysis" in title.lower(), title


ARXIV_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>ArXiv Query Feed</title>
  <entry><title>Attention Is All You Need</title></entry>
</feed>"""


def _json_client(payload, *, status=200):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_arxiv_is_resolved_by_its_api_not_by_scraping():
    def handler(req: httpx.Request) -> httpx.Response:
        if "export.arxiv.org" in str(req.url):
            return httpx.Response(200, text=ARXIV_ATOM)
        return httpx.Response(200, html="<html><title>arXiv landing</title></html>")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        got = fetch_title("https://arxiv.org/abs/1706.03762", client=client)
    assert got == "Attention Is All You Need"


def test_arxiv_feed_level_title_is_not_mistaken_for_the_paper():
    """The Atom feed has its own <title>; only the <entry> title is the paper."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=ARXIV_ATOM)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        got = fetch_title("https://arxiv.org/abs/1706.03762", client=client)
    assert got != "ArXiv Query Feed"


def test_pubmed_is_resolved_by_esummary():
    payload = {"result": {"12345": {"title": "A whole-cell computational model"}}}
    with _json_client(payload) as client:
        got = fetch_title("https://pubmed.ncbi.nlm.nih.gov/12345/", client=client)
    assert got == "A whole-cell computational model"


def test_biorxiv_resolves_through_the_doi_embedded_in_its_path():
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, json={"title": "Bamboos flower after the return"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        got = fetch_title(
            "https://www.biorxiv.org/content/10.1101/2025.05.30.656746v1", client=client
        )
    assert got == "Bamboos flower after the return"
    # Exact, not a substring: the substring form passed happily while the DOI
    # still carried a "v1" suffix, which is how the defect below survived.
    assert seen == ["https://doi.org/10.1101/2025.05.30.656746"]


@pytest.mark.parametrize(
    "url",
    [
        "https://www.biorxiv.org/content/10.1101/2025.05.30.656746v1",
        "https://www.biorxiv.org/content/10.1101/2025.05.30.656746v2",
        "https://www.biorxiv.org/content/10.1101/2025.05.30.656746v1.full",
        "https://www.biorxiv.org/content/10.1101/2025.05.30.656746v1.full.pdf",
        "https://www.biorxiv.org/content/10.1101/2025.05.30.656746v1.supplementary-material",
        "https://www.biorxiv.org/content/10.1101/2025.05.30.656746",
        "https://www.medrxiv.org/content/10.1101/2025.05.30.656746v3.article-info",
    ],
)
def test_preprint_version_suffix_is_not_part_of_the_doi(url: str):
    """A preprint URL carries a version suffix that is NOT part of its DOI.

    Sending "10.1101/2025.05.30.656746v1" makes doi.org 404 — correctly, since
    that is not a DOI. Measured live 2026-08-21: the bare DOI returns 200 for
    the same papers. This is why the backfill only moved bioRxiv 55 -> 53, and
    it was misattributed to preprint DOIs being unregistered.
    """
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, json={"title": "Bamboos flower after the return"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        got = fetch_title(url, client=client)

    assert got == "Bamboos flower after the return"
    assert seen == ["https://doi.org/10.1101/2025.05.30.656746"], (
        f"requested a malformed DOI for {url}"
    )


@pytest.mark.parametrize(
    "url, doi",
    [
        # bioRxiv minted a new DOI prefix for 2026 papers; hardcoding 10.1101
        # silently skips them. Both verified live 2026-08-21.
        (
            "https://www.biorxiv.org/content/10.64898/2026.02.05.703842v1.full.pdf",
            "10.64898/2026.02.05.703842",
        ),
        (
            "https://www.biorxiv.org/content/10.64898/2026.01.13.699201v1",
            "10.64898/2026.01.13.699201",
        ),
        # Older preprints carry a bare serial rather than a dated identifier.
        (
            "https://www.biorxiv.org/content/10.1101/269415.full.pdf",
            "10.1101/269415",
        ),
        (
            "https://www.biorxiv.org/content/10.1101/2025.10.10.681754.full.pdf",
            "10.1101/2025.10.10.681754",
        ),
    ],
)
def test_preprint_doi_prefix_is_not_hardcoded(url: str, doi: str):
    """The registrant prefix is data, not a constant — bioRxiv changed it."""
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, json={"title": "A preprint"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        got = fetch_title(url, client=client)

    assert got == "A preprint"
    assert seen == [f"https://doi.org/{doi}"]


def test_github_repo_is_resolved_by_the_api():
    payload = {
        "full_name": "musharna/zotero-provenance",
        "description": "Records sources",
    }
    with _json_client(payload) as client:
        got = fetch_title("https://github.com/musharna/zotero-provenance", client=client)
    assert got == "musharna/zotero-provenance: Records sources"


def test_github_repo_without_a_description_falls_back_to_its_name():
    payload = {"full_name": "musharna/zotero-provenance", "description": None}
    with _json_client(payload) as client:
        got = fetch_title("https://github.com/musharna/zotero-provenance", client=client)
    assert got == "musharna/zotero-provenance"


def test_dead_github_repo_still_falls_back_to_the_url():
    """404s are dead or private repos; no API recovers them and none should pretend to."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    url = "https://github.com/someone/deleted-repo"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert fetch_title(url, client=client) == url


@pytest.mark.live
def test_live_arxiv_resolves_to_the_paper_title(live_client):
    # The API is the intended path, but if it exceeds the 1s budget the abs-page
    # scrape returns "[id] Title" — both are acceptable resolutions, neither is the URL.
    title = fetch_title("https://arxiv.org/abs/1706.03762", client=live_client)
    assert "Attention Is All You Need" in title, title


@pytest.mark.live
def test_live_pubmed_resolves_to_the_article_title(live_client):
    title = fetch_title("https://pubmed.ncbi.nlm.nih.gov/22817898/", client=live_client)
    assert "whole-cell computational model" in title.lower(), title


@pytest.mark.live
def test_live_github_resolves_to_owner_repo(live_client):
    title = fetch_title("https://github.com/psf/requests", client=live_client)
    assert title.startswith("psf/requests"), title


@pytest.mark.live
def test_live_dead_github_repo_stays_unresolved(live_client):
    """Positive control for the negative: a live 404 must not invent a title."""
    url = "https://github.com/someone/definitely-not-a-real-repo-zp"
    assert fetch_title(url, client=live_client) == url


@pytest.mark.live
def test_live_arxiv_pdf_link_resolves_via_the_api(live_client):
    """122 of 128 arXiv items in the backlog are /pdf/ links, which never scrape."""
    title = fetch_title("https://arxiv.org/pdf/1706.03762", client=live_client)
    assert "Attention Is All You Need" in title, title


def _public(host: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """A resolver that answers with a public address and never touches DNS."""
    return [ipaddress.ip_address("93.184.216.34")]


def test_build_fetch_client_passes_the_resolver_to_the_guard():
    """The guard resolves the host BEFORE the request reaches the transport. A test
    that injects a mock transport but not a resolver still does a live DNS lookup,
    and offline the guard refuses the host before any request is made -- the
    User-Agent test below was "mocked" for four weeks and needed the internet.
    Positive control in the same test: a resolver answering with a private
    address is still refused, so the seam does not bypass the guard."""
    from zotero_capture.title_fetcher import UnsafeHostError

    seen: list[str] = []

    def record(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.host)
        return httpx.Response(200, text="<title>fine</title>")

    def failing_dns(host: str):
        raise OSError(f"{host}: simulated offline")

    with build_fetch_client(transport=httpx.MockTransport(record), resolve=failing_dns) as c:
        with pytest.raises(UnsafeHostError, match="does not resolve"):
            c.get("https://en.wikipedia.org/wiki/Thismia_americana")
    assert seen == [], "a host that does not resolve must never reach the transport"

    with build_fetch_client(transport=httpx.MockTransport(record), resolve=_public) as c:
        assert c.get("https://en.wikipedia.org/wiki/Thismia_americana").status_code == 200
    # The guard pins the connection to the address IT resolved (DNS-rebinding
    # defence), so the transport sees that address as the host: the injected
    # resolver's answer, not a real lookup's.
    assert seen == ["93.184.216.34"], "the injected resolver was not the one the guard used"

    def private(host: str):
        return [ipaddress.ip_address("10.0.0.5")]

    with build_fetch_client(transport=httpx.MockTransport(record), resolve=private) as c:
        with pytest.raises(UnsafeHostError, match="not public"):
            c.get("https://en.wikipedia.org/wiki/Thismia_americana")


def test_fetch_title_sends_contactable_user_agent():
    """Wikimedia 403s any User-Agent without a contact URL — including a browser's.

    Verified live 2026-08-21: 'zotero-provenance/0.1' and 'Mozilla/5.0' both got
    403 from en.wikipedia.org, while a string carrying the project URL got 200.
    Re-verified 2026-08-31 against the bare 'zotero-provenance' that snapshot.py
    was sending: 403 anonymous, 200 with the shared string, same address, seconds
    apart.

    Goes through `build_fetch_client`, deliberately. An earlier version of this
    test hand-rolled its own `httpx.Client`, which made it a test of a client
    production never builds: when the User-Agent moved onto the client, the real
    one was correct and this one was not, and only the assertion below said so.
    A boundary test has to drive the thing that actually ships.
    """
    seen: list[str] = []

    def record(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("user-agent", ""))
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html><head><title>Ok</title></head></html>",
        )

    with build_fetch_client(transport=httpx.MockTransport(record), resolve=_public) as client:
        fetch_title("https://en.wikipedia.org/wiki/Thismia_americana", client=client)

    assert seen, "no request was made"
    ua = seen[0]
    assert "zotero-provenance" in ua, f"UA must identify the project: {ua!r}"
    assert "https://" in ua, f"UA must carry a contact URL (Wikimedia policy): {ua!r}"


@pytest.mark.live
def test_live_wikipedia_resolves_to_the_article_title(live_client):
    """Real-execution check: Wikimedia enforces its UA policy at the network edge.

    The mocked UA test above asserts the header we send; only a live request can
    catch Wikimedia tightening what it accepts. Pre-fix this returned the URL.
    """
    title = fetch_title("https://en.wikipedia.org/wiki/Thismia_americana", client=live_client)
    assert "Thismia americana" in title, title


# --- title normalisation ---


@pytest.mark.parametrize(
    "raw, expected",
    [
        # Publisher CSL metadata carries inline markup. Observed live 2026-08-21
        # on 10.1101/2024.01.15.575765.
        (
            "Combining RAS\n    <sup>G12C</sup>\n    (ON) inhibitors",
            "Combining RAS G12C (ON) inhibitors",
        ),
        ("H<sub>2</sub>O uptake", "H2O uptake"),
        ("<i>Arabidopsis thaliana</i> growth", "Arabidopsis thaliana growth"),
        ("Genes &amp; Development", "Genes & Development"),
        ("Spaced   out\ttitle\n", "Spaced out title"),
        ("<scp>DNA</scp> repair", "DNA repair"),
        # Negative controls: a bare "<" is not markup and must survive.
        ("Growth when a < b in plants", "Growth when a < b in plants"),
        ("Cost < 5% of baseline", "Cost < 5% of baseline"),
        ("A normal title", "A normal title"),
    ],
)
def test_titles_are_normalised(raw: str, expected: str):
    """Markup and stray whitespace must not reach the Zotero item."""
    from zotero_capture.title_fetcher import _clean_title

    assert _clean_title(raw) == expected


def test_fetch_title_normalises_what_a_resolver_returns():
    """The clean step belongs at the boundary, so every route benefits."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"title": "Ras\n  <sup>G12C</sup>\n  binding"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        got = fetch_title("https://doi.org/10.1101/2024.01.15.575765", client=client)
    assert got == "Ras G12C binding"


def test_fetch_title_still_returns_the_url_unchanged_on_failure():
    """The URL-as-sentinel contract: callers test equality with the URL."""
    url = "https://fixturehost.org/a_(b)?x=1&y=2"

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert fetch_title(url, client=client) == url


# --- a title behind a large inline script (0.11.5) ---


def test_a_title_past_the_old_32k_cap_is_still_found():
    """Measured live: experian.com puts <title> at byte 167,895.

    The page opens with a long inline script blob, so the whole <head> sits well
    past where the reader used to stop. It returns 200 with a perfectly good
    title and the fetcher gave up on it anyway, leaving three rows in the live
    index storing their URL as the title — the exact junk this plugin removes.
    The cap was the cause, not the time budget: 32 KiB arrived in 0.49s and the
    entire 271 KB page in 0.63s, against a 1s deadline.
    """
    padding = b"<script>" + b"x" * 200_000 + b"</script>"
    body = b"<html><head>" + padding + b"<title>Late Title</title></head></html>"
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, content=body)
    )
    with httpx.Client(transport=transport) as client:
        assert fetch_title("https://fixturehost.org/late", client=client) == "Late Title"


def test_a_title_beyond_even_the_new_cap_gives_up_cleanly():
    """The cap still exists; it is larger, not gone."""
    body = (
        b"<html><head><script>" + b"x" * 400_000 + b"</script><title>Too Late</title></head></html>"
    )
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, content=body)
    )
    with httpx.Client(transport=transport) as client:
        assert (
            fetch_title("https://fixturehost.org/verylate", client=client)
            == "https://fixturehost.org/verylate"
        )


def test_an_ordinary_page_is_unaffected_by_the_larger_cap():
    """Control: the common case must not start reading more than it needs."""
    body = b"<html><head><title>Small</title></head><body>" + b"y" * 500_000 + b"</body></html>"
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, content=body)
    )
    with httpx.Client(transport=transport) as client:
        assert fetch_title("https://fixturehost.org/small", client=client) == "Small"


# --- a title is only a title once its closing tag has arrived (0.11.6) ---


class _Chunks(httpx.SyncByteStream):
    def __init__(self, *parts: bytes):
        self._parts = parts

    def __iter__(self):
        return iter(self._parts)


def _serve(*parts: bytes) -> httpx.MockTransport:
    return httpx.MockTransport(
        lambda req: httpx.Response(
            200, headers={"content-type": "text/html"}, stream=_Chunks(*parts)
        )
    )


def test_a_deadline_inside_the_title_returns_the_url_not_half_a_title(monkeypatch):
    """Reported by an external audit of 0.11.5 and reproduced before accepting.

    Making a blown deadline `break` rather than return the URL fixed one problem
    and created a worse one: the partial body still went to BeautifulSoup, which
    happily accepts an unclosed <title>, so "Real Tit" was stored as resolved
    metadata. That is worse than storing the URL, because it clears the
    title:unresolved tag and nothing ever revisits the item.
    """
    import zotero_capture.title_fetcher as tf

    calls = {"n": 0}

    class _Clock:
        def monotonic(self):
            calls["n"] += 1
            return 0.0 if calls["n"] == 1 else 999.0  # blown after the first chunk

    monkeypatch.setattr(tf, "time", _Clock())
    with httpx.Client(
        transport=_serve(b"<html><head><title>Real Tit", b"le Rest</title></head>")
    ) as client:
        assert tf.fetch_title("https://fixturehost.org/x", client=client) == (
            "https://fixturehost.org/x"
        )


def test_an_uppercase_closing_tag_still_stops_the_read():
    """The byte stop was case-sensitive, so </TITLE> read the whole page."""
    with httpx.Client(
        transport=_serve(b"<html><head><TITLE>Shouty</TITLE></head>" + _PROSE + b"</html>")
    ) as client:
        assert fetch_title("https://fixturehost.org/x", client=client) == "Shouty"


def test_a_tag_split_across_many_tiny_chunks_is_still_found():
    """A two-chunk lookback missed a tag dribbled across three or more."""
    parts = tuple(
        bytes([b]) for b in b"<html><head><title>Dribbled</title></head>" + _PROSE + b"</html>"
    )
    with httpx.Client(transport=_serve(*parts)) as client:
        assert fetch_title("https://fixturehost.org/x", client=client) == "Dribbled"


def test_a_closing_tag_inside_a_script_does_not_win():
    """Stopping on the first </title> byte-match can stop before the real one."""
    body = (
        b"<html><head><script>var s = '</title>';</script>"
        b"<title>The Real One</title></head>" + _PROSE + b"</html>"
    )
    with httpx.Client(transport=_serve(body)) as client:
        assert fetch_title("https://fixturehost.org/x", client=client) == "The Real One"


@pytest.mark.parametrize("api", [429, 503, "timeout"])
@pytest.mark.parametrize(
    "url", ["https://arxiv.org/pdf/2505.22337v2", "https://arxiv.org/abs/2505.22337"]
)
def test_an_arxiv_title_comes_from_the_abstract_page_when_the_api_fails(api, url) -> None:
    """A PDF link had nothing to scrape once the export API refused or timed out."""
    page = gzip.decompress((Path(__file__).parent / "fixtures/real_arxiv_abs.html.gz").read_bytes())
    asked: list[str] = []

    def arxiv(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.headers['host']}{request.url.path}")
        if request.url.path == "/api/query":
            if api == "timeout":
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(api, text="Rate exceeded.")
        if request.url.path == "/abs/2505.22337":
            return httpx.Response(200, content=page, headers={"content-type": "text/html"})
        return httpx.Response(200, content=b"%PDF-1.5", headers={"content-type": "application/pdf"})

    with build_fetch_client(transport=httpx.MockTransport(arxiv), resolve=_public) as client:
        title = fetch_title(url, client=client)
    assert title == ("Learning to Infer Parameterized Representations of Plants from 3D Scans")
    assert asked == ["export.arxiv.org/api/query", "export.arxiv.org/abs/2505.22337"]


@pytest.mark.parametrize("api", [429, "timeout"])
@pytest.mark.parametrize("mirror", ["no title", 503, "timeout"])
@pytest.mark.parametrize("kind", ["pdf", "abs"])
def test_a_dead_arxiv_costs_two_requests_and_leaves_the_link_unresolved(api, mirror, kind) -> None:
    """Each request can use the whole time one title is given, so the mirror takes the
    place of the page scrape. Asked as well, it made a third wait."""
    asked: list[str] = []

    def arxiv(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        answer = api if request.url.path == "/api/query" else mirror
        if answer == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if answer == "no title":
            return httpx.Response(200, content=b"<html><title>Wait</title></html>")
        return httpx.Response(answer)

    url = f"https://arxiv.org/{kind}/2505.22337"
    with build_fetch_client(transport=httpx.MockTransport(arxiv), resolve=_public) as client:
        assert fetch_title(url, client=client) == url
    assert asked == ["/api/query", "/abs/2505.22337"]


@pytest.mark.live
def test_the_arxiv_mirror_still_states_a_citation_title() -> None:
    with build_fetch_client(timeout=10) as client:
        assert (
            title_fetcher._arxiv_abstract_title(client, "1706.03762") == "Attention Is All You Need"
        )

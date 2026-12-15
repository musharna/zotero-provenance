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

import time

import httpx

from zotero_capture.title_fetcher import _clean_title, fetch_title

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

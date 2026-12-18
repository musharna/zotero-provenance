"""Table-driven invariants for `url_processing`.

hypothesis is not a dev dependency of this repository, so each property is
checked over a fixed grid built from the inputs that have shipped defects here
before: IPv6 literals, userinfo, ports at the edges of their range, a trailing
root dot, tracking fields in every case, percent-encoding and non-ASCII names.
A grid is weaker than a generator and is stated as one; it is also exactly
reproducible, which a fuzz failure in CI is not.
"""

from __future__ import annotations

import ipaddress
import itertools

import pytest

from zotero_capture.url_processing import (
    TRAILING_PUNCT,
    _trim_prose_url,
    bare_urls,
    canonicalize,
    declared_base,
    document_disowns,
    extract_urls,
    is_excluded,
    is_storable_url,
    is_unsafe_address,
    is_vcs_requirement,
    parse_ip_literal,
    site_of,
    strip_ansi,
    strip_illegal_tail,
    unbalanced_brackets,
)

SCHEMES = ["http", "HTTPS"]
AUTHORITIES = [
    "Example.ORG",
    "en.wikipedia.org.",
    "münchen.de",
    "[2606:4700::1111]",
    "[::1]:8443",
    "user:pw@fixturehost.org",
    ":pw@fixturehost.org",
    "fixturehost.org:0",
    "fixturehost.org:080",
    "fixturehost.org:65535",
    "fixturehost.org:65536",
    "fixturehost.org:",
]
PATHS = ["", "/", "//", "/a/", "/a//", "/A%2Fb/", "/People's_(x)"]
QUERIES = [
    "",
    "?",
    "?utm_source=1",
    "?a&UTM_Source=x&b=",
    "?&&",
    "?a+b=1&utm%5Fsource=2",
    "?ref=x&id=7",
]
FRAGMENTS = ["", "#x", "#"]

GRID = [
    f"{s}://{a}{p}{q}{f}"
    for s, a, p, q, f in itertools.product(SCHEMES, AUTHORITIES, PATHS, QUERIES, FRAGMENTS)
]


# --- canonicalize ------------------------------------------------------------


def test_canonicalize_is_idempotent_over_the_grid():
    """A dedup key that moves when recomputed duplicates every row it touches."""
    moved = [u for u in GRID if canonicalize(canonicalize(u)) != canonicalize(u)]
    assert moved == []


def test_canonicalize_never_raises_and_keeps_a_storable_url_storable():
    lost = [u for u in GRID if is_storable_url(u) and not is_storable_url(canonicalize(u))]
    assert lost == []


def test_canonicalize_drops_every_fragment_and_tracking_field():
    for url in GRID:
        if not is_storable_url(url):
            continue
        out = canonicalize(url)
        assert "#" not in out, url
        query = out.partition("?")[2].lower()
        assert "utm_source=" not in query and "ref=" not in query, url


def test_canonicalize_returns_an_unusable_authority_unchanged():
    """Total: an impossible port costs that URL, not the message."""
    for url in [u for u in GRID if ":65536" in u]:
        assert canonicalize(url) == url.strip()


# --- extraction ---------------------------------------------------------------

PROSE = [
    "see {} now",
    "({})",
    "see {}.",
    "“{}”",
    "'{}'",
    "* item {}",
    "[label]({})",
    "<{}>",
    '<a href="{}">x</a>',
    "**[label]({})**",
    "\x1b[31m{}\x1b[0m end",
]
TARGETS = [
    "https://en.wikipedia.org/wiki/People's_Republic_of_China",
    "https://en.wikipedia.org/wiki/Foo_(bar)",
    "https://[2606:4700::1111]:8443/x",
    "https://[2606:4700::1111]",
    "https://fixturehost.org/a?b=1&c=2",
    "https://münchen.de/straße",
    "https://en.wikipedia.org./wiki/Zotero",
]


@pytest.mark.parametrize("template", PROSE)
def test_every_extracted_url_is_storable_and_unique(template: str):
    """The property LESSONS.md (#53) wanted committed: extraction emits only
    what the grammar accepts, once."""
    for target in TARGETS:
        found = extract_urls(template.format(target))
        assert all(is_storable_url(u) for u in found), (template, target, found)
        assert len(found) == len(set(found))


@pytest.mark.parametrize("template", [t for t in PROSE if not t.startswith(("[", "<", "**"))])
def test_a_bare_url_is_recovered_whole_from_prose(template: str):
    for target in TARGETS:
        assert bare_urls(template.format(target)) == [target], (template, target)


def test_every_bare_url_is_a_slice_of_the_visible_text():
    """Nothing is re-encoded or invented: each result is text the reader saw."""
    for template, target in itertools.product(PROSE, TARGETS):
        text = template.format(target)
        for url in bare_urls(text):
            assert url in strip_ansi(text), (text, url)


@pytest.mark.parametrize(
    "template",
    [
        "see {}/x now",
        "({}/a_(b)c)",
        "“{}/x” said",
        "end {}/x.",
        "a {}/x}}y",
        "{}/File:a_(b",
        "x {}/x　y",
        "x {}:8443/p?q=1#f, then",
    ],
)
def test_an_ipv6_host_and_a_named_host_end_in_the_same_place(template: str):
    named, v6 = "https://fixturehost.org", "https://[2606:4700::1111]"
    assert bare_urls(template.format(v6)) == [
        u.replace(named, v6) for u in bare_urls(template.format(named))
    ]


def test_extraction_keeps_document_order_across_both_host_forms():
    text = (
        "a https://[2606:4700::1111]/1 b https://fixturehost.org/2 "
        "c https://[2606:4700::2222]/3 d https://fixturehost.org/4"
    )
    assert bare_urls(text) == [
        "https://[2606:4700::1111]/1",
        "https://fixturehost.org/2",
        "https://[2606:4700::2222]/3",
        "https://fixturehost.org/4",
    ]


def test_non_http_links_and_anchors_are_not_citations():
    text = (
        '[mail](mailto:a@fixturehost.org) <a href="ftp://fixturehost.org/f">f</a> '
        '<a href="https://fixturehost.org/{ID}.pdb">t</a> mailto:b@fixturehost.org'
    )
    assert extract_urls(text) == []
    # Positive control: the same shapes with a citable target are kept.
    assert extract_urls(
        '[w](https://fixturehost.org/w) <a href="https://fixturehost.org/h">h</a>'
    ) == [
        "https://fixturehost.org/w",
        "https://fixturehost.org/h",
    ]


# --- trimming -----------------------------------------------------------------

TAILS = ["", ".", ")", ".)", ").", ",;:", ")))", "]", "}>", ".).)."]
BODIES = [
    "https://fixturehost.org/a",
    "https://fixturehost.org/a_(b)",
    "https://fixturehost.org/a(b",
    "https://fixturehost.org/(a)(b)",
]


def test_trim_prose_url_is_idempotent_and_only_shortens():
    for body, tail in itertools.product(BODIES, TAILS):
        once = _trim_prose_url(body + tail)
        assert _trim_prose_url(once) == once, body + tail
        assert (body + tail).startswith(once)
        assert not once.endswith(tuple(TRAILING_PUNCT))
        if once.endswith(")"):
            assert once.count("(") >= once.count(")")


def test_trim_prose_url_recovers_the_body_from_any_tail():
    for body, tail in itertools.product(BODIES, TAILS):
        if body.count("(") > body.count(")"):
            continue  # an unbalanced "(" may legitimately pair with a tail ")"
        assert _trim_prose_url(body + tail) == body, body + tail


def test_trim_prose_url_can_trim_to_nothing():
    assert _trim_prose_url(".)") == ""
    assert _trim_prose_url("") == ""


def test_strip_illegal_tail_only_strips_the_tail():
    assert strip_illegal_tail("https://fixturehost.org/a|`") == "https://fixturehost.org/a"
    assert strip_illegal_tail("https://fixturehost.org/a|b") == "https://fixturehost.org/a|b"
    assert strip_illegal_tail("") == ""


# --- is_storable_url ----------------------------------------------------------


@pytest.mark.parametrize(
    "url, storable",
    [
        ("https://fixturehost.org/a", True),
        ("https://[2606:4700::1111]:8443/x", True),
        ("https://münchen.de/", True),
        ("ftp://fixturehost.org/a", False),
        ("https://", False),
        ("https://fixturehost.org/{id}", False),
        ("https://fixturehost.org:99999/", False),
        ("https://[::1", False),
        ("https://fixturehost.org/a b", False),
        ("https://fixturehost.org/a|b", False),
    ],
)
def test_is_storable_url_table(url: str, storable: bool):
    assert is_storable_url(url) is storable


# --- exclusion ----------------------------------------------------------------

HOSTS_EXCLUDED = [
    "localhost",
    "127.0.0.1",
    "2130706433",
    "0x7f000001",
    "10.1.2.3",
    "100.64.0.1",
    "169.254.169.254",
    "[::1]",
    "[::ffff:127.0.0.1]",
    "[fe80::1]",
    "box.tail1234.ts.net",
    "fixture.test",
    "fixture.example",
    "sub.example.com",
    "fonts.gstatic.com",
    "dns.google",
    "prometheus",
]
HOSTS_KEPT = ["en.wikipedia.org", "münchen.de", "[2606:4700::1111]", "8.8.8.8", "myexample.com"]


@pytest.mark.parametrize("host", HOSTS_EXCLUDED + HOSTS_KEPT)
def test_a_trailing_root_dot_never_changes_the_verdict(host: str):
    plain = f"https://{host}/page"
    dotted = plain if host.startswith("[") else f"https://{host}./page"
    assert is_excluded(dotted) is is_excluded(plain)
    assert is_excluded(plain) is (host in HOSTS_EXCLUDED)


@pytest.mark.parametrize(
    "url, excluded",
    [
        ("https://fixturehost.org/app.js", True),
        ("https://github.com/o/r/blob/main/app.js", False),
        ("https://fixturehost.org/page?x=a.css", False),
        ("https://doi.org/10.1234/abc", False),
        ("https://doi.org/10.x", True),
        ("https://www.doi.org/GSE12345", True),
        ("https://", True),
        ("https://[::1", True),
        ("https://…/x", True),
    ],
)
def test_is_excluded_table(url: str, excluded: bool):
    assert is_excluded(url) is excluded


@pytest.mark.parametrize(
    "net, unsafe",
    [
        ("127.0.0.0/8", True),
        ("10.0.0.0/8", True),
        ("172.16.0.0/12", True),
        ("192.168.0.0/16", True),
        ("100.64.0.0/10", True),
        ("169.254.0.0/16", True),
        ("224.0.0.0/4", True),
        ("fc00::/7", True),
        ("fe80::/10", True),
        ("8.8.8.0/24", False),
        ("2606:4700::/32", False),
    ],
)
def test_is_unsafe_address_holds_at_both_ends_of_each_range(net: str, unsafe: bool):
    network = ipaddress.ip_network(net)
    for ip in (network.network_address, network.broadcast_address):
        assert is_unsafe_address(ip) is unsafe, ip


def test_an_ipv4_mapped_address_is_judged_by_its_ipv4_half():
    """Seen failing on CPython 3.11.9 (CI's macOS 3.11), where `::ffff:0:0/96`
    sits inside the reserved `::/8` and every mapped address read as unsafe;
    3.11.10 and later answer from the IPv4 half. The verdict must not depend on
    which interpreter ran it."""
    assert is_unsafe_address(ipaddress.IPv6Address("::ffff:8.8.8.8")) is False
    for v4 in ["10.0.0.1", "127.0.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0"]:
        assert is_unsafe_address(ipaddress.IPv6Address(f"::ffff:{v4}")) is True, v4


@pytest.mark.parametrize(
    "host, expected",
    [
        ("127.0.0.1", "127.0.0.1"),
        ("2130706433", "127.0.0.1"),
        ("0x7f000001", "127.0.0.1"),
        ("017700000001", "127.0.0.1"),
        ("127.1", "127.0.0.1"),
        ("::1", "::1"),
        ("fixturehost.org", None),
        ("", None),
        ("1.2.3.4\x00", None),
    ],
)
def test_parse_ip_literal_table(host: str, expected: str | None):
    ip = parse_ip_literal(host)
    assert (str(ip) if ip is not None else None) == expected


# --- small predicates -----------------------------------------------------------


def test_unbalanced_brackets_counts_depth_not_totals():
    for balanced in ["", "a", "(a)", "a[b](c)", "((a)[b])", "%28a"]:
        assert unbalanced_brackets(f"https://fixturehost.org/{balanced}") is False, balanced
        assert unbalanced_brackets(f"https://fixturehost.org/{balanced})") is True, balanced
        assert unbalanced_brackets(f"https://fixturehost.org/{balanced}[") is True, balanced
    assert unbalanced_brackets("https://fixturehost.org/a)b(c") is True


def test_is_vcs_requirement_table():
    assert is_vcs_requirement("https://github.com/o/r.git@v1.2") is True
    assert is_vcs_requirement("https://github.com/o/r.git") is False
    assert is_vcs_requirement("https://github.com/o/r.git@v1/x") is False


# --- site_of / declared_base / document_disowns ----------------------------------


@pytest.mark.parametrize(
    "host", ["en.wikipedia.org", "Example.ORG", "a.b.co.uk", "[2606:4700::1111]", "localhost"]
)
def test_site_of_ignores_userinfo_port_scheme_case_and_root_dot(host: str):
    expected = site_of(f"https://{host}/")
    for variant in [
        f"http://{host}/x",
        f"https://user@{host}/x",
        f"https://user:pw@{host}:8443/x",
        f"HTTPS://{host.upper()}/x",
    ]:
        assert site_of(variant) == expected, variant
    # The root dot is dropped with the empty label it ends, for a name of two or
    # more labels; a one-label host is returned as written.
    if not host.startswith("[") and "." in host:
        assert site_of(f"https://{host}./x") == expected


def test_only_the_first_base_with_an_href_counts():
    head = b'<base target="_blank"><base href="https://a.example.net/"><base href="https://b.example.net/">'
    assert declared_base(head) == "https://a.example.net/"
    assert declared_base(b"<head><title>x</title></head>") == ""
    assert declared_base(b'<BASE HREF="https://a.example.net/">') == "https://a.example.net/"


def test_declared_base_answers_on_many_unclosed_openers():
    """A head of unclosed openers is no element. (Its cost, quadratic in the old
    pattern at 3.5 s for 64 KB, is not asserted: a wall clock cannot tell a slow
    host from a regression.)"""
    head = b"<script " * 8000 + b'<base href="https://a.example.net/">'
    assert declared_base(head) == ""
    head = b"<base " * 10000
    assert declared_base(head) == ""
    head = b"<base>" * 10000 + b'<base href="https://a.example.net/">'
    assert declared_base(head) == "https://a.example.net/"
    assert declared_base(b'<base href="https://a.example.net/"') == ""


def test_document_disowns_only_a_foreign_site():
    page = "https://en.wikipedia.org/wiki/X"
    assert document_disowns(b'<base href="https://www.wikipedia.org/">', page) == ""
    assert document_disowns(b'<base href="/relative/">', page) == ""
    assert document_disowns(b"", page) == ""
    foreign = "https://www.google.com/recaptcha/challengepage/"
    assert document_disowns(f'<base href="{foreign}">'.encode(), page) == foreign

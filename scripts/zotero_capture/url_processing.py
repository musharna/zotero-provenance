"""URL extraction, canonicalization, exclusion (spec D7 + Section 4)."""

from __future__ import annotations

import ipaddress
import re
import socket

import idna
from bs4 import BeautifulSoup
from linkify_it import LinkifyIt
from linkify_it import main as _linkify_main
from markdown_it import MarkdownIt
from markdown_it import helpers as _md_helpers
from markdown_it.common.utils import UNESCAPE_ALL_RE, replaceEntityPattern
from markdown_it.rules_inline import entity as _md_entity
from types import SimpleNamespace
from urllib.parse import SplitResult, quote, unquote, unquote_plus, urlsplit, urlunsplit

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

# Where a bare URL ENDS in prose is decided by linkify-it-py, not by a character
# class of ours. Three hand-rolled attempts at that boundary each shipped a
# silent corruption, found by an external audit of 0.11.5:
#
#   "…/wiki/People's_Republic_of_China" was stored as "…/wiki/People" — a
#   DIFFERENT real Wikipedia page, so it resolved a plausible title and looked
#   fine. The apostrophe is a legal sub-delimiter; excluding it on the evidence
#   of seven corpus observations was not enough against a live counterexample.
#
#   "{{ID}}.pdb" defeated the continuation guard, because that guard looked at
#   exactly one character past the illegal one and the next character was also
#   illegal.
#
#   A curly quote, an em dash and U+00A0 were all absorbed into the address —
#   the IRI range began AT the non-breaking space, so a match could cross a
#   visible word boundary.
#
# linkify-it-py is markdown-it-py's own linkifier and has the boundary rules
# that a decade of real prose produced. Matches are sliced out of the ORIGINAL
# text rather than read from the token href: going through markdown-it would
# percent-encode the result ("München" -> "M%C3%BCnchen"), which changes the
# dedup key and would duplicate every non-ASCII row already in the index.
#
# The RFC grammar keeps a job, but a different one — it VALIDATES what linkify
# delimited instead of deciding the extent. That ordering is what makes repair
# and capture agree, since both now ask the same question of a finished URL.
_URL_CHARS = (
    "A-Za-z0-9"  # unreserved: ALPHA / DIGIT
    r"\-._~"  # unreserved: the rest
    "!$&'()*+,;="  # sub-delims, apostrophe included: RFC 3986 says it is data
    ":/?#@"  # gen-delims that may follow the authority
    "%"  # pct-encoded
    "\u00a1-\U0010ffff"  # RFC 3987, above the C1 block AND above U+00A0
)
_URL_CHAR_RE = re.compile(f"[{_URL_CHARS}]")

# linkify cannot see a bracketed IPv6 literal at all — it returns no match for
# "https://[2001:db8::1]:8443/x". This pattern describes the form; it does NOT
# decide where such a URL ends (see `_linkify_view`).
IPV6_URL_RE = re.compile(rf"https?://\[[0-9A-Fa-f:.]+\](?::\d+)?[{_URL_CHARS}]*", re.IGNORECASE)

# The bracketed host alone, which `_linkify_view` stands a plain name in for.
_IPV6_HOST_RE = re.compile(r"(?:(?<=http://)|(?<=https://))\[[0-9A-Fa-f:.]+\]", re.IGNORECASE)

# A host written fully qualified ("en.wikipedia.org./wiki/X") whose root dot is
# followed by the rest of the address. linkify ends the match AT that dot, which
# stores the site's front page: a real address, and not the one cited. Only the
# dot is matched, and only before a delimiter that cannot end a sentence.
_FQDN_DOT_RE = re.compile(
    r"(?:(?<=http://)|(?<=https://))(?:[^\s/?#@\[\]]*@)?[^\s/?#:@\[\]]*[^\s/?#:@\[\].](\.)(?=[/?#:])",
    re.IGNORECASE,
)

# Kept for callers and tests that still ask "what shape is a URL": it is no
# longer the tokenizer.
URL_RE = re.compile(rf"{IPV6_URL_RE.pattern}|https?://[{_URL_CHARS}]+", re.IGNORECASE)

# Terminal output pasted into a message carries escape sequences, and they are
# not URL data: "https://example.org/a\x1b[31mcontinued" is one address wearing a
# colour code, not an address that ends at "a". Removing them reconstructs the
# visible URL instead of truncating it. CSI, OSC (including OSC 8 hyperlinks) and
# the two-byte escapes are all covered.
_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[@-Z\\-_]"
)


def strip_ansi(text: str) -> str:
    """Remove terminal escape sequences so they cannot end a URL early."""
    return _ANSI_RE.sub("", text)


_LINKIFY = LinkifyIt()
# Only real schemes. Fuzzy matching would linkify "example.com" and bare emails,
# which are not citations and would flood the collection. `url_auth`: since 3.0.0
# a URL with userinfo ends at the user name unless it is set ("https://user@host/a"
# was read as "https://user"); older versions ignore it.
_LINKIFY.set({"fuzzy_link": False, "fuzzy_email": False, "fuzzy_ip": False, "url_auth": True})

# How far past its scheme linkify will scan one match. linkify-it-py 2.2.1 added
# this bound (a ReDoS guard) and ends a longer URL AT it, mid-address. The value
# is read from linkify where it has one; 2.2.0 has none and scans on, and the
# same bound is applied to it so a message cites the same URLs whichever
# version is installed (pyproject allows both).
_LINKIFY_SCAN_CAP: int = getattr(_linkify_main, "MAX_LENGTH", 10_000)
_WHITESPACE_RE = re.compile(r"\s")

# A closer is evidence that the URL ended only when its OPENER sits immediately
# in front of the match. An unmatched quote or bracket proves nothing, which is
# why the previous unconditional closer list mis-handled
# "https://example.org/path}suffix".
_QUOTE_PAIRS = {
    "'": "'",
    '"': '"',
    "\u2018": "\u2019",
    "\u201c": "\u201d",
    "\u00ab": "\u00bb",
    "\u300c": "\u300d",
}

# A brace never appears unencoded in a real address; it means a template. Such a
# row can never resolve, and — worse — cutting it at the brace manufactures a
# parent directory that CAN resolve and reads as a citation nobody made.
_TEMPLATE_RE = re.compile(r"[{}]")

# maxNesting is markdown-it's recursion bound, and at it the block parser does
# not stop descending, it skips the REST OF THE MESSAGE. The commonmark preset's
# 20 counts two levels per list depth, so a 10-deep outline lost every citation
# after it. 100 is markdown-it's own default preset; measured on this parser, a
# level costs at most three Python frames (a nested link label), so the bound
# stays far inside the interpreter's recursion limit.
_MD = MarkdownIt("commonmark", {"maxNesting": 100})

# A URL's own delimiters, as RFC 3986 reserves them. A character reference that
# spells one of these is kept as written, everywhere a URL is read from: the
# entity table holds "&sol;" for "/" and "&num;" for "#", so decoding them
# stores a different resource than the one cited. "&" alone is decoded, in
# every spelling ("&amp;", "&AMP;", "&#38;", "&#x26;"): it is the one character
# a URL has escaped merely by being written into HTML, and folding it back
# cannot move a path segment or invent a query. Judged by the character, not
# the spelling: matching "&amp;" alone kept "&AMP;" literal and split one
# source into two items. Every
# other reference is decoded as markdown-it decodes it, so "&quot;" still ends
# the URL it closes.
_URL_DELIMITERS = frozenset(":/?#[]@!$&'()*+,;=")

# A character reference WITH its ";", the only form markdown-it decodes.
_REFERENCE_RE = re.compile(r"&([A-Za-z#][A-Za-z0-9]{1,31});")


def _is_kept_reference(reference: str, name: str) -> bool:
    """Whether a reference stays as written, by the rule above."""
    decoded = replaceEntityPattern(reference, name)
    return decoded != "&" and decoded in _URL_DELIMITERS


def _entity_rule(state, silent: bool) -> bool:
    """markdown-it's inline `entity` rule, except that a kept reference is text."""
    match = _REFERENCE_RE.match(state.src, state.pos, state.posMax)
    if match is not None and _is_kept_reference(match.group(0), match.group(1)):
        if not silent:
            state.pending += match.group(0)
        state.pos = match.end()
        return True
    return _md_entity(state, silent)


def _parse_link_destination(string: str, pos: int, maximum: int):
    """markdown-it's own destination parse, decoded by the reference rule above.

    The extent is markdown-it's, untouched. Only the decoding of what it
    delimits is redone, from the text as written: markdown-it's `unescapeAll`
    decodes the whole entity table.
    """
    result = _md_helpers.parseLinkDestination(string, pos, maximum)
    if result.ok:
        written = string[pos : result.pos]
        if written.startswith("<"):
            written = written[1:-1]
        result.str = UNESCAPE_ALL_RE.sub(_unescape_one, written)
    return result


def _unescape_one(match: re.Match) -> str:
    if match.group(1):
        return match.group(1)
    if _is_kept_reference(match.group(0), match.group(2)):
        return match.group(0)
    return replaceEntityPattern(match.group(0), match.group(2))


_MD.inline.ruler.at("entity", _entity_rule)
_MD.helpers = SimpleNamespace(
    parseLinkDestination=_parse_link_destination,
    parseLinkLabel=_md_helpers.parseLinkLabel,
    parseLinkTitle=_md_helpers.parseLinkTitle,
)

# Inline tokens whose markup is emphasis. The parse decides emphasis without
# knowing a URL is there, so "…/email/__init__.py" read as "…/email/" + strong.
_EMPHASIS = frozenset({"em_open", "em_close", "strong_open", "strong_close"})

# Inline tokens that are showing a literal rather than citing a source. Block
# tokens need no list: only "inline" tokens are walked, and a fence, an indented
# block and an HTML block are all block-level.
_UNCITED_INLINE = frozenset({"code_inline"})

# href from a raw HTML anchor. Deliberately narrow: only <a href=...>, only
# quoted, because a bare attribute value has no reliable end in a fragment.
#
# The attribute NAME must start after whitespace, or "data-href" is read as the
# href; and a value ends only at its OWN quote, or the apostrophe in
# "People's_Republic_of_China" ends a double-quoted one.
_HTML_HREF_RE = re.compile(
    r"""<a\s[^>]*?(?<=\s)href\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE
)

# This plugin's own reports list URLs it already holds, and the Stop hook reads
# Claude's output — so displaying a report re-captured everything in it, stamping
# today's seen: tag onto the sources it was reporting as dropped. Reports carry
# this marker and capture skips the whole message.
#
# It backs up the structural rule rather than replacing it: a report reformatted
# on the way out loses its backticks, one that gets summarised loses its marker.
# Neither layer is sufficient alone. Lives here because this module owns the
# definition of what counts as citable.
NO_CAPTURE_MARKER = "<!-- zotero-provenance: generated report, not citations -->"

# ")" is deliberately absent: it is the balance rule's to judge, and stripping it
# here unconditionally would pre-empt that and corrupt a legitimate URL.
TRAILING_PUNCT = ".,;:]}>"

# `utm_*` is a family, not a list: GA4 added utm_source_platform,
# utm_creative_format and utm_marketing_tactic, and an enumeration kept each new
# one, splitting one source into an item per campaign.
TRACKING_PREFIXES = ("utm_",)

TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
    }
)

# A query field that holds a login, by its name (lower case, letters and digits
# only). `key`, `token` and `sig` are not here: most hold an id or a signature
# that is part of the address. Google's keys travel as `key=`, so those are known
# by their value.
CREDENTIAL_NAMES = frozenset({"password", "passwd"})
CREDENTIAL_NAME_ENDINGS = ("apikey", "accesstoken", "authtoken", "clientsecret")
_GOOGLE_API_KEY_RE = re.compile(r"AIza[0-9A-Za-z_-]{35}")

EXCLUDE_HOSTS_EXACT = frozenset({"localhost", "127.0.0.1", "0.0.0.0"})  # nosec B104 - deny-list, not a bind
TS_NET_SUFFIX = ".ts.net"

# Names the standards guarantee will never resolve to anything real, from the
# IANA Special-Use Domain Names registry (RFC 6761, RFC 2606, RFC 6762, RFC 7686,
# RFC 9476) plus .internal, which ICANN reserved for private use in 2024.
#
# This is the same class as the localhost and private-IP rules above: an address
# that cannot be a source. It earns its place because fixture URLs are the
# ecosystem's default use for these names — another project's security fixtures,
# echoed into a session, landed in the citation library as real items.
RESERVED_TLDS = frozenset(
    {
        "test",
        "example",
        "invalid",
        "localhost",
        "local",  # mDNS (RFC 6762)
        "onion",  # Tor; unreachable without a Tor proxy (RFC 7686)
        "alt",  # non-DNS namespaces (RFC 9476)
        "arpa",  # infrastructure only, never a document
        "internal",  # ICANN private-use delegation, 2024
    }
)

# RFC 2606 reserved these second-level names for documentation specifically.
RESERVED_DOMAINS = frozenset({"example.com", "example.net", "example.org"})

# Infrastructure a page pulled in, never a source anyone cited: font CDNs,
# DNS-over-HTTPS endpoints, analytics beacons. These can never resolve to a
# title, so without this they accumulate in the collection permanently.
EXCLUDE_INFRA_HOSTS = frozenset(
    {
        "fonts.googleapis.com",
        "fonts.gstatic.com",
        "cloudflare-dns.com",
        "mozilla.cloudflare-dns.com",
        "dns.google",
        "static.cloudflareinsights.com",
    }
)

# The bytes a page references rather than the page itself.
ASSET_EXTENSIONS = (
    ".css",
    ".js",
    ".mjs",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".ico",
    ".webp",
    ".map",
)

# Paths that are HTML pages despite ending in an asset extension — a GitHub blob
# view, a workflow badge, a Wikimedia File: description page. Each of these
# resolves to a real title, so the extension test must not claim them.
PAGE_PATH_RE = re.compile(r"/(wiki|blob|tree|releases|actions)/", re.IGNORECASE)

# idna is stricter than the resolver about a few plain-ASCII names (a lone
# underscore label, an over-long one). Those still resolve, so keep them.
_ASCII_HOST_RE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9._-]*[A-Za-z0-9_])?")

PRIVATE_RANGES = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
]


_NON_ASCII_RE = re.compile(r"[^\x00-\x7f]+")
_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def canonicalize(raw: str) -> str:
    """Apply spec D7: lowercase host, strip fragment, strip trailing slash, drop tracking params.

    Userinfo and API keys in the query are dropped too: a credential is not part
    of what was cited.
    Non-ASCII is written in its encoded form ("%C3%BC", "xn--..."): the parser
    hands a link destination over that way and prose as typed, so one source
    cited both ways was two items.

    Byte-preserving except for the things it is asked to change. It used to
    undo one layer of "&amp;" escaping here as well, so that a URL lifted out of
    rendered markup deduped against the same source written plainly. That belongs
    to the parser, not here: a literal "&amp;" is legal URL data, and nothing at
    this layer can tell the escaped separator from the data. CommonMark already
    settles it — a link destination has its entity references decoded, an
    autolink's content does not — so extract_urls hands over a URL that has
    already been decoded exactly as much as it should be.
    """
    raw = raw.strip()
    if not _has_usable_authority(raw):
        # Total by construction. urlsplit().port raises on an impossible port,
        # and this function is called from a loop that processes a whole
        # message: one bad URL must cost that URL, not the turn. Returned
        # unchanged rather than repaired, because there is nothing to repair to
        # — is_storable_url() refuses it moments later.
        return raw
    parts = urlsplit(raw)
    host = parts.hostname
    if not host:
        # "http:////x" names no host, and is_excluded() drops it. Rebuilt, it
        # became "http://x" on Pythons before the urlunsplit fix: a host that
        # nobody cited, spelled differently on the next pass.
        return raw.partition("#")[0]
    netloc = _ascii_host(host.lower())
    # urlsplit strips the brackets off an IPv6 literal, and putting the bare
    # address back produces a netloc whose colons read as a port separator.
    if ":" in netloc:
        netloc = f"[{netloc}]"
    # `is not None`, not truthiness: port 0 parses, so ":0" was cited, and
    # dropping it named the default port -- a different, fetchable address.
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    # Userinfo is not rebuilt. It names who asked, not what was cited, and in
    # practice it is a credential: `git remote -v` prints
    # "https://x-access-token:<token>@github.com/...". Kept, it became the
    # synced library's `url` field and the local index key.
    path = parts.path or ""
    if path.endswith("/") and len(path) > 1:
        path = path.rstrip("/")
    elif path == "/":
        path = ""
    query = _percent_encode_non_ascii(_drop_query_fields(parts.query))
    return urlunsplit((parts.scheme.lower(), netloc, _percent_encode_non_ascii(path), query, ""))


def _ascii_host(host: str) -> str:
    """`host` in the punycode form DNS and the parser use, or as it came when
    IDNA refuses it: is_excluded() drops such a host, and this must not raise.

    A punycode label is decoded first, because the parser encodes a host without
    lowercasing it: "MÜNCHEN.de" as a link destination is "xn--MNCHEN-psa.de",
    which no resolver knows, where "münchen.de" is "xn--mnchen-3ya.de".
    """
    if host.isascii() and "xn--" not in host:
        return host
    try:
        written = ".".join(
            label[4:].encode("ascii").decode("punycode") if label.startswith("xn--") else label
            for label in host.split(".")
        )
        return idna.encode(written.lower(), uts46=True).decode("ascii")
    except Exception:
        return host


def _percent_encode_non_ascii(text: str) -> str:
    """Encode the non-ASCII characters only; every ASCII byte stays as cited."""
    return _NON_ASCII_RE.sub(
        # Half a surrogate pair has no UTF-8 form; the parser writes U+FFFD too.
        lambda m: quote(_SURROGATE_RE.sub("\ufffd", m.group())),
        text,
    )


def _drop_query_fields(query: str) -> str:
    """Remove tracking and credential fields, leaving every surviving byte exactly as it came.

    Splitting on "&" and rejoining rather than parse_qsl + urlencode, because
    that round trip rewrites what it was not asked to touch: a valueless field
    gains an "=", percent-encoding is normalised, and "+" is reinterpreted as a
    space. A signed or opaque query does not survive any of those, and the
    result names a resource nobody cited. Only the field NAME is decoded, and
    only far enough to decide whether it matches.
    """
    if not query:
        return ""
    kept = [
        field
        for field in query.split("&")
        if not _is_tracking_field(field) and not _is_credential_field(field)
    ]
    return "&".join(kept)


def _is_tracking_field(field: str) -> bool:
    name = unquote_plus(field.split("=", 1)[0]).lower()
    return name in TRACKING_PARAMS or name.startswith(TRACKING_PREFIXES)


def _is_credential_field(field: str) -> bool:
    name, _, value = field.partition("=")
    name = re.sub(r"[^a-z0-9]", "", unquote_plus(name).lower())
    return (
        name in CREDENTIAL_NAMES
        or name.endswith(CREDENTIAL_NAME_ENDINGS)
        or _GOOGLE_API_KEY_RE.fullmatch(value) is not None
    )


def extract_urls(text: str) -> list[str]:
    """Extract the URLs a message CITES, skipping those it merely displays.

    Markdown already draws this line: a fence or a backtick means "this is a
    literal being shown". The distinction is load-bearing because the capture
    hook reads the agent's own output — an audit that printed a malformed URL
    used to re-capture it, one escape layer deeper each pass, without bound.

    Measured over 260 assistant messages, 96% of real citations arrive as
    markdown links or bare prose; the backticked form is 2.9% and is mostly
    internal hostnames and API endpoints. Indentation is deliberately NOT a
    signal — an indented line is usually a list item, not a code block.

    A parser draws the line rather than a scan over the raw text, because the
    scan could not say where a URL *ended*. It trimmed trailing punctuation from
    markdown it had never parsed, so `**[text](url)**` kept its emphasis — `*`
    is in no trim set, and by ending the URL in `*` it also stopped the
    paren-balance rule from firing. That mangled 10.72% of URLs in real traffic
    against 0.14% lost to the container bugs, and left 116 of 4,893 live rows
    unable to ever resolve a title. Lengthening the trim set is not the fix:
    `*` and `_` are legal URL characters (RFC 3986), so trimming them corrupts
    real URLs. Only a parse can tell markdown punctuation from URL data.

    Dedups preserving order. A link destination is taken exactly as the parser
    reports it; only a bare URL recovered from prose is trimmed, and then only
    of sentence punctuation, which is genuinely ambiguous in a way markdown is
    not.
    """
    seen: list[str] = []
    seen_set: set[str] = set()

    def emit(url: str) -> None:
        if url and url not in seen_set:
            seen.append(url)
            seen_set.add(url)

    for token in _MD.parse(text):
        # Only inline tokens carry citable text. A fence, an indented code block
        # and an HTML block are block-level and simply never appear here.
        if token.type != "inline":
            continue
        in_link = 0
        # Running prose is read as ONE text, emphasis markup included, and the
        # markup's offsets travel with it: the parse may split a URL's own
        # "__" into emphasis, but only it can say which "**" after a URL is
        # markdown. Anything that is not prose ends the run.
        prose: list[str] = []
        markup: set[int] = set()
        width = 0

        def flush() -> None:
            nonlocal width
            for url in _prose_urls("".join(prose), frozenset(markup)):
                emit(url)
            prose.clear()
            markup.clear()
            width = 0

        for child in token.children or []:
            if child.type == "text" and not in_link:
                # Inside a link the label is decoration — `[displayed](cited)`
                # cites only the destination, which link_open already emitted.
                piece = strip_ansi(child.content)
                prose.append(piece)
                width += len(piece)
                continue
            if child.type in _EMPHASIS and not in_link:
                prose.append(child.markup)
                markup.update(range(width, width + len(child.markup)))
                width += len(child.markup)
                continue
            if child.type in ("softbreak", "hardbreak") and not in_link:
                prose.append("\n")
                width += 1
                continue
            flush()
            if child.type == "link_open":
                in_link += 1
                href = child.attrGet("href") or ""
                if href.lower().startswith(("http://", "https://")):
                    if _destination_is_citable(href):
                        emit(href)
            elif child.type == "link_close":
                in_link = max(0, in_link - 1)
            elif child.type == "image":
                # A badge or screenshot is a page asset, not a cited source, and
                # its alt text is not prose that cites anything either.
                continue
            elif child.type == "html_inline":
                # An anchor RENDERS as a hyperlink, so it cites a source; it is
                # not a literal the way a code span is. Only the href is taken —
                # the tag's other attributes are markup, not citations.
                for anchor in _HTML_HREF_RE.finditer(child.content):
                    quoted = anchor.group(1) if anchor.group(1) is not None else anchor.group(2)
                    href = _decode_references(quoted)
                    if href.lower().startswith(("http://", "https://")):
                        if _destination_is_citable(href):
                            emit(href)
            elif child.type in _UNCITED_INLINE:
                continue
        flush()
    return seen


def _decode_references(value: str) -> str:
    """An anchor's href with its character references decoded, as a link destination is.

    Kept literal, "&amp;" names a query field "amp;b" that nobody cited, and the
    same source written as an anchor and as a markdown link becomes two rows. So
    the value is decoded -- but by the rule a link destination is decoded by
    (`_parse_link_destination`), which needs the ";" and keeps a reference that
    spells a URL delimiter. `html.unescape` was used first and also decodes a
    legacy reference without one, so "&region=us" became "®ion=us": a
    corruption of exactly the field it was decoding.
    """
    return _REFERENCE_RE.sub(
        lambda m: (
            m.group(0)
            if _is_kept_reference(m.group(0), m.group(1))
            else replaceEntityPattern(m.group(0), m.group(1))
        ),
        value,
    )


def _ipv6_stand_in(length: int) -> str:
    """A plain hostname exactly `length` characters long, labels under 64."""
    name = ("x" * 62 + ".") * (length // 63 + 1)
    name = name[:length]
    return name[:-1] + "x" if name.endswith(".") else name


def _linkify_view(text: str) -> str:
    """`text` as linkify should see it: same length, same characters outside hosts.

    linkify does not recognise a bracketed IPv6 host, and it ends a match at a
    fully qualified host's root dot. Both used to be worked around beside it, and
    the IPv6 workaround decided the URL's END with a character class -- the
    approach the header above records shipping three silent corruptions, which
    all survived in that branch: an ideographic or thin space let the next word
    in, a curly, angle or corner closing quote was absorbed, and a template
    brace or an unbalanced "(" was cut at instead of refused.

    So nothing decides an extent here. Each such host is replaced by a plain name
    of the SAME LENGTH, linkify draws every boundary by its one set of rules, and
    the caller slices the ORIGINAL text at the offsets it returns. Every later
    step trims only from the end and stops before a host, so the original's
    brackets and dot are never trimmed.
    """
    text = _IPV6_HOST_RE.sub(lambda m: _ipv6_stand_in(len(m.group(0))), text)
    return _FQDN_DOT_RE.sub(lambda m: m.group(0)[:-1] + "x", text)


def bare_urls(text: str) -> list[str]:
    """Every URL this text CITES in prose, in order, with its extent decided by linkify.

    linkify runs over `_linkify_view(text)`, in which a bracketed IPv6 host (a
    form linkify cannot see at all) and a fully qualified host's root dot (which
    linkify ends a match at) are stood in for by plain names of the same length.
    Each match is then sliced out of the ORIGINAL text at the same offsets, so
    nothing is re-encoded, and put through three steps that linkify does not do:
    a paired closing quote is dropped, sentence punctuation is trimmed, and the
    result must pass the URI grammar or it is discarded rather than stored.
    """
    return _prose_urls(strip_ansi(text), frozenset())


def _prose_urls(text: str, markup: frozenset[int]) -> list[str]:
    """`bare_urls` over text whose offsets in `markup` are emphasis delimiters.

    A delimiter inside a URL is URL data the parse misread ("__init__"); one
    the URL would END on is markdown's ("**https://…**"), and is trimmed with
    the sentence punctuation around it.

    To linkify every delimiter reads as "*": "_" is a word character to it, so
    "_https://…_" (italic) matched nothing at all. Same length, and the URL is
    sliced from `text`, so what is stored is what was written.
    """
    found: list[str] = []
    scan = _linkify_view(text)
    if markup:
        scan = "".join("*" if i in markup else ch for i, ch in enumerate(scan))

    for match in _LINKIFY.match(scan) or []:
        raw = scan[match.index : match.last_index]
        if not raw.lower().startswith(("http://", "https://")):
            continue
        # A brace touching the boundary means linkify stopped INSIDE a template,
        # so the match is a prefix of a literal rather than an address. Keeping
        # it would store "https://example.org/path" out of "…/path}suffix" — a
        # shorter URL that resolves and that nobody cited. This is deliberately
        # about braces and not about closers in general: an unmatched "]" or
        # quote proves nothing, which is why the old unconditional closer list
        # was wrong, but a brace is never URL data in any position.
        if _TEMPLATE_RE.match(scan[match.last_index : match.last_index + 1] or ""):
            continue
        # Same reasoning, different character. linkify balances parentheses, so
        # a URL holding an UNBALANCED "(" is cut at it — and "(" is a legal
        # sub-delimiter, so what gets stored is a silent truncation that often
        # still resolves. The corpus has one:
        # ".../File:Hericium_erinaceus_(Bearded_Tooth..." was stored as
        # ".../File:Hericium_erinaceus_". A prefix of an address is not the
        # address, and inventing one is the harm the template rule exists to
        # stop. Note this fires only when "(" IMMEDIATELY follows the match:
        # "see (https://example.org/foo)" ends on a space and is untouched.
        if scan[match.last_index : match.last_index + 1] == "(":
            continue
        # Same reasoning again: a match linkify may have stopped at its scan cap
        # is a prefix of whatever address runs on past it. Such a URL is refused
        # rather than cut to the part that fit; a markdown link's destination
        # is the parser's extent, not linkify's, and is taken whole at any length.
        if _linkify_window_ran_out(scan, match):
            continue
        raw = _strip_paired_closer(scan, match.index, raw)
        raw = _trim_prose_url(strip_illegal_tail(raw))
        while raw and match.index + len(raw) - 1 in markup:
            raw = _trim_prose_url(strip_illegal_tail(raw[:-1]))
        # Each step above only shortened `raw` from the end, so the address is
        # the original text over the same span.
        url = text[match.index : match.index + len(raw)]
        if is_storable_url(url):
            found.append(url)
    return found


def _linkify_window_ran_out(scan: str, match) -> bool:
    """True when linkify's scan window closed before this URL is known to end.

    linkify (2.2.1 on) matches only the `_LINKIFY_SCAN_CAP` characters after the
    scheme's colon. A longer address comes back as the part that fit, or less
    when the cut falls in punctuation linkify then trims, so the match's own
    length cannot tell a cut from an address that ended. The text can: an
    address that ended is followed by whitespace before the window closes,
    unless the window already reaches the end of the text. The same window is
    applied to 2.2.0, which has none, so either version cites the same URLs.
    It errs towards refusing: a URL followed by a window's worth of text with
    no whitespace in it is refused too, which stores nothing rather than a guess.
    """
    window_end = match.index + len(match.schema) + _LINKIFY_SCAN_CAP
    if window_end >= len(scan):
        return False
    return _WHITESPACE_RE.search(scan, match.last_index, window_end + 1) is None


def strip_illegal_tail(url: str) -> str:
    """Drop trailing characters the URI grammar does not permit unencoded.

    linkify decides where the run of URL-ish text ends; it does not promise that
    every character in it is legal. A pipe from a table cell or a stray backtick
    can survive at the end, and those are punctuation, not address. Only the TAIL
    is touched — an illegal character in the middle means the whole thing is a
    literal, which is_storable_url() then refuses outright rather than truncating
    into an address nobody cited.
    """
    while url and _URL_CHAR_RE.match(url[-1]) is None:
        url = url[:-1]
    return url


_VCS_REQUIREMENT_RE = re.compile(r"\.git@[^/]+$")


def is_vcs_requirement(url: str) -> bool:
    """True when this is an install specifier rather than a web address.

    `https://github.com/owner/repo.git@<ref>` is what a person pastes from a
    `pip install git+...` line. It names a real repository at a real commit, but
    it is not a page: fetching it 404s because the PATH is wrong, not because
    anything is missing. Stamping such a row `gone` reports link rot about a
    repository that is very much alive.

    Deliberately NOT repaired into the repo root. Stripping `.git@<ref>` would
    produce an address that resolves, but it is not the one that was cited --
    the commit pin is the whole point of a requirement line, and inventing a
    different URL that happens to work is the same error as appending a closing
    paren. `malformed` says the true thing: we never asked a well-formed
    question, so we learned nothing about the source.
    """
    return bool(_VCS_REQUIREMENT_RE.search(url))


def unbalanced_brackets(url: str) -> bool:
    """True when this address's parentheses or square brackets do not balance.

    A stored URL that fails this is very likely a PREFIX of the one that was
    cited, not the address itself. Until 2026-08-21 the tokenizer was a
    character blacklist -- `[^\\s<>"\'`\\)\\]]+` -- so every cited URL holding a
    legal `)` or `]` was written to the index cut off at it. 34 live rows are
    still in that state, and `snapshot` was stamping them `gone`: an affirmative
    claim that a source no longer exists, manufactured out of our own damage.

    Depth is counted, not merely paired. A closer standing before its opener is
    damage too, and a rule that only compared totals would call "…/a)b(c" clean.

    Percent-encoded octets are not brackets, so `%28` is correctly ignored --
    only literal characters are counted.

    This is a SUSPICION and not a proof, deliberately. `(` is a legal
    sub-delimiter, so "https://example.org/a(b" is a real address that this
    calls suspect. That error costs one downgraded claim about one source. The
    opposite error prints link rot that never happened, which is the exact
    finding this tool exists to report truthfully.
    """
    for opener, closer in (("(", ")"), ("[", "]")):
        depth = 0
        for ch in url:
            if ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth < 0:
                    return True
        if depth != 0:
            return True
    return False


def _strip_paired_closer(text: str, index: int, url: str) -> str:
    """Drop a closing quote whose OPENER sits immediately before the match.

    Pairing is the whole test. An unmatched quote or bracket is not evidence
    that a URL ended — treating one as evidence unconditionally is what made
    "https://example.org/path}suffix" resolve to the prefix. But when the text
    reads 'https://…/People\'s_Republic_of_China', the leading quote proves the
    trailing one is syntax, and the apostrophe in the middle is data.
    """
    opener = text[index - 1] if index > 0 else ""
    closer = _QUOTE_PAIRS.get(opener)
    if closer and url.endswith(closer) and len(url) > 1:
        return url[:-1]
    return url


def is_storable_url(url: str) -> bool:
    """True when this is an address worth keeping, by the URI grammar.

    Capture and repair both ask this, which is the point: repair used to emit
    URLs the tokenizer would have rejected, so a "successful" repair could store
    something capture would never have accepted.

    A brace is refused outright rather than trimmed. It means a template, and
    cutting "…/download/{ID}.pdb" at the brace manufactures "…/download/" — a
    real, fetchable directory that acquires a genuine title and reads as a
    citation nobody made. Loud absence beats quiet invention.
    """
    if not url.lower().startswith(("http://", "https://")):
        return False
    if _TEMPLATE_RE.search(url):
        return False
    if not _has_usable_authority(url):
        return False
    rest = url.split("://", 1)[1]
    if not rest:
        return False
    # The IPv6 form carries the only brackets a URL may hold unencoded.
    if rest.startswith("["):
        rest = rest.partition("]")[2]
    return not any(_URL_CHAR_RE.match(ch) is None for ch in rest)


def _has_usable_authority(url: str) -> bool:
    """Whether the authority parses at all.

    `urlsplit().port` RAISES for a port outside 0-65535 rather than returning
    None. capture canonicalises before its per-URL guard, so one such link —
    "[bad](https://example.com:99999/path)" — aborted the whole message and took
    every real citation in that turn with it. Asking the question here turns a
    thrown exception into an ordinary refusal of one URL.
    """
    parts = split_url(url)
    if parts is None:
        return False
    try:
        parts.port
    except ValueError:
        return False
    return True


def split_url(url: str) -> SplitResult | None:
    """`urlsplit`, or None when the authority cannot be parsed at all.

    `urlsplit` itself RAISES "Invalid IPv6 URL" on an unbalanced or non-IPv6
    bracket, before any attribute is read. Every predicate in this module
    promises an answer, and `is_excluded`, `site_of` and `retire.classify` each
    called `urlsplit` bare, so "https://[::1" -- a string this library once
    stored for every IPv6 URL -- raised out of all three (#53): out of the
    capture loop, costing the whole message, and out of `document_disowns` on a
    fetched page's `<base href>`. A caller that splits a URL it did not build
    goes through here and decides what "no authority" means for its question.
    """
    try:
        return urlsplit(url)
    except ValueError:
        return None


def _destination_is_citable(href: str) -> bool:
    """Whether a parser-supplied link destination may be stored.

    A destination does NOT arrive the way prose does: CommonMark percent-encodes
    it, so "{ID}" reaches us as "%7BID%7D" and the template rule — which looks
    for a literal brace — sees nothing wrong. That is how
    "files.rcsb.org/download/%7BID%7D.pdb" entered the live library: a fetchable
    directory listing nobody cited, stored while every guard reported success.

    So the brace test is applied to the DECODED form, and the ordinary grammar
    test to the destination as written.
    """
    if _TEMPLATE_RE.search(unquote(href)):
        return False
    return is_storable_url(href)


def _trim_prose_url(url: str) -> str:
    """Strip sentence punctuation from a URL recovered from running prose.

    Applies ONLY to bare URLs in text. A link destination arrives with its
    extent already decided by the parser, and trimming it would corrupt a
    destination that legitimately ends in one of these characters.
    """
    # One loop for both rules. Run one after the other, whichever went second
    # left the other's character behind: "…/A.)" came out as "…/A.".
    opens, closes = url.count("("), url.count(")")
    while url:
        if url[-1] in TRAILING_PUNCT:
            url = url[:-1]
        elif url[-1] == ")" and opens < closes:
            url = url[:-1]
            closes -= 1
        else:
            break
    return url


def _is_reserved_name(host: str) -> bool:
    """True for a name the standards reserve, so it can never be a real source.

    Matches on label boundaries, never as a substring: "myexample.com" and
    "example.com.evil.co" are ordinary registrable hosts and must survive.
    """
    if host.rpartition(".")[2] in RESERVED_TLDS:
        return True
    return any(host == name or host.endswith(f".{name}") for name in RESERVED_DOMAINS)


def _is_real_hostname(host: str) -> bool:
    """True when `host` is something a resolver could actually look up.

    A display ellipsis reached the library as `https://\u2026` and then raised
    "Invalid IDNA hostname" on every fetch for the rest of its life. IDNA is the
    right test rather than a character whitelist, because it is what the HTTP
    client itself applies — and it keeps genuine internationalised domains
    (m\u00fcnchen.de) which a naive ASCII rule would wrongly drop.
    """
    try:
        idna.encode(host, uts46=True)
    except Exception:
        return _ASCII_HOST_RE.fullmatch(host) is not None
    return True


# A DOI is a registrant prefix "10." plus four or more digits, then "/", then a
# suffix that must not be empty. Anything else on doi.org names no document.
DOI_PATH_RE = re.compile(r"^10\.\d{4,9}/\S+\Z")

# The hosts that resolve a DOI. ONE definition: the title resolver and the DOI
# gate each kept their own list, and this one was shorter, so a malformed
# `www.doi.org/10.x` was captured and then resolved (0.61.0).
DOI_HOSTS = frozenset({"doi.org", "dx.doi.org", "www.doi.org"})


def _is_asset_path(path: str) -> bool:
    """True when the path points at an asset rather than a page.

    Tests the path alone, so a query string like `?ref=x.css` cannot smuggle an
    extension past the check.
    """
    if PAGE_PATH_RE.search(path):
        return False
    return path.lower().endswith(ASSET_EXTENSIONS)


def _is_malformed_doi(host: str, path: str) -> bool:
    """A doi.org URL whose path is not a DOI identifies no document.

    The live library held four: `10.1/ABC` and `10.x` (placeholders someone
    typed in prose), `GSE12345` (a GEO accession given a doi.org prefix by
    mistake), and a bare `…` — an ellipsis the extractor lifted out of truncated
    text and stored as a source.

    The syntax is the whole check and it is not a guess: a DOI is a registrant
    prefix `10.` followed by four or more digits, then `/`, then a suffix. This
    rejects only strings that cannot be a DOI at all, so it never has to ask
    whether a well-formed one resolves — `doi.org` answers that, and a valid DOI
    that 404s is a dead source rather than a malformed one.
    """
    if host not in DOI_HOSTS:
        return False
    return not DOI_PATH_RE.match((path or "").lstrip("/"))


def is_excluded(url: str) -> bool:
    """Drop localhost, tailnet, private-IP, reserved-name, infrastructure and asset URLs."""
    parts = split_url(url)
    if parts is None:
        return True  # no authority a client could parse: no host, as below
    # "localhost." is the fully qualified spelling of "localhost": the same name
    # to a resolver. Compared literally, one trailing dot walked a tailnet host,
    # a reserved name, a private IP and every other rule below past capture.
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return True
    if host in EXCLUDE_HOSTS_EXACT or host in EXCLUDE_INFRA_HOSTS:
        return True
    if host.endswith(TS_NET_SUFFIX):
        return True
    if _is_reserved_name(host):
        return True
    if _is_asset_path(parts.path or ""):
        return True
    if _is_malformed_doi(host, parts.path or ""):
        return True
    ip = parse_ip_literal(host)
    if ip is None:
        # Not an address, so it has to be a name a resolver could look up —
        # and a name with no dot in it can only be looked up from inside a
        # network that already knows it, so it cannot identify a document
        # anyone else can read. 19 rows in the live index had one and not one
        # was a source: "prometheus:9090", "homelab:3000", Ollama on
        # "host:11434", a machine name, and this project's own test fixtures.
        #
        # This runs AFTER the IP literal is ruled out, deliberately. A bracketed
        # IPv6 host has no dot either, and catching it here would exclude every
        # IPv6 URL — the same damage as the "]" truncation that once stored them
        # all as an unparseable "https://[::1".
        if "." not in host:
            return True
        return not _is_real_hostname(host)
    return is_unsafe_address(ip)


def parse_ip_literal(host: str) -> IPAddress | None:
    """Parse a host as an IP in any notation a resolver would accept, else None.

    `ipaddress.ip_address` only understands the dotted-quad spelling, but
    `inet_aton` — and therefore every HTTP client — also accepts decimal, hex,
    octal and short forms. `2130706433`, `0x7f000001`, `017700000001` and
    `127.1` are all 127.0.0.1, and all four used to sail past a check that only
    knew what loopback looks like written out.
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except (OSError, ValueError):
        # OSError: not an address. ValueError: an embedded NUL, which `inet_aton`
        # refuses before parsing -- also not an address. AddressValueError is a
        # ValueError, so it is covered.
        return None


def is_unsafe_address(ip: IPAddress) -> bool:
    """True for any address a fetch must never reach.

    Deliberately broader than "private": link-local carries the cloud metadata
    endpoint, and reserved/unspecified ranges have no business being a source.
    """
    # An IPv4-mapped address IS its IPv4 half, so it is judged as that alone.
    # Asked of the IPv6 form, the answer depended on the interpreter: before
    # CPython 3.11.10 `::ffff:0:0/96` sat inside the reserved `::/8`, so
    # `::ffff:8.8.8.8` was unsafe on one Python and a source on the next.
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return is_unsafe_address(mapped)
    if (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return True
    return any(ip in net for net in PRIVATE_RANGES)


# --- is this response the resource we asked for? ------------------------------

# How much of the head to keep for the document's own declaration of what it is.
# `<base>` is a head element, so this is generous; it is bounded for the reason
# bodies are streamed at all, which is that page size must not become memory.
HEAD_SNIFF_BYTES = 65_536

# `<base href=...>`. The document's own statement of the address its relative
# links resolve against -- the mechanism HTML provides for saying "this is where
# I am", and therefore evidence rather than a sniff of page text.
#
# Evidence only when it IS an element. A base tag inside a comment, a script
# string, a stylesheet or an inert <template> states nothing, and reading it
# manufactured a refusal of a page that was served perfectly well. The scan
# below steps over those by position, so it stays linear in the head however
# many unclosed openers a hostile page carries.
_HEAD_TOKEN = re.compile(rb"<!--|<(script|style|template)(?=[\s/>])|<base(?=[\s/>])", re.I)
_RAW_TEXT_END = {
    name: re.compile(rb"</" + name + rb"\s*>", re.I) for name in (b"script", b"style", b"template")
}
# Inside a tag, the next thing that matters: its closing ">", or a quoted value
# (which may itself hold a ">").
_TAG_STOP = re.compile(rb""">|=\s*(["'])""")


def _tag_end(head: bytes, start: int) -> int:
    """Index of the ">" closing the tag that runs from `start`, or -1 if it never closes.

    A quoted attribute value may hold a literal ">", so a plain search for the
    first one cut `<base href="https://x/?a=1>2">` short and lost its href.
    Each quoted value is stepped over whole; the scan only moves forward.
    """
    pos = start
    while (stop := _TAG_STOP.search(head, pos)) is not None:
        if stop.group(1) is None:
            return stop.start()
        close = head.find(stop.group(1), stop.end())
        if close < 0:
            return -1
        pos = close + 1
    return -1


_BASE_HREF_ATTR = re.compile(rb"""\shref\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)


def site_of(url: str) -> str:
    """The registrable-ish site of a URL, for "is this the same place".

    Last two labels. Crude on multi-label suffixes -- `a.co.uk` and `b.co.uk`
    both reduce to `co.uk` -- and that is the direction to be crude in: it can
    only make two different sites look like ONE, which MISSES a challenge. The
    opposite error would manufacture a refusal for a page that was served
    perfectly well, and manufacturing findings is the one thing this tool must
    not do.

    An unparseable authority is no site, "": the caller's `not theirs` reads it
    as no claim, which is the same crude direction.

    The HOST, not the authority. Cutting `netloc` at its first colon read
    `user:pw@fixturehost.org` as the site "user", so a page answered at such an
    address disowned its own same-site `<base href>` -- the manufactured refusal
    above -- and cut every IPv6 literal to "[2606", so two different addresses
    looked like one site.
    """
    parts = split_url(url)
    if parts is None:
        return ""
    host = parts.hostname or ""
    # An address is not a name: its last two "labels" are its last two octets,
    # which made 192.168.5.1 and 10.3.5.1 -- or the same two written as
    # IPv4-mapped IPv6 -- one site "5.1". An IP literal is its own site.
    if parse_ip_literal(host) is not None:
        return host
    labels = [x for x in host.split(".") if x]
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def declared_base(head: bytes) -> str:
    """The address this document declares as its own, or "" for none.

    Empty is the overwhelming majority: of 40 pages sampled across 40 hosts from
    rows that had hashed successfully, 37 carried no `<base>` at all.
    """
    pos = 0
    while (token := _HEAD_TOKEN.search(head, pos)) is not None:
        if token.group(0).startswith(b"<!--"):
            end = head.find(b"-->", token.end())
            if end < 0:
                return ""  # an unterminated comment runs to the end of the input
            pos = end + 3
        elif token.group(1):
            close = _RAW_TEXT_END[token.group(1).lower()].search(head, token.end())
            if close is None:
                return ""  # so does an unterminated script, style or template
            pos = close.end()
        else:
            end = _tag_end(head, token.end())
            if end < 0:
                return ""  # a tag cut off by the end of the input is no element
            # HTML takes the first base element that HAS an href; a target-only
            # base does not stop the search.
            href = _BASE_HREF_ATTR.search(head, token.end(), end)
            if href is not None:
                value = href.group(1) if href.group(1) is not None else href.group(2)
                return value.decode("utf-8", "replace").strip()
            pos = end + 1
    return ""


def document_disowns(head: bytes, answered_by: str) -> str:
    """The foreign address this document claims to be, or "" if it claims none.

    ONE function, imported by every reader of a response body, because this rule
    is needed at two call sites already -- the hasher and the title fetcher --
    and "one rule kept in two places" is the defect class that has shipped five
    times in this repository against zero caused by a missing check.

    A bot challenge served with HTTP 200 sets
    `<base href="https://www.google.com/recaptcha/challengepage/">`, which is the
    document stating it is not the resource. False-positive rate measured before
    this was written: 40 pages, 40 hosts, one cross-origin base, and that one
    was a challenge. 0/40 is a bound, not a proof of zero.
    """
    declared = declared_base(head)
    if not declared:
        return ""
    mine, theirs = site_of(answered_by), site_of(declared)
    if not theirs or theirs == mine:
        return ""
    return declared


# The largest access gate measured is 614 visible characters, over 51 live
# re-fetches on 2026-09-03. 800 sits above it with room to spare.
#
# This threshold does NOT separate gates from resources on its own, and the
# first version of this comment wrongly said it did. A 45-URL control sample of
# rows that had hashed successfully found 19 REAL pages under 800 characters --
# GitHub issues and pull requests run 351-689 because GitHub renders through
# JavaScript, and a Nature article measured 274. What keeps those safe is that
# they are hundreds of kilobytes and are never read whole, so no verdict is
# ever formed about them (see `document_is_a_gate`).
#
# Nor does size separate them on its own: bioconductor serves a real package
# page in 29 KB, SMALLER than the 51 KB Hugging Face login wall, and it carries
# 4,832 characters. Only the two conditions together do the work.
MIN_RESOURCE_TEXT_CHARS = 800

_NON_PROSE = ("script", "style", "noscript", "template")


def visible_text_chars(body: bytes) -> int:
    """Characters of rendered prose in a document, ignoring code and markup.

    Byte length cannot stand in for this and the difference is not marginal: a
    Hugging Face login wall is 51 KB against a 42 KB arXiv abstract, so the
    GATE is the larger document. What separates them is that 51 KB is almost
    entirely JavaScript wrapping 557 characters of prose.
    """
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(list(_NON_PROSE)):
        tag.decompose()
    return len(soup.get_text(" ", strip=True))


def document_is_a_gate(body: bytes) -> bool:
    """Whether a COMPLETE document carries too little prose to be a resource.

    ONE function, beside `document_disowns`, because that is where a reader
    looks for "are these bytes the thing we asked for" -- and a rule kept in
    two places is the defect class that has shipped five times here against
    zero caused by a missing check.

    THE CALLER MUST HAVE READ THE WHOLE DOCUMENT, and that is not merely a
    correctness detail -- it is half the discriminator. A response cut off at a
    byte budget has only the prose that arrived, so judging it would make the
    verdict a function of network speed. It is also what protects the 19 real
    low-prose pages in the control sample: they are large, so they are never
    read whole and never judged. `_fetch_title_raw` tracks this and declines to
    ask.

    Measured false positives among pages this rule would actually JUDGE: 0 of
    2 real pages in a 45-URL control sample (the third judged page was a Reddit
    shell, correctly refused). n=2 is a weak bound and is stated as one.

    Used by the TITLE path only. The hasher is deliberately unchanged: for an
    anonymous requester the login page genuinely is what the address serves,
    and recording its bytes is a true statement about our view, whereas
    storing its <title> as a citation's name is a false one about the source.
    """
    return visible_text_chars(body) < MIN_RESOURCE_TEXT_CHARS

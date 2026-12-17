"""Ask whether a captured DOI is what it claims to be, and whether it stands.

A provenance library records what was consulted. It does not, on its own, notice
that one of those sources was retracted six months ago, or that the DOI points at
a different paper than the text around it implied. That is the failure a citation
audit exists to catch, and it is worth catching on the way in rather than at
submission.

`ghostcite` already does the hard part — CrossRef byline cross-check, a
Retraction Watch snapshot, optional PubMed/OpenAlex corroboration — and it is
audited. So this shells out to it rather than reimplementing a byline gate:
a second implementation of a check like this is a second thing to be wrong.

Unattended, like every other pass that touches the network in bulk. The Stop
hook never runs this.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass, field
from urllib.parse import unquote

from .title_fetcher import _PREPRINT_DOI_RE
from .url_processing import DOI_HOSTS, split_url

logger = logging.getLogger(__name__)

# The doi.org forms capture actually stores. The DOI is the path: a `?` or `#`
# in a doi.org URL starts its query or fragment, never the DOI, because a DOI
# that contains one is percent-encoded in URL form.
_DOI_URL_RE = re.compile(
    r"^https?://(?:"
    + "|".join(re.escape(h) for h in sorted(DOI_HOSTS))
    + r")/(10\.\d{4,9}/[^\s?#]+)(?:[?#]\S*)?$",
    re.IGNORECASE,
)

# bioRxiv/medRxiv carry the DOI in the path, followed by a version (`v1`,
# `v2.full.pdf`) that is not part of it. The title resolver learned that live
# (the versioned form 404s at doi.org) and owns the rule; this reads it rather
# than keep a second copy, which is how the version stayed in here.
_PREPRINT_HOSTS = ("biorxiv.org", "medrxiv.org")


def _is_preprint_host(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in _PREPRINT_HOSTS)


def _decoded(doi: str) -> str:
    """The DOI a URL path spells, percent-decoding undone.

    ghostcite quotes the DOI it is given, so an encoded `%28SICI%29` reached
    CrossRef as `%2528SICI%2529`: a DOI that does not exist. A decoding that
    would put whitespace or a control character in the DOI is not applied --
    ghostcite reads one DOI per line, and a decoded line break would submit a
    DOI nobody cited. Left as spelled, it is reported as unresolvable instead.
    So is an encoding that is not UTF-8, rather than decoded to U+FFFD.
    """
    try:
        plain = unquote(doi, errors="strict")
    except UnicodeDecodeError:
        return doi
    return plain if _is_one_line(plain) else doi


def _is_one_line(text: str) -> bool:
    """True when `text` is one DOI-shaped token: printable, no whitespace."""
    return bool(text) and text.isprintable() and not any(ch.isspace() for ch in text)


def _is_line(text: str) -> bool:
    """True when `text` is exactly one non-empty line as ghostcite splits stdin.

    `str.splitlines` is what ghostcite calls, so its separators (`\x85`,
    `\u2028` and the rest, not only `\n`) are the ones that count.
    """
    return text.splitlines() == [text]


def doi_of(url: str) -> str | None:
    """The DOI a captured URL carries, or None.

    Only doi.org URLs and the preprint hosts that embed a DOI in the path. A
    guess wider than that would send arbitrary path fragments to CrossRef and
    report whatever came back as a finding about a source nobody cited.
    """
    match = _DOI_URL_RE.match(url)
    if match:
        return _decoded(match.group(1))
    parts = split_url(url)
    if parts is None or parts.scheme.lower() not in ("http", "https"):
        return None
    if _is_preprint_host((parts.hostname or "").lower()):
        embedded = _PREPRINT_DOI_RE.search(parts.path)
        if embedded:
            return embedded.group(1)
    return None


@dataclass
class GateResult:
    submitted: int = 0
    checked: int = 0
    # As ghostcite sent them; `_finding_fields` reads each one.
    findings: list = field(default_factory=list)
    retraction_source: str = ""
    # Set when ghostcite could not be run at all, so an empty findings list is
    # never mistaken for a clean bill of health.
    unavailable: str = ""


def run_ghostcite(dois: list[str], *, runner=subprocess.run, max_rps: float = 2.0) -> GateResult:
    """Feed DOIs to ghostcite and return its findings.

    `runner` is injected so the tests never touch the network. An empty findings
    list means "checked and clean" ONLY when `unavailable` is empty -- a missing
    binary and a clean corpus are otherwise the same output, which is the shape
    that turns a broken check into a silent pass.
    """
    result = GateResult(submitted=len(dois))
    # ghostcite reads one DOI per line and counts `with_doi` per line it
    # parsed, so one item spanning two lines was two DOIs: enough to cover an
    # item that was never checked. An item that is not one line is not sent,
    # and stays in `submitted`, so it is reported as NOT checked.
    sendable = [doi for doi in dois if _is_line(doi)]
    if len(sendable) < len(dois):
        logger.warning("doi_gate: %d DOI(s) are not one line; not sent", len(dois) - len(sendable))
    if not sendable:
        return result
    try:
        proc = runner(
            [
                "ghostcite",
                "--format",
                "doi",
                "--json",
                "--max-rps",
                str(max_rps),
                "-",
            ],
            input="\n".join(sendable),
            capture_output=True,
            text=True,
            timeout=600,
        )
    except FileNotFoundError:
        result.unavailable = "ghostcite is not installed (pipx install ghostcite)"
        return result
    except Exception as e:  # a timeout, a killed process
        result.unavailable = f"ghostcite could not be run: {e}"
        return result

    if not (proc.stdout or "").strip():
        result.unavailable = (
            f"ghostcite produced no output (exit {proc.returncode}): "
            f"{(proc.stderr or '').strip()[:200]}"
        )
        return result
    try:
        payload = json.loads(proc.stdout)
    except (ValueError, RecursionError):  # RecursionError: nesting past the limit
        result.unavailable = "ghostcite output was not JSON"
        return result

    # ghostcite's JSON is another program's output, so its shape is checked here
    # rather than assumed: a list payload, a non-numeric count or a findings
    # object each raised out of this function (#53). A shape this cannot read
    # is "could not check", never an empty findings list, which would read as
    # clean.
    # Only an absent or null field means "no findings". `findings or []` once
    # turned a present but falsy {}, "", 0 or false into a clean empty list.
    findings = payload.get("findings") if isinstance(payload, dict) else None
    if findings is None:
        findings = []
    if not isinstance(payload, dict) or not isinstance(findings, list):
        result.unavailable = "ghostcite output did not have the expected shape"
        return result
    summary = payload.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    result.checked = _count(summary.get("with_doi"))
    result.retraction_source = _text(summary.get("retraction_source") or "")
    result.findings = list(findings)
    # ghostcite exits 0 (clean) or 1 (findings at the fail threshold); 2 is a
    # tool error, and it still prints this JSON: `with_doi` counting every DOI
    # it parsed, `findings` only those it reached before stopping. Read as an
    # answer, a CrossRef outage was a fully checked, clean corpus. The partial
    # findings are kept, because they are real.
    if proc.returncode not in (0, 1):
        result.unavailable = (
            f"ghostcite stopped with exit {proc.returncode}: {(proc.stderr or '').strip()[:200]}"
        )
    return result


def _count(value: object) -> int:
    """ghostcite's `with_doi`, or 0 when it is not a whole number.

    0 is the conservative reading: every submitted DOI is then reported as NOT
    checked, rather than an unreadable count passing for a full one.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def _text(value: object) -> str:
    """A field ghostcite should have sent as a string, as one."""
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except ValueError:  # an int past CPython's 4300-digit str() limit
        return f"<{type(value).__name__} too large to print>"


def _finding_fields(finding: object) -> tuple[str, str, str]:
    """(doi, tier, detail) of one finding, each a string, whatever was sent.

    A finding is printed, never dropped: one ghostcite cannot shape is still a
    finding, and losing it would make a report look cleaner than the corpus.
    `message: 123` and `doi: [""]` each raised out of `format_gate_report`
    (#53), taking every other finding in the run with them.
    """
    if not isinstance(finding, dict):
        return "", "finding", _text(finding)
    doi = _text(finding.get("doi") or "")
    tier = _text(finding.get("tier") or finding.get("kind") or "finding")
    detail = _text(finding.get("message") or finding.get("detail") or "")
    return doi, tier, detail


def _printable(text: str) -> str:
    """`text` with every character that is not printable escaped.

    The report is line-oriented and goes to a terminal. A finding quotes
    CrossRef metadata that whoever registered the DOI wrote, so a raw line
    break could forge a summary line and an escape sequence reached the
    terminal. Printable text outside ASCII (an author's name) is kept as is.
    """
    if text.isprintable():
        return text
    return "".join(ch if ch.isprintable() else ascii(ch)[1:-1] for ch in text)


def _finding_lines(findings: list, by_url: dict[str, str]) -> list[str]:
    # ghostcite lowercases every DOI it reads, so its findings name
    # `10.1038/nature12373` for a library item stored as `.../NATURE12373`.
    # DOIs are case-insensitive; an exact match still wins, then the first
    # spelling of the folded form, as `verify-dois` builds `by_url`.
    folded: dict[str, str] = {}
    for key, url in by_url.items():
        folded.setdefault(key.lower(), url)
    lines = []
    for finding in findings:
        doi, tier, detail = _finding_fields(finding)
        item = by_url[doi] if doi in by_url else folded.get(doi.lower(), doi)
        lines.append(f"  [{_printable(tier)}] {_printable(item)}")
        if detail:
            lines.append(f"          {_printable(detail[:200])}")
    return lines


def format_gate_report(result: GateResult, *, by_url: dict[str, str]) -> list[str]:
    """`by_url` maps DOI -> the captured URL, so a finding names a library item."""
    if result.unavailable:
        # Findings ghostcite reached before it stopped are still findings.
        return [
            f"could not check: {_printable(result.unavailable)}",
            "No conclusion either way -- this is not a clean result.",
            *_finding_lines(result.findings, by_url),
        ]

    lines = _finding_lines(result.findings, by_url)

    lines.append(f"submitted     : {result.submitted}")
    lines.append(f"checked       : {result.checked}")
    lines.append(f"findings      : {len(result.findings)}")
    if result.submitted and result.checked < result.submitted:
        lines.append(
            f"NOT checked   : {result.submitted - result.checked} "
            f"(ghostcite could not resolve them; they are not clean, just unknown)"
        )
    if result.retraction_source:
        lines.append(f"retraction db : {_printable(result.retraction_source)}")
    return lines

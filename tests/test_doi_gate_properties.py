"""The invariants `doi_gate` promises, held over generated tables.

hypothesis is not a dev dependency here (adding it would touch `uv.lock`), so
each property runs over a table built from a fixed seed: deterministic, so a
failure reproduces, and wide enough to reach the separators, control
characters and shapes that a hand-written list would forget.
"""

from __future__ import annotations

import itertools
import json
import random
import subprocess
from urllib.parse import quote

import pytest

from zotero_capture.doi_gate import (
    GateResult,
    _count,
    _finding_fields,
    _text,
    doi_of,
    format_gate_report,
    run_ghostcite,
)

# Characters chosen to break things: every line separator `str.splitlines`
# knows, C0/C1 controls, bidi and zero-width format characters, URL
# delimiters, and printable text outside ASCII.
_HOSTILE = '\n\r\x0b\x0c\x1c\x1d\x1e\x85  \x00\x1b\x7f\x9b​‮﻿?#%/:@[] \t"<>()é漢🙂'
_PLAIN = "abcdefghijklmnopqrstuvwxyz0123456789.-_;"


def _strings(seed: int, n: int, *, max_len: int = 24) -> list[str]:
    rng = random.Random(seed)
    alphabet = _PLAIN + _HOSTILE
    return ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, max_len))) for _ in range(n)]


# --- doi_of ------------------------------------------------------------------

_HOSTS = [
    "doi.org",
    "dx.doi.org",
    "www.doi.org",
    "DOI.ORG",
    "biorxiv.org",
    "www.biorxiv.org",
    "www.medrxiv.org",
    "evilbiorxiv.org",
    "biorxiv.org.evil.com",
    "example.org",
    "[::1",
    "[::1]",
    "doi.org:8443",
    "user@doi.org",
    "",
]
_PATHS = [
    "",
    "/",
    "/10.1234/abc",
    "/10.1234/ABC",
    "/10.1234/a%2Fb",
    "/10.1234/a%0Ab",
    "/10.1234/a%FF",
    "/10.1/x",
    "/content/10.1101/2020.01.01.900001v1",
    "/content/10.1101/269415v2.full.pdf",
    "/search?term=10.1101/2020.01.01.900001",
    "/#10.1101/2020.01.01.900001",
    "/10.1234/abc?x=1#y",
    "/GSE12345",
]
_URLS = (
    [
        f"{scheme}{host}{path}"
        for scheme, host, path in itertools.product(
            ["https://", "http://", "ftp://", ""], _HOSTS, _PATHS
        )
    ]
    + [f"https://doi.org/10.1234/{s}" for s in _strings(1, 300)]
    + _strings(2, 300, max_len=60)
)


def test_doi_of_is_total_and_returns_only_a_single_line_doi() -> None:
    """Never raises, and anything it returns is a DOI ghostcite can read back
    as one line: `10.<4-9 digits>/` and a suffix with no whitespace in it.

    A raw control character already in the URL's path is passed through as
    spelled (ghostcite reports it as unresolvable; the report escapes it), but
    decoding never introduces one: every non-printable character of the DOI
    is one the URL itself contained."""
    answered = 0
    for url in _URLS:
        doi = doi_of(url)
        if doi is None:
            continue
        answered += 1
        prefix, _, suffix = doi.partition("/")
        assert prefix.startswith("10.") and prefix[3:].isdigit(), url
        assert 4 <= len(prefix) - 3 <= 9 and suffix, url
        assert not any(ch.isspace() for ch in doi), url
        assert doi.splitlines() == [doi], url
        assert all(ch in url for ch in doi if not ch.isprintable()), url
    # The table is not vacuous: over a hundred of its URLs carry a DOI.
    assert answered > 100


def test_doi_of_answers_only_for_doi_and_preprint_hosts() -> None:
    """ "Only doi.org URLs and the preprint hosts that embed a DOI in the path.\""""
    for url in _URLS:
        if doi_of(url) is None:
            continue
        host = url.split("://", 1)[1].lower().split("/", 1)[0]
        assert host in {"doi.org", "dx.doi.org", "www.doi.org"} or any(
            host == h or host.endswith("." + h) for h in ("biorxiv.org", "medrxiv.org")
        ), url


_DOIS = [
    "10.1002/2016jg003520",
    "10.1038/NATURE12373",
    "10.1016/S0140-6736(97)11096-0",
    "10.1002/(SICI)1097-4636(199601)30:1<1::AID-JBM1>3.0.CO;2-X",
    "10.1000/a/b/c",
    "10.1000/100%",
    "10.1000/ü漢",
    "10.1000/q?x#y",
    "10.123456789/x",
]


def test_a_doi_round_trips_through_its_url_form() -> None:
    """Encode a DOI as a doi.org URL the way a browser or publisher would and
    `doi_of` gives back the DOI, not its URL spelling."""
    hosts = ["doi.org", "dx.doi.org", "www.doi.org"]
    for doi, host, safe in itertools.product(_DOIS, hosts, ["/", "/()"]):
        url = f"https://{host}/{quote(doi, safe=safe)}"
        assert doi_of(url) == doi, url


def test_a_preprint_doi_never_carries_its_version() -> None:
    for serial, version, host in itertools.product(
        ["2020.01.01.900001", "2026.02.05.703842", "269415"],
        ["", "v1", "v12", "v2.full", "v1.full.pdf", "v3.supplementary-material", "/full"],
        ["www.biorxiv.org", "biorxiv.org", "www.medrxiv.org"],
    ):
        url = f"https://{host}/content/10.1101/{serial}{version}"
        assert doi_of(url) == f"10.1101/{serial}", url
        # And the query string never supplies one.
        query = f"https://{host}/search?q=10.1101/{serial}{version}"
        assert doi_of(query) is None, query


# --- run_ghostcite -------------------------------------------------------------


def _payloads() -> list[str]:
    shapes: list[object] = [
        {"summary": {"with_doi": 1}, "findings": []},
        {"summary": {"with_doi": 2}, "findings": [{"doi": "10.1/a", "tier": "retraction"}]},
        {"summary": {"with_doi": True}, "findings": []},
        {"summary": {"with_doi": -3}, "findings": []},
        {"summary": {"with_doi": 1.0}, "findings": []},
        {"summary": [], "findings": []},
        {"summary": None},
        {"findings": None},
        {"findings": {}},
        {"findings": "x"},
        {"findings": [None, 1, "s", [], {}]},
        [],
        "s",
        0,
        None,
    ]
    texts = [json.dumps(s) for s in shapes]
    return texts + ["", "   ", "not json", "{", "[" * 50_000, '{"a": NaN}', "\ufeff{}"]


def test_run_ghostcite_never_raises_and_never_passes_a_failed_run() -> None:
    """Whatever ghostcite printed and however it exited: no exception, and a
    result with no `unavailable` only when ghostcite gave one of its two
    answers (exit 0 or 1) in a shape this can read."""
    answered = 0
    for stdout, returncode in itertools.product(_payloads(), [0, 1, 2, -9, 127]):
        case = (stdout[:40], returncode)

        def run(cmd, _out=stdout, _rc=returncode, **kwargs):
            return subprocess.CompletedProcess(cmd, _rc, stdout=_out, stderr="err\n")

        result = run_ghostcite(["10.1/a", "10.1/b"], runner=run)
        assert result.submitted == 2 and result.checked >= 0, case
        assert isinstance(result.findings, list), case
        if not result.unavailable:
            answered += 1
            assert returncode in (0, 1), case
            assert isinstance(json.loads(stdout), dict), case
        body = "\n".join(format_gate_report(result, by_url={}))
        assert ("not a clean result" in body) == bool(result.unavailable), case
    assert answered > 0


def test_what_is_sent_is_one_line_per_sendable_doi() -> None:
    """ghostcite's input has exactly one line per DOI sent, each one a DOI as
    given, so its per-line count can never cover a DOI that was not sent."""
    refused = 0
    for seed in range(40):
        dois = _strings(seed, 6)
        seen: list[str] = []

        def run(cmd, _seen=seen, **kwargs):
            _seen.append(kwargs["input"])
            return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}', stderr="")

        result = run_ghostcite(dois, runner=run)
        sendable = [d for d in dois if d.splitlines() == [d]]
        refused += len(dois) - len(sendable)
        assert result.submitted == len(dois), dois
        if not sendable:
            assert seen == [], dois
            continue
        assert seen[0].splitlines() == sendable, dois
    # The table reaches the rule: some generated items span lines.
    assert refused > 0


def test_a_doi_with_spaces_around_it_is_still_sent() -> None:
    """Positive control for the framing rule: it refuses line breaks, not
    whitespace ghostcite strips itself."""
    seen: list[str] = []

    def run(cmd, **kwargs):
        seen.append(kwargs["input"])
        return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}', stderr="")

    run_ghostcite([" 10.1/a ", "10.1/b\t"], runner=run)
    assert seen == [" 10.1/a \n10.1/b\t"]


@pytest.mark.parametrize(
    "exc",
    [
        FileNotFoundError("ghostcite"),
        PermissionError("denied"),
        subprocess.TimeoutExpired("g", 600),
        OSError("E2BIG"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
    ],
)
def test_a_runner_that_raises_is_could_not_check(exc: Exception) -> None:
    def run(cmd, **kwargs):
        raise exc

    result = run_ghostcite(["10.1/a"], runner=run)
    assert result.unavailable and result.findings == [] and result.checked == 0
    if isinstance(exc, FileNotFoundError):
        assert "not installed" in result.unavailable
    else:
        assert result.unavailable.startswith("ghostcite could not be run")


def test_the_command_line_ghostcite_is_given() -> None:
    """The flags are ghostcite's interface: DOI-list input, JSON out, stdin."""
    seen: list = []

    def run(cmd, **kwargs):
        seen.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}', stderr="")

    run_ghostcite(["10.1/a"], runner=run, max_rps=0.5)
    cmd, kwargs = seen[0]
    assert cmd == ["ghostcite", "--format", "doi", "--json", "--max-rps", "0.5", "-"]
    assert kwargs["text"] is True and kwargs["capture_output"] is True
    assert kwargs["timeout"] == 600


# --- format_gate_report and its field readers ----------------------------------


def _findings(seed: int) -> list[object]:
    rng = random.Random(seed)
    words = _strings(seed, 12)
    out: list[object] = []
    for _ in range(rng.randint(0, 6)):
        kind = rng.randrange(5)
        if kind == 0:
            out.append(
                {"doi": rng.choice(words), "tier": rng.choice(words), "message": rng.choice(words)}
            )
        elif kind == 1:
            out.append({"doi": rng.choice([None, 1, [""], {"a": 1}]), "kind": rng.choice(words)})
        elif kind == 2:
            out.append({"detail": rng.choice(words) * 40})
        elif kind == 3:
            out.append(rng.choice([None, 0, "", rng.choice(words), [rng.choice(words)]]))
        else:
            out.append({})
    return out


@pytest.mark.parametrize("unavailable", ["", "ghostcite stopped with exit 2: a\nb\x1b[0m"])
def test_every_finding_is_printed_once_on_its_own_lines(unavailable: str) -> None:
    """A finding is printed, never dropped, and nothing in one can add a line
    to the report or reach the terminal as a control character."""
    for seed in range(150):
        _check_report(seed, unavailable)


def _check_report(seed: int, unavailable: str) -> None:
    findings = _findings(seed)
    by_url = {w: f"https://doi.org/{w}" for w in _strings(seed + 1000, 4)}
    result = GateResult(submitted=3, checked=seed % 5, findings=findings, unavailable=unavailable)

    lines = format_gate_report(result, by_url=by_url)

    assert all(isinstance(line, str) and line.isprintable() for line in lines), seed
    assert "\n".join(lines).splitlines() == lines, seed
    headers = [line for line in lines if line.startswith("  [")]
    assert len(headers) == len(findings), seed
    details = [line for line in lines if line.startswith("          ")]
    assert all(len(line) <= 10 + 200 * 10 for line in details), seed
    if unavailable:
        assert lines[1] == "No conclusion either way -- this is not a clean result.", seed
        assert not any(line.startswith("submitted") for line in lines), seed
    else:
        assert f"findings      : {len(findings)}" in lines, seed
        not_checked = [line for line in lines if line.startswith("NOT checked")]
        assert bool(not_checked) == (result.checked < result.submitted), seed


def test_finding_fields_are_always_three_strings() -> None:
    for finding in [*_findings(7), *_findings(8), 1, b"x", object()]:
        fields = _finding_fields(finding)
        assert len(fields) == 3 and all(isinstance(f, str) for f in fields), finding


def test_text_survives_an_int_too_large_to_print() -> None:
    import sys

    limit = sys.get_int_max_str_digits()
    if limit == 0:
        pytest.skip("this interpreter has no str() digit limit")
    huge = 10 ** (limit + 10)
    assert _text(huge) == "<int too large to print>"
    # Positive control: an ordinary value is just str()'d.
    assert _text(12) == "12" and _text("s") == "s"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (3, 3),
        (0, 0),
        (-1, 0),
        (True, 0),
        (False, 0),
        (2.0, 0),
        ("3", 0),
        (None, 0),
        ([3], 0),
        (10**30, 10**30),
    ],
)
def test_count_reads_only_a_whole_non_negative_number(value: object, expected: int) -> None:
    assert _count(value) == expected


def test_a_case_folded_match_takes_the_first_spelling() -> None:
    """Two spellings of one DOI in `by_url` (verify-dois keys by exact string):
    a lowercased finding names the first, as verify-dois's "first URL wins"."""
    by_url = {"10.1/ABC": "https://first", "10.1/Abc": "https://second"}
    lines = format_gate_report(GateResult(findings=[{"doi": "10.1/abc"}]), by_url=by_url)
    assert lines[0] == "  [finding] https://first"

"""Correctness review of `doi_gate` (2026-12-15): each test reproduces a defect.

Every case below was run against the unfixed module and seen to fail for the
reason its docstring gives; each carries a positive control that the valid path
still works. ghostcite's behaviour is taken from its own source (0.6.5) and, for
the exit status, from running the real binary with CrossRef unreachable.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from zotero_capture import doi_gate, title_fetcher
from zotero_capture.doi_gate import GateResult, doi_of, format_gate_report, run_ghostcite

REAL = "https://doi.org/10.1002/2016jg003520"


def _runner(stdout: str, *, returncode: int = 0, stderr: str = "", seen: list | None = None):
    def run(cmd, **kwargs):
        if seen is not None:
            seen.append(kwargs.get("input"))
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)

    return run


def _payload(with_doi: int, findings: list) -> str:
    """The shape ghostcite 0.6.5's `render_json` prints."""
    return json.dumps(
        {
            "schema_version": 1,
            "summary": {
                "total": with_doi,
                "with_doi": with_doi,
                "findings": len(findings),
                "retraction_source": "CrossRef live",
            },
            "findings": findings,
        }
    )


def _body(result: GateResult, by_url: dict[str, str] | None = None) -> str:
    return "\n".join(format_gate_report(result, by_url=by_url or {}))


# --- 1. ghostcite's tool-error exit read as a clean corpus -------------------


def test_a_tool_error_exit_is_not_a_clean_result() -> None:
    """ghostcite exits 2 on a tool error ("network down, unparseable input")
    and STILL prints its JSON, with `with_doi` counting every DOI it parsed and
    only the findings it reached before the error. Run for real with CrossRef
    unreachable, 0.6.5 printed `with_doi: 2, findings: []` and exited 2: read
    as "2 submitted, 2 checked, 0 findings", the silent pass this module exists
    to prevent."""
    stderr = "ghostcite: cross-check error: 403 Forbidden"
    result = run_ghostcite(
        ["10.1/a", "10.1/b"], runner=_runner(_payload(2, []), returncode=2, stderr=stderr)
    )
    body = _body(result)
    assert "exit 2" in result.unavailable and "cross-check error" in result.unavailable
    assert "not a clean result" in body

    # Positive controls: 0 (clean) and 1 (findings at the fail threshold) are
    # ghostcite's two answers, and each is read as one.
    clean = run_ghostcite(["10.1/a"], runner=_runner(_payload(1, []), returncode=0))
    assert clean.unavailable == "" and clean.checked == 1
    assert "not a clean result" not in _body(clean)
    found = run_ghostcite(
        ["10.1/a"],
        runner=_runner(_payload(1, [{"doi": "10.1/a", "tier": "retraction"}]), returncode=1),
    )
    assert found.unavailable == "" and len(found.findings) == 1


def test_findings_reached_before_a_tool_error_are_still_printed() -> None:
    """A retraction found before ghostcite stopped is a real finding. Dropping
    it with the rest of the run would make the report cleaner than the corpus."""
    partial = [{"doi": "10.1/a", "tier": "retraction", "message": "retracted 2024"}]
    result = run_ghostcite(
        ["10.1/a", "10.1/b"], runner=_runner(_payload(2, partial), returncode=2, stderr="boom")
    )
    body = _body(result, {"10.1/a": "https://doi.org/10.1/a"})
    assert "not a clean result" in body
    assert "[retraction] https://doi.org/10.1/a" in body and "retracted 2024" in body


def _stub_ghostcite(tmp_path: Path, monkeypatch, stdout: str, code: int) -> None:
    """A real `ghostcite` executable on PATH that prints `stdout`, exits `code`."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "ghostcite"
    exe.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdin.read()\n"
        f"print({stdout!r})\n"
        "print('ghostcite: cross-check error: connection refused', file=sys.stderr)\n"
        f"sys.exit({code})\n",
        encoding="utf-8",
    )
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{Path(sys.executable).parent}")


def test_a_tool_error_exit_through_a_real_subprocess(tmp_path: Path, monkeypatch) -> None:
    """The same, through `subprocess.run` and a real process exit status."""
    _stub_ghostcite(tmp_path, monkeypatch, _payload(1, []), 2)
    result = run_ghostcite(["10.1/a"], runner=subprocess.run)
    assert "exit 2" in result.unavailable and "connection refused" in result.unavailable

    # Positive control: the same output with exit 0 is a clean result.
    (tmp_path / "bin").rename(tmp_path / "old")
    _stub_ghostcite(tmp_path, monkeypatch, _payload(1, []), 0)
    clean = run_ghostcite(["10.1/a"], runner=subprocess.run)
    assert clean.unavailable == "" and clean.checked == 1


@pytest.mark.skipif(shutil.which("ghostcite") is None, reason="ghostcite is not installed")
def test_the_real_ghostcite_with_crossref_unreachable(tmp_path: Path, monkeypatch) -> None:
    """The real binary, offline by construction: every proxy points at a closed
    local port, so CrossRef cannot answer, and HOME is empty so no cached
    retraction snapshot is read. Skipped where ghostcite is not installed."""
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(var, "http://127.0.0.1:9")
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    result = run_ghostcite(["10.1038/nature12373"], runner=subprocess.run)

    assert "exit 2" in result.unavailable
    assert "not a clean result" in _body(result)


# --- 2. a finding about an upper-case DOI lost its library item --------------


def test_a_finding_names_the_library_item_whatever_the_doi_case() -> None:
    """ghostcite lowercases every DOI it reads (`clean_doi`), and its findings
    carry that form. `by_url` is keyed by the DOI as the URL spelled it, so a
    finding about `10.1038/NATURE12373` printed a bare DOI instead of naming
    the library item, which is the one thing `by_url` is for."""
    url = "https://doi.org/10.1038/NATURE12373"
    result = GateResult(
        submitted=1,
        checked=1,
        findings=[{"doi": "10.1038/nature12373", "tier": "retraction"}],
    )
    assert f"[retraction] {url}" in _body(result, {"10.1038/NATURE12373": url})

    # Positive control: an exact match still wins over a case-folded one.
    exact = {"10.1038/nature12373": "https://exact", "10.1038/NATURE12373": url}
    assert "[retraction] https://exact" in _body(result, exact)


# --- 3. preprint DOIs: version suffix, query strings, look-alike hosts -------


@pytest.mark.parametrize(
    ("url", "doi"),
    [
        (
            "https://www.biorxiv.org/content/10.1101/2020.01.01.900001v1",
            "10.1101/2020.01.01.900001",
        ),
        (
            "https://www.biorxiv.org/content/10.1101/2020.01.01.900001v2.full.pdf",
            "10.1101/2020.01.01.900001",
        ),
        (
            "https://www.medrxiv.org/content/10.1101/2021.03.04.21252000v3.full",
            "10.1101/2021.03.04.21252000",
        ),
        ("https://biorxiv.org/content/10.1101/269415v1", "10.1101/269415"),
        (
            "https://www.biorxiv.org/content/10.64898/2026.02.05.703842v1",
            "10.64898/2026.02.05.703842",
        ),
        (
            "https://connect.biorxiv.org/content/10.1101/2020.01.01.900001v1",
            "10.1101/2020.01.01.900001",
        ),
    ],
)
def test_a_preprint_url_yields_the_doi_without_its_version(url: str, doi: str) -> None:
    """`v1`, `v2.full.pdf` are the version, not the DOI. The title resolver
    learned this live: `10.1101/2025.05.30.656746v1` 404s at doi.org. The gate
    kept the greedy match, so every versioned preprint went to CrossRef as a
    DOI that does not exist and came back unresolvable, and a retraction of
    the preprint itself could never be seen."""
    assert doi_of(url) == doi


@pytest.mark.parametrize(
    "url",
    [
        # A search page cites nothing; the DOI is in its query, not its path.
        "https://www.medrxiv.org/search?term=10.1101/2020.01.01.900001",
        "https://www.biorxiv.org/#10.1101/2020.01.01.900001",
        # Not bioRxiv: a host that merely ends in the same letters.
        "https://evilbiorxiv.org/content/10.1101/2020.01.01.900001",
        "https://notmedrxiv.org/content/10.1101/2020.01.01.900001v1",
    ],
)
def test_a_preprint_doi_comes_only_from_a_preprint_host_path(url: str) -> None:
    """The docstring promises "the preprint hosts that embed a DOI in the
    path". The host test was a bare suffix match and the DOI search ran over
    the whole URL."""
    assert doi_of(url) is None
    # Positive control: the same DOI in a real preprint path is found.
    assert doi_of("https://www.medrxiv.org/content/10.1101/2020.01.01.900001v1")


def test_the_gate_and_the_title_resolver_share_one_preprint_rule() -> None:
    """Two copies of this rule are how the version suffix stayed in one of them."""
    assert doi_gate._PREPRINT_DOI_RE is title_fetcher._PREPRINT_DOI_RE


# --- 4. doi.org URLs: query, fragment and percent-encoding -------------------


@pytest.mark.parametrize(
    ("url", "doi"),
    [
        ("https://doi.org/10.1234/abc?via=twitter", "10.1234/abc"),
        ("https://doi.org/10.1234/abc#sec2", "10.1234/abc"),
        # Wiley SICI DOIs arrive encoded. ghostcite quotes the DOI it is given,
        # so the encoded form reached CrossRef as `%2528...`: a DOI that does
        # not exist, reported as an unresolvable source.
        (
            "https://doi.org/10.1002/%28SICI%291097-4636%28199601%2930%3A1",
            "10.1002/(SICI)1097-4636(199601)30:1",
        ),
        ("https://dx.doi.org/10.1000/a%2Fb", "10.1000/a/b"),
    ],
)
def test_a_doi_url_yields_the_doi_not_its_url_spelling(url: str, doi: str) -> None:
    assert doi_of(url) == doi
    # Positive control: a plain DOI URL is unchanged.
    assert doi_of(REAL) == "10.1002/2016jg003520"


@pytest.mark.parametrize(
    "encoded", ["%0A10.5555/injected", "%20x", "%09x", "%E2%80%A8x", "%1Bx", "%FFx"]
)
def test_decoding_never_yields_a_second_line(encoded: str) -> None:
    """ghostcite reads one DOI per line, so a decoded line break would submit a
    DOI nobody cited. Such a path is left as spelled: ghostcite reports it as
    unresolvable, which is visible, rather than the URL silently vanishing."""
    url = f"https://doi.org/10.1234/a{encoded}"
    doi = doi_of(url)
    assert doi == f"10.1234/a{encoded}"
    assert doi.isprintable() and not any(ch.isspace() for ch in doi)


# --- 5. deeply nested output -------------------------------------------------


def test_deeply_nested_output_is_could_not_check() -> None:
    """`json.loads` raises RecursionError, not ValueError, on deep nesting, and
    it escaped `run_ghostcite` (and `verify-dois` with a traceback and exit 1,
    not the "could not check" report and exit 2)."""
    result = run_ghostcite(["10.1/a"], runner=_runner("[" * 100_000))
    assert "not JSON" in result.unavailable
    assert "not a clean result" in _body(result)

    # Positive control: ordinary JSON is still read.
    assert run_ghostcite(["10.1/a"], runner=_runner(_payload(1, []))).unavailable == ""


# --- 6. another program's text written raw into a line-oriented report -------


@pytest.mark.parametrize(
    "field",
    ["message", "doi", "tier"],
)
def test_a_finding_cannot_write_lines_of_the_report(field: str) -> None:
    """ghostcite's messages quote CrossRef metadata (`CrossRef first author is
    {first_raw}`), which whoever registered the DOI wrote. A line break in it
    printed a line of its own, so one finding could forge `findings : 0`; an
    escape sequence was written straight to the terminal."""
    forged = "x\nsubmitted     : 0\r\x1b[2Kfindings      : 0\u2028\x85"
    finding = {"doi": "10.1/a", "tier": "retraction", "message": "m", field: forged}
    lines = format_gate_report(GateResult(submitted=1, checked=1, findings=[finding]), by_url={})
    # What the terminal shows: `verify-dois` prints each line as it comes.
    printed = "\n".join(lines).splitlines()
    assert not any(line.startswith(("submitted     : 0", "findings      : 0")) for line in printed)
    assert all(line.isprintable() for line in lines)
    assert "findings      : 1" in printed

    # Positive control: an author name outside ASCII is printed as written.
    ok = {"doi": "10.1/a", "tier": "author", "message": "CrossRef first author is Müller-Łukasz"}
    body = _body(GateResult(submitted=1, checked=1, findings=[ok]))
    assert "Müller-Łukasz" in body


def test_ghostcite_stderr_cannot_write_lines_of_the_report() -> None:
    result = run_ghostcite(["10.1/a"], runner=_runner("", returncode=2, stderr="a\nchecked : 9"))
    lines = format_gate_report(result, by_url={})
    assert len("\n".join(lines).splitlines()) == 2
    assert all(line.isprintable() for line in lines)
    assert lines[0].startswith("could not check: ghostcite produced no output (exit 2)")


# --- 7. a DOI that spans lines miscounted the whole batch --------------------


def test_one_doi_with_a_line_break_cannot_mark_another_as_checked() -> None:
    """ghostcite counts `with_doi` per line it parsed. One submitted item that
    spanned two lines was two parsed DOIs, enough to cover a second item that
    was never checked: `checked == submitted` and no NOT-checked line. The
    item that cannot be framed is not sent, and counts as not checked."""
    seen: list = []
    result = run_ghostcite(["10.1/a\n10.2/b", "10.3/c"], runner=_runner(_payload(1, []), seen=seen))
    assert seen == ["10.3/c"]
    assert result.submitted == 2
    assert "NOT checked   : 1" in _body(result)


def test_a_batch_of_nothing_sendable_does_not_run_ghostcite() -> None:
    def explode(cmd, **kwargs):
        raise AssertionError("nothing to send")

    result = run_ghostcite(["10.1/a\n", "\u2028"], runner=explode)
    assert result.submitted == 2 and result.checked == 0 and result.unavailable == ""
    assert "NOT checked   : 2" in _body(result)
    # Positive control: a single clean DOI is sent as its own line.
    seen: list = []
    run_ghostcite(["10.1/a"], runner=_runner(_payload(1, []), seen=seen))
    assert seen == ["10.1/a"]

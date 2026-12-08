"""Issue #53: five inputs the weekly fuzz found raising out of functions that
promise an answer, and the paths that reach them.

Every test here was run against the unfixed code and seen to fail for the
reason in its docstring; each also holds a positive control, so a fix that
"answers" by refusing everything fails it too.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from zotero_capture.capture import capture_message
from zotero_capture.doi_gate import GateResult, format_gate_report, run_ghostcite
from zotero_capture.retire import HARD, POLICY, classify as retire_classify
from zotero_capture.sqlite_cache import init_db
from zotero_capture.staleness import (
    CURRENT,
    MISMATCH,
    classify as version_classify,
    installed_version,
    stale_reason,
)
from zotero_capture.url_processing import (
    canonicalize,
    document_disowns,
    extract_urls,
    is_excluded,
    site_of,
)

PUBLIC_V6 = "https://[2606:4700:4700::1111]"


# --- crash 1, from a message: the extractor manufactured the bad URL ---------


def test_a_bare_ipv6_url_keeps_its_closing_bracket():
    """`bare_urls` trimmed sentence punctuation, "]" included, off the whole
    IPv6 match, so a citation ending at the bracket was emitted as
    "https://[2001:db8::1": the historical truncation, and a string urlsplit
    raises on. The old code returns the truncated form for all three."""
    assert extract_urls("https://[2001:db8::1]") == ["https://[2001:db8::1]"]
    assert extract_urls("the host https://[::1].") == ["https://[::1]"]
    assert extract_urls("https://[::1]]") == ["https://[::1]"]
    # Matching the IPv6 pattern is not being an address: the grammar check the
    # linkify branch applies now applies here too.
    assert extract_urls("https://[0]") == []

    # Positive controls: a path, a port and trailing prose still come out whole.
    assert extract_urls("try https://[2001:db8::1]:8443/x now") == ["https://[2001:db8::1]:8443/x"]
    assert extract_urls(f"see {PUBLIC_V6}/x.") == [f"{PUBLIC_V6}/x"]


def test_a_bare_ipv6_citation_does_not_cost_the_message(tmp_db: Path):
    """The capture loop canonicalises and excludes with no per-URL guard, so on
    the old code the truncated IPv6 URL raised "Invalid IPv6 URL" out of
    `capture_message`, and the other citation in the same message was lost.
    Real extractor, real index."""
    init_db(tmp_db)
    zotero = MagicMock()
    zotero.post_webpage_item.return_value = "NEWKEY"
    zotero.add_tags.return_value = True

    result = capture_message(
        message=f"Resolver at {PUBLIC_V6} and docs at https://fixturehost.org/bar.",
        project_slug="home",
        context=None,
        today=date(2026, 12, 8),
        db_path=tmp_db,
        zotero=zotero,
        title_fetcher=lambda url: f"Title-of-{url}",
    )

    posted = sorted(c.kwargs["url_canonical"] for c in zotero.post_webpage_item.call_args_list)
    assert posted == [PUBLIC_V6, "https://fixturehost.org/bar"]
    assert result.urls_new == 2


# --- crashes 1 and 2, on a stored or fetched URL ----------------------------


@pytest.mark.parametrize("bad", ["https://[::1", "https://[0]/x", "https://[::1/x]"])
def test_the_url_predicates_answer_on_an_unparseable_authority(bad: str):
    """`is_excluded` and `site_of` called urlsplit bare; it raises on an
    unbalanced or non-IPv6 bracket. A predicate with no host to judge excludes;
    a site with no host is no site."""
    assert is_excluded(canonicalize(bad)) is True
    assert site_of(bad) == ""

    # Positive controls: a well-formed IPv6 source is kept, a name has a site.
    assert is_excluded(canonicalize(f"{PUBLIC_V6}/x")) is False
    assert is_excluded("https://fixturehost.org/x") is False
    assert site_of("https://www.example.org/a") == "example.org"


def test_a_malformed_base_href_is_no_claim_not_a_crash():
    """`document_disowns` reads `<base href>` out of a fetched page, which the
    server controls. A malformed one raised out of the title fetcher and the
    hasher; it now states no foreign address, the direction that cannot
    manufacture a refusal."""
    head = b'<html><head><base href="https://[::1"></head>'
    assert document_disowns(head, "https://example.org/paper") == ""

    # Positive control: a real cross-site base is still reported.
    challenge = b'<base href="https://www.google.com/recaptcha/challengepage/">'
    assert document_disowns(challenge, "https://example.org/paper") == (
        "https://www.google.com/recaptcha/challengepage/"
    )


@pytest.mark.parametrize("stored", ["https://[::1", "https://[0["])
def test_retire_classifies_a_stored_truncation_instead_of_raising(stored: str):
    """`retire.classify` split the row itself before ever reaching
    `is_excluded`, and `repaired_url`, its first call, split the corrected
    form; either raised and aborted the sweep.

    POLICY, not HARD (maintainer's decision on PR #72): these are what the
    old "]" truncation stored for every IPv6 URL, so a real address may stand
    behind one, and "[::1" is loopback, already POLICY when it parses. A bare
    `--apply` must not trash it."""
    assert retire_classify(stored) == (
        POLICY,
        "unparseable authority (truncated IPv6?); the source may be recoverable",
    )

    # Positive controls: an empty host is still a HARD proof, a real citation
    # is left alone, and parsed loopback is policy.
    assert retire_classify("https://") == (HARD, "no host at all")
    assert retire_classify("https://fixturehost.org/x") == ("", "")
    assert retire_classify("https://[::1]/x")[0] == POLICY


# --- crash 3 ----------------------------------------------------------------


def test_a_version_past_the_int_digit_limit_is_compared_not_raised():
    """`_parts` passed each segment to int(), which CPython refuses past 4300
    digits, so a long but plain version from a manifest raised out of
    `classify`, `is_stale` and `stale_reason`."""
    huge = "9" * 5000
    assert version_classify(huge, "1") is MISMATCH
    assert version_classify(huge, huge) is CURRENT
    assert version_classify("0" * 5000 + "1", "1") is CURRENT
    assert stale_reason(huge, "1") != ""

    # Positive controls: ordinary versions compare as before, by value.
    assert version_classify("0.11.7", "0.11.7") is CURRENT
    assert version_classify("1.02.0", "1.2.0") is CURRENT
    assert version_classify("0.3.0", "0.11.7") is MISMATCH


def test_a_manifest_that_is_not_an_object_is_unknown(tmp_path: Path, monkeypatch):
    """The manifest named in #53 can also be valid JSON that is not an object;
    `.get` on it raised AttributeError past the (OSError, ValueError) handler.
    Real file, read through the real override."""
    manifest = tmp_path / "plugin.json"
    monkeypatch.setenv("ZOTERO_PROVENANCE_INSTALLED_MANIFEST", str(manifest))

    manifest.write_text("[]", encoding="utf-8")
    assert installed_version() == ""

    # Positive control: an ordinary manifest is read.
    manifest.write_text(json.dumps({"version": "0.66.0"}), encoding="utf-8")
    assert installed_version() == "0.66.0"


# --- crashes 4 and 5 --------------------------------------------------------


def test_the_issue_repros_render():
    """The two repros as filed: a non-string message, an unhashable doi."""
    body = "\n".join(format_gate_report(GateResult(findings=[{"message": 123}]), by_url={}))
    assert "123" in body
    body = "\n".join(format_gate_report(GateResult(findings=[{"doi": [""]}]), by_url={}))
    assert "['']" in body


def _stub_ghostcite(tmp_path: Path, monkeypatch, payload: object) -> None:
    """A real `ghostcite` executable on PATH that prints `payload`."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "ghostcite"
    exe.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdin.read()\nprint({json.dumps(json.dumps(payload))})\n",
        encoding="utf-8",
    )
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{Path(sys.executable).parent}")


def test_malformed_findings_are_reported_not_raised_through_a_real_subprocess(
    tmp_path: Path, monkeypatch
):
    """Findings are another program's JSON. Each malformed one raised out of
    `format_gate_report` and took the whole report with it. Each is now printed,
    not dropped: losing one would make the corpus look cleaner than it is."""
    good = {"doi": "10.1002/2016jg003520", "tier": "retraction", "message": "retracted"}
    _stub_ghostcite(
        tmp_path,
        monkeypatch,
        {
            "summary": {"with_doi": 2},
            "findings": [{"doi": "10.1/x", "message": 123}, {"doi": [""]}, "boom", good],
        },
    )

    result = run_ghostcite(["10.1/x", "10.1002/2016jg003520"], runner=subprocess.run)
    body = "\n".join(
        format_gate_report(result, by_url={"10.1002/2016jg003520": "https://doi.org/x"})
    )

    assert result.unavailable == ""
    assert "123" in body and "['']" in body and "boom" in body
    assert "findings      : 4" in body
    # Positive control: the well-formed finding still names the library item.
    assert "[retraction] https://doi.org/x" in body and "retracted" in body


def _runner(stdout: str):
    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    return run


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "text",
        {"findings": {"doi": "10.1/x"}},
        {"findings": "boom"},
        # Present but falsy: PR #72 review. `findings or []` laundered these
        # into an empty list, the clean-looking result this test forbids.
        {"findings": {}},
        {"findings": ""},
        {"findings": 0},
        {"findings": False},
    ],
)
def test_a_payload_of_the_wrong_shape_is_could_not_check(payload: object):
    """A list payload or a findings object raised AttributeError. Neither may
    become an empty findings list, which would read as a clean corpus."""
    result = run_ghostcite(["10.1/x"], runner=_runner(json.dumps(payload)))
    assert "expected shape" in result.unavailable
    assert "not a clean result" in "\n".join(format_gate_report(result, by_url={}))

    # Positive control: a clean run of the right shape reads as clean.
    clean = run_ghostcite(
        ["10.1/x"], runner=_runner('{"summary": {"with_doi": 1}, "findings": []}')
    )
    assert clean.unavailable == "" and clean.checked == 1
    assert "not a clean result" not in "\n".join(format_gate_report(clean, by_url={}))


def test_an_unreadable_count_is_nothing_checked():
    """`int(summary["with_doi"])` raised on a non-numeric count. 0 reports every
    DOI as NOT checked, rather than an unreadable count passing for a full one."""
    result = run_ghostcite(["10.1/x"], runner=_runner('{"summary": {"with_doi": "x"}}'))
    assert result.checked == 0
    assert "NOT checked   : 1" in "\n".join(format_gate_report(result, by_url={}))

"""`scripts/show_claims.py`: the read side of the claim index.

Every test here runs against a real sqlite index in tmp_path, seeded through
`record_claim` (and, for the terminal-escape case, through the real
`claim_for`), with fake credentials and an isolated state directory. Nothing
here talks to Zotero or the network: the tool never imports a client, and the
credentials are placeholders that would fail any real call.

Each defect test was seen failing on the code before the fix in the same
commit; the reason it failed is in its docstring.
"""

from __future__ import annotations

import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest
from conftest import PLUGIN_ROOT, clean_env

import show_claims
from zotero_capture.claims import CLAIMS_PER_URL, claim_for, record_claim

SCRIPT = PLUGIN_ROOT / "scripts" / "show_claims.py"
FAKE_CREDS = {
    "ZOTERO_API_KEY": "placeholder-not-a-key",
    "ZOTERO_LIBRARY_ID": "0",
    "ZOTERO_WEBSOURCES_COLLECTION_KEY": "NOTREAL0",
}
ESC = "\x1b"
# Written out here, not imported from the module, so the test does not agree
# with whatever the module happens to list.
BIDI_CONTROLS = "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "state"
    d.mkdir()
    for k, v in FAKE_CREDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(d))
    return d


def _db(state: Path) -> Path:
    return state / "url_index.db"


def _seed(state: Path, url: str, claim: str, *, now: str = "2026-03-01T00:00:00") -> None:
    assert record_claim(
        _db(state),
        url_canonical=url,
        claim=claim,
        project="proj",
        context="",
        origin="test",
        now=now,
    )


def _main(*argv: str) -> int:
    saved = sys.argv
    sys.argv = ["show_claims.py", *argv]
    try:
        return show_claims.main()
    finally:
        sys.argv = saved


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = _main(*argv)
    out, err = capsys.readouterr()
    # The tool's own line structure is not data to escape: a blank line it
    # means to print must not arrive as a literal backslash-n.
    assert "\\n" not in out
    return code, out, err


def _cc(text: str) -> list[str]:
    return [c for c in text if unicodedata.category(c) == "Cc" and c != "\n"]


# --- the three modes, ordinary inputs (positive controls) ----------------------


def test_summary_counts_links_and_urls(state: Path, capsys) -> None:
    _seed(state, "https://example.org/a", "first reason to cite a")
    _seed(state, "https://example.org/a", "second reason to cite a")
    _seed(state, "https://example.org/b", "a reason to cite b")
    code, out, _ = _run(capsys)
    assert code == 0
    assert "claim links  : 3" in out
    assert "URLs covered : 2" in out
    assert "Nothing recorded yet" not in out


def test_summary_of_an_empty_index_says_nothing_is_recorded(state: Path, capsys) -> None:
    from zotero_capture.sqlite_cache import init_db

    init_db(_db(state))
    code, out, _ = _run(capsys)
    assert code == 0
    assert "claim links  : 0" in out
    assert "Nothing recorded yet" in out


def test_url_lists_its_claims_newest_first(state: Path, capsys) -> None:
    _seed(state, "https://example.org/a", "older claim", now="2026-01-01T00:00:00")
    _seed(state, "https://example.org/a", "newer claim", now="2026-02-01T00:00:00")
    code, out, _ = _run(capsys, "--url", "https://example.org/a")
    assert code == 0
    assert out.index("newer claim") < out.index("older claim")
    assert "at the cap" not in out


def test_url_with_no_claims_says_so_without_claiming_the_url_is_unknown(
    state: Path, capsys
) -> None:
    _seed(state, "https://example.org/a", "a claim")
    code, out, _ = _run(capsys, "--url", "https://example.org/zzz")
    assert code == 0
    assert "no claims recorded for https://example.org/zzz" in out
    assert "may be captured" in out


def test_url_at_the_cap_warns_that_newer_claims_are_dropped(state: Path, capsys) -> None:
    for i in range(CLAIMS_PER_URL):
        _seed(state, "https://example.org/a", f"reason number {i}")
    code, out, _ = _run(capsys, "--url", "https://example.org/a")
    assert code == 0
    assert f"at the cap of {CLAIMS_PER_URL}" in out


def test_search_reports_what_matched(state: Path, capsys) -> None:
    _seed(state, "https://example.org/a", "the paper was retracted in 2020")
    _seed(state, "https://example.org/b", "unrelated sentence")
    code, out, _ = _run(capsys, "--search", "retract")
    assert code == 0
    assert "https://example.org/a" in out
    assert "https://example.org/b" not in out
    assert "1 claim(s) matching 'retract'" in out


# --- defects -------------------------------------------------------------------


def test_a_search_cut_off_by_limit_does_not_report_the_cut_as_the_total(
    state: Path, capsys
) -> None:
    """Seen failing: printed "5 claim(s) matching 'retraction'" for 8 matches.
    The count line is the answer to "how often did I cite this for that", and
    it reported the page size as the total."""
    for i in range(8):
        _seed(state, f"https://example.org/{i}", f"retraction {i}", now=f"2026-01-0{i + 1}")
    code, out, _ = _run(capsys, "--search", "retraction", "--limit", "5")
    assert code == 0
    assert "5 claim(s) matching" not in out
    assert "more match" in out
    assert out.count("  2026-01-0") == 5
    # Positive control: a limit the matches fit inside reports the real total.
    code, out, _ = _run(capsys, "--search", "retraction", "--limit", "8")
    assert code == 0
    assert "8 claim(s) matching 'retraction'" in out
    assert "more match" not in out


def test_a_limit_larger_than_sqlite_can_hold_is_not_a_crash(state: Path, capsys) -> None:
    """Seen failing: OverflowError: Python int too large to convert to SQLite
    INTEGER. A limit larger than any table means "all of them"."""
    _seed(state, "https://example.org/a", "retraction a")
    code, out, _ = _run(capsys, "--search", "retraction", "--limit", str(2**64))
    assert code == 0
    assert "1 claim(s) matching 'retraction'" in out
    # Positive control: the largest SQLite integer itself still works.
    code, out, _ = _run(capsys, "--search", "retraction", "--limit", str(2**63 - 1))
    assert code == 0
    assert "1 claim(s) matching 'retraction'" in out


def test_a_negative_limit_keeps_meaning_unlimited(state: Path, capsys) -> None:
    """Unchanged behaviour, pinned: SQLite reads LIMIT -1 as no limit, and the
    truncation fix must not turn it into LIMIT 0."""
    for i in range(3):
        _seed(state, f"https://example.org/{i}", f"retraction {i}")
    code, out, _ = _run(capsys, "--search", "retraction", "--limit", "-1")
    assert code == 0
    assert "3 claim(s) matching 'retraction'" in out


def test_url_lookup_accepts_the_url_as_cited_not_only_its_canonical_form(
    state: Path, capsys
) -> None:
    """Seen failing: "no claims recorded for https://Example.org/a/#s2". Claims
    are keyed by the canonical URL, and the help text asked the user to type
    that form exactly -- so the URL as it appears in a paper or a browser,
    differing only in host case, a trailing slash or a fragment, reported that
    nothing was ever recorded for a source that has claims."""
    _seed(state, "https://example.org/a", "the reason it was cited")
    code, out, _ = _run(capsys, "--url", "https://Example.org/a/#s2")
    assert code == 0
    assert "the reason it was cited" in out
    assert "no claims recorded" not in out
    # Positive control: the canonical form still matches, and a different
    # source still reports nothing.
    code, out, _ = _run(capsys, "--url", "https://example.org/a")
    assert "the reason it was cited" in out
    code, out, _ = _run(capsys, "--url", "https://example.org/b")
    assert "no claims recorded for https://example.org/b" in out


def test_a_non_canonical_spelling_of_an_unrecorded_url_reports_it_as_typed(
    state: Path, capsys
) -> None:
    _seed(state, "https://example.org/a", "a claim")
    code, out, _ = _run(capsys, "--url", "https://Example.org/zzz/")
    assert code == 0
    assert out.startswith("no claims recorded for https://Example.org/zzz/\n")
    assert "claims for" not in out.replace("no claims recorded for", "")


def test_a_stored_non_canonical_key_is_still_found_by_its_exact_spelling(
    state: Path, capsys
) -> None:
    """The exact spelling is tried first, so a row keyed under an older
    canonicalisation is not hidden by today's rules."""
    _seed(state, "https://example.org/legacy/", "kept from an older rule")
    code, out, _ = _run(capsys, "--url", "https://example.org/legacy/")
    assert code == 0
    assert "kept from an older rule" in out


def test_terminal_escapes_in_a_captured_claim_are_shown_not_executed(state: Path, capsys) -> None:
    """Seen failing: the raw ESC, BEL and CSI bytes reached stdout. A claim is
    the sentence around a URL as written, and `claim_for` collapses whitespace
    but keeps control characters -- so a message quoting coloured terminal
    output, or a pasted page carrying an OSC 52 clipboard write, replayed that
    sequence into the terminal of whoever audited their bibliography."""
    message = (
        f"Build output {ESC}[31mFAILED{ESC}[0m and {ESC}]52;c;ZXZpbA=={chr(7)} "
        "see https://example.org/log for why. Then \x9b2J cleared it."
    )
    claim = claim_for(message, "https://example.org/log")
    assert ESC in claim  # the capture path really stores it
    _seed(state, "https://example.org/log", claim)
    _seed(state, "https://example.org/bidi", "abc \u202eevil\u202c def")
    for argv in (
        ("--url", "https://example.org/log"),
        ("--search", "FAILED"),
        ("--url", "https://example.org/bidi"),
    ):
        code, out, _ = _run(capsys, *argv)
        assert code == 0
        assert _cc(out) == [], argv
        assert "\u202e" not in out
    code, out, _ = _run(capsys, "--url", "https://example.org/log")
    # Shown, escaped, so the reader can see something was there.
    assert "\\x1b[31mFAILED" in out
    # Positive control: ordinary unicode is untouched.
    _seed(state, "https://example.org/u", "résumé … 日本語 👩\u200d🔬 claim")
    code, out, _ = _run(capsys, "--url", "https://example.org/u")
    assert "résumé … 日本語 👩\u200d🔬 claim" in out


def test_one_unencodable_claim_does_not_end_the_listing(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Seen failing: UnicodeEncodeError on the first claim holding a character
    the terminal's encoding lacks -- including the "[…]" marker this project
    puts on every truncated claim -- and nothing after it was printed."""
    _seed(state, "https://example.org/a", "日本語 claim", now="2026-02-01")
    _seed(state, "https://example.org/b", "plain ascii claim", now="2026-01-01")
    monkeypatch.setattr(sys, "stdout", _NarrowStdout())
    code = _main("--search", "claim")
    written = sys.stdout.getvalue()
    monkeypatch.undo()
    assert code == 0
    assert "plain ascii claim" in written
    assert "2 claim(s) matching 'claim'" in written
    assert "\\u65e5" in written  # escaped, not dropped


class _NarrowStdout:
    """A latin-1 terminal: what `print` meets with LANG=en_US.ISO-8859-1."""

    encoding = "latin-1"

    def __init__(self) -> None:
        self._parts: list[str] = []

    def write(self, s: str) -> int:
        s.encode(self.encoding)  # raises exactly as the real stream would
        self._parts.append(s)
        return len(s)

    def flush(self) -> None:
        pass

    def getvalue(self) -> str:
        return "".join(self._parts)


@pytest.mark.parametrize("flag", ["--url", "--search"])
def test_an_argument_that_is_not_utf8_is_a_usage_error_not_a_traceback(
    state: Path, capsys, flag: str
) -> None:
    """Seen failing: UnicodeEncodeError (surrogates not allowed) from sqlite's
    parameter binding. On POSIX an argv byte that is not UTF-8 arrives as a
    lone surrogate, which no stored claim or URL can contain."""
    _seed(state, "https://example.org/a", "retraction")
    with pytest.raises(SystemExit) as exc:
        _main(flag, "https://example.org/\udcff")
    assert exc.value.code == 2
    _, err = capsys.readouterr()
    assert "not valid UTF-8" in err
    # Positive control: a valid non-ASCII argument is an ordinary query.
    code, out, _ = _run(capsys, flag, "https://example.org/ü")
    assert code == 0


def test_a_missing_index_is_reported_and_not_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Seen failing: the tool documented as read-only created the state
    directory and an empty index wherever the configuration pointed, then
    reported "Nothing recorded yet" -- so a mistyped state directory looked
    exactly like a real index with no claims in it."""
    for k, v in FAKE_CREDS.items():
        monkeypatch.setenv(k, v)
    typo = tmp_path / "no" / "such" / "state"
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(typo))
    for argv in ((), ("--url", "https://example.org/a"), ("--search", "x")):
        code, out, _ = _run(capsys, *argv)
        assert code == 0
        assert f"no claim index at {typo / 'url_index.db'}" in out
        assert not (tmp_path / "no").exists(), argv
    # Positive control: an index that exists is read.
    real = tmp_path / "real"
    real.mkdir()
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(real))
    _seed(real, "https://example.org/a", "a claim")
    code, out, _ = _run(capsys)
    assert "claim links  : 1" in out


def test_missing_credentials_are_a_message_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Seen failing: ConfigError propagated out of main as a traceback."""
    for k in FAKE_CREDS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    code, out, err = _run(capsys)
    assert code == 1
    assert "ZOTERO_API_KEY" in err
    assert out == ""
    # Positive control: with credentials present the same call succeeds.
    for k, v in FAKE_CREDS.items():
        monkeypatch.setenv(k, v)
    _seed(tmp_path, "https://example.org/a", "a claim")
    code, out, _ = _run(capsys)
    assert code == 0


# --- table-driven invariants (hypothesis is not a dev dependency) ---------------

_SHOWN_CASES = [
    "",
    "plain ascii",
    "résumé … 日本語",
    "emoji 👩\u200d🔬 with a zero-width joiner",
    f"{ESC}[2J{ESC}]0;title{chr(7)}",
    "nul\x00 del\x7f c1\x85\x9b",
    "tab\tnewline\nreturn\r",
    f"bidi {BIDI_CONTROLS} end",
    "lone surrogate \udcff",
    "a backslash \\x1b that is text",
    "x" * 10_000,
]


@pytest.mark.parametrize("text", _SHOWN_CASES)
def test_shown_text_is_always_safe_and_encodable(text: str) -> None:
    for encoding in ("utf-8", "latin-1", "ascii", "cp1252", None):
        shown = show_claims._shown(text, encoding)
        assert _cc(shown) == [] and "\n" not in shown, encoding
        assert not any(c in shown for c in BIDI_CONTROLS), encoding
        shown.encode(encoding or "utf-8")


@pytest.mark.parametrize(
    "text", [t for t in _SHOWN_CASES if not _cc(t) and "\u202e" not in t and "\udcff" not in t]
)
def test_shown_text_is_unchanged_when_nothing_needs_escaping(text: str) -> None:
    assert show_claims._shown(text, "utf-8") == text


@pytest.mark.parametrize("matches", [0, 1, 4, 5, 6, 50])
def test_search_never_shows_more_than_limit_and_flags_every_cut(
    state: Path, capsys, matches: int
) -> None:
    from zotero_capture.sqlite_cache import init_db

    init_db(_db(state))
    for i in range(matches):
        _seed(state, f"https://example.org/{i}", f"needle {i}", now=f"2026-01-01T00:00:{i:02d}")
    for limit in (0, 1, 5, 50, -1, 2**63 - 1, 2**70):
        code, out, _ = _run(capsys, "--search", "needle", "--limit", str(limit))
        assert code == 0
        unbounded = limit < 0 or limit >= 2**63 - 1
        expected = matches if unbounded else min(matches, limit)
        assert out.count("] needle ") == expected, limit
        cut = not unbounded and matches > limit
        assert ("more match" in out) is cut, limit
        if not cut:
            assert f"{matches} claim(s) matching 'needle'" in out, limit


@pytest.mark.parametrize(
    "typed",
    [
        "https://example.org/paper",
        "https://EXAMPLE.org/paper",
        "https://example.org/paper/",
        "https://example.org/paper#section-2",
        "https://example.org/paper?utm_source=x",
        "  https://example.org/paper  ",
    ],
)
def test_every_spelling_of_one_source_finds_its_claims(state: Path, capsys, typed: str) -> None:
    _seed(state, "https://example.org/paper", "why it was cited")
    _seed(state, "https://example.org/paper2", "a different source")
    code, out, _ = _run(capsys, "--url", typed)
    assert code == 0
    assert "why it was cited" in out
    assert "a different source" not in out


# --- the real CLI, as a process -------------------------------------------------


def test_the_script_runs_as_a_process_against_a_real_index(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    _seed(state, "https://example.org/a", f"coloured {ESC}[31mtext{ESC}[0m retraction")
    env = clean_env(state) | FAKE_CREDS
    run = subprocess.run(
        [sys.executable, str(SCRIPT), "--search", "retraction"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    assert "1 claim(s) matching 'retraction'" in run.stdout
    assert ESC not in run.stdout
    # The same process without credentials: a message and exit 1, no traceback.
    bare = clean_env(state)
    run = subprocess.run(
        [sys.executable, str(SCRIPT)], env=bare, capture_output=True, text=True, timeout=60
    )
    assert run.returncode == 1
    assert "Traceback" not in run.stderr
    assert "ZOTERO_API_KEY" in run.stderr

"""Audit: time, timezone and locale.

DST transitions, naive vs aware datetimes, timestamp parsing across the offset
spellings the writers emit, and text decoding under a locale that is not UTF-8.

Every Zotero call is mocked: in-process tests hand `capture_message` a
MagicMock, and the subprocess tests drive the REAL `ZoteroClient` (so its JSON
encoding is exercised) over an `httpx.MockTransport`. No test reaches a network
or a real library.

The non-UTF-8 runs use two locales. "ascii" is `LC_ALL=C` with Python's UTF-8
mode switched off. "latin1" is en_US.ISO-8859-1 compiled into a temporary
LOCPATH with `localedef`; where that tool or its source files are missing, only
those cases skip. In both, the hooks still hand Python UTF-8 bytes (jq writes
UTF-8 whatever the locale), which is the mismatch the locale cases probe. They
run on Linux only (see LINUX_ONLY): that is where they were reproduced.

Tests marked `xfail(strict=True, raises=KnownDefect)` reproduce a bug present
in 0.66.0. Each asserts the legitimate path first, outside `known_defect()`, and
wraps only the defect's assertion in it, so a broken control or harness fails
the run instead of being recorded as the known bug (test_xfail_discipline.py).
"""

from __future__ import annotations

import codecs
import json
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from conftest import KnownDefect, clean_env, known_defect
from zotero_capture.capture import STALE_CLAIM_S, capture_message
from zotero_capture.claims import claims_for_url, format_claims
from zotero_capture.delta import seen_dates
from zotero_capture.health import _parse_ts, evaluate
from zotero_capture.opjournal import journal_path, unfinished_operations
from zotero_capture.registry import resolve_pinned
from zotero_capture.sqlite_cache import init_db, lookup_url, reserve_url

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

EDT = timezone(timedelta(hours=-4))
EST = timezone(timedelta(hours=-5))


# --------------------------------------------------------------------------
# Locale harness
# --------------------------------------------------------------------------


ON_LINUX = sys.platform.startswith("linux")

# The locale defects were reproduced on Linux (glibc). macOS decodes argv and
# file names as UTF-8 whatever the locale and has a different localedef, so a
# strict xfail there could pass for reasons this audit never observed.
LINUX_ONLY = pytest.mark.skipif(
    not ON_LINUX, reason="locale defects reproduced on Linux/glibc only; macOS not verified"
)


@pytest.fixture(scope="session")
def latin1_locpath(tmp_path_factory) -> Path:
    """A LOCPATH holding en_US.ISO-8859-1, or skip when it cannot be built."""
    if not ON_LINUX:
        pytest.skip("the LOCPATH/localedef recipe is glibc's")
    if shutil.which("localedef") is None:
        pytest.skip("localedef is not installed")
    out = tmp_path_factory.mktemp("locales")
    proc = subprocess.run(
        ["localedef", "-i", "en_US", "-f", "ISO-8859-1", str(out / "en_US.ISO-8859-1")],
        capture_output=True,
        text=True,
    )
    if not (out / "en_US.ISO-8859-1").is_dir():
        pytest.skip(f"could not build en_US.ISO-8859-1: {proc.stderr.strip()[:200]}")
    return out


def _locale_env(state: Path, mode: str, locpath: Path | None = None) -> dict[str, str]:
    """clean_env plus exactly one locale. mode: utf8, ascii or latin1."""
    env = clean_env(state)
    for key in list(env):
        if key.startswith("LC_") or key in (
            "LANG",
            "LANGUAGE",
            "LOCPATH",
            "PYTHONUTF8",
            "PYTHONIOENCODING",
            "PYTHONCOERCECLOCALE",
        ):
            del env[key]
    env["PYTHONPATH"] = str(SCRIPTS)
    env["PYTHONCOERCECLOCALE"] = "0"
    if mode == "utf8":
        env["LC_ALL"] = "C"
        env["PYTHONUTF8"] = "1"
    elif mode == "ascii":
        env["LC_ALL"] = "C"
        env["PYTHONUTF8"] = "0"
    elif mode == "latin1":
        assert locpath is not None
        env["LOCPATH"] = str(locpath)
        env["LC_ALL"] = "en_US.ISO-8859-1"
        env["PYTHONUTF8"] = "0"
    else:  # pragma: no cover - a typo in a parametrize list
        raise AssertionError(mode)
    return env


EXPECTED_CODEC = {"utf8": "utf-8", "ascii": "ascii", "latin1": "iso8859-1"}


def _run_child(script: str, args: list[str], env: dict[str, str], stdin: bytes = b"") -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", script, *args],
        input=stdin,
        capture_output=True,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    lines = proc.stdout.decode("ascii").strip().splitlines()
    return json.loads(lines[-1])


def _assert_locale_took(report: dict, mode: str) -> None:
    """The child really ran under the locale asked for, or the test proves nothing."""
    assert codecs.lookup(report["encoding"]).name == EXPECTED_CODEC[mode], report


def _mode_params():
    return [
        pytest.param("ascii", id="ascii"),
        pytest.param("latin1", id="latin1"),
    ]


def _locpath_for(mode: str, request) -> Path | None:
    return request.getfixturevalue("latin1_locpath") if mode == "latin1" else None


# The real CLI entry point, with the two network seams replaced: the Zotero
# client is the real ZoteroClient over a MockTransport, the title fetch a stub.
CLI_CHILD = r"""
import json, locale, sqlite3, sys
from pathlib import Path

import httpx

import zotero_capture.capture as capture
import zotero_capture.cli as cli
from zotero_capture.zotero_client import ZoteroClient

posts = []


def handler(request):
    if request.method == "POST":
        body = json.loads(request.content.decode("utf-8"))
        posts.append(body)
        return httpx.Response(200, json={"successful": {"0": {"key": body[0]["key"]}}})
    return httpx.Response(404, json={})


def build_client(config, **kwargs):
    return ZoteroClient(
        api_key=config.api_key,
        library_id=config.library_id,
        library_type=config.library_type,
        web_sources_collection_key=config.collection_key,
        transport=httpx.MockTransport(handler),
    )


cli.build_client = build_client
cli.fetch_title = lambda url, *a, **k: "Fixture title"
cli.installed_version = lambda: cli.__version__
capture.installed_version = lambda: capture.__version__

rc = cli.main(sys.argv[1:])
state = Path(sys.argv[sys.argv.index("--db-path") + 1]).parent
record = json.loads((state / "capture.log").read_text(encoding="utf-8").splitlines()[-1])
with sqlite3.connect(state / "url_index.db") as conn:
    claims = [list(r) for r in conn.execute("SELECT claim, project FROM claim_link")]
print(json.dumps({
    "encoding": locale.getpreferredencoding(False),
    "rc": rc,
    "tags": [t["tag"] for body in posts for item in body for t in item["tags"]],
    "errors": record.get("errors"),
    "claims": claims,
}, ensure_ascii=True))
"""


def _cli_env(state: Path, mode: str, locpath: Path | None) -> dict[str, str]:
    env = _locale_env(state, mode, locpath)
    env["ZOTERO_API_KEY"] = "fixture-key"
    env["ZOTERO_LIBRARY_ID"] = "1"
    env["ZOTERO_LIBRARY_TYPE"] = "user"
    env["ZOTERO_WEBSOURCES_COLLECTION_KEY"] = "COLL2345"
    return env


def _run_cli(tmp_path: Path, name: str, mode: str, locpath, args: list[str], stdin: bytes) -> dict:
    state = tmp_path / name
    state.mkdir()
    env = _cli_env(state, mode, locpath)
    report = _run_child(
        CLI_CHILD,
        [
            *args,
            "--db-path",
            str(state / "url_index.db"),
            "--log-path",
            str(state / "capture.log"),
        ],
        env,
        stdin,
    )
    _assert_locale_took(report, mode)
    assert report["rc"] == 0, report
    return report


# --------------------------------------------------------------------------
# Locale: hook input is UTF-8, Python decodes it with the locale codec
# --------------------------------------------------------------------------

# One sentence, so claim_for stores the whole message as the claim.
EM_DASH_MESSAGE = "The survey — see https://fixturehost.org/a for the method."


@LINUX_ONLY
@pytest.mark.parametrize("mode", _mode_params())
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="cli.py:470/361 decodes the hook's UTF-8 stdin with the locale codec: "
    "under a non-UTF-8 locale a non-ASCII message loses or garbles its claim link",
)
def test_stdin_message_keeps_its_claim_under_a_non_utf8_locale(tmp_path, mode, request):
    args = ["--project", "proj", "--message-from-stdin"]
    stdin = EM_DASH_MESSAGE.encode("utf-8")

    # Positive control: in UTF-8 mode the same bytes give one clean capture whose
    # claim text holds the em dash exactly.
    good = _run_cli(tmp_path, "utf8", "utf8", None, args, stdin)
    assert good["errors"] == []
    assert good["claims"] == [[EM_DASH_MESSAGE, "proj"]]
    assert "project:proj" in good["tags"]

    # Defect: the same hook input under a non-UTF-8 locale. ascii: the claim
    # write raises on the surrogates and is reported as a claim_link error;
    # latin1: the claim is stored as mojibake ("â\x80\x94" for the dash).
    bad = _run_cli(tmp_path, mode, mode, _locpath_for(mode, request), args, stdin)
    with known_defect():
        assert bad["errors"] == [], bad["errors"]
        assert bad["claims"] == [[EM_DASH_MESSAGE, "proj"]], bad["claims"]


@LINUX_ONLY
@pytest.mark.parametrize("mode", _mode_params())
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="cli.py:495 derives the project slug from --cwd as decoded by the locale: "
    "a non-ASCII project directory under a non-UTF-8 locale is never captured (ascii) "
    "or is tagged with a mojibake project name (latin1)",
)
def test_non_ascii_project_directory_is_tagged_by_its_name_under_a_non_utf8_locale(
    tmp_path, mode, request
):
    # derive_slug takes the first segment beneath HOME; clean_env's HOME is
    # <state>/.home, so the cwd is built under each run's own HOME.
    def args_for(name: str) -> list[str]:
        home = tmp_path / name / ".home"
        return ["--cwd", f"{home}/café/notes", "--message-from-stdin"]

    stdin = b"See https://fixturehost.org/a for the method."

    # Positive control: UTF-8 mode posts one item tagged with the directory's name.
    good = _run_cli(tmp_path, "utf8", "utf8", None, args_for("utf8"), stdin)
    assert good["errors"] == []
    assert "project:café" in good["tags"]
    assert good["claims"] == [["See https://fixturehost.org/a for the method.", "café"]]

    # Defect. ascii: the slug carries lone surrogates, the real ZoteroClient's
    # JSON encoder raises on them, and the URL is reported as an error with no
    # POST. latin1: the POST goes out tagged "project:cafÃ©".
    bad = _run_cli(tmp_path, mode, mode, _locpath_for(mode, request), args_for(mode), stdin)
    with known_defect():
        assert bad["errors"] == [], bad["errors"]
        assert "project:café" in bad["tags"], bad["tags"]


REGISTRY_CHILD = r"""
import json, locale
from zotero_capture import registry, staleness

root, when = registry.resolve_pinned(own_root=None)
manifest = None if root is None else root / ".claude-plugin" / "plugin.json"
print(json.dumps({
    "encoding": locale.getpreferredencoding(False),
    "found": bool(manifest is not None and manifest.is_file()),
    "when": when.isoformat() if when else None,
    "installed": staleness.installed_version(),
}))
"""


@LINUX_ONLY
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="registry.py:86 reads installed_plugins.json with the locale codec: under an "
    "ASCII locale a non-ASCII install path makes resolve_pinned return (None, None), "
    "so installed_version() is '' and the stale-root guard reports UNKNOWN",
)
def test_registry_with_a_non_ascii_install_path_resolves_under_an_ascii_locale(tmp_path):
    def run(mode: str) -> dict:
        state = tmp_path / mode
        state.mkdir()
        env = _locale_env(state, mode)
        # The registry's real default location: REGISTRY_PATH is Path.home()
        # based, and clean_env points HOME into the sandbox.
        home = Path(env["HOME"])
        install = home / "plugins" / "café" / "0.66.0"
        (install / ".claude-plugin").mkdir(parents=True)
        (install / ".claude-plugin" / "plugin.json").write_text(
            '{"version": "9.9.9"}', encoding="utf-8"
        )
        reg = home / ".claude" / "plugins" / "installed_plugins.json"
        reg.parent.mkdir(parents=True)
        # Written the way a Node writer does: raw UTF-8, non-ASCII not escaped.
        reg.write_text(
            json.dumps(
                {
                    "plugins": {
                        "zotero-provenance@market": [
                            {"installPath": str(install), "lastUpdated": "2026-12-01T00:00:00Z"}
                        ]
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        report = _run_child(REGISTRY_CHILD, [], env)
        _assert_locale_took(report, mode)
        return report

    expected = {"found": True, "when": "2026-12-01T00:00:00+00:00", "installed": "9.9.9"}
    good = run("utf8")
    assert {k: good[k] for k in expected} == expected

    bad = run("ascii")
    with known_defect():
        assert {k: bad[k] for k in expected} == expected, bad


# A refusal line as the shell hooks append it: raw UTF-8, here in `detail`.
HEALTH_LOG_WITH_UTF8 = (
    '{"ts": "%s", "event": "hook-terminated", "detail": "root /opt/café timed out"}\n'
)

HEALTH_SHIM = SCRIPTS / "zotero_capture_health.py"


def _health_state(tmp_path: Path, name: str) -> Path:
    state = tmp_path / name
    state.mkdir()
    stamp = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    (state / "capture.log").write_bytes((HEALTH_LOG_WITH_UTF8 % stamp).encode("utf-8"))
    return state


LOG_READER_CHILD = r"""
import json, locale, os
from datetime import datetime, timedelta
from pathlib import Path
from zotero_capture.health import evaluate
from zotero_capture.health_cli import _log_lines

with _log_lines(Path(os.environ["ZOTERO_CAPTURE_STATE_DIR"])) as lines:
    warnings = evaluate(lines, pinned_root=None, now=datetime.now().astimezone(),
                        window=timedelta(hours=24))
print(json.dumps({"encoding": locale.getpreferredencoding(False), "warnings": warnings}))
"""


@LINUX_ONLY
@pytest.mark.parametrize("mode", ["utf8", "ascii"])
def test_health_log_reader_counts_raw_utf8_lines_under_any_locale(tmp_path, mode):
    """Guards `errors="replace"` in health_cli._log_lines.

    The log is opened with the locale codec; without the error handler the
    ASCII locale raises UnicodeDecodeError on the hook's UTF-8 line.
    """
    state = _health_state(tmp_path, mode)
    report = _run_child(LOG_READER_CHILD, [], _locale_env(state, mode))
    _assert_locale_took(report, mode)
    assert len(report["warnings"]) == 1
    assert report["warnings"][0].startswith(
        "1 refusal(s) recorded in the last 24 hours (hook-terminated; newest "
    )
    # Negative half: the UTF-8 line was not misread as an unreadable tail.
    assert not any("unreadable" in w for w in report["warnings"])


def _run_health_shim(state: Path, mode: str, locpath: Path | None):
    return subprocess.run(
        [sys.executable, str(HEALTH_SHIM)],
        capture_output=True,
        env=_locale_env(state, mode, locpath),
        timeout=120,
    )


@LINUX_ONLY
@pytest.mark.parametrize("mode", _mode_params())
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="health_cli.py:270 prints warnings containing U+2014 to a locale-encoded "
    "stdout: under an ASCII or Latin-1 locale the first warning raises "
    "UnicodeEncodeError and the SessionStart hook reports only 'the health check "
    "itself failed'",
)
def test_health_check_prints_its_warnings_under_a_non_utf8_locale(tmp_path, mode, request):
    # Positive control: the hook's own entry point under UTF-8 prints the warning.
    good = _run_health_shim(_health_state(tmp_path, "utf8"), "utf8", None)
    out = good.stdout.decode("utf-8")
    assert good.returncode == 0, good.stderr.decode("utf-8", "replace")
    assert "  - 1 refusal(s) recorded in the last 24 hours (hook-terminated; newest " in out

    bad = _run_health_shim(_health_state(tmp_path, mode), mode, _locpath_for(mode, request))
    with known_defect():
        assert bad.returncode == 0, bad.stderr.decode("utf-8", "replace")[-300:]
        assert b"  - 1 refusal(s) recorded in the last 24 hours (hook-terminated; newest " in (
            bad.stdout
        )


# --------------------------------------------------------------------------
# Health: timestamps, windows, DST
# --------------------------------------------------------------------------


def test_parse_ts_accepts_both_offset_spellings_and_drops_naive():
    expected = datetime(2026, 11, 1, 1, 30, tzinfo=EDT)
    # `date +%z` / strftime("%z") spelling, and the colon spelling.
    assert _parse_ts("2026-11-01T01:30:00-0400") == expected
    assert _parse_ts("2026-11-01T01:30:00-04:00") == expected
    assert _parse_ts("2026-11-01T05:30:00Z") == expected
    assert _parse_ts("2026-11-01T01:30:00+0545").utcoffset() == timedelta(hours=5, minutes=45)
    # A naive stamp cannot be placed on the timeline; it is dropped, not guessed.
    assert _parse_ts("2026-11-01T01:30:00") is None
    assert _parse_ts("2026-11-01") is None
    assert _parse_ts(1762000000) is None


def _refusal(ts: str) -> str:
    return json.dumps({"ts": ts, "event": "hook-terminated"}) + "\n"


def test_health_window_is_absolute_time_across_the_dst_fall_back():
    """01:05 EDT is 65 minutes before 01:10 EST, not 5; 01:50 EDT is 20 minutes before.

    A wall-clock comparison inverts both: it would count the 01:05 record and
    call the 01:50 one future-dated.
    """
    now = datetime(2026, 11, 1, 1, 10, tzinfo=EST)
    lines = [
        _refusal("2026-11-01T01:05:00-0400"),
        _refusal("2026-11-01T01:50:00-0400"),
    ]
    warnings = evaluate(lines, pinned_root=None, now=now, window=timedelta(hours=1))
    assert warnings == [
        "1 refusal(s) recorded in the last hour (hook-terminated; newest "
        "2026-11-01T01:50:00-04:00) — capture declined to write rather than writing"
    ]


def test_future_horizon_is_absolute_across_offsets():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    lines = [
        # 07:30 EST is 12:30 UTC: inside the one-hour skew allowance.
        _refusal("2026-12-15T07:30:00-0500"),
        # 23:30 +1400 is 09:30 UTC on the 15th: in the past, not future.
        _refusal("2026-12-15T23:30:00+1400"),
        # 09:00 EST is 14:00 UTC: two hours ahead, a clock problem.
        _refusal("2026-12-15T09:00:00-0500"),
    ]
    warnings = evaluate(lines, pinned_root=None, now=now, window=timedelta(hours=24))
    assert warnings == [
        "1 record(s) are dated in the future — a clock is wrong, and they would "
        "otherwise be treated as recent faults indefinitely",
        "2 refusal(s) recorded in the last 24 hours (hook-terminated; newest "
        "2026-12-15T07:30:00-05:00) — capture declined to write rather than writing",
    ]


@pytest.mark.parametrize(
    ("minutes", "label"),
    [
        # 0.66.0 floored these to "0 hours" and "hour" (found by this audit,
        # fixed on master before it merged).
        pytest.param(30, "30 minutes", id="half-hour"),
        pytest.param(90, "1.5 hours", id="ninety-minutes"),
    ],
)
def test_refusal_warning_states_a_fractional_window_truthfully(minutes, label):
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    lines = [_refusal("2026-12-15T11:50:00+0000")]

    # Positive control: a whole-hour window is labelled exactly.
    whole = evaluate(lines, pinned_root=None, now=now, window=timedelta(hours=2))
    assert len(whole) == 1 and "1 refusal(s) recorded in the last 2 hours (" in whole[0]

    warnings = evaluate(lines, pinned_root=None, now=now, window=timedelta(minutes=minutes))
    assert len(warnings) == 1
    assert warnings[0].startswith(f"1 refusal(s) recorded in the last {label} ("), warnings[0]


def _run_health(tmp_path: Path, name: str, window: str) -> subprocess.CompletedProcess:
    state = tmp_path / name
    state.mkdir()
    stamp = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    (state / "capture.log").write_text(_refusal(stamp), encoding="utf-8")
    env = _locale_env(state, "utf8")
    env["ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS"] = window
    return subprocess.run(
        [sys.executable, "-m", "zotero_capture.health_cli"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


def _window_bug(raw: str):
    return pytest.param(
        raw,
        id=raw,
        marks=pytest.mark.xfail(
            strict=True,
            raises=KnownDefect,
            reason="health_cli.py:69 builds timedelta(hours=...) from the env var unchecked: "
            "'inf' and 'nan' raise in timedelta, so the SessionStart health check exits 3 "
            "with a traceback instead of reporting",
        ),
    )


@pytest.mark.parametrize(
    "window",
    [
        _window_bug("inf"),
        _window_bug("nan"),
        # Overflowed `now - window` in 0.66.0 (found by this audit); master's
        # health._cutoff now clamps it, so it is a plain regression case.
        pytest.param("1e8", id="1e8"),
    ],
)
def test_health_window_env_var_cannot_crash_the_checker(tmp_path, window):
    # Positive control: an ordinary window reports the refusal and exits 0.
    good = _run_health(tmp_path, "good", "24")
    assert good.returncode == 0, good.stderr
    assert "1 refusal(s) recorded in the last 24 hours (" in good.stdout

    bad = _run_health(tmp_path, "bad", window)
    with known_defect():
        assert bad.returncode == 0, bad.stderr[-400:]
    assert "1 refusal(s) recorded in the last " in bad.stdout


# --------------------------------------------------------------------------
# Capture claims: naive vs aware, offsets
# --------------------------------------------------------------------------


def _fake_zotero() -> MagicMock:
    z = MagicMock()
    z.item_exists.return_value = False
    z.post_webpage_item.side_effect = lambda **kw: kw["item_key"]
    return z


def _posted_urls(z: MagicMock) -> list[str]:
    return [c.kwargs["url_canonical"] for c in z.post_webpage_item.call_args_list]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="capture.py:158 catches only ValueError, so a naive claimed_at (which "
    "sqlite_cache.reserve_url:479 stores unchanged from a naive `now`) raises TypeError "
    "and the URL fails as 'unexpected' on every capture, never recovered",
)
def test_a_naive_claim_stamp_is_judged_like_an_aware_one(tmp_db):
    init_db(tmp_db)
    aware_url = "https://fixturehost.org/aware"
    naive_url = "https://fixturehost.org/naive"
    two_weeks_ago = datetime(2026, 12, 1, 10, 0)
    reserve_url(
        tmp_db,
        aware_url,
        date(2026, 12, 1),
        pending_key="AAAA2345",
        now=two_weeks_ago.replace(tzinfo=timezone.utc),
    )
    reserve_url(tmp_db, naive_url, date(2026, 12, 1), pending_key="BBBB2345", now=two_weeks_ago)
    assert lookup_url(tmp_db, naive_url)["claimed_at"] == "2026-12-01T10:00:00"

    z = _fake_zotero()
    result = capture_message(
        message=f"See {aware_url} and {naive_url} for details.",
        project_slug="proj",
        context=None,
        today=date(2026, 12, 15),
        db_path=tmp_db,
        zotero=z,
        title_fetcher=lambda url: "T",
        now=datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
    )

    # Positive control: the aware stale claim is asked about, released, re-POSTed.
    z.item_exists.assert_any_call("AAAA2345")
    assert aware_url in _posted_urls(z)

    # Defect: the naive one raises out of the age computation instead.
    with known_defect():
        assert result.errors == []
        assert _posted_urls(z) == [aware_url, naive_url]
        assert result.urls_new == 2


def test_claim_age_is_absolute_across_writer_offsets(tmp_db):
    """A stale claim stamped +14:00 and a fresh one stamped -12:00.

    Read as wall-clock times both verdicts invert: the stale stamp looks hours in
    the future (age negative, "fresh") and the fresh one looks twelve hours old.
    """
    init_db(tmp_db)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    stale_url = "https://fixturehost.org/stale"
    fresh_url = "https://fixturehost.org/fresh"
    reserve_url(
        tmp_db,
        stale_url,
        date(2026, 12, 15),
        pending_key="CCCC2345",
        now=(now - timedelta(seconds=STALE_CLAIM_S + 10)).astimezone(timezone(timedelta(hours=14))),
    )
    reserve_url(
        tmp_db,
        fresh_url,
        date(2026, 12, 15),
        pending_key="DDDD2345",
        now=(now - timedelta(seconds=10)).astimezone(timezone(timedelta(hours=-12))),
    )

    z = _fake_zotero()
    result = capture_message(
        message=f"See {stale_url} and {fresh_url}.",
        project_slug="proj",
        context=None,
        today=date(2026, 12, 15),
        db_path=tmp_db,
        zotero=z,
        title_fetcher=lambda url: "T",
        now=now,
    )
    assert result.errors == []
    # The stale claim was questioned and replaced by a fresh POST...
    assert [c.args for c in z.item_exists.call_args_list] == [("CCCC2345",)]
    assert _posted_urls(z) == [stale_url]
    assert result.urls_new == 1
    # ...and the fresh one, another session's POST in flight, left alone.
    assert result.urls_deferred == [fresh_url]
    assert lookup_url(tmp_db, fresh_url)["pending_key"] == "DDDD2345"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="claims.py:164 shows the UTC date of a claim's last_seen, while the Zotero "
    "seen: tag and accessDate use the local date: an evening capture west of UTC is "
    "listed under the next day",
)
def test_claim_listing_dates_a_sighting_on_the_same_day_as_its_seen_tag(tmp_db):
    init_db(tmp_db)
    # One instant, as cli.main sees it at 20:30 in New York in December:
    # date.today() is the local date, the capture clock is UTC.
    instant = datetime(2026, 12, 16, 1, 30, tzinfo=timezone.utc)
    local_day = instant.astimezone(EST).date()
    url = "https://fixturehost.org/evening"
    z = _fake_zotero()
    result = capture_message(
        message=f"The evening figures are at {url} today.",
        project_slug="proj",
        context=None,
        today=local_day,
        db_path=tmp_db,
        zotero=z,
        title_fetcher=lambda u: "T",
        now=instant,
    )
    assert result.errors == [] and result.claims_recorded == 1

    # Positive control: Zotero records the sighting on the local day.
    posted = z.post_webpage_item.call_args.kwargs
    assert "seen:2026-12-15" in posted["tags"]
    assert posted["access_date"] == "2026-12-15"

    # Defect: the claim listing dates the same sighting a day later.
    lines = format_claims(claims_for_url(tmp_db, url), show_url=False)
    assert len(lines) == 1
    with known_defect():
        assert lines[0].startswith("  2026-12-15  [proj] "), lines[0]


# --------------------------------------------------------------------------
# Operation journal: "newest first" across the fall-back
# --------------------------------------------------------------------------


def _journal(db: Path, starts: list[tuple[str, str]]) -> None:
    """Start records exactly as OperationJournal._write spells them (%z, no colon)."""
    path = journal_path(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for op_id, ts in starts:
            fh.write(
                json.dumps(
                    {
                        "event": "start",
                        "args": "",
                        "pid": 1,
                        "op_id": op_id,
                        "command": "retire",
                        "ts": ts,
                    }
                )
                + "\n"
            )


def test_unfinished_operations_are_newest_first_across_the_fall_back(tmp_path):
    """0.66.0 sorted the ts STRING (found by this audit, fixed on master)."""
    # Positive control: one offset, string order is time order.
    same = tmp_path / "same" / "url_index.db"
    _journal(same, [("x", "2026-10-31T01:00:00-0400"), ("y", "2026-10-31T01:20:00-0400")])
    assert [o["op_id"] for o in unfinished_operations(same)] == ["y", "x"]

    # 01:50 EDT is 05:50 UTC; 01:10 EST, forty minutes of real time later, is 06:10 UTC.
    fall = tmp_path / "fall" / "url_index.db"
    _journal(fall, [("edt", "2026-11-01T01:50:00-0400"), ("est", "2026-11-01T01:10:00-0500")])
    assert [o["op_id"] for o in unfinished_operations(fall)] == ["est", "edt"]


# --------------------------------------------------------------------------
# Dates in tags and in the plugin registry
# --------------------------------------------------------------------------


def _item(*tags: str) -> dict:
    return {"data": {"tags": [{"tag": t} for t in tags]}}


def test_seen_dates_accept_real_calendar_dates_only():
    item = _item(
        "seen:2028-02-29",  # leap day: real
        "seen:2026-02-29",  # not a leap year
        "seen:2026-13-01",  # no month 13
        "seen:２０２６-12-15",  # fullwidth digits match \d, not ISO
        "seen:2026-12-15",
        "seen:2026-12-15T10:00:00",  # a timestamp is not a seen date
        "context:general",
    )
    assert seen_dates(item) == [date(2026, 12, 15), date(2028, 2, 29)]


def _registry(path: Path, install: Path, stamps: list[str]) -> Path:
    path.write_text(
        json.dumps(
            {
                "plugins": {
                    "zotero-provenance@market": [
                        {"installPath": str(install), "lastUpdated": s} for s in stamps
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    return path


def test_registry_newest_stamp_is_absolute_time_not_string_order(tmp_path):
    install = tmp_path / "root"
    install.mkdir()
    # Positive control: one stamp, parsed with its "Z".
    one = _registry(tmp_path / "one.json", install, ["2026-11-01T05:50:00Z"])
    assert resolve_pinned(own_root=None, registry_path=one) == (
        install.resolve(),
        datetime(2026, 11, 1, 5, 50, tzinfo=timezone.utc),
    )
    # 01:10 EST (06:10 UTC) is newer than 01:50 EDT (05:50 UTC) although it sorts
    # first as a string; the naive stamp sorts last as a string and is ignored.
    many = _registry(
        tmp_path / "many.json",
        install,
        ["2026-11-01T01:50:00-04:00", "2026-11-01T01:10:00-05:00", "2026-11-01T23:00:00"],
    )
    root, when = resolve_pinned(own_root=None, registry_path=many)
    assert root == install.resolve()
    assert when == datetime(2026, 11, 1, 6, 10, tzinfo=timezone.utc)
    assert when.utcoffset() == timedelta(hours=-5)


@LINUX_ONLY
def test_locale_harness_really_switches_codec(tmp_path):
    """The locale cases are only evidence if the child's codec really changed."""
    script = "import json, locale, sys; print(json.dumps({'encoding': locale.getpreferredencoding(False), 'fs': sys.getfilesystemencoding()}))"
    seen = {}
    for mode in ("utf8", "ascii"):
        state = tmp_path / mode
        state.mkdir()
        report = _run_child(script, [], _locale_env(state, mode))
        _assert_locale_took(report, mode)
        seen[mode] = codecs.lookup(report["fs"]).name
    assert seen == {"utf8": "utf-8", "ascii": "ascii"}

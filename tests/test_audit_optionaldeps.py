"""Audit: what happens when a tool, an interpreter, a package or a file is absent.

Each test drives the real boundary where one exists (a subprocess for
`ghostcite`, `gh` and the hook interpreter, real bash for `hooks/lib.sh`, real
sqlite files for the state directory) and pairs the absent case with the
present one, so a test that passes cannot be passing because the check never
ran. Nothing here talks to Zotero or the network: the Zotero-facing paths stop
at configuration or at a fake `ghostcite`, and the setup script's API call is
replaced in-process.

Bugs found are kept as strict xfails, so the day one is fixed the suite says so.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from conftest import PLUGIN_ROOT, KnownDefect, clean_env, known_defect

from zotero_capture import __version__, health_cli, registry, staleness
from zotero_capture.config import ConfigError, load_config
from zotero_capture.doi_gate import format_gate_report, run_ghostcite
from zotero_capture.github_visibility import UNKNOWN, read_token, repo_visibility
from zotero_capture.health import REFUSAL_EVENTS
from zotero_capture.health_ledger import (
    acknowledge,
    acknowledge_all,
    count_open,
    open_incident,
    open_incidents,
    roots_recorded,
)
from zotero_capture.opjournal import unfinished_operations
from zotero_capture.sqlite_cache import enqueue_retry, insert_url, retry_queue_depth

LIB = PLUGIN_ROOT / "hooks" / "lib.sh"
STOP_HOOK = PLUGIN_ROOT / "hooks" / "capture-stop.sh"
HEALTH_HOOK = PLUGIN_ROOT / "hooks" / "session-health.sh"
ENTRY = PLUGIN_ROOT / "scripts" / "zotero_capture_main.py"
VERIFY_DOIS = PLUGIN_ROOT / "scripts" / "verify_dois.py"

requires_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")

CONFIG_ENV = {
    "ZOTERO_API_KEY": "not-a-real-key",
    "ZOTERO_LIBRARY_ID": "1",
    "ZOTERO_WEBSOURCES_COLLECTION_KEY": "COLL0001",
}

# What zp_check_deps appends after its JSON record, verbatim.
FIX_HINT = (
    "Install them for that interpreter, or set ZOTERO_PROVENANCE_PYTHON to one that has them."
)


# --- helpers ------------------------------------------------------------------


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    """clean_env, minus any PYTHONPATH the runner set, plus `extra`."""
    env = clean_env(tmp_path / "state")
    env.pop("PYTHONPATH", None)
    env.update(extra)
    return env


def _shadow(tmp_path: Path, module: str) -> Path:
    """A directory that, first on PYTHONPATH, makes `import <module>` fail as if absent."""
    shadow = tmp_path / f"shadow-{module}"
    shadow.mkdir()
    (shadow / f"{module}.py").write_text(
        f"raise ModuleNotFoundError({f'No module named {module!r}'!r}, name={module!r})\n"
    )
    return shadow


def _check_deps(py: str, log: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    """Source the real lib.sh and run its zp_check_deps, as the capture hooks do."""
    return subprocess.run(
        ["bash", "-c", 'source "$1"; zp_check_deps "$2" "$3"', "_", str(LIB), py, str(log)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _executable(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(0o755)
    return path


def _fake_ghostcite(bindir: Path, payload: dict) -> Path:
    """A `ghostcite` that drains stdin with builtins only (PATH holds nothing else)."""
    bindir.mkdir(exist_ok=True)
    return _executable(
        bindir / "ghostcite",
        "#!/bin/sh\nwhile read -r _; do :; done\nprintf '%s' '" + json.dumps(payload) + "'\n",
    )


CLEAN_PAYLOAD = {"findings": [], "summary": {"with_doi": 1, "retraction_source": "rw-2026-12"}}


def _run_stop_hook(env: dict[str, str], text: str) -> subprocess.CompletedProcess:
    payload = json.dumps({"last_assistant_message": text, "session_id": "s1", "cwd": "/tmp"})
    return subprocess.run(
        ["bash", str(STOP_HOOK)],
        input=payload,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _log_records(log: Path) -> list[dict]:
    out = []
    for line in log.read_text().splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


# --- hooks/lib.sh: zp_check_deps ----------------------------------------------


def test_check_deps_passes_a_complete_interpreter_and_names_a_missing_package(
    tmp_path: Path,
) -> None:
    log = tmp_path / "capture.log"

    # Positive control: the interpreter running this suite has every package.
    ok = _check_deps(sys.executable, log, _env(tmp_path))
    assert ok.returncode == 0, ok.stderr
    assert not log.exists()

    # httpx is on the checked list; hiding it must refuse and say which.
    env = _env(tmp_path, PYTHONPATH=str(_shadow(tmp_path, "httpx")))
    refused = _check_deps(sys.executable, log, env)
    assert refused.returncode == 1
    lines = log.read_text().splitlines()
    record = json.loads(lines[0])
    assert record["event"] == "missing-dependencies"
    assert record["missing"] == "httpx"
    assert record["python"] == sys.executable
    assert lines[1:] == [f"zotero-provenance: {sys.executable} cannot import: httpx", FIX_HINT]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="hooks/lib.sh zp_check_deps omits defusedxml, which title_fetcher imports at module scope",
)
def test_check_deps_names_a_missing_defusedxml(tmp_path: Path) -> None:
    env = _env(tmp_path, PYTHONPATH=str(_shadow(tmp_path, "defusedxml")))

    # The capture entry point really cannot start without it.
    probe = subprocess.run(
        [sys.executable, "-c", "import zotero_capture.cli"],
        env={**env, "PYTHONPATH": f"{env['PYTHONPATH']}{os.pathsep}{PLUGIN_ROOT / 'scripts'}"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert probe.returncode == 1
    assert "ModuleNotFoundError: No module named 'defusedxml'" in probe.stderr

    # Positive control: unshadowed, the check passes.
    ok_log = tmp_path / "ok.log"
    assert _check_deps(sys.executable, ok_log, _env(tmp_path)).returncode == 0
    assert not ok_log.exists()

    log = tmp_path / "capture.log"
    refused = _check_deps(sys.executable, log, env)
    with known_defect():
        assert refused.returncode == 1
    assert json.loads(log.read_text().splitlines()[0])["missing"] == "defusedxml"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="hooks/lib.sh zp_check_deps returns 0 for an interpreter that does not exist",
)
def test_check_deps_refuses_an_interpreter_that_does_not_exist(tmp_path: Path) -> None:
    # Positive control.
    ok_log = tmp_path / "ok.log"
    assert _check_deps(sys.executable, ok_log, _env(tmp_path)).returncode == 0
    assert not ok_log.exists()

    absent = str(tmp_path / "no-such-python")
    log = tmp_path / "capture.log"
    refused = _check_deps(absent, log, _env(tmp_path))
    with known_defect():
        assert refused.returncode == 1
    record = json.loads(log.read_text().splitlines()[0])
    assert record["event"] in REFUSAL_EVENTS
    assert record["python"] == absent
    assert record["ts"]


# --- the capture hook end to end ------------------------------------------------


@requires_jq
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="capture-stop.sh with defusedxml absent writes a raw ImportError traceback, "
    "not a missing-dependencies record",
)
def test_stop_hook_records_a_missing_defusedxml_rather_than_a_traceback(
    tmp_path: Path,
) -> None:
    text = "see https://fixturehost.org/paper"

    # Positive control: a package on the checked list produces the record.
    httpx_env = _env(
        tmp_path / "a",
        ZOTERO_PROVENANCE_PYTHON=sys.executable,
        PYTHONPATH=str(_shadow(tmp_path, "httpx")),
    )
    assert _run_stop_hook(httpx_env, text).returncode == 0
    httpx_log = Path(httpx_env["ZOTERO_CAPTURE_STATE_DIR"]) / "capture.log"
    assert [r["missing"] for r in _log_records(httpx_log)] == ["httpx"]

    env = _env(
        tmp_path / "b",
        ZOTERO_PROVENANCE_PYTHON=sys.executable,
        PYTHONPATH=str(_shadow(tmp_path, "defusedxml")),
    )
    proc = _run_stop_hook(env, text)
    assert proc.returncode == 0
    log = Path(env["ZOTERO_CAPTURE_STATE_DIR"]) / "capture.log"
    with known_defect():
        assert "Traceback" not in log.read_text()
    assert [r.get("missing") for r in _log_records(log)] == ["defusedxml"]


@requires_jq
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="capture-stop.sh with an absent interpreter logs only an undated plaintext "
    "`timeout: failed to run command` line",
)
def test_stop_hook_with_no_interpreter_leaves_a_dated_record(tmp_path: Path) -> None:
    text = "see https://fixturehost.org/paper"

    # Positive control: a refusal the hook does recognise is a dated record.
    shadowed = _env(
        tmp_path / "a",
        ZOTERO_PROVENANCE_PYTHON=sys.executable,
        PYTHONPATH=str(_shadow(tmp_path, "httpx")),
    )
    assert _run_stop_hook(shadowed, text).returncode == 0
    first = _log_records(Path(shadowed["ZOTERO_CAPTURE_STATE_DIR"]) / "capture.log")[0]
    assert first["event"] == "missing-dependencies" and first["ts"]

    absent = str(tmp_path / "no-such-python")
    env = _env(tmp_path / "b", ZOTERO_PROVENANCE_PYTHON=absent)
    assert _run_stop_hook(env, text).returncode == 0
    log = Path(env["ZOTERO_CAPTURE_STATE_DIR"]) / "capture.log"
    lines = log.read_text().splitlines()
    assert lines, "the hook left no trace at all"
    with known_defect(json.JSONDecodeError):
        records = [json.loads(line) for line in lines]  # every line one health can read
    assert all(r["ts"] for r in records)
    assert records[0]["event"] in REFUSAL_EVENTS
    assert records[0]["python"] == absent


def test_health_hook_says_when_its_interpreter_is_absent(tmp_path: Path) -> None:
    """The SessionStart hook already does what the capture hooks do not."""
    # Positive control: a working interpreter and an empty state is silence.
    ok_env = _env(tmp_path / "a", ZOTERO_PROVENANCE_PYTHON=sys.executable)
    ok = subprocess.run(
        ["bash", str(HEALTH_HOOK)], env=ok_env, capture_output=True, text=True, timeout=60
    )
    assert (ok.returncode, ok.stdout) == (0, "")

    absent = str(tmp_path / "no-such-python")
    env = _env(tmp_path / "b", ZOTERO_PROVENANCE_PYTHON=absent)
    proc = subprocess.run(
        ["bash", str(HEALTH_HOOK)], env=env, capture_output=True, text=True, timeout=60
    )
    errlog = Path(env["ZOTERO_CAPTURE_STATE_DIR"]) / "health-errors.log"
    assert proc.returncode == 0
    assert proc.stdout == (
        f"zotero-provenance: the health check could not run "
        f"(no usable python3 ({absent})); see {errlog}\n"
    )
    assert errlog.read_text().rstrip("\n").endswith(f" no usable python3 ({absent})")


# --- ghostcite (doi_gate, verify_dois.py) --------------------------------------


def test_run_ghostcite_absent_binary_is_unavailable_not_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    result = run_ghostcite(["10.1234/abc"])  # the real subprocess.run
    assert result.unavailable == "ghostcite is not installed (pipx install ghostcite)"
    assert (result.submitted, result.checked, result.findings) == (1, 0, [])
    assert format_gate_report(result, by_url={}) == [
        "could not check: ghostcite is not installed (pipx install ghostcite)",
        "No conclusion either way -- this is not a clean result.",
    ]

    # Positive control: the same call with a ghostcite on PATH reads its JSON.
    bindir = tmp_path / "bin"
    _fake_ghostcite(bindir, CLEAN_PAYLOAD)
    monkeypatch.setenv("PATH", str(bindir))
    clean = run_ghostcite(["10.1234/abc"])
    assert clean.unavailable == ""
    assert (clean.submitted, clean.checked, clean.findings) == (1, 1, [])
    assert clean.retraction_source == "rw-2026-12"


def test_run_ghostcite_not_executable_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = tmp_path / "bin"
    tool = _fake_ghostcite(bindir, CLEAN_PAYLOAD)
    tool.chmod(0o644)
    monkeypatch.setenv("PATH", str(bindir))
    result = run_ghostcite(["10.1234/abc"])
    assert (
        result.unavailable
        == "ghostcite could not be run: [Errno 13] Permission denied: 'ghostcite'"
    )
    assert (result.checked, result.findings) == (0, [])

    # Positive control: the same file, executable.
    tool.chmod(0o755)
    assert run_ghostcite(["10.1234/abc"]).unavailable == ""


def _verify_dois(env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(VERIFY_DOIS)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_verify_dois_without_ghostcite_exits_two_with_a_sentence(tmp_path: Path) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    env = _env(tmp_path, PATH=str(empty), **CONFIG_ENV)
    db = Path(env["ZOTERO_CAPTURE_STATE_DIR"]) / "url_index.db"
    insert_url(db, "https://doi.org/10.1234/abc", "KEY00001", date(2026, 12, 1))

    proc = _verify_dois(env)
    assert proc.returncode == 2, proc.stderr
    assert proc.stdout == (
        "library rows : 1\n"
        "DOIs found   : 1\n"
        "could not check: ghostcite is not installed (pipx install ghostcite)\n"
        "No conclusion either way -- this is not a clean result.\n"
    )

    # Positive control: a ghostcite on PATH, same index, exit 0.
    bindir = tmp_path / "bin"
    _fake_ghostcite(bindir, CLEAN_PAYLOAD)
    ok = _verify_dois({**env, "PATH": str(bindir)})
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout == (
        "library rows : 1\n"
        "DOIs found   : 1\n"
        "submitted     : 1\n"
        "checked       : 1\n"
        "findings      : 0\n"
        "retraction db : rw-2026-12\n"
    )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="verify_dois.py on an install with no url_index.db raises sqlite3.OperationalError "
    "instead of reporting zero rows",
)
def test_verify_dois_dry_run_before_any_capture_reports_zero_rows(tmp_path: Path) -> None:
    # Positive control: an index with one DOI row.
    present = _env(tmp_path / "a", **CONFIG_ENV)
    db = Path(present["ZOTERO_CAPTURE_STATE_DIR"]) / "url_index.db"
    insert_url(db, "https://doi.org/10.1234/abc", "KEY00001", date(2026, 12, 1))
    ok = subprocess.run(
        [sys.executable, str(VERIFY_DOIS), "--dry-run"],
        env=present,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (ok.returncode, ok.stdout) == (0, "library rows : 1\nDOIs found   : 1\n"), ok.stderr

    # A fresh install: configured, no capture has run, so no state dir exists.
    fresh = _env(tmp_path / "b", **CONFIG_ENV)
    shutil.rmtree(fresh["ZOTERO_CAPTURE_STATE_DIR"])
    proc = subprocess.run(
        [sys.executable, str(VERIFY_DOIS), "--dry-run"],
        env=fresh,
        capture_output=True,
        text=True,
        timeout=60,
    )
    with known_defect():
        assert "Traceback" not in proc.stderr
    assert (proc.returncode, proc.stdout) == (0, "library rows : 0\nDOIs found   : 0\n")


# --- gh (github_visibility) -----------------------------------------------------


def test_read_token_without_gh_is_empty_and_a_present_gh_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert read_token({}) == ""  # gh absent: the real subprocess raises, read_token absorbs

    # Positive control: a gh on PATH is asked, and its answer stripped.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _executable(bindir / "gh", '#!/bin/sh\n[ "$1 $2" = "auth token" ] && printf "tok-123\\n"\n')
    monkeypatch.setenv("PATH", str(bindir))
    assert read_token({}) == "tok-123"
    # The environment wins without asking gh.
    assert read_token({"GITHUB_TOKEN": " env-tok "}) == "env-tok"

    # A gh that is present but logged out is "no token", not its stderr.
    _executable(bindir / "gh", "#!/bin/sh\necho 'not logged in' >&2\nexit 1\n")
    assert read_token({}) == ""


def test_repo_visibility_without_a_token_never_asks_github() -> None:
    class NoCalls:
        calls = 0

        def get(self, *_a, **_k):
            NoCalls.calls += 1
            raise AssertionError("no request may be made without a token")

    class Ok:
        status_code = 200

    class Client:
        def get(self, url, headers):
            assert headers["Authorization"] == "Bearer tok"
            return Ok()

    assert repo_visibility(("o", "r"), client=NoCalls(), token="") == UNKNOWN
    assert NoCalls.calls == 0
    # Positive control: with a token the request is made and a 200 is visible.
    assert repo_visibility(("o", "r"), client=Client(), token="tok") == "visible"


# --- absent state files -----------------------------------------------------------


def test_health_cli_with_no_state_dir_is_silent_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(state))
    monkeypatch.delenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raising=False)
    monkeypatch.setattr(registry, "REGISTRY_PATH", tmp_path / "no-registry.json")

    assert health_cli.main([]) == 0
    assert capsys.readouterr() == ("", "")
    assert health_cli.main(["--list-incidents"]) == 0
    assert capsys.readouterr() == ("zotero-provenance: no open integrity incidents\n", "")
    assert health_cli.main(["--ack", "abc"]) == 1
    assert capsys.readouterr() == ("", "zotero-provenance: no open incident with id abc\n")
    assert not state.exists(), "a read-only check created the state directory"

    # Positive control: a recent refusal in the log is reported.
    state.mkdir()
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z")
    (state / "capture.log").write_text(
        json.dumps({"ts": ts, "event": "configuration-error", "detail": "x"}) + "\n"
    )
    assert health_cli.main([]) == 0
    out = capsys.readouterr().out
    assert out.startswith("zotero-provenance: capture faults were recorded\n")
    assert "1 refusal(s) recorded in the last 24 hours (configuration-error; newest" in out


def test_ledger_queue_and_journal_readers_on_absent_files(tmp_path: Path) -> None:
    ledger = tmp_path / "state" / "health.db"
    index = tmp_path / "state" / "url_index.db"

    assert count_open(ledger) == 0
    assert open_incidents(ledger) == []
    assert roots_recorded(ledger) == frozenset()
    assert acknowledge(ledger, ["abc"]) == []
    assert acknowledge_all(ledger) == 0
    assert retry_queue_depth(index) == 0
    assert unfinished_operations(index) == []
    assert not (tmp_path / "state").exists(), "a reader created what it was asked about"

    # Positive controls: the same readers see what is written.
    open_incident(
        ledger, incident_id="i1", url=None, root="/r", pinned_root=None, kind="stale", ts="t"
    )
    assert count_open(ledger) == 1
    assert roots_recorded(ledger) == frozenset({"/r"})
    assert acknowledge(ledger, ["i1"]) == ["i1"]
    assert enqueue_retry(
        index,
        url_canonical="https://fixturehost.org/a",
        project="p",
        context=None,
        seen_date="2026-12-01",
        error="boom",
        now="2026-12-01T00:00:00Z",
    )
    assert retry_queue_depth(index) == 1


def test_registry_and_installed_version_absent_mean_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert registry.resolve_pinned(own_root=None, registry_path=tmp_path / "nope.json") == (
        None,
        None,
    )
    monkeypatch.setenv("ZOTERO_PROVENANCE_INSTALLED_MANIFEST", str(tmp_path / "nope.json"))
    assert staleness.installed_version() == ""
    # Unknown does not refuse: an unreadable registry must not switch capture off.
    assert staleness.stale_reason(__version__, "") == ""

    # Positive controls.
    root = tmp_path / "root"
    root.mkdir()
    reg = tmp_path / "installed_plugins.json"
    reg.write_text(
        json.dumps(
            {
                "plugins": {
                    "zotero-provenance@m": [
                        {"installPath": str(root), "lastUpdated": "2026-12-01T00:00:00Z"}
                    ]
                }
            }
        )
    )
    assert registry.resolve_pinned(own_root=None, registry_path=reg) == (
        root.resolve(),
        datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    manifest = tmp_path / "plugin.json"
    manifest.write_text('{"version": "9.9.9"}')
    monkeypatch.setenv("ZOTERO_PROVENANCE_INSTALLED_MANIFEST", str(manifest))
    assert staleness.installed_version() == "9.9.9"


# --- absent configuration ---------------------------------------------------------


def test_load_config_names_every_missing_variable(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as info:
        load_config({"ZOTERO_LIBRARY_ID": "1"})
    assert str(info.value) == (
        "missing required environment variable(s): ZOTERO_API_KEY, "
        "ZOTERO_WEBSOURCES_COLLECTION_KEY\n"
        "Set them in your shell or in ~/.config/zotero-provenance/secrets.env "
        "(run `/zotero-setup` to create it)."
    )
    # Positive control.
    config = load_config({**CONFIG_ENV, "ZOTERO_CAPTURE_STATE_DIR": str(tmp_path)})
    assert (config.library_id, config.library_type, config.db_path) == (
        "1",
        "user",
        tmp_path / "url_index.db",
    )


def test_triage_without_configuration_exits_one_and_records_it(tmp_path: Path) -> None:
    env = _env(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(ENTRY), "--triage", "https://fixturehost.org/a"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1
    assert proc.stderr.splitlines()[0] == (
        "zotero-provenance: missing required environment variable(s): ZOTERO_API_KEY, "
        "ZOTERO_LIBRARY_ID, ZOTERO_WEBSOURCES_COLLECTION_KEY"
    )
    records = _log_records(Path(env["ZOTERO_CAPTURE_STATE_DIR"]) / "capture.log")
    assert [r["event"] for r in records] == ["configuration-error"]

    # Positive control: configured, triage of a URL the (absent) index lacks is
    # a plain "not found", and the index it opened is empty, not a crash.
    configured = {**env, **CONFIG_ENV}
    db = tmp_path / "fresh" / "url_index.db"
    ok = subprocess.run(
        [
            sys.executable,
            str(ENTRY),
            "--triage",
            "https://fixturehost.org/a",
            "--db-path",
            str(db),
        ],
        env={**configured, "ZOTERO_PROVENANCE_INSTALLED_MANIFEST": str(tmp_path / "none")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ok.returncode == 2, ok.stderr
    # An unreadable installed manifest is "unknown", which warns and proceeds.
    assert ok.stderr == (
        "cannot compare plugin versions (running '0.66.0', installed ''); capturing anyway\n"
        "URL not found in capture cache: https://fixturehost.org/a\n"
    ).replace("0.66.0", __version__)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM url_index").fetchone() == (0,)


def test_setup_without_an_api_key_and_no_tty_stops_with_a_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import zotero_setup

    class NotATty(io.StringIO):
        def isatty(self) -> bool:
            return False

    class Reached(Exception):
        pass

    def key_info(api_key: str) -> dict:
        raise Reached(api_key)

    monkeypatch.setattr(zotero_setup, "key_info", key_info)
    monkeypatch.setattr(zotero_setup, "configure_cli_logging", lambda: None)
    monkeypatch.setattr(sys, "stdin", NotATty(""))
    monkeypatch.delenv("ZOTERO_API_KEY", raising=False)

    monkeypatch.setattr(sys, "argv", ["zotero_setup.py"])
    with pytest.raises(SystemExit) as info:
        zotero_setup.main()
    assert info.value.code == "No API key. Pass --api-key or set ZOTERO_API_KEY."

    # Positive control: given a key, setup goes on to ask Zotero about it.
    monkeypatch.setattr(sys, "argv", ["zotero_setup.py", "--api-key", "k-123"])
    with pytest.raises(Reached) as reached:
        zotero_setup.main()
    assert reached.value.args == ("k-123",)

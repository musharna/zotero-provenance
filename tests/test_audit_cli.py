"""Audit: command-line and user-facing behaviour of every entry point.

Exit codes, stdout vs stderr, --help accuracy, bad flags and missing arguments.
Every Zotero call is a mock or points at a closed local port
(`ZOTERO_API_BASE=http://127.0.0.1:9`), and every subprocess runs under
`clean_env`, so nothing here can reach a real library.

Tests marked `xfail(strict=True, raises=KnownDefect)` reproduce a bug found by
this audit. Only the statement that shows the defect runs inside
`known_defect(...)`, so a positive control that fails elsewhere in the body is
reported as a failure, not absorbed as the known bug.
"""

from __future__ import annotations

import io
import json
import logging
import os
import signal
import subprocess
import sys
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from conftest import PLUGIN_ROOT, KnownDefect, clean_env, known_defect

import zotero_capture.cli as cli
from zotero_capture.health_ledger import open_incident
from zotero_capture.sqlite_cache import bind_identity, init_db, insert_url
from zotero_capture.zotero_client import ZoteroError

SCRIPTS = PLUGIN_ROOT / "scripts"
CLOSED_PORT = "http://127.0.0.1:9"
CREDS = {
    "ZOTERO_API_KEY": "fixture-key",
    "ZOTERO_LIBRARY_ID": "424242",
    "ZOTERO_WEBSOURCES_COLLECTION_KEY": "FIXCOLL1",
}
MISSING_CONFIG = (
    "missing required environment variable(s): ZOTERO_API_KEY, "
    "ZOTERO_LIBRARY_ID, ZOTERO_WEBSOURCES_COLLECTION_KEY"
)


def _env(state: Path, *, creds: bool) -> dict[str, str]:
    env = clean_env(state)
    env["ZOTERO_API_BASE"] = CLOSED_PORT
    if creds:
        env.update(CREDS)
    return env


def _run(
    args: list[str], state: Path, *, creds: bool, stdin: str = "", extra_env=None
) -> subprocess.CompletedProcess:
    env = _env(state, creds=creds)
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        cwd=state,
        timeout=60,
    )


def _log_records(state: Path) -> list[dict]:
    log = state / "capture.log"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines() if line.strip()]


@pytest.fixture(autouse=True)
def _restore_process_state():
    """In-process `main()` calls configure the package logger and install a
    SIGTERM handler; both are process-wide and would leak into later tests
    (test_cli_logging asserts the unconfigured level)."""
    logger = logging.getLogger("zotero_capture")
    handlers, level = list(logger.handlers), logger.level
    sigterm = signal.getsignal(signal.SIGTERM)
    yield
    logger.handlers[:] = handlers
    logger.setLevel(level)
    signal.signal(signal.SIGTERM, sigterm)


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch) -> Path:
    """In-process isolation: state, HOME and credentials all under tmp_path."""
    state = tmp_path / "state"
    state.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    for name in list(os.environ):
        if name.startswith("ZOTERO_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(state))
    monkeypatch.setenv("ZOTERO_SECRETS_FILE", str(tmp_path / "no-secrets.env"))
    monkeypatch.setenv("ZOTERO_API_BASE", CLOSED_PORT)
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    return state


def _fake_client_factory(zotero: MagicMock):
    @contextmanager
    def factory(_config, **_kw):
        yield zotero

    return factory


# ---------------------------------------------------------------------------
# zotero-capture (cli.py): help, bad flags, exit codes per mode
# ---------------------------------------------------------------------------

CAPTURE_FLAGS = (
    "--cwd",
    "--project",
    "--session",
    "--context",
    "--message-from-stdin",
    "--message",
    "--origin",
    "--triage",
    "--detach",
    "--db-path",
    "--log-path",
)


@pytest.mark.parametrize(
    "entry",
    [[str(SCRIPTS / "zotero_capture_main.py")], ["-m", "zotero_capture"]],
    ids=["shim", "python-m"],
)
def test_capture_help_is_on_stdout_names_every_flag_and_exits_zero(tmp_path, entry):
    """Real process: both documented spellings print the same help, exit 0."""
    proc = _run([*entry, "--help"], tmp_path, creds=False, extra_env={"PYTHONPATH": str(SCRIPTS)})
    assert proc.returncode == 0
    assert proc.stderr == ""
    assert proc.stdout.startswith("usage: zotero-capture ")
    for flag in CAPTURE_FLAGS:
        assert flag in proc.stdout, flag
    assert "{assistant,user}" in proc.stdout
    # --help must not have done any work.
    assert _log_records(tmp_path) == []


def test_capture_unknown_flag_is_a_usage_error_on_stderr(tmp_path):
    proc = _run([str(SCRIPTS / "zotero_capture_main.py"), "--bogus"], tmp_path, creds=False)
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr.splitlines()[-1] == (
        "zotero-capture: error: unrecognized arguments: --bogus"
    )
    # Positive control: the same parser accepts a real flag set.
    args = cli.build_parser().parse_args(["--origin", "user", "--triage", "https://a.org/x"])
    assert (args.origin, args.triage) == ("user", "https://a.org/x")


def test_capture_origin_outside_its_choices_is_rejected():
    parser = cli.build_parser()
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["--origin", "robot"])
    assert exc.value.code == 2
    assert parser.parse_args(["--origin", "assistant"]).origin == "assistant"
    assert parser.parse_args([]).origin == "assistant"


def test_capture_flag_missing_its_value_is_rejected(capsys):
    parser = cli.build_parser()
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["--triage"])
    assert exc.value.code == 2
    assert "argument --triage: expected one argument" in capsys.readouterr().err
    assert parser.parse_args(["--triage", "https://a.org/x"]).triage == "https://a.org/x"


def test_disable_switch_returns_before_argument_parsing(tmp_path):
    """The kill switch wins even over a bad flag: a hook must never be blocked."""
    main = str(SCRIPTS / "zotero_capture_main.py")
    off = _run([main, "--bogus"], tmp_path, creds=False, extra_env={"ZOTERO_CAPTURE_DISABLE": "1"})
    assert (off.returncode, off.stdout, off.stderr) == (0, "", "")
    # Positive control: any other value is not the switch.
    on = _run([main, "--bogus"], tmp_path, creds=False, extra_env={"ZOTERO_CAPTURE_DISABLE": "0"})
    assert on.returncode == 2


def test_missing_config_exits_zero_for_capture_and_one_for_triage(tmp_path):
    """Real process. Capture must never block a turn; triage must report failure."""
    main = str(SCRIPTS / "zotero_capture_main.py")
    cap = _run([main, "--message", "see https://a.org/x"], tmp_path, creds=False)
    assert cap.returncode == 0
    assert cap.stdout == ""
    assert cap.stderr.startswith("zotero-provenance: " + MISSING_CONFIG)
    events = [r["event"] for r in _log_records(tmp_path)]
    assert events == ["configuration-error"]

    tri = _run([main, "--triage", "https://a.org/x"], tmp_path, creds=False)
    assert tri.returncode == 1
    assert tri.stdout == ""
    assert tri.stderr.startswith("zotero-provenance: " + MISSING_CONFIG)


def _bound_index(state: Path, *rows: tuple[str, str]) -> Path:
    db = state / "url_index.db"
    init_db(db)
    bind_identity(
        db,
        api_origin=CLOSED_PORT,
        library_type="user",
        library_id=CREDS["ZOTERO_LIBRARY_ID"],
        collection_key=CREDS["ZOTERO_WEBSOURCES_COLLECTION_KEY"],
    )
    for url, key in rows:
        insert_url(db, url, key, first_seen=date(2026, 5, 1))
    return db


def test_triage_exit_codes_and_streams(isolated, monkeypatch, capsys):
    _bound_index(isolated, ("https://fixturehost.org/known", "KNOWNKEY"))
    zotero = MagicMock()
    zotero.add_tags.return_value = True
    monkeypatch.setattr(cli, "build_client", _fake_client_factory(zotero))

    assert cli.main(["--triage", "https://fixturehost.org/known"]) == 0
    zotero.add_tags.assert_called_once_with("KNOWNKEY", ["triaged"])
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")

    zotero.add_tags.reset_mock()
    assert cli.main(["--triage", "https://fixturehost.org/unknown"]) == 2
    zotero.add_tags.assert_not_called()
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "URL not found in capture cache: https://fixturehost.org/unknown\n"


def test_triage_from_a_stale_root_exits_three_and_writes_nothing(isolated, monkeypatch, capsys):
    _bound_index(isolated, ("https://fixturehost.org/known", "KNOWNKEY"))
    zotero = MagicMock()
    monkeypatch.setattr(cli, "build_client", _fake_client_factory(zotero))
    monkeypatch.setattr(cli, "installed_version", lambda: "999.0.0")

    assert cli.main(["--triage", "https://fixturehost.org/known"]) == 3
    zotero.add_tags.assert_not_called()
    err = capsys.readouterr().err
    assert err.startswith("zotero-provenance: refusing to triage: ")

    # Positive control: matching versions triage.
    monkeypatch.setattr(cli, "installed_version", lambda: cli.__version__)
    assert cli.main(["--triage", "https://fixturehost.org/known"]) == 0
    zotero.add_tags.assert_called_once_with("KNOWNKEY", ["triaged"])


def test_a_zotero_failure_is_exit_one_for_triage_but_zero_for_capture(
    isolated, monkeypatch, capsys
):
    _bound_index(isolated, ("https://fixturehost.org/known", "KNOWNKEY"))
    zotero = MagicMock()
    zotero.add_tags.side_effect = ZoteroError("PATCH failed: 500")
    monkeypatch.setattr(cli, "build_client", _fake_client_factory(zotero))
    assert cli.main(["--triage", "https://fixturehost.org/known"]) == 1
    assert _log_records(isolated)[-1]["event"] == "capture-bootstrap-error"
    assert _log_records(isolated)[-1]["detail"] == "ZoteroError: PATCH failed: 500"

    def explode(**_kw):
        raise ZoteroError("POST failed: 500")

    monkeypatch.setattr(cli, "run_capture", explode)
    assert cli.main(["--message", "see https://fixturehost.org/new"]) == 0
    assert _log_records(isolated)[-1]["detail"] == "ZoteroError: POST failed: 500"


def test_capture_reads_stdin_only_when_asked_or_when_no_message(monkeypatch):
    """--message-from-stdin names the source (0.60.0); --message alone does not read stdin."""
    seen: list[str] = []
    monkeypatch.setattr(cli, "capture_message", lambda **kw: seen.append(kw["message"]))
    monkeypatch.setattr(cli, "_emit_log", lambda *a, **k: None)
    common = dict(
        project="p",
        context=None,
        today=date(2026, 5, 1),
        db_path=Path("unused.db"),
        zotero=MagicMock(),
        title_fetcher=lambda u: u,
        log_path=Path("unused.log"),
        ledger_path=Path("unused-ledger.db"),
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("from stdin"))
    cli.run_capture(message="inline", **common)
    monkeypatch.setattr("sys.stdin", io.StringIO("from stdin"))
    cli.run_capture(message="inline", message_from_stdin=True, **common)
    monkeypatch.setattr("sys.stdin", io.StringIO("from stdin"))
    cli.run_capture(message=None, **common)
    assert seen == ["inline", "from stdin", "from stdin"]


def test_empty_triage_argument_is_not_a_capture(tmp_path):
    """commands/triage.md runs `--triage "$ARGUMENTS"`; with no argument that is "".

    cli.py tests `args.triage is None` in one place and `if args.triage:` in
    another, so "" is "triage" to the config check and "capture" to the
    dispatcher. Real process, closed Zotero port, a message with no URL.
    """
    main = str(SCRIPTS / "zotero_capture_main.py")
    # Positive control: a real URL takes the triage path (exit 2, not cached).
    ok = _run([main, "--triage", "https://fixturehost.org/x"], tmp_path, creds=True)
    assert ok.returncode == 2
    assert ok.stderr.endswith("\nURL not found in capture cache: https://fixturehost.org/x\n")

    proc = _run([main, "--triage", ""], tmp_path, creds=True, stdin="nothing cited here")
    captures = [r for r in _log_records(tmp_path) if "urls_seen" in r]
    assert captures == [], f"--triage '' ran a capture: {captures}"
    assert proc.returncode != 0


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="a SIGTERM during --triage exits 0, so /triage reports a tag that was never added",
)
def test_triage_cut_off_by_sigterm_is_not_success(isolated, monkeypatch):
    _bound_index(isolated, ("https://fixturehost.org/known", "KNOWNKEY"))
    zotero = MagicMock()
    monkeypatch.setattr(cli, "build_client", _fake_client_factory(zotero))
    # Positive control: an ordinary failure in triage is exit 1.
    zotero.add_tags.side_effect = ZoteroError("boom")
    assert cli.main(["--triage", "https://fixturehost.org/known"]) == 1

    zotero.add_tags.side_effect = cli.HookTerminated("terminated by signal 15")
    rc = cli.main(["--triage", "https://fixturehost.org/known"])
    assert _log_records(isolated)[-1]["event"] == "hook-terminated"
    with known_defect():
        assert rc == 1, "the tag was never added, yet triage reported success"


# ---------------------------------------------------------------------------
# Maintenance scripts: a missing configuration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "script, argv",
    [
        pytest.param("source_delta.py", ["general"], id="source_delta.py"),
        pytest.param("show_claims.py", [], id="show_claims.py"),
        pytest.param("verify_dois.py", ["--dry-run"], id="verify_dois.py"),
        pytest.param("drain_queue.py", ["--dry-run"], id="drain_queue.py"),
        pytest.param("verify_index.py", [], id="verify_index.py"),
        pytest.param("retire_rows.py", [], id="retire_rows.py"),
        pytest.param("repair_urls.py", [], id="repair_urls.py"),
        pytest.param("snapshot_pages.py", ["--dry-run"], id="snapshot_pages.py"),
        pytest.param("backfill_titles.py", ["--dry-run"], id="backfill_titles.py"),
        pytest.param("corroborate_github.py", [], id="corroborate_github.py"),
    ],
)
def test_missing_config_is_a_message_and_exit_one(tmp_path, script, argv):
    """Real processes. source_delta.py, show_claims.py and `--triage` already do this."""
    path = str(SCRIPTS / script)
    # Positive control: --help works without any configuration.
    helped = _run([path, "--help"], tmp_path, creds=False)
    assert helped.returncode == 0
    assert helped.stdout.startswith("usage: ")
    assert helped.stderr == ""

    proc = _run([path, *argv], tmp_path, creds=False)
    assert proc.returncode == 1
    assert MISSING_CONFIG in proc.stderr
    with known_defect():
        assert "Traceback" not in proc.stderr, proc.stderr


def test_every_script_that_loads_config_is_in_the_missing_config_check():
    """Two scripts caught ConfigError and eight did not: each main() had its own
    copy of the guard. A new script that loads the configuration joins the list."""
    (mark,) = test_missing_config_is_a_message_and_exit_one.pytestmark
    covered = {param.values[0] for param in mark.args[1]}
    loads = {p.name for p in SCRIPTS.glob("*.py") if "load_config()" in p.read_text()}
    assert loads - covered == set()
    # Positive control: the scan finds the scripts it is meant to find.
    assert {"verify_dois.py", "source_delta.py"} <= loads


# ---------------------------------------------------------------------------
# --limit validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "script, message",
    [
        ("drain_queue.py", "--limit must be >= 0"),
        ("snapshot_pages.py", "--limit must be >= 0"),
        ("retire_rows.py", "--limit must not be negative"),
        ("repair_urls.py", "--limit must not be negative"),
    ],
)
def test_negative_limit_is_refused_before_any_work(tmp_path, script, message):
    proc = _run([str(SCRIPTS / script), "--limit", "-1"], tmp_path, creds=True)
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr.splitlines()[-1].endswith(f"error: {message}")
    assert not (tmp_path / "url_index.db").exists()
    # Positive control: a non-integer is argparse's own rejection, same code.
    bad = _run([str(SCRIPTS / script), "--limit", "two"], tmp_path, creds=True)
    assert bad.returncode == 2
    assert "argument --limit: invalid int value: 'two'" in bad.stderr


def _index_with_dois(state: Path, dois: list[str]) -> None:
    db = state / "url_index.db"
    init_db(db)
    for i, doi in enumerate(dois):
        insert_url(db, f"https://doi.org/{doi}", f"KEY{i:05d}", first_seen=date(2026, 5, 1))


def _run_verify_dois(monkeypatch, argv: list[str]) -> list[list[str]]:
    import verify_dois
    from zotero_capture.doi_gate import GateResult

    submitted: list[list[str]] = []

    def fake_ghostcite(dois, *, max_rps):
        submitted.append(list(dois))
        return GateResult(submitted=len(dois), checked=len(dois))

    monkeypatch.setattr(verify_dois, "run_ghostcite", fake_ghostcite)
    monkeypatch.setattr(sys, "argv", ["verify_dois.py", *argv])
    assert verify_dois.main() == 0
    return submitted


def test_verify_dois_negative_limit_is_refused(isolated, monkeypatch, capsys):
    _index_with_dois(isolated, ["10.1000/a1", "10.1000/b2", "10.1000/c3"])
    # Positive control: --limit 2 checks exactly the first two.
    assert _run_verify_dois(monkeypatch, ["--limit", "2"]) == [["10.1000/a1", "10.1000/b2"]]
    capsys.readouterr()

    import verify_dois
    from zotero_capture.doi_gate import GateResult

    monkeypatch.setattr(sys, "argv", ["verify_dois.py", "--limit", "-1"])
    sent: list[list[str]] = []
    monkeypatch.setattr(
        verify_dois,
        "run_ghostcite",
        lambda d, **k: sent.append(list(d)) or GateResult(submitted=len(d), checked=len(d)),
    )
    try:
        code = verify_dois.main()
    except SystemExit as e:
        code = e.code
    with known_defect():
        assert sent == [], f"--limit -1 was accepted and checked {sent}"
    assert code == 2


def test_verify_dois_exit_code_says_whether_the_check_ran(isolated, monkeypatch, capsys):
    import verify_dois
    from zotero_capture.doi_gate import GateResult

    _index_with_dois(isolated, ["10.1000/a1"])
    assert _run_verify_dois(monkeypatch, []) == [["10.1000/a1"]]
    capsys.readouterr()

    monkeypatch.setattr(
        verify_dois,
        "run_ghostcite",
        lambda dois, **k: GateResult(submitted=len(dois), unavailable="ghostcite is not installed"),
    )
    assert verify_dois.main() == 2
    out = capsys.readouterr().out
    assert "could not check: ghostcite is not installed" in out


def test_verify_dois_limit_zero_is_a_real_cap(isolated, monkeypatch, capsys):
    """The negative-limit refusal stops at -1: 0 is a value someone asks for."""
    _index_with_dois(isolated, ["10.1000/a1", "10.1000/b2"])
    assert _run_verify_dois(monkeypatch, ["--limit", "0"]) == []
    assert capsys.readouterr().out.endswith("DOIs found   : 2\nnothing to check\n")
    # Positive control: no cap checks both.
    assert _run_verify_dois(monkeypatch, []) == [["10.1000/a1", "10.1000/b2"]]


def test_verify_dois_reads_a_missing_index_as_empty_and_does_not_create_it(
    isolated, monkeypatch, capsys
):
    db = isolated / "url_index.db"
    assert _run_verify_dois(monkeypatch, ["--dry-run"]) == []
    assert capsys.readouterr().out == "library rows : 0\nDOIs found   : 0\n"
    assert not db.exists(), "a read-only check created the index"
    # Positive control: once an index exists, its rows are read.
    _index_with_dois(isolated, ["10.1000/a1"])
    assert _run_verify_dois(monkeypatch, ["--dry-run"]) == []
    assert capsys.readouterr().out == "library rows : 1\nDOIs found   : 1\n"


# ---------------------------------------------------------------------------
# source_delta.py
# ---------------------------------------------------------------------------


def _source_delta(monkeypatch, argv: list[str], items=()):
    import source_delta

    zotero = MagicMock()
    zotero.query_by_tag.return_value = list(items)
    monkeypatch.setattr(source_delta, "build_client", _fake_client_factory(zotero))
    monkeypatch.setattr(sys, "argv", ["source_delta.py", *argv])
    return source_delta.main(), zotero


def test_source_delta_usage_errors(isolated, monkeypatch, capsys):
    import source_delta

    rc, zotero = _source_delta(
        monkeypatch, ["lit", "--since", "30d", "--run-started", "2026-05-01"]
    )
    assert rc == 0
    zotero.query_by_tag.assert_called_once_with("context:lit")
    assert "## Source delta — context:lit" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["source_delta.py"])
    with pytest.raises(SystemExit) as exc:
        source_delta.main()
    assert exc.value.code == 2
    assert "the following arguments are required: context_name" in capsys.readouterr().err

    monkeypatch.setattr(sys, "argv", ["source_delta.py", "lit", "--since", "9w"])
    with pytest.raises(SystemExit) as exc:
        source_delta.main()
    assert exc.value.code == "--since must look like '90d', got '9w'"


def test_source_delta_query_failure_is_exit_one_on_stderr(isolated, monkeypatch, capsys):
    import source_delta

    zotero = MagicMock()
    zotero.query_by_tag.side_effect = ZoteroError("GET failed: 503")
    monkeypatch.setattr(source_delta, "build_client", _fake_client_factory(zotero))
    monkeypatch.setattr(sys, "argv", ["source_delta.py", "lit"])
    assert source_delta.main() == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "zotero-provenance: delta query failed: GET failed: 503\n"
    # Positive control is test_source_delta_usage_errors' first call.


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="source_delta.py --run-started with a non-ISO date crashes with a ValueError traceback",
)
def test_source_delta_bad_run_started_is_a_usage_error(isolated, monkeypatch, capsys):
    rc, _ = _source_delta(monkeypatch, ["lit", "--run-started", "2026-05-01"])
    assert rc == 0
    capsys.readouterr()
    with known_defect(ValueError), pytest.raises(SystemExit) as exc:
        _source_delta(monkeypatch, ["lit", "--run-started", "yesterday"])
    # Either spelling of a usage error is a fix: argparse's exit 2, or a
    # SystemExit message naming the flag as --since already does.
    assert exc.value.code == 2 or "--run-started" in str(exc.value.code)


# ---------------------------------------------------------------------------
# snapshot_pages.py: flags meaningless on --verify are refused
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra, named",
    [
        (["--dry-run"], "--dry-run"),
        (["--retry-failed"], "--retry-failed"),
        (["--dry-run", "--retry-failed"], "--dry-run, --retry-failed"),
    ],
)
def test_snapshot_verify_refuses_snapshot_only_flags(tmp_path, extra, named):
    proc = _run([str(SCRIPTS / "snapshot_pages.py"), "--verify", *extra], tmp_path, creds=True)
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr.splitlines()[-1] == (
        f"snapshot-pages: error: {named} cannot be combined with --verify"
    )
    # Positive control: --verify on an empty index runs, reads nothing, exits 0.
    ok = _run([str(SCRIPTS / "snapshot_pages.py"), "--verify"], tmp_path, creds=True)
    assert ok.returncode == 0, ok.stderr


# ---------------------------------------------------------------------------
# verify_index.py --strict
# ---------------------------------------------------------------------------


def test_verify_index_strict_exit_code_follows_disagreements(isolated, monkeypatch, capsys):
    import verify_index

    db = isolated / "url_index.db"
    init_db(db)
    insert_url(db, "https://fixturehost.org/a", "AAAAAAAA", first_seen=date(2026, 5, 1))
    agreeing = [{"data": {"key": "AAAAAAAA", "url": "https://fixturehost.org/a"}}]
    stranded = agreeing + [{"data": {"key": "BBBBBBBB", "url": "https://fixturehost.org/b"}}]

    def run(items, argv):
        zotero = MagicMock()
        zotero.iter_collection_items.return_value = iter(items)
        monkeypatch.setattr(verify_index, "build_client", _fake_client_factory(zotero))
        return verify_index.main(argv)

    assert run(agreeing, ["--strict"]) == 0
    assert "disagreements: 0" in capsys.readouterr().out
    assert run(stranded, ["--strict"]) == 1
    assert "disagreements: 1" in capsys.readouterr().out
    assert run(stranded, []) == 0


# ---------------------------------------------------------------------------
# zotero_capture_health: modes, exit codes, streams
# ---------------------------------------------------------------------------


def _seed_incidents(state: Path, ids: list[str]) -> None:
    for n, iid in enumerate(ids):
        open_incident(
            state / "health.db",
            incident_id=iid,
            url=f"https://fixturehost.org/{n}",
            root="/old/root",
            pinned_root="/new/root",
            kind="stale",
            ts=f"2026-05-0{n + 1}T00:00:00+0000",
        )


def test_health_list_and_ack_exit_codes(isolated, capsys):
    from zotero_capture import health_cli

    assert health_cli.main(["--list-incidents"]) == 0
    assert capsys.readouterr().out == "zotero-provenance: no open integrity incidents\n"

    _seed_incidents(isolated, ["inc-a", "inc-b", "inc-c"])
    assert health_cli.main(["--list-incidents", "--limit", "1"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("inc-a  ")
    assert lines[1] == "... 2 more (use --limit to show them)"

    assert health_cli.main(["--ack", "inc-a"]) == 0
    out = capsys.readouterr()
    assert (out.out, out.err) == ("zotero-provenance: resolved inc-a\n", "")

    # A typo must not read as success, and the error goes to stderr.
    assert health_cli.main(["--ack", "inc-b", "nope"]) == 1
    out = capsys.readouterr()
    assert out.out == "zotero-provenance: resolved inc-b\n"
    assert out.err == "zotero-provenance: no open incident with id nope\n"

    assert health_cli.main(["--ack-all"]) == 0
    assert capsys.readouterr().out == "zotero-provenance: resolved 1 incident(s)\n"


@pytest.mark.parametrize(
    "argv, fragment",
    [
        (["--ack"], "argument --ack: expected at least one argument"),
        (["--ack-all", "--list-incidents"], "not allowed with argument"),
        (["--limit", "ten"], "argument --limit: invalid int value: 'ten'"),
        (["--bogus"], "unrecognized arguments: --bogus"),
    ],
)
def test_health_usage_errors(tmp_path, argv, fragment):
    shim = str(SCRIPTS / "zotero_capture_health.py")
    proc = _run([shim, *argv], tmp_path, creds=False)
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr.startswith("usage: zotero_capture_health ")
    assert fragment in proc.stderr
    # Positive control: no arguments on a fresh state is silent success.
    quiet = _run([shim], tmp_path, creds=False)
    assert (quiet.returncode, quiet.stdout, quiet.stderr) == (0, "", "")


def test_health_help_describes_every_mode(tmp_path):
    proc = _run([str(SCRIPTS / "zotero_capture_health.py"), "--help"], tmp_path, creds=False)
    assert proc.returncode == 0
    assert proc.stderr == ""
    for flag in ("--list-incidents", "--ack ID [ID ...]", "--ack-all", "--limit LIMIT"):
        assert flag in proc.stdout, flag
    assert "Silent when there is nothing to say." in proc.stdout


# ---------------------------------------------------------------------------
# zotero_setup.py: no key on a non-interactive stdin
# ---------------------------------------------------------------------------


def test_setup_without_a_key_on_a_pipe_exits_with_a_message(tmp_path):
    setup = str(SCRIPTS / "zotero_setup.py")
    # The exact file zotero_setup.py would write: --secrets-file defaults to
    # ZOTERO_SECRETS_FILE when set. Pinned inside tmp_path, because clean_env's
    # own value sits in tmp_path's parent, which every test shares.
    secrets = tmp_path / "secrets.env"
    pin = {"ZOTERO_SECRETS_FILE": str(secrets)}
    proc = _run([setup], tmp_path, creds=False, stdin="", extra_env=pin)
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert proc.stderr == "No API key. Pass --api-key or set ZOTERO_API_KEY.\n"
    assert not secrets.exists()
    # An explicit empty key is refused the same way, not prompted for.
    proc = _run([setup, "--api-key", ""], tmp_path, creds=False, stdin="", extra_env=pin)
    assert proc.returncode == 1
    assert proc.stderr == "No API key. Pass --api-key or set ZOTERO_API_KEY.\n"
    assert not secrets.exists()
    # Positive control: --help needs no key and documents the skip flag.
    helped = _run([setup, "--help"], tmp_path, creds=False)
    assert helped.returncode == 0
    assert "--no-verify" in helped.stdout
    assert helped.stderr == ""

"""Documentation drift audit: what README.md, docs/ and commands/ say, run against the code.

Every test quotes the sentence it holds the code to. Each one carries a positive
control: a documented path that must work, next to the claim that must hold, so
a test that "passes" because nothing ran cannot pass here.

No test touches a real Zotero library or the network. HTTP goes through
`httpx.MockTransport` behind the production `build_fetch_client` (so the SSRF
guard is exercised, with its DNS seam stubbed) or through `respx`. The shell
hooks and the documented CLIs are run for real as subprocesses, in a sandboxed
environment from `conftest.clean_env`.

Strict xfails are documentation that no longer describes the code. Each reason
names the file and the drift; the PR body lists them with what a reader sees.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import ipaddress
import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import tomllib
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import respx

from conftest import clean_env, known_defect, KnownDefect, PLUGIN_ROOT
from zotero_capture import cli
from zotero_capture import health_cli
from zotero_capture.capture import MAX_REENRICH_PER_RUN, capture_message
from zotero_capture.claims import claims_for_url
from zotero_capture.config import ConfigError, load_config
from zotero_capture.delta import emit_markdown
from zotero_capture.health import evaluate
from zotero_capture.health_ledger import open_incident, open_incidents
from zotero_capture.project_slug import derive_slug
from zotero_capture.snapshot import hash_page
from zotero_capture.sqlite_cache import bind_identity, init_db, insert_url
from zotero_capture.title_fetcher import DEFAULT_TIMEOUT_S, build_fetch_client, fetch_title
from zotero_capture.url_processing import (
    NO_CAPTURE_MARKER,
    canonicalize,
    extract_urls,
    is_excluded,
)
from zotero_capture.zotero_client import ZoteroClient, api_base

README = (PLUGIN_ROOT / "README.md").read_text()
DESIGN = (PLUGIN_ROOT / "docs" / "design.md").read_text()
SCRIPTS = PLUGIN_ROOT / "scripts"
HOOKS = PLUGIN_ROOT / "hooks"
PYPROJECT = tomllib.loads((PLUGIN_ROOT / "pyproject.toml").read_text())

# Routable, not private, not reserved: what the SSRF guard must let through.
PUBLIC_IP = ipaddress.ip_address("93.184.216.34")


@pytest.fixture(autouse=True)
def _process_state_is_restored():
    """Some documented entry points run in-process (`cli.main`, `zotero_setup.main`),
    and those configure the package logger and install a SIGTERM handler for the
    life of the process. Left in place they change what later tests in the same
    session observe (test_cli_logging asserts the unconfigured default)."""
    logger = logging.getLogger("zotero_capture")
    saved = (logger.handlers[:], logger.level, logger.propagate)
    sigterm = signal.getsignal(signal.SIGTERM)
    yield
    logger.handlers[:], level, logger.propagate = saved
    logger.setLevel(level)
    signal.signal(signal.SIGTERM, sigterm)


def _guarded_client(handler) -> httpx.Client:
    """The production fetch client, with the network replaced and DNS stubbed.

    The guard pins each request to the checked address, so the handler routes on
    the Host header (the name the request was made for), not on `request.url`.
    """
    return build_fetch_client(
        transport=httpx.MockTransport(handler), resolve=lambda host: [PUBLIC_IP]
    )


def _host(request: httpx.Request) -> str:
    return request.headers["host"].split(":")[0]


def _dist_name(requirement: str) -> str:
    return re.split(r"[<>=!~\[; ]", requirement, maxsplit=1)[0].strip().lower()


# --------------------------------------------------------------------------
# README: Install
# --------------------------------------------------------------------------


def _readme_pip_line() -> set[str]:
    m = re.search(r"^python3 -m pip install (.+)$", README, re.M)
    assert m, "README no longer has its manual `python3 -m pip install` line"
    return {p.lower() for p in m.group(1).split()}


def test_readme_pip_line_installs_every_runtime_dependency() -> None:
    """README: "The hooks need python3 3.11.5+, six packages on that interpreter"."""
    named = _readme_pip_line()
    declared = {_dist_name(r) for r in PYPROJECT["project"]["dependencies"]}
    # Positive control: every package the README names is a real declared dependency,
    # so the line was parsed and the comparison is between like things.
    assert named == {
        "httpx",
        "beautifulsoup4",
        "idna",
        "linkify-it-py",
        "markdown-it-py",
        "defusedxml",
    }
    assert named <= declared
    # The claim: following the README line yields an interpreter that can run the hooks.
    with known_defect():
        assert declared - named == set()


def _shadowing_python(tmp_path: Path, hidden: str) -> Path:
    """An interpreter identical to this one except that `hidden` cannot be imported."""
    shadow = tmp_path / f"shadow-{hidden}"
    (shadow / hidden).mkdir(parents=True)
    (shadow / hidden / "__init__.py").write_text(
        f"raise ImportError('{hidden} hidden by test_audit_docs')\n"
    )
    wrapper = tmp_path / f"python-without-{hidden}"
    wrapper.write_text(f'#!/bin/sh\nPYTHONPATH="{shadow}" exec "{sys.executable}" "$@"\n')
    wrapper.chmod(0o755)
    return wrapper


def _check_deps(py: Path, log: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "bash",
            "-c",
            'source "$0"; zp_check_deps "$1" "$2"',
            str(HOOKS / "lib.sh"),
            str(py),
            str(log),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_hook_dependency_probe_names_every_import_the_capture_needs(tmp_path: Path) -> None:
    """lib.sh: "Report a missing dependency as a sentence instead of a traceback"."""
    env = clean_env(tmp_path / "state")
    log = tmp_path / "deps.log"

    # Positive control: a missing httpx is caught, named, and timestamped for health.
    no_httpx = _check_deps(_shadowing_python(tmp_path, "httpx"), log, env)
    assert no_httpx.returncode == 1
    record = json.loads(log.read_text().splitlines()[0])
    assert (record["event"], record["missing"]) == ("missing-dependencies", "httpx")

    # The requirement is real: without defusedxml the capture CLI cannot even import.
    py = _shadowing_python(tmp_path, "defusedxml")
    imported = subprocess.run(
        [
            str(py),
            "-c",
            f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import zotero_capture.cli",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert imported.returncode == 1
    assert "defusedxml hidden by test_audit_docs" in imported.stderr

    # The claim: the probe reports it instead of letting the hook crash on it.
    with known_defect():
        assert _check_deps(py, log, env).returncode == 1


def test_hook_dependency_probe_is_the_declared_runtime_dependency_list() -> None:
    """lib.sh's probe list is pyproject's dependencies, spelled by import name.

    The list is kept by hand in shell, apart from pyproject, and it drifted once:
    defusedxml was declared and imported at module scope but never probed.
    """
    lists = [
        m.group(1)
        for line in (HOOKS / "lib.sh").read_text().splitlines()
        if (m := re.fullmatch(r'\s*local need="([^"]*)"', line))
    ]
    assert len(lists) == 1, "zp_check_deps no longer declares its probe list as `local need=`"
    probed = lists[0].split()
    owners = importlib.metadata.packages_distributions()
    # Positive control: every probed module resolves to an installed distribution,
    # so the comparison below is between like things.
    assert probed and all(owners.get(mod) for mod in probed), probed
    covered = {_dist_name(d) for mod in probed for d in owners[mod]}
    declared = {_dist_name(r) for r in PYPROJECT["project"]["dependencies"]}
    assert covered == declared


def test_documented_console_scripts_and_module_entry_point_exist(tmp_path: Path) -> None:
    """README: "pipx install zotero-provenance  # -> zotero-capture, zotero-capture-health",
    and pyproject's comment that `python -m zotero_capture` is the third spelling."""
    scripts = PYPROJECT["project"]["scripts"]
    assert scripts == {
        "zotero-capture": "zotero_capture.cli:main",
        "zotero-capture-health": "zotero_capture.health_cli:main",
    }
    assert callable(cli.main) and callable(health_cli.main)

    env = clean_env(tmp_path / "state")
    env["PYTHONPATH"] = str(SCRIPTS)
    ok = subprocess.run(
        [sys.executable, "-m", "zotero_capture", "--help"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ok.returncode == 0
    assert ok.stdout.startswith("usage: zotero-capture ")
    # Negative control: the parser really is the one being exercised.
    bad = subprocess.run(
        [sys.executable, "-m", "zotero_capture", "--origin", "robot"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert bad.returncode == 2
    assert "invalid choice: 'robot'" in bad.stderr


def test_live_test_counts_match_the_docs(tmp_path: Path) -> None:
    """README: "Ten live tests are opted into with -m live"; design.md: "The 10 live
    ones" and "the two that write to Zotero"."""
    assert "Ten live tests are opted" in README
    assert "The default suite needs no network. The 10 live ones" in DESIGN

    def collect(*marker: str) -> list[str]:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                "-p",
                "no:cacheprovider",
                *marker,
            ],
            cwd=PLUGIN_ROOT,
            env=clean_env(tmp_path / "state"),
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert proc.returncode == 0, proc.stdout[-2000:]
        return [ln for ln in proc.stdout.splitlines() if "::" in ln]

    live = collect("-m", "live")
    assert len(live) == 10
    assert len([n for n in live if n.startswith("tests/test_zotero_client.py::")]) == 2
    # Negative control: the default run (addopts) deselects every one of them.
    default = collect()
    assert not set(live) & set(default)
    assert len(default) > 1000  # "About 1,200 tests run by default"


# --------------------------------------------------------------------------
# README: Commands, and commands/*.md
# --------------------------------------------------------------------------


def _frontmatter(path: Path) -> dict[str, str]:
    block = path.read_text().split("---")[1]
    return dict(
        (k.strip(), v.strip()) for k, v in (ln.split(":", 1) for ln in block.strip().splitlines())
    )


def test_readme_commands_table_matches_the_command_files() -> None:
    rows = re.findall(r"^\| `/([a-z-]+)(?: ([^`]+))?`\s+\|", README, re.M)
    documented = {name: (arg or "") for name, arg in rows}
    shipped = {p.stem: p for p in (PLUGIN_ROOT / "commands").glob("*.md")}
    assert set(documented) == set(shipped) == {"zotero-setup", "source-delta", "triage"}
    assert documented["triage"] == "<url>"
    assert _frontmatter(shipped["triage"])["argument-hint"] == "<url>"
    assert documented["source-delta"] == "[context]"
    assert _frontmatter(shipped["source-delta"])["argument-hint"].startswith("[context-name]")
    # Negative control: setup takes no argument in either place.
    assert documented["zotero-setup"] == ""
    assert "argument-hint" not in _frontmatter(shipped["zotero-setup"])


def _seen(*days: str) -> list[dict[str, str]]:
    return [{"tag": f"seen:{d}"} for d in days]


def _item(url: str, *days: str, triaged: bool = False) -> dict:
    tags = _seen(*days) + ([{"tag": "triaged"}] if triaged else [])
    return {"data": {"url": url, "title": url.rsplit("/", 1)[1], "tags": tags}}


def test_source_delta_buckets_match_both_definitions() -> None:
    """commands/source-delta.md and design.md "The source delta": New, Persisting
    ("surfaced in exactly one prior run"), Recurring untriaged/triaged ("two or
    more prior runs"), Dropped. triage.md names the triaged heading verbatim."""
    today = "2026-09-10"
    items = [
        _item("https://h.org/new", today),
        _item("https://h.org/persist", "2026-09-01", today),
        _item("https://h.org/recur", "2026-08-20", "2026-09-01", today),
        _item("https://h.org/triaged", "2026-08-20", "2026-09-01", today, triaged=True),
        _item("https://h.org/dropped", "2026-09-01"),
    ]
    md = emit_markdown(items, run_started=date(2026, 9, 10), context_name="general", since_days=90)
    headings = re.findall(r"^### (.+)$", md, re.M)
    assert headings == [
        "New (1)",
        "Persisting (1)",
        "Recurring (untriaged) (1)",
        "Recurring (triaged — informational) (1)",
        "Dropped since last run (1)",
    ]
    triage_doc = (PLUGIN_ROOT / "commands" / "triage.md").read_text()
    assert "`Recurring (triaged — informational)`" in triage_doc
    # Two prior runs is recurring, not persisting: the boundary both docs state.
    section = md.split("### Recurring (untriaged) (1)")[1].split("###")[0]
    assert "`https://h.org/recur`" in section and "persist" not in section


def test_a_displayed_report_is_not_recaptured(tmp_db: Path) -> None:
    """design.md: "/source-delta ... carry a marker that suppresses capture for the
    whole message"."""
    report = emit_markdown(
        [_item("https://h.org/dropped", "2026-09-01")],
        run_started=date(2026, 9, 10),
        context_name="general",
        since_days=90,
    )
    assert report.startswith(NO_CAPTURE_MARKER)
    prose = "\n\nAlso see https://cited.org/paper for the method.\n"

    zotero = MagicMock()
    zotero.post_webpage_item.return_value = "K1"
    kwargs = dict(
        project_slug="p",
        context=None,
        today=date(2026, 9, 10),
        db_path=tmp_db,
        zotero=zotero,
        title_fetcher=lambda u: "T",
    )
    suppressed = capture_message(message=report + prose, **kwargs)
    assert (suppressed.urls_seen, suppressed.urls_new) == (0, 0)
    zotero.post_webpage_item.assert_not_called()
    # Positive control: the same prose without the marker in front is captured.
    captured = capture_message(message=prose, **kwargs)
    assert captured.urls_new == 1
    assert zotero.post_webpage_item.call_args.kwargs["url_canonical"] == "https://cited.org/paper"


def test_source_delta_since_window_syntax() -> None:
    """source-delta.md: argument-hint `[--since 90d]`; source_delta.py: "--since
    must look like '90d'"."""
    spec = importlib.util.spec_from_file_location("audit_source_delta", SCRIPTS / "source_delta.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.parse_window("90d") == 90
    assert mod.parse_window("7d") == 7
    with pytest.raises(SystemExit, match=r"--since must look like '90d', got '3w'"):
        mod.parse_window("3w")


def test_triage_command_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """triage.md: an uncaptured URL "exits non-zero with `URL not found in capture
    cache:`"; a captured one gets the `triaged` tag."""
    state = tmp_path / "state"
    for k, v in clean_env(state).items():
        monkeypatch.setenv(k, v)
    for k in [k for k in os.environ if k.startswith("ZOTERO_") and k != "ZOTERO_CAPTURE_STATE_DIR"]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("ZOTERO_API_KEY", "k")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "42")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "COLL")
    monkeypatch.setenv("ZOTERO_API_BASE", "https://zotero-api.invalid")
    zotero = MagicMock()
    zotero.__enter__.return_value = zotero
    monkeypatch.setattr(cli, "build_client", lambda config, **kw: zotero)

    db = state / "url_index.db"
    init_db(db)
    bind_identity(
        db,
        api_origin="https://zotero-api.invalid",
        library_type="user",
        library_id="42",
        collection_key="COLL",
    )
    insert_url(db, "https://nature.com/articles/known", "ITEMKEY", first_seen=date(2026, 9, 1))

    rc = cli.main(["--triage", "https://nature.com/articles/missing"])
    assert rc == 2
    zotero.add_tags.assert_not_called()
    # Positive control, and the canonical form is what is looked up.
    assert cli.main(["--triage", "https://NATURE.com/articles/known/?utm_source=x"]) == 0
    zotero.add_tags.assert_called_once_with("ITEMKEY", ["triaged"])


def test_triage_command_message_on_stderr(tmp_path: Path) -> None:
    """The exact message triage.md tells the model to surface, from the real script."""
    env = clean_env(tmp_path / "state")
    env.update(
        ZOTERO_API_KEY="k",
        ZOTERO_LIBRARY_ID="42",
        ZOTERO_WEBSOURCES_COLLECTION_KEY="C",
        ZOTERO_API_BASE="https://zotero-api.invalid",
        ZOTERO_PROVENANCE_PYTHON=sys.executable,
    )

    def run(*a: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(HOOKS / "run-python.sh"), str(SCRIPTS / "zotero_capture_main.py"), *a],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    proc = run("--triage", "https://nature.com/articles/missing")
    assert proc.returncode != 0
    assert "URL not found in capture cache: https://nature.com/articles/missing\n" in proc.stderr
    # Negative control: without credentials it is the configuration error instead.
    env.pop("ZOTERO_API_KEY")
    assert "missing required environment variable(s): ZOTERO_API_KEY" in run("--triage", "x").stderr


# --------------------------------------------------------------------------
# README: Configuration
# --------------------------------------------------------------------------


def _readme_env_vars() -> list[str]:
    section = README.split("## Configuration")[1].split("\n## ")[0]
    return re.findall(r"^\| `(ZOTERO_[A-Z_]+)(?:=1)?`", section, re.M)


def test_every_documented_variable_is_read_somewhere() -> None:
    names = _readme_env_vars()
    assert len(names) == 13
    corpus = "\n".join(
        p.read_text()
        for p in [*SCRIPTS.rglob("*.py"), *HOOKS.glob("*.sh")]
        if "guardrails" not in p.name
    )
    unread = [n for n in names if not re.search(rf"\b{n}\b", corpus)]
    assert unread == []
    # Negative control: the search can miss a name that is not there.
    assert not re.search(r"\bZOTERO_NOT_A_SETTING\b", corpus)


def test_library_type_default_and_required_identity() -> None:
    """README: "`user` (default) or `group`"; "ZOTERO_LIBRARY_ID Required. No default"."""
    base = {
        "ZOTERO_API_KEY": "k",
        "ZOTERO_LIBRARY_ID": "1",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "C",
        "HOME": "/nonexistent-home",
    }
    assert load_config(base).library_type == "user"
    assert load_config({**base, "ZOTERO_LIBRARY_TYPE": "group"}).library_type == "group"
    with pytest.raises(ConfigError, match=r"must be 'user' or 'group', got 'users'"):
        load_config({**base, "ZOTERO_LIBRARY_TYPE": "users"})
    no_id = {k: v for k, v in base.items() if k != "ZOTERO_LIBRARY_ID"}
    with pytest.raises(
        ConfigError, match=r"missing required environment variable\(s\): ZOTERO_LIBRARY_ID\n"
    ):
        load_config(no_id)


def test_state_dir_holds_the_index_and_log() -> None:
    """README: "ZOTERO_CAPTURE_STATE_DIR  Where the dedup database and log live"."""
    base = {
        "ZOTERO_API_KEY": "k",
        "ZOTERO_LIBRARY_ID": "1",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "C",
    }
    cfg = load_config({**base, "ZOTERO_CAPTURE_STATE_DIR": "/srv/zp", "HOME": "/h"})
    assert (cfg.db_path, cfg.log_path) == (
        Path("/srv/zp/url_index.db"),
        Path("/srv/zp/capture.log"),
    )
    # Positive control for the default it overrides.
    cfg = load_config({**base, "HOME": "/h"})
    assert cfg.log_path == Path("/h/.local/state/zotero-provenance/capture.log")


def test_capture_disable_turns_capture_off_entirely(tmp_path: Path) -> None:
    """README: "ZOTERO_CAPTURE_DISABLE=1  Turn capture off entirely" -- run through the
    real Stop hook, with no credentials, so an enabled run leaves a fault record."""
    state = tmp_path / "state"
    env = clean_env(state)
    env["ZOTERO_PROVENANCE_PYTHON"] = sys.executable
    payload = json.dumps(
        {
            "session_id": "s",
            "cwd": str(tmp_path),
            "transcript_path": "/nonexistent",
            "last_assistant_message": "See https://cited.org/x",
        }
    )

    def stop_hook(extra: dict[str, str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(HOOKS / "capture-stop.sh")],
            input=payload,
            env={**env, **extra},
            capture_output=True,
            text=True,
            timeout=60,
        )

    off = stop_hook({"ZOTERO_CAPTURE_DISABLE": "1"})
    assert (off.returncode, off.stdout) == (0, "")
    assert not (state / "capture.log").exists()
    # Positive control: the same hook with capture on does run, and records why it
    # could not write (no credentials in the sandbox).
    on = stop_hook({})
    assert on.returncode == 0
    deadline = datetime.now() + timedelta(seconds=30)
    log = state / "capture.log"
    while datetime.now() < deadline and "configuration-error" not in (
        log.read_text() if log.exists() else ""
    ):
        subprocess.run(
            ["sleep", "0.1"], check=True
        )  # the detached worker writes after the hook returns
    assert '"event": "configuration-error"' in log.read_text()


def test_project_override_and_roots() -> None:
    """README: ZOTERO_CAPTURE_PROJECT "Force the project: tag"; ZOTERO_CAPTURE_PROJECT_ROOTS
    "Extra path roots (`:`-separated)"."""
    env = {"HOME": "/home/u", "ZOTERO_CAPTURE_PROJECT_ROOTS": "/srv/work:/data/proj"}
    assert derive_slug("/data/proj/alpha/src", env=env) == "alpha"
    assert derive_slug("/srv/work/beta", env=env) == "beta"
    assert derive_slug("/home/u/gamma/x", env=env) == "gamma"
    assert (
        derive_slug("/home/u/gamma/x", env={**env, "ZOTERO_CAPTURE_PROJECT": "forced"}) == "forced"
    )
    # Positive control for the fallbacks the docstring lists last.
    assert derive_slug("/home/u", env=env) == "home"
    assert derive_slug("/opt/elsewhere", env=env) == "elsewhere"
    assert derive_slug(None, env=env) == "home"


def _bash_lib(snippet: str, env: dict[str, str]) -> str:
    proc = subprocess.run(
        ["bash", "-c", f'source "$0"; {snippet}', str(HOOKS / "lib.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_interpreter_resolution_order(tmp_path: Path) -> None:
    """README: "set ZOTERO_PROVENANCE_PYTHON. A venv at <state-dir>/venv is picked up
    automatically."""
    state = tmp_path / "state"
    env = clean_env(state)
    assert _bash_lib("zp_python", env) == "python3"
    venv_py = state / "venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\n")
    venv_py.chmod(0o755)
    assert _bash_lib("zp_python", env) == str(venv_py)
    assert _bash_lib("zp_python", {**env, "ZOTERO_PROVENANCE_PYTHON": "/opt/py"}) == "/opt/py"


def test_secrets_file_variable_is_read_by_the_hooks(tmp_path: Path) -> None:
    """README: "ZOTERO_SECRETS_FILE  Alternate credentials file"."""
    env = clean_env(tmp_path / "state")
    alt = tmp_path / "alt.env"
    alt.write_text("ZOTERO_LIBRARY_ID=from-alt\n")
    env["ZOTERO_SECRETS_FILE"] = str(alt)
    assert _bash_lib('zp_load_secrets; printf %s "${ZOTERO_LIBRARY_ID:-unset}"', env) == "from-alt"
    # Negative control: the sandbox's default path holds nothing.
    env.pop("ZOTERO_SECRETS_FILE")
    assert _bash_lib('zp_load_secrets; printf %s "${ZOTERO_LIBRARY_ID:-unset}"', env) == "unset"


def _load_setup(monkeypatch: pytest.MonkeyPatch):
    spec = importlib.util.spec_from_file_location("audit_zotero_setup", SCRIPTS / "zotero_setup.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "API_BASE", "https://zotero-api.invalid")
    return mod


def test_setup_writes_credentials_where_the_hooks_read_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """README: setup "stores it at ~/.config/zotero-provenance/secrets.env (mode 0600)";
    README: "ZOTERO_SECRETS_FILE  Alternate credentials file"."""
    home = tmp_path / "home"
    home.mkdir()
    alt = tmp_path / "alt" / "secrets.env"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ZOTERO_SECRETS_FILE", str(alt))
    setup = _load_setup(monkeypatch)
    monkeypatch.setattr(
        sys, "argv", ["zotero_setup.py", "--api-key", "k", "--library", "7", "--no-verify"]
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://zotero-api.invalid/keys/current").respond(
            json={"userID": 7, "username": "u"}
        )
        mock.get("https://zotero-api.invalid/users/7/groups").respond(json=[])
        mock.get("https://zotero-api.invalid/users/7/collections").respond(json=[])
        mock.post("https://zotero-api.invalid/users/7/collections").respond(
            json={"successful": {"0": {"key": "COLL1"}}, "failed": {}}
        )
        assert setup.main() == 0
    # Positive control: setup ran end to end and wrote a 0600 file with the collection.
    written = home / ".config" / "zotero-provenance" / "secrets.env"
    if written.exists():
        assert stat.S_IMODE(written.stat().st_mode) == 0o600
        assert "ZOTERO_WEBSOURCES_COLLECTION_KEY=COLL1\n" in written.read_text()
    # The claim: the file the hooks will read is the one setup wrote.
    assert alt.exists(), f"setup wrote {written}, the hooks read {alt}"


def test_setup_default_location_and_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """README: "stores it at ~/.config/zotero-provenance/secrets.env (mode 0600)";
    zotero-setup.md: "creates a `web-sources` collection if one does not exist"."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("ZOTERO_SECRETS_FILE", raising=False)
    setup = _load_setup(monkeypatch)
    monkeypatch.setattr(
        sys, "argv", ["zotero_setup.py", "--api-key", "k", "--library", "7", "--no-verify"]
    )
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://zotero-api.invalid/keys/current").respond(json={"userID": 7})
        mock.get("https://zotero-api.invalid/users/7/groups").respond(json=[])
        mock.get("https://zotero-api.invalid/users/7/collections").respond(json=[])
        created = mock.post("https://zotero-api.invalid/users/7/collections").respond(
            json={"successful": {"0": {"key": "COLL1"}}, "failed": {}}
        )
        assert setup.main() == 0
    assert json.loads(created.calls.last.request.content) == [{"name": "web-sources"}]
    written = home / ".config" / "zotero-provenance" / "secrets.env"
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    assert written.read_text().splitlines()[1:] == [
        "ZOTERO_API_KEY=k",
        "ZOTERO_LIBRARY_TYPE=user",
        "ZOTERO_LIBRARY_ID=7",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY=COLL1",
    ]
    # Negative control: an existing collection of that name is reused, not duplicated.
    setup2 = _load_setup(monkeypatch)
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://zotero-api.invalid/users/7/collections").respond(
            json=[{"key": "OLD", "data": {"name": "web-sources"}}]
        )
        post = mock.post("https://zotero-api.invalid/users/7/collections")
        assert setup2.find_or_create_collection("k", "user", "7", "web-sources") == "OLD"
        assert not post.called


def test_api_base_override() -> None:
    """README: "ZOTERO_API_BASE  Alternate API root, for tests or a compatible server"."""
    old = os.environ.get("ZOTERO_API_BASE")
    try:
        os.environ["ZOTERO_API_BASE"] = "https://compat.invalid/zot/"
        assert api_base() == "https://compat.invalid/zot"
        seen: list[str] = []
        client = ZoteroClient(
            api_key="k",
            library_id="9",
            library_type="user",
            web_sources_collection_key="C",
            transport=httpx.MockTransport(lambda r: seen.append(str(r.url)) or httpx.Response(404)),
        )
        assert client.item_exists("ABC") is False
        assert seen == ["https://compat.invalid/zot/users/9/items/ABC"]
        os.environ.pop("ZOTERO_API_BASE")
        assert api_base() == "https://api.zotero.org"
    finally:
        if old is None:
            os.environ.pop("ZOTERO_API_BASE", None)
        else:
            os.environ["ZOTERO_API_BASE"] = old


def test_health_window_default_is_24_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    """README: "ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS ... Default 24"."""
    monkeypatch.delenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raising=False)
    assert health_cli._window() == timedelta(hours=24)
    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", "6")
    assert health_cli._window() == timedelta(hours=6)
    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", "a day")
    assert health_cli._window() == timedelta(hours=24)


def _faulty_log(state: Path) -> None:
    state.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    (state / "capture.log").write_text(
        json.dumps({"ts": ts, "event": "configuration-error", "detail": "missing key"}) + "\n"
    )


def test_health_disable_silences_only_the_session_check(tmp_path: Path) -> None:
    """README: "ZOTERO_CAPTURE_HEALTH_DISABLE=1  Turn off the session-start health check
    only"; "prints nothing when all is well. When capture is broken it says so"."""
    state = tmp_path / "state"
    env = clean_env(state)
    env["ZOTERO_PROVENANCE_PYTHON"] = sys.executable

    def health(extra: dict[str, str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(HOOKS / "session-health.sh")],
            env={**env, **extra},
            capture_output=True,
            text=True,
            timeout=60,
        )

    healthy = health({})
    assert (healthy.returncode, healthy.stdout) == (0, "")
    _faulty_log(state)
    broken = health({})
    assert broken.returncode == 0
    assert broken.stdout.startswith("zotero-provenance: capture faults were recorded\n")
    disabled = health({"ZOTERO_CAPTURE_HEALTH_DISABLE": "1"})
    assert (disabled.returncode, disabled.stdout) == (0, "")


# --------------------------------------------------------------------------
# README / design.md: What gets captured
# --------------------------------------------------------------------------


def test_readme_tag_example_and_second_seen_tag(tmp_db: Path) -> None:
    """README: the tag line `context:lit-review project:my-thesis seen:2026-08-20
    domain:arxiv.org`, and "Cite the same URL again and the item gains a second seen: tag"."""
    zotero = MagicMock()
    zotero.post_webpage_item.return_value = "ATTN"
    zotero.add_tags.return_value = True
    kw = dict(
        project_slug="my-thesis",
        context="lit-review",
        db_path=tmp_db,
        zotero=zotero,
        title_fetcher=lambda u: "Attention Is All You Need",
    )
    msg = "Transformers came from https://arxiv.org/abs/1706.03762 originally."
    first = capture_message(message=msg, today=date(2026, 8, 20), **kw)
    assert first.urls_new == 1
    post = zotero.post_webpage_item.call_args.kwargs
    assert (post["url_canonical"], post["title"]) == (
        "https://arxiv.org/abs/1706.03762",
        "Attention Is All You Need",
    )
    assert sorted(post["tags"]) == sorted(
        ["context:lit-review", "project:my-thesis", "seen:2026-08-20", "domain:arxiv.org"]
    )

    again = capture_message(message=msg, today=date(2026, 8, 21), **kw)
    assert (again.urls_new, again.urls_recurring) == (0, 1)
    assert zotero.post_webpage_item.call_count == 1
    key, tags = zotero.add_tags.call_args.args[:2]
    assert key == "ATTN" and "seen:2026-08-21" in tags


def test_an_unfetchable_title_is_tagged_unresolved(tmp_db: Path) -> None:
    """README: "When a title cannot be fetched the item is tagged `title:unresolved`";
    design.md: "stored with its URL as the title"."""
    zotero = MagicMock()
    zotero.post_webpage_item.side_effect = ["K1", "K2"]
    kw = dict(
        project_slug="p", context=None, today=date(2026, 8, 20), db_path=tmp_db, zotero=zotero
    )
    capture_message(message="See https://walled.org/a", title_fetcher=lambda u: u, **kw)
    post = zotero.post_webpage_item.call_args.kwargs
    assert post["title"] == "https://walled.org/a"
    assert "title:unresolved" in post["tags"]
    # Positive control: a real title carries no such tag.
    capture_message(message="See https://open.org/b", title_fetcher=lambda u: "Open", **kw)
    assert "title:unresolved" not in zotero.post_webpage_item.call_args.kwargs["tags"]
    assert MAX_REENRICH_PER_RUN == 3  # design.md: "At most three re-fetches"


def test_shown_not_cited() -> None:
    """README: "Not captured: URLs shown in code blocks or backticks"; design.md:
    "Prose and markdown links still are"."""
    text = (
        "Read https://prose.org/a and [this](https://link.org/b), "
        "not `https://inline.org/c`.\n\n```\nhttps://fenced.org/d\n```\n"
    )
    assert extract_urls(text) == ["https://prose.org/a", "https://link.org/b"]


# design.md "What is not captured": every example it names, plus one per rule.
DROPPED = [
    "http://localhost:3000/x",
    "http://192.168.1.10/dash",
    "http://10.0.0.5/x",
    "https://box.tailnet-name.ts.net/x",
    "https://example.com/x",
    "https://example.net/x",
    "https://sub.example.org/x",
    "https://a.test/x",
    "https://a.example/x",
    "https://a.invalid/x",
    "https://a.localhost/x",
    "https://printer.local/x",
    "https://abc.onion/x",
    "https://a.alt/x",
    "https://1.0.0.127.in-addr.arpa/x",
    "https://corp.internal/x",
    "https://fonts.googleapis.com/css2",
    "https://fonts.gstatic.com/s/x.woff2",
    "https://cloudflare-dns.com/dns-query",
    "https://dns.google/resolve",
    "https://static.cloudflareinsights.com/beacon.min.js",
    "https://cdn.site.org/app.css",
    "https://cdn.site.org/app.js",
    "https://cdn.site.org/logo.png",
    "https://cdn.site.org/icon.svg",
    "https://…",
]
KEPT = [
    "https://myexample.com/x",
    "https://example.com.evil.co/x",
    "https://münchen.de/x",
    "https://github.com/o/r/blob/main/diagram.png",
    "https://commons.wikimedia.org/wiki/File:Logo.svg",
    "https://cdn.site.org/page?ref=x.css",
]


def test_what_is_not_captured() -> None:
    """Whole mappings, so one run reports every rule that drifted, not the first."""
    assert {u: is_excluded(canonicalize(u)) for u in DROPPED} == dict.fromkeys(DROPPED, True)
    # Positive control: the hosts and paths the doc says survive, survive.
    assert {u: is_excluded(canonicalize(u)) for u in KEPT} == dict.fromkeys(KEPT, False)


def test_named_tracking_parameters_are_stripped() -> None:
    """design.md: "Tracking parameters (`utm_*`, `fbclid`, `gclid`, …) are stripped"."""
    url = "https://h.org/p?id=7&utm_source=n&utm_medium=e&utm_campaign=c&fbclid=F&gclid=G&b"
    assert canonicalize(url) == "https://h.org/p?id=7&b"
    # Positive control: an ordinary field and the field's own bytes survive.
    assert canonicalize("https://h.org/p?q=a+b&x=%2F") == "https://h.org/p?q=a+b&x=%2F"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="docs/design.md:150 says `utm_*` is stripped; url_processing.TRACKING_PARAMS is a "
    "fixed list, so GA4's utm_source_platform/utm_creative_format/utm_marketing_tactic survive "
    "and split one source into several items",
)
def test_every_utm_parameter_is_stripped() -> None:
    assert canonicalize("https://h.org/p?id=7&utm_source=n") == "https://h.org/p?id=7"  # control
    for field in ("utm_source_platform", "utm_creative_format", "utm_marketing_tactic"):
        with known_defect():
            assert canonicalize(f"https://h.org/p?id=7&{field}=v") == "https://h.org/p?id=7", field


def test_amp_is_decoded_so_rendered_and_plain_links_dedupe() -> None:
    """design.md: "`&amp;` in a URL is decoded before storing, so a link copied out of
    rendered markup (`?a=1&amp;b=2`) lands on the same item as the plain form"."""
    assert extract_urls("see https://h.org/p?a=1&amp;b=2 now") == ["https://h.org/p?a=1&b=2"]
    assert extract_urls("[x](https://h.org/p?a=1&amp;b=2)") == ["https://h.org/p?a=1&b=2"]
    assert extract_urls("see https://h.org/p?a=1&b=2 now") == ["https://h.org/p?a=1&b=2"]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="docs/design.md:188 says only &amp; is decoded because &sol;/&num; would store a "
    "different resource; extract_urls (markdown-it) decodes both, storing /a/b and /a#b",
)
def test_only_amp_is_decoded() -> None:
    # Positive control: the one entity the doc says is decoded, is.
    assert extract_urls("see https://h.org/p?a=1&amp;b=2 now") == ["https://h.org/p?a=1&b=2"]
    written = {
        "see https://h.org/a&sol;b now": "https://h.org/a&sol;b",
        "[x](https://h.org/a&sol;b)": "https://h.org/a&sol;b",
        "see https://h.org/a&num;b now": "https://h.org/a&num;b",
    }
    with known_defect():
        assert {text: extract_urls(text) for text in written} == {
            text: [raw] for text, raw in written.items()
        }


def test_claims_are_local_and_need_a_sentence(tmp_db: Path) -> None:
    """design.md: "Capture stores the sentence each URL appeared in" ... "not as a child
    note, not in `extra`, not as a tag"; "A URL alone on a line records nothing"."""
    zotero = MagicMock()
    zotero.post_webpage_item.side_effect = ["K1", "K2"]
    sentence = "The retraction notice is at https://journal.org/retract and explains why."
    result = capture_message(
        message=f"{sentence}\n\nhttps://alone.org/x\n",
        project_slug="p",
        context=None,
        today=date(2026, 8, 20),
        db_path=tmp_db,
        zotero=zotero,
        title_fetcher=lambda u: "T",
    )
    assert result.claims_recorded == 1
    assert [r["claim"] for r in claims_for_url(tmp_db, "https://journal.org/retract")] == [sentence]
    assert claims_for_url(tmp_db, "https://alone.org/x") == []
    outbound = json.dumps([c.kwargs for c in zotero.post_webpage_item.call_args_list], default=str)
    assert "retraction notice" not in outbound
    assert '"https://journal.org/retract"' in outbound  # control: the payload was inspected


# --------------------------------------------------------------------------
# design.md: identifier resolution and where fetching may go
# --------------------------------------------------------------------------

ATOM = (
    '<feed xmlns="http://www.w3.org/2005/Atom"><title>query</title>'
    "<entry><title>{}</title></entry></feed>"
)


def _identifier_handler(seen: list[tuple[str, str]]):
    def handler(request: httpx.Request) -> httpx.Response:
        host, path = _host(request), request.url.path
        seen.append((host, path))
        if host == "export.arxiv.org":
            ids = {
                "1706.03762": "Attention Is All You Need",
                "hep-th/9711200": "The Large N Limit of Superconformal Field Theories and Supergravity",
            }
            q = request.url.params.get("id_list")
            return httpx.Response(200, text=ATOM.format(ids.get(q, "")))
        if host == "doi.org" and request.headers.get("accept", "").startswith(
            "application/vnd.citationstyles"
        ):
            return httpx.Response(200, json={"title": f"CSL title for {path[1:]}"})
        if host == "eutils.ncbi.nlm.nih.gov":
            pmid = request.url.params["id"]
            return httpx.Response(200, json={"result": {pmid: {"title": f"PubMed {pmid}"}}})
        if host == "api.github.com":
            if path == "/repos/octo/real":
                return httpx.Response(200, json={"full_name": "octo/real", "description": "A repo"})
            return httpx.Response(404, json={"message": "Not Found"})
        # Any scrape of the identifier page itself is what the doc says is refused.
        return httpx.Response(
            403,
            text="<html><title>Access Denied</title></html>",
            headers={"content-type": "text/html"},
        )

    return handler


IDENTIFIER_CASES = [
    ("https://doi.org/10.1038/nature14539", "CSL title for 10.1038/nature14539", "doi.org"),
    ("https://arxiv.org/abs/1706.03762", "Attention Is All You Need", "export.arxiv.org"),
    ("https://arxiv.org/pdf/1706.03762v5", "Attention Is All You Need", "export.arxiv.org"),
    ("https://pubmed.ncbi.nlm.nih.gov/31452104/", "PubMed 31452104", "eutils.ncbi.nlm.nih.gov"),
    (
        "https://www.biorxiv.org/content/10.1101/2024.01.15.575765v2.full",
        "CSL title for 10.1101/2024.01.15.575765",
        "doi.org",
    ),
    (
        "https://www.medrxiv.org/content/10.1101/2020.03.05.20031591v1",
        "CSL title for 10.1101/2020.03.05.20031591",
        "doi.org",
    ),
    ("https://github.com/octo/real", "octo/real: A repo", "api.github.com"),
]


def test_identifiers_are_resolved_not_scraped() -> None:
    """design.md "Identifiers are resolved, not scraped": every host in the table goes to
    its metadata API and never to the page itself (which the mock refuses with 403)."""
    got, want = {}, {}
    for url, title, api_host in IDENTIFIER_CASES:
        seen: list[tuple[str, str]] = []
        with _guarded_client(_identifier_handler(seen)) as client:
            got[url] = (fetch_title(url, client=client), [h for h, _ in seen])
        want[url] = (title, [api_host])
    assert got == want


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="docs/design.md:18 says arxiv.org is resolved via the export API; title_fetcher.py:236 "
    "matches only YYMM.NNNNN ids, so old-style ids (hep-th/9711200) fall back to the scrape "
    "arXiv refuses and stay title:unresolved",
)
def test_old_style_arxiv_ids_are_resolved_too() -> None:
    seen: list[tuple[str, str]] = []
    with _guarded_client(_identifier_handler(seen)) as client:
        # Positive control: a new-style id goes to the export API.
        assert (
            fetch_title("https://arxiv.org/abs/1706.03762", client=client)
            == "Attention Is All You Need"
        )
        got = fetch_title("https://arxiv.org/abs/hep-th/9711200", client=client)
    with known_defect():
        assert got == "The Large N Limit of Superconformal Field Theories and Supergravity", seen


def test_identifier_failure_falls_back_to_the_ordinary_scrape() -> None:
    """design.md: "if any of it fails, the ordinary scrape still runs as a fallback.
    Dead or private GitHub repos 404 and stay unresolved"."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("accept", "").startswith("application/vnd.citationstyles"):
            return httpx.Response(500)
        if _host(request) == "api.github.com" or request.url.path == "/octo/private":
            return httpx.Response(404)
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html><head><title>Landing page</title></head>" + "<p>x</p>" * 400,
        )

    with _guarded_client(handler) as client:
        assert fetch_title("https://doi.org/10.1000/xyz123", client=client) == "Landing page"
        url = "https://github.com/octo/private"
        assert fetch_title(url, client=client) == url


NON_PUBLIC = [
    "http://2130706433/",
    "http://0x7f000001/",
    "http://127.1/",
    "http://169.254.169.254/latest/meta-data/",
]


def test_non_public_addresses_are_refused_however_spelled() -> None:
    """design.md: "Numeric host spellings (2130706433, 0x7f000001, 127.1) resolve like any
    other and are refused the same way"; README: "on every redirect hop"."""
    reached: list[str] = []
    target = {"url": ""}

    def handler(request: httpx.Request) -> httpx.Response:
        reached.append(str(request.url))
        if _host(request) == "public.org" and request.url.path == "/hop":
            return httpx.Response(302, headers={"location": target["url"]})
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<html><title>Public</title></html>" + "<p>x</p>" * 400,
        )

    hop = "https://public.org/hop"
    with _guarded_client(handler) as client:
        direct = {url: fetch_title(url, client=client) for url in NON_PUBLIC}
        assert direct == {url: url for url in NON_PUBLIC}
        assert reached == []
        # A public URL that redirects there is refused at the second hop.
        for url in NON_PUBLIC:
            target["url"] = url
            assert fetch_title(hop, client=client) == hop, url
        assert len(reached) == len(NON_PUBLIC)
        # Positive control: a public page is fetched and titled.
        assert fetch_title("https://public.org/page", client=client) == "Public"


def test_title_lookup_budget_is_one_second() -> None:
    """README: "Title lookup has a one-second budget. On timeout the URL stands in"."""
    assert DEFAULT_TIMEOUT_S == 1.0
    with build_fetch_client() as client:
        assert client.timeout == httpx.Timeout(1.0)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated", request=request)

    with _guarded_client(handler) as client:
        assert fetch_title("https://slow.org/x", client=client) == "https://slow.org/x"


# --------------------------------------------------------------------------
# design.md: Proving a page still says what it said
# --------------------------------------------------------------------------


def _page_client(body: bytes) -> httpx.Client:
    return _guarded_client(
        lambda r: httpx.Response(200, content=body, headers={"content-type": "application/pdf"})
    )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="docs/design.md:61 says a page over 5 MB is skipped, never prefix-hashed; snapshot.py:80 "
    "hashes up to 32 MiB and records a prefix hash past that (covers_bytes, complete=False)",
)
def test_a_page_over_5_mb_is_not_hashed() -> None:
    """design.md: "The hash covers the complete document or it is not recorded: a page
    over 5 MB is reported and skipped rather than hashed to its first few megabytes"."""
    small = b"%PDF-1.7 small document\n" * 40
    with _page_client(small) as client:
        read = hash_page("https://papers.org/small.pdf", client=client)
    assert (read.digest, read.complete, read.covers_bytes) == (
        hashlib.sha256(small).hexdigest(),
        True,
        len(small),
    )

    big = b"\0" * (6 * 1024 * 1024)
    with _page_client(big) as client:
        read = hash_page("https://papers.org/big.pdf", client=client)
    with known_defect():
        assert not (read.complete and read.covers_bytes == len(big)), "a 6 MiB page was hashed"


def test_hash_is_stamped_onto_extra_preserving_other_lines() -> None:
    """design.md: "stamped onto the Zotero item's `extra` field as `Content-SHA256: …`
    ... Other `extra` lines are preserved"."""
    patches: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.url.path.rsplit("/", 1)[1]
        if request.method == "GET":
            data = {
                "url": "https://h.org/a",
                "extra": "My note\nContent-SHA256: old\nPMID: 1",
                "deleted": 1 if key == "TRASHED" else 0,
            }
            return httpx.Response(
                200,
                json={"key": key, "version": 5, "data": data},
                headers={"Last-Modified-Version": "5"},
            )
        patches.append(
            {
                "key": key,
                **json.loads(request.content),
                "if": request.headers["If-Unmodified-Since-Version"],
            }
        )
        return httpx.Response(204)

    client = ZoteroClient(
        api_key="k",
        library_id="1",
        library_type="user",
        web_sources_collection_key="C",
        transport=httpx.MockTransport(handler),
    )
    assert client.record_content_hash("LIVE", "abc123") is True
    assert patches == [
        {"key": "LIVE", "extra": "My note\nPMID: 1\nContent-SHA256: abc123", "if": "5"}
    ]
    # Negative control: an item in the trash is never stamped.
    assert client.record_content_hash("TRASHED", "abc123") is False
    assert len(patches) == 1


# --------------------------------------------------------------------------
# Documented CLIs: every flag the docs show exists, and an unknown one is refused
# --------------------------------------------------------------------------

DOCUMENTED_FLAGS = {
    "snapshot_pages.py": ["--dry-run", "--verify", "--limit"],
    "show_claims.py": ["--url", "--search"],
    "drain_queue.py": ["--dry-run"],
    "zotero_capture_health.py": ["--list-incidents", "--ack", "--ack-all"],
    "corroborate_github.py": ["--apply"],
}


@pytest.mark.parametrize("script", sorted(DOCUMENTED_FLAGS))
def test_documented_script_flags_exist(script: str, tmp_path: Path) -> None:
    # Each flag here is one the docs actually show on a command line for this script
    # (README, design.md, or the usage block in the script's own docstring).
    shown = README + DESIGN + (SCRIPTS / script).read_text()
    for flag in DOCUMENTED_FLAGS[script]:
        assert re.search(rf"scripts/{re.escape(script)}\s+{flag}(?![\w-])", shown), flag
    env = clean_env(tmp_path / "state")

    def run(*a: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / script), *a],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    helped = run("--help")
    assert helped.returncode == 0
    options = set(re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", helped.stdout))
    assert set(DOCUMENTED_FLAGS[script]) <= options
    refused = run("--no-such-flag")
    assert refused.returncode == 2
    assert "unrecognized arguments: --no-such-flag" in refused.stderr


def test_snapshot_verify_refuses_snapshot_only_flags(tmp_path: Path) -> None:
    """design.md shows `--dry-run` and `--verify` as separate passes."""
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "snapshot_pages.py"), "--verify", "--dry-run"],
        env=clean_env(tmp_path / "state"),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 2
    assert "--dry-run cannot be combined with --verify" in proc.stderr
    # Positive control: each flag alone passes argument checking and goes on to
    # load the configuration, which this sandbox has none of. So the refusal
    # above is the combination's, not either flag's.
    for alone in ("--verify", "--dry-run"):
        run = subprocess.run(
            [sys.executable, str(SCRIPTS / "snapshot_pages.py"), alone],
            env=clean_env(tmp_path / alone.strip("-") / "state"),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert run.returncode == 1, (alone, run.stderr[-300:])
        assert "cannot be combined" not in run.stderr, alone
        assert "missing required environment variable(s)" in run.stderr, alone


def _health(state: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "zotero_capture_health.py"), *args],
        env=clean_env(state),
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_unknown_incident_id_exits_nonzero_and_changes_nothing(tmp_path: Path) -> None:
    """design.md: "An unknown id exits non-zero and changes nothing"."""
    state = tmp_path / "state"
    state.mkdir()
    open_incident(
        state / "health.db",
        incident_id="real-1",
        url="https://h.org/a",
        root="/old/root",
        pinned_root="/new/root",
        kind="stale",
        ts="2026-09-01T00:00:00+00:00",
    )
    bad = _health(state, "--ack", "nosuch")
    assert bad.returncode == 1
    assert "no open incident with id nosuch" in bad.stderr
    assert [i["incident_id"] for i in open_incidents(state / "health.db", limit=10)] == ["real-1"]
    # Positive control: the real id resolves.
    ok = _health(state, "--ack", "real-1")
    assert (ok.returncode, ok.stdout) == (0, "zotero-provenance: resolved real-1\n")
    assert open_incidents(state / "health.db", limit=10) == []
    listed = _health(state, "--list-incidents")
    assert listed.stdout == "zotero-provenance: no open integrity incidents\n"


def test_health_cli_docstring_exit_claim(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    assert _health(state).returncode == 0  # control: the hook path does exit 0
    rc = _health(state, "--ack", "nosuch").returncode
    assert rc == 0 or "Exits 0 no matter what" not in health_cli.__doc__


def test_future_dated_records_are_a_clock_problem() -> None:
    """design.md: "Records dated in the future are reported as a clock problem rather
    than treated as perpetually recent"."""
    now = datetime(2026, 9, 10, 12, 0).astimezone()

    def line(ts: datetime) -> str:
        return json.dumps({"ts": ts.isoformat(), "event": "configuration-error", "detail": "x"})

    future = evaluate(
        [line(now + timedelta(days=3))], pinned_root=None, now=now, window=timedelta(hours=24)
    )
    assert future == [
        "1 record(s) are dated in the future — a clock is wrong, "
        "and they would otherwise be treated as recent faults indefinitely"
    ]
    # Positive controls: healthy silence, and a recent fault reported as a fault.
    assert evaluate([], pinned_root=None, now=now, window=timedelta(hours=24)) == []
    recent = evaluate(
        [line(now - timedelta(hours=1))], pinned_root=None, now=now, window=timedelta(hours=24)
    )
    assert recent and not any("future" in w for w in recent)
    stale = evaluate(
        [line(now - timedelta(hours=30))], pinned_root=None, now=now, window=timedelta(hours=24)
    )
    assert stale == []  # "Operational faults decay"

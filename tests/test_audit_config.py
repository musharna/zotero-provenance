"""Audit: configuration and environment.

Every environment variable the package reads, with missing, empty, invalid and
conflicting values, the defaults, the precedence between sources, and the exact
error text a caller sees. No test here talks to Zotero or the network: the
Zotero client gets an `httpx.MockTransport`, the GitHub token lookup gets a
stubbed `subprocess.run`, and `main()` entry points get a stubbed capture.

The shell side of the configuration (hooks/lib.sh) is driven for real with
bash, because the hooks and the Python package each resolve the state
directory and the secrets file on their own, and only running both can show
whether they agree.

Tests marked `xfail(strict=True)` reproduce a defect in the code as it stands;
each reason names it. Strict, so a fix turns the suite red until the marker is
removed.
"""

from __future__ import annotations

import importlib.util
import json
import math
import os
import signal
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from conftest import KnownDefect, known_defect

from zotero_capture import cli, health_cli, staleness, title_fetcher
from zotero_capture import github_visibility
from zotero_capture.config import (
    DEFAULT_SECRETS_FILE,
    REQUIRED_VARS,
    Config,
    ConfigError,
    _state_dir,
    load_config,
)
from zotero_capture.project_slug import FALLBACK_SLUG, derive_slug
from zotero_capture.zotero_client import DEFAULT_API_BASE, ZoteroClient, api_base

REPO = Path(__file__).resolve().parents[1]
LIB_SH = REPO / "hooks" / "lib.sh"
SETUP_PY = REPO / "scripts" / "zotero_setup.py"

FULL = {
    "ZOTERO_API_KEY": "key-abc",
    "ZOTERO_LIBRARY_ID": "12345",
    "ZOTERO_WEBSOURCES_COLLECTION_KEY": "COLLKEY1",
    "HOME": "/nonexistent-home",
}

MISSING_TAIL = (
    f"\nSet them in your shell or in {DEFAULT_SECRETS_FILE} (run `/zotero-setup` to create it)."
)

ZOTERO_VARS = (
    *REQUIRED_VARS,
    "ZOTERO_LIBRARY_TYPE",
    "ZOTERO_API_BASE",
    "ZOTERO_CAPTURE_STATE_DIR",
    "ZOTERO_CAPTURE_DISABLE",
    "ZOTERO_CAPTURE_PROJECT",
    "ZOTERO_CAPTURE_PROJECT_ROOTS",
    "ZOTERO_CAPTURE_WORKER_DEADLINE_S",
    "ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS",
    "ZOTERO_SECRETS_FILE",
    "ZOTERO_PROVENANCE_INSTALLED_MANIFEST",
    "XDG_STATE_HOME",
    "GITHUB_TOKEN",
    "CLAUDE_CODE_BRIDGE_SESSION_ID",
    "CLAUDE_CODE_REMOTE",
)


@pytest.fixture(autouse=True)
def _no_ambient_config(monkeypatch):
    """No test here may see the configuration of the machine running it."""
    for name in ZOTERO_VARS:
        monkeypatch.delenv(name, raising=False)


def _bash_env(home: Path, **extra: str) -> dict[str, str]:
    """A bash environment with nothing from this machine but PATH."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), **extra}


def _bash_state_dir(env: dict[str, str]) -> str:
    """The state directory hooks/lib.sh resolves, by running it."""
    out = subprocess.run(
        ["bash", "-c", 'source "$1"; zp_log_path', "bash", str(LIB_SH)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.endswith("/capture.log"), out.stdout
    return out.stdout[: -len("/capture.log")]


# --------------------------------------------------------------------------
# load_config: required variables, defaults, invalid values, error text
# --------------------------------------------------------------------------


def test_full_config_loads_every_field_exactly():
    cfg = load_config({**FULL, "ZOTERO_LIBRARY_TYPE": "group", "ZOTERO_CAPTURE_STATE_DIR": "/s"})
    assert cfg == Config(
        api_key="key-abc",
        library_id="12345",
        library_type="group",
        collection_key="COLLKEY1",
        state_dir=Path("/s"),
    )
    assert cfg.db_path == Path("/s/url_index.db")
    assert cfg.log_path == Path("/s/capture.log")


def test_missing_message_lists_exactly_the_missing_vars_in_declared_order():
    with pytest.raises(ConfigError) as exc:
        load_config({"ZOTERO_LIBRARY_ID": "1", "HOME": "/h"})
    assert str(exc.value) == (
        "missing required environment variable(s): "
        "ZOTERO_API_KEY, ZOTERO_WEBSOURCES_COLLECTION_KEY" + MISSING_TAIL
    )
    # Positive control: supplying the two named makes the same env load.
    cfg = load_config(
        {
            "ZOTERO_LIBRARY_ID": "1",
            "HOME": "/h",
            "ZOTERO_API_KEY": "k",
            "ZOTERO_WEBSOURCES_COLLECTION_KEY": "C",
        }
    )
    assert (cfg.api_key, cfg.library_id, cfg.collection_key) == ("k", "1", "C")


def test_empty_environment_names_all_three():
    with pytest.raises(ConfigError) as exc:
        load_config({})
    assert str(exc.value) == (
        "missing required environment variable(s): "
        "ZOTERO_API_KEY, ZOTERO_LIBRARY_ID, ZOTERO_WEBSOURCES_COLLECTION_KEY" + MISSING_TAIL
    )
    assert load_config(FULL).library_id == "12345"


def test_empty_string_counts_as_missing():
    field_of = {
        "ZOTERO_API_KEY": "api_key",
        "ZOTERO_LIBRARY_ID": "library_id",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "collection_key",
    }
    # Every required variable is checked here, not only the ones listed today.
    assert set(field_of) == set(REQUIRED_VARS)
    for name in REQUIRED_VARS:
        with pytest.raises(ConfigError) as exc:
            load_config({**FULL, name: ""})
        assert str(exc.value) == (
            f"missing required environment variable(s): {name}" + MISSING_TAIL
        ), name
        # Positive control: a one-character value is not missing, and it is the
        # value that lands in the field this variable sets.
        assert getattr(load_config({**FULL, name: "x"}), field_of[name]) == "x", name


def test_library_type_defaults_to_user_and_accepts_group():
    assert load_config(FULL).library_type == "user"
    assert load_config({**FULL, "ZOTERO_LIBRARY_TYPE": "user"}).library_type == "user"
    assert load_config({**FULL, "ZOTERO_LIBRARY_TYPE": "group"}).library_type == "group"


def test_library_type_is_exact_and_the_error_quotes_the_value():
    for bad in ["User", "GROUP", "groups", "users", " user", "user ", ""]:
        with pytest.raises(ConfigError) as exc:
            load_config({**FULL, "ZOTERO_LIBRARY_TYPE": bad})
        assert str(exc.value) == f"ZOTERO_LIBRARY_TYPE must be 'user' or 'group', got {bad!r}"
    assert load_config({**FULL, "ZOTERO_LIBRARY_TYPE": "user"}).library_type == "user"


def test_missing_vars_are_reported_before_a_bad_library_type():
    """Two faults at once: the missing identity is what is named, not the type."""
    with pytest.raises(ConfigError) as exc:
        load_config({"ZOTERO_LIBRARY_TYPE": "nonsense", "HOME": "/h"})
    assert str(exc.value).startswith("missing required environment variable(s): ZOTERO_API_KEY")
    with pytest.raises(ConfigError) as exc2:
        load_config({**FULL, "ZOTERO_LIBRARY_TYPE": "nonsense"})
    assert str(exc2.value) == "ZOTERO_LIBRARY_TYPE must be 'user' or 'group', got 'nonsense'"
    # Positive control: the same complete environment with a valid type loads,
    # so the refusal above is the type's alone.
    assert load_config({**FULL, "ZOTERO_LIBRARY_TYPE": "group"}).library_type == "group"


def test_load_config_without_argument_reads_os_environ(monkeypatch, tmp_path):
    for k, v in FULL.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    cfg = load_config()
    assert (cfg.library_id, cfg.state_dir) == ("12345", tmp_path)
    monkeypatch.delenv("ZOTERO_LIBRARY_ID")
    with pytest.raises(ConfigError) as exc:
        load_config()
    assert str(exc.value) == (
        "missing required environment variable(s): ZOTERO_LIBRARY_ID" + MISSING_TAIL
    )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="config.py:66 the missing-credentials error always names the default secrets "
    "path, even when ZOTERO_SECRETS_FILE points the hooks at another file",
)
def test_missing_message_names_the_secrets_file_actually_in_use(tmp_path):
    custom = str(tmp_path / "elsewhere" / "zp.env")
    env = {"ZOTERO_LIBRARY_ID": "1", "HOME": "/h"}
    with pytest.raises(ConfigError) as plain:
        load_config(env)
    assert DEFAULT_SECRETS_FILE in str(plain.value)
    with pytest.raises(ConfigError) as exc:
        load_config({**env, "ZOTERO_SECRETS_FILE": custom})
    # The hooks source $ZOTERO_SECRETS_FILE, not the default; telling the user
    # to edit the default sends them to a file nothing reads.
    with known_defect():
        assert custom in str(exc.value)
    assert DEFAULT_SECRETS_FILE not in str(exc.value)


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="config.py:61 a CR left by a CRLF secrets file is accepted in a required "
    "value; build_client then fails every capture with httpx.InvalidURL, not a ConfigError",
)
def test_carriage_return_from_a_crlf_secrets_file_is_a_config_error(tmp_path):
    # Real bash sources a CRLF file the way hooks/lib.sh does. No
    # ZOTERO_LIBRARY_TYPE line: it is optional, and when present its own
    # validation happens to catch the CR.
    secrets = tmp_path / "secrets.env"
    secrets.write_bytes(
        b"ZOTERO_API_KEY=key-abc\r\nZOTERO_LIBRARY_ID=12345\r\n"
        b"ZOTERO_WEBSOURCES_COLLECTION_KEY=COLLKEY1\r\n"
    )
    out = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; zp_load_secrets; printf %s "$ZOTERO_LIBRARY_ID"',
            "bash",
            str(LIB_SH),
        ],
        env=_bash_env(tmp_path, ZOTERO_SECRETS_FILE=str(secrets)),
        capture_output=True,
        check=True,
    )
    library_id = out.stdout.decode()
    assert library_id == "12345\r"
    # Positive control: the clean value loads and builds a client.
    assert load_config(FULL).library_id == "12345"
    # The defect: the CR is accepted, and the first thing that notices is httpx.
    with pytest.raises(httpx.InvalidURL):
        ZoteroClient(
            api_key="k",
            library_id=library_id,
            library_type="user",
            web_sources_collection_key="C",
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        )
    with known_defect(pytest.fail.Exception):
        with pytest.raises(ConfigError) as exc:
            load_config({**FULL, "ZOTERO_LIBRARY_ID": library_id})
    assert "ZOTERO_LIBRARY_ID" in str(exc.value)


# --------------------------------------------------------------------------
# State directory: precedence, empties, and parity with hooks/lib.sh
# --------------------------------------------------------------------------


def test_state_dir_precedence_explicit_then_xdg_then_home():
    both = {"HOME": "/h", "XDG_STATE_HOME": "/x", "ZOTERO_CAPTURE_STATE_DIR": "/e"}
    assert _state_dir(both) == Path("/e")
    assert _state_dir({**both, "ZOTERO_CAPTURE_STATE_DIR": ""}) == Path("/x/zotero-provenance")
    assert _state_dir({"HOME": "/h", "XDG_STATE_HOME": ""}) == Path(
        "/h/.local/state/zotero-provenance"
    )
    assert _state_dir({"HOME": "/h"}) == Path("/h/.local/state/zotero-provenance")


def test_explicit_state_dir_is_used_verbatim_not_suffixed():
    """The explicit dir IS the state dir; XDG and HOME get /zotero-provenance appended."""
    assert _state_dir({"ZOTERO_CAPTURE_STATE_DIR": "/e"}) == Path("/e")
    assert _state_dir({"XDG_STATE_HOME": "/e"}) == Path("/e/zotero-provenance")


def test_tilde_in_explicit_and_xdg_state_dir_is_expanded(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert _state_dir({"ZOTERO_CAPTURE_STATE_DIR": "~/zp"}) == tmp_path / "zp"
    assert _state_dir({"XDG_STATE_HOME": "~/st"}) == tmp_path / "st" / "zotero-provenance"
    assert _state_dir({"ZOTERO_CAPTURE_STATE_DIR": "/abs"}) == Path("/abs")


def test_hooks_and_python_agree_on_the_state_dir(tmp_path):
    """The hooks append stderr to <state>/capture.log; Python writes the same log."""
    home = tmp_path / "home"
    cases = [
        {},
        {"XDG_STATE_HOME": "/x"},
        {"XDG_STATE_HOME": ""},
        {"ZOTERO_CAPTURE_STATE_DIR": "/e"},
        {"ZOTERO_CAPTURE_STATE_DIR": "", "XDG_STATE_HOME": "/x"},
        {"ZOTERO_CAPTURE_STATE_DIR": "/e", "XDG_STATE_HOME": "/x"},
    ]
    resolved = []
    for extra in cases:
        env = _bash_env(home, **extra)
        assert _bash_state_dir(env) == str(_state_dir(env)), extra
        resolved.append(str(_state_dir(env)))
    assert resolved == [
        f"{home}/.local/state/zotero-provenance",
        "/x/zotero-provenance",
        f"{home}/.local/state/zotero-provenance",
        "/e",
        "/x/zotero-provenance",
        "/e",
    ]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="config.py:53 with HOME set but empty, Python resolves the relative "
    "'.local/state/zotero-provenance' while hooks/lib.sh resolves "
    "'/.local/state/zotero-provenance'",
)
def test_hooks_and_python_agree_on_the_state_dir_when_home_is_empty(tmp_path):
    assert _bash_state_dir(_bash_env(tmp_path)) == str(_state_dir(_bash_env(tmp_path)))
    env = _bash_env(tmp_path, HOME="")
    with known_defect():
        assert _bash_state_dir(env) == str(_state_dir(env))


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="config.py:49-51 a relative XDG_STATE_HOME is used as-is, so the dedup index "
    "and log follow the hook's working directory (XDG spec: relative paths are invalid)",
)
def test_relative_xdg_state_home_is_ignored():
    assert _state_dir({"HOME": "/h", "XDG_STATE_HOME": "/abs"}) == Path("/abs/zotero-provenance")
    with known_defect():
        assert _state_dir({"HOME": "/h", "XDG_STATE_HOME": "rel/state"}) == Path(
            "/h/.local/state/zotero-provenance"
        )


# --------------------------------------------------------------------------
# Secrets file (hooks/lib.sh, real bash) and how it combines with the shell env
# --------------------------------------------------------------------------


def _source_secrets(env: dict[str, str]) -> dict[str, str]:
    """What a CHILD of the hook sees after zp_load_secrets.

    Read from `env -0` in a child process, not from the hook's own shell: the
    Python CLI is a child, so a value sourced but not exported never reaches it.
    """
    out = subprocess.run(
        ["bash", "-c", 'source "$1"; zp_load_secrets; env -0', "bash", str(LIB_SH)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    seen = dict(item.split("=", 1) for item in out.stdout.split("\0") if "=" in item)
    keys = {
        "ZOTERO_API_KEY": "ZOTERO_API_KEY",
        "ZOTERO_LIBRARY_ID": "ZOTERO_LIBRARY_ID",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "ZOTERO_WEBSOURCES_COLLECTION_KEY",
        "STATE": "ZOTERO_CAPTURE_STATE_DIR",
    }
    return {short: seen.get(name, "<unset>") for short, name in keys.items()}


def test_default_secrets_file_is_read_from_home(tmp_path):
    home = tmp_path / "home"
    path = home / ".config" / "zotero-provenance" / "secrets.env"
    path.parent.mkdir(parents=True)
    path.write_text("ZOTERO_API_KEY=a\nZOTERO_LIBRARY_ID=7\nZOTERO_WEBSOURCES_COLLECTION_KEY=C\n")
    got = _source_secrets(_bash_env(home))
    assert got == {
        "ZOTERO_API_KEY": "a",
        "ZOTERO_LIBRARY_ID": "7",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "C",
        "STATE": "<unset>",
    }
    # The default path in Python names the same file the hook reads.
    assert Path(DEFAULT_SECRETS_FILE.replace("~", str(home), 1)) == path


def test_zotero_secrets_file_overrides_the_default_location(tmp_path):
    home = tmp_path / "home"
    default = home / ".config" / "zotero-provenance" / "secrets.env"
    default.parent.mkdir(parents=True)
    default.write_text("ZOTERO_LIBRARY_ID=from-default\n")
    alt = tmp_path / "alt.env"
    alt.write_text("ZOTERO_LIBRARY_ID=from-alt\n")
    assert _source_secrets(_bash_env(home))["ZOTERO_LIBRARY_ID"] == "from-default"
    got = _source_secrets(_bash_env(home, ZOTERO_SECRETS_FILE=str(alt)))
    assert got["ZOTERO_LIBRARY_ID"] == "from-alt"


def test_missing_secrets_file_leaves_the_shell_env_untouched(tmp_path):
    env = _bash_env(
        tmp_path,
        ZOTERO_SECRETS_FILE=str(tmp_path / "absent.env"),
        ZOTERO_LIBRARY_ID="from-shell",
    )
    got = _source_secrets(env)
    assert got["ZOTERO_LIBRARY_ID"] == "from-shell"
    assert got["ZOTERO_API_KEY"] == "<unset>"


def test_secrets_file_wins_over_the_shell_environment(tmp_path):
    """Pinned, not judged: a value in the file replaces one already exported.

    `set -a; source` assigns over the inherited value, so an exported
    ZOTERO_LIBRARY_ID cannot redirect a hook while the file names another.
    """
    alt = tmp_path / "s.env"
    alt.write_text("ZOTERO_LIBRARY_ID=from-file\nZOTERO_CAPTURE_STATE_DIR=/from-file\n")
    got = _source_secrets(
        _bash_env(
            tmp_path,
            ZOTERO_SECRETS_FILE=str(alt),
            ZOTERO_LIBRARY_ID="from-shell",
            ZOTERO_API_KEY="shell-key",
        )
    )
    assert got["ZOTERO_LIBRARY_ID"] == "from-file"
    assert got["STATE"] == "/from-file"
    # A variable the file does not set keeps the shell's value.
    assert got["ZOTERO_API_KEY"] == "shell-key"


# --------------------------------------------------------------------------
# ZOTERO_API_BASE and the client the config builds
# --------------------------------------------------------------------------


def test_api_base_default_override_and_trailing_slashes(monkeypatch):
    assert api_base() == DEFAULT_API_BASE == "https://api.zotero.org"
    monkeypatch.setenv("ZOTERO_API_BASE", "http://127.0.0.1:9/")
    assert api_base() == "http://127.0.0.1:9"
    monkeypatch.setenv("ZOTERO_API_BASE", "http://127.0.0.1:9/zot//")
    assert api_base() == "http://127.0.0.1:9/zot"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="zotero_client.py:28 an empty ZOTERO_API_BASE yields '' instead of the "
    "default, so every request fails with httpx.UnsupportedProtocol",
)
def test_empty_api_base_falls_back_to_the_default(monkeypatch):
    assert api_base() == DEFAULT_API_BASE
    monkeypatch.setenv("ZOTERO_API_BASE", "")
    with known_defect():
        assert api_base() == DEFAULT_API_BASE


@pytest.mark.parametrize(
    ("library_type", "prefix"), [("user", "/users/12345"), ("group", "/groups/12345")]
)
def test_built_client_addresses_the_configured_library(monkeypatch, library_type, prefix):
    monkeypatch.setenv("ZOTERO_API_BASE", "http://zotero.test")
    cfg = load_config({**FULL, "ZOTERO_LIBRARY_TYPE": library_type})
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(404)

    client = ZoteroClient(
        api_key=cfg.api_key,
        library_id=cfg.library_id,
        library_type=cfg.library_type,
        web_sources_collection_key=cfg.collection_key,
        transport=httpx.MockTransport(handler),
    )
    with client:
        assert client.item_exists("ABCD2345") is False
    assert [str(r.url) for r in seen] == [f"http://zotero.test{prefix}/items/ABCD2345"]
    assert seen[0].headers["Authorization"] == "Bearer key-abc"
    assert seen[0].headers["Zotero-API-Version"] == "3"


def test_build_client_maps_config_fields_and_timeout(monkeypatch):
    captured: list[dict] = []

    class FakeClient:
        def __init__(self, **kwargs):
            captured.append(kwargs)

    monkeypatch.setattr(cli, "ZoteroClient", FakeClient)
    cfg = load_config({**FULL, "ZOTERO_LIBRARY_TYPE": "group"})
    cli.build_client(cfg)
    cli.build_client(cfg, timeout=30.0)
    base = {
        "api_key": "key-abc",
        "library_id": "12345",
        "library_type": "group",
        "web_sources_collection_key": "COLLKEY1",
    }
    assert captured == [base, {**base, "timeout": 30.0}]


# --------------------------------------------------------------------------
# cli.main: disable switch, configuration errors, path precedence
# --------------------------------------------------------------------------


@pytest.fixture
def quiet_main(monkeypatch):
    """main() installs a SIGTERM handler and logging handlers; keep both local."""
    monkeypatch.setattr(cli, "install_termination_handler", lambda: None)
    monkeypatch.setattr(cli, "configure_hook_logging", lambda *a, **k: None)


def _log_events(state: Path) -> list[dict]:
    path = state / "capture.log"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_disable_is_exactly_the_string_1(monkeypatch, tmp_path, quiet_main, capsys):
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ZOTERO_CAPTURE_DISABLE", "1")
    assert cli.main(["--message", "x"]) == 0
    assert _log_events(tmp_path) == []
    assert capsys.readouterr().err == ""
    # Anything but "1" is not a disable: with no credentials it reaches config.
    values = ["true", "yes", "0", " 1", "1 ", ""]
    for value in values:
        monkeypatch.setenv("ZOTERO_CAPTURE_DISABLE", value)
        assert cli.main(["--message", "x"]) == 0, value
    assert [e["event"] for e in _log_events(tmp_path)] == ["configuration-error"] * len(values)


def test_missing_config_is_loud_but_never_fails_a_capture(
    monkeypatch, tmp_path, quiet_main, capsys
):
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "1")
    expected = (
        "missing required environment variable(s): "
        "ZOTERO_API_KEY, ZOTERO_WEBSOURCES_COLLECTION_KEY" + MISSING_TAIL
    )
    assert cli.main(["--message", "see https://example.org/"]) == 0
    assert capsys.readouterr().err == f"zotero-provenance: {expected}\n"
    (event,) = _log_events(tmp_path)
    assert (event["event"], event["detail"]) == ("configuration-error", expected)
    # Triage is a command a person runs, so the same fault exits 1.
    assert cli.main(["--triage", "https://example.org/"]) == 1
    assert capsys.readouterr().err == f"zotero-provenance: {expected}\n"


def test_bad_library_type_reaches_the_log_with_its_exact_text(monkeypatch, tmp_path, quiet_main):
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    for k, v in FULL.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "Group")
    assert cli.main(["--message", "x"]) == 0
    (event,) = _log_events(tmp_path)
    assert event["detail"] == "ZOTERO_LIBRARY_TYPE must be 'user' or 'group', got 'Group'"


def test_paths_and_identity_handed_to_capture(monkeypatch, tmp_path, quiet_main):
    """--db-path/--log-path beat the state dir; the ledger never moves with them."""
    state = tmp_path / "state"
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(state))
    monkeypatch.setenv("ZOTERO_API_BASE", "http://zotero.test/")
    for k, v in FULL.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "group")
    calls: list[dict] = []
    monkeypatch.setattr(cli, "run_capture", lambda **kw: calls.append(kw))

    assert cli.main(["--message", "m", "--project", "p"]) == 0
    assert (
        cli.main(
            [
                "--message",
                "m",
                "--project",
                "p",
                "--db-path",
                str(tmp_path / "other.db"),
                "--log-path",
                str(tmp_path / "other.log"),
            ]
        )
        == 0
    )
    identity = {
        "api_origin": "http://zotero.test",
        "library_type": "group",
        "library_id": "12345",
        "collection_key": "COLLKEY1",
    }
    first, second = calls
    assert (first["db_path"], first["log_path"]) == (state / "url_index.db", state / "capture.log")
    assert (second["db_path"], second["log_path"]) == (
        tmp_path / "other.db",
        tmp_path / "other.log",
    )
    assert first["ledger_path"] == second["ledger_path"] == state / "health.db"
    assert first["identity"] == second["identity"] == identity
    assert first["project"] == "p"


def test_project_override_env_reaches_capture(monkeypatch, tmp_path, quiet_main):
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    for k, v in FULL.items():
        monkeypatch.setenv(k, v)
    calls: list[dict] = []
    monkeypatch.setattr(cli, "run_capture", lambda **kw: calls.append(kw))
    monkeypatch.setenv("ZOTERO_CAPTURE_PROJECT", "from-env")
    assert cli.main(["--message", "m", "--cwd", str(tmp_path)]) == 0
    # --project beats the env override, which beats derivation from --cwd.
    assert cli.main(["--message", "m", "--cwd", str(tmp_path), "--project", "flag"]) == 0
    assert [c["project"] for c in calls] == ["from-env", "flag"]


# --------------------------------------------------------------------------
# ZOTERO_CAPTURE_WORKER_DEADLINE_S
# --------------------------------------------------------------------------


def test_worker_deadline_override_and_fallbacks(monkeypatch):
    assert cli.WORKER_DEADLINE_S == 120
    assert cli._worker_deadline() == 120
    cases = {
        "": 120,
        "0": 120,
        "-5": 120,
        "abc": 120,
        "1.5": 120,
        " 12": 120,
        "12": 12,
        "1": 1,
        "007": 7,
    }
    for raw, expected in cases.items():
        monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", raw)
        assert cli._worker_deadline() == expected, raw


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="cli.py:67 str.isdigit() accepts a superscript digit that int() rejects, so "
    "ZOTERO_CAPTURE_WORKER_DEADLINE_S='²' raises ValueError instead of falling back to 120",
)
def test_worker_deadline_non_decimal_digit_falls_back(monkeypatch):
    monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", "abc")
    assert cli._worker_deadline() == 120
    monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", "²")
    with known_defect(ValueError):
        assert cli._worker_deadline() == 120


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="cli.py:67 an all-digit ZOTERO_CAPTURE_WORKER_DEADLINE_S past C int range is "
    "returned unclamped; the worker's signal.alarm (cli.py:114) raises OverflowError",
)
def test_worker_deadline_is_always_armable(monkeypatch):
    """Arms the real alarm with what _worker_deadline returns, then disarms it."""
    previous = signal.signal(signal.SIGALRM, signal.SIG_IGN)
    try:
        monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", "12")
        signal.alarm(cli._worker_deadline())
        assert signal.alarm(0) == 12
        monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", "99999999999")
        with known_defect(OverflowError):
            signal.alarm(cli._worker_deadline())
        assert signal.alarm(0) > 0
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


# --------------------------------------------------------------------------
# ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS
# --------------------------------------------------------------------------


def test_health_window_override_and_fallbacks(monkeypatch):
    assert health_cli.DEFAULT_WINDOW_HOURS == 24.0
    assert health_cli._window() == timedelta(hours=24)
    cases = {
        "": timedelta(hours=24),
        "abc": timedelta(hours=24),
        "6": timedelta(hours=6),
        "1.5": timedelta(minutes=90),
        " 6 ": timedelta(hours=6),
        "-3": timedelta(0),
        "0": timedelta(0),
    }
    for raw, expected in cases.items():
        monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raw)
        assert health_cli._window() == expected, raw


def _health_main(monkeypatch, tmp_path, window: str) -> int:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", window)
    return health_cli.main([])


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="health_cli.py:66-69 float() accepts 'nan'; max(nan, 0.0) is nan and "
    "timedelta(hours=nan) raises ValueError, so the health check crashes (exit 3)",
)
def test_health_window_nan_falls_back_instead_of_crashing(monkeypatch, tmp_path, capsys):
    assert _health_main(monkeypatch, tmp_path, "abc") == 0
    assert capsys.readouterr().out == ""
    with known_defect(ValueError):
        assert _health_main(monkeypatch, tmp_path, "nan") == 0
    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", "nan")
    assert health_cli._window() == timedelta(hours=24)


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="health_cli.py:66-69 'inf' or '1e300' parses as a float that timedelta cannot "
    "hold; OverflowError crashes the health check instead of a usable window",
)
@pytest.mark.parametrize("raw", ["inf", "1e300"])
def test_health_window_out_of_range_does_not_crash(monkeypatch, tmp_path, capsys, raw):
    assert _health_main(monkeypatch, tmp_path, "48") == 0
    assert capsys.readouterr().out == ""
    with known_defect(OverflowError):
        assert _health_main(monkeypatch, tmp_path, raw) == 0
    assert math.isfinite(health_cli._window().total_seconds())


# --------------------------------------------------------------------------
# Session surface (CLAUDE_CODE_BRIDGE_SESSION_ID / CLAUDE_CODE_REMOTE)
# --------------------------------------------------------------------------


def test_surface_precedence():
    bridge, remote = "CLAUDE_CODE_BRIDGE_SESSION_ID", "CLAUDE_CODE_REMOTE"
    cases = [
        ({}, "local"),
        ({remote: "true"}, "remote"),
        ({remote: "1"}, "local"),
        ({remote: "True"}, "local"),
        ({bridge: "abc"}, "bridged"),
        ({bridge: ""}, "local"),
        ({bridge: "abc", remote: "true"}, "bridged"),
        ({bridge: "", remote: "true"}, "remote"),
    ]
    assert [cli._surface(env) for env, _ in cases] == [expected for _, expected in cases]


# --------------------------------------------------------------------------
# ZOTERO_CAPTURE_PROJECT / ZOTERO_CAPTURE_PROJECT_ROOTS / HOME
# --------------------------------------------------------------------------


def test_project_override_beats_a_git_root(tmp_path):
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "pkg"
    sub.mkdir()
    assert derive_slug(sub, env={}) == "myrepo"
    assert derive_slug(sub, env={"ZOTERO_CAPTURE_PROJECT": "forced"}) == "forced"
    assert derive_slug(sub, env={"ZOTERO_CAPTURE_PROJECT": ""}) == "myrepo"
    assert derive_slug(None, env={"ZOTERO_CAPTURE_PROJECT": "forced"}) == "forced"
    assert derive_slug(None, env={}) == FALLBACK_SLUG == "home"


def test_git_root_beats_project_roots(tmp_path):
    roots = tmp_path / "work"
    (roots / "repo" / ".git").mkdir(parents=True)
    cwd = roots / "repo" / "a" / "b"
    cwd.mkdir(parents=True)
    env = {"ZOTERO_CAPTURE_PROJECT_ROOTS": str(roots / "repo")}
    assert derive_slug(cwd, env=env) == "repo"
    # Positive control: without the .git, the project root decides.
    (roots / "repo" / ".git").rmdir()
    assert derive_slug(cwd, env=env) == "a"


def test_project_roots_are_pathsep_separated_and_checked_before_home(tmp_path):
    home = tmp_path / "h"
    a = home / "src"
    b = tmp_path / "srv"
    cwd_a = a / "proj1" / "deep"
    cwd_b = b / "proj2"
    for p in (cwd_a, cwd_b):
        p.mkdir(parents=True)
    env = {"HOME": str(home), "ZOTERO_CAPTURE_PROJECT_ROOTS": f"{a}{os.pathsep}{b}"}
    assert derive_slug(cwd_a, env=env) == "proj1"
    assert derive_slug(cwd_b, env=env) == "proj2"
    # Without the extra roots, HOME decides: first segment under it.
    assert derive_slug(cwd_a, env={"HOME": str(home)}) == "src"
    # Empty entries (leading or trailing separator) do not break the lookup.
    env_gaps = {"HOME": str(home), "ZOTERO_CAPTURE_PROJECT_ROOTS": f"{os.pathsep}{a}{os.pathsep}"}
    assert derive_slug(cwd_a, env=env_gaps) == "proj1"


def test_cwd_equal_to_a_root_or_home_is_the_fallback(tmp_path):
    home = tmp_path / "h"
    root = tmp_path / "r"
    home.mkdir()
    root.mkdir()
    env = {"HOME": str(home), "ZOTERO_CAPTURE_PROJECT_ROOTS": str(root)}
    assert derive_slug(home, env=env) == "home"
    assert derive_slug(root, env=env) == "home"
    # Outside every root: the basename.
    other = tmp_path / "elsewhere"
    other.mkdir()
    assert derive_slug(other, env=env) == "elsewhere"
    # No HOME in the env at all: still the basename, no KeyError.
    assert derive_slug(other, env={}) == "elsewhere"


# --------------------------------------------------------------------------
# GITHUB_TOKEN: two readers of one variable
# --------------------------------------------------------------------------


def test_read_token_strips_and_falls_back_to_gh_only_when_blank(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="gh-token\n", stderr="")

    monkeypatch.setattr(github_visibility.subprocess, "run", fake_run)
    assert github_visibility.read_token({"GITHUB_TOKEN": "  tok \n"}) == "tok"
    assert calls == []
    assert github_visibility.read_token({"GITHUB_TOKEN": "   "}) == "gh-token"
    assert github_visibility.read_token({}) == "gh-token"
    assert calls == [["gh", "auth", "token"], ["gh", "auth", "token"]]


def test_read_token_gh_failure_and_absence_mean_no_token(monkeypatch):
    def failing(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="not logged in")

    def absent(argv, **kwargs):
        raise FileNotFoundError("gh")

    monkeypatch.setattr(github_visibility.subprocess, "run", failing)
    assert github_visibility.read_token({}) == ""
    monkeypatch.setattr(github_visibility.subprocess, "run", absent)
    assert github_visibility.read_token({}) == ""
    assert github_visibility.read_token({"GITHUB_TOKEN": "t"}) == "t"


def _github_auth_header(token: str | None, monkeypatch) -> str | None:
    if token is None:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    else:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"full_name": "o/r", "description": "d"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert title_fetcher._github_title(client, "https://github.com/o/r") == "o/r: d"
    (request,) = seen
    assert str(request.url) == "https://api.github.com/repos/o/r"
    return request.headers.get("Authorization")


def test_title_fetch_sends_github_token_only_when_set(monkeypatch):
    assert _github_auth_header("tok", monkeypatch) == "Bearer tok"
    assert _github_auth_header(None, monkeypatch) is None
    assert _github_auth_header("", monkeypatch) is None


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="title_fetcher.py:306 a whitespace-only GITHUB_TOKEN is sent as 'Bearer   ' "
    "(GitHub answers 401, title unresolved); github_visibility.read_token strips it",
)
def test_title_fetch_treats_a_blank_github_token_as_none(monkeypatch):
    assert github_visibility.read_token({"GITHUB_TOKEN": "   "}) != "   "
    assert _github_auth_header(None, monkeypatch) is None
    with known_defect():
        assert _github_auth_header("   ", monkeypatch) is None


# --------------------------------------------------------------------------
# ZOTERO_PROVENANCE_INSTALLED_MANIFEST
# --------------------------------------------------------------------------


def test_installed_manifest_override_and_its_failure_modes(monkeypatch, tmp_path):
    pinned = tmp_path / "pinned.json"
    pinned.write_text(json.dumps({"version": "9.9.9"}))
    monkeypatch.setattr(staleness, "_pinned_manifest", lambda: pinned)
    # Unset and empty both fall through to the registry.
    assert staleness.installed_version() == "9.9.9"
    monkeypatch.setenv("ZOTERO_PROVENANCE_INSTALLED_MANIFEST", "")
    assert staleness.installed_version() == "9.9.9"
    # Set: it wins over the registry.
    override = tmp_path / "override.json"
    override.write_text(json.dumps({"version": "1.2.3"}))
    monkeypatch.setenv("ZOTERO_PROVENANCE_INSTALLED_MANIFEST", str(override))
    assert staleness.installed_version() == "1.2.3"
    # Unreadable, non-JSON, non-object, or no version: UNKNOWN (""), never a crash.
    monkeypatch.setenv("ZOTERO_PROVENANCE_INSTALLED_MANIFEST", str(tmp_path / "absent.json"))
    assert staleness.installed_version() == ""
    for body in ("{not json", "[1, 2]", "{}"):
        override.write_text(body)
        monkeypatch.setenv("ZOTERO_PROVENANCE_INSTALLED_MANIFEST", str(override))
        assert staleness.installed_version() == ""


# --------------------------------------------------------------------------
# scripts/zotero_setup.py: where setup writes the secrets the hooks read
# --------------------------------------------------------------------------


@pytest.fixture
def setup_module(monkeypatch):
    spec = importlib.util.spec_from_file_location("zp_setup_under_test", SETUP_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Every network step stubbed; the live round-trip is skipped by flag.
    monkeypatch.setattr(module, "configure_cli_logging", lambda *a, **k: None)
    monkeypatch.setattr(module, "key_info", lambda key: {"userID": 42})
    monkeypatch.setattr(module, "choose_library", lambda key, info, req: ("user", "42"))
    monkeypatch.setattr(module, "find_or_create_collection", lambda *a: "COLLKEY9")

    def no_network(*a, **k):
        raise AssertionError("setup reached the network")

    monkeypatch.setattr(module.httpx, "get", no_network)
    monkeypatch.setattr(module.httpx, "post", no_network)
    return module


def _run_setup(module, monkeypatch, *extra: str) -> int:
    monkeypatch.setattr(
        sys, "argv", ["zotero_setup.py", "--api-key", "key-xyz", "--no-verify", *extra]
    )
    return module.main()


SETUP_BODY = (
    "# Written by zotero-provenance setup. Keep this file private.\n"
    "ZOTERO_API_KEY=key-xyz\n"
    "ZOTERO_LIBRARY_TYPE=user\n"
    "ZOTERO_LIBRARY_ID=42\n"
    "ZOTERO_WEBSOURCES_COLLECTION_KEY=COLLKEY9\n"
)


def test_setup_writes_an_explicit_secrets_file_the_hooks_can_load(
    setup_module, monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    target = tmp_path / "explicit" / "s.env"
    assert _run_setup(setup_module, monkeypatch, "--secrets-file", str(target)) == 0
    assert target.read_text() == SETUP_BODY
    assert target.stat().st_mode & 0o777 == 0o600
    # The written file, sourced by the real hook library, is a valid config.
    got = _source_secrets(_bash_env(tmp_path / "home", ZOTERO_SECRETS_FILE=str(target)))
    cfg = load_config({**got, "HOME": "/h"})
    assert (cfg.api_key, cfg.library_id, cfg.collection_key) == ("key-xyz", "42", "COLLKEY9")


def test_setup_honours_zotero_secrets_file(setup_module, monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    custom = tmp_path / "custom" / "zp.env"
    monkeypatch.setenv("ZOTERO_SECRETS_FILE", str(custom))
    default = home / ".config" / "zotero-provenance" / "secrets.env"
    # Positive control: an explicit flag still wins over everything.
    flagged = tmp_path / "flag.env"
    assert _run_setup(setup_module, monkeypatch, "--secrets-file", str(flagged)) == 0
    assert flagged.read_text() == SETUP_BODY
    # No flag: setup must write where the hooks will read.
    assert _run_setup(setup_module, monkeypatch) == 0
    assert custom.is_file(), f"setup wrote {default} (exists: {default.exists()}) instead"
    assert custom.read_text() == SETUP_BODY
    assert not default.exists()

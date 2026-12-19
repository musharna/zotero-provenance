"""Config loading: identity must never fall back to a default."""

from __future__ import annotations

from pathlib import Path

import pytest

from zotero_capture.config import REQUIRED_VARS, ConfigError, load_config

FULL_ENV = {
    "ZOTERO_API_KEY": "k",
    "ZOTERO_LIBRARY_ID": "12345",
    "ZOTERO_WEBSOURCES_COLLECTION_KEY": "COLLKEY",
    "HOME": "/home/someone",
}


def test_loads_when_all_required_present():
    cfg = load_config(FULL_ENV)
    assert cfg.library_id == "12345"
    assert cfg.collection_key == "COLLKEY"
    assert cfg.library_type == "user"


@pytest.mark.parametrize("missing", REQUIRED_VARS)
def test_missing_required_var_raises_and_names_it(missing):
    env = {k: v for k, v in FULL_ENV.items() if k != missing}
    with pytest.raises(ConfigError) as exc:
        load_config(env)
    assert missing in str(exc.value)


def test_library_id_has_no_default():
    """Regression guard: a default library id would write into someone else's library."""
    env = {k: v for k, v in FULL_ENV.items() if k != "ZOTERO_LIBRARY_ID"}
    with pytest.raises(ConfigError):
        load_config(env)


def test_rejects_bogus_library_type():
    with pytest.raises(ConfigError):
        load_config({**FULL_ENV, "ZOTERO_LIBRARY_TYPE": "instiution"})


def test_state_dir_follows_xdg_then_home():
    cfg = load_config({**FULL_ENV, "XDG_STATE_HOME": "/xdg/state"})
    assert cfg.db_path == Path("/xdg/state/zotero-provenance/url_index.db")
    cfg2 = load_config(FULL_ENV)
    assert cfg2.log_path == Path("/home/someone/.local/state/zotero-provenance/capture.log")


def test_explicit_state_dir_wins():
    cfg = load_config({**FULL_ENV, "ZOTERO_CAPTURE_STATE_DIR": "/tmp/zp"})
    assert cfg.db_path == Path("/tmp/zp/url_index.db")
    assert cfg.log_path == Path("/tmp/zp/capture.log")


# --- fix wave: config (state dir from the mapping, secrets path, CR values) ---


def test_tilde_forms_resolve_from_the_mapping_home(monkeypatch, tmp_path):
    """`~` alone and `~/x` take the mapping's HOME; an empty HOME gives `/x` as
    `$HOME/x` does in the hooks; `~user` is not ours to resolve and still goes
    to pathlib; a mapping with no HOME falls back to the process one."""
    from zotero_capture.config import _state_dir

    monkeypatch.setenv("HOME", str(tmp_path / "process"))
    assert _state_dir({"HOME": "/m", "ZOTERO_CAPTURE_STATE_DIR": "~"}) == Path("/m")
    assert _state_dir({"HOME": "/m", "XDG_STATE_HOME": "~"}) == Path("/m/zotero-provenance")
    assert _state_dir({"HOME": "", "ZOTERO_CAPTURE_STATE_DIR": "~/x"}) == Path("/x")
    assert _state_dir({"HOME": ""}) == Path("/.local/state/zotero-provenance")
    assert (
        _state_dir({"HOME": "/m", "ZOTERO_CAPTURE_STATE_DIR": "~root/x"})
        == Path("~root/x").expanduser()
    )
    assert _state_dir({"ZOTERO_CAPTURE_STATE_DIR": "~/x"}) == tmp_path / "process" / "x"


def test_a_relative_xdg_state_home_falls_back_but_an_absolute_one_wins():
    from zotero_capture.config import _state_dir

    for rel in ["state", "./state", "rel/state", "."]:
        assert _state_dir({"HOME": "/m", "XDG_STATE_HOME": rel}) == Path(
            "/m/.local/state/zotero-provenance"
        ), rel
    assert _state_dir({"HOME": "/m", "XDG_STATE_HOME": "/abs"}) == Path("/abs/zotero-provenance")
    # A tilde makes it absolute once expanded, so it is honoured.
    assert _state_dir({"HOME": "/m", "XDG_STATE_HOME": "~/st"}) == Path("/m/st/zotero-provenance")


def test_missing_message_names_the_default_when_secrets_file_is_empty():
    """The hooks read ${ZOTERO_SECRETS_FILE:-default}: empty means the default."""
    from zotero_capture.config import DEFAULT_SECRETS_FILE

    env = {"HOME": "/h", "ZOTERO_SECRETS_FILE": ""}
    with pytest.raises(ConfigError) as exc:
        load_config(env)
    assert f"in {DEFAULT_SECRETS_FILE} (run" in str(exc.value)
    with pytest.raises(ConfigError) as custom:
        load_config({**env, "ZOTERO_SECRETS_FILE": "/elsewhere.env"})
    assert "in /elsewhere.env (run" in str(custom.value)
    assert DEFAULT_SECRETS_FILE not in str(custom.value)


@pytest.mark.parametrize("name", REQUIRED_VARS)
@pytest.mark.parametrize("bad", ["v\r", "v\n", " v", "v v", "v\t", "\x00v", "v\x7f", "v\u2028"])
def test_whitespace_or_control_in_a_required_value_is_a_config_error(name, bad):
    secret = "s3cr3t-" + bad
    with pytest.raises(ConfigError) as exc:
        load_config({**FULL_ENV, "ZOTERO_SECRETS_FILE": "/f.env", name: secret})
    assert str(exc.value) == (
        f"{name} contains whitespace or a control character."
        "\nIf it comes from /f.env, re-save that file with Unix (LF) line endings:"
        " CRLF leaves a carriage return at the end of every value."
    )
    assert "s3cr3t" not in str(exc.value)  # one of these is the API key
    # Positive control: the same value without the bad character loads.
    assert load_config({**FULL_ENV, name: "s3cr3t-v"}).library_id in ("12345", "s3cr3t-v")


def test_a_missing_variable_is_reported_before_a_malformed_one():
    env = {**FULL_ENV, "ZOTERO_API_KEY": "k\r"}
    del env["ZOTERO_LIBRARY_ID"]
    with pytest.raises(ConfigError) as exc:
        load_config(env)
    assert str(exc.value).startswith("missing required environment variable(s): ZOTERO_LIBRARY_ID")

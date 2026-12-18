"""Resolving which plugin root the manager actually pins.

The first implementation asked for any key starting `zotero-provenance@` and took
the first hit. A registry that legitimately holds the same plugin from two
marketplaces, or at two scopes, then resolves to whichever happened to be
serialised first — and the trampoline `exec`s it. That is not an attack; user,
project and local scopes and marketplace-qualified names are ordinary.

So identity is exact and derived from the caller's OWN path: a root at
`.../cache/<marketplace>/<plugin>/<version>` may only ever resolve
`<plugin>@<marketplace>`, and only to a target inside that same subtree.
Ambiguity refuses instead of guessing, because guessing is what put the wrong
path on an `exec` line.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import PLUGIN_ROOT
from zotero_capture.registry import resolve_pinned

PLUGIN = "zotero-provenance"
MARKET = "zotero-provenance"


def _cache(home: Path) -> Path:
    return home / ".claude" / "plugins" / "cache"


def _root(home: Path, version: str, *, market: str = MARKET, plugin: str = PLUGIN) -> Path:
    path = _cache(home) / market / plugin / version
    (path / "hooks").mkdir(parents=True, exist_ok=True)
    return path


def _registry(home: Path, entries: dict) -> Path:
    path = home / ".claude" / "plugins" / "installed_plugins.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 2, "plugins": entries}))
    return path


def test_a_different_marketplace_is_not_followed(tmp_path: Path) -> None:
    """The audit's reproduction: another marketplace serialised first won."""
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    correct = _root(home, "0.15.0")
    other = _root(home, "1.0.0", market="other-marketplace")
    reg = _registry(
        home,
        {
            f"{PLUGIN}@other-marketplace": [{"scope": "project", "installPath": str(other)}],
            f"{PLUGIN}@{MARKET}": [{"scope": "user", "installPath": str(correct)}],
        },
    )

    resolved, _ = resolve_pinned(own_root=mine, registry_path=reg)

    assert resolved == correct.resolve()


def test_two_scopes_disagreeing_refuses_rather_than_picks(tmp_path: Path) -> None:
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    a, b = _root(home, "0.15.0"), _root(home, "0.14.1")
    reg = _registry(
        home,
        {
            f"{PLUGIN}@{MARKET}": [
                {"scope": "user", "installPath": str(a)},
                {"scope": "project", "installPath": str(b)},
            ]
        },
    )

    resolved, _ = resolve_pinned(own_root=mine, registry_path=reg)

    assert resolved is None


def test_two_scopes_agreeing_is_not_ambiguous(tmp_path: Path) -> None:
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    same = _root(home, "0.15.0")
    reg = _registry(
        home,
        {
            f"{PLUGIN}@{MARKET}": [
                {"scope": "user", "installPath": str(same)},
                {"scope": "project", "installPath": str(same) + "/"},
            ]
        },
    )

    resolved, _ = resolve_pinned(own_root=mine, registry_path=reg)

    assert resolved == same.resolve()


def test_a_trailing_slash_is_the_same_root(tmp_path: Path) -> None:
    """Otherwise a root forwards to itself forever and every capture is lost."""
    home = tmp_path / "home"
    mine = _root(home, "0.15.0")
    reg = _registry(
        home,
        {f"{PLUGIN}@{MARKET}": [{"scope": "user", "installPath": str(mine) + "/"}]},
    )

    resolved, _ = resolve_pinned(own_root=mine, registry_path=reg)

    assert resolved == mine.resolve()


def test_a_target_outside_the_cache_subtree_is_refused(tmp_path: Path) -> None:
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    outside = tmp_path / "elsewhere"
    (outside / "hooks").mkdir(parents=True)
    reg = _registry(home, {f"{PLUGIN}@{MARKET}": [{"scope": "user", "installPath": str(outside)}]})

    resolved, _ = resolve_pinned(own_root=mine, registry_path=reg)

    assert resolved is None


def test_a_missing_entry_resolves_to_nothing(tmp_path: Path) -> None:
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    reg = _registry(home, {"something-else@elsewhere": [{"installPath": "/x"}]})

    resolved, _ = resolve_pinned(own_root=mine, registry_path=reg)

    assert resolved is None


def test_an_unreadable_registry_resolves_to_nothing(tmp_path: Path) -> None:
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")

    resolved, when = resolve_pinned(own_root=mine, registry_path=home / "absent.json")

    assert resolved is None and when is None


def test_the_install_timestamp_comes_back_with_the_path(tmp_path: Path) -> None:
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    target = _root(home, "0.15.0")
    reg = _registry(
        home,
        {
            f"{PLUGIN}@{MARKET}": [
                {
                    "scope": "user",
                    "installPath": str(target),
                    "lastUpdated": "2026-08-25T09:40:01.181Z",
                }
            ]
        },
    )

    resolved, when = resolve_pinned(own_root=mine, registry_path=reg)

    assert resolved == target.resolve()
    assert when is not None and when.year == 2026 and when.tzinfo is not None


def test_a_checkout_outside_the_cache_still_resolves_a_single_entry(
    tmp_path: Path,
) -> None:
    """Health runs from a checkout too; one unambiguous entry is still usable."""
    home = tmp_path / "home"
    target = _root(home, "0.15.0")
    reg = _registry(home, {f"{PLUGIN}@{MARKET}": [{"scope": "user", "installPath": str(target)}]})

    resolved, _ = resolve_pinned(own_root=tmp_path / "checkout", registry_path=reg)

    assert resolved == target.resolve()


def test_a_checkout_refuses_when_marketplaces_disagree(tmp_path: Path) -> None:
    """With no own-path to disambiguate, two candidates must not be guessed between."""
    home = tmp_path / "home"
    a = _root(home, "0.15.0")
    b = _root(home, "1.0.0", market="other-marketplace")
    reg = _registry(
        home,
        {
            f"{PLUGIN}@{MARKET}": [{"scope": "user", "installPath": str(a)}],
            f"{PLUGIN}@other-marketplace": [{"scope": "user", "installPath": str(b)}],
        },
    )

    resolved, _ = resolve_pinned(own_root=tmp_path / "checkout", registry_path=reg)

    assert resolved is None


def test_a_malformed_plugins_value_does_not_crash(tmp_path: Path) -> None:
    """`{"plugins": [1]}` is valid JSON. It used to raise AttributeError, which
    the health checker caught and printed to a stderr the hook discards —
    silence indistinguishable from health."""
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    reg = home / ".claude" / "plugins" / "installed_plugins.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({"plugins": [1]}))

    assert resolve_pinned(own_root=mine, registry_path=reg) == (None, None)


def test_entries_that_are_not_a_list_are_ignored(tmp_path: Path) -> None:
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    reg = home / ".claude" / "plugins" / "installed_plugins.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({"plugins": {f"{PLUGIN}@{MARKET}": "not-a-list"}}))

    assert resolve_pinned(own_root=mine, registry_path=reg) == (None, None)


def test_a_malformed_entry_refuses_like_the_shell_does(tmp_path: Path) -> None:
    """The shell trampolines refuse `{}`; Python accepted the valid sibling.

    Not an exec path — managed hooks go through the shell — but two resolvers
    claiming one policy and disagreeing is how the first-prefix-match bug
    survived as long as it did.
    """
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    good = _root(home, "1.0.0")
    reg = _registry(
        home,
        {f"{PLUGIN}@{MARKET}": [{"scope": "user", "installPath": str(good)}, {}]},
    )

    assert resolve_pinned(own_root=mine, registry_path=reg) == (None, None)


def test_a_non_string_install_path_refuses(tmp_path: Path) -> None:
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    good = _root(home, "1.0.0")
    reg = _registry(
        home,
        {
            f"{PLUGIN}@{MARKET}": [
                {"scope": "user", "installPath": str(good)},
                {"scope": "project", "installPath": 7},
            ]
        },
    )

    assert resolve_pinned(own_root=mine, registry_path=reg) == (None, None)


# --- inputs the resolver must answer, not raise on --------------------------
#
# `resolve_pinned` documents (None, None) as its answer to anything it cannot
# use, and two of its three callers rely on that: the health checker calls it
# with no guard as the first thing `main` does, so a raise there is exit 3 and a
# traceback on every session start -- and `--ack` / `--list-incidents` cannot run
# at all, because they come after it. Each case below raised on 0.66.0.


def _cache_registry(home: Path, *install_paths: str) -> Path:
    return _registry(
        home,
        {f"{PLUGIN}@{MARKET}": [{"scope": "user", "installPath": p} for p in install_paths]},
    )


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param("/opt/zp\x00/1.0.0", id="nul"),
        pytest.param("/opt/zp\ud800/1.0.0", id="lone-surrogate"),
    ],
)
def test_an_install_path_the_os_cannot_name_is_skipped_not_raised(tmp_path: Path, bad: str) -> None:
    """A NUL or a lone surrogate is a valid JSON string and no valid path.

    `Path.resolve` raises ValueError (UnicodeEncodeError for the surrogate) on
    both, and only OSError was caught. Such an entry names nothing, so it is
    skipped like any other path that cannot be resolved -- the shell's `cd`
    fails on it and skips it too -- and only that entry is lost: the valid
    sibling still resolves.
    """
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    good = _root(home, "1.0.0")

    alone = resolve_pinned(own_root=mine, registry_path=_cache_registry(home, bad))
    assert alone == (None, None)

    # Positive control, both orders: the bad entry costs only itself.
    for order in ((str(good), bad), (bad, str(good))):
        resolved, _ = resolve_pinned(own_root=mine, registry_path=_cache_registry(home, *order))
        assert resolved == good.resolve(), order


def test_a_symlink_loop_install_path_does_not_raise(tmp_path: Path) -> None:
    """On 3.11 and 3.12 `Path.resolve` raises RuntimeError on a symlink loop.

    CI runs 3.11. From 3.13 a non-strict resolve returns the looping path
    instead, which is then a candidate like any other path that does not lead
    to a directory -- so the answer differs by version (see the PR's owner
    question on unresolvable entries), but on no version may it raise.
    """
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    loop = mine.parent / "loop"
    loop.symlink_to("loop")

    resolved, when = resolve_pinned(own_root=mine, registry_path=_cache_registry(home, str(loop)))

    assert when is None
    assert resolved in (None, loop.parent.resolve() / "loop")
    # Positive control: the same registry shape with a real root resolves.
    good = _root(home, "1.0.0")
    assert (
        resolve_pinned(own_root=mine, registry_path=_cache_registry(home, str(good)))[0]
        == good.resolve()
    )


def test_a_registry_nested_past_the_recursion_limit_is_unreadable(tmp_path: Path) -> None:
    """`json.loads` raises RecursionError, which is not a ValueError."""
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    good = _root(home, "1.0.0")
    reg = _cache_registry(home, str(good))
    assert resolve_pinned(own_root=mine, registry_path=reg)[0] == good.resolve()

    reg.write_text('{"plugins": ' + "[" * 100_000)

    assert resolve_pinned(own_root=mine, registry_path=reg) == (None, None)


def test_an_own_root_the_os_cannot_name_falls_back_like_an_unreadable_one(
    tmp_path: Path,
) -> None:
    """`_identity` caught only OSError from resolving the caller's own root.

    Its documented fallback for a root it cannot place is "not inside a plugin
    cache", which still resolves a single unambiguous entry.
    """
    home = tmp_path / "home"
    target = _root(home, "1.0.0")
    reg = _cache_registry(home, str(target))

    resolved, _ = resolve_pinned(own_root=Path("/opt/zp\x00/0.9.0"), registry_path=reg)

    assert resolved == target.resolve()


def test_the_plugin_directory_itself_is_not_inside_its_own_subtree(tmp_path: Path) -> None:
    """A pin to `.../cache/<market>/<plugin>` is not a version root.

    `Path.relative_to` accepts a path relative to itself, so the containment
    check passed for the subtree directory, while the shell trampoline's
    `"$ZP_SUBTREE"/*` pattern requires something BELOW it and refuses. Two
    resolvers claiming one policy and disagreeing is the class of bug this
    module was written to end.
    """
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    plugin_dir = mine.parent

    resolved, when = resolve_pinned(
        own_root=mine, registry_path=_cache_registry(home, str(plugin_dir))
    )
    assert (resolved, when) == (None, None)

    # Positive control: one level down is a version root and resolves.
    sibling = _root(home, "1.0.0")
    resolved, _ = resolve_pinned(own_root=mine, registry_path=_cache_registry(home, str(sibling)))
    assert resolved == sibling.resolve()


# --- real execution: the two other programs that read this registry ----------


def _env(home: Path, state: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("ZP_FORWARDED_FROM", None)
    env["HOME"] = str(home)
    env["ZOTERO_CAPTURE_STATE_DIR"] = str(state)
    env["ZOTERO_SECRETS_FILE"] = str(state / "no-such-secrets.env")
    return env


def test_the_health_checker_survives_a_registry_naming_an_impossible_path(
    tmp_path: Path,
) -> None:
    """The real checker, in a subprocess, reading the registry under $HOME.

    It resolves the pin before dispatching on any flag, so on 0.66.0 a NUL in
    one `installPath` made every invocation -- `--list-incidents` included --
    exit 3 with a traceback.
    """
    home, state = tmp_path / "home", tmp_path / "state"
    good = _root(home, "1.0.0")
    env = _env(home, state)
    checker = [sys.executable, str(PLUGIN_ROOT / "scripts" / "zotero_capture_health.py")]

    _cache_registry(home, str(good))
    ok = subprocess.run(
        [*checker, "--list-incidents"], env=env, capture_output=True, text=True, timeout=60
    )
    assert ok.returncode == 0, ok.stderr

    _cache_registry(home, "/opt/zp\x00/1.0.0")
    proc = subprocess.run(
        [*checker, "--list-incidents"], env=env, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    assert "Traceback" not in proc.stderr
    assert "no open integrity incidents" in proc.stdout


def _trampoline_outcome(tmp_path: Path, mine: Path, home: Path) -> str:
    """Run the REAL capture-stop.sh from `mine`; report whether it forwarded."""
    hooks = mine / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    for name in ("capture-stop.sh", "lib.sh"):
        shutil.copy(PLUGIN_ROOT / "hooks" / name, hooks / name)
    state = tmp_path / "state"
    proc = subprocess.run(
        ["bash", str(hooks / "capture-stop.sh")],
        input="{}",
        env=_env(home, state),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    log = (state / "capture.log").read_text() if (state / "capture.log").exists() else ""
    if (tmp_path / "forwarded").exists():
        return "forwarded"
    if '"forward-unresolved"' in log:
        return "refused"
    return f"neither: {log!r} {proc.stderr!r}"


def _marker(root: Path, tmp_path: Path) -> None:
    hook = root / "hooks" / "capture-stop.sh"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(f'#!/usr/bin/env bash\ncat >/dev/null\ntouch "{tmp_path / "forwarded"}"\n')


@pytest.mark.skipif(shutil.which("jq") is None, reason="the trampoline resolves with jq")
@pytest.mark.parametrize("pin", ["plugin-dir", "sibling-version"])
def test_python_and_the_shell_trampoline_agree_on_the_subtree_boundary(
    tmp_path: Path, pin: str
) -> None:
    """The shell is the resolver that `exec`s; this module must not be looser.

    "sibling-version" is the positive control: both follow a real version root.
    """
    home = tmp_path / "home"
    mine = _root(home, "0.9.0")
    target = mine.parent if pin == "plugin-dir" else _root(home, "1.0.0")
    _marker(target, tmp_path)
    reg = _cache_registry(home, str(target))

    shell = _trampoline_outcome(tmp_path, mine, home)
    resolved, _ = resolve_pinned(own_root=mine, registry_path=reg)

    expected = "refused" if pin == "plugin-dir" else "forwarded"
    assert shell == expected
    assert resolved == (None if pin == "plugin-dir" else target.resolve())

"""Invariants of `registry.resolve_pinned`, checked over tables, not examples.

hypothesis is not a dev dependency here, so the generated cases come from a
seeded `random.Random`: the same registries on every run, and a failure names
its seed and case. The invariants:

1. Total: any registry text and any caller root give a pair; a None root
   never carries a timestamp.
2. Order-free: permuting entries or keys never changes the answer. Answers
   depending on serialisation order is how the first-prefix-match bug shipped.
3. Spelling-free: one root written two ways is one candidate.
4. Contained: from a cache root, an answer is strictly inside that root's own
   `<marketplace>/<plugin>` directory.
5. Grounded: an answer is the resolved path of an entry under an accepted key.
6. Newest stamp: the timestamp is the latest timezone-aware one among the
   entries that name the answer.
7. Agrees with the shell trampoline, which is the resolver that `exec`s.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from conftest import PLUGIN_ROOT
from zotero_capture import registry
from zotero_capture.registry import PLUGIN_NAME, _identity, _parse_when, resolve_pinned

MARKET = "zotero-provenance"
KEY = f"{PLUGIN_NAME}@{MARKET}"


def _cache(home: Path) -> Path:
    return home / ".claude" / "plugins" / "cache"


def _root(home: Path, version: str, *, market: str = MARKET, plugin: str = PLUGIN_NAME) -> Path:
    path = _cache(home) / market / plugin / version
    (path / "hooks").mkdir(parents=True, exist_ok=True)
    return path


def _write(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


# --- 1. totality over shapes ----------------------------------------------

MALFORMED = [
    "",
    "not json",
    "null",
    "[]",
    "7",
    '"plugins"',
    "{}",
    '{"plugins": null}',
    '{"plugins": []}',
    '{"plugins": "x"}',
    '{"plugins": {"zotero-provenance@zotero-provenance": null}}',
    '{"plugins": {"zotero-provenance@zotero-provenance": {}}}',
    '{"plugins": {"zotero-provenance@zotero-provenance": [null]}}',
    '{"plugins": {"zotero-provenance@zotero-provenance": [[]]}}',
    '{"plugins": {"zotero-provenance@zotero-provenance": [{"installPath": null}]}}',
    '{"plugins": {"zotero-provenance@zotero-provenance": [{"installPath": ""}]}}',
    '{"plugins": {"zotero-provenance@zotero-provenance": [{"installPath": ["/x"]}]}}',
    '{"plugins": {"zotero-provenance@zotero-provenance": [{"installPath": "\\u0000"}]}}',
    '{"plugins": {"zotero-provenance@zotero-provenance": [{"installPath": "\\udfff"}]}}',
    '{"plugins": {"zotero-provenance@zotero-provenance": [{"installPath": "/x", '
    '"lastUpdated": 5, "installedAt": {}}]}}',
    '{"plugins": {"zotero-provenance@zotero-provenance": [{"installPath": "/x", '
    '"lastUpdated": "9999-99-99"}]}}',
    '{"plugins": {"zotero-provenance": [{"installPath": "/x"}]}}',
    '{"plugins": {"@": [{"installPath": "/x"}]}}',
    '{"plugins": {"zotero-provenance@": [{"installPath": "/x"}]}}',
    '{"plugins": {"zotero-provenance@zotero-provenance": [{"installPath": "/'
    + "a" * 5000
    + '"}]}}',
    "[" * 50_000,
    '{"plugins": ' + '{"a": ' * 50_000,
    "﻿{}",
    '{"plugins": {"zotero-provenance@zotero-provenance": [{"installPath": "/x", '
    '"lastUpdated": NaN}]}}',
]


@pytest.mark.parametrize("text", MALFORMED, ids=range(len(MALFORMED)))
@pytest.mark.parametrize("where", ["cache", "checkout", "none"])
def test_resolve_pinned_is_total(tmp_path: Path, text: str, where: str) -> None:
    home = tmp_path / "home"
    own = {
        "cache": _root(home, "0.9.0"),
        "checkout": tmp_path / "checkout",
        "none": None,
    }[where]
    reg = _write(tmp_path / "reg.json", text)

    resolved, when = resolve_pinned(own_root=own, registry_path=reg)

    assert resolved is None or isinstance(resolved, Path)
    assert when is None or (isinstance(when, datetime) and when.tzinfo is not None)
    if resolved is None:
        assert when is None


def test_totality_has_a_positive_control(tmp_path: Path) -> None:
    """The table above would pass on a resolver that always says None."""
    home = tmp_path / "home"
    mine, target = _root(home, "0.9.0"), _root(home, "1.0.0")
    reg = _write(tmp_path / "reg.json", {"plugins": {KEY: [{"installPath": str(target)}]}})
    for own in (mine, tmp_path / "checkout", None):
        assert resolve_pinned(own_root=own, registry_path=reg)[0] == target.resolve()


# --- 2-6. a seeded generator ------------------------------------------------

SEEDS = range(40)


def _world(home: Path) -> dict[str, Path]:
    """Every directory a generated entry may name."""
    return {
        "v1": _root(home, "1.0.0"),
        "v2": _root(home, "2.0.0"),
        "mine": _root(home, "0.9.0"),
        "other-market": _root(home, "1.0.0", market="other"),
        "other-plugin": _root(home, "1.0.0", plugin="other-plugin"),
        "plugin-dir": _cache(home) / MARKET / PLUGIN_NAME,
        "outside": home / "elsewhere",
        "missing": _cache(home) / MARKET / PLUGIN_NAME / "9.9.9",
    }


STAMPS = [
    None,
    "2026-08-25T09:40:01.181Z",
    "2026-09-01T00:00:00+02:00",
    "2026-07-01T12:00:00",  # naive: ignored
    "not a date",
]


def _spell(path: Path, rng: random.Random) -> str:
    """One of several spellings of the same directory."""
    return rng.choice(
        [str(path), str(path) + "/", f"{path.parent}/./{path.name}", f"{path}/../{path.name}"]
    )


def _generate(rng: random.Random, world: dict[str, Path]) -> dict:
    # Two `@`s: its plugin part is "zotero-provenance@a", so it is never ours.
    keys = [
        KEY,
        f"{PLUGIN_NAME}@other",
        f"{PLUGIN_NAME}@a@b",
        "other-plugin@zotero-provenance",
        "unrelated@x",
    ]
    plugins: dict = {}
    for key in rng.sample(keys, rng.randint(0, len(keys))):
        entries = []
        for _ in range(rng.randint(0, 3)):
            entry: dict = {"scope": rng.choice(["user", "project", "local"])}
            entry["installPath"] = _spell(world[rng.choice(sorted(world))], rng)
            for field in ("lastUpdated", "installedAt"):
                stamp = rng.choice(STAMPS)
                if stamp is not None:
                    entry[field] = stamp
            entries.append(entry)
        plugins[key] = entries
    return {"version": 2, "plugins": plugins}


def _permutations(data: dict, rng: random.Random, n: int = 6):
    """`data` with key order and entry order shuffled, n times."""
    for _ in range(n):
        keys = list(data["plugins"])
        rng.shuffle(keys)
        plugins = {}
        for key in keys:
            entries = list(data["plugins"][key])
            rng.shuffle(entries)
            plugins[key] = entries
        yield {"version": 2, "plugins": plugins}


def _accepted_keys(own: Path | None) -> set[str] | None:
    plugin, market, _ = _identity(own)
    return {f"{plugin}@{market}"} if market else None


def _accepts(key: str, keys: set[str] | None) -> bool:
    """The key rule, written out independently: exact from a cache root, and
    `<plugin>@<marketplace>` with the plugin part exactly ours from a checkout."""
    if keys is not None:
        return key in keys
    plugin, at, _ = key.rpartition("@")
    return bool(at) and plugin == PLUGIN_NAME


def _expected_stamp(data: dict, resolved: Path, keys: set[str] | None) -> datetime | None:
    stamps = []
    for key, entries in data["plugins"].items():
        if not _accepts(key, keys):
            continue
        for entry in entries:
            if Path(entry["installPath"]).resolve() == resolved:
                when = _parse_when(entry)
                if when is not None:
                    stamps.append(when)
    return max(stamps) if stamps else None


@pytest.mark.parametrize("seed", SEEDS)
def test_generated_registries_hold_every_invariant(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    home = tmp_path / "home"
    world = _world(home)
    subtree = (_cache(home) / MARKET / PLUGIN_NAME).resolve()
    reg = tmp_path / "reg.json"

    for case in range(8):
        data = _generate(rng, world)
        for own in (world["mine"], tmp_path / "checkout"):
            _write(reg, data)
            answer = resolve_pinned(own_root=own, registry_path=reg)
            label = f"seed={seed} case={case} own={own.name} data={data}"

            # 2. order-free
            for shuffled in _permutations(data, rng):
                _write(reg, shuffled)
                assert resolve_pinned(own_root=own, registry_path=reg) == answer, label

            resolved, when = answer
            if resolved is None:
                assert when is None, label
                continue
            keys = _accepted_keys(own)
            # 4. contained, strictly
            if own == world["mine"]:
                assert subtree in resolved.parents, label
            # 5. grounded
            named = {
                Path(e["installPath"]).resolve()
                for k, es in data["plugins"].items()
                if _accepts(k, keys)
                for e in es
            }
            assert resolved in named, label
            # 6. newest stamp
            assert when == _expected_stamp(data, resolved, keys), label


def test_the_generator_reaches_both_answers() -> None:
    """Positive control: a generator that only ever produced refusals would
    make every invariant above hold vacuously."""
    import tempfile

    outcomes = set()
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        world = _world(home)
        reg = Path(tmp) / "reg.json"
        for seed in SEEDS:
            rng = random.Random(seed)
            for _ in range(8):
                _write(reg, _generate(rng, world))
                resolved, when = resolve_pinned(own_root=world["mine"], registry_path=reg)
                outcomes.add(("resolved" if resolved else "none", when is not None))
    assert ("resolved", True) in outcomes
    assert ("resolved", False) in outcomes
    assert ("none", False) in outcomes


# --- 3. spelling ------------------------------------------------------------


@pytest.mark.parametrize(
    "spelling",
    ["{p}", "{p}/", "{p}//", "{p}/.", "{parent}/./{name}", "{p}/../{name}", "{parent}//{name}"],
)
def test_every_spelling_of_one_root_is_one_candidate(tmp_path: Path, spelling: str) -> None:
    home = tmp_path / "home"
    mine, target = _root(home, "0.9.0"), _root(home, "1.0.0")
    other = spelling.format(p=target, parent=target.parent, name=target.name)
    reg = _write(
        tmp_path / "reg.json",
        {"plugins": {KEY: [{"installPath": str(target)}, {"installPath": other}]}},
    )

    assert resolve_pinned(own_root=mine, registry_path=reg)[0] == target.resolve()


def test_a_symlinked_spelling_is_the_same_root(tmp_path: Path) -> None:
    """A real symlink, not a lexical one: resolve, not normpath, decides."""
    home = tmp_path / "home"
    mine, target = _root(home, "0.9.0"), _root(home, "1.0.0")
    alias = tmp_path / "alias"
    alias.symlink_to(target)
    reg = _write(
        tmp_path / "reg.json",
        {"plugins": {KEY: [{"installPath": str(target)}, {"installPath": str(alias)}]}},
    )
    assert resolve_pinned(own_root=mine, registry_path=reg)[0] == target.resolve()

    # Negative: a symlink to a DIFFERENT version is a second candidate.
    alias.unlink()
    alias.symlink_to(_root(home, "2.0.0"))
    assert resolve_pinned(own_root=mine, registry_path=reg) == (None, None)


# --- which keys a checkout accepts ------------------------------------------


@pytest.mark.parametrize(
    ("key", "accepted"),
    [
        (KEY, True),
        (f"{PLUGIN_NAME}@other", True),
        (f"{PLUGIN_NAME}@a@b", False),  # the plugin part is "zotero-provenance@a"
        (PLUGIN_NAME, False),  # unqualified: not a marketplace identity at all
        (f"{PLUGIN_NAME}-fork@{MARKET}", False),
        (f"x{PLUGIN_NAME}@{MARKET}", False),
        (f"{PLUGIN_NAME.upper()}@{MARKET}", False),
        (f"@{MARKET}", False),
    ],
)
def test_keys_a_checkout_accepts(tmp_path: Path, key: str, accepted: bool) -> None:
    """With no cache path to narrow by, only `<plugin>@<anything>` qualifies."""
    target = _root(tmp_path / "home", "1.0.0")
    reg = _write(tmp_path / "reg.json", {"plugins": {key: [{"installPath": str(target)}]}})

    resolved, _ = resolve_pinned(own_root=tmp_path / "checkout", registry_path=reg)

    assert resolved == (target.resolve() if accepted else None)


# --- _identity: where the caller lives --------------------------------------


@pytest.mark.parametrize(
    ("own", "expected"),
    [
        # The shortest possible cache root: `.claude` straight under `/`. The
        # loop's upper bound is exact here; one less and this is missed.
        (
            "/.claude/plugins/cache/m/p/v",
            ("p", "m", "/.claude/plugins/cache/m/p"),
        ),
        ("/h/.claude/plugins/cache/m/p/v", ("p", "m", "/h/.claude/plugins/cache/m/p")),
        # Deeper than a root: the cache prefix still decides.
        ("/h/.claude/plugins/cache/m/p/v/x/y", ("p", "m", "/h/.claude/plugins/cache/m/p")),
        # Too shallow to be a version root.
        ("/h/.claude/plugins/cache/m/p", (PLUGIN_NAME, None, None)),
        ("/h/.claude/plugins/cache/m", (PLUGIN_NAME, None, None)),
        ("/h/.claude/plugins/cache", (PLUGIN_NAME, None, None)),
        # Near misses on the cache prefix.
        ("/h/.claude/plugin/cache/m/p/v", (PLUGIN_NAME, None, None)),
        ("/h/claude/plugins/cache/m/p/v", (PLUGIN_NAME, None, None)),
        ("/h/.claude/plugins/caches/m/p/v", (PLUGIN_NAME, None, None)),
        ("/", (PLUGIN_NAME, None, None)),
        # Unicode is a name like any other.
        ("/h/.claude/plugins/cache/mé/plüg/1", ("plüg", "mé", "/h/.claude/plugins/cache/mé/plüg")),
    ],
)
def test_identity_table(own: str, expected: tuple) -> None:
    plugin, market, subtree = _identity(Path(own))
    assert (plugin, market, str(subtree) if subtree else None) == expected


def test_identity_of_no_root_and_of_an_unresolvable_one() -> None:
    assert _identity(None) == (PLUGIN_NAME, None, None)
    assert _identity(Path("/h/.claude/plugins/cache/m/p/\x00")) == (PLUGIN_NAME, None, None)
    # Positive control: the same path without the NUL is a cache root.
    assert _identity(Path("/h/.claude/plugins/cache/m/p/v"))[1] == "m"


# --- _parse_when --------------------------------------------------------------

UTC = timezone.utc


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"lastUpdated": "2026-08-25T09:40:01Z"}, datetime(2026, 8, 25, 9, 40, 1, tzinfo=UTC)),
        ({"installedAt": "2026-08-25T09:40:01Z"}, datetime(2026, 8, 25, 9, 40, 1, tzinfo=UTC)),
        # lastUpdated wins over installedAt when both are present.
        (
            {"lastUpdated": "2026-09-01T00:00:00Z", "installedAt": "2026-08-01T00:00:00Z"},
            datetime(2026, 9, 1, tzinfo=UTC),
        ),
        # An empty lastUpdated falls through to installedAt.
        (
            {"lastUpdated": "", "installedAt": "2026-08-01T00:00:00Z"},
            datetime(2026, 8, 1, tzinfo=UTC),
        ),
        ({"lastUpdated": "2026-08-25T09:40:01+02:00"}, datetime(2026, 8, 25, 7, 40, 1, tzinfo=UTC)),
        ({"lastUpdated": "2026-08-25T09:40:01"}, None),  # naive
        ({"lastUpdated": "yesterday"}, None),
        ({"lastUpdated": 1756115201}, None),
        ({"lastUpdated": None}, None),
        ({}, None),
    ],
)
def test_parse_when_table(entry: dict, expected: datetime | None) -> None:
    assert _parse_when(entry) == expected


def test_the_newest_of_several_stamps_wins_regardless_of_offset(tmp_path: Path) -> None:
    """09:00+02:00 is EARLIER than 08:00Z; comparing strings gets this wrong."""
    home = tmp_path / "home"
    mine, target = _root(home, "0.9.0"), _root(home, "1.0.0")
    reg = _write(
        tmp_path / "reg.json",
        {
            "plugins": {
                KEY: [
                    {"installPath": str(target), "lastUpdated": "2026-09-01T09:00:00+02:00"},
                    {"installPath": str(target), "lastUpdated": "2026-09-01T08:00:00Z"},
                    {"installPath": str(target), "lastUpdated": "2026-09-02T00:00:00"},
                ]
            }
        },
    )
    assert resolve_pinned(own_root=mine, registry_path=reg)[1] == datetime(
        2026, 9, 1, 8, tzinfo=UTC
    )


def test_the_default_registry_path_is_read_at_call_time(tmp_path: Path, monkeypatch) -> None:
    """A default argument would bind at import and read the real registry."""
    home = tmp_path / "home"
    mine, target = _root(home, "0.9.0"), _root(home, "1.0.0")
    reg = _write(tmp_path / "reg.json", {"plugins": {KEY: [{"installPath": str(target)}]}})
    monkeypatch.setattr(registry, "REGISTRY_PATH", reg)

    assert resolve_pinned(own_root=mine)[0] == target.resolve()


# --- 7. the shell trampoline agrees on every row ----------------------------

PARITY = [
    # (name, entries under KEY or a raw `plugins` value, expected Python answer)
    ("one sibling", lambda w: {KEY: [w["v1"]]}, "v1"),
    ("two spellings", lambda w: {KEY: [w["v1"], f"{w['v1']}/"]}, "v1"),
    ("two versions", lambda w: {KEY: [w["v1"], w["v2"]]}, None),
    ("other marketplace only", lambda w: {f"{PLUGIN_NAME}@other": [w["other-market"]]}, None),
    ("plugin directory", lambda w: {KEY: [w["plugin-dir"]]}, None),
    ("outside the cache", lambda w: {KEY: [w["outside"]]}, None),
    ("malformed sibling", lambda w: {KEY: [w["v1"], {}]}, None),
    ("non-string sibling", lambda w: {KEY: [w["v1"], {"installPath": 7}]}, None),
    ("non-object sibling", lambda w: {KEY: [w["v1"], None]}, None),
    ("non-object sibling first", lambda w: {KEY: [7, w["v1"]]}, None),
    ("not a list", lambda w: {KEY: str(w["v1"])}, None),
    ("NUL sibling", lambda w: {KEY: [w["v1"], "/opt/zp\x00/1"]}, "v1"),
]


def _entries(value):
    if not isinstance(value, list):
        return value
    return [{"installPath": str(v)} if isinstance(v, (str, Path)) else v for v in value]


@pytest.mark.skipif(shutil.which("jq") is None, reason="the trampoline resolves with jq")
@pytest.mark.parametrize(("name", "build", "expected"), PARITY, ids=[p[0] for p in PARITY])
def test_python_agrees_with_the_shell_trampoline(
    tmp_path: Path, name: str, build, expected: str | None
) -> None:
    home = tmp_path / "home"
    world = _world(home)
    marker = tmp_path / "forwarded"
    for key in ("v1", "v2", "other-market", "plugin-dir", "outside"):
        hook = world[key] / "hooks" / "capture-stop.sh"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(f'#!/usr/bin/env bash\ncat >/dev/null\necho {key} > "{marker}"\n')
    mine = world["mine"]
    for script in ("capture-stop.sh", "lib.sh"):
        shutil.copy(PLUGIN_ROOT / "hooks" / script, mine / "hooks" / script)
    reg = _write(
        home / ".claude" / "plugins" / "installed_plugins.json",
        {"version": 2, "plugins": {k: _entries(v) for k, v in build(world).items()}},
    )

    env = os.environ.copy()
    env.pop("ZP_FORWARDED_FROM", None)
    env.update(
        HOME=str(home),
        ZOTERO_CAPTURE_STATE_DIR=str(tmp_path / "state"),
        ZOTERO_SECRETS_FILE=str(tmp_path / "no-secrets.env"),
    )
    proc = subprocess.run(
        ["bash", str(mine / "hooks" / "capture-stop.sh")],
        input="{}",
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    shell = marker.read_text().strip() if marker.exists() else None
    log = tmp_path / "state" / "capture.log"
    if shell is None:
        # Refused, not silently run locally: the refusal is logged.
        assert log.exists() and '"forward-unresolved"' in log.read_text(), proc.stderr

    resolved, _ = resolve_pinned(own_root=mine, registry_path=reg)
    python = next((k for k, p in world.items() if resolved == p.resolve()), None)
    if resolved is not None:
        assert python is not None, resolved

    assert (shell, python) == (expected, expected)


def test_the_parity_table_holds_both_outcomes() -> None:
    expected = [row[2] for row in PARITY]
    assert any(e is None for e in expected) and any(e is not None for e in expected)
    assert len({row[0] for row in PARITY}) == len(PARITY)

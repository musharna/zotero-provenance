"""Which plugin root the manager actually pins, resolved exactly.

The first version of this asked for any key starting `zotero-provenance@` and
took the first match. A registry that legitimately holds the same plugin from
two marketplaces, or at two scopes, then resolved to whichever happened to be
serialised first — and the trampoline `exec`s whatever comes back. Nothing
adversarial is required: user, project and local scopes are ordinary, and
marketplace-qualified names are the documented identity.

So identity here is exact and derived from the caller's OWN path. A root living
at `.../cache/<marketplace>/<plugin>/<version>` may only ever resolve the key
`<plugin>@<marketplace>`, and only to a target inside that same subtree. When the
caller is not under the cache at all — a development checkout running the health
check — a single unambiguous entry is still usable, but two candidates refuse
rather than guess.

Ambiguity always resolves to None. Guessing is precisely what put an unverified
path on an `exec` line.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

PLUGIN_NAME = "zotero-provenance"
_CACHE_PARTS = (".claude", "plugins", "cache")

# The one place this path is written. It was written in three (staleness, the
# capture record, the health check), which is the same "one fact, several
# holders" shape as the clone-vs-registry split that 0.49.0 removes -- one
# level down and not yet drifted. Held here because this module is what reads
# it; the shell trampolines necessarily keep their own copy, and that pair is
# deliberate and guarded.
REGISTRY_PATH = Path.home() / ".claude" / "plugins" / "installed_plugins.json"

# Everything `Path.resolve` raises on a path it cannot canonicalise. OSError
# alone was caught, so these escaped a function documented to answer None:
# RuntimeError is a symlink loop on 3.11 and 3.12 (3.13 returns the looping
# path instead), ValueError is a NUL byte, and UnicodeEncodeError -- a
# ValueError -- is a lone surrogate, which a JSON `\ud800` escape decodes to.
_UNRESOLVABLE = (OSError, RuntimeError, ValueError)


def _canonical(path: Path) -> Path | None:
    """`path` resolved, or None when no filesystem path can be derived from it."""
    try:
        return path.resolve()
    except _UNRESOLVABLE:
        return None


def _install_root(raw: str) -> Path | None:
    """The directory an `installPath` names, resolved, or None.

    The registry is UTF-8 text written by Node, whose paths are the UTF-8 bytes
    of their strings; the shell trampoline `cd`s to exactly the bytes `jq -r`
    prints. `Path(raw)` would instead encode with the locale's filesystem codec:
    under LANG=C a non-ASCII path cannot be encoded at all, and under Latin-1 it
    names different bytes. `os.fsdecode` of the UTF-8 bytes is the name
    `os.listdir` gives that directory under any locale, and `raw` itself under
    a UTF-8 one.
    """
    try:
        return _canonical(Path(os.fsdecode(raw.encode("utf-8"))))
    except _UNRESOLVABLE:
        # A lone surrogate (a JSON `\ud800` escape) has no UTF-8 bytes.
        return None


def _identity(own_root: Path | None) -> tuple[str, str | None, Path | None]:
    """(plugin, marketplace, subtree) implied by where the caller lives.

    marketplace is None when the caller is not inside a plugin cache, which is
    the normal case for a checkout and means "cannot narrow by marketplace".
    """
    if own_root is None:
        return PLUGIN_NAME, None, None
    resolved = _canonical(own_root)
    if resolved is None:
        return PLUGIN_NAME, None, None
    parts = resolved.parts
    for i in range(len(parts) - len(_CACHE_PARTS) - 2):
        if parts[i : i + len(_CACHE_PARTS)] == _CACHE_PARTS:
            rest = parts[i + len(_CACHE_PARTS) :]
            if len(rest) >= 3:
                marketplace, plugin = rest[0], rest[1]
                subtree = Path(*parts[: i + len(_CACHE_PARTS)]) / marketplace / plugin
                return plugin, marketplace, subtree
    return PLUGIN_NAME, None, None


def _parse_when(entry: dict) -> datetime | None:
    raw = entry.get("lastUpdated") or entry.get("installedAt")
    if not isinstance(raw, str):
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def resolve_pinned(
    *, own_root: Path | None, registry_path: Path | None = None
) -> tuple[Path | None, datetime | None]:
    """The canonical pinned root and when it was pinned, or (None, None).

    None means "do not guess", never "nothing is installed" — callers must treat
    it as unknown rather than as a mismatch.
    """
    # Resolved here, not as a default argument: a default is bound at def time,
    # so monkeypatching REGISTRY_PATH would silently fail to take effect and a
    # test would quietly read the developer's real registry.
    if registry_path is None:
        registry_path = REGISTRY_PATH
    try:
        # JSON on disk is UTF-8 (RFC 8259) and Claude Code writes it unescaped,
        # so the locale codec would turn a non-ASCII installPath into a decode
        # error under LANG=C. Invalid UTF-8 is still a ValueError below. The
        # paths in it reach the filesystem through `_install_root`.
        data = json.loads(Path(registry_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        # RecursionError is not a ValueError: `json.loads` raises it on nesting
        # deeper than the interpreter's limit, which is still valid JSON.
        return None, None
    if not isinstance(data, dict):
        return None, None

    plugin, marketplace, subtree = _identity(own_root)
    wanted = f"{plugin}@{marketplace}" if marketplace else None

    # `{"plugins": [1]}` is valid JSON. Calling .items() on it raised, the health
    # checker caught the traceback and wrote it to a stderr the hook discards —
    # a crashed monitor that looked exactly like a healthy one.
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        return None, None

    candidates: list[tuple[Path, datetime | None]] = []
    for key, entries in plugins.items():
        if not isinstance(key, str) or not isinstance(entries, list):
            continue
        if wanted is not None:
            if key != wanted:
                continue
        elif key.rsplit("@", 1)[0] != plugin or "@" not in key:
            continue
        for entry in entries:
            # Every entry must be well-formed. Skipping malformed ones let this
            # resolver accept a registry the shell trampolines refuse — two
            # implementations claiming one policy and quietly disagreeing, which
            # is how the original first-prefix-match bug survived so long.
            if not isinstance(entry, dict):
                return None, None
            raw = entry.get("installPath")
            if not isinstance(raw, str) or not raw:
                return None, None
            # A path that cannot be resolved names no root. Skipping it costs
            # only this entry, and matches the shell, whose `cd` fails on it.
            path = _install_root(raw)
            if path is None:
                continue
            candidates.append((path, _parse_when(entry)))

    distinct = {path for path, _ in candidates}
    if len(distinct) != 1:
        return None, None

    resolved = distinct.pop()
    # A root may only ever forward inside its own marketplace/plugin subtree,
    # and strictly below it: `relative_to` accepts the subtree itself, which is
    # the plugin directory and not a version root, and the shell trampoline's
    # `"$ZP_SUBTREE"/*` refuses it.
    if subtree is not None:
        if subtree not in resolved.parents:
            return None, None
    # The NEWEST timestamp among entries naming this root, not whichever was
    # serialised first — two entries agreeing on the path but differing in
    # lastUpdated used to return an arbitrary one, which moved health's scope
    # depending on key order.
    stamps = [w for path, w in candidates if path == resolved and w is not None]
    return resolved, (max(stamps) if stamps else None)

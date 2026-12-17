"""Audit: hidden shared state between calls and between tests.

Covers the process-global and per-call state the package keeps: the per-process
schema cache in `sqlite_cache`, the registry path bound at import, the
`ZOTERO_API_BASE` read, the injectable `env` mappings in `config` and
`project_slug`, the per-call title memo in `ZoteroClient.add_tags`, the
module-level linkify and markdown singletons, and what `cli.main()` leaves
installed in the calling process.

Every Zotero call goes to an `httpx.MockTransport` or a `MagicMock`; nothing
here reaches the network or a real library. Each strict xfail reproduces a
defect in the current code and names the exception or assertion it fails on,
so it cannot pass "for some other reason".
"""

from __future__ import annotations

import json
import logging
import signal
import sqlite3
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from conftest import KnownDefect, known_defect

from zotero_capture import cli, registry, sqlite_cache, staleness
from zotero_capture import health_cli
from zotero_capture.capture import capture_message
from zotero_capture.config import ConfigError, _state_dir, load_config
from zotero_capture.logging_setup import HOOK_HANDLER_NAME, PACKAGE_LOGGER
from zotero_capture.project_slug import derive_slug
from zotero_capture.sqlite_cache import (
    init_db,
    insert_url,
    lookup_url,
    retry_queue_entries,
    set_fetch_outcome,
)
from zotero_capture.url_processing import _LINKIFY, bare_urls, extract_urls
from zotero_capture.zotero_client import (
    UNRESOLVED_TITLE_TAG,
    ZoteroClient,
    ZoteroError,
)

SEEN = date(2026, 5, 5)
URL = "https://fixturehost.org/a"


# --- sqlite_cache._SCHEMA_READY: a per-process cache keyed by path spelling ---


def _seed(db: Path) -> None:
    init_db(db)
    insert_url(db, URL, "KEYAAAAA", SEEN)


def _delete(db: Path, _monkeypatch, _tmp_path) -> Path:
    db.unlink()
    return db


def _replace_with_legacy(db: Path, _monkeypatch, _tmp_path) -> Path:
    # An older index restored over the live one at the same path: it predates
    # the `final_url` migration. `_connect` exists to bring exactly this up to
    # date before anyone reads it.
    with closing_raw(db) as raw:
        raw.execute("ALTER TABLE url_index DROP COLUMN final_url")
    return db


def _relative_after_chdir(db: Path, monkeypatch, tmp_path) -> Path:
    # The same spelling, `url_index.db`, now names a file in a different
    # directory that this process has never opened.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    return Path("url_index.db")


class closing_raw:
    def __init__(self, path: Path) -> None:
        self.conn = sqlite3.connect(path)

    def __enter__(self) -> sqlite3.Connection:
        return self.conn

    def __exit__(self, *exc: object) -> None:
        self.conn.commit()
        self.conn.close()


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "sqlite_cache._connect skips the schema for any path string it has seen "
        "in this process, so a deleted, replaced or cwd-relative index is read "
        "without its tables/columns"
    ),
)
@pytest.mark.parametrize(
    ("mutate", "surviving_key"),
    [(_delete, None), (_replace_with_legacy, "KEYAAAAA"), (_relative_after_chdir, None)],
    ids=["deleted", "replaced-by-legacy-index", "relative-path-after-chdir"],
)
def test_the_schema_is_ensured_for_the_file_not_for_the_spelling(
    tmp_path: Path, monkeypatch, mutate, surviving_key
) -> None:
    monkeypatch.chdir(tmp_path)
    db = Path("url_index.db")  # relative on purpose; the cache key is str(db)
    _seed(db)
    # Positive control: the seeded row reads back through the ordinary path.
    row = lookup_url(db, URL)
    assert row is not None and row["zotero_key"] == "KEYAAAAA"
    assert set_fetch_outcome(db, URL, outcome="ok", at="2026-05-05", final_url=URL) is True

    target = mutate(db, monkeypatch, tmp_path)

    # The docstring's promise: "there is no way to open this index and see a
    # stale one". A missing or legacy index must be brought up to date, so an
    # absent URL reads as None, a restored row keeps its key, and a write to an
    # absent row reports False -- not `no such table` / `no such column`.
    with known_defect(sqlite3.OperationalError):
        after = lookup_url(target, URL)
    assert (after and after["zotero_key"]) == surviving_key
    with known_defect(sqlite3.OperationalError):
        assert (
            set_fetch_outcome(target, "https://other.test/", outcome="ok", at="x", final_url="")
            is False
        )


def test_a_never_seen_path_gets_its_schema_without_init_db(tmp_path: Path) -> None:
    """The working half of the cache: a NEW spelling is never suppressed, and
    reopening an intact index keeps its rows (the migrations are not re-run
    destructively)."""
    seeded = tmp_path / "seeded.db"
    _seed(seeded)
    fresh = tmp_path / "fresh.db"
    assert str(fresh) not in sqlite_cache._SCHEMA_READY

    assert lookup_url(fresh, URL) is None  # no init_db: _connect built it
    assert str(fresh) in sqlite_cache._SCHEMA_READY
    insert_url(fresh, URL, "KEYBBBBB", SEEN)
    assert lookup_url(fresh, URL)["zotero_key"] == "KEYBBBBB"
    assert lookup_url(seeded, URL)["zotero_key"] == "KEYAAAAA"
    # Negative control: the two files do not share rows through the cache.
    insert_url(seeded, "https://only-in-seeded.test/", "KEYCCCCC", SEEN)
    assert lookup_url(fresh, "https://only-in-seeded.test/") is None


# --- registry.REGISTRY_PATH: one module-level path, three readers ------------


def _registry_pinning(tmp_path: Path, root: Path) -> Path:
    path = tmp_path / "installed_plugins.json"
    path.write_text(
        json.dumps(
            {
                "plugins": {
                    "zotero-provenance@audit-market": [
                        {"installPath": str(root), "lastUpdated": "2026-12-01T00:00:00Z"}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    return path


def test_every_reader_of_the_pinned_root_sees_the_patched_registry(
    tmp_path: Path, monkeypatch
) -> None:
    """`registry.py` says the path lives in exactly one place so that patching
    it reaches every reader. Three modules read it (the capture log's
    `pinned_root`, the staleness guard, the health check); a second copy in any
    one of them would make an in-process test read the developer's real
    registry. Each reader is asked with the registry present AND absent, so a
    reader that ignored the patch cannot pass both."""
    root = tmp_path / "pinned-root"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text('{"version": "9.8.7"}', encoding="utf-8")
    monkeypatch.delenv("ZOTERO_PROVENANCE_INSTALLED_MANIFEST", raising=False)
    monkeypatch.setattr(health_cli, "_own_root", lambda: None)
    monkeypatch.setattr(staleness, "OWN_ROOT", Path("/nonexistent-own-root"))

    monkeypatch.setattr(registry, "REGISTRY_PATH", _registry_pinning(tmp_path, root))
    expected = str(root.resolve())
    assert cli._observed_pinned_root() == expected
    assert staleness.installed_version() == "9.8.7"
    assert health_cli._installed()[0] == expected

    monkeypatch.setattr(registry, "REGISTRY_PATH", tmp_path / "absent.json")
    assert cli._observed_pinned_root() is None
    assert staleness.installed_version() == ""
    assert health_cli._installed() == (None, None)


# --- environment read per call, not per import --------------------------------


def _item_handler(seen: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": {"key": "KEYAAAAA"}})

    return handler


def test_each_client_binds_the_api_base_current_at_its_construction(monkeypatch) -> None:
    seen: list[str] = []
    transport = httpx.MockTransport(_item_handler(seen))
    kw = dict(api_key="k", library_id="42", library_type="user", web_sources_collection_key="C")

    monkeypatch.setenv("ZOTERO_API_BASE", "https://one.invalid/")
    first = ZoteroClient(transport=transport, **kw)
    monkeypatch.setenv("ZOTERO_API_BASE", "https://two.invalid")
    second = ZoteroClient(transport=transport, **kw)
    monkeypatch.delenv("ZOTERO_API_BASE")
    third = ZoteroClient(transport=transport, **kw)

    with first, second, third:
        assert first.item_exists("KEYAAAAA") is True
        assert second.item_exists("KEYAAAAA") is True
        assert third.item_exists("KEYAAAAA") is True

    # The env change after `first` was built did not move it; nothing was
    # cached between constructions either.
    assert seen == [
        "https://one.invalid/users/42/items/KEYAAAAA",
        "https://two.invalid/users/42/items/KEYAAAAA",
        "https://api.zotero.org/users/42/items/KEYAAAAA",
    ]


_CREDS = {
    "ZOTERO_API_KEY": "from-mapping",
    "ZOTERO_LIBRARY_ID": "111",
    "ZOTERO_WEBSOURCES_COLLECTION_KEY": "MAPCOLL",
}


def test_load_config_with_a_mapping_reads_nothing_from_os_environ(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ZOTERO_API_KEY", "from-process")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "999")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "PROCCOLL")
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "group")
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path / "process-state"))

    # Negative: an empty mapping is empty, whatever the process holds.
    with pytest.raises(ConfigError) as err:
        load_config({})
    assert str(err.value).splitlines()[0] == (
        "missing required environment variable(s): ZOTERO_API_KEY, "
        "ZOTERO_LIBRARY_ID, ZOTERO_WEBSOURCES_COLLECTION_KEY"
    )

    # Positive: every field comes from the mapping, defaults included.
    cfg = load_config({**_CREDS, "HOME": str(tmp_path / "home")})
    assert (cfg.api_key, cfg.library_id, cfg.collection_key) == ("from-mapping", "111", "MAPCOLL")
    assert cfg.library_type == "user"
    assert cfg.state_dir == tmp_path / "home" / ".local" / "state" / "zotero-provenance"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "config._state_dir expands '~' with the process HOME, not the HOME in the "
        "env mapping it was handed"
    ),
)
@pytest.mark.parametrize("var", ["ZOTERO_CAPTURE_STATE_DIR", "XDG_STATE_HOME"])
def test_state_dir_tilde_uses_the_home_of_the_mapping(tmp_path: Path, monkeypatch, var) -> None:
    process_home = tmp_path / "process-home"
    sandbox = tmp_path / "sandbox"
    monkeypatch.setenv("HOME", str(process_home))

    # Positive control: without a tilde the mapping's HOME is the one used.
    assert _state_dir({"HOME": str(sandbox)}) == sandbox / ".local/state/zotero-provenance"

    got = _state_dir({"HOME": str(sandbox), var: "~/st"})
    want = sandbox / "st"
    if var == "XDG_STATE_HOME":
        want = want / "zotero-provenance"
    with known_defect():
        assert got == want, f"{var}='~/st' resolved under the process HOME: {got}"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "project_slug.derive_slug expands '~' in ZOTERO_CAPTURE_PROJECT_ROOTS with "
        "the process HOME, not the HOME in the env mapping it was handed"
    ),
)
def test_project_roots_tilde_uses_the_home_of_the_mapping(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "process-home"))
    sandbox = tmp_path / "sandbox"
    cwd = sandbox / "code" / "proj"
    cwd.mkdir(parents=True)

    # Positive control: the same root spelled absolutely gives the project.
    env_abs = {"HOME": str(sandbox), "ZOTERO_CAPTURE_PROJECT_ROOTS": str(sandbox / "code")}
    assert derive_slug(cwd, env=env_abs) == "proj"

    env_tilde = {"HOME": str(sandbox), "ZOTERO_CAPTURE_PROJECT_ROOTS": "~/code"}
    with known_defect():
        assert derive_slug(cwd, env=env_tilde) == "proj"


# --- per-call memo in ZoteroClient.add_tags -----------------------------------


def test_the_title_memo_lives_for_one_add_tags_call_only(monkeypatch) -> None:
    """Within one call the resolver is asked once even across a 412 retry; a
    later call on the SAME client asks again rather than reusing a title from a
    memo that outlived its call."""
    monkeypatch.setenv("ZOTERO_API_BASE", "https://zotero.invalid")
    item_url = "https://fixturehost.org/paper"
    patches: list[dict] = []
    patch_codes = iter([412, 204, 204])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            data = {"url": item_url, "title": item_url, "tags": [{"tag": UNRESOLVED_TITLE_TAG}]}
            return httpx.Response(200, json={"data": data}, headers={"Last-Modified-Version": "7"})
        assert request.method == "PATCH"
        patches.append(json.loads(request.content))
        return httpx.Response(next(patch_codes))

    asked: list[str] = []
    titles = iter(["First Title", "Second Title"])

    def resolver(url: str) -> str:
        asked.append(url)
        return next(titles)

    with ZoteroClient(
        api_key="k",
        library_id="1",
        library_type="user",
        web_sources_collection_key="C",
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.add_tags("KEYAAAAA", ["context:a"], title_resolver=resolver) is True
        assert asked == [item_url]  # the 412 retry reused the memo
        assert client.add_tags("KEYAAAAA", ["context:b"], title_resolver=resolver) is True

    assert asked == [item_url, item_url]
    assert patches == [
        {"tags": [{"tag": "context:a"}], "title": "First Title"},
        {"tags": [{"tag": "context:a"}], "title": "First Title"},
        {"tags": [{"tag": "context:b"}], "title": "Second Title"},
    ]


# --- capture_message: nothing carried from one call to the next ---------------


def test_a_second_capture_carries_nothing_from_the_first(tmp_db: Path) -> None:
    init_db(tmp_db)
    zotero = MagicMock()

    def post(**kw):
        if kw["url_canonical"] == "https://fixturehost.org/broken":
            raise ZoteroError("POST /items failed: 500")
        return "NEWKEY01"

    zotero.post_webpage_item.side_effect = post
    kw = dict(
        project_slug="home",
        context=None,
        today=SEEN,
        db_path=tmp_db,
        zotero=zotero,
        title_fetcher=lambda url: f"Title of {url}",
    )

    first = capture_message(
        message="See https://fixturehost.org/ok and https://fixturehost.org/broken.", **kw
    )
    assert (first.urls_seen, first.urls_new) == (2, 1)
    assert [(e.url, e.code) for e in first.errors] == [
        ("https://fixturehost.org/broken", "zotero_error")
    ]

    second = capture_message(message="Now https://fixturehost.org/fresh.", **kw)
    assert (second.urls_seen, second.urls_new, second.urls_recurring) == (1, 1, 0)
    assert second.errors == []
    assert second.urls_deferred == []
    # And the first result was not mutated by the second call.
    assert len(first.errors) == 1
    assert lookup_url(tmp_db, "https://fixturehost.org/fresh")["zotero_key"] == "NEWKEY01"
    # The failed POST is the first call's alone: its issued claim stays pending
    # (the POST may have committed) and it sits once in the retry queue; the
    # second call neither settled it nor queued anything of its own.
    broken = lookup_url(tmp_db, "https://fixturehost.org/broken")
    assert broken["zotero_key"] == "" and len(broken["pending_key"]) == 8
    assert [e["url_canonical"] for e in retry_queue_entries(tmp_db)] == [
        "https://fixturehost.org/broken"
    ]


# --- module-level parser singletons ------------------------------------------


def test_the_shared_linkify_and_markdown_parsers_answer_each_text_afresh() -> None:
    a = "See https://alpha.test/one, then **[b](https://beta.test/two)**."
    b = "Only https://gamma.test/three here"
    want_a = ["https://alpha.test/one", "https://beta.test/two"]
    want_b = ["https://gamma.test/three"]

    assert extract_urls(a) == want_a
    assert extract_urls(b) == want_b
    # Leave the singleton holding a pending match on a DIFFERENT text, the
    # state linkify's `match` consults through its text cache.
    assert _LINKIFY.test("x https://delta.test/four") is True
    assert extract_urls(a) == want_a
    assert bare_urls(b) == want_b
    # Leave it holding a pending match on the SAME text bare_urls will scan.
    assert _LINKIFY.test(b) is True
    assert bare_urls(b) == want_b
    # Negative control: a text with no URL yields none, after all of the above.
    assert extract_urls("no links in `https://code.test/x` here") == []


# --- what cli.main() leaves installed in the calling process ------------------


@pytest.fixture
def _restore_process_globals():
    logger = logging.getLogger(PACKAGE_LOGGER)
    handlers, level = list(logger.handlers), logger.level
    sigterm = signal.getsignal(signal.SIGTERM)
    yield
    logger.handlers[:] = handlers
    logger.setLevel(level)
    signal.signal(signal.SIGTERM, sigterm)


def _hook_handlers() -> list[logging.Handler]:
    return [
        h
        for h in logging.getLogger(PACKAGE_LOGGER).handlers
        if getattr(h, "name", None) == HOOK_HANDLER_NAME
    ]


def test_main_stacks_no_process_state_across_calls(
    tmp_path: Path, monkeypatch, _restore_process_globals
) -> None:
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    for var in ("ZOTERO_API_KEY", "ZOTERO_LIBRARY_ID", "ZOTERO_WEBSOURCES_COLLECTION_KEY"):
        monkeypatch.delenv(var, raising=False)
    logger = logging.getLogger(PACKAGE_LOGGER)
    logger.handlers[:] = [
        h for h in logger.handlers if getattr(h, "name", None) != HOOK_HANDLER_NAME
    ]
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    argv = ["--cwd", str(tmp_path), "--message", "see https://x.test/a"]

    # Disabled: returns before touching anything process-wide.
    monkeypatch.setenv("ZOTERO_CAPTURE_DISABLE", "1")
    assert cli.main(argv) == 0
    assert _hook_handlers() == []
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL

    # Enabled (and unconfigured, so nothing reaches Zotero): installs its
    # handler and its SIGTERM hook -- once, however often it is called.
    monkeypatch.delenv("ZOTERO_CAPTURE_DISABLE")
    assert cli.main(argv) == 0
    assert cli.main(argv) == 0
    assert len(_hook_handlers()) == 1
    assert signal.getsignal(signal.SIGTERM) is cli._on_terminate
    events = [
        json.loads(line)["event"] for line in (tmp_path / "capture.log").read_text().splitlines()
    ]
    assert events == ["configuration-error", "configuration-error"]

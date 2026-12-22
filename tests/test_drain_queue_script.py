"""`scripts/drain_queue.py`, the command that works the retry queue.

`drain()` was tested; the script that builds its `replay` was not, and the
replay is where the drain's safety comes from: it is meant to be the SAME call
the hook makes, so a recovered source passes every check a first capture
passes. It was not the same call. It omitted the index identity, so a drain
under a reconfigured collection wrote into it unchecked; and a replay that
capture REFUSED (a stale root, an index of another library) returned no
errors and no deferrals, which `drain()` reads as a clean run -- so the entry
was dequeued as "recovered" with nothing written. A refusal is the plugin
declining on purpose; the citation it declined is still owed.

Every Zotero client and every network fetch here is a fake. Nothing reaches a
real library.
"""

from __future__ import annotations

import contextlib
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import drain_queue
import zotero_capture.capture as cap
from zotero_capture.config import Config
from zotero_capture.sqlite_cache import (
    RETRY_MAX_ATTEMPTS,
    bind_identity,
    enqueue_retry,
    init_db,
    insert_url,
    read_identity,
    retry_queue_entries,
)
from zotero_capture.url_processing import canonicalize, extract_urls, is_excluded
from zotero_capture.zotero_client import ZoteroError, api_base

URL = "https://fixturehost.org/queued"
OTHER = "https://fixturehost.org/other"
SEEN = "2026-08-20"
# Newer than any running version, so capture refuses rather than shrugging.
STALE = "99.0.0"


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "state"
    d.mkdir()
    # The ledger path is read from the environment; keep it in the sandbox.
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(d))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv("ZOTERO_API_BASE", raising=False)
    return d


@pytest.fixture
def config(state: Path) -> Config:
    return Config(
        api_key="fake-key",
        library_id="111",
        library_type="user",
        collection_key="COLLA",
        state_dir=state,
    )


class Harness:
    """`main()` with every outside party replaced, and what it was handed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, config: Config) -> None:
        self.config = config
        self.zotero = MagicMock(name="zotero")
        self.zotero.post_webpage_item.return_value = "NEWKEY"
        self.zotero.add_tags.return_value = True
        self.clients_built = 0
        self.fetch_clients_built = 0
        self.fetched: list[str] = []

        @contextlib.contextmanager
        def build_client(cfg, *, timeout=None):
            assert cfg is config
            assert timeout == drain_queue.ZOTERO_TIMEOUT_S
            self.clients_built += 1
            yield self.zotero

        @contextlib.contextmanager
        def build_fetch_client(*, timeout):
            assert timeout == drain_queue.FETCH_TIMEOUT_S
            self.fetch_clients_built += 1
            yield MagicMock(name="http")

        def fetch_title(url, *, client):
            self.fetched.append(url)
            return f"Title of {url}"

        monkeypatch.setattr(drain_queue, "load_config", lambda: config)
        monkeypatch.setattr(drain_queue, "build_client", build_client)
        monkeypatch.setattr(drain_queue, "build_fetch_client", build_fetch_client)
        monkeypatch.setattr(drain_queue, "fetch_title", fetch_title)
        self._monkeypatch = monkeypatch

    def run(self, *argv: str) -> int:
        self._monkeypatch.setattr("sys.argv", ["drain-queue", *argv])
        return drain_queue.main()


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, config: Config) -> Harness:
    return Harness(monkeypatch, config)


def _enqueue(
    db: Path,
    url: str = URL,
    *,
    seen_date: str = SEEN,
    context: str | None = "lit-review",
    project: str = "proj",
    attempts: int = 1,
    now: str = "2026-08-27T10:00:00+00:00",
) -> None:
    init_db(db)
    for _ in range(attempts):
        assert enqueue_retry(
            db,
            url_canonical=url,
            project=project,
            context=context,
            seen_date=seen_date,
            error="simulated 500",
            now=now,
        )


def _queued(db: Path) -> list[str]:
    return [e["url_canonical"] for e in retry_queue_entries(db)]


def _posted(harness: Harness) -> list[str]:
    return [c.kwargs["url_canonical"] for c in harness.zotero.post_webpage_item.call_args_list]


def _identity(config: Config) -> dict[str, str]:
    return {
        "api_origin": api_base(),
        "library_type": config.library_type,
        "library_id": config.library_id,
        "collection_key": config.collection_key,
    }


# --- the defects ------------------------------------------------------------


def test_a_refused_replay_is_not_reported_recovered_or_dequeued(
    harness: Harness, config: Config, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """A stale root makes capture refuse before it writes anything. The drain
    counted that empty outcome as a recovery and deleted the only record that
    the citation was still owed."""
    db = config.db_path
    _enqueue(db)
    monkeypatch.setattr(cap, "installed_version", lambda: STALE)

    assert harness.run() == 0

    out = capsys.readouterr().out
    harness.zotero.post_webpage_item.assert_not_called()
    assert _queued(db) == [URL], "a refusal dequeued the entry"
    assert f"recovered: {URL}" not in out
    assert f"still failing: {URL}" in out
    assert "recovered     : 0" in out
    # A refusal is not the URL's fault: it must not burn one of its attempts.
    assert retry_queue_entries(db)[0]["attempts"] == 1

    # Positive control: the same entry, once the root is current again, is
    # written and only then dequeued.
    monkeypatch.setattr(cap, "installed_version", lambda: cap.__version__)
    assert harness.run() == 0
    out = capsys.readouterr().out
    harness.zotero.post_webpage_item.assert_called_once()
    assert _queued(db) == []
    assert f"recovered: {URL}" in out


def test_a_drain_checks_the_index_is_of_the_configured_library(
    harness: Harness, config: Config, capsys
) -> None:
    """The hook binds the index to its library before any write; the drain did
    not ask. An index of library 999 replayed under a config for library 111
    wrote the queued URL into 111 -- the split the identity check exists to
    stop."""
    db = config.db_path
    init_db(db)
    foreign = {**_identity(config), "library_id": "999"}
    bind_identity(db, **foreign)
    insert_url(db, OTHER, "OLDKEY", date(2026, 8, 1))  # populated: no free rebind
    _enqueue(db)

    assert harness.run() == 0

    out = capsys.readouterr().out
    harness.zotero.post_webpage_item.assert_not_called()
    harness.zotero.add_tags.assert_not_called()
    assert _queued(db) == [URL]
    assert f"still failing: {URL}" in out
    assert read_identity(db) == foreign, "the foreign binding was overwritten"


def test_a_drain_binds_and_writes_when_the_index_is_of_this_library(
    harness: Harness, config: Config
) -> None:
    """Positive control for the identity check: the matching library writes,
    and an index that was never told its library adopts this one, as the hook's
    first capture would."""
    db = config.db_path
    init_db(db)
    insert_url(db, OTHER, "OLDKEY", date(2026, 8, 1))
    _enqueue(db)
    assert read_identity(db) is None

    assert harness.run() == 0

    harness.zotero.post_webpage_item.assert_called_once()
    assert _queued(db) == []
    assert read_identity(db) == _identity(config)


# --- what the replay hands capture ------------------------------------------


def test_the_replay_is_the_hooks_call_under_the_original_sighting(
    harness: Harness, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict] = []
    real = drain_queue.capture_message

    def spy(**kwargs):
        seen.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(drain_queue, "capture_message", spy)
    db = config.db_path
    _enqueue(db, context=None, project="p-ü")

    assert harness.run() == 0

    (call,) = seen
    assert call["message"] == URL
    assert call["project_slug"] == "p-ü"
    assert call["context"] is None
    assert call["today"] == date.fromisoformat(SEEN)
    assert call["db_path"] == db
    assert call["zotero"] is harness.zotero
    assert call["origin"] == "assistant"
    assert call["identity"] == _identity(config)
    assert call["ledger_path"] == config.state_dir / "health.db"
    # The title fetch goes through the drain's own client, not a fresh one.
    assert call["title_fetcher"](URL) == f"Title of {URL}"
    assert harness.fetched[-1] == URL
    # Filed under the day it was cited, not the day the retry ran.
    tags = harness.zotero.post_webpage_item.call_args
    assert f"seen:{SEEN}" in repr(tags)


def test_one_bad_entry_does_not_stop_the_rest(harness: Harness, config: Config, capsys) -> None:
    """A row whose sighting date does not parse fails ON ITS OWN; the entries
    after it are still replayed and recovered."""
    db = config.db_path
    _enqueue(db, url=OTHER, seen_date="not-a-date", now="2026-08-27T09:00:00+00:00")
    _enqueue(db, url=URL)

    assert harness.run() == 0

    out = capsys.readouterr().out
    assert f"still failing: {OTHER}" in out
    assert f"recovered: {URL}" in out
    assert _queued(db) == [OTHER]


def test_a_write_that_fails_again_stays_queued_with_one_more_attempt(
    harness: Harness, config: Config, capsys
) -> None:
    db = config.db_path
    _enqueue(db)
    harness.zotero.post_webpage_item.side_effect = ZoteroError("still 500")

    assert harness.run() == 0

    out = capsys.readouterr().out
    assert f"still failing: {URL}" in out
    (entry,) = retry_queue_entries(db)
    # At least one more. capture counts a POST that raised twice (the
    # issued-claim path and the ZoteroError handler both enqueue); that is
    # capture's to fix, not this script's.
    assert entry["attempts"] > 1


# --- the command line -------------------------------------------------------


def test_an_empty_queue_builds_no_client(harness: Harness, config: Config, capsys) -> None:
    init_db(config.db_path)
    assert harness.run() == 0
    assert capsys.readouterr().out.strip() == "the retry queue is empty"
    assert harness.clients_built == harness.fetch_clients_built == 0


def test_a_missing_index_reads_as_empty(harness: Harness, config: Config, capsys) -> None:
    assert not config.db_path.exists()
    assert harness.run() == 0
    assert "the retry queue is empty" in capsys.readouterr().out
    assert not config.db_path.exists(), "a dry look created the index"


def test_a_dry_run_touches_nothing(harness: Harness, config: Config, capsys) -> None:
    db = config.db_path
    _enqueue(db, url=OTHER, attempts=RETRY_MAX_ATTEMPTS, now="2026-08-27T09:00:00+00:00")
    _enqueue(db, url=URL)

    assert harness.run("--dry-run") == 0

    out = capsys.readouterr().out
    assert "queued: 2" in out
    assert "would retry   : 1" in out
    assert f"would abandon: {OTHER}" in out
    assert harness.clients_built == harness.fetch_clients_built == 0
    assert _queued(db) == [OTHER, URL]


@pytest.mark.parametrize(
    "limit, replayed",
    [
        ("0", []),
        ("1", [OTHER]),
        ("2", [OTHER, URL]),
        ("50", [OTHER, URL]),
    ],
)
def test_limit_takes_the_oldest_first(
    harness: Harness, config: Config, limit: str, replayed: list[str]
) -> None:
    db = config.db_path
    _enqueue(db, url=OTHER, now="2026-08-27T09:00:00+00:00")
    _enqueue(db, url=URL, now="2026-08-27T10:00:00+00:00")

    assert harness.run("--limit", limit) == 0

    assert _posted(harness) == replayed
    assert _queued(db) == [u for u in (OTHER, URL) if u not in replayed]


@pytest.mark.parametrize("bad", ["-1", "-100", "x", "1.5"])
def test_a_bad_limit_is_refused_before_anything_runs(
    harness: Harness, config: Config, bad: str, capsys
) -> None:
    _enqueue(config.db_path)
    with pytest.raises(SystemExit) as exc:
        harness.run("--limit", bad)
    assert exc.value.code == 2
    assert "--limit" in capsys.readouterr().err
    assert harness.clients_built == 0
    assert _queued(config.db_path) == [URL]
    # Positive control: a valid limit on the same queue runs.
    assert harness.run("--limit", "1") == 0
    assert _queued(config.db_path) == []


# --- invariants (table-driven; hypothesis is not a dev dependency) ---------

# Queue keys a real capture can produce: each is the canonical form of a URL as
# extraction read it out of a sentence. Canonicalising drops the fragment, which
# can leave a character that bare-text extraction trims as trailing punctuation
# -- so the bare canonical, re-read as a message, names a different URL.
CITED = [
    # (the sentence it was cited in, the URL the drain must write or None)
    ("see https://fixturehost.org/plain now", "https://fixturehost.org/plain"),
    ("see https://fixturehost.org/a:#x now", "https://fixturehost.org/a:"),
    ("see https://fixturehost.org/a;#x now", "https://fixturehost.org/a;"),
    ("see http://fixturehost.org/!] now", "http://fixturehost.org/!"),
    ("see https://fixturehost.org/a_(b) now", "https://fixturehost.org/a_(b)"),
    ("see https://例え.jp/パス now", "https://xn--r8jz45g.jp/%E3%83%91%E3%82%B9"),
    ("see https://例え.jp/a!#x now", "https://xn--r8jz45g.jp/a!"),
    ("see https://fixturehost.org/例;# now", "https://fixturehost.org/%E4%BE%8B;"),
    ("see https://例え.jp/\\'^)]`_\\! now", "https://xn--r8jz45g.jp/'"),
    ("see https://fixturehost.org/p?q=1&r=2 now", "https://fixturehost.org/p?q=1&r=2"),
    ("see https://fixturehost.org/" + "x" * 3000 + " now", "https://fixturehost.org/" + "x" * 3000),
    # No message capture can be handed gives this URL back: replaying it
    # would write some other URL, so it is kept for a person instead.
    ("see https://fixturehost.org/%:#x now", None),
    ("see https://fixturehost.org/%;#x now", None),
]


def test_an_entry_queued_in_the_plain_spelling_is_written_encoded_and_leaves_the_queue(
    harness: Harness, config: Config, capsys
) -> None:
    """Capture stored non-ASCII as typed until it was encoded. Such an entry reads
    back as today's spelling, never as itself, so it was unreplayable for good."""
    db = config.db_path
    _enqueue(db, url="https://例え.jp/パス")
    _enqueue(db, url=URL)  # positive control

    assert harness.run() == 0

    assert sorted(_posted(harness)) == sorted([URL, "https://xn--r8jz45g.jp/%E3%83%91%E3%82%B9"])
    assert _queued(db) == []


@pytest.mark.parametrize("sentence, written", CITED, ids=lambda v: repr(v)[:40])
def test_the_drain_writes_the_queued_url_or_nothing(
    harness: Harness, config: Config, sentence: str, written: str | None, capsys
) -> None:
    """Never a different URL, and never a dequeue without the write.

    The replay put the canonical URL to capture as a bare message. For
    `https://fixturehost.org/a:` capture extracted `https://fixturehost.org/a`,
    wrote THAT, reported no error for the queued key, and the drain dequeued it
    as recovered: one wrong item created, the cited one lost."""
    (raw,) = extract_urls(sentence)
    queued = canonicalize(raw)
    assert not is_excluded(queued)
    db = config.db_path
    _enqueue(db, url=queued)

    assert harness.run() == 0

    out = capsys.readouterr().out
    if written is None:
        assert _posted(harness) == []
        assert _queued(db) == [queued]
        assert f"still failing: {queued}" in out
    else:
        assert queued == written
        assert _posted(harness) == [queued]
        assert _queued(db) == []
        assert f"recovered: {queued}" in out


# Each row: the queue as (url, attempts), what a replay does to each URL, and
# the queue the drain must leave. Invariant: an entry leaves the queue only if
# it was written or abandoned, never because its replay said nothing.
QUEUE = [
    # all recover
    ([(URL, 1), (OTHER, 1)], {}, [], []),
    # one fails, the other still recovers
    ([(URL, 1), (OTHER, 1)], {OTHER: "fail"}, [OTHER], []),
    # a refusal keeps every entry
    ([(URL, 1), (OTHER, 1)], {"*": "refuse"}, [URL, OTHER], []),
    # spent attempts are abandoned, never replayed
    ([(URL, RETRY_MAX_ATTEMPTS), (OTHER, 1)], {}, [], [URL]),
    # spent attempts are abandoned even while capture refuses
    ([(URL, RETRY_MAX_ATTEMPTS), (OTHER, 1)], {"*": "refuse"}, [OTHER], [URL]),
    # a unicode URL is the same entry end to end
    ([("https://例え.jp/パス", 1)], {}, [], []),
]


@pytest.mark.parametrize("queue, behaviour, left, abandoned", QUEUE)
def test_an_entry_leaves_the_queue_only_when_written_or_abandoned(
    harness: Harness,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    queue,
    behaviour,
    left,
    abandoned,
    capsys,
) -> None:
    db = config.db_path
    for i, (url, attempts) in enumerate(queue):
        _enqueue(db, url=url, attempts=attempts, now=f"2026-08-27T0{i}:00:00+00:00")
    if behaviour.get("*") == "refuse":
        monkeypatch.setattr(cap, "installed_version", lambda: STALE)

    def post(**kwargs):
        if behaviour.get(kwargs["url_canonical"]) == "fail":
            raise ZoteroError("still 500")
        return "NEWKEY"

    harness.zotero.post_webpage_item.side_effect = post

    assert harness.run() == 0

    out = capsys.readouterr().out
    assert sorted(_queued(db)) == sorted(left)
    for url in abandoned:
        assert f"abandoned: {url}" in out
    written = {u for u, _ in queue} - set(left) - set(abandoned)
    for url in written:
        assert f"recovered: {url}" in out
    for url in left:
        assert f"recovered: {url}" not in out


def test_a_url_excluded_since_it_was_queued_is_dropped_not_forced_in(
    harness: Harness, config: Config, capsys
) -> None:
    """The documented reason the replay goes through capture's own rules: a
    URL excluded after it was queued is not written by the back door."""
    excluded = "https://example.org/a"
    assert is_excluded(excluded)
    db = config.db_path
    _enqueue(db, url=excluded, now="2026-08-27T09:00:00+00:00")
    _enqueue(db, url=URL)

    assert harness.run() == 0

    # Positive control in the same pass: the ordinary entry is still written.
    assert _posted(harness) == [URL]
    assert _queued(db) == []
    # Nothing was written for the excluded one, so it is not "recovered".
    out = capsys.readouterr().out
    assert f"recovered: {URL}" in out
    assert f"recovered: {excluded}" not in out
    assert f"dropped: {excluded}  (now excluded; nothing written)" in out


# --- the replay's own invariants --------------------------------------------

# Bodies built from the characters that move the boundary of a bare URL. Each
# becomes a queue key the way capture makes one: extracted from a sentence,
# then canonicalised. Table-driven: hypothesis is not a dev dependency.
_TAILS = [
    "",
    "a",
    "a:",
    "a;",
    "a!",
    "a,",
    "a'",
    "a)",
    "(a)",
    "a_(b)",
    "a.",
    "a..",
    "a*",
    "a~",
    "例",
    "例;",
    "ü!",
    "%",
    "%:",
    "a%20b",
    "p?q=1&r=2",
    "p?q=!",
    "x" * 2048,
]
_HOSTS = ["https://fixturehost.org/", "http://fixturehost.org/", "https://例え.jp/"]
_AFTER = ["", "#frag", "#", "]", ")", "."]
QUEUE_KEYS = sorted(
    {
        canonicalize(raw)
        for host in _HOSTS
        for tail in _TAILS
        for after in _AFTER
        for raw in extract_urls(f"see {host}{tail}{after} now")
    }
)


def test_the_key_table_reaches_the_cases_it_exists_for() -> None:
    # Positive control on the table itself: it must contain keys a bare replay
    # misreads, or the invariant below is checked only where it cannot fail.
    misread = [k for k in QUEUE_KEYS if [canonicalize(u) for u in extract_urls(k)] != [k]]
    assert len(misread) >= 10, misread
    assert len(QUEUE_KEYS) - len(misread) >= 10


def test_a_replay_message_reads_back_as_exactly_the_queued_url() -> None:
    # One test over the table rather than one per key: the README pins the
    # suite's size, and seventy ids would say nothing seventy times.
    wrong = {}
    unreplayable = []
    for key in QUEUE_KEYS:
        try:
            message = drain_queue.replay_message(key)
        except drain_queue.UnreplayableURL as e:
            assert key in str(e)
            unreplayable.append(key)
            continue
        got = [canonicalize(u) for u in extract_urls(message)]
        if got != [key] or message not in (key, f"<{key}>", f'"{key}"'):
            wrong[key] = (message, got)
    assert wrong == {}
    # The refusal is the exception, not the way out of the invariant.
    assert len(unreplayable) < len(QUEUE_KEYS) // 4, unreplayable


def test_a_url_that_reads_back_bare_is_replayed_bare() -> None:
    # Every entry that replayed faithfully before the fix is replayed as the
    # same message, so its capture (claims included) is unchanged.
    assert drain_queue.replay_message(URL) == URL
    assert (
        drain_queue.replay_message("https://fixturehost.org/a:") == "<https://fixturehost.org/a:>"
    )


# --- the real command -------------------------------------------------------


def test_the_script_runs_as_a_command(tmp_path: Path) -> None:
    """The interpreter, argparse and the `__main__` guard for real, in a
    process of its own. Only paths that build no client are driven: a dry run
    and a refused limit reach no network by construction."""
    import subprocess
    import sys

    from conftest import PLUGIN_ROOT, clean_env

    state = tmp_path / "state"
    state.mkdir()
    env = clean_env(state)
    env.update(
        ZOTERO_API_KEY="fake-key",
        ZOTERO_LIBRARY_ID="111",
        ZOTERO_WEBSOURCES_COLLECTION_KEY="COLLA",
        # Unroutable: if a client were built and used, it would fail, not leak.
        ZOTERO_API_BASE="http://127.0.0.1:9",
    )
    script = PLUGIN_ROOT / "scripts" / "drain_queue.py"

    def run(*argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(script), *argv],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    empty = run("--dry-run")
    assert empty.returncode == 0, empty.stderr
    assert "the retry queue is empty" in empty.stdout

    _enqueue(state / "url_index.db", url="https://fixturehost.org/a:")
    dry = run("--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert "queued: 1" in dry.stdout and "would retry   : 1" in dry.stdout

    refused = run("--limit", "-1")
    assert refused.returncode == 2
    assert "--limit must be >= 0" in refused.stderr
    assert _queued(state / "url_index.db") == ["https://fixturehost.org/a:"]

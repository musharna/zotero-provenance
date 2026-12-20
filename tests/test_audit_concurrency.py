"""Concurrency audit: parallel sessions, retries and interrupted runs on one index.

Capture runs in a detached worker per turn, so two Claude sessions writing into
one SQLite index at once is the ordinary case, not an edge. Every test here is
one of two kinds:

* **Real processes.** Separate OS processes on one shared file, released
  together by a barrier, for the properties the design already claims (one
  winner per URL, a schema every opener can see, one journal line per event).
  No fixture can fail on a lock it never takes.

* **Pinned interleavings.** A race found by reading the code is reproduced by
  running the competing session's step at the exact point the window is open,
  so the failure is deterministic rather than one run in a thousand. Each such
  race carries a positive control: the same two steps in the order that does
  not race, which must succeed.

A bug this audit found is a `strict=True, raises=KnownDefect` xfail. Only the
assertion that reproduces the defect runs inside `known_defect()`, so a failing
positive control fails the run instead of reading as the known bug, and fixing
the bug turns the test into an XPASS, which fails the suite until the marker is
removed.

Nothing here talks to a real Zotero library or the network: every Zotero call
is a fake, and the file-backed fake is shared only between processes spawned by
the test itself.
"""

from __future__ import annotations

import inspect
import json
import multiprocessing
import sqlite3
import sys
import threading
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

import zotero_capture.capture as capture_mod
import zotero_capture.sqlite_cache as cache_mod
from zotero_capture.capture import _flush_pending, capture_message
from zotero_capture.claims import CLAIMS_PER_URL, claims_for_url, record_claim
from zotero_capture.cli import HookTerminated
from zotero_capture.drain import drain
from zotero_capture.health_ledger import count_open, open_incident, open_incidents
from zotero_capture.opjournal import OperationJournal, read_events, unfinished_operations
from zotero_capture.sqlite_cache import (
    MIGRATIONS,
    RETRY_QUEUE_MAX,
    enqueue_retry,
    init_db,
    lookup_url,
    peek_pending_tags,
    reserve_url,
    retry_queue_depth,
    retry_queue_entries,
    set_zotero_key,
)
from zotero_capture.zotero_client import ZoteroError

URL = "https://fixturehost.org/contested"
OTHER = "https://fixturehost.org/bystander"
TODAY = date(2026, 8, 22)
NOW = datetime(2026, 8, 22, 12, 0, 0, tzinfo=timezone.utc)
EXISTING_KEY = "EXSTKEY2"

# Generous: a process that cannot reach the barrier in this long is broken,
# not slow, and the test should say so rather than hang.
JOIN_S = 60


# --- fakes -----------------------------------------------------------------


class FakeZotero:
    """What was asked of Zotero, and what it holds. Never touches the network."""

    def __init__(self, *, failing_tags: set[str] | None = None, post_error=None):
        self.items: set[str] = {EXISTING_KEY}
        self.posts: list[str] = []
        self.tagged: list[tuple[str, list[str]]] = []
        self.failing_tags = set(failing_tags or ())
        self.post_error = post_error
        self.during_post = None

    def post_webpage_item(self, *, url_canonical, title, access_date, tags, item_key):
        self.posts.append(item_key)
        if self.during_post is not None:
            hook, self.during_post = self.during_post, None
            hook()
        if self.post_error is not None:
            raise self.post_error
        self.items.add(item_key)
        return item_key

    def item_exists(self, item_key: str) -> bool:
        return item_key in self.items

    def add_tags(self, item_key, new_tags, *, title_resolver=None, attempts=3):
        if item_key in self.failing_tags:
            raise ZoteroError(f"PATCH /items/{item_key} failed: 503")
        self.tagged.append((item_key, list(new_tags)))
        return True

    def tags_on(self, key: str) -> set[str]:
        return {t for k, tags in self.tagged if k == key for t in tags}


class FileZotero:
    """A fake Zotero whose state is a file, so separate processes share it.

    Appends are single short `write` calls on an O_APPEND descriptor, which
    the kernel serialises; the file is the shared truth the test reads back.
    """

    def __init__(self, path: Path):
        self.path = path

    def _append(self, record: dict) -> None:
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")

    def _records(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(x) for x in self.path.read_text(encoding="utf-8").splitlines()]

    def post_webpage_item(self, *, url_canonical, title, access_date, tags, item_key):
        self._append({"op": "post", "key": item_key, "url": url_canonical})
        return item_key

    def item_exists(self, item_key: str) -> bool:
        return any(r["op"] == "post" and r["key"] == item_key for r in self._records())

    def add_tags(self, item_key, new_tags, *, title_resolver=None, attempts=3):
        self._append({"op": "tag", "key": item_key, "tags": list(new_tags)})
        return True


# --- a pinned interleaving --------------------------------------------------


class _Rows:
    """A SELECT's result, already read, so no statement holds a read lock."""

    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _Window:
    """Runs another session's step right after one named statement executes.

    The statement is named by the FUNCTION that issues it and the text it
    starts with, and the window fires only on a statement that starts with that
    text while that function is running. Text alone was not enough: the same
    SELECT can appear in two functions (`SELECT COUNT(*) AS n FROM retry_queue`
    is in both `enqueue_retry` and `retry_queue_depth`), and the first one
    executed would have taken the window while `fired` still read True.

    The other step runs the way a second process would at that instant:

    * If the code under test holds no transaction there, nothing stops the
      other session, so its step runs to completion at once, on this thread.
      That makes a read-then-write race deterministic.
    * If the code under test holds a write transaction (BEGIN IMMEDIATE), a
      real second process would block on the lock until the commit. Run
      synchronously, that step could only time out with "database is locked",
      a deadlock the harness made, not one the code has. So it runs on its own
      thread, waits on the busy timeout as a process would, and is joined
      when the code under test closes its connection. `blocked` records that
      it had to wait.

    The trigger statement's result is read in full before the other step
    starts, so no open SELECT holds a shared lock the test itself added.
    """

    def __init__(self, function, trigger: str, action):
        self.code = function.__code__
        self.trigger = trigger
        self.action = action
        self.fired = False
        self.blocked = False
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None

    def _run_concurrently(self) -> None:
        def target():
            try:
                self.action()
            except BaseException as e:  # re-raised on the test's thread by settle()
                self._error = e

        self.blocked = True
        self._thread = threading.Thread(target=target)
        self._thread.start()

    def _in_function(self) -> bool:
        frame = sys._getframe(2)
        while frame is not None:
            if frame.f_code is self.code:
                return True
            frame = frame.f_back
        return False

    def settle(self) -> None:
        """Wait for a blocked step to finish, and surface anything it raised."""
        if self._thread is not None:
            self._thread.join(JOIN_S)
            assert not self._thread.is_alive(), "the other session never got the lock"
            self._thread = None
        if self._error is not None:
            error, self._error = self._error, None
            raise error

    def wrap(self, real_connect):
        window = self

        class Conn:
            def __init__(self, conn):
                self._conn = conn
                self._opened_window = False

            def execute(self, sql, params=()):
                if (
                    not window.fired
                    and sql.lstrip().startswith(window.trigger)
                    and window._in_function()
                ):
                    window.fired = True
                    self._opened_window = True
                    rows = self._conn.execute(sql, params).fetchall()
                    if self._conn.in_transaction:
                        window._run_concurrently()
                    else:
                        window.action()
                    return _Rows(rows)
                return self._conn.execute(sql, params)

            def close(self):
                self._conn.close()
                # Only the connection the window opened on waits for it. The
                # other session's own connection closes on the other thread.
                if self._opened_window:
                    window.settle()

            def __getattr__(self, name):
                return getattr(self._conn, name)

        return lambda db_path: Conn(real_connect(db_path))


def open_window(monkeypatch, module, function: str, trigger: str, action) -> _Window:
    """Open a window on the statement in `module.function` that starts with
    `trigger`. Refuses a trigger that is not exactly one statement start in
    that function, so the window cannot silently land on a different one."""
    target = getattr(module, function)
    source = inspect.getsource(target)
    starts = source.count(f'"{trigger}')
    assert starts == 1, f"{trigger!r} starts {starts} statements in {function}, not 1"
    window = _Window(target, trigger, action)
    monkeypatch.setattr(module, "_connect", window.wrap(cache_mod._connect))
    return window


def _enqueue(db: Path, url: str, *, project: str = "p", seen: str = "2026-08-20") -> bool:
    return enqueue_retry(
        db,
        url_canonical=url,
        project=project,
        context=None,
        seen_date=seen,
        error="simulated 503",
        now="2026-08-22T12:00:00+00:00",
    )


def _capture(db: Path, zotero, message: str, *, project: str = "p"):
    return capture_message(
        message=message,
        project_slug=project,
        context="c",
        today=TODAY,
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda _u: "T",
        now=NOW,
    )


def _complete(db: Path, url: str, key: str) -> None:
    """An index row for an item that already exists in Zotero."""
    assert reserve_url(db, url, TODAY, pending_key=key, now=NOW)
    assert set_zotero_key(db, url, key, pending_key=key)


# --- real processes: properties the design claims ---------------------------


def _first_open_worker(barrier, results, db_path: str) -> None:
    barrier.wait()
    try:
        init_db(Path(db_path))
        reserve_url(
            Path(db_path),
            f"https://fixturehost.org/{multiprocessing.current_process().name}",
            TODAY,
        )
        results.put("ok")
    except BaseException as e:  # reported to the parent, which asserts on it
        results.put(f"{type(e).__name__}: {e}")


def _run_together(target, n: int, *args) -> list:
    barrier = multiprocessing.Barrier(n)
    results = multiprocessing.Queue()
    procs = [
        multiprocessing.Process(target=target, args=(barrier, results, *args)) for _ in range(n)
    ]
    for p in procs:
        p.start()
    out = [results.get(timeout=JOIN_S) for _ in procs]
    for p in procs:
        p.join(JOIN_S)
        assert p.exitcode == 0, f"worker {p.name} exited {p.exitcode}"
    return out


def test_processes_opening_a_fresh_index_together_all_see_the_full_schema(tmp_path):
    """Eight first opens race the CREATE and every ALTER of the migration.

    The loser of each ALTER sees "duplicate column name", which `_apply_schema`
    must absorb; anything else escaping would take a hook down on the first
    turn after an upgrade, when every open session migrates at once.
    """
    db = tmp_path / "fresh.db"
    outcomes = _run_together(_first_open_worker, 8, str(db))

    assert outcomes == ["ok"] * 8
    # Each migration names its table: "ALTER TABLE <table> ADD COLUMN <column> ...".
    migrated = {(stmt.split()[2], stmt.split()[5]) for stmt in MIGRATIONS}
    with closing(sqlite3.connect(db)) as conn:
        cols = {
            (table, row[1])
            for table in {t for t, _ in migrated}
            for row in conn.execute(f"PRAGMA table_info({table})")
        }
        rows = conn.execute("SELECT COUNT(*) FROM url_index").fetchone()[0]
    assert migrated <= cols, f"missing after a racing migration: {migrated - cols}"
    assert rows == 8, "every opener's own write landed"


def _capture_worker(barrier, results, db_path: str, fake_path: str, project: str) -> None:
    zotero = FileZotero(Path(fake_path))
    barrier.wait()
    try:
        r = capture_message(
            message=f"See {URL} for the method.",
            project_slug=multiprocessing.current_process().name,
            context="c",
            today=TODAY,
            db_path=Path(db_path),
            zotero=zotero,
            title_fetcher=lambda _u: "T",
        )
        results.put(
            {
                "new": r.urls_new,
                "recurring": r.urls_recurring,
                "deferred": r.urls_deferred,
                "errors": [e.code for e in r.errors],
            }
        )
    except BaseException as e:
        results.put({"crash": f"{type(e).__name__}: {e}"})


def test_sessions_citing_one_new_url_at_once_create_exactly_one_item(tmp_path):
    """Six real sessions, one new URL, one shared index: one POST, and the
    index points at the item that POST created."""
    db = tmp_path / "index.db"
    fake = tmp_path / "zotero.jsonl"
    init_db(db)

    outcomes = _run_together(_capture_worker, 6, str(db), str(fake), "p")

    assert not [o for o in outcomes if "crash" in o], outcomes
    assert [o["errors"] for o in outcomes] == [[]] * 6
    posts = [r for r in FileZotero(fake)._records() if r["op"] == "post"]
    assert len(posts) == 1, f"one URL, {len(posts)} items: {posts}"
    assert sum(o["new"] for o in outcomes) == 1
    # Every other session either tagged the finished item or deferred to it.
    assert all(o["new"] + o["recurring"] + len(o["deferred"]) == 1 for o in outcomes)
    assert lookup_url(db, URL)["zotero_key"] == posts[0]["key"]


def _claim_worker(barrier, results, db_path: str) -> None:
    barrier.wait()
    try:
        ok = record_claim(
            Path(db_path),
            url_canonical=URL,
            claim="The method is described here.",
            project="p",
            context="c",
            origin="assistant",
            now="2026-08-22T12:00:00+00:00",
        )
        results.put(ok)
    except BaseException as e:
        results.put(f"{type(e).__name__}: {e}")


def test_one_claim_seen_by_many_sessions_at_once_is_counted_once_each(tmp_path):
    """The upsert is one statement, so concurrent sightings must all count."""
    db = tmp_path / "index.db"
    init_db(db)

    outcomes = _run_together(_claim_worker, 8, str(db))

    assert outcomes == [True] * 8
    rows = claims_for_url(db, URL)
    assert [(r["claim"], r["times_seen"]) for r in rows] == [("The method is described here.", 8)]


def _cap_worker(barrier, results, db_path: str) -> None:
    barrier.wait()
    try:
        results.put(
            record_claim(
                Path(db_path),
                url_canonical=URL,
                claim=f"The reason {multiprocessing.current_process().name} gave.",
                project="p",
                context="c",
                origin="assistant",
                now="2026-08-22T12:00:00+00:00",
            )
        )
    except BaseException as e:
        results.put(f"{type(e).__name__}: {e}")


def test_the_per_url_claim_cap_holds_against_racing_sessions(tmp_path):
    """Eight sessions each add a new claim to a URL one short of the cap.

    Exactly one may get in. This was a strict xfail on 4819b66, pinned on the
    window between record_claim's COUNT and its INSERT (51 == 50). Master now
    checks the cap inside the INSERT itself, so no window is left to pin and
    the guard is real processes released together, in several rounds.
    """
    for round_ in range(4):
        db = tmp_path / f"round{round_}.db"
        init_db(db)
        for i in range(CLAIMS_PER_URL - 1):
            assert _record(db, f"Reason number {i}.")

        outcomes = _run_together(_cap_worker, 8, str(db))

        assert sorted(outcomes, key=str) == [False] * 7 + [True], outcomes
        assert len(claims_for_url(db, URL)) == CLAIMS_PER_URL
        # Positive control: a sighting of a claim already stored still counts.
        assert _record(db, "Reason number 0.") is True
        assert len(claims_for_url(db, URL)) == CLAIMS_PER_URL


def _record(db: Path, text: str) -> bool:
    return record_claim(
        db,
        url_canonical=URL,
        claim=text,
        project="p",
        context="c",
        origin="assistant",
        now="2026-08-22T12:00:00+00:00",
    )


def _journal_worker(barrier, results, db_path: str) -> None:
    barrier.wait()
    try:
        with OperationJournal(Path(db_path), "repair", args="--apply") as journal:
            for i in range(25):
                seq = journal.step(
                    target=f"https://fixturehost.org/{i}",
                    action="rewrite",
                    before={"url": "x" * 200},
                )
                journal.outcome(seq, "done")
        results.put(journal.op_id)
    except BaseException as e:
        results.put(f"crash {type(e).__name__}: {e}")


def test_concurrent_maintenance_runs_journal_whole_lines(tmp_path):
    """Six runs append to one journal at once: every line parses, every run
    is framed, and nothing reads as interrupted."""
    db = tmp_path / "index.db"

    op_ids = _run_together(_journal_worker, 6, str(db))

    assert not [o for o in op_ids if o.startswith("crash")], op_ids
    raw = (tmp_path / "index.db.operations.jsonl").read_text(encoding="utf-8").splitlines()
    # Blank lines are not counted. Before each append the journal closes a
    # torn final line with a newline; a writer that reads the end of the file
    # while another process's append is still being copied in sees no newline
    # yet and adds one, which leaves a blank line and loses nothing.
    records = [line for line in raw if line]
    assert len(records) == 6 * (2 + 2 * 25)
    assert all(json.loads(line)["op_id"] in op_ids for line in records)
    events = read_events(db)
    assert len(events) == len(records), "a torn or interleaved line was skipped"
    for op_id in op_ids:
        mine = [e for e in events if e["op_id"] == op_id]
        assert [e["event"] for e in mine].count("step") == 25
        assert [e["seq"] for e in mine if e["event"] == "step"] == list(range(1, 26))
    assert unfinished_operations(db) == []


def _incident_worker(barrier, results, ledger: str, incident: str) -> None:
    barrier.wait()
    try:
        open_incident(
            Path(ledger),
            incident_id=incident,
            url=URL,
            root="/plugin/root",
            pinned_root=None,
            kind="unverified",
            ts="2026-08-22",
        )
        results.put("ok")
    except BaseException as e:
        results.put(f"{type(e).__name__}: {e}")


def test_the_same_incident_journalled_by_racing_writers_is_one_row(tmp_path):
    """DO NOTHING on the derived id is what makes a replay idempotent; it must
    hold when the replays are simultaneous, including the first CREATE."""
    ledger = tmp_path / "health.db"

    outcomes = _run_together(_incident_worker, 6, str(ledger), "inc-1")

    assert outcomes == ["ok"] * 6
    assert count_open(ledger) == 1
    assert [i["incident_id"] for i in open_incidents(ledger)] == ["inc-1"]


# --- pinned interleavings: the design holds ---------------------------------


def test_two_drains_replaying_one_entry_post_once(tmp_db, monkeypatch):
    """A second drain that runs while the first one's POST is in flight finds
    the claim, defers, and leaves the entry for the first drain to clear."""
    init_db(tmp_db)
    assert _enqueue(tmp_db, URL)
    zotero = FakeZotero()

    def replay(entry):
        return capture_message(
            message=f"See {entry['url_canonical']}",
            project_slug=entry["project"],
            context=entry["context"],
            today=date.fromisoformat(entry["seen_date"]),
            db_path=tmp_db,
            zotero=zotero,
            title_fetcher=lambda _u: "T",
            now=NOW,
        )

    inner = {}
    zotero.during_post = lambda: inner.setdefault("r", drain(tmp_db, replay=replay))
    outer = drain(tmp_db, replay=replay)

    assert len(zotero.posts) == 1
    assert inner["r"].still_failing_urls == [URL], "the overlapping drain deferred"
    assert inner["r"].recovered == 0
    assert outer.recovered_urls == [URL]
    assert retry_queue_depth(tmp_db) == 0
    assert lookup_url(tmp_db, URL)["zotero_key"] == zotero.posts[0]


# --- pinned interleavings: races this audit found and #75 fixed --------------
#
# Each was a strict xfail on 4819b66 (IntegrityError, IntegrityError, 501 == 500)
# and was seen failing that way against the pre-#75 sqlite_cache.py. #75 put the
# read and the write of enqueue_retry in one BEGIN IMMEDIATE transaction, so the
# other session now waits for the commit (`window.blocked`) instead of racing.


def test_two_sessions_queueing_one_url_at_once_both_succeed(tmp_db, monkeypatch):
    """Two sessions queue one URL at once: both succeed, two attempts counted."""
    init_db(tmp_db)
    # Positive control: sequential re-queueing updates in place.
    assert _enqueue(tmp_db, OTHER) is True
    assert _enqueue(tmp_db, OTHER) is True
    assert [(e["url_canonical"], e["attempts"]) for e in retry_queue_entries(tmp_db)] == [
        (OTHER, 2)
    ]

    window = open_window(
        monkeypatch,
        cache_mod,
        "enqueue_retry",
        "SELECT attempts FROM retry_queue",
        lambda: _enqueue(tmp_db, URL, project="other-session"),
    )
    assert _enqueue(tmp_db, URL) is True
    assert window.fired
    by_url = {e["url_canonical"]: e["attempts"] for e in retry_queue_entries(tmp_db)}
    assert by_url == {OTHER: 2, URL: 2}
    assert window.blocked, "the other session waited for the commit"


def test_a_racing_retry_enqueue_does_not_abort_the_rest_of_the_message(tmp_path, monkeypatch):
    """capture.py:551 enqueues inside `except ZoteroError`, so an IntegrityError
    there escaped capture_message and dropped every later URL in the message."""
    message = f"First {URL} and then {OTHER} as well."

    # Positive control: the same failure with no concurrent session.
    calm = tmp_path / "calm.db"
    init_db(calm)
    _complete(calm, URL, EXISTING_KEY)
    zotero = FakeZotero(failing_tags={EXISTING_KEY})
    result = _capture(calm, zotero, message)
    assert result.urls_new == 1
    assert [(e.url, e.code) for e in result.errors] == [(URL, "zotero_error")]
    assert [e["url_canonical"] for e in retry_queue_entries(calm)] == [URL]

    raced = tmp_path / "raced.db"
    init_db(raced)
    _complete(raced, URL, EXISTING_KEY)
    zotero = FakeZotero(failing_tags={EXISTING_KEY})
    window = open_window(
        monkeypatch,
        cache_mod,
        "enqueue_retry",
        "SELECT attempts FROM retry_queue",
        lambda: _enqueue(raced, URL, project="other-session"),
    )
    result = _capture(raced, zotero, message)
    assert window.fired
    assert result.urls_new == 1, "the second URL in the message was still captured"
    assert len(zotero.posts) == 1
    assert [(e.url, e.code) for e in result.errors] == [(URL, "zotero_error")]
    assert {e["url_canonical"]: e["attempts"] for e in retry_queue_entries(raced)} == {URL: 2}
    assert window.blocked


def test_the_retry_queue_bound_holds_against_two_sessions(tmp_db, monkeypatch):
    """Two sessions at depth RETRY_QUEUE_MAX-1: exactly one gets in."""
    init_db(tmp_db)
    with closing(sqlite3.connect(tmp_db)) as conn, conn:
        conn.executemany(
            "INSERT INTO retry_queue (url_canonical, project, context, seen_date,"
            " first_failed, last_failed, attempts, last_error)"
            " VALUES (?, 'p', NULL, '2026-08-20', 't', 't', 1, 'e')",
            [(f"https://fixturehost.org/q{i}",) for i in range(RETRY_QUEUE_MAX - 1)],
        )
    assert retry_queue_depth(tmp_db) == RETRY_QUEUE_MAX - 1

    outcomes: list[bool] = []
    window = open_window(
        monkeypatch,
        cache_mod,
        "enqueue_retry",
        "SELECT COUNT(*) AS n FROM retry_queue",
        lambda: outcomes.append(_enqueue(tmp_db, OTHER)),
    )
    # The same SELECT in retry_queue_depth must not take the window.
    assert retry_queue_depth(tmp_db) == RETRY_QUEUE_MAX - 1
    assert not window.fired, "retry_queue_depth took the window meant for enqueue_retry"
    outcomes.append(_enqueue(tmp_db, URL))
    assert window.fired
    # Positive control: the queue is full now, and a third URL is refused.
    assert _enqueue(tmp_db, "https://fixturehost.org/third") is False
    assert retry_queue_depth(tmp_db) == RETRY_QUEUE_MAX
    assert sorted(outcomes) == [False, True], "exactly one of the two racers fits"
    assert window.blocked


# --- pinned interleavings: bugs still open ----------------------------------


def test_one_failed_post_counts_one_retry_attempt(tmp_db):
    init_db(tmp_db)
    # Positive control: one failed re-tag of an existing item is one attempt.
    _complete(tmp_db, OTHER, EXISTING_KEY)
    zotero = FakeZotero(failing_tags={EXISTING_KEY})
    _capture(tmp_db, zotero, f"See {OTHER}")
    assert {e["url_canonical"]: e["attempts"] for e in retry_queue_entries(tmp_db)} == {OTHER: 1}

    zotero = FakeZotero(post_error=ZoteroError("POST /items failed: 503"))
    result = _capture(tmp_db, zotero, f"See {URL}")
    assert [(e.url, e.code) for e in result.errors] == [(URL, "zotero_error")]
    assert len(zotero.posts) == 1
    attempts = {e["url_canonical"]: e["attempts"] for e in retry_queue_entries(tmp_db)}
    assert attempts == {OTHER: 1, URL: 1}


def test_a_deferred_sighting_is_not_stranded_when_the_winner_finishes_first(tmp_path, monkeypatch):
    loser_tags = {"seen:2026-08-22", "context:c", "project:loser"}
    winner_key = "WNNRKEY2"

    def setup(name: str) -> tuple[Path, FakeZotero]:
        db = tmp_path / name
        init_db(db)
        # The winner's claim, POST in flight.
        assert reserve_url(db, URL, TODAY, pending_key=winner_key, now=NOW)
        return db, FakeZotero()

    def winner_finishes(db: Path, zotero: FakeZotero) -> None:
        zotero.items.add(winner_key)
        assert set_zotero_key(db, URL, winner_key, pending_key=winner_key)
        _flush_pending(db, URL, winner_key, zotero)

    real_queue = capture_mod.queue_pending_tags

    # Positive control: the loser queues, THEN the winner finishes and flushes.
    db, zotero = setup("ordered.db")
    result = _capture(db, zotero, f"See {URL}", project="loser")
    assert result.urls_deferred == [URL]
    winner_finishes(db, zotero)
    assert zotero.tags_on(winner_key) == loser_tags
    assert peek_pending_tags(db, URL) == []

    # The race: the winner finishes between the loser's read and its queueing.
    db, zotero = setup("raced.db")

    def queue_after_the_winner(db_path, url, tags):
        winner_finishes(db_path, zotero)
        return real_queue(db_path, url, tags)

    monkeypatch.setattr(capture_mod, "queue_pending_tags", queue_after_the_winner)
    result = _capture(db, zotero, f"See {URL}", project="loser")
    assert result.urls_deferred == [URL]
    applied = zotero.tags_on(winner_key) == loser_tags
    owed = [e["url_canonical"] for e in retry_queue_entries(db)] == [URL]
    assert applied or owed, (
        f"the sighting was neither applied nor queued for retry; "
        f"stranded in pending_tags: {peek_pending_tags(db, URL)}"
    )


def test_a_deadline_after_the_post_returns_still_queues_the_url(tmp_path, monkeypatch):
    def deadline(*_a, **_k):
        raise HookTerminated("terminated by worker deadline 120s")

    # Positive control: the deadline lands DURING the POST, and the URL is queued.
    during = tmp_path / "during.db"
    init_db(during)
    zotero = FakeZotero(post_error=HookTerminated("terminated by worker deadline 120s"))
    with pytest.raises(HookTerminated):
        _capture(during, zotero, f"See {URL}")
    assert [e["url_canonical"] for e in retry_queue_entries(during)] == [URL]

    # The same deadline a moment later: the POST returned, the index write had not.
    after = tmp_path / "after.db"
    init_db(after)
    zotero = FakeZotero()
    monkeypatch.setattr(capture_mod, "set_zotero_key", deadline)
    with pytest.raises(HookTerminated):
        _capture(after, zotero, f"See {URL}")
    row = lookup_url(after, URL)
    assert zotero.posts == [row["pending_key"]] and zotero.posts[0] in zotero.items
    assert row["zotero_key"] == "", "the claim is left holding a created item"
    assert [e["url_canonical"] for e in retry_queue_entries(after)] == [URL]


def test_a_deferred_sighting_whose_claim_completed_is_owed_not_written(tmp_path, monkeypatch):
    """A deferral means "this run did NOT write it", and drain leaves a deferred
    entry queued on that word. So when the holder finished between the read and
    the queueing, the deferred session writes nothing and owes the sighting to
    the retry queue; the replay applies it and is a recovery."""
    loser_tags = {"seen:2026-08-22", "context:c", "project:loser"}
    winner_key = "WNNRKEY2"

    def setup(name: str) -> tuple[Path, FakeZotero]:
        db = tmp_path / name
        init_db(db)
        assert reserve_url(db, URL, TODAY, pending_key=winner_key, now=NOW)
        return db, FakeZotero()

    def replay(db: Path, zotero: FakeZotero):
        return lambda entry: capture_message(
            message=f"See {entry['url_canonical']}",
            project_slug=entry["project"],
            context=entry["context"],
            today=date.fromisoformat(entry["seen_date"]),
            db_path=db,
            zotero=zotero,
            title_fetcher=lambda _u: "T",
            now=NOW,
        )

    # Positive control: a claim still in flight after the queueing owes nothing;
    # the holder's own flush is what applies the sighting.
    db, zotero = setup("ordered.db")
    assert _capture(db, zotero, f"See {URL}", project="loser").urls_deferred == [URL]
    assert retry_queue_entries(db) == []
    assert zotero.tagged == []

    db, zotero = setup("raced.db")
    real_queue = capture_mod.queue_pending_tags

    def queue_after_the_winner(db_path, url, tags):
        zotero.items.add(winner_key)
        assert set_zotero_key(db_path, url, winner_key, pending_key=winner_key)
        _flush_pending(db_path, url, winner_key, zotero)
        return real_queue(db_path, url, tags)

    monkeypatch.setattr(capture_mod, "queue_pending_tags", queue_after_the_winner)
    result = _capture(db, zotero, f"See {URL}", project="loser")
    monkeypatch.setattr(capture_mod, "queue_pending_tags", real_queue)
    assert (result.urls_deferred, result.urls_recurring, result.errors) == ([URL], 0, [])
    assert zotero.tagged == [], "a deferred run wrote to Zotero"
    assert [(e["url_canonical"], e["project"]) for e in retry_queue_entries(db)] == [(URL, "loser")]

    drained = drain(db, replay=replay(db, zotero))
    assert drained.recovered_urls == [URL]
    assert zotero.tags_on(winner_key) == loser_tags
    assert (retry_queue_entries(db), peek_pending_tags(db, URL)) == ([], [])

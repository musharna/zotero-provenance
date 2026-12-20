"""Audit: cancellation and interruption, and the state each one leaves behind.

Every way a run can be cut short here -- the hook's SIGTERM, the detached
worker's SIGALRM deadline, a Ctrl-C at a maintenance CLI, a network timeout, a
SIGKILL -- arrives in the middle of a reservation, a Zotero write or a journal
append. These tests pin what is on disk afterwards, with exact values, and each
one carries a positive control: the same path, uninterrupted or interrupted in
the way the code already handles, ending in the state the code promises.

Tests marked `xfail(strict=True, raises=KnownDefect)` reproduce a defect in the
current code; only the statement that shows the defect runs inside
`known_defect()`, so a failing positive control is a real failure, not XFAIL.
Each was run with `--runxfail` and seen to fail with KnownDefect, after its
positive control had passed. When the defect is fixed the test XPASSes, strict
turns that red, and the marker comes off (the torn-journal test below already
lost its marker that way, to master's 6a26033).

No Zotero library is touched. Zotero is a fake object, an `httpx.MockTransport`
or a loopback socket that never answers; titles come from a lambda.
"""

from __future__ import annotations

import signal
import socket
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import httpx
import pytest
from conftest import KnownDefect, known_defect

import zotero_capture.capture as capture_mod
import zotero_capture.cli as cli
from zotero_capture.capture import CaptureResult, capture_message
from zotero_capture.claims import claims_for_url
from zotero_capture.drain import drain
from zotero_capture.opjournal import (
    OperationJournal,
    journal_path,
    read_events,
    unfinished_operations,
)
from zotero_capture.sqlite_cache import (
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    peek_pending_tags,
    queue_pending_tags,
    retry_queue_depth,
    retry_queue_entries,
)
from zotero_capture.zotero_client import ZoteroClient

SCRIPTS = str(Path(__file__).resolve().parents[1] / "scripts")

URL_A = "https://fixturehost.org/a"
URL_B = "https://fixturehost.org/b"
TWO_URLS = f"see {URL_A} and also {URL_B}"
TODAY = date(2026, 12, 1)
KNOWN_KEY = "ABCD2345"


class _FakeZotero:
    """Records every call; creates items under the key capture chose."""

    def __init__(self, *, post_raises: BaseException | None = None) -> None:
        self.posted: list[str] = []
        self.tagged: list[tuple[str, list[str]]] = []
        self._post_raises = post_raises
        self.tag_raises: BaseException | None = None

    def post_webpage_item(self, *, url_canonical, title, access_date, tags, item_key):
        self.posted.append(url_canonical)
        if self._post_raises is not None:
            raise self._post_raises
        return item_key

    def add_tags(self, key, tags, *, title_resolver=None):
        if self.tag_raises is not None:
            raise self.tag_raises
        self.tagged.append((key, list(tags)))
        return True

    def item_exists(self, key):  # pragma: no cover - no stale claims in these tests
        raise AssertionError("no test here reaches claim resolution")


def _capture(db: Path, zotero, title_fetcher: Callable[[str], str], message: str) -> CaptureResult:
    return capture_message(
        message=message,
        project_slug="proj",
        context=None,
        today=TODAY,
        db_path=db,
        zotero=zotero,
        title_fetcher=title_fetcher,
    )


def _fresh_db(tmp_path: Path, name: str) -> Path:
    db = tmp_path / f"{name}.db"
    init_db(db)
    return db


# --- an interrupt before the POST ---------------------------------------------


@pytest.mark.parametrize("interrupt", [cli.HookTerminated, KeyboardInterrupt])
def test_an_interrupt_before_the_post_releases_the_claim_and_stops_the_run(
    tmp_path: Path, interrupt: type[BaseException]
) -> None:
    """Cut off during the first URL's title fetch: nothing was sent, so the
    claim must be released (no row), nothing queued, the second URL never
    touched, and the interrupt must reach the caller rather than become a
    per-URL error."""
    db = _fresh_db(tmp_path, "cut")
    fetched: list[str] = []

    def fetch(url: str) -> str:
        fetched.append(url)
        raise interrupt("cut off in the title fetch")

    z = _FakeZotero()
    with pytest.raises(interrupt):
        _capture(db, z, fetch, TWO_URLS)

    assert fetched == [URL_A]
    assert z.posted == []
    assert lookup_url(db, URL_A) is None
    assert lookup_url(db, URL_B) is None
    assert retry_queue_depth(db) == 0
    # The claim links are written before any network call and survive the cut.
    assert len(claims_for_url(db, URL_A)) == 1
    assert len(claims_for_url(db, URL_B)) == 1

    # Positive control: the same message, uninterrupted, creates both items.
    ok_db = _fresh_db(tmp_path, "ok")
    ok = _FakeZotero()
    result = _capture(ok_db, ok, lambda u: "T", TWO_URLS)
    assert (result.urls_new, result.errors) == (2, [])
    assert ok.posted == [URL_A, URL_B]
    for url in (URL_A, URL_B):
        row = lookup_url(ok_db, url)
        assert row is not None and row["zotero_key"] == row["pending_key"] != ""


# --- an interrupt during the POST ---------------------------------------------


@pytest.mark.parametrize("interrupt", [cli.HookTerminated, KeyboardInterrupt])
def test_an_interrupt_during_the_post_keeps_the_claim_and_queues_it(
    tmp_path: Path, interrupt: type[BaseException]
) -> None:
    """The POST went out, so Zotero may hold the item: the claim must stand
    with its chosen key, and the URL must be queued so a drain settles it."""
    db = _fresh_db(tmp_path, "cut")
    z = _FakeZotero(post_raises=interrupt("cut off in the POST"))

    with pytest.raises(interrupt):
        _capture(db, z, lambda u: "T", TWO_URLS)

    assert z.posted == [URL_A]
    row = lookup_url(db, URL_A)
    assert row is not None
    assert row["zotero_key"] == ""
    assert len(row["pending_key"]) == 8
    assert lookup_url(db, URL_B) is None
    [entry] = retry_queue_entries(db)
    assert entry["url_canonical"] == URL_A
    assert entry["project"] == "proj"
    assert entry["seen_date"] == "2026-12-01"
    assert entry["attempts"] == 1
    assert entry["last_error"] == "interrupted after the POST was issued"

    # Positive control: an uninterrupted POST completes the claim and queues nothing.
    ok_db = _fresh_db(tmp_path, "ok")
    result = _capture(ok_db, _FakeZotero(), lambda u: "T", f"see {URL_A}")
    assert (result.urls_new, result.errors) == (1, [])
    assert retry_queue_depth(ok_db) == 0


# --- an interrupt while tagging a known item ----------------------------------


def test_an_interrupt_while_tagging_a_known_item_keeps_the_queued_sighting(
    tmp_path: Path,
) -> None:
    """Pending tags are peeked, written, then cleared. Cut off at the write,
    the queued sighting must still be there and last_seen must not move."""
    db = _fresh_db(tmp_path, "cut")
    insert_url(db, URL_A, KNOWN_KEY, date(2026, 11, 1))
    queue_pending_tags(db, URL_A, ["seen:2026-11-30"])
    z = _FakeZotero()
    z.tag_raises = KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        _capture(db, z, lambda u: "T", f"see {URL_A}")

    assert peek_pending_tags(db, URL_A) == ["seen:2026-11-30"]
    row = lookup_url(db, URL_A)
    assert row is not None and row["last_seen"] == "2026-11-01"

    # Positive control: the uninterrupted write applies the queued tag with the
    # run's own, clears the queue and advances last_seen.
    z.tag_raises = None
    result = _capture(db, z, lambda u: "T", f"see {URL_A}")
    assert (result.urls_recurring, result.errors) == (1, [])
    assert z.tagged == [
        (
            KNOWN_KEY,
            ["seen:2026-12-01", "context:general", "project:proj", "seen:2026-11-30"],
        )
    ]
    assert peek_pending_tags(db, URL_A) == []
    row = lookup_url(db, URL_A)
    assert row is not None and row["last_seen"] == "2026-12-01"


# --- the worker deadline vs. a cleanup that fails -----------------------------


@contextmanager
def _real_deadline() -> Iterator[None]:
    """Install the worker's real SIGALRM handler, as `_detach` does; disarm and
    restore it on the way out. The timer itself is started by `_slow_fetcher`."""
    previous = signal.signal(signal.SIGALRM, cli._on_deadline)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _slow_fetcher(fetched: list[str], deadline_s: float = 0.2) -> Callable[[str], str]:
    def fetch(url: str) -> str:
        fetched.append(url)
        # The deadline starts when the first fetch does, once, like the worker's
        # one alarm. Started before capture_message, it was a wall-clock budget
        # for the claim and index writes ahead of the fetch: a slow runner spent
        # it there and the alarm fired before any fetch (#167, offline CI run).
        if len(fetched) == 1:
            signal.setitimer(signal.ITIMER_REAL, deadline_s)
        # A hung title fetch, ten times the deadline. The deadline's handler
        # raises out of this sleep.
        time.sleep(2)
        return "T"

    return fetch


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "capture.py:441: a release_url that raises inside the except-BaseException "
        "cleanup replaces the worker-deadline HookTerminated with an Exception, the "
        "per-URL `except Exception` swallows it, and the run carries on past its deadline"
    ),
)
def test_a_failed_release_does_not_swallow_the_worker_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real SIGALRM through the worker's own handler, during a hung title
    fetch. If releasing the claim then fails (the index is locked by another
    session past busy_timeout), the deadline must still end the run."""
    # Positive control: with a working release the deadline ends the run, the
    # claim is released and the second URL is never touched.
    ok_db = _fresh_db(tmp_path, "ok")
    fetched: list[str] = []
    with _real_deadline(), pytest.raises(cli.HookTerminated):
        _capture(ok_db, _FakeZotero(), _slow_fetcher(fetched), TWO_URLS)
    assert fetched == [URL_A]
    assert lookup_url(ok_db, URL_A) is None

    # The defect: the release fails, and the deadline is lost with it.
    def locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(capture_mod, "release_url", locked)
    db = _fresh_db(tmp_path, "cut")
    fetched = []
    z = _FakeZotero()
    with known_defect(pytest.fail.Exception):
        with _real_deadline(), pytest.raises(cli.HookTerminated):
            _capture(db, z, _slow_fetcher(fetched), TWO_URLS)
    assert fetched == [URL_A]
    assert z.posted == []


# --- an interrupt after the POST returned, before the key was recorded --------


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "capture.py:460: an interrupt after post_webpage_item returned but before "
        "set_zotero_key committed leaves the claim pending with no retry-queue entry, "
        "so nothing settles it unless the URL is cited again"
    ),
)
def test_an_interrupt_after_the_post_returned_still_queues_the_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal handler runs between any two bytecodes, so the deadline can
    land after the POST response is in hand and before the index records it.
    The item exists in Zotero from that point on; the claim must be queued
    exactly as it is when the interrupt lands inside the POST."""
    # Positive control: cut off inside the POST, the claim is queued.
    ok_db = _fresh_db(tmp_path, "inside")
    with pytest.raises(cli.HookTerminated):
        _capture(ok_db, _FakeZotero(post_raises=cli.HookTerminated("x")), lambda u: "T", URL_A)
    assert [e["url_canonical"] for e in retry_queue_entries(ok_db)] == [URL_A]

    # The window: the POST returned, the deadline fires on entry to set_zotero_key.
    def deadline_fires(*_a, **_k):
        raise cli.HookTerminated("terminated by worker deadline 120s")

    monkeypatch.setattr(capture_mod, "set_zotero_key", deadline_fires)
    db = _fresh_db(tmp_path, "after")
    z = _FakeZotero()
    with pytest.raises(cli.HookTerminated):
        _capture(db, z, lambda u: "T", URL_A)
    assert z.posted == [URL_A]
    row = lookup_url(db, URL_A)
    assert row is not None and row["zotero_key"] == "" and len(row["pending_key"]) == 8
    with known_defect():
        assert [e["url_canonical"] for e in retry_queue_entries(db)] == [URL_A]


# --- a timed-out Zotero write -------------------------------------------------


@contextmanager
def _silent_server() -> Iterator[int]:
    """A loopback port that completes the TCP handshake and never answers."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    try:
        yield srv.getsockname()[1]
    finally:
        srv.close()


def _client(transport: httpx.BaseTransport | None = None, timeout: float = 5.0) -> ZoteroClient:
    return ZoteroClient(
        api_key="k",
        library_id="1",
        library_type="user",
        web_sources_collection_key="COLL1",
        transport=transport,
        timeout=timeout,
    )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "capture.py:573: a timeout (httpx.TimeoutException) from add_tags on a known "
        "item falls to `except Exception` as 'unexpected' and is not queued, while a "
        "5xx ZoteroError on the same call is queued; the sighting is lost"
    ),
)
def test_a_timed_out_tag_write_is_queued_like_a_failed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry queue exists so a transient failure is not lost. A 500 on the
    tag write is queued; a real read timeout on the same write must be too."""
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)

    # Positive control: a 500 on the GET that add_tags opens with is queued.
    ok_db = _fresh_db(tmp_path, "500")
    insert_url(ok_db, URL_A, KNOWN_KEY, date(2026, 11, 1))
    with _client(httpx.MockTransport(lambda req: httpx.Response(500, text="down"))) as z:
        result = _capture(ok_db, z, lambda u: "T", f"see {URL_A}")
    assert [(e.url, e.code) for e in result.errors] == [(URL_A, "zotero_error")]
    assert [e["url_canonical"] for e in retry_queue_entries(ok_db)] == [URL_A]

    # The defect, through a real socket and httpx's real read timeout.
    db = _fresh_db(tmp_path, "timeout")
    insert_url(db, URL_A, KNOWN_KEY, date(2026, 11, 1))
    with _silent_server() as port:
        monkeypatch.setenv("ZOTERO_API_BASE", f"http://127.0.0.1:{port}")
        with _client(timeout=0.3) as z:
            result = _capture(db, z, lambda u: "T", f"see {URL_A}")
    assert [e.url for e in result.errors] == [URL_A]
    assert "timed out" in result.errors[0].message
    with known_defect():
        assert [e["url_canonical"] for e in retry_queue_entries(db)] == [URL_A]


# --- the operation journal ----------------------------------------------------


def test_a_torn_tail_does_not_hide_the_next_interrupted_run(tmp_path: Path) -> None:
    """The journal's docstring names a torn final line as what an interruption
    looks like. The run AFTER that interruption must still be journalled.
    Found by this audit as a strict xfail; fixed on master by 6a26033."""
    # Positive control: on a clean journal an interrupted second run is reported.
    clean = tmp_path / "clean.db"
    with OperationJournal(clean, "prune") as first:
        first.step(target="K1", action="trash")
    second = OperationJournal(clean, "repair")
    second.__enter__()
    second.step(target="K9", action="rewrite")
    assert [(o["command"], o["steps"], o["last_target"]) for o in unfinished_operations(clean)] == [
        ("repair", 1, "K9")
    ]

    # The defect: the first run died mid-append, leaving a torn line.
    torn = tmp_path / "torn.db"
    first = OperationJournal(torn, "prune")
    first.__enter__()
    first.step(target="K1", action="trash")
    with journal_path(torn).open("a", encoding="utf-8") as fh:
        fh.write('{"event": "step", "seq": 2, "target": "K2"')
    second = OperationJournal(torn, "repair")
    second.__enter__()
    second.step(target="K9", action="rewrite")
    starts = [e["command"] for e in read_events(torn) if e["event"] == "start"]
    assert starts == ["prune", "repair"]
    assert sorted(o["command"] for o in unfinished_operations(torn)) == ["prune", "repair"]


JOURNAL_CHILD = textwrap.dedent(
    """
    import signal, sys, time
    sys.path.insert(0, {scripts!r})
    from pathlib import Path
    from zotero_capture.opjournal import OperationJournal

    signal.signal(signal.SIGINT, signal.default_int_handler)
    with OperationJournal(Path({db!r}), "prune") as j:
        j.step(target="K1", action="trash", before={{"url": "https://fixturehost.org/x"}})
        print("stepped", flush=True)
        time.sleep(30)
    """
)


def _journal_child(db: Path) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", JOURNAL_CHILD.format(scripts=SCRIPTS, db=str(db))],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "stepped", proc.stderr.read() if proc.stderr else ""
    return proc


def _wait(proc: subprocess.Popen) -> int:
    try:
        return proc.wait(timeout=20)
    except subprocess.TimeoutExpired:  # pragma: no cover - only on a hang
        proc.kill()
        pytest.fail("journal child ignored its signal")


def test_a_killed_maintenance_run_is_open_and_an_interrupted_one_is_closed(
    tmp_path: Path,
) -> None:
    """Real signals to a real process. SIGKILL runs no handler, so the run must
    read as unfinished at the step it reached; Ctrl-C (SIGINT) unwinds, so the
    run is finished and its end names the interrupt."""
    killed = tmp_path / "killed.db"
    proc = _journal_child(killed)
    proc.send_signal(signal.SIGKILL)
    assert _wait(proc) == -signal.SIGKILL
    [open_op] = unfinished_operations(killed)
    assert (open_op["command"], open_op["steps"], open_op["last_target"]) == ("prune", 1, "K1")

    interrupted = tmp_path / "interrupted.db"
    proc = _journal_child(interrupted)
    proc.send_signal(signal.SIGINT)
    # An uncaught KeyboardInterrupt re-raises SIGINT on the way out (3.8+).
    assert _wait(proc) == -signal.SIGINT
    assert unfinished_operations(interrupted) == []
    [end] = [e for e in read_events(interrupted) if e["event"] == "end"]
    assert (end["steps"], end["failed"]) == (1, "KeyboardInterrupt: ")


# --- an interrupted drain -----------------------------------------------------


def test_an_interrupted_drain_leaves_the_rest_of_the_queue_as_it_was(tmp_path: Path) -> None:
    """Ctrl-C mid-drain must stop the pass, not be counted as one bad entry:
    the entry being replayed and every one after it stay queued, unattempted."""
    urls = [f"https://fixturehost.org/q{i}" for i in range(3)]

    def queued_db(name: str) -> Path:
        db = _fresh_db(tmp_path, name)
        for i, url in enumerate(urls):
            enqueue_retry(
                db,
                url_canonical=url,
                project="proj",
                context=None,
                seen_date="2026-11-30",
                error="boom",
                now=f"2026-11-30T00:00:0{i}+00:00",
            )
        return db

    def replay_raising(db: Path, exc: BaseException):
        def replay(entry):
            url = entry["url_canonical"]
            if url == urls[1]:
                raise exc
            # A recovery the drain believes only when the index holds the item.
            insert_url(db, url, KNOWN_KEY, date(2026, 11, 30))
            return CaptureResult(urls_seen=1, urls_new=1)

        return replay

    db = queued_db("interrupted")
    with pytest.raises(KeyboardInterrupt):
        drain(db, replay=replay_raising(db, KeyboardInterrupt()))
    assert [(e["url_canonical"], e["attempts"]) for e in retry_queue_entries(db)] == [
        (urls[1], 1),
        (urls[2], 1),
    ]

    # Positive control: an ordinary exception is one bad entry, its attempt is
    # counted, and the pass goes on.
    ok_db = queued_db("ordinary")
    result = drain(ok_db, replay=replay_raising(ok_db, RuntimeError("one bad entry")))
    assert result.recovered_urls == [urls[0], urls[2]]
    assert result.still_failing_urls == [urls[1]]
    assert [(e["url_canonical"], e["attempts"]) for e in retry_queue_entries(ok_db)] == [
        (urls[1], 2)
    ]


def test_an_interrupted_drain_still_counts_the_failures_before_it(tmp_path: Path) -> None:
    """RETRY_MAX_ATTEMPTS bounds the queue only if every failed replay is
    counted. A pass cut short after one entry failed must still count it."""
    first, second = "https://fixturehost.org/q0", "https://fixturehost.org/q1"

    def queued_db(name: str) -> Path:
        db = _fresh_db(tmp_path, name)
        for i, url in enumerate((first, second)):
            enqueue_retry(
                db,
                url_canonical=url,
                project="proj",
                context=None,
                seen_date="2026-11-30",
                error="boom",
                now=f"2026-11-30T00:00:0{i}+00:00",
            )
        return db

    def replay_then(exc: BaseException):
        def replay(entry):
            if entry["url_canonical"] == first:
                raise RuntimeError("still failing")
            raise exc

        return replay

    # Positive control: uninterrupted, the first entry's failure is counted.
    ok_db = queued_db("whole")
    drain(ok_db, replay=replay_then(RuntimeError("also failing")))
    assert [(e["url_canonical"], e["attempts"]) for e in retry_queue_entries(ok_db)] == [
        (first, 2),
        (second, 2),
    ]

    # The defect: Ctrl-C on the second entry loses the first entry's count.
    db = queued_db("cut")
    with pytest.raises(KeyboardInterrupt):
        drain(db, replay=replay_then(KeyboardInterrupt()))
    with known_defect():
        assert [(e["url_canonical"], e["attempts"]) for e in retry_queue_entries(db)] == [
            (first, 2),
            (second, 1),
        ]

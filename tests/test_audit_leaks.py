"""Audit: resources left open on the success AND error paths.

Every sqlite connection, HTTP client, streamed response body and log handle the
package opens is counted here, and each test asserts the exact number still
open once the code under test has returned or raised. Nothing reaches a real
Zotero library or the network: Zotero is a fake object or an `httpx`
MockTransport, and the address guard is handed a resolver that never does DNS.

How connections are counted. `sqlite3.connect` is wrapped for the duration of
a test so every connection it returns is recorded, and the tracker keeps a
STRONG reference to each. That is deliberate: with the reference held, a
connection the code forgot to close cannot be rescued by garbage collection,
so "still open" is a fact about the code rather than about when the collector
happened to run. It also works the same on 3.11, where an unclosed connection
emits no ResourceWarning at all, and on 3.13, where it does (one test below
checks the 3.13 warning too, as a second, independent witness).

The strict xfails are real bugs, each seen failing on the current code for
the reason in its `reason=`; the fix belongs in the module named there, which
this audit does not edit.
"""

from __future__ import annotations

import ast
import contextlib
import gc
import hashlib
import ipaddress
import json
import sqlite3
import sys
import warnings
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from zotero_capture import cli, health_ledger, sqlite_cache, title_fetcher
from zotero_capture.capture import capture_message
from zotero_capture.health_cli import _log_lines
from zotero_capture.snapshot import NoRepresentation, hash_page
from zotero_capture.zotero_client import ZoteroClient, ZoteroError

# A public address, so the SSRF guard lets the request through to the
# MockTransport. Nothing ever dials it: the resolver seam returns it and the
# transport answers in-process. (RFC 5737 documentation ranges are refused by
# the guard as non-public, so they cannot stand in here.)
_PUBLIC_IP = ipaddress.ip_address("93.184.216.34")

# Bytes that sqlite refuses to open as a database. A truncated write, a file
# copied over the index by hand, or a disk error all look like this.
_NOT_A_DATABASE = b"this is not a sqlite database\n" * 64


# --- instruments -------------------------------------------------------------


def _is_open(conn: sqlite3.Connection) -> bool:
    try:
        conn.total_changes  # noqa: B018 - raises ProgrammingError once closed
    except sqlite3.ProgrammingError:
        return False
    return True


class _SqliteTracker:
    def __init__(self) -> None:
        self.opened: list[sqlite3.Connection] = []

    def mark(self) -> int:
        return len(self.opened)

    def still_open(self, since: int = 0) -> int:
        return sum(1 for c in self.opened[since:] if _is_open(c))

    def opened_since(self, since: int) -> int:
        return len(self.opened) - since


@pytest.fixture
def sqlite_tracker(monkeypatch):
    real_connect = sqlite3.connect
    tracker = _SqliteTracker()

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        tracker.opened.append(conn)
        return conn

    # Every module here calls `sqlite3.connect` through the module attribute at
    # call time, so one patch reaches all of them.
    monkeypatch.setattr(sqlite3, "connect", connect)
    yield tracker
    for conn in tracker.opened:
        with contextlib.suppress(Exception):
            conn.close()


class _ClosingTransport(httpx.MockTransport):
    """A MockTransport that counts how often its client closed it."""

    def __init__(self, handler) -> None:
        super().__init__(handler)
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class _Body(httpx.SyncByteStream):
    """A response body that counts closes and how far it was read."""

    def __init__(self, chunks) -> None:
        self._chunks = chunks
        self.closed = 0
        self.yielded = 0

    def __iter__(self):
        for chunk in self._chunks:
            self.yielded += 1
            yield chunk

    def close(self) -> None:
        self.closed += 1


def _resolve_public(_host: str):
    return [_PUBLIC_IP]


def _fresh_index(path: Path) -> Path:
    sqlite_cache.init_db(path)
    return path


# --- the index: sqlite_cache -------------------------------------------------


def test_index_connection_is_closed_when_the_index_cannot_be_opened(tmp_path, sqlite_tracker):
    # Positive control: on a healthy index, a run of the public API opens
    # connections and closes every one of them.
    good = _fresh_index(tmp_path / "good" / "url_index.db")
    mark = sqlite_tracker.mark()
    sqlite_cache.insert_url(good, "https://example.org/a", "KEY1", date(2026, 1, 2))
    assert sqlite_cache.lookup_url(good, "https://example.org/a")["zotero_key"] == "KEY1"
    assert sqlite_cache.lookup_url(good, "https://example.org/absent") is None
    assert sqlite_cache.retry_queue_depth(good) == 0
    assert sqlite_tracker.opened_since(mark) == 4
    assert sqlite_tracker.still_open() == 0

    # The defect: the same call on an index sqlite cannot read raises (rightly),
    # and leaves the connection it opened behind (wrongly). Three calls, three
    # connections, each holding a file descriptor on the bad file until the
    # garbage collector happens to reach it.
    bad = tmp_path / "bad" / "url_index.db"
    bad.parent.mkdir()
    bad.write_bytes(_NOT_A_DATABASE)
    mark = sqlite_tracker.mark()
    for _ in range(3):
        with pytest.raises(sqlite3.DatabaseError, match="file is not a database"):
            sqlite_cache.lookup_url(bad, "https://example.org/a")
    assert sqlite_tracker.opened_since(mark) == 3
    assert sqlite_tracker.still_open(mark) == 0


@pytest.mark.skipif(
    sys.version_info < (3, 13), reason="sqlite3 warns about unclosed connections from 3.13"
)
def test_the_capture_path_emits_no_unclosed_database_warning(tmp_path):
    """The 3.13 ResourceWarning as a second witness, over the hook's own path.

    No tracker here: the connections are left to the collector on purpose, so a
    leak surfaces as the warning sqlite3 itself emits on deallocation.
    """
    db = _fresh_index(tmp_path / "url_index.db")
    zotero = MagicMock()
    zotero.post_webpage_item.return_value = "NEWKEY"
    zotero.add_tags.return_value = True
    result, unclosed = _unclosed_during(
        lambda: capture_message(
            message="See https://fixturehost.org/one and https://fixturehost.org/two.",
            project_slug="home",
            context=None,
            today=date(2026, 5, 5),
            db_path=db,
            zotero=zotero,
            title_fetcher=lambda url: f"Title of {url}",
        )
    )
    assert result.urls_new == 2
    assert [e.code for e in result.errors] == []
    assert unclosed == []

    # Positive control for the instrument itself: a connection really left
    # open IS reported by the same recorder, so the empty list above is not an
    # instrument that cannot see.
    def leak() -> None:
        leaked = sqlite3.connect(db)
        del leaked

    _, unclosed = _unclosed_during(leak)
    assert len([m for m in unclosed if "unclosed database" in m]) == 1


def _unclosed_during(call):
    """(call's result, the unclosed-resource warnings emitted while it ran).

    The collector runs FIRST, outside the recording: a connection some earlier
    test left in a reference cycle is freed whenever the collector next runs,
    and with the recording window as the first collection after it, its warning
    was charged to this path. CI's second (non-root) pass of #108 failed that
    way, on a connection scripts/verify_dois.py opened in another test file.
    """
    gc.collect()
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always", ResourceWarning)
        result = call()
        gc.collect()
    return result, [str(w.message) for w in seen if issubclass(w.category, ResourceWarning)]


@pytest.mark.skipif(
    sys.version_info < (3, 13), reason="sqlite3 warns about unclosed connections from 3.13"
)
def test_the_recorder_does_not_charge_a_path_with_an_earlier_leak(tmp_path):
    """A connection leaked into a cycle BEFORE the call is not the call's.

    Seen failing with the recorder as it was (no collection before the window):
    the cycle below was reported as the no-op's unclosed database.
    """
    db = _fresh_index(tmp_path / "url_index.db")

    def leak_into_a_cycle() -> None:
        holder: dict = {"conn": sqlite3.connect(db)}
        holder["self"] = holder  # only the collector can free this

    gc.collect()
    gc.disable()  # so nothing collects the cycle before the recorder does
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            leak_into_a_cycle()
            _, unclosed = _unclosed_during(lambda: None)
    finally:
        gc.enable()
    assert unclosed == []

    # Positive control: a leak made DURING the call is still charged to it.
    gc.disable()
    try:
        _, unclosed = _unclosed_during(leak_into_a_cycle)
    finally:
        gc.enable()
    assert len([m for m in unclosed if "unclosed database" in m]) == 1


def _unclosing_connects(source: str) -> list[int]:
    """Lines where `sqlite3.connect(...)` is itself the `with` item."""
    return [
        item.context_expr.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.With)
        for item in node.items
        if isinstance(item.context_expr, ast.Call)
        and ast.unparse(item.context_expr.func) == "sqlite3.connect"
    ]


def test_no_shipped_code_uses_a_connection_as_its_own_closer():
    """The class behind verify_dois's leak, held for everything that ships.

    Test files are not scanned: a test's connection is freed when the test
    returns unless something cycles it, and the recorder above no longer
    charges one test's leak to another.
    """
    root = Path(__file__).resolve().parents[1]
    files = [p for d in ("scripts", "dev", "hooks") for p in (root / d).rglob("*.py")]
    # Positive controls: the walk reaches the code, and the scan sees the pattern
    # and passes the closing form.
    assert len(files) > 20
    assert _unclosing_connects("with sqlite3.connect(p) as conn:\n    pass\n") == [1]
    assert _unclosing_connects("with closing(sqlite3.connect(p)) as conn:\n    pass\n") == []
    found = [
        f"{p.relative_to(root)}:{line}"
        for p in files
        for line in _unclosing_connects(p.read_text())
    ]
    assert found == []


def test_capture_closes_every_connection_on_success_and_on_a_failed_post(tmp_path, sqlite_tracker):
    db = _fresh_index(tmp_path / "url_index.db")
    zotero = MagicMock()
    zotero.post_webpage_item.return_value = "NEWKEY"
    zotero.add_tags.return_value = True

    mark = sqlite_tracker.mark()
    ok = capture_message(
        message="See https://fixturehost.org/ok for details.",
        project_slug="home",
        context=None,
        today=date(2026, 5, 5),
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda url: f"Title of {url}",
    )
    assert (ok.urls_new, [e.code for e in ok.errors]) == (1, [])
    assert sqlite_tracker.opened_since(mark) > 0
    assert sqlite_tracker.still_open(mark) == 0

    # Error path: the POST fails, the per-URL loop records it and goes on, and
    # queues the URL for retry -- through connections that must close too.
    zotero.post_webpage_item.side_effect = ZoteroError("POST /items failed: 500 boom")
    mark = sqlite_tracker.mark()
    failed = capture_message(
        message="See https://fixturehost.org/fails for details.",
        project_slug="home",
        context=None,
        today=date(2026, 5, 5),
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda url: f"Title of {url}",
    )
    assert failed.urls_new == 0
    assert [(e.url, e.code) for e in failed.errors] == [
        ("https://fixturehost.org/fails", "zotero_error")
    ]
    assert sqlite_tracker.opened_since(mark) > 0
    assert sqlite_tracker.still_open(mark) == 0
    assert sqlite_cache.retry_queue_depth(db) == 1


# --- the health ledger -------------------------------------------------------


def test_ledger_connection_is_closed_when_health_db_cannot_be_opened(tmp_path, sqlite_tracker):
    # Positive control: a healthy ledger, written and read, closes everything.
    good = tmp_path / "good" / "health.db"
    health_ledger.open_incident(
        good, incident_id="I1", url=None, root="/r", pinned_root=None, kind="stale", ts="t"
    )
    assert health_ledger.count_open(good) == 1
    assert sqlite_tracker.still_open() == 0

    bad = tmp_path / "bad" / "health.db"
    bad.parent.mkdir()
    bad.write_bytes(_NOT_A_DATABASE)
    mark = sqlite_tracker.mark()
    with pytest.raises(sqlite3.DatabaseError, match="file is not a database"):
        health_ledger.open_incident(
            bad, incident_id="I2", url=None, root="/r", pinned_root=None, kind="stale", ts="t"
        )
    assert sqlite_tracker.opened_since(mark) == 1
    assert sqlite_tracker.still_open(mark) == 0


def test_ledger_readers_close_their_connection_when_the_query_fails(tmp_path, sqlite_tracker):
    """A ledger file that exists but holds no `incidents` table.

    Each reader opens with create=False (no schema), so the query is what
    raises, and that is inside the try/finally that closes it.
    """
    good = tmp_path / "good.db"
    health_ledger.open_incident(
        good, incident_id="I1", url="https://e.org/", root="/r", pinned_root=None, kind="k", ts="t"
    )
    assert health_ledger.open_incidents(good)[0]["incident_id"] == "I1"
    assert health_ledger.acknowledge(good, ["I1"], now="n") == ["I1"]
    assert sqlite_tracker.still_open() == 0

    empty = tmp_path / "empty.db"
    with closing(sqlite3.connect(empty)) as conn:
        conn.execute("CREATE TABLE unrelated (x)")
    readers = [
        lambda: health_ledger.count_open(empty),
        lambda: health_ledger.open_incidents(empty, limit=5),
        lambda: health_ledger.roots_recorded(empty),
        lambda: health_ledger.acknowledge(empty, ["I1"]),
        lambda: health_ledger.acknowledge_all(empty),
    ]
    mark = sqlite_tracker.mark()
    for read in readers:
        with pytest.raises(sqlite3.OperationalError, match="no such table: incidents"):
            read()
    assert sqlite_tracker.opened_since(mark) == 5
    assert sqlite_tracker.still_open(mark) == 0


# --- maintenance scripts -----------------------------------------------------


class _TrashingZotero:
    def __init__(self) -> None:
        self.trashed: list[str] = []
        self.patched: list[tuple[str, str]] = []

    def trash_item(self, key: str, *, expect_url: str | None = None) -> bool:
        self.trashed.append(key)
        return True

    def _patch_item_url(self, key: str, url: str, *, expect_url: str | None = None) -> bool:
        self.patched.append((key, url))
        return True

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


def _script_harness(monkeypatch, module, db: Path, zotero: _TrashingZotero) -> None:
    config = SimpleNamespace(
        db_path=db, library_type="group", library_id="1", collection_key="COLL"
    )
    monkeypatch.setattr(module, "load_config", lambda: config)
    monkeypatch.setattr(module, "build_client", lambda *_a, **_k: zotero)
    monkeypatch.setattr(module, "require_identity", lambda *_a, **_k: None)
    monkeypatch.setattr(module, "configure_cli_logging", lambda: None)


def _insert_row(db: Path, url: str, key: str) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
            " VALUES (?, ?, '2026-01-01', '2026-01-01')",
            (url, key),
        )


def _index_urls(db: Path) -> list[str]:
    with closing(sqlite3.connect(db)) as conn:
        return [r[0] for r in conn.execute("SELECT url_canonical FROM url_index ORDER BY 1")]


def test_retire_rows_apply_closes_its_connections(tmp_path, monkeypatch, sqlite_tracker, capsys):
    import retire_rows

    db = _fresh_index(tmp_path / "url_index.db")
    _insert_row(db, "https://files.rcsb.org/download/{ID}.pdb", "JUNKKEY1")
    _insert_row(db, "https://example.org.uk/real", "GOODKEY1")
    zotero = _TrashingZotero()
    _script_harness(monkeypatch, retire_rows, db, zotero)

    mark = sqlite_tracker.mark()
    assert retire_rows.main(["--apply", "--db-path", str(db)]) == 0

    # Positive control: the retirement itself happened, exactly.
    assert zotero.trashed == ["JUNKKEY1"]
    assert _index_urls(db) == ["https://example.org.uk/real"]
    assert (
        "trashed 1, rows dropped without an item 0, skipped 0, failed 0" in capsys.readouterr().out
    )

    # The defect: init_db and the plan read close theirs; the two per-row
    # connections of apply_retire (journal read, compare-and-delete) do not.
    assert sqlite_tracker.still_open(mark) == 0


def test_repair_urls_apply_closes_its_connections(tmp_path, monkeypatch, sqlite_tracker, capsys):
    """The sibling script wraps the same factory in `closing`, and leaks nothing.

    This is the control for the retire test above: same harness, same kind of
    injected `connect`, the only difference being the `closing(...)` wrapper.
    """
    import repair_urls

    db = _fresh_index(tmp_path / "url_index.db")
    _insert_row(db, "https://example.org/paper**", "K1")
    zotero = _TrashingZotero()
    _script_harness(monkeypatch, repair_urls, db, zotero)

    mark = sqlite_tracker.mark()
    assert repair_urls.main(["--apply", "--db-path", str(db)]) == 0
    assert zotero.patched == [("K1", "https://example.org/paper")]
    assert _index_urls(db) == ["https://example.org/paper"]
    assert "applied: {'rewrite': 1, 'merge': 0, 'skip': 0, 'failed': 0}" in capsys.readouterr().out
    assert sqlite_tracker.opened_since(mark) > 2
    assert sqlite_tracker.still_open(mark) == 0


def test_verify_dois_closes_the_index_connection(tmp_path, monkeypatch, sqlite_tracker, capsys):
    """Regression: verify_dois read the index under `with sqlite3.connect(...)`,
    which commits but never closes, so the connection outlived the read until the
    collector reached it (inside another test's recording window, in #108's CI).
    """
    import verify_dois

    db = _fresh_index(tmp_path / "url_index.db")
    _insert_row(db, "https://doi.org/10.1000/xyz123", "D1")
    _insert_row(db, "https://example.org/not-a-doi", "N1")
    monkeypatch.setattr(verify_dois, "load_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(verify_dois, "configure_cli_logging", lambda: None)
    monkeypatch.setattr(sys, "argv", ["verify_dois.py", "--dry-run"])

    mark = sqlite_tracker.mark()
    assert verify_dois.main() == 0
    out = capsys.readouterr().out
    # Positive control: the read itself is right.
    assert "library rows : 2\n" in out
    assert "DOIs found   : 1\n" in out
    assert sqlite_tracker.opened_since(mark) == 1
    assert sqlite_tracker.still_open(mark) == 0


# --- HTTP: the title fetcher's own client ------------------------------------


@pytest.fixture
def owned_fetch_client(monkeypatch):
    """Route the client fetch_title builds for itself through a counting transport."""
    holder: dict[str, object] = {}
    real_build = title_fetcher.build_fetch_client

    def install(handler):
        transport = _ClosingTransport(handler)
        holder["transport"] = transport

        def build(**kwargs):
            return real_build(transport=transport, resolve=_resolve_public, **kwargs)

        monkeypatch.setattr(title_fetcher, "build_fetch_client", build)
        return transport

    return install


def test_fetch_title_closes_its_client_and_body_after_an_early_stop(owned_fetch_client):
    """A title found, then the read cut short at the scan budget: both closed."""

    def endless():
        yield b"<html><head><title>Real Title</title></head><body>"
        while True:
            yield b"<p>" + b"plenty of prose here " * 50 + b"</p>"

    body = _Body(endless())
    transport = owned_fetch_client(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, stream=body)
    )
    assert title_fetcher.fetch_title("https://example.org/article") == "Real Title"
    # The body was abandoned mid-stream, not drained: the endless generator
    # proves the loop broke, and the close proves the connection was released.
    assert body.yielded > 1
    assert body.closed == 1
    assert transport.closed == 1


def test_fetch_title_closes_its_client_and_body_when_the_read_fails(owned_fetch_client):
    def breaks():
        yield b"<html><head><title>Cut"
        raise httpx.ReadError("connection reset mid-body")

    body = _Body(breaks())
    transport = owned_fetch_client(
        lambda req: httpx.Response(200, headers={"content-type": "text/html"}, stream=body)
    )
    url = "https://example.org/broken"
    # The URL back is the contract's "no title" sentinel.
    assert title_fetcher.fetch_title(url) == url
    assert body.closed == 1
    assert transport.closed == 1


def test_fetch_title_closes_its_client_when_the_guard_refuses(monkeypatch):
    """Refused before any request: the client it built is still closed."""
    real_build = title_fetcher.build_fetch_client
    transport = _ClosingTransport(lambda req: httpx.Response(200))

    def build(**kwargs):
        return real_build(
            transport=transport, resolve=lambda h: [ipaddress.ip_address("10.0.0.5")], **kwargs
        )

    monkeypatch.setattr(title_fetcher, "build_fetch_client", build)
    url = "https://intranet.example.org/page"
    assert title_fetcher.fetch_title(url) == url
    assert transport.closed == 1

    # Positive control with the same seam: a public address gets its title.
    transport_ok = _ClosingTransport(
        lambda req: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html><head><title>Fine</title></head><body>"
            + b"<p>words and more words</p>" * 400
            + b"</body></html>",
        )
    )

    def build_ok(**kwargs):
        return real_build(transport=transport_ok, resolve=_resolve_public, **kwargs)

    monkeypatch.setattr(title_fetcher, "build_fetch_client", build_ok)
    assert title_fetcher.fetch_title("https://example.org/fine") == "Fine"
    assert transport_ok.closed == 1


def test_fetch_title_leaves_a_borrowed_client_open():
    """The caller owns a client it passes in; closing it would break the batch."""
    transport = _ClosingTransport(
        lambda req: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html><head><title>Shared</title></head><body>"
            + b"<p>a sentence of prose</p>" * 400
            + b"</body></html>",
        )
    )
    client = title_fetcher.build_fetch_client(transport=transport, resolve=_resolve_public)
    try:
        assert title_fetcher.fetch_title("https://example.org/1", client=client) == "Shared"
        assert title_fetcher.fetch_title("https://example.org/2", client=client) == "Shared"
        assert transport.closed == 0
    finally:
        client.close()
    assert transport.closed == 1


# --- HTTP: snapshot's streamed hash ------------------------------------------


def test_hash_page_closes_the_body_on_success_on_an_error_status_and_on_no_content():
    bodies: list[_Body] = []
    statuses = iter([200, 404, 204])
    page = b"<html><body><p>The resource itself.</p></body></html>"

    def handler(request):
        body = _Body([page])
        bodies.append(body)
        return httpx.Response(next(statuses), headers={"content-type": "text/html"}, stream=body)

    transport = _ClosingTransport(handler)
    client = title_fetcher.build_fetch_client(transport=transport, resolve=_resolve_public)
    with client:
        read = hash_page("https://example.org/doc", client=client)
        assert read.digest == hashlib.sha256(page).hexdigest()
        assert (read.covers_bytes, read.complete) == (len(page), True)

        with pytest.raises(httpx.HTTPStatusError, match="404 Not Found"):
            hash_page("https://example.org/gone", client=client)

        with pytest.raises(NoRepresentation, match="answered 204"):
            hash_page("https://example.org/empty", client=client)

    assert [b.closed for b in bodies] == [1, 1, 1]
    assert transport.closed == 1


# --- HTTP: the Zotero client -------------------------------------------------


def test_zotero_client_closes_its_transport_when_the_body_raises():
    transport = _ClosingTransport(lambda req: httpx.Response(404))
    with ZoteroClient(
        api_key="k", library_id="1", web_sources_collection_key="C", transport=transport
    ) as z:
        assert z.item_exists("ABCD1234") is False
    assert transport.closed == 1

    transport = _ClosingTransport(lambda req: httpx.Response(404))
    with pytest.raises(RuntimeError, match="body failed"):
        with ZoteroClient(
            api_key="k", library_id="1", web_sources_collection_key="C", transport=transport
        ):
            raise RuntimeError("body failed")
    assert transport.closed == 1


def test_cli_main_closes_the_zotero_client_on_every_exit(tmp_path, monkeypatch):
    """Normal return, an ordinary failure, and the hook's own termination."""
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "configure_hook_logging", lambda: None)
    monkeypatch.setattr(cli, "install_termination_handler", lambda: None)
    monkeypatch.setattr(
        cli,
        "load_config",
        lambda: cli.Config(
            api_key="k",
            library_id="1",
            library_type="group",
            collection_key="COLL",
            state_dir=tmp_path,
        ),
    )
    transports: list[_ClosingTransport] = []

    def build_client(config, *, timeout=None):
        transport = _ClosingTransport(lambda req: httpx.Response(500))
        transports.append(transport)
        return ZoteroClient(
            api_key=config.api_key,
            library_id=config.library_id,
            web_sources_collection_key=config.collection_key,
            transport=transport,
        )

    monkeypatch.setattr(cli, "build_client", build_client)
    outcomes = [
        None,
        RuntimeError("capture blew up"),
        cli.HookTerminated("terminated by signal 15"),
    ]
    for outcome in outcomes:

        def run_capture(**_kwargs):
            if outcome is not None:
                raise outcome

        monkeypatch.setattr(cli, "run_capture", run_capture)
        assert cli.main(["--message", "nothing", "--project", "p"]) == 0

    assert [t.closed for t in transports] == [1, 1, 1]
    events = [
        json.loads(line)["event"] for line in (tmp_path / "capture.log").read_text().splitlines()
    ]
    assert events == ["capture-bootstrap-error", "hook-terminated"]


# --- the health CLI's log reader ---------------------------------------------


def test_log_lines_closes_the_handle_when_the_reader_raises(tmp_path):
    (tmp_path / "capture.log").write_text("first\nsecond\n")
    with _log_lines(tmp_path) as lines:
        handle = lines
        assert list(lines) == ["first\n", "second\n"]
    assert handle.closed is True

    with pytest.raises(ValueError, match="evaluator failed"):
        with _log_lines(tmp_path) as lines:
            handle = lines
            assert next(lines) == "first\n"
            raise ValueError("evaluator failed")
    assert handle.closed is True

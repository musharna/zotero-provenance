"""scripts/rebuild_index.py: an index that lost its history gets it back from the collection.

The collection is served by a real HTTP server on localhost and the script runs as
its own process, so the paging, the read-only open and the exit codes are the real ones.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from contextlib import closing
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

import rebuild_index
from conftest import PLUGIN_ROOT, clean_env
from zotero_capture.capture import capture_message
from zotero_capture.sqlite_cache import (
    FoundRow,
    _connect,
    insert_found_rows,
    insert_url,
    lookup_url,
    reserve_url,
    row_for_url,
    rows_needing_hash,
)
from zotero_capture.zotero_client import ZoteroClient

HASH = "ab" * 32


def _item(key: str, url: str, *seen: str, extra: str = "", added: str = "2026-05-09") -> dict:
    tags = [{"tag": f"seen:{d}"} for d in seen] + [{"tag": "context:general"}]
    data = {"key": key, "url": url, "title": "t", "tags": tags, "extra": extra}
    return {"key": key, "version": 1, "data": {**data, "dateAdded": f"{added}T03:00:00Z"}}


@pytest.fixture
def library():
    """A Zotero collection on localhost: `.items` is served, `.methods` is what was asked."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            server.methods.append(self.command)
            q = parse_qs(urlsplit(self.path).query)
            start, limit = int(q["start"][0]), int(q["limit"][0])
            body = json.dumps(server.items[start : start + limit]).encode()
            self.send_response(503 if start >= server.fail_from else 200)
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_PATCH = do_DELETE = do_PUT = do_GET

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.items, server.methods, server.fail_from = [], [], 10**9
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def run(tmp_path: Path, library):
    def go(*argv: str, collection: str = "COLL") -> subprocess.CompletedProcess:
        env = {
            **clean_env(tmp_path),
            "ZOTERO_API_KEY": "k",
            "ZOTERO_LIBRARY_ID": "1",
            "ZOTERO_WEBSOURCES_COLLECTION_KEY": collection,
            "ZOTERO_API_BASE": f"http://127.0.0.1:{library.server_port}",
        }
        script = str(PLUGIN_ROOT / "scripts" / "rebuild_index.py")
        return subprocess.run(
            [sys.executable, script, *argv], env=env, capture_output=True, text=True, timeout=60
        )

    go.db = tmp_path / "url_index.db"
    return go


def test_a_lost_index_is_rebuilt_from_every_page_of_the_collection(run, library) -> None:
    library.items = [
        _item(
            f"AAAA{i:04d}".replace("0", "Z").replace("1", "Y"), f"https://a.org/{i}", "2026-06-01"
        )
        for i in range(250)
    ]
    dry = run()
    assert (dry.returncode, dry.stderr) == (0, "")
    assert "   250  to add (0 with a page hash)" in dry.stdout
    assert not run.db.exists(), "a dry run created the index"

    done = run("--apply")
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout.endswith("added: 250\n")
    assert lookup_url(run.db, "https://a.org/249")["zotero_key"] == library.items[249]["key"]
    assert run("--apply").stdout.endswith("added: 0\n")
    assert set(library.methods) == {"GET"}


def test_a_rebuilt_row_holds_the_dates_and_the_hash_its_item_records(run, library) -> None:
    library.items = [
        _item(
            "AAAAAAAA",
            "https://a.org/x",
            "2026-08-02",
            "2026-05-10",
            extra=f"my note\nContent-SHA256: {HASH}",
        ),
        _item("BBBBBBBB", "https://b.org/x", added="2026-07-04", extra="Content-SHA256: torn"),
    ]
    assert run("--apply").returncode == 0
    row = row_for_url(run.db, "https://a.org/x")
    assert (row["first_seen"], row["last_seen"]) == ("2026-05-10", "2026-08-02")
    assert (row["content_hash"], row["hash_bytes"]) == (HASH, -1)
    bare = row_for_url(run.db, "https://b.org/x")
    assert (bare["first_seen"], bare["last_seen"]) == ("2026-07-04", "2026-07-04")
    # A hashing pass reads the row without one and leaves the recorded hash alone.
    assert [r["url_canonical"] for r in rows_needing_hash(run.db)] == ["https://b.org/x"]


def test_existing_rows_win_and_the_older_of_two_items_gets_a_missing_row(run, library) -> None:
    insert_url(run.db, "https://a.org/known", "NEWERKEY", date(2026, 12, 1))
    reserve_url(run.db, "https://a.org/posting", date(2026, 12, 1), pending_key="PENDKEYS")
    before = (
        row_for_url(run.db, "https://a.org/known"),
        row_for_url(run.db, "https://a.org/posting"),
    )
    library.items = [
        _item("NEWERKEY", "https://a.org/known", "2026-12-01"),
        _item("ELDERKEY", "https://a.org/known", "2026-05-01"),
        _item("PENDKEYS", "https://a.org/posting", "2026-12-01"),
        _item("AAAAAAAA", "https://a.org/twice", "2026-09-01"),
        _item("ZZZZZZZZ", "https://a.org/twice/", "2026-06-01"),
        _item("CCCCCCCC", ""),
        _item("DDDDDDDD", "http://localhost:3000/x"),
    ]
    done = run("--apply")
    assert done.stdout == (
        "index rows: 2    collection items: 7\n"
        "     2  already indexed\n"
        "     1  to add (0 with a page hash)\n"
        "     2  second items for a link that has a row; left alone\n"
        "     2  without a link capture would store; left alone\n"
        "\nadded: 1\n"
    )
    after = row_for_url(run.db, "https://a.org/known"), row_for_url(run.db, "https://a.org/posting")
    assert after == before
    assert lookup_url(run.db, "https://a.org/twice")["zotero_key"] == "ZZZZZZZZ"


def test_an_index_of_another_collection_is_refused(run, library) -> None:
    library.items = [_item("AAAAAAAA", "https://a.org/x", "2026-06-01")]
    assert run("--apply").returncode == 0
    library.items = [_item("BBBBBBBB", "https://b.org/x", "2026-06-01")]
    other = run("--apply", collection="OTHER")
    assert other.returncode == 2
    assert "refusing to apply" in other.stderr and "rebuild_index.py --apply" in other.stderr
    assert lookup_url(run.db, "https://b.org/x") is None
    # Positive control: the collection the index belongs to is accepted.
    assert run("--apply").returncode == 0
    assert lookup_url(run.db, "https://b.org/x")["zotero_key"] == "BBBBBBBB"


def test_a_listing_that_breaks_off_adds_nothing(run, library) -> None:
    library.items = [_item("AAAAAAAA", f"https://a.org/{i}", "2026-06-01") for i in range(150)]
    library.fail_from = 100
    broken = run("--apply")
    assert broken.returncode == 1 and "503" in broken.stderr
    assert not run.db.exists()
    library.fail_from = 10**9
    assert run("--apply").returncode == 0


def test_a_row_claimed_while_the_collection_was_read_is_kept(tmp_db: Path) -> None:
    insert_url(tmp_db, "https://a.org/x", "CAPTURED", date(2026, 12, 1))
    rows = [
        FoundRow("https://a.org/x", "OLDERKEY", "2026-05-01", "2026-05-01", ""),
        FoundRow("https://a.org/y", "OTHERKEY", "2026-05-01", "2026-05-01", ""),
    ]
    assert insert_found_rows(tmp_db, rows) == 1
    assert lookup_url(tmp_db, "https://a.org/x")["zotero_key"] == "CAPTURED"
    assert lookup_url(tmp_db, "https://a.org/y")["zotero_key"] == "OTHERKEY"


def test_citing_an_old_source_after_a_rebuild_tags_its_item(tmp_db: Path) -> None:
    """The defect itself: on the emptied index the same citation POSTs a second item."""
    old = _item("AAAAAAAA", "https://a.org/old", "2026-05-10")
    asked: list[str] = []

    def zotero(request: httpx.Request) -> httpx.Response:
        asked.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=old, headers={"Last-Modified-Version": "1"})
        if request.method == "POST":
            return httpx.Response(200, json={"successful": {"0": json.loads(request.content)[0]}})
        return httpx.Response(204)

    def cite(db: Path):
        asked.clear()
        with ZoteroClient(
            api_key="k",
            library_id="1",
            library_type="group",
            web_sources_collection_key="COLL",
            transport=httpx.MockTransport(zotero),
        ) as client:
            return capture_message(
                message="See https://a.org/old for this.",
                project_slug="p",
                context=None,
                today=date(2026, 12, 1),
                now=datetime(2026, 12, 1, tzinfo=timezone.utc),
                db_path=db,
                zotero=client,
                title_fetcher=lambda url: "T",
                origin="assistant",
            )

    empty = tmp_db.parent / "empty.db"
    assert (cite(empty).urls_new, "POST" in asked) == (1, True)

    add, _ = rebuild_index.plan([], [old])
    insert_found_rows(tmp_db, add)
    result = cite(tmp_db)
    assert (result.urls_new, result.urls_recurring, asked) == (0, 1, ["GET", "PATCH"])
    with closing(_connect(tmp_db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM url_index").fetchone()[0] == 1

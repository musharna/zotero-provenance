"""End-to-end audit: the public entry points, driven across module boundaries.

Each test calls a real entry point -- `zotero_capture.cli.main` (the
`zotero-capture` console script), `zotero_capture.health_cli.main`
(`zotero-capture-health`), or the `main()` of a maintenance script under
scripts/ -- and checks what it really did: the HTTP requests that reached a
stand-in Zotero server over a real socket, the rows in the real SQLite index,
the lines in the real capture log, and what the caller sees on stdout, stderr
and in the exit status. One test runs the CLI as a separate process.

What is NOT real, and why:

  * The Zotero API is a local HTTP server (`FakeZotero`). No test can write to
    a real library: every ZOTERO_* variable is replaced, HOME, the plugin
    registry and the state directory are inside tmp_path, and the API base is
    127.0.0.1.
  * The page-title fetch is a deterministic table, except in the subprocess
    test. The real fetcher refuses loopback addresses by design (the SSRF
    guard), so it cannot be pointed at a local server.

Tests marked `xfail(strict=True, raises=KnownDefect)` reproduce a bug in the
code as it stands; each reason names it, and only the statement that shows the
bug runs inside `known_defect()` (test_xfail_discipline.py holds that). Strict,
so the day the bug is fixed the test turns red and has to be promoted to an
ordinary regression test, as three already were when master fixed them. Each xfail also holds a
positive control that passes today, outside its `known_defect()` block.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from conftest import PLUGIN_ROOT, KnownDefect, clean_env, known_defect

import zotero_capture.capture as cap
import zotero_capture.cli as cli
import zotero_capture.registry as registry
from zotero_capture import __version__, health_cli
from zotero_capture.sqlite_cache import (
    enqueue_retry,
    init_db,
    lookup_url,
    reserve_url,
    retry_queue_entries,
)
from zotero_capture.url_processing import extract_urls

LIB = "4242"
COLL = "COLLAUD1"
TODAY = date.today()

# A host that canonicalisation keeps and exclusion does not drop. Nothing is
# fetched from it in-process: the title fetcher is a table in those tests.
HOST = "zp-audit.fixturehost.org"
PAPER = f"https://{HOST}/paper"
OTHER = f"https://{HOST}/other"


# --- a stand-in Zotero server ------------------------------------------------


class _State:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str, Any]] = []
        self.lock = threading.Lock()
        # Status codes to answer the next POSTs with, consumed in order.
        self.post_failures: list[int] = []


class _Handler(BaseHTTPRequestHandler):
    """The slice of the Zotero Web API v3 the plugin uses, with versioning."""

    state: _State  # bound per server by FakeZotero

    def log_message(self, format, *args):  # noqa: A002 - silence the test log
        pass

    def _body(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length)) if length else None

    def _send(self, code: int, payload: Any = None, headers: dict | None = None) -> None:
        raw = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _route(self) -> tuple[list[str], dict[str, list[str]]] | None:
        """The path below /users/LIB, or None (answered 403) for any other library."""
        parts = urlsplit(self.path)
        segs = [s for s in parts.path.split("/") if s]
        if segs[:2] != ["users", LIB]:
            self.state.requests.append(("FOREIGN", self.path, None))
            self._send(403, {"error": "this key cannot reach that library"})
            return None
        return segs[2:], parse_qs(parts.query)

    def do_GET(self) -> None:  # noqa: N802
        st = self.state
        route = self._route()
        if route is None:
            return
        segs, query = route
        start = int(query.get("start", ["0"])[0])
        limit = int(query.get("limit", ["100"])[0])
        with st.lock:
            st.requests.append(("GET", self.path, None))
            if segs[:1] == ["items"] and len(segs) == 2:
                item = st.items.get(segs[1])
                if item is None:
                    return self._send(404, {"error": "not found"})
                return self._send(200, item, {"Last-Modified-Version": str(item["version"])})
            if segs == ["items"]:
                # The library listing, as the real API answers a key-less GET.
                tag = query.get("tag", [None])[0]
                hits = [
                    i
                    for i in st.items.values()
                    if tag is None or any(t["tag"] == tag for t in i["data"]["tags"])
                ]
                return self._send(200, hits[start : start + limit])
            if segs[:1] == ["collections"] and segs[2:] == ["items", "top"]:
                hits = [i for i in st.items.values() if segs[1] in i["data"]["collections"]]
                return self._send(200, hits[start : start + limit])
        self._send(400, {"error": f"unrouted GET {self.path}"})

    def do_POST(self) -> None:  # noqa: N802
        st = self.state
        route = self._route()
        if route is None:
            return
        segs = route[0]
        body = self._body()
        with st.lock:
            st.requests.append(("POST", self.path, body))
            if st.post_failures:
                return self._send(st.post_failures.pop(0), {"error": "injected"})
            assert segs == ["items"], self.path
            entry = dict(body[0])
            key = entry["key"]
            st.items[key] = {"key": key, "version": 1, "data": {**entry, "version": 1}}
            return self._send(200, {"successful": {"0": {"key": key}}, "failed": {}})

    def do_PATCH(self) -> None:  # noqa: N802
        st = self.state
        route = self._route()
        if route is None:
            return
        segs = route[0]
        body = self._body()
        with st.lock:
            st.requests.append(("PATCH", self.path, body))
            item = st.items.get(segs[1])
            if item is None:
                return self._send(404, {"error": "not found"})
            expected = self.headers.get("If-Unmodified-Since-Version")
            if expected is not None and int(expected) != item["version"]:
                return self._send(412, {"error": "version moved"})
            item["version"] += 1
            item["data"].update(body)
            item["data"]["version"] = item["version"]
            return self._send(204)


class FakeZotero:
    def __init__(self) -> None:
        self.state = _State()
        handler = type("H", (_Handler,), {"state": self.state})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        # A short poll so shutdown() does not cost half a second per test.
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def calls(self, method: str) -> list[tuple[str, str, Any]]:
        return [r for r in self.state.requests if r[0] == method]

    def posted(self) -> list[dict[str, Any]]:
        """Every item body POSTed, in order, including refused ones."""
        return [body[0] for _, _, body in self.calls("POST")]

    def seed(self, key: str, url: str, *, title: str, tags: list[str]) -> None:
        self.state.items[key] = {
            "key": key,
            "version": 5,
            "data": {
                "key": key,
                "version": 5,
                "itemType": "webpage",
                "url": url,
                "title": title,
                "tags": [{"tag": t} for t in tags],
                "collections": [COLL],
            },
        }

    def tags_of(self, key: str) -> set[str]:
        return {t["tag"] for t in self.state.items[key]["data"]["tags"]}


@pytest.fixture
def zotero():
    fz = FakeZotero()
    fz.thread.start()
    yield fz
    fz.server.shutdown()
    fz.server.server_close()


@pytest.fixture
def env(tmp_path: Path, monkeypatch, zotero: FakeZotero) -> Path:
    """A process environment that can reach only the fake server.

    Every ZOTERO_* variable from the machine running the suite is dropped
    first, so a developer's live credentials cannot reach any entry point. The
    plugin registry is pinned to THIS checkout, so a capture from here is a
    healthy write rather than an integrity incident. Returns the state dir.
    """
    for name in [k for k in os.environ if k.startswith("ZOTERO_")]:
        monkeypatch.delenv(name)
    state = tmp_path / "state"
    home = tmp_path / "home"
    home.mkdir()
    reg = tmp_path / "installed_plugins.json"
    reg.write_text(
        json.dumps(
            {
                "plugins": {
                    "zotero-provenance@audit": [
                        {"installPath": str(PLUGIN_ROOT), "lastUpdated": "2026-12-01T00:00:00Z"}
                    ]
                }
            }
        )
    )
    monkeypatch.setattr(registry, "REGISTRY_PATH", reg)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv("ZOTERO_API_BASE", zotero.base)
    monkeypatch.setenv("ZOTERO_API_KEY", "audit-test-key")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", LIB)
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "user")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", COLL)
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(state))
    monkeypatch.setenv("ZOTERO_SECRETS_FILE", str(tmp_path / "no-such-secrets.env"))
    return state


@pytest.fixture(autouse=True)
def _restore_package_logging():
    """The CLIs attach a stderr handler to the package logger; undo it per test.

    Left in place, the handler keeps a reference to the previous test's
    captured stderr, which pytest has closed, and every later log line becomes
    a 'Logging error' traceback.
    """
    logger = logging.getLogger("zotero_capture")
    handlers, level = list(logger.handlers), logger.level
    yield
    logger.handlers[:] = handlers
    logger.setLevel(level)


def _titles(mapping: dict[str, str]):
    """A title fetcher that answers from a table and, like the real one, falls back to the URL."""

    def fetch(url: str, *args, **kwargs) -> str:
        return mapping.get(url, url)

    return fetch


def _on_day(monkeypatch, day: date) -> None:
    """Make the capture CLI believe today is `day`."""

    class _Day(date):
        @classmethod
        def today(cls):  # type: ignore[override]
            return day

    monkeypatch.setattr(cli, "date", _Day)


def _log_records(state: Path) -> list[dict]:
    path = state / "capture.log"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.startswith("{")]


def _captures(state: Path) -> list[dict]:
    """Only the per-capture lines (not bootstrap events)."""
    return [r for r in _log_records(state) if "urls_seen" in r]


def _load_script(name: str):
    """Import one of the maintenance scripts under scripts/ as a module."""
    path = PLUGIN_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_audit_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_script(monkeypatch, module, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", [f"{module.__name__}.py", *argv])
    return module.main()


def _queue(state: Path, url: str, *, seen: str = "2026-11-02", project: str = "thesis") -> None:
    db = state / "url_index.db"
    init_db(db)
    assert enqueue_retry(
        db,
        url_canonical=url,
        project=project,
        context="lit-review",
        seen_date=seen,
        error="POST /items failed: 503",
        now="2026-11-02T10:00:00+00:00",
    )


def _age_claims(state: Path, *, minutes: int) -> None:
    """Move every open claim `minutes` into the past: the clock passing, not a shortcut.

    A claim younger than capture.STALE_CLAIM_S is left alone on purpose, so a
    drain run straight after the failure would (correctly) defer. Aging the
    stamp is what a later drain run would see.
    """
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    with sqlite3.connect(state / "url_index.db") as conn:
        conn.execute("UPDATE url_index SET claimed_at = ? WHERE zotero_key = ''", (stamp,))
    conn.close()


def _index_rows(state: Path) -> dict[str, str]:
    with sqlite3.connect(state / "url_index.db") as conn:
        rows = dict(conn.execute("SELECT url_canonical, zotero_key FROM url_index").fetchall())
    conn.close()
    return rows


# --- capture: `zotero-capture --message` --------------------------------------


def test_capture_files_each_distinct_cited_source_once_with_exact_provenance(
    env, zotero, monkeypatch
):
    monkeypatch.setattr(cli, "fetch_title", _titles({PAPER: "Attention, Revisited"}))
    _on_day(monkeypatch, date(2026, 12, 3))
    message = (
        f"The method follows [the paper](https://{HOST}/paper?utm_source=feed#method). "
        f"See also https://{HOST.upper()}/paper and {OTHER} for the counter-argument. "
        "The admin page http://localhost:8080/admin is not a source."
    )

    rc = cli.main(["--message", message, "--project", "thesis", "--context", "lit-review"])

    assert rc == 0
    posted = zotero.posted()
    # Three spellings of two sources, plus one excluded: exactly two items.
    assert [p["url"] for p in posted] == [PAPER, OTHER]
    paper, other = posted
    assert paper["title"] == "Attention, Revisited"
    assert paper["itemType"] == "webpage"
    assert paper["accessDate"] == "2026-12-03"
    assert paper["websiteTitle"] == HOST
    assert paper["collections"] == [COLL]
    assert paper["version"] == 0
    assert [t["tag"] for t in paper["tags"]] == [
        "context:lit-review",
        "project:thesis",
        "seen:2026-12-03",
        f"domain:{HOST}",
    ]
    # No title could be fetched for the second, so it says so.
    assert other["title"] == OTHER
    assert [t["tag"] for t in other["tags"]][-1] == "title:unresolved"

    # The index points at exactly the keys Zotero was given.
    assert _index_rows(env) == {PAPER: paper["key"], OTHER: other["key"]}

    (record,) = _captures(env)
    assert {
        k: record[k]
        for k in (
            "urls_seen",
            "urls_new",
            "urls_recurring",
            "urls_excluded",
            "claims_recorded",
            "project",
            "context",
            "library",
            "collection",
            "errors",
        )
    } == {
        "urls_seen": 2,
        "urls_new": 2,
        "urls_recurring": 0,
        "urls_excluded": 1,
        "claims_recorded": 2,
        "project": "thesis",
        "context": "lit-review",
        "library": LIB,
        "collection": COLL,
        "errors": [],
    }
    assert record["version"] == __version__
    # Pinned to this checkout, so the write is attributed and is not an incident.
    assert record["pinned_root"] == str(PLUGIN_ROOT)
    assert health_cli.count_open(env / "health.db") == 0


def test_recitation_on_a_later_day_patches_the_same_item_and_resolves_its_title(
    env, zotero, monkeypatch
):
    monkeypatch.setattr(cli, "fetch_title", _titles({}))
    _on_day(monkeypatch, date(2026, 12, 1))
    assert cli.main(["--message", f"first {PAPER}", "--project", "thesis"]) == 0
    (first,) = zotero.posted()
    assert first["title"] == PAPER  # positive control: day one was unresolved

    # Day two: the title now resolves, and a different project cites it.
    monkeypatch.setattr(cli, "fetch_title", _titles({PAPER: "The Real Title"}))
    _on_day(monkeypatch, date(2026, 12, 2))
    assert cli.main(["--message", f"again {PAPER}/", "--project", "review"]) == 0

    assert len(zotero.posted()) == 1, "a re-citation must not create a second item"
    (patch,) = zotero.calls("PATCH")
    assert patch[1] == f"/users/{LIB}/items/{first['key']}"
    assert patch[2] == {
        "tags": [
            {"tag": "context:general"},
            {"tag": f"domain:{HOST}"},
            {"tag": "project:review"},
            {"tag": "project:thesis"},
            {"tag": "seen:2026-12-01"},
            {"tag": "seen:2026-12-02"},
        ],
        "title": "The Real Title",
    }
    assert zotero.state.items[first["key"]]["data"]["title"] == "The Real Title"
    second = _captures(env)[-1]
    assert (second["urls_new"], second["urls_recurring"], second["errors"]) == (0, 1, [])

    # Third citation the same day, same project: nothing to add, so no write at all.
    assert cli.main(["--message", f"once more {PAPER}", "--project", "review"]) == 0
    assert len(zotero.calls("PATCH")) == 1


def test_a_collection_change_is_refused_before_any_request(env, zotero, monkeypatch):
    monkeypatch.setattr(cli, "fetch_title", _titles({}))
    assert cli.main(["--message", f"see {PAPER}", "--project", "p"]) == 0
    assert len(zotero.posted()) == 1  # positive control: the bound library accepts writes
    before = len(zotero.state.requests)

    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "ELSEWHERE")
    assert cli.main(["--message", f"see {OTHER}", "--project", "p"]) == 0

    assert len(zotero.state.requests) == before, "a refused capture must not touch the API"
    refused = _captures(env)[-1]
    assert refused["refused_kind"] == "index-identity-mismatch"
    assert refused["urls_seen"] == 0
    assert refused["collection"] == "ELSEWHERE"
    assert lookup_url(env / "url_index.db", OTHER) is None


def test_a_stale_root_refuses_capture_and_triage_alike(env, zotero, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_title", _titles({}))
    assert cli.main(["--message", f"see {PAPER}", "--project", "p"]) == 0
    assert len(zotero.posted()) == 1  # positive control at the current version
    before = len(zotero.state.requests)

    newer = "99.0.0"
    monkeypatch.setattr(cap, "installed_version", lambda: newer)
    monkeypatch.setattr(cli, "installed_version", lambda: newer)
    assert cli.main(["--message", f"see {OTHER}", "--project", "p"]) == 0
    assert cli.main(["--triage", PAPER]) == 3

    assert len(zotero.state.requests) == before
    assert _captures(env)[-1]["refused_kind"] == "stale-root-refused"
    err = capsys.readouterr().err
    assert f"running plugin version {__version__}, but {newer} is installed" in err
    assert "refusing to triage" in err


def test_disable_switch_short_circuits_every_side_effect(env, zotero, monkeypatch):
    monkeypatch.setattr(cli, "fetch_title", _titles({}))
    monkeypatch.setenv("ZOTERO_CAPTURE_DISABLE", "1")
    assert cli.main(["--message", f"see {PAPER}", "--project", "p"]) == 0
    assert zotero.state.requests == []
    assert not env.exists()

    monkeypatch.setenv("ZOTERO_CAPTURE_DISABLE", "0")  # only "1" disables
    assert cli.main(["--message", f"see {PAPER}", "--project", "p"]) == 0
    assert [p["url"] for p in zotero.posted()] == [PAPER]


def test_missing_credentials_record_a_refusal_that_health_reports(env, zotero, monkeypatch, capsys):
    monkeypatch.delenv("ZOTERO_API_KEY")
    assert cli.main(["--message", f"see {PAPER}", "--project", "p"]) == 0  # never blocks a turn
    assert cli.main(["--triage", PAPER]) == 1  # but an explicit command fails
    assert zotero.state.requests == []
    events = [r["event"] for r in _log_records(env)]
    assert events == ["configuration-error", "configuration-error"]
    capsys.readouterr()

    assert health_cli.main([]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "zotero-provenance: capture faults were recorded"
    assert len(out) == 2
    assert out[1].startswith("  - 2 refusal(s) recorded in the last 24 hours (configuration-error;")

    # Positive control: with the key back, the next capture writes.
    monkeypatch.setenv("ZOTERO_API_KEY", "audit-test-key")
    monkeypatch.setattr(cli, "fetch_title", _titles({}))
    assert cli.main(["--message", f"see {PAPER}", "--project", "p"]) == 0
    assert [p["url"] for p in zotero.posted()] == [PAPER]


def test_the_cli_as_a_separate_process_files_an_item_over_real_http(tmp_path, zotero):
    """No in-process seams at all: the interpreter, argv, env and the real title fetcher.

    The host does not resolve, so the real fetcher fails fast and the item is
    filed as unresolved, which is the documented fallback.
    """
    state = tmp_path / "state"
    env = clean_env(state)
    env.update(
        {
            "ZOTERO_API_BASE": zotero.base,
            "ZOTERO_API_KEY": "audit-test-key",
            "ZOTERO_LIBRARY_ID": LIB,
            "ZOTERO_LIBRARY_TYPE": "user",
            "ZOTERO_WEBSOURCES_COLLECTION_KEY": COLL,
            "ZOTERO_PROVENANCE_INSTALLED_MANIFEST": str(
                PLUGIN_ROOT / ".claude-plugin" / "plugin.json"
            ),
            "PYTHONPATH": str(PLUGIN_ROOT / "scripts"),
        }
    )
    url = "https://zp-audit-e2e.fixturehost.org/report"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "zotero_capture",
            "--message",
            f"per {url}?utm_campaign=z#s2.",
            "--project",
            "sub",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    (item,) = zotero.posted()
    # Neither the full stop, the tracking parameter nor the fragment is the source.
    assert item["url"] == url
    assert item["title"] == url
    assert [t["tag"] for t in item["tags"]][1:] == [
        "project:sub",
        f"seen:{date.today().isoformat()}",
        "domain:zp-audit-e2e.fixturehost.org",
        "title:unresolved",
    ]
    (record,) = _captures(state)
    assert (record["urls_new"], record["errors"]) == (1, [])


# --- triage: `zotero-capture --triage URL` ----------------------------------------


def test_triage_tags_the_captured_item_and_refuses_an_unknown_url(env, zotero, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_title", _titles({PAPER: "Paper"}))
    assert cli.main(["--message", f"see {PAPER}", "--project", "p"]) == 0
    (item,) = zotero.posted()

    # Any spelling that canonicalises to the captured URL finds it.
    assert cli.main(["--triage", f"https://{HOST}/paper/?utm_medium=x"]) == 0
    assert "triaged" in zotero.tags_of(item["key"])
    assert zotero.tags_of(item["key"]) - {"triaged"} == {t["tag"] for t in item["tags"]}

    before = len(zotero.state.requests)
    assert cli.main(["--triage", f"https://{HOST}/never-cited"]) == 2
    assert capsys.readouterr().err.endswith(
        f"URL not found in capture cache: https://{HOST}/never-cited\n"
    )
    assert len(zotero.state.requests) == before


@pytest.mark.parametrize("symptom", ["exit_code", "explanation"])
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="cli.run_triage (line 453) passes an in-flight reservation's empty zotero_key "
    "to add_tags, which raises ItemGone(\"'' is not a Zotero item key\"); the caller gets "
    "exit 1, a traceback and a capture-bootstrap-error, not the not-yet-captured exit 2",
)
def test_triage_of_a_url_whose_capture_is_still_in_flight(
    env, zotero, monkeypatch, capsys, symptom
):
    """One case per symptom, so a fix to either one alone turns that case XPASS."""
    monkeypatch.setattr(cli, "fetch_title", _titles({}))
    assert cli.main(["--message", f"see {OTHER}", "--project", "p"]) == 0  # binds the index
    # Positive control: triage of a completed capture works.
    assert cli.main(["--triage", OTHER]) == 0
    # Another session has claimed PAPER and its POST has not landed yet.
    assert reserve_url(env / "url_index.db", PAPER, TODAY, pending_key="ABCDEFGH")
    capsys.readouterr()
    before = len(zotero.state.requests)

    rc = cli.main(["--triage", PAPER])

    err = capsys.readouterr().err
    # It must not read (or write) some other resource on behalf of this URL. Until
    # 6b4f7a3 it sent GET /items/, the whole-library listing; that part is fixed.
    assert [r[1] for r in zotero.state.requests[before:]] == []
    # It must refuse the way the not-found path does: exit 2, naming the URL.
    if symptom == "exit_code":
        with known_defect():
            assert rc == 2
    else:
        with known_defect():
            assert PAPER in err


# --- the retry queue: capture -> health -> scripts/drain_queue.py -> health -----


def test_a_failed_write_is_queued_reported_and_drained_under_its_original_date(
    env, zotero, monkeypatch, capsys
):
    monkeypatch.setattr(cli, "fetch_title", _titles({}))
    _on_day(monkeypatch, date(2026, 11, 30))
    zotero.state.post_failures = [503]
    assert cli.main(["--message", f"see {PAPER}", "--project", "thesis"]) == 0

    record = _captures(env)[-1]
    assert [e["code"] for e in record["errors"]] == ["zotero_error"]
    assert record["urls_new"] == 0
    (entry,) = retry_queue_entries(env / "url_index.db")
    assert (entry["url_canonical"], entry["project"], entry["seen_date"]) == (
        PAPER,
        "thesis",
        "2026-11-30",
    )
    capsys.readouterr()
    assert health_cli.main([]) == 0
    health = capsys.readouterr().out
    assert (
        "  - 1 capture(s) failed and are queued for retry — "
        "run `python3 scripts/drain_queue.py --dry-run` to see them"
    ) in health.splitlines()

    drain_queue = _load_script("drain_queue")
    monkeypatch.setattr(drain_queue, "fetch_title", _titles({PAPER: "Recovered Title"}))
    # Straight away, the issued POST's claim is still inside its window: deferred.
    assert _run_script(monkeypatch, drain_queue) == 0
    assert "  still failing: " + PAPER in capsys.readouterr().out.splitlines()
    assert len(zotero.posted()) == 1

    # Later: the claim is stale, Zotero says the key was never created, so it is retried.
    _age_claims(env, minutes=10)
    assert _run_script(monkeypatch, drain_queue) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[:2] == ["queued: 1", f"  recovered: {PAPER}"]
    assert len(zotero.posted()) == 2
    recovered = zotero.posted()[-1]
    assert recovered["title"] == "Recovered Title"
    # Filed under the day it was CITED, not the day the drain ran.
    assert "seen:2026-11-30" in {t["tag"] for t in recovered["tags"]}
    assert recovered["accessDate"] == "2026-11-30"
    assert retry_queue_entries(env / "url_index.db") == []
    assert _index_rows(env) == {PAPER: recovered["key"]}

    assert health_cli.main([]) == 0
    assert "queued for retry" not in capsys.readouterr().out


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="capture.py enqueues one failed POST twice (line 450 in the BaseException "
    "handler, then line 551 in the ZoteroError handler), so attempts climbs by 2 per "
    "failure and drain abandons a URL after 3 tries while reporting 'after 5 attempts'",
)
def test_a_url_is_retried_the_advertised_number_of_times_before_it_is_abandoned(
    env, zotero, monkeypatch, capsys
):
    from zotero_capture.sqlite_cache import RETRY_MAX_ATTEMPTS

    monkeypatch.setattr(cli, "fetch_title", _titles({}))
    zotero.state.post_failures = [503] * 20
    assert cli.main(["--message", f"see {PAPER}", "--project", "thesis"]) == 0
    drain_queue = _load_script("drain_queue")
    monkeypatch.setattr(drain_queue, "fetch_title", _titles({}))

    report = ""
    for _ in range(10):
        if not retry_queue_entries(env / "url_index.db"):
            break
        _age_claims(env, minutes=10)
        assert _run_script(monkeypatch, drain_queue) == 0
        report = capsys.readouterr().out
    # Positive control: it is eventually abandoned, and says so.
    assert retry_queue_entries(env / "url_index.db") == []
    assert f"  abandoned: {PAPER}  (after {RETRY_MAX_ATTEMPTS} attempts)" in report.splitlines()
    # The report's number must be the number of writes actually tried.
    with known_defect():
        assert len(zotero.posted()) == RETRY_MAX_ATTEMPTS


def test_a_drain_from_a_stale_root_does_not_report_recovery(env, zotero, monkeypatch, capsys):
    """Regression: a refused replay was dequeued and reported recovered (fixed in d47b832)."""
    _queue(env, PAPER)
    drain_queue = _load_script("drain_queue")
    monkeypatch.setattr(drain_queue, "fetch_title", _titles({}))
    monkeypatch.setattr(cap, "installed_version", lambda: "99.0.0")

    assert _run_script(monkeypatch, drain_queue) == 0
    out = capsys.readouterr().out.splitlines()

    assert zotero.state.requests == []  # positive control: the refusal itself works
    assert f"  recovered: {PAPER}" not in out
    assert [e["url_canonical"] for e in retry_queue_entries(env / "url_index.db")] == [PAPER]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="drain_queue.py:91 replays the queued canonical URL as message text, and "
    "extraction trims trailing punctuation, so 'https://en.wikipedia.org/wiki/"
    "Washington,_D.C.' is POSTed as a different item, '...Washington,_D.C', while the "
    "queued URL is never written and stays queued until it is abandoned",
)
@pytest.mark.parametrize("symptom", ["filed_in_zotero", "held_in_index"])
def test_a_drain_files_the_url_that_was_queued_not_a_trimmed_one(
    env, zotero, monkeypatch, capsys, symptom
):
    """One case per store, so a fix that reaches only one of them turns that case XPASS."""
    queued = "https://en.wikipedia.org/wiki/Washington,_D.C."
    # How such a URL gets queued: a markdown link keeps its final full stop.
    assert extract_urls(f"[DC]({queued})") == [queued]
    _queue(env, queued)
    _queue(env, PAPER)  # positive control: an ordinary URL drains to itself
    drain_queue = _load_script("drain_queue")
    monkeypatch.setattr(drain_queue, "fetch_title", _titles({}))

    assert _run_script(monkeypatch, drain_queue) == 0
    out = capsys.readouterr().out.splitlines()

    assert PAPER in [p["url"] for p in zotero.posted()]
    # Fixed on master (d47b832): it is no longer reported as recovered.
    assert f"  still failing: {queued}" in out
    if symptom == "filed_in_zotero":
        with known_defect():
            assert sorted(p["url"] for p in zotero.posted()) == sorted([PAPER, queued])
    else:
        with known_defect():
            assert sorted(_index_rows(env)) == sorted([PAPER, queued])


def test_drain_dry_run_lists_without_writing(env, zotero, monkeypatch, capsys):
    from zotero_capture.sqlite_cache import RETRY_MAX_ATTEMPTS

    _queue(env, PAPER)
    _queue(env, OTHER)
    with sqlite3.connect(env / "url_index.db") as conn:
        conn.execute(
            "UPDATE retry_queue SET attempts = ? WHERE url_canonical = ?",
            (RETRY_MAX_ATTEMPTS, OTHER),
        )
    conn.close()
    drain_queue = _load_script("drain_queue")

    assert _run_script(monkeypatch, drain_queue, "--dry-run") == 0
    assert capsys.readouterr().out.splitlines() == [
        "queued: 2",
        "  would retry: 1",
        f"  would abandon: {OTHER}",
        "examined      : 2",
        "would retry   : 1",
        "abandoned     : 1",
        "",
        f"Abandoned entries are no longer queued. They failed {RETRY_MAX_ATTEMPTS} "
        "times; the last error for each is in the log.",
    ]
    assert zotero.state.requests == []
    assert len(retry_queue_entries(env / "url_index.db")) == 2

    with pytest.raises(SystemExit) as refused:
        _run_script(monkeypatch, drain_queue, "--limit", "-1")
    assert refused.value.code == 2
    assert len(retry_queue_entries(env / "url_index.db")) == 2


# --- the health check: `zotero-capture-health` ----------------------------------


def test_health_is_silent_after_a_clean_capture_and_lists_nothing(env, zotero, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_title", _titles({}))
    assert cli.main(["--message", f"see {PAPER}", "--project", "p"]) == 0
    assert len(zotero.posted()) == 1
    capsys.readouterr()

    assert health_cli.main([]) == 0
    assert capsys.readouterr().out == ""
    assert health_cli.main(["--list-incidents"]) == 0
    assert capsys.readouterr().out == "zotero-provenance: no open integrity incidents\n"
    assert health_cli.main(["--ack", "deadbeef"]) == 1
    assert capsys.readouterr().err == "zotero-provenance: no open incident with id deadbeef\n"


@pytest.mark.parametrize("hours", ["inf", "nan", "1e12"])
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="health_cli._window (line 69) passes a non-finite or huge "
    "ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS straight to timedelta, so the SessionStart "
    "health check raises (OverflowError/ValueError) instead of falling back to 24h as "
    "it does for 'abc'",
)
def test_a_malformed_health_window_falls_back_instead_of_crashing(
    env, zotero, monkeypatch, capsys, hours
):
    _queue(env, PAPER)
    expected = (
        "zotero-provenance: capture faults were recorded\n"
        "  - 1 capture(s) failed and are queued for retry — "
        "run `python3 scripts/drain_queue.py --dry-run` to see them\n"
    )
    # Positive control: an unparseable value falls back and the report is produced.
    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", "abc")
    assert health_cli.main([]) == 0
    assert capsys.readouterr().out == expected

    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", hours)
    with known_defect(OverflowError, ValueError):
        rc = health_cli.main([])
    assert rc == 0
    assert capsys.readouterr().out == expected


# --- scripts/source_delta.py ------------------------------------------------------


def _seed_delta_library(zotero: FakeZotero) -> None:
    z = zotero
    z.seed(
        "NEWAAAAA", f"https://{HOST}/new", title="New One", tags=["context:lit", "seen:2026-12-01"]
    )
    z.seed(
        "PERSISTA",
        f"https://{HOST}/persist",
        title="Persisting `code` title",
        tags=["context:lit", "seen:2026-11-20", "seen:2026-12-01"],
    )
    z.seed(
        "RECURAAA",
        f"https://{HOST}/recur",
        title=f"https://{HOST}/recur",  # a junk title that is itself a URL
        tags=["context:lit", "seen:2026-11-10", "seen:2026-11-20", "seen:2026-12-01"],
    )
    z.seed(
        "TRIAGEDA",
        f"https://{HOST}/triaged",
        title="Triaged",
        tags=["context:lit", "triaged", "seen:2026-11-10", "seen:2026-11-20", "seen:2026-12-01"],
    )
    z.seed(
        "DROPPEDA",
        f"https://{HOST}/dropped",
        title="Dropped",
        tags=["context:lit", "seen:2026-11-20"],
    )
    z.seed(
        "ELSEWHER",
        f"https://{HOST}/elsewhere",
        title="Other context",
        tags=["context:x", "seen:2026-12-01"],
    )


def test_source_delta_buckets_exactly_and_its_report_recaptures_nothing(
    env, zotero, monkeypatch, capsys
):
    _seed_delta_library(zotero)
    source_delta = _load_script("source_delta")

    rc = _run_script(
        monkeypatch, source_delta, "lit", "--since", "60d", "--run-started", "2026-12-01"
    )

    assert rc == 0
    report = capsys.readouterr().out
    assert report.splitlines() == [
        "<!-- zotero-provenance: generated report, not citations -->",
        "",
        "## Source delta — context:lit",
        "",
        "**Window:** last 60 days · **This run:** 2026-12-01 · "
        "**Prior runs in window:** 2 (2026-11-10, 2026-11-20)",
        "",
        "### New (1)",
        "",
        f"- **`New One`** — `https://{HOST}/new` — first surfaced today",
        "",
        "### Persisting (1)",
        "",
        f"- **``Persisting `code` title``** — `https://{HOST}/persist` — "
        "seen 2× (2026-11-20, 2026-12-01)",
        "",
        "### Recurring (untriaged) (1)",
        "",
        f"- **`https://{HOST}/recur`** — `https://{HOST}/recur` — seen 3× over 21 days; "
        "consider `/triage` if no further action is expected",
        "",
        "### Recurring (triaged — informational) (1)",
        "",
        f"- **`Triaged`** — `https://{HOST}/triaged` — seen 3× (triaged)",
        "",
        "### Dropped since last run (1)",
        "",
        f"- **`Dropped`** — `https://{HOST}/dropped` — last seen 2026-11-20, not surfaced this run",
        "",
    ]
    # The item in another context was never asked for.
    assert "elsewhere" not in report

    # The report is shown to the user by the model, so the Stop hook reads it.
    # Feed it through capture exactly as an assistant turn: nothing may be filed.
    monkeypatch.setattr(cli, "fetch_title", _titles({}))
    posts_before = len(zotero.posted())
    assert cli.main(["--message", report, "--project", "p", "--origin", "assistant"]) == 0
    assert len(zotero.posted()) == posts_before
    # Positive control: the same text from the USER is not a generated report,
    # but every URL in it is a code span, so it is still not a citation.
    assert cli.main(["--message", report, "--project", "p", "--origin", "user"]) == 0
    assert len(zotero.posted()) == posts_before
    # And a URL from it, cited in prose, is.
    assert cli.main(["--message", f"read https://{HOST}/new", "--project", "p"]) == 0
    assert len(zotero.calls("PATCH")) == 0  # no index row: it was seeded, not captured
    assert [p["url"] for p in zotero.posted()][-1] == f"https://{HOST}/new"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="source_delta.py:54 uses --since only to select items; delta.py:112 and "
    "bucket_items then count every seen: date, so a 2020 sighting is printed as a "
    "'Prior run in window' of a 30-day report and makes the item 'Persisting'",
)
@pytest.mark.parametrize("symptom", ["header", "bucket"])
def test_source_delta_counts_only_runs_inside_the_window(env, zotero, monkeypatch, capsys, symptom):
    """One case per symptom: both come from one unfiltered `seen_dates`, but a fix
    could reach only the header or only the bucketing, and that must turn red."""
    zotero.seed(
        "OLDANDNW",
        PAPER,
        title="Paper",
        tags=["context:lit", "seen:2020-01-01", "seen:2026-12-01"],
    )
    zotero.seed("DROPPEDA", OTHER, title="Other", tags=["context:lit", "seen:2026-11-20"])
    source_delta = _load_script("source_delta")

    rc = _run_script(
        monkeypatch, source_delta, "lit", "--since", "30d", "--run-started", "2026-12-01"
    )

    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    # Positive control: the in-window prior run is reported.
    assert f"- **`Other`** — `{OTHER}` — last seen 2026-11-20, not surfaced this run" in lines
    if symptom == "header":
        with known_defect():
            assert lines[4] == (
                "**Window:** last 30 days · **This run:** 2026-12-01 · "
                "**Prior runs in window:** 1 (2026-11-20)"
            )
    else:
        with known_defect():
            assert f"- **`Paper`** — `{PAPER}` — first surfaced today" in lines


def test_source_delta_rejects_a_bad_window_and_reports_a_failed_query(
    env, zotero, monkeypatch, capsys
):
    source_delta = _load_script("source_delta")
    with pytest.raises(SystemExit) as bad:
        _run_script(monkeypatch, source_delta, "lit", "--since", "90")
    assert bad.value.code == "--since must look like '90d', got '90'"
    assert zotero.state.requests == []

    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "9999")  # the fake answers 403 for it
    assert _run_script(monkeypatch, source_delta, "lit") == 1
    assert capsys.readouterr().err == (
        "zotero-provenance: delta query failed: GET /items failed: 403 "
        '{"error": "this key cannot reach that library"}\n'
    )

    # Positive control: the default window against the reachable library prints a report.
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", LIB)
    assert _run_script(monkeypatch, source_delta, "lit") == 0
    assert "## Source delta — context:lit" in capsys.readouterr().out


# --- scripts/show_claims.py --------------------------------------------------------


def _cite_three(monkeypatch) -> None:
    monkeypatch.setattr(cli, "fetch_title", _titles({}))
    for i, text in enumerate(
        [
            "Retraction rates rose sharply after 2010",
            "Snake-case names are easier to read",
            "The retraction notice gives no reason",
        ]
    ):
        _on_day(monkeypatch, date(2026, 12, 1 + i))
        msg = f"{text}, per https://{HOST}/c{i} today."
        assert cli.main(["--message", msg, "--project", "audit"]) == 0


def test_show_claims_explains_a_source_from_the_local_index_only(env, zotero, monkeypatch, capsys):
    _cite_three(monkeypatch)
    requests_before = len(zotero.state.requests)
    show_claims = _load_script("show_claims")
    capsys.readouterr()

    assert _run_script(monkeypatch, show_claims) == 0
    assert capsys.readouterr().out == "claim links  : 3\nURLs covered : 3\n"

    assert _run_script(monkeypatch, show_claims, "--search", "retraction", "--limit", "1") == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"https://{HOST}/c2"
    assert out[-1] == "1 claim(s) matching 'retraction'"

    assert _run_script(monkeypatch, show_claims, "--url", f"https://{HOST}/nope") == 0
    assert capsys.readouterr().out.splitlines()[0] == f"no claims recorded for https://{HOST}/nope"

    # Read-only, and local: none of that touched the API.
    assert len(zotero.state.requests) == requests_before
    # The claim text was never sent to Zotero either.
    assert not any("retraction" in json.dumps(r[2]).lower() for r in zotero.state.requests)


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="claims.search_claims (claims.py:362-363) binds --limit straight into SQL "
    "'LIMIT ?', so show_claims --limit -1 returns every match; the repo's own "
    "_limit_clause refuses negative limits for exactly this reason",
)
def test_show_claims_refuses_a_negative_limit(env, zotero, monkeypatch, capsys):
    _cite_three(monkeypatch)
    show_claims = _load_script("show_claims")
    capsys.readouterr()
    # Positive control: a real limit is honoured.
    assert _run_script(monkeypatch, show_claims, "--search", "per", "--limit", "2") == 0
    assert capsys.readouterr().out.splitlines()[-1] == "2 claim(s) matching 'per'"

    with known_defect(pytest.fail.Exception):
        with pytest.raises((SystemExit, ValueError)):
            _run_script(monkeypatch, show_claims, "--search", "per", "--limit", "-1")


def test_show_claims_search_is_a_literal_substring(env, zotero, monkeypatch, capsys):
    """Regression: '_' and '%' were LIKE wildcards in --search (fixed in d884c16)."""
    _cite_three(monkeypatch)
    show_claims = _load_script("show_claims")
    capsys.readouterr()
    # Positive control: a literal substring that is there is found.
    assert _run_script(monkeypatch, show_claims, "--search", "Snake-case") == 0
    assert capsys.readouterr().out.splitlines()[-1] == "1 claim(s) matching 'Snake-case'"

    assert _run_script(monkeypatch, show_claims, "--search", "snake_case") == 0
    assert capsys.readouterr().out.splitlines() == ["", "0 claim(s) matching 'snake_case'"]


# --- scripts/backfill_titles.py ------------------------------------------------


def test_backfill_resolves_unresolved_titles_and_dry_run_writes_nothing(
    env, zotero, monkeypatch, capsys
):
    zotero.seed("UNRESAAA", PAPER, title=PAPER, tags=["title:unresolved", "seen:2026-11-01"])
    zotero.seed("FINEAAAA", OTHER, title="Fine", tags=["seen:2026-11-01"])
    stuck = f"https://{HOST}/stuck"
    zotero.seed("STUCKAAA", stuck, title=stuck, tags=["title:unresolved"])
    backfill_titles = _load_script("backfill_titles")
    monkeypatch.setattr(backfill_titles, "fetch_title", _titles({PAPER: "Found It"}))

    assert _run_script(monkeypatch, backfill_titles, "--dry-run", "--sleep", "0") == 0
    assert capsys.readouterr().out.splitlines() == [
        "examined         : 2",
        "would fix        : 1",
        "still unresolved : 1",
        "errors           : 0",
    ]
    assert zotero.calls("PATCH") == []

    assert _run_script(monkeypatch, backfill_titles, "--sleep", "0") == 0
    assert capsys.readouterr().out.splitlines() == [
        "examined         : 2",
        "fixed            : 1",
        "still unresolved : 1",
        "errors           : 0",
    ]
    assert [p[1] for p in zotero.calls("PATCH")] == [f"/users/{LIB}/items/UNRESAAA"]
    assert zotero.state.items["STUCKAAA"]["data"]["title"] == stuck
    data = zotero.state.items["UNRESAAA"]["data"]
    assert data["title"] == "Found It"
    assert zotero.tags_of("UNRESAAA") == {"seen:2026-11-01"}
    assert zotero.state.items["FINEAAAA"]["version"] == 5  # untouched


def test_backfill_retires_a_stale_unresolved_tag_on_a_hand_fixed_title(
    env, zotero, monkeypatch, capsys
):
    """Regression: the stale tag was discarded but never PATCHed away (fixed in 6b4f7a3)."""
    zotero.seed("HANDFIXD", PAPER, title="Fixed By Hand", tags=["title:unresolved"])
    backfill_titles = _load_script("backfill_titles")
    fetched: list[str] = []

    def fetch(url, *a, **k):
        fetched.append(url)
        return url

    monkeypatch.setattr(backfill_titles, "fetch_title", fetch)

    assert _run_script(monkeypatch, backfill_titles, "--sleep", "0") == 0
    out = capsys.readouterr().out.splitlines()

    # Positive control: the hand-fixed title is evidence, never overwritten or refetched.
    assert zotero.state.items["HANDFIXD"]["data"]["title"] == "Fixed By Hand"
    assert fetched == []
    assert "title:unresolved" not in zotero.tags_of("HANDFIXD")
    assert out[1:3] == ["fixed            : 1", "still unresolved : 0"]

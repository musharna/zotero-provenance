"""Audit, category 'logging': what each path logs on success and on failure,
whether a failure carries enough context to act on, and whether a secret or a
claim can reach a log.

Every Zotero call goes to a fake: a loopback HTTP server where the HTTP stack
itself is under test (the credential leak below happens inside httpx/h11 and
an `httpx.MockTransport` would skip that layer entirely), and a MockTransport
everywhere else. Title fetches are stubbed. Nothing here reaches the network or
a real library.

Tests marked `xfail(strict=True, raises=KnownDefect)` reproduce a defect in the
current code. Each was run with `--runxfail` and seen to fail on the stated
assertion, after its positive control had passed; only that assertion runs
inside `known_defect()`, so a broken control fails the run
(test_xfail_discipline.py).
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from conftest import PLUGIN_ROOT, SCRIPTS_DIR, KnownDefect, clean_env, known_defect
from zotero_capture import cli, github_visibility, health_cli
from zotero_capture.capture import CaptureResult, capture_message
from zotero_capture.claims import claims_for_url
from zotero_capture.drain import drain
from zotero_capture.logging_setup import PACKAGE_LOGGER
from zotero_capture.sqlite_cache import (
    RETRY_MAX_ATTEMPTS,
    bind_identity,
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    retry_queue_entries,
)
from zotero_capture.title_fetcher import fetch_title
from zotero_capture.zotero_client import ZoteroClient

# A value no code path could produce by accident, so finding it anywhere in a
# log can only mean the credential itself was written there.
SECRET = "zpAuditSecretKey0123456789"
URL_A = "https://zp-audit-a.fixturehost.org/paper"
URL_B = "https://zp-audit-b.fixturehost.org/notes"
CLAIM_WORDS = "cats purr at twenty five hertz"


# --- fixtures ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def _restore_process_globals():
    """cli.main attaches a handler to the package logger and replaces the
    SIGTERM disposition. Both are process-global; leaking either would make a
    later test pass or fail for a reason that is not its own."""
    logger = logging.getLogger(PACKAGE_LOGGER)
    handlers, level = list(logger.handlers), logger.level
    sigterm = signal.getsignal(signal.SIGTERM)
    yield
    logger.handlers[:] = handlers
    logger.setLevel(level)
    signal.signal(signal.SIGTERM, sigterm)


class _FakeZotero(BaseHTTPRequestHandler):
    """The four calls capture and triage make, nothing more.

    `post_mode` picks the POST answer; every request is recorded with the
    Authorization header the server actually received.
    """

    post_mode = "ok"
    items: dict[str, dict] = {}
    seen: list[tuple[str, str, str]] = []

    def log_message(self, format, *args):  # keep the server off stderr
        pass

    def _read(self) -> Any:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else None

    def _send(self, code: int, body: bytes = b"", ctype: str = "application/json", **hdrs):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in hdrs.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(body)

    def _record(self, method: str) -> None:
        type(self).seen.append((method, self.path, self.headers.get("Authorization", "")))

    def do_POST(self):
        self._record("POST")
        entry = self._read()[0]
        if type(self).post_mode == "error500":
            self._send(500, b"boom", ctype="text/plain")
            return
        type(self).items[entry["key"]] = {"key": entry["key"], "version": 1, "data": entry}
        self._send(200, json.dumps({"successful": {"0": {"key": entry["key"]}}}).encode())

    def do_GET(self):
        self._record("GET")
        key = self.path.rsplit("/", 1)[-1]
        item = type(self).items.get(key)
        if item is None:
            self._send(404)
            return
        self._send(200, json.dumps(item).encode(), Last_Modified_Version="1")

    def do_PATCH(self):
        self._record("PATCH")
        body = self._read()
        key = self.path.rsplit("/", 1)[-1]
        type(self).items[key]["data"].update(body)
        self._send(204)


@pytest.fixture
def zotero_server():
    _FakeZotero.post_mode = "ok"
    _FakeZotero.items = {}
    _FakeZotero.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeZotero)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", _FakeZotero
    server.shutdown()
    server.server_close()


def _zotero_env(base: str, state: Path, api_key: str) -> dict[str, str]:
    """A process environment that knows only this test's sandbox and server."""
    env = clean_env(state)
    env.update(
        {
            "ZOTERO_API_KEY": api_key,
            "ZOTERO_LIBRARY_TYPE": "user",
            "ZOTERO_LIBRARY_ID": "LIB1",
            "ZOTERO_WEBSOURCES_COLLECTION_KEY": "COLL1",
            "ZOTERO_API_BASE": base,
        }
    )
    for k in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_BRIDGE_SESSION_ID"):
        env.pop(k, None)
    return env


def _use_env(monkeypatch, env: dict[str, str]) -> None:
    for k in [k for k in os.environ if k.startswith(("ZOTERO_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def _run_hook_main(monkeypatch, capsys, base: str, state: Path, api_key: str, message: str):
    """cli.main in this process, as the hook runs it (no --detach), title fetch stubbed.

    In-process so the per-URL error handler and the hook's own logging handler
    are the shipping ones; the Zotero side is a real socket on loopback.
    """
    _use_env(monkeypatch, _zotero_env(base, state, api_key))
    monkeypatch.setattr(cli, "fetch_title", lambda url, **_: f"Title of {url}")
    capsys.readouterr()
    code = cli.main(["--message", message, "--project", "audit-proj", "--session", "s-audit"])
    out = capsys.readouterr()
    log = state / "capture.log"
    text = log.read_text(encoding="utf-8") if log.exists() else ""
    return code, out, text


def _records(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _client(handler) -> ZoteroClient:
    return ZoteroClient(
        api_key=SECRET,
        library_id="LIB1",
        library_type="user",
        web_sources_collection_key="COLL1",
        transport=httpx.MockTransport(handler),
    )


def _capture(db: Path, zotero: ZoteroClient, message: str, **kw):
    return capture_message(
        message=message,
        project_slug="audit-proj",
        context=None,
        today=date(2026, 12, 15),
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda url, **_: f"Title of {url}",
        ledger_path=db.parent / "health.db",
        **kw,
    )


def _package_records(caplog) -> list[tuple[str, str, str]]:
    return [
        (r.name, r.levelname, r.getMessage())
        for r in caplog.records
        if r.name.startswith(PACKAGE_LOGGER)
    ]


# --- success: what a clean run writes -----------------------------------------


def test_a_clean_capture_logs_one_exact_line_and_nothing_on_stderr(
    tmp_path, monkeypatch, capsys, zotero_server
):
    """The success path: one JSON line with the counters and identity, an empty
    stderr (the hook's handler is WARNING), and neither the API key nor the
    claim sentence anywhere in the log -- the claim lives only in SQLite."""
    base, server = zotero_server
    state = tmp_path / "state"
    message = f"Recent work found that {CLAIM_WORDS} ({URL_A})."
    code, out, text = _run_hook_main(monkeypatch, capsys, base, state, SECRET, message)

    assert code == 0
    assert out.err == ""
    assert out.out == ""
    [rec] = _records(text)
    assert {
        k: rec[k]
        for k in (
            "project",
            "urls_seen",
            "urls_new",
            "urls_recurring",
            "urls_excluded",
            "claims_recorded",
            "session",
            "library",
            "collection",
            "errors",
        )
    } == {
        "project": "audit-proj",
        "urls_seen": 1,
        "urls_new": 1,
        "urls_recurring": 0,
        "urls_excluded": 0,
        "claims_recorded": 1,
        "session": "s-audit",
        "library": "LIB1",
        "collection": "COLL1",
        "errors": [],
    }
    # Positive control: the key really was used, and the claim really was stored.
    assert [(m, a) for m, _, a in server.seen] == [("POST", f"Bearer {SECRET}")]
    [claim] = claims_for_url(state / "url_index.db", URL_A)
    assert CLAIM_WORDS in claim["claim"]
    # And neither reached the log.
    assert SECRET not in text
    assert "cats purr" not in text


def test_a_missing_variable_names_it_and_never_echoes_the_values_present(
    tmp_path, monkeypatch, capsys
):
    """configuration-error: the event and the stderr line name what is missing;
    the API key, which IS set, appears in neither."""
    state = tmp_path / "state"
    env = _zotero_env("http://127.0.0.1:9", state, SECRET)
    del env["ZOTERO_WEBSOURCES_COLLECTION_KEY"]
    _use_env(monkeypatch, env)
    capsys.readouterr()

    assert cli.main(["--message", f"see {URL_A}", "--project", "p"]) == 0

    expected = (
        "missing required environment variable(s): ZOTERO_WEBSOURCES_COLLECTION_KEY\n"
        "Set them in your shell or in ~/.config/zotero-provenance/secrets.env"
        " (run `/zotero-setup` to create it)."
    )
    err = capsys.readouterr().err
    assert err == f"zotero-provenance: {expected}\n"
    text = (state / "capture.log").read_text(encoding="utf-8")
    [event] = _records(text)
    assert (event["event"], event["detail"]) == ("configuration-error", expected)
    assert SECRET not in text
    assert SECRET not in err


# --- failure: context on each failure path ------------------------------------


def test_a_zotero_error_reaches_stderr_bare_and_the_log_with_url_status_and_body(
    tmp_path, monkeypatch, capsys, zotero_server
):
    """Through the hook's own handler: the stderr line is exactly the bare
    message (no level, no timestamp -- the shape capture.log has always had)
    and names the URL, the call, the status and the body."""
    base, server = zotero_server
    server.post_mode = "error500"
    state = tmp_path / "state"
    code, out, text = _run_hook_main(monkeypatch, capsys, base, state, SECRET, f"see {URL_A}")

    line = f"Zotero API error for {URL_A}: POST /items failed: 500 boom"
    assert code == 0
    assert out.err == line + "\n"
    [rec] = _records(text)
    assert rec["errors"] == [
        {"url": URL_A, "code": "zotero_error", "message": "POST /items failed: 500 boom"}
    ]
    # Positive control: the request went out with the right credential; the
    # failure is the server's answer, not a broken harness.
    assert [(m, a) for m, _, a in server.seen] == [("POST", f"Bearer {SECRET}")]
    [queued] = retry_queue_entries(state / "url_index.db")
    assert (queued["url_canonical"], queued["last_error"]) == (
        URL_A,
        "POST /items failed: 500 boom",
    )


def test_a_failed_url_is_logged_once_and_its_neighbour_is_not(tmp_db, caplog):
    """One ERROR record per failed URL, naming that URL; the URL that succeeded
    in the same message logs nothing at WARNING or above."""
    init_db(tmp_db)

    def handler(request: httpx.Request) -> httpx.Response:
        entry = json.loads(request.content)[0]
        if entry["url"] == URL_A:
            return httpx.Response(503, text="maintenance")
        return httpx.Response(200, json={"successful": {"0": {"key": entry["key"]}}})

    caplog.set_level(logging.DEBUG, logger=PACKAGE_LOGGER)
    with _client(handler) as z:
        result = _capture(tmp_db, z, f"see {URL_A} and {URL_B}")

    assert result.urls_new == 1
    assert lookup_url(tmp_db, URL_B)["zotero_key"]
    loud = [r for r in _package_records(caplog) if r[1] in ("WARNING", "ERROR", "CRITICAL")]
    assert loud == [
        (
            "zotero_capture.capture",
            "ERROR",
            f"Zotero API error for {URL_A}: POST /items failed: 503 maintenance",
        )
    ]


def test_a_trashed_item_is_a_warning_naming_the_url_and_the_reason(tmp_db, caplog):
    """ItemGone is logged at WARNING with the URL and why; the row is dropped;
    a recurring URL whose item still exists is re-tagged without a log line."""
    init_db(tmp_db)
    insert_url(tmp_db, URL_A, "GONEKEY2", date(2026, 12, 1))
    insert_url(tmp_db, URL_B, "LIVEKEY3", date(2026, 12, 1))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/GONEKEY2"):
            return httpx.Response(404)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "key": "LIVEKEY3",
                    "version": 4,
                    "data": {"url": URL_B, "title": "T", "tags": []},
                },
                headers={"Last-Modified-Version": "4"},
            )
        return httpx.Response(204)

    caplog.set_level(logging.DEBUG, logger=PACKAGE_LOGGER)
    with _client(handler) as z:
        result = _capture(tmp_db, z, f"see {URL_A} and {URL_B}")

    assert result.urls_recurring == 1
    assert [(e.url, e.code, e.message) for e in result.errors] == [
        (URL_A, "item_gone", "item GONEKEY2 no longer exists")
    ]
    assert lookup_url(tmp_db, URL_A) is None
    loud = [r for r in _package_records(caplog) if r[1] in ("WARNING", "ERROR")]
    assert loud == [
        (
            "zotero_capture.capture",
            "WARNING",
            f"item for {URL_A} is gone (item GONEKEY2 no longer exists); dropping the stale row",
        )
    ]


def test_a_lost_claim_is_an_error_naming_the_created_item_and_the_url(tmp_db, caplog):
    """The one moment an orphaned Zotero item can be noticed: the row is taken
    away while the POST is in flight. The ERROR names both the key that now
    exists in Zotero and the URL, and the result carries the same fact."""
    init_db(tmp_db)
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        entry = json.loads(request.content)[0]
        posted.append(entry["url"])
        if entry["url"] == URL_A:
            # A retire pass deleting the row underneath the in-flight POST.
            from zotero_capture.sqlite_cache import drop_row

            drop_row(tmp_db, URL_A)
        return httpx.Response(200, json={"successful": {"0": {"key": entry["key"]}}})

    caplog.set_level(logging.DEBUG, logger=PACKAGE_LOGGER)
    with _client(handler) as z:
        result = _capture(tmp_db, z, f"see {URL_A} and {URL_B}")

    assert posted == [URL_A, URL_B]
    assert result.urls_new == 2
    [failure] = result.errors
    key = failure.message.split()[1]
    assert (failure.url, failure.code, failure.message) == (
        URL_A,
        "claim_lost",
        f"item {key} exists in Zotero but no index row claims it",
    )
    errors = [r for r in _package_records(caplog) if r[1] == "ERROR"]
    assert errors == [
        (
            "zotero_capture.capture",
            "ERROR",
            f"item {key} was created for {URL_A} but no index row claims it; "
            "the claim was lost while the POST was in flight",
        )
    ]
    # Positive control: the neighbour's claim held.
    assert lookup_url(tmp_db, URL_B)["zotero_key"]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="capture logs an unexpected exception as bare str(e): KeyError('key') "
    "reaches the log and capture.log as \"'key'\", with no exception type",
)
def test_an_unexpected_failure_names_the_exception_type(tmp_db, caplog):
    """A KeyError('key') the client does not translate (it is no httpx error)
    lands in capture's catch-all handler. (A 200 whose `successful` entry has no
    `key` used to raise it; that is now a ZoteroError, code zotero_error.)

    What a reader is given today: `Unexpected error for <url>: 'key'` in the log
    and `unexpected ('key') for <url>` in the SessionStart health line -- a
    quoted word, with nothing saying it was a KeyError, or where. The CLI's own
    top-level handler writes `f"{type(e).__name__}: {e}"`; this one does not.
    """
    init_db(tmp_db)

    def handler(request: httpx.Request) -> httpx.Response:
        entry = json.loads(request.content)[0]
        if entry["url"] == URL_A:
            raise KeyError("key")
        return httpx.Response(200, json={"successful": {"0": {"key": entry["key"]}}})

    caplog.set_level(logging.DEBUG, logger=PACKAGE_LOGGER)
    with _client(handler) as z:
        result = _capture(tmp_db, z, f"see {URL_A} and {URL_B}")

    # Positive control: the neighbour captured; the failure was recorded as one.
    assert result.urls_new == 1
    [failure] = result.errors
    assert (failure.url, failure.code) == (URL_A, "unexpected")
    [logged] = [r for r in _package_records(caplog) if r[1] == "ERROR"]
    assert logged[2].startswith(f"Unexpected error for {URL_A}: ")
    # The defect: neither surface says what kind of failure this was.
    missing_type = [
        name
        for name, text in (("log record", logged[2]), ("capture.log message", failure.message))
        if "KeyError" not in text
    ]
    with known_defect():
        assert missing_type == []


# --- secrets ------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="an API key with a stray CR (CRLF secrets.env) is echoed by h11's "
    "'Illegal header value' error into stderr, capture.log and the SessionStart health line",
)
def test_a_malformed_api_key_never_reaches_any_capture_log_surface(
    tmp_path, monkeypatch, capsys, zotero_server
):
    """A secrets.env saved with CRLF endings: the hooks `source` it, so the key
    arrives as `<key>\\r`. h11 refuses the header with
    `LocalProtocolError("Illegal header value b'Bearer <key>\\r'")`, and capture's
    catch-all handler writes that text, key included, to the hook's stderr
    (= capture.log), into the capture.log JSON `errors`, and from there the
    SessionStart health check prints it into the session.

    Every surface is collected and checked in ONE assertion, so the failure
    lists all of them and a fix that closes only one still fails.
    """
    base, server = zotero_server

    # Positive control: the same harness with a clean key captures, and the
    # capture.log line exists -- so "no secret found" below cannot pass vacuously.
    good = tmp_path / "good"
    code, out, text = _run_hook_main(monkeypatch, capsys, base, good, SECRET, f"see {URL_A}")
    assert (code, out.err, _records(text)[0]["urls_new"]) == (0, "", 1)

    bad = tmp_path / "bad"
    code, out, text = _run_hook_main(monkeypatch, capsys, base, bad, SECRET + "\r", f"see {URL_B}")
    assert code == 0
    [rec] = _records(text)
    assert rec["urls_seen"] == 1  # the run happened and was recorded

    capsys.readouterr()
    health_cli.main([])
    health_out = capsys.readouterr().out

    surfaces = {
        "hook stderr (capture.log)": out.err,
        "capture.log JSON line": text,
        "SessionStart health output": health_out,
    }
    leaking = sorted(name for name, body in surfaces.items() if SECRET in body)
    with known_defect():
        assert leaking == []


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="--triage with a CR-terminated API key writes the key into stderr "
    "(logging.exception traceback) and the capture-bootstrap-error event detail",
)
def test_a_triage_failure_never_writes_the_api_key(tmp_path, zotero_server):
    """The other handler: cli.main's top-level `except Exception`, which logs a
    traceback via the root logger and writes `type: message` into a bootstrap
    event. Driven as a real process, so stderr is the real stream the hook
    appends to capture.log."""
    base, server = zotero_server
    server.items["ITEMKEY2"] = {
        "key": "ITEMKEY2",
        "version": 1,
        "data": {"url": URL_A, "title": "T", "tags": []},
    }

    def run(state: Path, api_key: str) -> tuple[subprocess.CompletedProcess, str]:
        db = state / "url_index.db"
        init_db(db)
        bind_identity(
            db, api_origin=base, library_type="user", library_id="LIB1", collection_key="COLL1"
        )
        insert_url(db, URL_A, "ITEMKEY2", date(2026, 12, 1))
        env = _zotero_env(base, state, api_key)
        env["PYTHONPATH"] = str(SCRIPTS_DIR)
        # This checkout's manifest, as the end-to-end tests do: otherwise the
        # staleness guard finds no install and says so on stderr.
        env["ZOTERO_PROVENANCE_INSTALLED_MANIFEST"] = str(
            PLUGIN_ROOT / ".claude-plugin" / "plugin.json"
        )
        proc = subprocess.run(
            [sys.executable, "-m", "zotero_capture", "--triage", URL_A],
            cwd=str(PLUGIN_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        log = state / "capture.log"
        return proc, (log.read_text(encoding="utf-8") if log.exists() else "")

    # Positive control: a clean key triages, and the PATCH carried the tag.
    proc, log = run(tmp_path / "good", SECRET)
    assert (proc.returncode, proc.stderr, log) == (0, "", "")
    assert [m for m, _, _ in server.seen] == ["GET", "PATCH"]
    assert "triaged" in [t["tag"] for t in server.items["ITEMKEY2"]["data"]["tags"]]

    proc, log = run(tmp_path / "bad", SECRET + "\r")
    surfaces = {"stderr": proc.stderr, "capture.log bootstrap event": log}
    leaking = sorted(name for name, body in surfaces.items() if SECRET in body)
    with known_defect():
        assert leaking == []


def test_github_token_is_never_logged_and_a_gh_failure_is_bounded(monkeypatch, caplog):
    """read_token: an env token is returned stripped with no log line; a gh
    failure is logged at INFO with its stderr cut at 120 characters."""
    caplog.set_level(logging.DEBUG, logger=PACKAGE_LOGGER)
    assert github_visibility.read_token({"GITHUB_TOKEN": f"  {SECRET}\r\n"}) == SECRET
    assert _package_records(caplog) == []

    def fake_run(*_a, **_k):
        return subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="e" * 300 + "\n")

    monkeypatch.setattr(github_visibility.subprocess, "run", fake_run)
    assert github_visibility.read_token({}) == ""
    assert _package_records(caplog) == [
        (
            "zotero_capture.github_visibility",
            "INFO",
            "gh could not supply a token: " + "e" * 120,
        )
    ]


def test_a_refused_github_request_names_the_repo_and_status_not_the_token(caplog):
    caplog.set_level(logging.DEBUG, logger=PACKAGE_LOGGER)
    status = {"code": 200}
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers["Authorization"])
        return httpx.Response(status["code"])

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        # Positive control: a 200 is VISIBLE and says nothing.
        assert github_visibility.repo_visibility(("o", "r"), client=c, token=SECRET) == "visible"
        assert _package_records(caplog) == []
        status["code"] = 401
        assert github_visibility.repo_visibility(("o", "r"), client=c, token=SECRET) == "unknown"

    assert sent == [f"Bearer {SECRET}"] * 2
    assert _package_records(caplog) == [
        (
            "zotero_capture.github_visibility",
            "WARNING",
            "GitHub refused the corroboration request for o/r (401); treating as unknown",
        )
    ]


# --- maintenance paths --------------------------------------------------------


def test_drain_names_the_url_and_error_for_each_failure_and_is_silent_on_recovery(tmp_db, caplog):
    init_db(tmp_db)
    url_c = "https://zp-audit-c.fixturehost.org/x"
    for i in range(RETRY_MAX_ATTEMPTS):
        enqueue_retry(
            tmp_db,
            url_canonical=URL_A,
            project="p",
            context=None,
            seen_date="2026-12-01",
            error=f"POST /items failed: 503 try {i}",
            now=f"2026-12-01T00:00:0{i}",
        )
    for url in (URL_B, url_c):
        enqueue_retry(
            tmp_db,
            url_canonical=url,
            project="p",
            context=None,
            seen_date="2026-12-02",
            error="first",
            now="2026-12-02T00:00:00",
        )

    def replay(entry):
        if entry["url_canonical"] == URL_B:
            raise RuntimeError("zotero down")
        # A clean run that wrote the item: drain counts a replay as recovered
        # only when the index then holds a Zotero item for the URL.
        insert_url(tmp_db, entry["url_canonical"], "RECOVKEY", date(2026, 12, 2))
        return CaptureResult()  # no errors, no deferrals

    caplog.set_level(logging.DEBUG, logger=PACKAGE_LOGGER)
    result = drain(tmp_db, replay=replay)

    assert (result.abandoned_urls, result.still_failing_urls, result.recovered_urls) == (
        [URL_A],
        [URL_B],
        [url_c],
    )
    assert sorted(_package_records(caplog)) == sorted(
        [
            (
                "zotero_capture.drain",
                "WARNING",
                f"giving up on {URL_A} after {RETRY_MAX_ATTEMPTS} attempts; "
                f"last error: POST /items failed: 503 try {RETRY_MAX_ATTEMPTS - 1}",
            ),
            ("zotero_capture.drain", "WARNING", f"retry raised for {URL_B}: zotero down"),
        ]
    )


def test_title_fetch_failures_log_at_the_level_their_kind_deserves(caplog):
    """A network failure is routine (DEBUG); an unexpected exception is a bug
    (WARNING). Both name the URL; both return the URL sentinel. A working
    fetch logs nothing."""
    caplog.set_level(logging.DEBUG, logger=PACKAGE_LOGGER)
    mode = {"m": "ok"}

    def handler(request: httpx.Request) -> httpx.Response:
        if mode["m"] == "net":
            raise httpx.ConnectError("connection refused", request=request)
        if mode["m"] == "bug":
            raise ValueError("parser exploded")
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html><head><title>Real Title</title></head><body>"
            + b"<p>"
            + b"prose " * 400
            + b"</p></body></html>",
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        assert fetch_title(URL_A, client=c) == "Real Title"
        assert [r for r in _package_records(caplog) if r[1] != "DEBUG"] == []
        caplog.clear()
        mode["m"] = "net"
        assert fetch_title(URL_A, client=c) == URL_A
        net = _package_records(caplog)
        caplog.clear()
        mode["m"] = "bug"
        assert fetch_title(URL_A, client=c) == URL_A
        bug = _package_records(caplog)

    assert net == [
        (
            "zotero_capture.title_fetcher",
            "DEBUG",
            f"title fetch failed for {URL_A}: connection refused",
        )
    ]
    assert bug == [
        (
            "zotero_capture.title_fetcher",
            "WARNING",
            f"unexpected title fetch error for {URL_A}: parser exploded",
        )
    ]

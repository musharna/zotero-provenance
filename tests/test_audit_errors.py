"""Audit, category 'errors': every raise and error path reachable from the
public entry points.

For each path the questions are the same three: is the exception the type the
caller is told to expect, does its message name the input that was bad, and is
anything swallowed or logged-and-ignored on the way out.

Nothing here talks to a real Zotero library or the network. The Zotero Web API
is an in-memory fake (`Library`) behind `httpx.MockTransport`, so every test
still drives the REAL `ZoteroClient` -- its status handling, its error text and
its retry loops -- rather than a MagicMock that would only echo the test's own
belief about them.

Tests marked `xfail(strict=True, raises=KnownDefect)` reproduce a real bug in
the current code. Each puts its positive control FIRST as a plain `assert`, and
only the statement that reproduces the defect runs inside `known_defect(...)`
(conftest.py), so a broken control is a failure, not the known bug. Strict
means the mark turns red the moment the bug is fixed, so it cannot outlive the
defect.
"""

from __future__ import annotations

import io
import json
import logging
import signal
import sqlite3
from datetime import date, datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path

import httpx
import pytest

from conftest import KnownDefect, known_defect
import zotero_capture.capture as cap
import zotero_capture.cli as cli
import zotero_capture.health_cli as health_cli
from zotero_capture.capture import (
    INDEX_IDENTITY_MISMATCH,
    STALE_ROOT_REFUSED,
    CaptureFailure,
    capture_message,
)
from zotero_capture.config import ConfigError, load_config
from zotero_capture.drain import drain
from zotero_capture.health_ledger import open_incident, open_incidents
from zotero_capture.logging_setup import HOOK_HANDLER_NAME, PACKAGE_LOGGER
from zotero_capture.sqlite_cache import (
    RETRY_QUEUE_MAX,
    bind_identity,
    enqueue_retry,
    init_db,
    lookup_url,
    reserve_url,
    retry_queue_depth,
    retry_queue_entries,
    set_zotero_key,
    update_last_seen,
)
from zotero_capture.title_fetcher import GuardedTransport, UnsafeHostError, fetch_title
from zotero_capture.zotero_client import ItemGone, ZoteroClient, ZoteroError

API_BASE = "https://zotero.invalid"
LIB = "424242"
COLL = "COLLAAAA"
PREFIX = f"/users/{LIB}"

URL = "https://fixturehost.org/paper"
OTHER = "https://fixturehost.org/other"

IDENTITY = {
    "api_origin": API_BASE,
    "library_type": "user",
    "library_id": LIB,
    "collection_key": COLL,
}


# --- a fake Zotero Web API --------------------------------------------------


class Library:
    """Just enough of /users/<id>/items for the paths under audit.

    `script[(method, path)]` is a list of canned answers consumed in order
    before the default behaviour applies; an Exception in it is raised from the
    transport, which is how httpx surfaces a timeout or a refused connection.
    """

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.script: dict[tuple[str, str], list] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.calls.append((method, path))
        queued = self.script.get((method, path))
        if queued:
            answer = queued.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if not path.startswith(PREFIX):
            return httpx.Response(500, text=f"unexpected path {path}")
        rest = path[len(PREFIX) :]
        if method == "POST" and rest == "/items":
            successful = {}
            for i, obj in enumerate(json.loads(request.content)):
                self.items[obj["key"]] = {"version": 1, "data": dict(obj)}
                successful[str(i)] = {"key": obj["key"]}
            return httpx.Response(
                200, json={"successful": successful, "success": {}, "unchanged": {}, "failed": {}}
            )
        if rest.startswith("/items/"):
            key = rest.split("/")[2]
            item = self.items.get(key)
            if item is None:
                return httpx.Response(404, text="Item not found")
            if method == "GET":
                return httpx.Response(
                    200,
                    json={"key": key, "version": item["version"], "data": item["data"]},
                    headers={"Last-Modified-Version": str(item["version"])},
                )
            if method == "PATCH":
                if request.headers.get("If-Unmodified-Since-Version") != str(item["version"]):
                    return httpx.Response(412, text="Item has been modified")
                item["data"].update(json.loads(request.content))
                item["version"] += 1
                return httpx.Response(204)
        if method == "GET" and rest == "/items":
            return httpx.Response(200, json=[])
        return httpx.Response(500, text=f"unhandled {method} {path}")

    def client(self) -> ZoteroClient:
        return ZoteroClient(
            api_key="test-key",
            library_id=LIB,
            library_type="user",
            web_sources_collection_key=COLL,
            transport=httpx.MockTransport(self.handler),
        )

    def tags(self, key: str) -> set[str]:
        return {t["tag"] for t in self.items[key]["data"].get("tags", [])}

    def posts(self) -> int:
        return sum(1 for m, p in self.calls if m == "POST")


def _item_path(key: str) -> str:
    return f"{PREFIX}/items/{key}"


def _add_item(lib: Library, key: str, url: str, **data) -> None:
    lib.items[key] = {"version": 7, "data": {"key": key, "url": url, "title": "T", **data}}


@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    """No live state: the API base, HOME, the state dir and the env all local.

    `cli.main` installs a SIGTERM handler and a package log handler bound to
    whatever sys.stderr was at the time; both are put back so a later test in
    the session does not inherit them.
    """
    monkeypatch.setenv("ZOTERO_API_BASE", API_BASE)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ZOTERO_SECRETS_FILE", str(tmp_path / "no-secrets.env"))
    for var in (
        "ZOTERO_CAPTURE_DISABLE",
        "ZOTERO_CAPTURE_PROJECT",
        "ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS",
        "ZOTERO_CAPTURE_WORKER_DEADLINE_S",
        "XDG_STATE_HOME",
        "GITHUB_TOKEN",
        "ZOTERO_API_KEY",
        "ZOTERO_LIBRARY_ID",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY",
        "ZOTERO_LIBRARY_TYPE",
    ):
        monkeypatch.delenv(var, raising=False)
    old_term = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, old_term)
    pkg = logging.getLogger(PACKAGE_LOGGER)
    for h in list(pkg.handlers):
        if getattr(h, "name", None) == HOOK_HANDLER_NAME:
            pkg.removeHandler(h)


@pytest.fixture
def db(tmp_path) -> Path:
    path = tmp_path / "index.db"
    init_db(path)
    return path


def _capture(
    db: Path, lib: Library, message: str, *, today=date(2026, 5, 5), title="A Title", **kw
):
    return capture_message(
        message=message,
        project_slug="proj",
        context=None,
        today=today,
        db_path=db,
        zotero=kw.pop("zotero", None) or lib.client(),
        title_fetcher=kw.pop("title_fetcher", lambda url: title),
        **kw,
    )


def _state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def _events(tmp_path: Path) -> list[dict]:
    log = _state(tmp_path) / "capture.log"
    if not log.exists():
        return []
    out = []
    for line in log.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _with_credentials(monkeypatch, lib: Library) -> None:
    monkeypatch.setenv("ZOTERO_API_KEY", "test-key")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", LIB)
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", COLL)
    monkeypatch.setattr(cli, "build_client", lambda config, **kw: lib.client())
    monkeypatch.setattr(cli, "fetch_title", lambda url, **kw: "A Title")


# --- config -----------------------------------------------------------------


FULL_ENV = {
    "ZOTERO_API_KEY": "k",
    "ZOTERO_LIBRARY_ID": LIB,
    "ZOTERO_WEBSOURCES_COLLECTION_KEY": COLL,
}


def test_config_error_names_exactly_the_missing_variables():
    # Present-but-empty counts as missing: an exported empty key is not a key.
    with pytest.raises(ConfigError) as exc:
        load_config({"ZOTERO_API_KEY": "k", "ZOTERO_LIBRARY_ID": ""})
    assert str(exc.value).splitlines()[0] == (
        "missing required environment variable(s): "
        "ZOTERO_LIBRARY_ID, ZOTERO_WEBSOURCES_COLLECTION_KEY"
    )

    cfg = load_config(dict(FULL_ENV, ZOTERO_CAPTURE_STATE_DIR="/state"))
    assert (cfg.api_key, cfg.library_id, cfg.collection_key, cfg.library_type) == (
        "k",
        LIB,
        COLL,
        "user",
    )
    assert cfg.db_path == Path("/state/url_index.db")


def test_config_error_names_the_rejected_library_type():
    with pytest.raises(ConfigError) as exc:
        load_config(dict(FULL_ENV, ZOTERO_LIBRARY_TYPE="groups"))
    assert str(exc.value) == "ZOTERO_LIBRARY_TYPE must be 'user' or 'group', got 'groups'"

    assert load_config(dict(FULL_ENV, ZOTERO_LIBRARY_TYPE="group")).library_type == "group"


# --- cli.main: the hook and /triage entry point -----------------------------


def test_a_failing_failure_reporter_says_so_on_stderr(tmp_path, monkeypatch, capsys):
    """The bootstrap reporter is best-effort but must not fail silently.

    The state dir is a regular FILE, so mkdir under it fails (not a permission
    bit, which root ignores). The event must reach stderr as JSON naming the
    event it could not record.
    """
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(blocker))

    assert cli.main(["--message", "see https://fixturehost.org/a"]) == 0

    err_lines = capsys.readouterr().err.splitlines()
    assert err_lines[0] == (
        "zotero-provenance: missing required environment variable(s): "
        "ZOTERO_API_KEY, ZOTERO_LIBRARY_ID, ZOTERO_WEBSOURCES_COLLECTION_KEY"
    )
    reported = [json.loads(line) for line in err_lines if line.startswith("{")]
    assert [r["event"] for r in reported] == ["capture-bootstrap-error"]
    assert reported[0]["detail"].startswith("could not record configuration-error: ")
    assert str(blocker) in reported[0]["detail"]

    # Positive control: with a usable state dir the same failure is a log line.
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(_state(tmp_path)))
    assert cli.main(["--message", "see https://fixturehost.org/a"]) == 0
    assert [e["event"] for e in _events(tmp_path)] == ["configuration-error"]


def test_an_unexpected_failure_is_recorded_with_its_type_and_never_blocks_the_turn(
    tmp_path, monkeypatch, caplog
):
    lib = Library()
    _with_credentials(monkeypatch, lib)

    def broken_slug(cwd):
        raise RuntimeError(f"cannot read {cwd}")

    monkeypatch.setattr(cli, "derive_slug", broken_slug)
    with caplog.at_level(logging.ERROR):
        assert cli.main(["--cwd", "/proj/x", "--message", f"see {URL}"]) == 0

    events = [e for e in _events(tmp_path) if e.get("event")]
    assert [(e["event"], e["detail"]) for e in events] == [
        ("capture-bootstrap-error", "RuntimeError: cannot read /proj/x")
    ]
    assert any(r.exc_info for r in caplog.records), "the traceback must be logged, not dropped"
    assert lib.calls == []

    # Positive control: the same invocation with a working slug captures.
    monkeypatch.setattr(cli, "derive_slug", lambda cwd: "x")
    assert cli.main(["--cwd", "/proj/x", "--message", f"see {URL}"]) == 0
    assert lib.posts() == 1
    assert lookup_url(_state(tmp_path) / "url_index.db", URL)["zotero_key"] in lib.items


def test_triage_names_the_canonical_url_it_could_not_find_and_tags_one_it_can(
    tmp_path, monkeypatch, capsys
):
    lib = Library()
    _with_credentials(monkeypatch, lib)
    assert cli.main(["--message", f"see {URL}"]) == 0
    key = lookup_url(_state(tmp_path) / "url_index.db", URL)["zotero_key"]
    capsys.readouterr()

    # Not captured: exit 2, and the message names the CANONICAL form looked up.
    assert cli.main(["--triage", "https://FIXTUREHOST.org/other/#frag"]) == 2
    assert capsys.readouterr().err == f"URL not found in capture cache: {OTHER}\n"
    assert "triaged" not in lib.tags(key)

    assert cli.main(["--triage", URL]) == 0
    assert "triaged" in lib.tags(key)


def test_triage_refuses_a_foreign_index_and_a_stale_root_before_any_request(
    tmp_path, monkeypatch, capsys
):
    lib = Library()
    _with_credentials(monkeypatch, lib)
    assert cli.main(["--message", f"see {URL}"]) == 0
    db = _state(tmp_path) / "url_index.db"
    capsys.readouterr()
    calls_before = len(lib.calls)

    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE index_identity SET collection_key = 'ELSEWHER'")
    assert cli.main(["--triage", URL]) == 2
    err = capsys.readouterr().err
    assert err.startswith(f"zotero-provenance: {db} indexes ")
    assert err.rstrip().endswith("(differing: collection_key)")
    assert len(lib.calls) == calls_before

    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE index_identity SET collection_key = ?", (COLL,))
    monkeypatch.setattr(cli, "installed_version", lambda: "0.0.1")
    assert cli.main(["--triage", URL]) == 3
    err = capsys.readouterr().err
    assert err.startswith("zotero-provenance: refusing to triage: ")
    assert f"running plugin version {cli.__version__}, but 0.0.1 is installed" in err
    assert len(lib.calls) == calls_before

    # Positive control: identity and version both current -> the write happens.
    monkeypatch.setattr(cli, "installed_version", lambda: cli.__version__)
    assert cli.main(["--triage", URL]) == 0
    assert len(lib.calls) > calls_before


def test_triage_of_a_deleted_item_fails_loudly_with_the_key(tmp_path, monkeypatch, caplog):
    lib = Library()
    _with_credentials(monkeypatch, lib)
    assert cli.main(["--message", f"see {URL}", "--triage", URL]) == 2  # not captured yet
    assert cli.main(["--message", f"see {URL}"]) == 0
    key = lookup_url(_state(tmp_path) / "url_index.db", URL)["zotero_key"]

    # Positive control first: a live item triages.
    assert cli.main(["--triage", URL]) == 0
    assert "triaged" in lib.tags(key)

    del lib.items[key]
    with caplog.at_level(logging.ERROR):
        assert cli.main(["--triage", URL]) == 1
    errors = [e for e in _events(tmp_path) if e.get("event") == "capture-bootstrap-error"]
    assert [e["detail"] for e in errors] == [f"ItemGone: item {key} no longer exists"]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="cli.main dispatches triage on `if args.triage:`, so `--triage ''` runs a capture and exits 0",
)
def test_an_empty_triage_url_is_refused_not_run_as_a_capture(tmp_path, monkeypatch, capsys):
    """/triage with no argument expands to `--triage ""`.

    The command's own doc says an uncaptured URL exits non-zero with `URL not
    found in capture cache:`. Every other branch of main() tests `triage is
    None`; the dispatch alone tests truthiness, so the empty string falls
    through to run_capture, which reads stdin as the message, writes a capture
    log line, and returns 0 -- which /triage reports as "the tag was added".
    """
    lib = Library()
    _with_credentials(monkeypatch, lib)
    assert cli.main(["--message", f"see {URL}"]) == 0
    captures_before = len([e for e in _events(tmp_path) if "urls_seen" in e])
    capsys.readouterr()

    # Positive control: a real URL takes the triage branch.
    assert cli.main(["--triage", URL]) == 0

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    rc = cli.main(["--triage", ""])
    captures_after = len([e for e in _events(tmp_path) if "urls_seen" in e])
    with known_defect():
        assert (rc, captures_after) == (2, captures_before)


def test_worker_deadline_override_accepts_digits_and_ignores_junk(monkeypatch):
    for raw, expected in (("45", 45), ("", 120), ("abc", 120), ("0", 120), ("-5", 120)):
        monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", raw)
        assert cli._worker_deadline() == expected, raw


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="cli._worker_deadline guards int() with str.isdigit(), which accepts '²', so int() raises ValueError in the worker",
)
def test_worker_deadline_override_ignores_a_digit_that_is_not_decimal(monkeypatch):
    """`'²'.isdigit()` is True and `int('²')` raises. The call sits after the
    fork, outside every handler in main(), so the worker dies with a traceback
    in capture.log and no capture -- the hook has already returned 0."""
    monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", "45")
    assert cli._worker_deadline() == 45
    monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", "²")
    with known_defect(ValueError):
        assert cli._worker_deadline() == cli.WORKER_DEADLINE_S


# --- capture_message: how each per-URL failure is classified ----------------


def test_a_refused_post_is_named_classified_and_queued(db):
    lib = Library()
    lib.script[("POST", f"{PREFIX}/items")] = [httpx.Response(500, text="Internal error")]

    result = _capture(db, lib, f"See {URL} and {OTHER}")

    assert result.errors == [
        CaptureFailure(
            url=URL, code="zotero_error", message="POST /items failed: 500 Internal error"
        )
    ]
    assert [e["url_canonical"] for e in retry_queue_entries(db)] == [URL]
    assert retry_queue_entries(db)[0]["last_error"] == "POST /items failed: 500 Internal error"
    # The POST went out, so the claim stands for _resolve_claim to settle.
    row = lookup_url(db, URL)
    assert (row["zotero_key"], bool(row["pending_key"])) == ("", True)
    # Positive control: the next URL in the same message is unaffected.
    assert result.urls_new == 1
    assert lookup_url(db, OTHER)["zotero_key"] in lib.items


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="capture.py enqueues a failed POST twice (issued branch, then ZoteroError branch): one failure counts 2 of RETRY_MAX_ATTEMPTS",
)
def test_one_failed_post_counts_one_retry_attempt(db):
    """Both handlers call enqueue_retry for the same failure; the second one
    finds the row and increments it. With RETRY_MAX_ATTEMPTS = 5 an entry is
    abandoned after three real failures, and the drain report says five."""
    lib = Library()
    lib.script[("POST", f"{PREFIX}/items")] = [httpx.Response(500, text="Internal error")]

    result = _capture(db, lib, f"See {URL} and {OTHER}")

    assert result.urls_new == 1  # positive control: OTHER landed
    assert [e["url_canonical"] for e in retry_queue_entries(db)] == [URL]
    with known_defect():
        assert retry_queue_entries(db)[0]["attempts"] == 1


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="a Zotero timeout on a recurring URL is code 'unexpected' and never queued; only ZoteroError is queued, and the client does not wrap httpx errors",
)
def test_a_timed_out_retag_is_queued_like_any_other_failed_write(db):
    """The ZoteroError branch queues because "every other recovery path needs
    the URL to be cited AGAIN". A read timeout from the same API, on the same
    write, is not a ZoteroError -- ZoteroClient lets httpx exceptions through --
    so it falls to `except Exception`, is logged, and the day's sighting is gone
    unless the source is cited again."""
    lib = Library()
    _capture(db, lib, f"See {URL} and {OTHER}", today=date(2026, 5, 5))
    key = lookup_url(db, URL)["zotero_key"]
    other_key = lookup_url(db, OTHER)["zotero_key"]
    lib.script[("GET", _item_path(key))] = [httpx.ReadTimeout("timed out")]

    result = _capture(db, lib, f"See {URL} and {OTHER}", today=date(2026, 5, 6))

    assert "seen:2026-05-06" in lib.tags(other_key)  # positive control
    assert [(e.url, e.message) for e in result.errors] == [(URL, "timed out")]
    with known_defect():
        assert [(e["url_canonical"], e["seen_date"]) for e in retry_queue_entries(db)] == [
            (URL, "2026-05-06")
        ]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="capture.py discards enqueue_retry's False on the issued-POST path, so a full queue drops a timed-out POST without 'retry_queue_full'",
)
def test_a_full_queue_is_reported_when_an_issued_post_times_out(db):
    """The ZoteroError branch checks enqueue_retry's result and reports overflow;
    the issued-POST branch (capture.py, `except BaseException`) throws it away.
    A timeout is not a ZoteroError, so nothing else enqueues it either."""
    for i in range(RETRY_QUEUE_MAX):
        enqueue_retry(
            db,
            url_canonical=f"https://fixturehost.org/q{i}",
            project="p",
            context=None,
            seen_date="2026-05-01",
            error="x",
            now="2026-05-01T00:00:00+00:00",
        )
    lib = Library()
    lib.script[("POST", f"{PREFIX}/items")] = [httpx.ReadTimeout("timed out")]

    result = _capture(db, lib, f"See {URL} and {OTHER}")

    assert result.urls_new == 1  # positive control: OTHER landed
    assert (result.errors[0].url, result.errors[0].message) == (URL, "timed out")
    with known_defect():
        assert [e.code for e in result.errors] == ["unexpected", "retry_queue_full"]


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda lib, key: lib.items.pop(key), "item {key} no longer exists"),
        (lambda lib, key: lib.items[key]["data"].update(deleted=1), "item {key} is in the trash"),
    ],
    ids=["deleted", "trashed"],
)
def test_a_vanished_item_drops_its_row_and_names_the_key(db, mutate, message):
    lib = Library()
    _capture(db, lib, f"See {URL} and {OTHER}")
    key = lookup_url(db, URL)["zotero_key"]
    other_key = lookup_url(db, OTHER)["zotero_key"]
    mutate(lib, key)

    result = _capture(db, lib, f"See {URL} and {OTHER}", today=date(2026, 5, 6))

    assert result.errors == [
        CaptureFailure(url=URL, code="item_gone", message=message.format(key=key))
    ]
    assert lookup_url(db, URL) is None
    assert result.urls_recurring == 1
    assert "seen:2026-05-06" in lib.tags(other_key)


def test_an_unwritable_ledger_refuses_the_write_and_releases_the_claim(db, tmp_path):
    """A stale root must journal before it writes; when it cannot, nothing is
    written and nothing is left claimed."""
    lib = Library()
    unwritable = tmp_path / "ledger-is-a-dir"
    unwritable.mkdir()
    roots = {"running_root": "/roots/new", "pinned_root": "/roots/old", "incident_id": "cap1"}

    result = _capture(db, lib, f"See {URL}", ledger_path=unwritable, **roots)

    assert lib.posts() == 0
    assert lookup_url(db, URL) is None
    assert [(e.url, e.code, e.message) for e in result.errors] == [
        (URL, "unexpected", "unable to open database file")
    ]

    # Positive control: a writable ledger lets the same write through, journalled.
    ledger = tmp_path / "health.db"
    result = _capture(db, lib, f"See {URL}", ledger_path=ledger, **roots)
    assert (result.errors, result.urls_new, lib.posts()) == ([], 1, 1)
    assert [(i["url"], i["kind"]) for i in open_incidents(ledger)] == [(URL, "stale")]


def test_a_failed_claim_link_is_reported_and_the_capture_still_happens(db, monkeypatch):
    def broken_claim(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(cap, "record_claim", broken_claim)
    lib = Library()

    result = _capture(db, lib, f"See {URL}")

    assert result.errors == [CaptureFailure(url=URL, code="claim_link", message="disk I/O error")]
    assert (result.claims_recorded, result.urls_new) == (0, 1)
    assert lookup_url(db, URL)["zotero_key"] in lib.items


def test_a_foreign_index_is_refused_with_its_kind_before_any_request(db):
    bind_identity(db, **IDENTITY)
    reserve_url(db, OTHER, date(2026, 5, 1))
    lib = Library()

    result = _capture(db, lib, f"See {URL}", identity=dict(IDENTITY, collection_key="ELSEWHER"))

    assert result.refused_kind == INDEX_IDENTITY_MISMATCH
    assert "(differs on: collection_key)" in result.refused
    assert (result.urls_seen, result.errors, lib.calls) == (0, [], [])

    result = _capture(db, lib, f"See {URL}", identity=IDENTITY)
    assert (result.refused, result.urls_new) == (None, 1)


# --- the Zotero client: status codes become named errors --------------------


def test_item_exists_answers_absent_and_trashed_and_names_a_failure():
    lib = Library()
    _add_item(lib, "LIVE2345", URL)
    _add_item(lib, "TRSH2345", URL, deleted=1)
    lib.script[("GET", _item_path("DOWN2345"))] = [httpx.Response(500, text="upstream down")]
    z = lib.client()

    assert z.item_exists("LIVE2345") is True
    assert z.item_exists("TRSH2345") is False
    assert z.item_exists("NONE2345") is False
    with pytest.raises(ZoteroError) as exc:
        z.item_exists("DOWN2345")
    assert str(exc.value) == "GET /items/DOWN2345 failed: 500 upstream down"
    assert not isinstance(exc.value, ItemGone)


def test_add_tags_refuses_a_removed_item_with_itemgone_naming_it():
    lib = Library()
    _add_item(lib, "LIVE2345", URL)
    _add_item(lib, "TRSH2345", URL, deleted=1)
    z = lib.client()

    with pytest.raises(ItemGone) as gone:
        z.add_tags("NONE2345", ["x"])
    assert str(gone.value) == "item NONE2345 no longer exists"
    with pytest.raises(ItemGone) as trashed:
        z.add_tags("TRSH2345", ["x"])
    assert str(trashed.value) == "item TRSH2345 is in the trash"
    assert "tags" not in lib.items["TRSH2345"]["data"]

    assert z.add_tags("LIVE2345", ["x"]) is True
    assert lib.tags("LIVE2345") == {"x"}


def test_add_tags_gives_up_on_endless_contention_with_a_named_error():
    lib = Library()
    _add_item(lib, "BUSY2345", URL)
    _add_item(lib, "ONCE2345", URL)
    lib.script[("PATCH", _item_path("BUSY2345"))] = [httpx.Response(412)] * 3
    lib.script[("PATCH", _item_path("ONCE2345"))] = [httpx.Response(412)]
    z = lib.client()

    with pytest.raises(ZoteroError) as exc:
        z.add_tags("BUSY2345", ["x"])
    assert str(exc.value) == (
        "PATCH /items/BUSY2345 kept losing to a concurrent write after 3 attempts"
    )
    assert "tags" not in lib.items["BUSY2345"]["data"]

    assert z.add_tags("ONCE2345", ["x"]) is True
    assert lib.tags("ONCE2345") == {"x"}


def test_post_reports_failed_and_empty_batches_with_the_server_body():
    lib = Library()
    path = f"{PREFIX}/items"
    failed = {"0": {"code": 412, "message": "Item ABCD2345 already exists"}}
    lib.script[("POST", path)] = [
        httpx.Response(200, json={"successful": {}, "failed": failed}),
        httpx.Response(200, json={"successful": {}, "failed": {}}),
        httpx.Response(403, text="Forbidden"),
    ]
    z = lib.client()
    post = dict(url_canonical=URL, title="T", access_date="2026-05-05", tags=[])

    with pytest.raises(ZoteroError) as one:
        z.post_webpage_item(item_key="ABCD2345", **post)
    assert str(one.value) == f"POST /items had failed entries: {failed}"
    with pytest.raises(ZoteroError) as two:
        z.post_webpage_item(item_key="ABCD2345", **post)
    assert str(two.value) == (
        "POST /items returned no successful entries: {'successful': {}, 'failed': {}}"
    )
    with pytest.raises(ZoteroError) as three:
        z.post_webpage_item(item_key="ABCD2345", **post)
    assert str(three.value) == "POST /items failed: 403 Forbidden"

    assert z.post_webpage_item(item_key="ABCD2345", **post) == "ABCD2345"
    assert lib.items["ABCD2345"]["data"]["url"] == URL


@pytest.mark.parametrize(
    ("call", "label"),
    [
        (lambda z, k: z.trash_item(k, expect_url=URL), "trash"),
        (lambda z, k: z.record_content_hash(k, "ab" * 32, expect_url=URL), "extra"),
        (lambda z, k: z._patch_item_url(k, OTHER, expect_url=URL), "url"),
    ],
    ids=["trash", "extra", "url"],
)
def test_each_guarded_write_names_its_field_on_failure_and_false_when_gone(call, label):
    lib = Library()
    _add_item(lib, "FAIL2345", URL)
    _add_item(lib, "GOOD2345", URL)
    lib.script[("PATCH", _item_path("FAIL2345"))] = [httpx.Response(400, text="Bad field")]
    z = lib.client()

    with pytest.raises(ZoteroError) as exc:
        call(z, "FAIL2345")
    assert str(exc.value) == f"PATCH /items/FAIL2345 ({label}) failed: 400 Bad field"
    assert call(z, "NONE2345") is False
    _add_item(lib, "MOVD2345", OTHER)
    assert call(z, "MOVD2345") is False, "an item that is no longer the one selected"
    assert lib.items["MOVD2345"]["version"] == 7, "a refused write must not PATCH"

    assert call(z, "GOOD2345") is True
    assert lib.items["GOOD2345"]["version"] == 8


def test_query_by_tag_names_the_status_and_body():
    lib = Library()
    z = lib.client()
    assert z.query_by_tag("triaged") == []
    lib.script[("GET", f"{PREFIX}/items")] = [httpx.Response(403, text="Forbidden")]
    with pytest.raises(ZoteroError) as exc:
        z.query_by_tag("triaged")
    assert str(exc.value) == "GET /items failed: 403 Forbidden"


# --- title fetching: the SSRF guard and the "never raise" contract ----------


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text="ok", headers={"X-Seen-Host": request.headers["Host"]})


def test_the_fetch_guard_names_the_host_and_the_address_it_refused():
    def resolve(host):
        return {
            "public.test": [ip_address("93.184.216.34")],
            "inside.test": [ip_address("93.184.216.34"), ip_address("10.0.0.7")],
            "empty.test": [],
        }[host]

    with httpx.Client(transport=GuardedTransport(httpx.MockTransport(_ok), resolve=resolve)) as c:
        with pytest.raises(UnsafeHostError) as private:
            c.get("http://inside.test/x")
        assert str(private.value) == "inside.test resolves to 10.0.0.7, which is not public"
        with pytest.raises(UnsafeHostError) as nothing:
            c.get("http://empty.test/x")
        assert str(nothing.value) == "empty.test resolves to nothing"
        with pytest.raises(UnsafeHostError) as literal:
            c.get("http://127.0.0.1:8080/x")
        assert str(literal.value) == "127.0.0.1 resolves to 127.0.0.1, which is not public"

        resp = c.get("http://public.test/x")
        assert (resp.status_code, resp.headers["X-Seen-Host"]) == (200, "public.test")


def test_the_fetch_guard_fails_closed_on_a_lookup_error():
    def resolve(host):
        if host == "nxdomain.test":
            raise OSError(-2, "Name or service not known")
        return [ip_address("93.184.216.34")]

    with httpx.Client(transport=GuardedTransport(httpx.MockTransport(_ok), resolve=resolve)) as c:
        with pytest.raises(UnsafeHostError) as exc:
            c.get("http://nxdomain.test/")
        assert (
            str(exc.value) == "nxdomain.test does not resolve: [Errno -2] Name or service not known"
        )
        assert isinstance(exc.value.__cause__, OSError)
        assert c.get("http://fine.test/").status_code == 200


def _github(payload: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.github.com"
        return httpx.Response(200, json=payload)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_title_turns_transport_failures_into_the_url_sentinel():
    def down(request):
        raise httpx.ConnectError("connection refused")

    with httpx.Client(transport=httpx.MockTransport(down)) as c:
        assert fetch_title("https://fixturehost.org/page", client=c) == (
            "https://fixturehost.org/page"
        )
    with _github({"full_name": "octo/repo", "description": "A repo"}) as c:
        assert fetch_title("https://github.com/octo/repo", client=c) == "octo/repo: A repo"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="title_fetcher._github_title returns a non-str full_name, and _clean_title raises TypeError outside fetch_title's try",
)
def test_fetch_title_returns_the_url_for_a_malformed_github_payload():
    """fetch_title promises "Return URL on any failure". `_github_title` checks
    only that `full_name` is truthy, so `{"full_name": 42}` returns 42, and the
    normalisation step -- outside the try that enforces the contract -- raises.
    In capture that happens before the POST: the claim is released and the URL
    is recorded as 'unexpected', but not queued, so the citation is lost."""
    with _github({"full_name": "octo/repo"}) as c:
        assert fetch_title("https://github.com/octo/repo", client=c) == "octo/repo"
    with _github({"full_name": 42}) as c, known_defect(TypeError):
        assert fetch_title("https://github.com/octo/repo", client=c) == (
            "https://github.com/octo/repo"
        )


# --- the drain ------------------------------------------------------------


def _replay_into(db: Path, lib: Library):
    def replay(entry):
        return capture_message(
            message=entry["url_canonical"],
            project_slug=entry["project"],
            context=entry["context"],
            today=date.fromisoformat(entry["seen_date"]),
            db_path=db,
            zotero=lib.client(),
            title_fetcher=lambda url: "A Title",
        )

    return replay


def _queue(db: Path, url: str) -> None:
    assert enqueue_retry(
        db,
        url_canonical=url,
        project="proj",
        context=None,
        seen_date="2026-05-05",
        error="POST /items failed: 500",
        now="2026-05-05T00:00:00+00:00",
    )


def test_a_replay_that_raises_is_still_failing_and_stays_queued(db, caplog):
    lib = Library()
    _queue(db, URL)

    def boom(entry):
        raise RuntimeError(f"replay exploded on {entry['url_canonical']}")

    with caplog.at_level(logging.WARNING):
        result = drain(db, replay=boom)
    assert (result.recovered, result.still_failing_urls) == (0, [URL])
    assert retry_queue_depth(db) == 1
    assert f"retry raised for {URL}: replay exploded on {URL}" in caplog.text

    result = drain(db, replay=_replay_into(db, lib))
    assert (result.recovered_urls, retry_queue_depth(db)) == ([URL], 0)


def test_a_refused_replay_is_not_reported_as_recovered(db, monkeypatch):
    """capture_message returns a refusal with an EMPTY errors list -- that is
    what `refused` is for -- and drain() only looks at errors and
    urls_deferred. A drain run from a superseded root therefore prints
    "recovered: <url>", deletes the only record that the write is owed, and
    nothing was written."""
    lib = Library()
    _queue(db, URL)
    result = drain(db, replay=_replay_into(db, lib))
    assert (result.recovered_urls, lib.posts()) == ([URL], 1)  # positive control

    _queue(db, OTHER)
    monkeypatch.setattr(cap, "installed_version", lambda: "0.0.1")
    outcomes = []
    inner = _replay_into(db, lib)
    result = drain(db, replay=lambda entry: outcomes.append(inner(entry)) or outcomes[-1])
    assert [(o.refused_kind, o.errors) for o in outcomes] == [(STALE_ROOT_REFUSED, [])]
    assert lib.posts() == 1, "the refused replay wrote nothing"
    assert (result.recovered_urls, retry_queue_depth(db)) == ([], 1)


# --- the health check -------------------------------------------------------


def test_ack_names_each_unknown_id_and_fails_while_resolving_the_known_ones(tmp_path, capsys):
    ledger = _state(tmp_path) / "health.db"
    open_incident(
        ledger, incident_id="inc-1", url=URL, root="/r/a", pinned_root="/r/b", kind="stale", ts="t"
    )

    assert health_cli.main(["--ack", "inc-1", "typo-9"]) == 1
    out = capsys.readouterr()
    assert out.out == "zotero-provenance: resolved inc-1\n"
    assert out.err == "zotero-provenance: no open incident with id typo-9\n"
    assert open_incidents(ledger) == []

    open_incident(
        ledger, incident_id="inc-2", url=URL, root="/r/a", pinned_root="/r/b", kind="stale", ts="t"
    )
    assert health_cli.main(["--ack", "inc-2"]) == 0


def test_an_unreadable_log_is_an_error_not_healthy_silence(tmp_path, capsys):
    """A directory where the log should be. Only a MISSING log may be silent."""
    _state(tmp_path).mkdir(parents=True)
    assert health_cli.main([]) == 0
    assert capsys.readouterr().out == ""

    (_state(tmp_path) / "capture.log").mkdir()
    with pytest.raises(IsADirectoryError) as exc:
        health_cli.main([])
    assert exc.value.filename == str(_state(tmp_path) / "capture.log")


def test_a_junk_health_window_falls_back_to_the_default(monkeypatch):
    for raw, expected in (("abc", 24.0), ("", 24.0), ("6", 6.0), ("-3", 0.0)):
        monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raw)
        assert health_cli._window() == timedelta(hours=expected), raw


@pytest.mark.parametrize("raw", ["inf", "nan"])
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="health_cli._window catches only ValueError from float(); 'inf'/'nan' parse, then timedelta() raises and the SessionStart check crashes",
)
def test_a_non_finite_health_window_does_not_crash_the_check(tmp_path, monkeypatch, raw):
    """The module promises "Exits 0 no matter what". `inf` is what someone types
    to mean "never age out"; it raises OverflowError, and `nan` raises
    ValueError, from timedelta() -- after the guard that was meant to absorb a
    bad value. The error names neither the variable nor its value."""
    _state(tmp_path).mkdir(parents=True)
    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", "abc")
    assert health_cli.main([]) == 0  # positive control: junk falls back
    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raw)
    # inf raises OverflowError from timedelta(), nan raises ValueError.
    with known_defect(OverflowError, ValueError):
        assert health_cli.main([]) == 0


# --- the index ----------------------------------------------------------------


def test_a_negative_limit_is_refused_by_value_and_zero_is_honoured(db):
    _queue(db, URL)
    with pytest.raises(ValueError) as exc:
        retry_queue_entries(db, limit=-1)
    assert str(exc.value) == "limit must be >= 0, got -1"
    assert retry_queue_entries(db, limit=0) == []
    assert [e["url_canonical"] for e in retry_queue_entries(db, limit=None)] == [URL]


def test_touching_a_missing_row_names_the_url(db):
    reserve_url(db, URL, date(2026, 5, 1))
    set_zotero_key(db, URL, "ABCD2345")
    update_last_seen(db, URL, date(2026, 5, 9))
    assert lookup_url(db, URL)["last_seen"] == "2026-05-09"

    with pytest.raises(KeyError) as exc:
        update_last_seen(db, OTHER, date(2026, 5, 9))
    assert exc.value.args == (f"url_canonical not found in cache: {OTHER!r}",)


def test_a_stale_claim_is_settled_by_asking_zotero_and_a_failed_ask_is_named(db):
    """_resolve_claim's question to Zotero is itself an error path: a 500 there
    must surface as a named zotero_error, and leave the claim for next time."""
    old = (datetime.now(timezone.utc) - timedelta(seconds=cap.STALE_CLAIM_S + 60)).isoformat()
    with sqlite3.connect(db) as conn:
        for url, key in ((URL, "PEND2345"), (OTHER, "PEND6789")):
            conn.execute(
                "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen,"
                " pending_key, claimed_at) VALUES (?, '', '2026-05-01', '2026-05-01', ?, ?)",
                (url, key, old),
            )
    lib = Library()
    _add_item(lib, "PEND6789", OTHER)
    lib.script[("GET", _item_path("PEND2345"))] = [httpx.Response(503, text="maintenance")]

    result = _capture(db, lib, f"See {URL} and {OTHER}", today=date(2026, 5, 6))

    assert result.errors == [
        CaptureFailure(
            url=URL, code="zotero_error", message="GET /items/PEND2345 failed: 503 maintenance"
        )
    ]
    assert lookup_url(db, URL)["pending_key"] == "PEND2345"
    # Positive control: the other stale claim's item exists, so it completes.
    assert lookup_url(db, OTHER)["zotero_key"] == "PEND6789"
    assert result.urls_recurring == 1

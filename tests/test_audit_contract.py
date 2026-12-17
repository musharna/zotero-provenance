"""Contract audit: each public surface against what its signature and docs promise.

Every test pairs the defect assertion with a positive control on the valid path,
so a test cannot pass by everything being refused. No test reaches the network
or a real Zotero library: the Zotero client runs over `httpx.MockTransport`, and
capture runs against a mock client or that transport.

A test marked `xfail(strict=True)` reproduces a defect that is present today; it
turns into a hard failure (XPASS) the moment the defect is fixed, so whoever
fixes it must also drop the marker.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from conftest import KnownDefect, known_defect

import zotero_capture.capture as capture_mod
import zotero_capture.cli as cli
import zotero_capture.registry as registry
from zotero_capture import health_cli
from zotero_capture.capture import capture_message
from zotero_capture.claims import claim_for, record_claim, search_claims
from zotero_capture.config import Config, ConfigError, load_config
from zotero_capture.delta import BUCKET_KEYS, bucket_items, emit_markdown
from zotero_capture.doi_gate import doi_of
from zotero_capture.drain import DrainResult, drain, format_drain_report
from zotero_capture.health_ledger import open_incident
from zotero_capture.project_slug import derive_slug
from zotero_capture.sqlite_cache import (
    RETRY_MAX_ATTEMPTS,
    bind_identity,
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    reserve_url,
    retry_queue_depth,
    retry_queue_entries,
)
from zotero_capture.url_processing import NO_CAPTURE_MARKER
from zotero_capture.zotero_client import ItemGone, ZoteroClient, ZoteroError

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
CITED = "https://journal-site.net/paper"
DEFAULT_API = "https://api.zotero.org"


# --- helpers ------------------------------------------------------------------


class Recorder:
    """A Zotero stand-in at the HTTP layer: answers from a route table, keeps every request."""

    def __init__(self, routes: dict[tuple[str, str], httpx.Response]):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self.routes.get((request.method, request.url.path))
        if response is None:
            return httpx.Response(599, text=f"unrouted {request.method} {request.url.path}")
        return response


def _client(
    recorder: Recorder, *, library_type: str = "user", library_id: str = "123"
) -> ZoteroClient:
    return ZoteroClient(
        api_key="test-key",
        library_id=library_id,
        library_type=library_type,
        web_sources_collection_key="COLL1234",
        transport=httpx.MockTransport(recorder),
    )


def _item(key: str, *, url: str = CITED, tags=(), deleted: bool = False, version: int = 7):
    data = {"key": key, "url": url, "title": "A Title", "tags": [{"tag": t} for t in tags]}
    if deleted:
        data["deleted"] = 1
    return httpx.Response(
        200,
        json={"key": key, "version": version, "data": data},
        headers={"Last-Modified-Version": str(version)},
    )


def _load_script(name: str):
    """Import a scripts/*.py CLI as a module without running its __main__ block."""
    spec = importlib.util.spec_from_file_location(f"audit_{name}", SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _zotero_env(monkeypatch, state: Path, *, library_id: str, collection: str) -> None:
    for var in list(os.environ):
        if var.startswith("ZOTERO_"):
            monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ZOTERO_API_KEY", "test-key")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", library_id)
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", collection)
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "user")
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(state))


# --- config.load_config -------------------------------------------------------


def test_load_config_names_every_missing_variable_and_builds_a_complete_config(tmp_path):
    with pytest.raises(ConfigError) as info:
        load_config({"ZOTERO_API_KEY": "k"})
    first_line = str(info.value).splitlines()[0]
    assert first_line == (
        "missing required environment variable(s): "
        "ZOTERO_LIBRARY_ID, ZOTERO_WEBSOURCES_COLLECTION_KEY"
    )
    # An empty value is missing, not present.
    with pytest.raises(ConfigError, match="ZOTERO_API_KEY$|ZOTERO_API_KEY\n"):
        load_config(
            {
                "ZOTERO_API_KEY": "",
                "ZOTERO_LIBRARY_ID": "1",
                "ZOTERO_WEBSOURCES_COLLECTION_KEY": "C",
            }
        )

    config = load_config(
        {
            "ZOTERO_API_KEY": "k",
            "ZOTERO_LIBRARY_ID": "42",
            "ZOTERO_WEBSOURCES_COLLECTION_KEY": "COLL",
            "ZOTERO_CAPTURE_STATE_DIR": str(tmp_path),
        }
    )
    assert config == Config(
        api_key="k",
        library_id="42",
        library_type="user",
        collection_key="COLL",
        state_dir=tmp_path,
    )
    assert config.db_path == tmp_path / "url_index.db"
    assert config.log_path == tmp_path / "capture.log"


def test_library_type_accepts_exactly_user_and_group(tmp_path):
    base = {
        "ZOTERO_API_KEY": "k",
        "ZOTERO_LIBRARY_ID": "1",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "C",
        "ZOTERO_CAPTURE_STATE_DIR": str(tmp_path),
    }
    with pytest.raises(ConfigError, match=r"must be 'user' or 'group', got 'groups'"):
        load_config({**base, "ZOTERO_LIBRARY_TYPE": "groups"})
    assert load_config({**base, "ZOTERO_LIBRARY_TYPE": "group"}).library_type == "group"
    assert load_config(base).library_type == "user"


# --- cli: parser and main -----------------------------------------------------


def test_capture_parser_defaults_and_origin_choices(capsys):
    parser = cli.build_parser()
    with pytest.raises(SystemExit) as info:
        parser.parse_args(["--origin", "bot"])
    assert info.value.code == 2
    assert "invalid choice: 'bot'" in capsys.readouterr().err

    args = parser.parse_args([])
    assert (args.origin, args.session, args.context, args.triage, args.detach) == (
        "assistant",
        "",
        None,
        None,
        False,
    )
    assert parser.parse_args(["--origin", "user"]).origin == "user"


def test_main_honours_disable_and_a_config_error_only_fails_triage(monkeypatch, tmp_path, capsys):
    # main() attaches a handler to the real stderr; under pytest that is a capture
    # stream closed after this test, so later tests' log records would error.
    monkeypatch.setattr(cli, "configure_hook_logging", lambda: None)
    monkeypatch.setenv("ZOTERO_CAPTURE_DISABLE", "1")

    def must_not_load():
        raise AssertionError("load_config ran with capture disabled")

    monkeypatch.setattr(cli, "load_config", must_not_load)
    assert cli.main(["--message", f"see {CITED}"]) == 0

    # Enabled, with no credentials: capture (a hook path) must not fail the turn,
    # triage (a command a person ran) must.
    monkeypatch.delenv("ZOTERO_CAPTURE_DISABLE")
    monkeypatch.setattr(cli, "load_config", lambda: load_config({}))
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "install_termination_handler", lambda: None)
    assert cli.main(["--message", f"see {CITED}"]) == 0
    assert cli.main(["--triage", CITED]) == 1
    assert "missing required environment variable(s)" in capsys.readouterr().err


def test_run_triage_return_codes_match_the_triage_command(tmp_path, monkeypatch, capsys):
    db = tmp_path / "i.db"
    init_db(db)
    insert_url(db, CITED, "ABCD2345", date(2026, 12, 1))
    zotero = MagicMock()

    # The command doc promises this exact prefix for an uncaptured URL.
    assert cli.run_triage(url="https://journal-site.net/never", db_path=db, zotero=zotero) == 2
    assert (
        capsys.readouterr().err
        == "URL not found in capture cache: https://journal-site.net/never\n"
    )
    zotero.add_tags.assert_not_called()

    # Canonicalised before lookup: a fragment and a tracking parameter still match.
    assert cli.run_triage(url=CITED + "/?utm_source=x#s2", db_path=db, zotero=zotero) == 0
    zotero.add_tags.assert_called_once_with("ABCD2345", ["triaged"])

    monkeypatch.setattr(cli, "installed_version", lambda: "0.0.1")
    assert cli.run_triage(url=CITED, db_path=db, zotero=zotero) == 3
    assert capsys.readouterr().err.startswith("zotero-provenance: refusing to triage: ")
    assert zotero.add_tags.call_count == 1


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="run_triage on a URL whose capture is still claimed (empty zotero_key) "
    "passes the empty key to add_tags, which raises ItemGone (no request since #80), "
    "so it crashes instead of exiting 2",
)
def test_run_triage_on_an_unfinished_claim_sends_no_request(tmp_path):
    db = tmp_path / "i.db"
    init_db(db)
    insert_url(db, CITED, "ABCD2345", date(2026, 12, 1))
    pending = "https://journal-site.net/in-flight"
    assert reserve_url(db, pending, date(2026, 12, 1), pending_key="WXYZ2345")

    recorder = Recorder(
        {
            ("GET", "/users/123/items/ABCD2345"): _item("ABCD2345"),
            ("PATCH", "/users/123/items/ABCD2345"): httpx.Response(204),
            # What the Zotero API answers for the bare items endpoint: a list.
            ("GET", "/users/123/items/"): httpx.Response(200, json=[]),
        }
    )
    with _client(recorder) as zotero:
        # Positive control: a completed row is tagged through one GET + one PATCH.
        assert cli.run_triage(url=CITED, db_path=db, zotero=zotero) == 0
        assert [(r.method, r.url.path) for r in recorder.requests] == [
            ("GET", "/users/123/items/ABCD2345"),
            ("PATCH", "/users/123/items/ABCD2345"),
        ]
        recorder.requests.clear()

        # Defect: the row exists but has no item yet. There is nothing to tag.
        # Before #80 the empty key reached GET /items/ and crashed on the list
        # it returned (AttributeError); the client now refuses the key unsent.
        with known_defect(ItemGone):
            assert cli.run_triage(url=pending, db_path=db, zotero=zotero) == 2
    assert recorder.requests == []


# --- ZoteroClient: request and return shapes ---------------------------------


@pytest.mark.parametrize(
    ("library_type", "prefix"), [("user", "/users/123"), ("group", "/groups/123")]
)
def test_client_addresses_the_library_and_sends_its_headers(monkeypatch, library_type, prefix):
    monkeypatch.delenv("ZOTERO_API_BASE", raising=False)
    recorder = Recorder({("GET", f"{prefix}/items/ABCD2345"): _item("ABCD2345")})
    with _client(recorder, library_type=library_type) as zotero:
        assert zotero.item_exists("ABCD2345") is True
        # Negative: a key the route table does not know is not silently "absent".
        with pytest.raises(ZoteroError, match="failed: 599"):
            zotero.item_exists("ZZZZ2345")
    request = recorder.requests[0]
    assert str(request.url) == f"{DEFAULT_API}{prefix}/items/ABCD2345"
    assert request.headers["Authorization"] == "Bearer test-key"
    assert request.headers["Zotero-API-Version"] == "3"
    assert request.headers["User-Agent"].startswith("zotero-provenance/")


def test_post_webpage_item_sends_the_documented_payload_and_returns_the_key():
    ok = httpx.Response(200, json={"successful": {"0": {"key": "KEYA2345"}}, "failed": {}})
    recorder = Recorder({("POST", "/users/123/items"): ok})
    with _client(recorder) as zotero:
        key = zotero.post_webpage_item(
            url_canonical="https://Journal-Site.net/p",
            title="T",
            access_date="2026-12-01",
            tags=["context:general", "seen:2026-12-01"],
            item_key="KEYA2345",
        )
    assert key == "KEYA2345"
    assert json.loads(recorder.requests[0].content) == [
        {
            "key": "KEYA2345",
            "version": 0,
            "itemType": "webpage",
            "url": "https://Journal-Site.net/p",
            "title": "T",
            "accessDate": "2026-12-01",
            "websiteTitle": "journal-site.net",
            "tags": [{"tag": "context:general"}, {"tag": "seen:2026-12-01"}],
            "collections": ["COLL1234"],
        }
    ]

    refused = httpx.Response(
        200, json={"successful": {}, "failed": {"0": {"code": 412, "message": "exists"}}}
    )
    recorder.routes[("POST", "/users/123/items")] = refused
    with _client(recorder) as zotero, pytest.raises(ZoteroError, match="had failed entries"):
        zotero.post_webpage_item(
            url_canonical=CITED, title="T", access_date="2026-12-01", tags=[], item_key="KEYB2345"
        )


def test_add_tags_returns_false_without_a_write_and_true_after_one():
    recorder = Recorder(
        {
            ("GET", "/users/123/items/ABCD2345"): _item("ABCD2345", tags=["seen:2026-12-01"]),
            ("PATCH", "/users/123/items/ABCD2345"): httpx.Response(204),
        }
    )
    with _client(recorder) as zotero:
        assert zotero.add_tags("ABCD2345", ["seen:2026-12-01"]) is False
        assert [r.method for r in recorder.requests] == ["GET"]
        assert zotero.add_tags("ABCD2345", ["triaged", "seen:2026-12-01"]) is True
    patch = recorder.requests[-1]
    assert patch.method == "PATCH"
    assert patch.headers["If-Unmodified-Since-Version"] == "7"
    assert json.loads(patch.content) == {"tags": [{"tag": "seen:2026-12-01"}, {"tag": "triaged"}]}


def test_trash_and_delete_return_booleans_for_each_outcome():
    routes = {
        ("GET", "/users/123/items/LIVE2345"): _item("LIVE2345"),
        ("PATCH", "/users/123/items/LIVE2345"): httpx.Response(204),
        ("DELETE", "/users/123/items/LIVE2345"): httpx.Response(204),
        ("GET", "/users/123/items/GONE2345"): httpx.Response(404),
    }
    recorder = Recorder(routes)
    with _client(recorder) as zotero:
        assert zotero.trash_item("LIVE2345", expect_url=CITED) is True
        assert json.loads(recorder.requests[-1].content) == {"deleted": 1}
        assert zotero.trash_item("GONE2345") is False
        # Selected as a different URL: refused, and no write goes out.
        before = len(recorder.requests)
        assert zotero.trash_item("LIVE2345", expect_url="https://journal-site.net/other") is False
        assert [r.method for r in recorder.requests[before:]] == ["GET"]
        assert zotero.delete_item("LIVE2345") is True
        assert zotero.delete_item("GONE2345") is False


def test_item_exists_reads_the_trash_flag_and_a_404_as_absent():
    recorder = Recorder(
        {
            ("GET", "/users/123/items/LIVE2345"): _item("LIVE2345"),
            ("GET", "/users/123/items/TRSH2345"): _item("TRSH2345", deleted=True),
            ("GET", "/users/123/items/GONE2345"): httpx.Response(404),
        }
    )
    with _client(recorder) as zotero:
        assert zotero.item_exists("LIVE2345") is True
        assert zotero.item_exists("TRSH2345") is False
        assert zotero.item_exists("GONE2345") is False
        assert zotero.get_item_tags("GONE2345") == []


# --- claims -------------------------------------------------------------------


def test_claim_for_returns_the_sentence_around_the_url():
    message = f"Intro line.\nAnts follow trails, see {CITED} for data. Unrelated close."
    assert claim_for(message, CITED) == f"Ants follow trails, see {CITED} for data."
    assert claim_for(f"Sources:\n{CITED}\n", CITED) == ""
    assert claim_for("no links here", CITED) == ""


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="claim_for locates the URL by bare substring search, so a URL that is a "
    "prefix of an earlier cited URL gets that earlier URL's sentence",
)
def test_claim_for_does_not_attribute_a_longer_urls_sentence():
    short, longer = "https://journal-site.net/x", "https://journal-site.net/x2"
    message = f"Apples are covered at {longer} in depth. Bananas are covered at {short} instead."
    # Positive control: the first-cited URL gets its own sentence.
    assert claim_for(message, longer) == f"Apples are covered at {longer} in depth."
    with known_defect():
        assert claim_for(message, short) == f"Bananas are covered at {short} instead."


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="capture_message records the wrong sentence for a URL whose spelling is a "
    "prefix of an earlier URL in the same message (claims.claim_for via capture)",
)
def test_capture_records_each_urls_own_claim(tmp_path):
    db = tmp_path / "i.db"
    init_db(db)
    short, longer = "https://journal-site.net/x", "https://journal-site.net/x2"
    message = f"Apples are covered at {longer} in depth. Bananas are covered at {short} instead."
    zotero = MagicMock()
    zotero.post_webpage_item.side_effect = ["KEYA2345", "KEYB2345"]
    result = capture_message(
        message=message,
        project_slug="p",
        context=None,
        today=date(2026, 12, 1),
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda u: f"T {u}",
        ledger_path=tmp_path / "health.db",
    )
    assert (result.urls_new, result.claims_recorded, result.errors) == (2, 2, [])
    hits = {r["url_canonical"]: r["claim"] for r in search_claims(db, "covered at")}
    assert hits[longer] == f"Apples are covered at {longer} in depth."
    with known_defect():
        assert hits[short] == f"Bananas are covered at {short} instead."


def _claim(db: Path, text: str, url: str = CITED) -> None:
    assert record_claim(
        db,
        url_canonical=url,
        claim=text,
        project="p",
        context="general",
        origin="assistant",
        now="2026-12-01T00:00:00",
    )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="search_claims passes the term into LIKE unescaped, so '_' and '%' in a "
    "search match any character instead of themselves",
)
def test_search_claims_matches_the_term_literally(tmp_path):
    db = tmp_path / "i.db"
    init_db(db)
    _claim(db, "The flag is named utm_source in the paper.")
    _claim(db, "The flag is named utmXsource elsewhere.")
    _claim(db, "Growth was 100% after treatment.")
    # Positive control: an ordinary term finds exactly its row.
    assert [r["claim"] for r in search_claims(db, "Growth")] == ["Growth was 100% after treatment."]
    # Docstring: "Claims whose text or URL contains `term`".
    with known_defect():
        assert [r["claim"] for r in search_claims(db, "utm_source")] == [
            "The flag is named utm_source in the paper."
        ]
    assert [r["claim"] for r in search_claims(db, "0%")] == ["Growth was 100% after treatment."]
    assert [r["claim"] for r in search_claims(db, "%")] == ["Growth was 100% after treatment."]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="search_claims hands a negative limit to SQLite, which reads LIMIT -1 as "
    "no limit; the index's own limit rule refuses it with ValueError",
)
def test_search_claims_refuses_a_negative_limit_like_the_rest_of_the_index(tmp_path):
    db = tmp_path / "i.db"
    init_db(db)
    for i in range(3):
        _claim(db, f"Claim number {i} about trails.")
    # Positive control: a real limit bounds the result.
    assert len(search_claims(db, "trails", limit=1)) == 1
    # The rule sqlite_cache states for every LIMIT it builds.
    with pytest.raises(ValueError, match="limit must be >= 0"):
        retry_queue_entries(db, limit=-1)
    with known_defect(pytest.fail.Exception):
        with pytest.raises(ValueError, match="limit must be >= 0"):
            search_claims(db, "trails", limit=-1)


# --- drain: what counts as recovered ------------------------------------------


def _queue(db: Path, url: str = CITED, *, attempts: int = 1) -> None:
    for _ in range(attempts):
        assert enqueue_retry(
            db,
            url_canonical=url,
            project="p",
            context="general",
            seen_date="2026-12-01",
            error="POST /items failed: 503",
            now="2026-12-01T00:00:00",
        )


def _replay_through_capture(db: Path, zotero, ledger: Path):
    def replay(entry):
        return capture_message(
            message=entry["url_canonical"],
            project_slug=entry["project"],
            context=entry["context"],
            today=date.fromisoformat(entry["seen_date"]),
            db_path=db,
            zotero=zotero,
            title_fetcher=lambda u: "A Title",
            ledger_path=ledger,
        )

    return replay


def test_a_refused_replay_is_not_a_recovery(tmp_path, monkeypatch):
    # Positive control: a clean replay writes the item and earns the dequeue.
    ok_db = tmp_path / "ok.db"
    init_db(ok_db)
    _queue(ok_db)
    ok_zotero = MagicMock()
    ok_zotero.post_webpage_item.return_value = "KEYA2345"
    ok = drain(ok_db, replay=_replay_through_capture(ok_db, ok_zotero, tmp_path / "h1.db"))
    assert (ok.recovered, ok.recovered_urls, retry_queue_depth(ok_db)) == (1, [CITED], 0)
    assert ok_zotero.post_webpage_item.call_count == 1

    # Defect: the same entry replayed from a root the install no longer pins.
    db = tmp_path / "i.db"
    init_db(db)
    _queue(db)
    monkeypatch.setattr(capture_mod, "installed_version", lambda: "0.0.1")
    zotero = MagicMock()
    result = drain(db, replay=_replay_through_capture(db, zotero, tmp_path / "h2.db"))
    assert zotero.mock_calls == []  # nothing was written...
    assert result.recovered == 0  # ...so nothing was recovered
    assert retry_queue_depth(db) == 1


def test_a_failed_replay_keeps_its_entry_and_an_exhausted_one_is_abandoned(tmp_path):
    db = tmp_path / "i.db"
    init_db(db)
    _queue(db)
    zotero = MagicMock()
    zotero.post_webpage_item.side_effect = ZoteroError("POST /items failed: 503")
    result = drain(db, replay=_replay_through_capture(db, zotero, tmp_path / "h.db"))
    assert (result.recovered, result.still_failing, result.still_failing_urls) == (0, 1, [CITED])
    assert [e["url_canonical"] for e in retry_queue_entries(db)] == [CITED]
    assert retry_queue_entries(db)[0]["last_error"] == "POST /items failed: 503"

    other = "https://journal-site.net/exhausted"
    _queue(db, other, attempts=RETRY_MAX_ATTEMPTS)
    dry = drain(db, replay=lambda e: pytest.fail("a dry run replayed"), dry_run=True)
    assert (dry.examined, dry.would_retry, dry.abandoned_urls) == (2, 1, [other])
    assert retry_queue_depth(db) == 2  # a dry run removes nothing


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="capture_message enqueues a failed, issued POST twice (inner BaseException "
    "handler and outer ZoteroError handler), so one failure counts as two attempts",
)
def test_one_failed_write_counts_one_retry_attempt(tmp_path):
    db = tmp_path / "i.db"
    init_db(db)
    recurring = "https://journal-site.net/recurring"
    insert_url(db, recurring, "OLDK2345", date(2026, 11, 1))
    zotero = MagicMock()
    zotero.add_tags.side_effect = ZoteroError("PATCH /items/OLDK2345 failed: 503")
    zotero.post_webpage_item.side_effect = ZoteroError("POST /items failed: 503")

    result = capture_message(
        message=f"Old: {recurring} and new: {CITED}",
        project_slug="p",
        context=None,
        today=date(2026, 12, 1),
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda u: "A Title",
        ledger_path=tmp_path / "health.db",
    )
    assert [e.code for e in result.errors] == ["zotero_error", "zotero_error"]
    attempts = {e["url_canonical"]: e["attempts"] for e in retry_queue_entries(db)}
    # Positive control: a failed re-tag is one failure and one attempt.
    assert attempts[recurring] == 1
    # Defect: a failed POST is also one failure.
    with known_defect():
        assert attempts[CITED] == 1


def test_format_drain_report_lists_each_url_under_its_outcome():
    result = DrainResult(
        examined=3,
        recovered=1,
        still_failing=1,
        abandoned=1,
        recovered_urls=["https://a.net/1"],
        still_failing_urls=["https://a.net/2"],
        abandoned_urls=["https://a.net/3"],
    )
    assert format_drain_report(result, dry_run=False) == [
        "  recovered: https://a.net/1",
        "  still failing: https://a.net/2",
        f"  abandoned: https://a.net/3  (after {RETRY_MAX_ATTEMPTS} attempts)",
        "examined      : 3",
        "recovered     : 1",
        "still failing : 1",
        "abandoned     : 1",
        "",
        "Abandoned entries are no longer queued. They failed "
        f"{RETRY_MAX_ATTEMPTS} times; the last error for each is in the log.",
    ]
    assert format_drain_report(DrainResult(examined=2, would_retry=2), dry_run=True) == [
        "  would retry: 2",
        "examined      : 2",
        "would retry   : 2",
        "abandoned     : 0",
    ]


def _run_drain_script(monkeypatch, state: Path, *, library_id: str, collection: str):
    _zotero_env(monkeypatch, state, library_id=library_id, collection=collection)
    script = _load_script("drain_queue")
    monkeypatch.setattr(script, "configure_cli_logging", lambda: None)
    zotero = MagicMock()
    zotero.__enter__.return_value = zotero
    zotero.post_webpage_item.return_value = "KEYN2345"
    http = MagicMock()
    http.__enter__.return_value = http
    monkeypatch.setattr(script, "build_client", lambda config, timeout=None: zotero)
    monkeypatch.setattr(script, "build_fetch_client", lambda timeout=None: http)
    monkeypatch.setattr(script, "fetch_title", lambda url, client=None: "A Title")
    monkeypatch.setattr(sys, "argv", ["drain_queue.py"])
    assert script.main() == 0
    return zotero


def _bound_index_with_queue(state: Path) -> Path:
    db = state / "url_index.db"
    init_db(db)
    bind_identity(
        db,
        api_origin=DEFAULT_API,
        library_type="user",
        library_id="111",
        collection_key="COLLAAAA",
    )
    insert_url(db, "https://journal-site.net/already", "OLDK2345", date(2026, 11, 1))
    _queue(db)
    return db


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="scripts/drain_queue.py replays through capture_message without `identity`, "
    "so a drain writes into whatever library the config names, bypassing the index check",
)
def test_drain_script_refuses_an_index_of_another_library(tmp_path, monkeypatch):
    monkeypatch.delenv("ZOTERO_API_BASE", raising=False)
    # Positive control: configured for the library the index belongs to, it writes.
    same = tmp_path / "same"
    _bound_index_with_queue(same)
    zotero = _run_drain_script(monkeypatch, same, library_id="111", collection="COLLAAAA")
    assert zotero.post_webpage_item.call_count == 1

    # Defect: the index is library 111's; the config now says library 222.
    other = tmp_path / "other"
    _bound_index_with_queue(other)
    zotero = _run_drain_script(monkeypatch, other, library_id="222", collection="COLLBBBB")
    with known_defect():
        assert zotero.post_webpage_item.call_count == 0


# --- doi_gate.doi_of ----------------------------------------------------------


def test_doi_of_reads_only_the_named_preprint_hosts():
    """A host merely ending in 'biorxiv.org'/'medrxiv.org' (evilbiorxiv.org) is not
    a preprint server, so its path is never sent as a DOI."""
    path = "/content/10.1101/2020.01.01.900001v1"
    # Positive controls: the real hosts and their subdomains. The `v1` is the
    # preprint's version, not part of its DOI (the versioned form 404s at doi.org).
    assert doi_of(f"https://www.biorxiv.org{path}") == "10.1101/2020.01.01.900001"
    assert doi_of(f"https://biorxiv.org{path}") == "10.1101/2020.01.01.900001"
    assert doi_of(f"https://www.medrxiv.org{path}") == "10.1101/2020.01.01.900001"
    assert doi_of(f"https://evilbiorxiv.org{path}") is None
    assert doi_of(f"https://notmedrxiv.org{path}") is None


def test_doi_of_a_doi_org_url_excludes_its_query():
    """A doi.org URL's query string ('?download=true') is not part of the DOI sent
    to ghostcite, as it never was on the preprint branch."""
    assert doi_of("https://doi.org/10.1234/abc") == "10.1234/abc"
    assert doi_of("https://www.biorxiv.org/content/10.1101/2020.01.01.900001v1?x=1") == (
        "10.1101/2020.01.01.900001"
    )
    assert doi_of("https://doi.org/10.1234/abc?download=true") == "10.1234/abc"


# --- health_cli ---------------------------------------------------------------


def _health_env(monkeypatch, tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(state))
    monkeypatch.setattr(registry, "REGISTRY_PATH", tmp_path / "no-registry.json")
    return state


def test_health_ack_exits_by_what_it_resolved(monkeypatch, tmp_path, capsys):
    state = _health_env(monkeypatch, tmp_path)
    ledger = state / "health.db"
    for n in ("a", "b"):
        open_incident(
            ledger,
            incident_id=f"inc-{n}",
            url=f"https://journal-site.net/{n}",
            root="/old/root",
            pinned_root="/new/root",
            kind="write",
            ts=f"2026-12-0{1 if n == 'a' else 2}T00:00:00",
        )

    assert health_cli.main(["--list-incidents", "--limit", "1"]) == 0
    assert capsys.readouterr().out == (
        "inc-a  2026-12-01T00:00:00  write      /old/root  https://journal-site.net/a\n"
        "... 1 more (use --limit to show them)\n"
    )

    # One real id and one typo: the real one resolves, the run still fails.
    assert health_cli.main(["--ack", "inc-a", "inc-typo"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "zotero-provenance: resolved inc-a\n"
    assert captured.err == "zotero-provenance: no open incident with id inc-typo\n"
    # An id that was open and is now resolved cannot be resolved twice.
    assert health_cli.main(["--ack", "inc-a"]) == 1
    assert health_cli.main(["--ack", "inc-b"]) == 0
    capsys.readouterr()
    assert health_cli.main(["--list-incidents"]) == 0
    assert capsys.readouterr().out == "zotero-provenance: no open integrity incidents\n"


def test_health_modes_are_mutually_exclusive_and_a_clean_state_prints_nothing(
    monkeypatch, tmp_path, capsys
):
    _health_env(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as info:
        health_cli.main(["--ack-all", "--list-incidents"])
    assert info.value.code == 2
    capsys.readouterr()
    assert health_cli.main([]) == 0
    assert capsys.readouterr().out == ""


# --- delta --------------------------------------------------------------------


def _delta_item(url: str, *seen: str, triaged: bool = False, title: str = "T") -> dict:
    tags = [{"tag": f"seen:{d}"} for d in seen] + ([{"tag": "triaged"}] if triaged else [])
    return {"data": {"url": url, "title": title, "tags": tags}}


def test_bucket_items_places_each_history_in_exactly_one_documented_bucket():
    today = date(2026, 12, 10)
    items = {
        "new": _delta_item("https://a.net/new", "2026-12-10"),
        "persisting": _delta_item("https://a.net/p", "2026-12-01", "2026-12-10"),
        "recurring_untriaged": _delta_item(
            "https://a.net/r", "2026-11-01", "2026-12-01", "2026-12-10"
        ),
        "recurring_triaged": _delta_item(
            "https://a.net/t", "2026-11-01", "2026-12-01", "2026-12-10", triaged=True
        ),
        "dropped": _delta_item("https://a.net/d", "2026-12-01"),
    }
    future_only = _delta_item("https://a.net/f", "2026-12-20")
    buckets = bucket_items([*items.values(), future_only], run_started=today)
    assert tuple(buckets) == BUCKET_KEYS
    assert {k: [i["data"]["url"] for i in v] for k, v in buckets.items()} == {
        k: [items[k]["data"]["url"]] for k in BUCKET_KEYS
    }


def test_emit_markdown_leads_with_the_marker_and_shows_urls_as_literals():
    today = date(2026, 12, 10)
    report = emit_markdown(
        [_delta_item("https://a.net/new", "2026-12-10", title="A `tick` title")],
        run_started=today,
        context_name="lit",
        since_days=90,
    )
    lines = report.splitlines()
    assert lines[0] == NO_CAPTURE_MARKER
    assert lines[2] == "## Source delta — context:lit"
    assert "- **``A `tick` title``** — `https://a.net/new` — first surfaced today" in lines
    empty = emit_markdown([], run_started=today, context_name="lit", since_days=90)
    assert "_No URLs surfaced this run match prior runs in the window._" in empty
    assert "(none)" in empty


# --- project_slug -------------------------------------------------------------


def test_derive_slug_follows_its_documented_order(tmp_path):
    repo = tmp_path / "home" / "work" / "myrepo"
    (repo / "sub").mkdir(parents=True)
    (repo / ".git").mkdir()
    home = tmp_path / "home"
    loose = home / "notes" / "deep"
    loose.mkdir(parents=True)
    env = {"HOME": str(home)}

    assert derive_slug(repo / "sub", env={**env, "ZOTERO_CAPTURE_PROJECT": "forced"}) == "forced"
    assert derive_slug(repo / "sub", env=env) == "myrepo"
    assert derive_slug(loose, env=env) == "notes"
    assert derive_slug(home, env=env) == "home"
    assert derive_slug(None, env=env) == "home"
    assert derive_slug("", env=env) == "home"
    elsewhere = tmp_path / "srv" / "x" / "leaf"
    elsewhere.mkdir(parents=True)
    assert derive_slug(elsewhere, env=env) == "leaf"
    assert (
        derive_slug(elsewhere, env={**env, "ZOTERO_CAPTURE_PROJECT_ROOTS": str(tmp_path / "srv")})
        == "x"
    )


# --- sqlite_cache: the claim row shape capture and triage both read -----------


def test_lookup_after_reserve_has_the_documented_claim_shape(tmp_path):
    db = tmp_path / "i.db"
    init_db(db)
    when = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    assert reserve_url(db, CITED, date(2026, 12, 1), pending_key="PEND2345", now=when) is True
    assert reserve_url(db, CITED, date(2026, 12, 1), pending_key="OTHR2345", now=when) is False
    assert lookup_url(db, CITED) == {
        "url_canonical": CITED,
        "zotero_key": "",
        "first_seen": "2026-12-01",
        "last_seen": "2026-12-01",
        "pending_key": "PEND2345",
        "claimed_at": when.isoformat(),
    }

"""Serialization round-trips: what this plugin writes, read back exactly.

Every store and wire format the plugin owns is exercised here with the values
that usually break a round-trip -- non-ASCII text, astral-plane emoji, None,
NaN/overflowing numbers, NUL, nested structures -- and each read-back is
compared to an exact value, not to "something came back":

  * JSONL: the operation journal (opjournal), the capture log (cli._emit_log ->
    health), the legacy incident id digest.
  * SQLite rows: the retry queue, the incident ledger, claim links, index rows.
  * Wire formats: the Zotero POST/PATCH bodies, Zotero item JSON read back by
    delta, ghostcite's JSON, CSL-JSON titles, content sketches, and the
    markdown report that the Stop hook reads back.

Every Zotero and HTTP call goes through `httpx.MockTransport`; nothing here can
reach a network or a real library. The two health-checker tests run the real
entry point in a subprocess, against a scratch state dir, with `clean_env`.

Defects found by this audit are kept as `xfail(strict=True)` tests, each with
its positive control placed BEFORE the defect assertion so the control runs
(and must pass) on the current code. `raises=` names the exact failure, so an
xfail cannot be satisfied by an unrelated error.
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from conftest import PLUGIN_ROOT, clean_env
from zotero_capture import health
from zotero_capture.capture import CaptureFailure, CaptureResult, capture_message
from zotero_capture.claims import claim_for, claims_for_url, format_claims, record_claim
from zotero_capture.cli import _emit_log
from zotero_capture.delta import bucket_items, emit_markdown, seen_dates
from zotero_capture.doi_gate import format_gate_report, run_ghostcite
from zotero_capture.health_ledger import acknowledge, open_incident, open_incidents
from zotero_capture.opjournal import OperationJournal, journal_path, read_events
from zotero_capture.opjournal import unfinished_operations
from zotero_capture.snapshot import _sketch_values, sketch_of, stable_similarity
from zotero_capture.sqlite_cache import (
    enqueue_retry,
    lookup_url,
    reserve_url,
    retry_queue_entries,
    set_zotero_key,
)
from zotero_capture.title_fetcher import fetch_title
from zotero_capture.url_processing import extract_urls
from zotero_capture.zotero_client import ZoteroClient

CHECKER = PLUGIN_ROOT / "scripts" / "zotero_capture_health.py"

# A fox (U+1F98A) is outside the BMP: it is a surrogate PAIR in UTF-16 and JSON
# escapes, which is where half-encoded text comes from.
FOX = "\U0001f98a"


def _zotero(handler) -> ZoteroClient:
    return ZoteroClient(
        api_key="fake",
        library_id="0000",
        library_type="group",
        web_sources_collection_key="COLL1234",
        transport=httpx.MockTransport(handler),
    )


# --------------------------------------------------------------------------
# JSONL: the operation journal
# --------------------------------------------------------------------------


def test_operation_journal_round_trips_unicode_none_and_nested_before(tmp_path):
    """Each event reads back with exactly the values that were journalled.

    `before` is the only copy of an overwritten URL once a repair lands, so a
    lossy round-trip here is unrecoverable data loss, not a cosmetic fault.
    """
    db = tmp_path / "url_index.db"
    before = {
        "url": f"https://例え.jp/ü?q=é{FOX}",
        "nested": {"list": [1, None, "ß", 2.5], "empty": {}},
        "none": None,
    }
    with OperationJournal(db, "repair", args=f"--only 例え {FOX}") as ops:
        seq = ops.step(target=f"https://例え.jp/ü{FOX}", action="rewrite", before=before)
        ops.outcome(seq, "failed", "détail " + FOX * 600)
        bare = ops.step(target="https://plain.example/", action="trash", before=None)
        ops.outcome(bare, "done")

    events = read_events(db)
    assert [e["event"] for e in events] == ["start", "step", "outcome", "step", "outcome", "end"]
    assert events[0]["args"] == f"--only 例え {FOX}"
    assert events[1]["target"] == f"https://例え.jp/ü{FOX}"
    assert events[1]["before"] == before
    # `detail` is cut at 500 code points -- a whole fox each, never half of one.
    assert events[2]["detail"] == ("détail " + FOX * 600)[:500]
    assert events[2]["detail"].endswith(FOX)
    # A step with no `before` records an empty object, not null.
    assert events[3]["before"] == {}
    assert events[5]["steps"] == 2
    assert events[5]["failed"] is None
    assert len({e["op_id"] for e in events}) == 1
    # A run that ended is not reported as interrupted.
    assert unfinished_operations(db) == []


def test_operation_journal_skips_a_torn_tail_and_reports_the_open_run(tmp_path):
    """An interrupted run is found, and its half-written last line is ignored."""
    db = tmp_path / "url_index.db"
    with OperationJournal(db, "prune") as done:
        done.step(target="https://done.example/", action="trash")
    ops = OperationJournal(db, "repair", args="--apply")
    ops.__enter__()  # never exited: a SIGKILL between steps
    ops.step(target="https://first.example/", action="rewrite", before={"url": "a"})
    ops.step(target=f"https://last.example/{FOX}", action="rewrite", before={"url": "b"})
    with journal_path(db).open("a", encoding="utf-8") as fh:
        fh.write('{"event": "outcome", "seq": 2, "sta')  # torn, no newline

    (op,) = unfinished_operations(db)
    assert op["op_id"] == ops.op_id
    assert op["command"] == "repair"
    assert op["args"] == "--apply"
    assert op["steps"] == 2
    assert op["last_target"] == f"https://last.example/{FOX}"
    # The torn line is dropped, every complete line is kept.
    assert len(read_events(db)) == 3 + 3  # prune: start/step/end; repair: start/2 steps


@pytest.mark.xfail(
    strict=True,
    raises=AttributeError,
    reason="opjournal.unfinished_operations calls .get on every parsed line, so one "
    "valid-JSON non-object line raises instead of being skipped",
)
def test_operation_journal_reader_survives_a_non_object_line(tmp_path):
    db = tmp_path / "url_index.db"
    ops = OperationJournal(db, "repair")
    ops.__enter__()
    ops.step(target="https://open.example/", action="rewrite")
    # Positive control: the open run is found on a clean journal.
    assert [o["op_id"] for o in unfinished_operations(db)] == [ops.op_id]

    with journal_path(db).open("a", encoding="utf-8") as fh:
        fh.write("[1]\n")
    # The same skip-what-you-cannot-read rule as a torn line: the one open run
    # is still reported, and nothing raises.
    assert [o["op_id"] for o in unfinished_operations(db)] == [ops.op_id]


# --------------------------------------------------------------------------
# JSONL: the capture log, written by cli and read back by health
# --------------------------------------------------------------------------


def test_capture_log_line_round_trips_into_the_health_report(tmp_path):
    """`_emit_log` writes a line; `health.evaluate` must read it back verbatim."""
    log = tmp_path / "capture.log"
    result = CaptureResult(urls_seen=2, urls_new=1, claims_recorded=1)
    result.errors.append(
        CaptureFailure(
            url="https://例え.jp/ü",
            code="zotero_error",
            message=f"Zotero a répondu 503 — {FOX}",
        )
    )
    _emit_log(
        log,
        project=f"projet-é{FOX}",
        context=None,
        result=result,
        latency_ms=12,
        incident_id="abc123",
        session="sess-1",
    )

    raw = log.read_text(encoding="utf-8")
    # ASCII on disk is what makes the locale-dependent open("a") in _emit_log
    # safe: no encoding can fail to represent it.
    assert raw.isascii()
    assert raw.endswith("\n") and raw.count("\n") == 1
    record = json.loads(raw)
    assert record["project"] == f"projet-é{FOX}"
    assert record["context"] is None
    assert record["urls_new"] == 1
    assert record["incident_id"] == "abc123"
    assert record["session"] == "sess-1"
    assert record["pin_observation"] == "unknown"
    assert "pinned_root" not in record
    assert record["errors"] == [
        {
            "url": "https://例え.jp/ü",
            "code": "zotero_error",
            "message": f"Zotero a répondu 503 — {FOX}",
        }
    ]

    warnings = health.evaluate(
        raw.splitlines(keepends=True),
        pinned_root=None,
        now=datetime.now().astimezone(),
        window=timedelta(hours=1),
    )
    assert warnings == [
        f"1 capture error(s) in the last hour: zotero_error "
        f"(Zotero a répondu 503 — {FOX}) for https://例え.jp/ü"
    ]


def test_legacy_incident_id_is_stable_across_a_json_round_trip():
    """The id a person types back to acknowledge must survive re-reading the log.

    NaN is the value most likely to break this: it is not equal to itself, and
    json writes it as a bare `NaN` token that strict parsers refuse.
    """
    record = {
        "ts": "2026-12-01T00:00:00+0000",
        "root": f"/r/0.1/{FOX}",
        "latency": math.nan,
        "nested": {"b": [None, "é"], "a": 1.5},
    }
    line = json.dumps(record)
    first = health._legacy_id(json.loads(line))
    again = health._legacy_id(json.loads(json.dumps(json.loads(line))))
    assert first == again
    assert first.startswith("legacy:") and len(first) == len("legacy:") + 16
    # Positive control: the digest does see the content.
    other = dict(record, root=f"/r/0.2/{FOX}")
    assert health._legacy_id(other) != first


_STALE_WRITE = {
    "ts": "2026-12-01T00:00:00+0000",
    "version": "0.10.0",
    "root": "/cache/zotero-provenance/0.10.0",
    "pinned_root": "/cache/zotero-provenance/0.11.0",
    "project": "p",
    "urls_seen": 1,
    "urls_new": 1,
    "urls_recurring": 0,
}


@pytest.mark.xfail(
    strict=True,
    raises=OverflowError,
    reason="health._wrote catches TypeError/ValueError from int() but not OverflowError, "
    "so a counter that JSON-parses to inf (1e999, Infinity) raises out of incidents()",
)
def test_an_overflowing_write_counter_is_unreadable_not_a_crash():
    good = json.dumps(_STALE_WRITE) + "\n"
    # Positive control: a well-formed stale write is one incident, exactly.
    (found,) = health.incidents([good], pinned_root=None, require_id=False)
    assert found["kind"] == "stale"
    assert found["root"] == "/cache/zotero-provenance/0.10.0"
    assert found["id"].startswith("legacy:")

    # 1e999 is valid JSON; Python parses it to float('inf').
    bad = good.replace('"urls_new": 1', '"urls_new": 1e999')
    assert json.loads(bad)["urls_new"] == math.inf
    # An unreadable count is "did not prove a write", like "abc" or [1] already are.
    assert health.incidents([bad, good], pinned_root=None, require_id=False) == [found]


def _run_checker(state: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CHECKER)],
        env=clean_env(state),
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="a capture.log line with urls_new 1e999 crashes the SessionStart health "
    "checker (OverflowError traceback, exit 1) instead of exit 0 with its warnings",
)
def test_health_checker_survives_an_overflowing_counter_in_the_log(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    log = state / "capture.log"
    good = json.dumps(_STALE_WRITE) + "\n"
    log.write_text(good, encoding="utf-8")

    # Positive control: the real checker reports the stale write and exits 0.
    clean = _run_checker(state)
    assert clean.returncode == 0, clean.stderr
    assert "1 open integrity incident(s) [stale]" in clean.stdout

    with log.open("a", encoding="utf-8") as fh:
        fh.write(good.replace('"urls_new": 1', '"urls_new": 1e999'))
    dirty = _run_checker(state)
    assert "Traceback" not in dirty.stderr, dirty.stderr
    assert dirty.returncode == 0
    assert "1 open integrity incident(s) [stale]" in dirty.stdout


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="a valid-JSON non-object line in url_index.db.operations.jsonl crashes the "
    "SessionStart health checker (AttributeError traceback, exit 1)",
)
def test_health_checker_survives_a_non_object_journal_line(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    ops = OperationJournal(state / "url_index.db", "repair")
    ops.__enter__()
    ops.step(target="https://open.example/", action="rewrite")

    # Positive control: the interrupted run is reported and the checker exits 0.
    clean = _run_checker(state)
    assert clean.returncode == 0, clean.stderr
    assert "a `repair` run started" in clean.stdout
    assert "last touched https://open.example/" in clean.stdout

    with journal_path(state / "url_index.db").open("a", encoding="utf-8") as fh:
        fh.write("null\n")
    dirty = _run_checker(state)
    assert "Traceback" not in dirty.stderr, dirty.stderr
    assert dirty.returncode == 0
    assert "last touched https://open.example/" in dirty.stdout


# --------------------------------------------------------------------------
# SQLite rows
# --------------------------------------------------------------------------


def test_retry_queue_rows_round_trip_none_empty_unicode_and_nul(tmp_db):
    """None and "" are different facts in `context`; both must survive."""
    long_error = ("é" + FOX) * 400  # 800 code points
    assert enqueue_retry(
        tmp_db,
        url_canonical="https://a.example/",
        project="proj\x00ect",
        context=None,
        seen_date="2026-12-01",
        error=long_error,
        now="2026-12-01T00:00:00+00:00",
    )
    assert enqueue_retry(
        tmp_db,
        url_canonical=f"https://例え.jp/{FOX}",
        project=f"projet-{FOX}",
        context="",
        seen_date="2026-12-02",
        error="",
        now="2026-12-02T00:00:00+00:00",
    )
    # Re-queueing counts an attempt and moves last_* only.
    assert enqueue_retry(
        tmp_db,
        url_canonical="https://a.example/",
        project="ignored",
        context="ignored",
        seen_date="1999-01-01",
        error=f"second {FOX}",
        now="2026-12-03T00:00:00+00:00",
    )

    assert retry_queue_entries(tmp_db) == [
        {
            "url_canonical": "https://a.example/",
            "project": "proj\x00ect",
            "context": None,
            "seen_date": "2026-12-01",
            "first_failed": "2026-12-01T00:00:00+00:00",
            "last_failed": "2026-12-03T00:00:00+00:00",
            "attempts": 2,
            "last_error": f"second {FOX}",
        },
        {
            "url_canonical": f"https://例え.jp/{FOX}",
            "project": f"projet-{FOX}",
            "context": "",
            "seen_date": "2026-12-02",
            "first_failed": "2026-12-02T00:00:00+00:00",
            "last_failed": "2026-12-02T00:00:00+00:00",
            "attempts": 1,
            "last_error": "",
        },
    ]
    # The first error was cut at exactly 500 code points before it was replaced.
    fresh = tmp_db.with_name("fresh.db")
    enqueue_retry(
        fresh,
        url_canonical="https://b.example/",
        project="p",
        context=None,
        seen_date="2026-12-01",
        error=long_error,
        now="t",
    )
    (entry,) = retry_queue_entries(fresh)
    assert entry["last_error"] == long_error[:500]
    assert len(entry["last_error"]) == 500
    # And the update path cuts at the same 500, not its own number.
    enqueue_retry(
        fresh,
        url_canonical="https://b.example/",
        project="p",
        context=None,
        seen_date="2026-12-01",
        error=FOX + long_error,
        now="t2",
    )
    (entry,) = retry_queue_entries(fresh)
    assert entry["last_error"] == (FOX + long_error)[:500]
    assert entry["attempts"] == 2


def test_incident_ledger_round_trips_null_url_and_unicode_root(tmp_path):
    ledger = tmp_path / "health.db"
    open_incident(
        ledger,
        incident_id="id-null",
        url=None,
        root=f"/cache/é/{FOX}",
        pinned_root=None,
        kind="unverified",
        ts="2026-12-01T00:00:00+00:00",
    )
    open_incident(
        ledger,
        incident_id="id-url",
        url="https://例え.jp/ü",
        root="/cache/0.1",
        pinned_root="/cache/0.2",
        kind="stale",
        ts="2026-12-02T00:00:00+00:00",
    )
    # A replay of the same id changes nothing (ON CONFLICT DO NOTHING).
    open_incident(
        ledger,
        incident_id="id-null",
        url="https://replayed.example/",
        root="/other",
        pinned_root="/other",
        kind="stale",
        ts="2030-01-01T00:00:00+00:00",
    )
    assert open_incidents(ledger) == [
        {
            "incident_id": "id-null",
            "opened_at": "2026-12-01T00:00:00+00:00",
            "url": None,
            "root": f"/cache/é/{FOX}",
            "pinned_root": None,
            "kind": "unverified",
        },
        {
            "incident_id": "id-url",
            "opened_at": "2026-12-02T00:00:00+00:00",
            "url": "https://例え.jp/ü",
            "root": "/cache/0.1",
            "pinned_root": "/cache/0.2",
            "kind": "stale",
        },
    ]
    assert acknowledge(ledger, ["id-null", "no-such-id"], now="t") == ["id-null"]
    assert [i["incident_id"] for i in open_incidents(ledger)] == ["id-url"]


def test_claim_links_round_trip_unicode_sentences_and_counts(tmp_db):
    url = f"https://例え.jp/ü{FOX}"
    message = f"Intro line.\nLe café {FOX} est documenté ici {url} et ailleurs. Fin."
    claim = claim_for(message, url)
    assert claim == f"Le café {FOX} est documenté ici {url} et ailleurs."

    for now in ("2026-12-01T00:00:00+00:00", "2026-12-05T00:00:00+00:00"):
        assert record_claim(
            tmp_db,
            url_canonical=url,
            claim=claim,
            project=f"projet-{FOX}",
            context="général",
            origin="assistant",
            now=now,
        )
    (row,) = claims_for_url(tmp_db, url)
    assert dict(row) == {
        "url_canonical": url,
        "claim": claim,
        "project": f"projet-{FOX}",
        "context": "général",
        "origin": "assistant",
        "first_seen": "2026-12-01T00:00:00+00:00",
        "last_seen": "2026-12-05T00:00:00+00:00",
        "times_seen": 2,
    }
    assert format_claims([row]) == [url, f"  2026-12-05 (x2)  [projet-{FOX}] {claim}"]
    # Negative: an empty claim is refused and stores nothing.
    assert not record_claim(
        tmp_db, url_canonical=url, claim="", project="p", context="c", origin="o", now="t"
    )
    assert len(claims_for_url(tmp_db, url)) == 1


def test_index_row_round_trips_an_iri_key_and_its_reservation(tmp_db):
    url = f"https://例え.jp/ü?q={FOX}"
    when = datetime(2026, 12, 1, 8, 30, tzinfo=timezone(timedelta(hours=-5)))
    assert reserve_url(tmp_db, url, date(2026, 12, 1), pending_key="ABCDEFGH", now=when)
    # Negative: a second reservation of the same URL loses.
    assert not reserve_url(tmp_db, url, date(2026, 12, 2), pending_key="JKLMNPQR", now=when)
    assert set_zotero_key(tmp_db, url, "ABCDEFGH", pending_key="ABCDEFGH")
    assert lookup_url(tmp_db, url) == {
        "url_canonical": url,
        "zotero_key": "ABCDEFGH",
        "first_seen": "2026-12-01",
        "last_seen": "2026-12-01",
        "pending_key": "ABCDEFGH",
        "claimed_at": "2026-12-01T08:30:00-05:00",
    }


# --------------------------------------------------------------------------
# Wire formats: Zotero
# --------------------------------------------------------------------------


def test_zotero_post_body_is_utf8_json_with_exact_values():
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["ctype"] = req.headers["content-type"]
        seen["body"] = json.loads(req.content.decode("utf-8"))
        return httpx.Response(200, json={"successful": {"0": {"key": "ABCDEFGH"}}, "failed": {}})

    key = _zotero(handler).post_webpage_item(
        url_canonical="https://例え.jp/ü",
        title=f"Café — 日本語 {FOX}",
        access_date="2026-12-15",
        tags=["context:général", f"project:{FOX}"],
        item_key="ABCDEFGH",
    )
    assert key == "ABCDEFGH"
    assert seen["ctype"] == "application/json"
    assert seen["body"] == [
        {
            "key": "ABCDEFGH",
            "version": 0,
            "itemType": "webpage",
            "url": "https://例え.jp/ü",
            "title": f"Café — 日本語 {FOX}",
            "accessDate": "2026-12-15",
            "websiteTitle": "例え.jp",
            "tags": [{"tag": "context:général"}, {"tag": f"project:{FOX}"}],
            "collections": ["COLL1234"],
        }
    ]


def _item_server(data: dict):
    """A one-item Zotero: GET returns `data` at version 7, PATCH bodies are kept."""
    patches: list[tuple[dict, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(
                200,
                json={"key": "ABCDEFGH", "version": 7, "data": data},
                headers={"Last-Modified-Version": "7"},
            )
        patches.append(
            (json.loads(req.content.decode("utf-8")), req.headers["If-Unmodified-Since-Version"])
        )
        return httpx.Response(204)

    return _zotero(handler), patches


def test_add_tags_patch_round_trips_unicode_tags_exactly():
    existing = [{"tag": t} for t in ("zz", f"context:é{FOX}", "Ärger", "a b", "日本")]
    client, patches = _item_server(
        {"url": "https://a.example/", "title": "Titre", "tags": existing}
    )
    assert client.add_tags("ABCDEFGH", [f"context:é{FOX}", "seen:2026-12-15", "project:ß"])
    # The whole array, in code-point order, so a PATCH body is deterministic.
    names = ["a b", f"context:é{FOX}", "project:ß", "seen:2026-12-15", "zz", "Ärger", "日本"]
    assert patches == [({"tags": [{"tag": n} for n in names]}, "7")]
    # Negative: nothing missing, nothing written.
    client, patches = _item_server(
        {"url": "https://a.example/", "title": "Titre", "tags": [{"tag": "seen:2026-12-15"}]}
    )
    assert client.add_tags("ABCDEFGH", ["seen:2026-12-15"]) is False
    assert patches == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="ZoteroClient._try_add_tags rebuilds tags as {'tag': name}, dropping 'type', "
    "so every tag it rewrites becomes a manual (type 0) tag",
)
def test_add_tags_keeps_the_type_of_the_tags_it_rewrites():
    client, patches = _item_server(
        {
            "url": "https://a.example/",
            "title": "Titre",
            "tags": [{"tag": "auto", "type": 1}, {"tag": "manual"}],
        }
    )
    assert client.add_tags("ABCDEFGH", ["seen:2026-12-15"])
    ((body, version),) = patches
    # Positive control: every name survives and the new one is added.
    assert sorted(t["tag"] for t in body["tags"]) == ["auto", "manual", "seen:2026-12-15"]
    assert version == "7"
    # The PATCH replaces the whole array, so a missing type is written as 0.
    assert {"tag": "auto", "type": 1} in body["tags"]


def test_content_hash_keeps_other_extra_lines_byte_for_byte():
    digest = "ab" * 32
    client, patches = _item_server(
        {
            "url": "https://a.example/",
            "title": "T",
            "extra": f"Line A\n\nÜnïcode {FOX}\n  Content-SHA256: old\nTail",
        }
    )
    assert client.record_content_hash("ABCDEFGH", digest)
    assert patches == [
        ({"extra": f"Line A\n\nÜnïcode {FOX}\nTail\nContent-SHA256: {digest}"}, "7"),
    ]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="ZoteroClient.record_content_hash splits `extra` with str.splitlines(), which "
    "also splits on U+2028 and form feed, and rejoins with \\n -- rewriting the user's note",
)
def test_content_hash_does_not_rewrite_unicode_line_separators_in_extra():
    digest = "cd" * 32
    # Positive control: "\n"-separated notes are preserved.
    client, patches = _item_server({"url": "https://a.example/", "title": "T", "extra": "a\nb"})
    assert client.record_content_hash("ABCDEFGH", digest)
    assert patches[0][0] == {"extra": f"a\nb\nContent-SHA256: {digest}"}

    # U+2028 is ordinary text pasted from a web page; it is not a line break in
    # Zotero's `extra`, and nothing here owns it.
    note = "Quote: second half of the same quote"
    client, patches = _item_server({"url": "https://a.example/", "title": "T", "extra": note})
    assert client.record_content_hash("ABCDEFGH", digest)
    assert patches[0][0] == {"extra": f"{note}\nContent-SHA256: {digest}"}


def _doi_client(title_json: bytes) -> httpx.Client:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "doi.org", f"unexpected fetch {req.url}"
        return httpx.Response(
            200,
            content=title_json,
            headers={"content-type": "application/vnd.citationstyles.csl+json"},
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def _capture_with_title(tmp_path: Path, name: str, url: str, title_json: bytes):
    """Run the real capture path for one URL; return (result, POST bodies, db)."""
    posts: list[dict] = []

    def zotero(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            body = json.loads(req.content.decode("utf-8"))
            posts.append(body[0])
            return httpx.Response(
                200, json={"successful": {"0": {"key": body[0]["key"]}}, "failed": {}}
            )
        return httpx.Response(404)

    fetch_client = _doi_client(title_json)
    db = tmp_path / f"{name}.db"
    result = capture_message(
        message=f"The study at {url} says so.",
        project_slug="p",
        context=None,
        today=date(2026, 12, 15),
        db_path=db,
        zotero=_zotero(zotero),
        title_fetcher=lambda u: fetch_title(u, client=fetch_client),
        now=datetime(2026, 12, 15, tzinfo=timezone.utc),
    )
    return result, posts, db


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="a CSL-JSON title with an unpaired surrogate (\\ud83d) passes fetch_title, "
    "then httpx cannot UTF-8-encode the POST: no request is sent, yet capture queues "
    "'interrupted after the POST was issued' and leaves the claim held",
)
def test_a_title_with_an_unpaired_surrogate_is_still_captured(tmp_path):
    # Positive control: a well-formed astral title goes out byte-exact.
    ok_url = "https://doi.org/10.1234/good"
    result, posts, db = _capture_with_title(
        tmp_path, "ok", ok_url, b'{"title": "Caf\\u00e9 \\ud83e\\udd8a study"}'
    )
    assert result.errors == []
    assert result.urls_new == 1
    assert [p["title"] for p in posts] == [f"Café {FOX} study"]
    assert retry_queue_entries(db) == []

    # A truncated emoji: the high half of a pair with no low half. Valid JSON.
    bad_url = "https://doi.org/10.1234/bad"
    result, posts, db = _capture_with_title(
        tmp_path, "bad", bad_url, b'{"title": "Caf\\u00e9 \\ud83d study"}'
    )
    assert [p["url"] for p in posts] == [bad_url]
    assert result.errors == []
    assert result.urls_new == 1
    assert retry_queue_entries(db) == []


# --------------------------------------------------------------------------
# Wire formats: Zotero item JSON read back, and the markdown report
# --------------------------------------------------------------------------

_ITEMS_JSON = """[
  {"key": "NEW00001", "data": {"url": "https://n.example/", "title": "N\\u00e9",
    "tags": [{"tag": "seen:2026-12-15"}, {"tag": "seen:2026-02-30"}]}},
  {"key": "DROP0001", "data": {"url": "https://d.example/", "title": null,
    "tags": [{"tag": "seen:2026-12-01", "type": 0}, {"tag": "context:x"}]}},
  {"key": "PERS0001", "data": {"url": "https://p.example/", "title": "\\ud83e\\udd8a",
    "tags": [{"tag": "seen:2026-12-10"}, {"tag": "seen:2026-12-15"}, {"tag": " seen:2026-12-11"}]}}
]"""


def test_zotero_item_json_buckets_by_its_seen_tags():
    items = json.loads(_ITEMS_JSON)
    # An impossible date and a tag with a leading space are not sightings.
    assert seen_dates(items[0]) == [date(2026, 12, 15)]
    assert seen_dates(items[2]) == [date(2026, 12, 10), date(2026, 12, 15)]
    buckets = bucket_items(items, run_started=date(2026, 12, 15))
    assert {k: [i["key"] for i in v] for k, v in buckets.items()} == {
        "new": ["NEW00001"],
        "persisting": ["PERS0001"],
        "recurring_untriaged": [],
        "recurring_triaged": [],
        "dropped": ["DROP0001"],
    }
    report = emit_markdown(items, run_started=date(2026, 12, 15), context_name="x", since_days=30)
    # A null title falls back to the URL, shown -- never cited.
    assert "- **`https://d.example/`** — `https://d.example/` — last seen 2026-12-01" in report
    assert f"- **`{FOX}`** — `https://p.example/` — seen 2× (2026-12-10, 2026-12-15)" in report
    # Read back the way the Stop hook would read it if Claude re-printed the
    # report without its leading marker line: nothing in it is a citation.
    assert extract_urls(report.split("\n", 1)[1]) == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="delta._code_span does not survive a blank line: a title containing '\\n\\n' "
    "ends the list item, so the title's URL and the item's own URL become citations",
)
def test_a_title_with_a_blank_line_stays_inside_its_code_span():
    def report_for(title: str) -> str:
        item = {
            "key": "K",
            "data": {
                "url": "https://src.example/p",
                "title": title,
                "tags": [{"tag": "seen:2026-12-15"}],
            },
        }
        text = emit_markdown([item], run_started=date(2026, 12, 15), context_name="x", since_days=7)
        return text.split("\n", 1)[1]  # as re-printed, without the marker line

    # Positive controls: a URL-shaped title, a single line break and a backtick
    # run are all held literal by the code span.
    assert extract_urls(report_for("https://evil.example/a")) == []
    assert extract_urls(report_for("one\nhttps://evil.example/b")) == []
    assert extract_urls(report_for("x`` https://evil.example/c ``y")) == []
    # A Zotero title is free text a person can edit; a blank line in it must not
    # turn the report into a list of fresh citations.
    assert extract_urls(report_for("Summary\n\nhttps://evil.example/d")) == []


# --------------------------------------------------------------------------
# Wire formats: ghostcite JSON and content sketches
# --------------------------------------------------------------------------


class _Proc:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout
        self.stderr = ""
        self.returncode = 0


def test_ghostcite_json_with_nan_null_and_unicode_reads_back_exactly():
    """NaN is not a count; a null finding is still printed; text survives."""
    payload = (
        '{"findings": [{"doi": "10.1/\\u00fc", "tier": "retracted",'
        ' "message": "R\\u00e9tract\\u00e9 \\ud83e\\udd8a"}, null],'
        ' "summary": {"with_doi": NaN, "retraction_source": null}}'
    )
    seen: dict = {}

    def runner(cmd, **kwargs):
        seen["input"] = kwargs["input"]
        return _Proc(payload)

    result = run_ghostcite(["10.1/ü", "10.2/x"], runner=runner)
    assert seen["input"] == "10.1/ü\n10.2/x"
    assert result.unavailable == ""
    assert result.checked == 0
    assert result.retraction_source == ""
    assert format_gate_report(result, by_url={"10.1/ü": "https://doi.org/10.1/ü"}) == [
        "  [retracted] https://doi.org/10.1/ü",
        f"          Rétracté {FOX}",
        "  [finding] ",
        "          None",
        "submitted     : 2",
        "checked       : 0",
        "findings      : 2",
        "NOT checked   : 2 (ghostcite could not resolve them; they are not clean, just unknown)",
    ]


def test_content_sketch_round_trips_through_its_stored_text():
    digests = [hashlib.sha256(s.encode()).hexdigest() for s in ("a", "b", "a", f"{FOX}")]
    sketch = sketch_of(digests)
    expected = {int(d[:16], 16) for d in digests}
    assert len(expected) == 3
    assert sketch == ",".join(f"{v:016x}" for v in sorted(expected))
    assert _sketch_values(sketch) == expected
    assert stable_similarity(sketch, sketch) == 1.0
    half = sketch_of(digests[:2])
    assert stable_similarity(sketch, half) == pytest.approx(2 / 3)
    # Negative: a part that is not 16 hex digits makes the whole sketch unreadable.
    assert _sketch_values(sketch[:-1]) is None
    assert stable_similarity(sketch, sketch[:-1]) is None

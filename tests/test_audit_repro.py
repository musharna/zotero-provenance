"""Reproducibility audit: the same inputs give byte-identical outputs.

"The same" means across two runs in one process, across separate processes, and
across string-hash seeds (PYTHONHASHSEED). It also means that a timestamp a
caller injects is the timestamp that gets stored, and that state built from the
same set of sightings does not depend on the order they arrived in.

Nothing here talks to a real Zotero library or the network. The Zotero client
is driven over `httpx.MockTransport`, so its real request serialisation runs and
only the server is faked. Page reads are faked the same way.

Each known defect is kept as a strict xfail with the bug in its reason. When
one is fixed the xfail turns into XPASS, which fails the run, and its marker
has to be removed.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import textwrap
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from conftest import clean_env, PLUGIN_ROOT, SCRIPTS_DIR

import zotero_capture.capture as cap
import zotero_capture.sqlite_cache as sqlite_cache
from zotero_capture.drain import drain
from zotero_capture.health import _legacy_id
from zotero_capture.opjournal import journal_path, unfinished_operations
from zotero_capture.snapshot import CHUNK_MAX, hash_page, sketch_of
from zotero_capture.sqlite_cache import (
    enqueue_retry,
    init_db,
    insert_url,
    lookup_url,
    retry_queue_entries,
)
from zotero_capture.zotero_client import ZoteroClient, ZoteroError

IDENTITY = {
    "api_origin": "https://api.zotero.org",
    "library_type": "user",
    "library_id": "4242",
    "collection_key": "COLLKEY2",
}

# Spellings that canonicalise together, an excluded host, a code span that is
# shown rather than cited, and a markdown link. Enough to make the extractor's
# dedup and the capture's ordering do real work.
MESSAGE = (
    "Background is in [the paper](https://Arxiv.org/abs/1706.03762/?utm_source=x) "
    "and https://arxiv.org/abs/1706.03762 again. Compare https://www.nature.com/articles/s41586-021-03819-2, "
    "https://en.wikipedia.org/wiki/People's_Republic_of_China and "
    "https://github.com/someone/repo/pull/3#discussion. "
    "Not these: http://localhost:8080/x, https://example.com/a, `https://shown.org/only`."
)


def _deterministic_keys(monkeypatch) -> list[str]:
    """Replace the per-POST random item key with a counter.

    The key is random on purpose (sqlite_cache.new_zotero_key: two sessions must
    not collide), so it is the one value a replay test has to pin.
    """
    issued: list[str] = []

    def key() -> str:
        issued.append(f"KEY{len(issued) + 1:05d}")
        return issued[-1]

    monkeypatch.setattr(cap, "new_zotero_key", key)
    return issued


def _dump(db: Path, *, skip: tuple[str, ...] = ()) -> dict[str, list[list]]:
    """Every table, every row, in a stable order."""
    conn = sqlite3.connect(db)
    try:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        out = {}
        for name in names:
            if name in skip:
                continue
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({name})")]
            order = ", ".join(cols)
            out[name] = [list(r) for r in conn.execute(f"SELECT * FROM {name} ORDER BY {order}")]
        return out
    finally:
        conn.close()


def _fake_zotero() -> MagicMock:
    z = MagicMock()
    z.post_webpage_item.side_effect = lambda **kw: kw["item_key"]
    z.add_tags.return_value = True
    return z


def _capture(db: Path, zotero, *, now: datetime, today: date, message: str = MESSAGE, **kw):
    return cap.capture_message(
        message=message,
        project_slug="thesis",
        context="lit-review",
        today=today,
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda url: url if "github.com" in url else f"Title of {url}",
        now=now,
        **kw,
    )


# --- one process, two runs ----------------------------------------------------


def test_capture_twice_with_frozen_clock_writes_identical_index(tmp_path, monkeypatch):
    """Two captures of one message with one frozen `now` leave identical indexes.

    `identity` is left out here on purpose: the identity row carries its own
    clock defect, pinned by the xfail below. Everything else in the index,
    claims and pending tags included, has to come out byte for byte the same.
    """
    now = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
    dumps, posts = [], []
    for run in ("one", "two"):
        _deterministic_keys(monkeypatch)
        db = tmp_path / run / "index.db"
        z = _fake_zotero()
        result = _capture(db, z, now=now, today=date(2026, 3, 4))
        assert result.errors == []
        dumps.append(_dump(db))
        posts.append([c.kwargs for c in z.post_webpage_item.call_args_list])

    assert dumps[0] == dumps[1]
    assert posts[0] == posts[1]
    # Exact values, so "equal" cannot mean "equally empty".
    assert [p["url_canonical"] for p in posts[0]] == [
        "https://arxiv.org/abs/1706.03762",
        "https://www.nature.com/articles/s41586-021-03819-2",
        "https://en.wikipedia.org/wiki/People's_Republic_of_China",
        "https://github.com/someone/repo/pull/3",
    ]
    assert posts[0][3]["tags"] == [
        "context:lit-review",
        "project:thesis",
        "seen:2026-03-04",
        "domain:github.com",
        "title:unresolved",
    ]
    rows = {r[0]: r for r in dumps[0]["url_index"]}
    assert rows["https://arxiv.org/abs/1706.03762"][1:6] == [
        "KEY00001",
        "2026-03-04",
        "2026-03-04",
        "KEY00001",
        now.isoformat(),
    ]
    assert len(dumps[0]["claim_link"]) == 4
    assert {r[5] for r in dumps[0]["claim_link"]} == {now.isoformat()}

    # Positive control: the dump does see the clock. A different `now` must
    # change it, or the equality above proved nothing about timestamps.
    _deterministic_keys(monkeypatch)
    later = tmp_path / "later" / "index.db"
    _capture(later, _fake_zotero(), now=now + timedelta(seconds=1), today=date(2026, 3, 4))
    assert _dump(later) != dumps[0]


class _WallClock(datetime):
    """A `datetime` whose `now()` is whatever the test says the wall clock reads."""

    reading = datetime(2000, 1, 1, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.reading


def test_identity_row_does_not_depend_on_the_wall_clock(tmp_path, monkeypatch):
    now = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(sqlite_cache, "datetime", _WallClock)
    dumps = []
    for run, wall in (("one", "2026-12-01T09:00:00"), ("two", "2026-12-02T09:00:00")):
        _deterministic_keys(monkeypatch)
        _WallClock.reading = datetime.fromisoformat(wall).replace(tzinfo=timezone.utc)
        db = tmp_path / run / "index.db"
        _capture(db, _fake_zotero(), now=now, today=date(2026, 3, 4), identity=IDENTITY)
        dumps.append(_dump(db))

    # Positive control: identity is recorded, and everything but it reproduces.
    identity_rows = [d["index_identity"] for d in dumps]
    assert [r[0][1:5] for r in identity_rows] == [list(IDENTITY.values())] * 2
    assert {k: v for k, v in dumps[0].items() if k != "index_identity"} == {
        k: v for k, v in dumps[1].items() if k != "index_identity"
    }
    # The defect: same inputs, same frozen `now`, different bytes on disk.
    assert identity_rows[0] == identity_rows[1], (
        f"bound_at followed the wall clock: {identity_rows[0][0][5]} vs {identity_rows[1][0][5]}"
    )


def test_reopening_an_index_with_its_own_identity_keeps_when_it_was_bound(tmp_path):
    """bound_at is when the binding was made, not when the index was last opened."""
    first = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
    later = first + timedelta(days=30)

    def bound(db: Path) -> list:
        [row] = _dump(db)["index_identity"]
        return row[1:]

    db = tmp_path / "index.db"
    _capture(db, _fake_zotero(), now=first, today=date(2026, 3, 4), identity=IDENTITY)
    assert bound(db) == [*IDENTITY.values(), first.isoformat()]
    again = _capture(db, _fake_zotero(), now=later, today=date(2026, 4, 3), identity=IDENTITY)
    assert (again.refused, again.urls_recurring) == (None, again.urls_seen)
    assert bound(db) == [*IDENTITY.values(), first.isoformat()]

    # Positive control: a binding that does change -- an empty index may
    # rebind -- is written, and stamped with the clock of the run that made it.
    empty = tmp_path / "empty.db"
    moved = {**IDENTITY, "collection_key": "OTHRKEY2"}
    _capture(
        empty, _fake_zotero(), now=first, today=date(2026, 3, 4), identity=IDENTITY, message=""
    )
    _capture(empty, _fake_zotero(), now=later, today=date(2026, 4, 3), identity=moved, message="")
    assert bound(empty) == [*moved.values(), later.isoformat()]


# --- order of sightings ---------------------------------------------------------


def test_last_seen_does_not_depend_on_the_order_sightings_arrive(tmp_path, monkeypatch):
    url = "https://www.nature.com/articles/s41586-021-03819-2"
    now = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)

    def replay_into(db: Path, z):
        def replay(entry):
            # What scripts/drain_queue.py does: the original sighting date.
            return _capture(
                db, z, now=now, today=date.fromisoformat(entry["seen_date"]), message=url
            )

        return replay

    finals = {}
    for order in ("replay_first", "fresh_first"):
        db = tmp_path / order / "index.db"
        init_db(db)
        insert_url(db, url, "ITEMKEY2", date(2026, 11, 20))
        # A recurring citation on 12-01 whose PATCH failed was queued with its
        # own date. On 12-10 the URL is cited again and that capture works.
        assert enqueue_retry(
            db,
            url_canonical=url,
            project="thesis",
            context="lit-review",
            seen_date="2026-12-01",
            error="PATCH /items/ITEMKEY2 failed: 503",
            now="2026-12-01T10:00:00+00:00",
        )
        z = _fake_zotero()
        if order == "replay_first":
            result = drain(db, replay=replay_into(db, z))
            _capture(db, z, now=now, today=date(2026, 12, 10), message=url)
        else:
            _capture(db, z, now=now, today=date(2026, 12, 10), message=url)
            result = drain(db, replay=replay_into(db, z))
        # Positive control: the replay ran, was recovered, and filed the
        # ORIGINAL date -- which is correct and must stay that way.
        assert result.recovered_urls == [url]
        assert retry_queue_entries(db) == []
        sent = sorted(tag for c in z.add_tags.call_args_list for tag in c.args[1])
        assert "seen:2026-12-01" in sent and "seen:2026-12-10" in sent
        finals[order] = lookup_url(db, url)

    assert finals["replay_first"]["last_seen"] == "2026-12-10"
    # The defect: the same two sightings, the other order, a different index.
    assert finals["fresh_first"]["last_seen"] == "2026-12-10", (
        f"last_seen went back to {finals['fresh_first']['last_seen']} after a replay"
    )


# --- timestamps read when the event happens -------------------------------------


def _ticking_capture(tmp_path, monkeypatch, zotero):
    """Run a capture whose clock advances 100 s for every title fetch.

    No `now` is passed, so capture reads the real-time path (`datetime.now`),
    which is the one the detached worker uses.
    """
    t0 = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
    clock = [t0]

    class Ticking(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    def fetch(url: str) -> str:
        clock[0] += timedelta(seconds=100)
        return f"Title of {url}"

    monkeypatch.setattr(cap, "datetime", Ticking)
    db = tmp_path / "index.db"
    result = cap.capture_message(
        message="First https://alpha.org/x then https://beta.org/y.",
        project_slug="thesis",
        context=None,
        today=date(2026, 3, 1),
        db_path=db,
        zotero=zotero,
        title_fetcher=fetch,
    )
    return db, result, t0


def _post_fails_for_beta() -> MagicMock:
    z = _fake_zotero()

    def post(**kw):
        if "beta.org" in kw["url_canonical"]:
            raise ZoteroError("POST /items failed: 503 upstream")
        return kw["item_key"]

    z.post_webpage_item.side_effect = post
    return z


def test_retry_queue_failure_time_is_read_when_the_failure_happens(tmp_path, monkeypatch):
    db, result, t0 = _ticking_capture(tmp_path, monkeypatch, _post_fails_for_beta())
    # Positive control: alpha landed, beta failed and was queued, and the
    # reservation for beta read the clock when it was taken (after alpha's fetch).
    assert result.urls_new == 1
    assert [e.url for e in result.errors] == ["https://beta.org/y"]
    claim = lookup_url(db, "https://beta.org/y")
    assert claim["claimed_at"] == (t0 + timedelta(seconds=100)).isoformat()
    (entry,) = retry_queue_entries(db)
    # The defect: the POST that failed went out after its claim was taken.
    assert entry["first_failed"] >= claim["claimed_at"], (
        f"first_failed {entry['first_failed']} is earlier than the claim it failed "
        f"under ({claim['claimed_at']})"
    )


def test_one_failed_post_counts_one_attempt(tmp_path, monkeypatch):
    db, result, _t0 = _ticking_capture(tmp_path, monkeypatch, _post_fails_for_beta())
    assert [e.code for e in result.errors] == ["zotero_error"]
    (entry,) = retry_queue_entries(db)
    # Positive control: the entry is the right one, with the real error.
    assert entry["url_canonical"] == "https://beta.org/y"
    assert entry["seen_date"] == "2026-03-01"
    assert entry["last_error"] == "POST /items failed: 503 upstream"
    # The defect: one failure, two attempts. RETRY_MAX_ATTEMPTS is 5, so the
    # drain abandons after three real tries, not five.
    assert entry["attempts"] == 1, f"one failure counted {entry['attempts']} attempts"


def test_a_post_cut_off_by_the_deadline_is_queued_with_the_time_it_was_cut_off(
    tmp_path, monkeypatch
):
    """The worker deadline is queued on its own path, not settle_failure's; it
    reads the clock at the failure too."""
    from zotero_capture.cli import HookTerminated

    z = _fake_zotero()

    def post(**kw):
        if "beta.org" in kw["url_canonical"]:
            raise HookTerminated("terminated by worker deadline 120s")
        return kw["item_key"]

    z.post_webpage_item.side_effect = post
    with pytest.raises(HookTerminated):
        _ticking_capture(tmp_path, monkeypatch, z)
    db = tmp_path / "index.db"
    # Positive control: alpha landed, and beta's claim read the clock after
    # alpha's fetch, so a stamp from the message's start is strictly earlier.
    assert lookup_url(db, "https://alpha.org/x")["zotero_key"]
    claim = lookup_url(db, "https://beta.org/y")
    assert claim["claimed_at"] == "2026-03-01T12:01:40+00:00"
    (entry,) = retry_queue_entries(db)
    assert entry["url_canonical"] == "https://beta.org/y"
    assert entry["first_failed"] >= claim["claimed_at"], (
        f"first_failed {entry['first_failed']} is earlier than the claim it failed "
        f"under ({claim['claimed_at']})"
    )


# --- the operation journal, written by real processes ---------------------------

# POSIX TZ strings: libc parses these without tzdata. "AHEAD-14" is UTC+14 and
# "BEHIND+12" is UTC-12, 26 hours apart, so a run started later in real time
# carries a lexically EARLIER local timestamp whatever second it lands in.
_START_AND_DIE = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from zotero_capture.opjournal import OperationJournal
    journal = OperationJournal(Path(sys.argv[1]), sys.argv[2])
    journal.__enter__()
    journal.step(target=sys.argv[2] + "-row", action="trash")
    os._exit(0)  # a SIGKILL'd run: no end record
    """
)


def _run_and_die(db: Path, command: str, tz: str, state: Path) -> None:
    env = clean_env(state)
    env["TZ"] = tz
    env["PYTHONPATH"] = str(SCRIPTS_DIR)
    subprocess.run(
        [sys.executable, "-c", _START_AND_DIE, str(db), command],
        env=env,
        cwd=PLUGIN_ROOT,
        check=True,
        timeout=60,
    )


def test_unfinished_operations_are_newest_first_across_utc_offsets(tmp_path):
    """Runs written under different UTC offsets (DST, cron in UTC) come out newest
    first. Sorting on the local-time ts STRING put the run that started first at
    the top."""
    db = tmp_path / "index.db"
    _run_and_die(db, "earlier-run", "AHEAD-14", tmp_path / "s1")
    _run_and_die(db, "later-run", "BEHIND+12", tmp_path / "s2")
    ops = unfinished_operations(db)
    # Positive control: both interrupted runs are found, with their last step
    # and the offset each was written under.
    assert sorted(o["command"] for o in ops) == ["earlier-run", "later-run"]
    assert {o["last_target"] for o in ops} == {"earlier-run-row", "later-run-row"}
    started = {o["command"]: o["started"] for o in ops}
    assert started["earlier-run"].endswith("+1400") and started["later-run"].endswith("-1200")
    # The run that started first is not at the top.
    assert [o["command"] for o in ops] == ["later-run", "earlier-run"], [
        (o["command"], o["started"]) for o in ops
    ]


def test_unfinished_operations_same_second_is_newest_first(tmp_path):
    db = tmp_path / "index.db"
    events = [
        {"op_id": "old", "command": "prune", "event": "start", "ts": "2026-12-15T10:00:00+0000"},
        {"op_id": "new", "command": "repair", "event": "start", "ts": "2026-12-15T10:00:00+0000"},
        {"op_id": "done", "command": "retire", "event": "start", "ts": "2026-12-15T10:00:00+0000"},
        {"op_id": "done", "command": "retire", "event": "end", "ts": "2026-12-15T10:00:00+0000"},
    ]
    journal_path(db).write_text("".join(json.dumps(e) + "\n" for e in events))
    ops = unfinished_operations(db)
    # Positive control: the run that ended is not reported.
    assert sorted(o["op_id"] for o in ops) == ["new", "old"]
    # The later line in an append-only journal started later.
    assert [o["op_id"] for o in ops] == ["new", "old"]


def test_unfinished_operations_orders_by_time_within_one_offset(tmp_path):
    """The ordering within one offset, beside the across-offsets case above."""
    db = tmp_path / "index.db"
    events = [
        {"op_id": "a", "command": "prune", "event": "start", "ts": "2026-12-15T09:00:00+0000"},
        {"op_id": "b", "command": "repair", "event": "start", "ts": "2026-12-15T11:00:00+0000"},
        {"op_id": "c", "command": "retire", "event": "start", "ts": "2026-12-15T10:00:00+0000"},
        {"op_id": "c", "command": "retire", "event": "end", "ts": "2026-12-15T10:00:01+0000"},
    ]
    journal_path(db).write_text("".join(json.dumps(e) + "\n" for e in events))
    assert [o["op_id"] for o in unfinished_operations(db)] == ["b", "a"]


# --- pure functions whose output must not depend on how input arrived -----------

_DIGEST_A = hashlib.sha256(b"a").hexdigest()  # ca978112ca1bbdca...
_DIGEST_B = hashlib.sha256(b"b").hexdigest()  # 3e23e8160039594a...


def test_sketch_ignores_order_and_repeats():
    expected = "3e23e8160039594a,ca978112ca1bbdca"
    assert sketch_of([_DIGEST_A, _DIGEST_B]) == expected
    assert sketch_of([_DIGEST_B, _DIGEST_A, _DIGEST_A]) == expected
    assert sketch_of(iter({_DIGEST_A, _DIGEST_B})) == expected
    # Positive control: a different set is a different sketch.
    assert sketch_of([_DIGEST_A]) == "ca978112ca1bbdca"
    with pytest.raises(ValueError, match="sha256 hex digests"):
        sketch_of(["not-a-digest"])


def test_legacy_incident_id_ignores_json_key_order():
    a = {"ts": "2026-08-01T10:00:00-0400", "root": "/r/0.3.0", "urls_new": 1}
    b = {"urls_new": 1, "root": "/r/0.3.0", "ts": "2026-08-01T10:00:00-0400"}
    expected = "legacy:" + hashlib.sha256(json.dumps(a, sort_keys=True).encode()).hexdigest()[:16]
    assert _legacy_id(a) == _legacy_id(b) == expected
    # Positive control: content that differs is a different id.
    assert _legacy_id({**a, "urls_new": 2}) != expected


def _page_body(n_blocks: int = 1000) -> bytes:
    """32,000 bytes of fixed, structureless content."""
    return b"".join(hashlib.sha256(i.to_bytes(4, "big")).digest() for i in range(n_blocks))


def _read(body: bytes, chunk: int, *, max_bytes: int):
    def handler(request: httpx.Request) -> httpx.Response:
        pieces = (body[i : i + chunk] for i in range(0, len(body), chunk))
        return httpx.Response(200, content=pieces)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return hash_page("https://pages.org/doc", client=client, max_bytes=max_bytes)


@pytest.mark.parametrize("max_bytes", [10**9, 20_001])
def test_page_read_does_not_depend_on_transport_chunking(max_bytes):
    body = _page_body()
    reads = [
        _read(body, chunk, max_bytes=max_bytes) for chunk in (1, 7, 64, CHUNK_MAX + 3, len(body))
    ]
    assert all(r == reads[0] for r in reads[1:])
    covered = body[: min(len(body), max_bytes)]
    assert reads[0].digest == hashlib.sha256(covered).hexdigest()
    assert reads[0].covers_bytes == len(covered)
    assert reads[0].complete is (max_bytes >= len(body))
    assert sum(u.nbytes for u in reads[0].units) == len(covered)
    # Positive control: one changed byte inside the covered span is seen.
    flipped = bytearray(body)
    flipped[5000] ^= 0xFF
    other = _read(bytes(flipped), 64, max_bytes=max_bytes)
    assert other.digest != reads[0].digest and other.units != reads[0].units


def _tags_patch(existing: list[str]) -> dict:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            data = {
                "url": "https://pages.org/doc",
                "title": "A real title",
                "tags": [{"tag": t} for t in existing],
            }
            return httpx.Response(200, json={"data": data}, headers={"Last-Modified-Version": "7"})
        return httpx.Response(204)

    client = ZoteroClient(
        api_key="k",
        library_id="4242",
        library_type="user",
        web_sources_collection_key="COLLKEY2",
        transport=httpx.MockTransport(handler),
    )
    with client:
        assert client.add_tags("ITEMKEY2", ["seen:2026-03-04", "context:lit-review"]) is True
    patch = [r for r in seen if r.method == "PATCH"]
    assert len(patch) == 1 and patch[0].headers["If-Unmodified-Since-Version"] == "7"
    return {"body": patch[0].content}


def test_tag_patch_bytes_do_not_depend_on_existing_tag_order():
    existing = ["seen:2026-01-02", "project:thesis", "domain:pages.org", "context:general"]
    bodies = {_tags_patch(order)["body"] for order in (existing, existing[::-1], sorted(existing))}
    assert len(bodies) == 1
    assert json.loads(bodies.pop()) == {
        "tags": [
            {"tag": "context:general"},
            {"tag": "context:lit-review"},
            {"tag": "domain:pages.org"},
            {"tag": "project:thesis"},
            {"tag": "seen:2026-01-02"},
            {"tag": "seen:2026-03-04"},
        ]
    }


# --- across processes and string-hash seeds --------------------------------------

# Runs in a fresh interpreter under a given PYTHONHASHSEED and prints one JSON
# object. Every output a person or Zotero sees is in it: request bytes sent to
# the (faked) API, index and ledger rows, report text, digests.
_PROBE = textwrap.dedent(
    r"""
    import hashlib, json, sqlite3, sys
    from datetime import date, datetime, timedelta, timezone
    from pathlib import Path

    import httpx
    import zotero_capture.capture as cap
    from zotero_capture import delta, health, snapshot
    from zotero_capture.health_ledger import mutation_id
    from zotero_capture.repair import plan_repair
    from zotero_capture.sqlite_cache import init_db, insert_url
    from zotero_capture.url_processing import canonicalize, extract_urls, is_excluded
    from zotero_capture.zotero_client import ZoteroClient

    work = Path(sys.argv[1])
    message = sys.argv[2]
    out = {}

    # A control the comparison must NOT include: plain set order. It proves the
    # seed reached this process, so agreement elsewhere is not an accident.
    out["control"] = list({"alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta"})

    raw = extract_urls(message)
    out["extract"] = [[u, canonicalize(u), is_excluded(canonicalize(u))] for u in raw]

    keys = iter(f"KEY{i:05d}" for i in range(1, 100))
    cap.new_zotero_key = lambda: next(keys)
    cap.installed_version = lambda: cap.__version__
    sent = []

    def zotero_api(request):
        sent.append([request.method, request.url.path, request.content.decode(),
                     request.headers.get("If-Unmodified-Since-Version")])
        if request.method == "POST":
            key = json.loads(request.content)[0]["key"]
            return httpx.Response(200, json={"successful": {"0": {"key": key}}, "failed": {}})
        if request.method == "GET":
            data = {"url": "https://www.nature.com/articles/s41586-021-03819-2",
                    "title": "https://www.nature.com/articles/s41586-021-03819-2",
                    "tags": [{"tag": t} for t in ("zeta:z", "seen:2026-01-01", "title:unresolved",
                                                   "alpha:a", "project:other")]}
            return httpx.Response(200, json={"data": data}, headers={"Last-Modified-Version": "11"})
        return httpx.Response(204)

    db = work / "index.db"
    ledger = work / "health.db"
    init_db(db)
    insert_url(db, "https://www.nature.com/articles/s41586-021-03819-2", "OLDKEY22", date(2026, 1, 1))
    with ZoteroClient(api_key="k", library_id="4242", library_type="user",
                      web_sources_collection_key="COLLKEY2",
                      transport=httpx.MockTransport(zotero_api)) as z:
        result = cap.capture_message(
            message=message, project_slug="thesis", context="lit-review",
            today=date(2026, 3, 4), db_path=db, zotero=z,
            title_fetcher=lambda u: u if "github.com" in u else "Title of " + u,
            now=datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc),
            incident_id="capture-0001", running_root="/plugins/0.65.0",
            pinned_root="/plugins/0.66.0", ledger_path=ledger)
    out["result"] = [result.urls_seen, result.urls_new, result.urls_recurring,
                     result.urls_excluded, result.claims_recorded,
                     [[e.url, e.code, e.message] for e in result.errors]]
    out["zotero_requests"] = sent

    def dump(path, skip=()):
        conn = sqlite3.connect(path)
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        res = {}
        for t in tables:
            if t in skip:
                continue
            cols = ", ".join(r[1] for r in conn.execute(f"PRAGMA table_info({t})"))
            res[t] = [list(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY {cols}")]
        conn.close()
        return res

    out["index"] = dump(db)
    out["ledger"] = dump(ledger)
    out["mutation_id"] = mutation_id("capture-0001", "https://arxiv.org/abs/1706.03762")

    body = b"".join(hashlib.sha256(i.to_bytes(4, "big")).digest() for i in range(600))
    nonce = body[:9000] + b"csrf=0123456789abcdef" + body[9000:]

    def read(content, chunk):
        def page(request):
            return httpx.Response(200, content=(content[i:i + chunk]
                                                for i in range(0, len(content), chunk)))
        with httpx.Client(transport=httpx.MockTransport(page)) as c:
            return snapshot.hash_page("https://pages.org/doc", client=c, max_bytes=15_000)

    first, second = read(body, 97), read(nonce, 1000)
    stable = snapshot.stable_digest(first, second)
    out["page"] = [first.digest, first.covers_bytes, first.complete,
                   snapshot.sketch_of(u.digest for u in first.units),
                   None if stable is None else [stable.digest, stable.covers_bytes]]

    lines = [
        json.dumps({"ts": "2026-03-04T05:00:00+0000", "event": "hook-terminated"}),
        json.dumps({"ts": "2026-03-04T05:01:00+0000", "refused": "x", "refused_kind": "stale-root-refused"}),
        json.dumps({"ts": "2026-03-04T05:02:00+0000", "event": "detach-failed"}),
        json.dumps({"ts": "2026-03-04T05:03:00+0000", "event": "configuration-error"}),
        json.dumps({"ts": "2026-03-04T05:04:00+0000", "version": "0.66.0", "urls_seen": 2,
                    "errors": [{"code": "zotero_error", "message": "503", "url": "https://a.org"}]}),
        json.dumps({"ts": "2026-03-04T05:05:00+0000", "version": "0.3.0", "root": "/plugins/0.3.0",
                    "urls_new": 1, "pinned_root": "/plugins/0.66.0", "project": "thesis"}),
    ]
    out["health"] = health.evaluate(lines, pinned_root="/plugins/0.66.0",
                                    now=datetime(2026, 3, 4, 6, 0, tzinfo=timezone.utc),
                                    window=timedelta(hours=24), ledger_path=ledger)
    out["incidents"] = health.incidents(lines, pinned_root="/plugins/0.66.0", require_id=False)

    def item(url, *tags):
        return {"data": {"url": url, "title": "T " + url, "tags": [{"tag": t} for t in tags]}}

    items = [item("https://a.org/1", "seen:2026-03-04"),
             item("https://b.org/2", "seen:2026-03-01", "seen:2026-03-04"),
             item("https://c.org/3", "seen:2026-02-01", "seen:2026-03-01", "seen:2026-03-04"),
             item("https://d.org/4", "seen:2026-02-01", "seen:2026-03-01", "triaged",
                  "seen:2026-03-04"),
             item("https://e.org/5", "seen:2026-02-11")]
    out["delta"] = delta.emit_markdown(items, run_started=date(2026, 3, 4),
                                       context_name="lit-review", since_days=30)

    snap = snapshot.SnapshotResult(examined=6, hashed=1, unreachable=5,
                                   hashed_urls=["https://a.org/1"],
                                   by_outcome={"ok": 1, "gone": 2, "blocked": 2, "timeout": 1},
                                   refused_by={"z.org": 2}, gone_at={"b.org": 1, "a.org": 1})
    out["snapshot_report"] = snapshot.format_snapshot_report(snap, dry_run=False)

    rows = [{"url_canonical": u, "zotero_key": k, "first_seen": "2026-08-01"} for u, k in (
        ("https://*.b.org/*", "AAAAAAA4"), ("https://c.org/p**", "AAAAAAA5"),
        ("https://c.org/p", "AAAAAAA3"), ("https://d.org/q**", ""))]
    out["repair_plan"] = [[s.url, s.zotero_key, s.action, s.corrected, s.reason]
                          for s in plan_repair(rows)]
    print(json.dumps(out, sort_keys=True))
    """
)

SEEDS = ("0", "1", "4242", "random")


@pytest.fixture(scope="module")
def probe_runs(tmp_path_factory) -> dict[str, dict]:
    runs = {}
    for seed in SEEDS:
        work = tmp_path_factory.mktemp(f"seed-{seed}")
        env = clean_env(work / "state")
        env["PYTHONHASHSEED"] = seed
        env["PYTHONPATH"] = str(SCRIPTS_DIR)
        env["TZ"] = "UTC"
        done = subprocess.run(
            [sys.executable, "-c", _PROBE, str(work), MESSAGE],
            env=env,
            cwd=PLUGIN_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert done.returncode == 0, done.stderr
        runs[seed] = json.loads(done.stdout)
    return runs


PROBED = (
    "extract",
    "result",
    "zotero_requests",
    "index",
    "ledger",
    "mutation_id",
    "page",
    "health",
    "incidents",
    "delta",
    "snapshot_report",
    "repair_plan",
)


@pytest.mark.parametrize("output", PROBED)
def test_output_is_identical_across_hash_seeds(probe_runs, output):
    values = {seed: json.dumps(run[output], sort_keys=True) for seed, run in probe_runs.items()}
    assert len(set(values.values())) == 1, {s: v[:300] for s, v in values.items()}
    assert probe_runs["0"][output] not in (None, [], {}, "")


def test_probe_harness_sees_the_seed(probe_runs):
    """Seen-to-fail control for the comparison above.

    A plain set of strings iterates in hash order, so it must differ between
    seeds 0 and 1. If it did not, the seed never reached the child and the
    "identical across seeds" results would be vacuous.
    """
    assert sorted(probe_runs["0"]["control"]) == sorted(probe_runs["1"]["control"])
    assert probe_runs["0"]["control"] != probe_runs["1"]["control"]


def test_probe_outputs_carry_exact_values(probe_runs):
    """Pin what the seed-invariant outputs ARE, not only that they agree."""
    run = probe_runs["0"]
    assert [e[1] for e in run["extract"]] == [
        "https://arxiv.org/abs/1706.03762",
        "https://arxiv.org/abs/1706.03762",
        "https://www.nature.com/articles/s41586-021-03819-2",
        "https://en.wikipedia.org/wiki/People's_Republic_of_China",
        "https://github.com/someone/repo/pull/3",
        "http://localhost:8080/x",
        "https://example.com/a",
    ]
    assert [e[2] for e in run["extract"]] == [False] * 5 + [True, True]
    # seen, new, recurring, excluded, claims, errors
    assert run["result"] == [4, 3, 1, 2, 4, []]
    methods = [r[0] for r in run["zotero_requests"]]
    assert methods == ["POST", "GET", "PATCH", "POST", "POST"]
    patch = json.loads(run["zotero_requests"][2][2])
    # The existing tags arrived in a scrambled order and leave sorted, with the
    # stale unresolved marker retired because the title now resolves.
    assert patch == {
        "tags": [
            {"tag": "alpha:a"},
            {"tag": "context:lit-review"},
            {"tag": "project:other"},
            {"tag": "project:thesis"},
            {"tag": "seen:2026-01-01"},
            {"tag": "seen:2026-03-04"},
            {"tag": "zeta:z"},
        ],
        "title": "Title of https://www.nature.com/articles/s41586-021-03819-2",
    }
    assert run["zotero_requests"][2][3] == "11"
    first_post = json.loads(run["zotero_requests"][0][2])
    assert first_post[0]["key"] == "KEY00001"
    assert first_post[0]["tags"] == [
        {"tag": "context:lit-review"},
        {"tag": "project:thesis"},
        {"tag": "seen:2026-03-04"},
        {"tag": "domain:arxiv.org"},
    ]
    # One stale-root incident per written URL, each keyed by url, all four.
    assert len(run["ledger"]["incidents"]) == 4
    assert {r[5] for r in run["ledger"]["incidents"]} == {"stale"}
    assert run["page"][1:3] == [15_000, False]
    assert run["page"][4] is not None and run["page"][4][1] > 13_500
    assert run["health"][1].startswith("4 refusal(s) recorded in the last 24 hours (")
    assert "(configuration-error, detach-failed, hook-terminated; newest" in run["health"][1]
    assert run["incidents"][0]["id"].startswith("legacy:")
    assert run["snapshot_report"][-3:] == [
        "where the dead links are (404/410, after redirects):",
        "  a.org                           : 1",
        "  b.org                           : 1",
    ]
    assert run["repair_plan"] == [
        ["https://*.b.org/*", "AAAAAAA4", "skip", "", "not a URL (regex or wildcard)"],
        ["https://c.org/p**", "AAAAAAA5", "merge", "https://c.org/p", ""],
        ["https://d.org/q**", "", "skip", "https://d.org/q", "claim never completed"],
    ]

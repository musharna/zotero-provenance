"""Golden outputs: the exact text a person reads, pinned for representative inputs.

Every expected string below was written by hand from the formatting code, not
captured from a run and pasted back. A golden copied from the code's own output
encodes whatever the code did, bugs included, and can then only ever pass.

Nothing here talks to Zotero or the network. Each client is a fake that records
what it was asked; the scripts' `load_config` and `build_client` are replaced so
no credential is read and no library can be written. sqlite indexes, ledgers and
journals are real, under `tmp_path`, because the reports read them.

Tests marked `xfail(strict=True, raises=KnownDefect)` reproduce a defect in the
rendered output. Each one names it, and only the assertion that shows it runs
inside `known_defect()` (conftest.py), so a broken control fails the run
instead of passing as the known bug. Strict means the test turns red the moment
the defect is fixed, so the marker cannot outlive the bug.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import PLUGIN_ROOT, KnownDefect, clean_env, known_defect
from zotero_capture import health_cli
from zotero_capture.claims import format_claims, record_claim, search_claims
from zotero_capture.config import Config
from zotero_capture.delta import emit_markdown
from zotero_capture.drain import drain, format_drain_report
from zotero_capture.health import evaluate
from zotero_capture.health_ledger import open_incident
from zotero_capture.prune import format_prune_report, prune
from zotero_capture.snapshot import SnapshotResult, VerifyResult
from zotero_capture.snapshot import format_snapshot_report, format_verify_report
from zotero_capture.sqlite_cache import enqueue_retry, init_db, insert_url, retry_queue_depth

MARKER = "<!-- zotero-provenance: generated report, not citations -->"


@pytest.fixture(autouse=True)
def _restore_package_logger():
    """The scripts' main() attaches a stderr handler and sets INFO on the package
    logger. Left in place, that leaks into later tests that assert the logger's
    unconfigured state (test_cli_logging.py), so it is put back after each test."""
    logger = logging.getLogger("zotero_capture")
    saved_handlers, saved_level = list(logger.handlers), logger.level
    yield
    logger.handlers[:] = saved_handlers
    logger.setLevel(saved_level)


# --------------------------------------------------------------------------- fakes


def _item(key: str, url: str, title: str, tags: list[str]) -> dict:
    return {
        "key": key,
        "data": {"key": key, "url": url, "title": title, "tags": [{"tag": t} for t in tags]},
    }


class FakeZotero:
    """Stands in for ZoteroClient. Records every call; performs none."""

    def __init__(self, items=(), *, tagged=None, trash=None) -> None:
        self.items = list(items)
        self.tagged = tagged or {}
        self.trash = trash or {}
        self.calls: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_collection_items(self, limit: int | None = None):
        self.calls.append(("iter", limit))
        yield from self.items

    def query_by_tag(self, tag: str):
        self.calls.append(("query_by_tag", tag))
        return list(self.tagged.get(tag, []))

    def trash_item(self, key: str, *, expect_url: str) -> bool:
        self.calls.append(("trash", key, expect_url))
        outcome = self.trash.get(key, True)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def add_tags(self, key: str, tags: list[str]) -> None:
        self.calls.append(("add_tags", key, tuple(tags)))


def _config(state: Path) -> Config:
    return Config(
        api_key="test-key-not-real",
        library_id="1",
        library_type="user",
        collection_key="COLL0001",
        state_dir=state,
    )


def _patch_script(monkeypatch, module, state: Path, zotero: FakeZotero | None = None) -> None:
    """Point a maintenance script at a fake config and, if it builds one, a fake client."""
    monkeypatch.setattr(module, "load_config", lambda *a, **k: _config(state))
    if zotero is not None:
        monkeypatch.setattr(module, "build_client", lambda *a, **k: zotero)


# --------------------------------------------------------------------- source delta


def _delta_items() -> list[dict]:
    return [
        _item("N1", "https://new.example/a", "New paper", ["context:lit", "seen:2026-12-15"]),
        # No title: the URL stands in for it.
        _item("P1", "https://persist.example/p", "", ["seen:2026-11-01", "seen:2026-12-15"]),
        # A backtick in the title needs a two-backtick fence.
        _item(
            "R1",
            "https://rec.example/r",
            "Use `x` here",
            ["seen:2026-10-01", "seen:2026-11-01", "seen:2026-12-15"],
        ),
        _item(
            "T1",
            "https://tri.example/t",
            "Triaged one",
            ["triaged", "seen:2026-10-01", "seen:2026-11-01", "seen:2026-12-15"],
        ),
        _item("D1", "https://drop.example/d", "Gone one", ["seen:2026-11-20"]),
    ]


GOLDEN_DELTA = "\n".join(
    [
        MARKER,
        "",
        "## Source delta — context:lit",
        "",
        "**Window:** last 90 days · **This run:** 2026-12-15 · **Prior runs in window:** 3"
        " (2026-10-01, 2026-11-01, 2026-11-20)",
        "",
        "### New (1)",
        "",
        "- **`New paper`** — `https://new.example/a` — first surfaced today",
        "",
        "### Persisting (1)",
        "",
        "- **`https://persist.example/p`** — `https://persist.example/p` — seen 2×"
        " (2026-11-01, 2026-12-15)",
        "",
        "### Recurring (untriaged) (1)",
        "",
        "- **``Use `x` here``** — `https://rec.example/r` — seen 3× over 75 days;"
        " consider `/triage` if no further action is expected",
        "",
        "### Recurring (triaged — informational) (1)",
        "",
        "- **`Triaged one`** — `https://tri.example/t` — seen 3× (triaged)",
        "",
        "### Dropped since last run (1)",
        "",
        "- **`Gone one`** — `https://drop.example/d` — last seen 2026-11-20, not surfaced this run",
        "",
    ]
)


def test_delta_markdown_golden_every_bucket():
    out = emit_markdown(
        _delta_items(), run_started=date(2026, 12, 15), context_name="lit", since_days=90
    )
    assert out == GOLDEN_DELTA
    assert "_No URLs surfaced" not in out

    # Control: with nothing to bucket the report says so, and the header says "none".
    empty = emit_markdown([], run_started=date(2026, 12, 15), context_name="lit", since_days=90)
    assert empty == "\n".join(
        [
            MARKER,
            "",
            "## Source delta — context:lit",
            "",
            "**Window:** last 90 days · **This run:** 2026-12-15 · **Prior runs in window:** 0 (none)",
            "",
            "_No URLs surfaced this run match prior runs in the window._",
            "",
        ]
    )


def test_delta_code_span_padding_golden():
    """A title that begins with a backtick is padded so the fence cannot swallow it."""
    items = [_item("A", "https://a.example/x", "`tick", ["seen:2026-12-15"])]
    out = emit_markdown(items, run_started=date(2026, 12, 15), context_name="c", since_days=7)
    assert "- **`` `tick ``** — `https://a.example/x` — first surfaced today" in out.splitlines()
    # Control: a plain title gets no padding.
    plain = emit_markdown(
        [_item("A", "https://a.example/x", "tick", ["seen:2026-12-15"])],
        run_started=date(2026, 12, 15),
        context_name="c",
        since_days=7,
    )
    assert "- **`tick`** — `https://a.example/x` — first surfaced today" in plain.splitlines()


def _run_source_delta(monkeypatch, tmp_path, capsys, items, *argv) -> tuple[int, str, FakeZotero]:
    import source_delta

    zotero = FakeZotero(tagged={"context:lit": items})
    _patch_script(monkeypatch, source_delta, tmp_path, zotero)
    monkeypatch.setattr(sys, "argv", ["source_delta.py", "lit", *argv])
    rc = source_delta.main()
    return rc, capsys.readouterr().out, zotero


def test_source_delta_cli_golden(monkeypatch, tmp_path, capsys):
    """The script queries one tag, drops items with nothing in the window, prints markdown."""
    stale = _item("OLD", "https://old.example/z", "Old", ["seen:2026-01-02"])
    rc, out, zotero = _run_source_delta(
        monkeypatch, tmp_path, capsys, [*_delta_items(), stale], "--run-started", "2026-12-15"
    )
    assert rc == 0
    assert zotero.calls == [("query_by_tag", "context:lit")]
    # print() adds one newline after the report's own trailing one.
    assert out == GOLDEN_DELTA + "\n"
    assert "https://old.example/z" not in out


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="source_delta: 'Prior runs in window' lists sightings older than --since",
)
def test_source_delta_header_counts_only_runs_inside_the_window(monkeypatch, tmp_path, capsys):
    """scripts/source_delta.py:54 keeps an item if ANY sighting is in the window, then
    emit_markdown (delta.py:112) lists EVERY prior sighting of it in the header."""
    item = _item("X", "https://x.example/a", "X", ["seen:2026-01-10", "seen:2026-12-15"])
    rc, out, _ = _run_source_delta(
        monkeypatch, tmp_path, capsys, [item], "--since", "90d", "--run-started", "2026-12-15"
    )
    assert rc == 0
    assert "`https://x.example/a`" in out  # control: the item seen today is reported
    # 2026-01-10 is 339 days before the run, far outside a 90-day window.
    with known_defect():
        assert "**Prior runs in window:** 0 (none)" in out, out


# -------------------------------------------------------------------------- prune


def test_prune_report_golden_applied_and_dry_run():
    applied = SimpleNamespace(
        examined=10,
        trashed=2,
        would_trash=0,
        skipped=1,
        errors=1,
        selected=[],
        trashed_urls=["https://a.example/x.png", "https://b.example/y.css"],
        skipped_urls=["https://c.example/z.js"],
        error_urls=["https://d.example/w.woff"],
    )
    assert format_prune_report(applied, dry_run=False) == [
        "  trashed: https://a.example/x.png",
        "  trashed: https://b.example/y.css",
        "  refused: https://c.example/z.js  (moved since it was selected)",
        "  error:   https://d.example/w.woff",
        "examined  : 10",
        "trashed   : 2",
        "refused   : 1",
        "errors    : 1",
        "",
        "These are in the Zotero trash, not deleted. Restore from any client.",
    ]

    dry = SimpleNamespace(
        examined=5,
        trashed=0,
        would_trash=2,
        skipped=0,
        errors=0,
        selected=["https://a.example/x.png", "https://b.example/y.css"],
        trashed_urls=[],
        skipped_urls=[],
        error_urls=[],
    )
    # "would trash" is 11 characters, wider than the 10-column label field.
    assert format_prune_report(dry, dry_run=True) == [
        "  would trash: https://a.example/x.png",
        "  would trash: https://b.example/y.css",
        "examined  : 5",
        "would trash: 2",
        "errors    : 0",
    ]


def test_prune_end_to_end_golden_against_fake_zotero():
    """Each URL lands under the outcome the client actually returned."""
    zotero = FakeZotero(
        [
            _item("K1", "https://cdn.site.org/logo.png", "", []),
            _item("K2", "https://arxiv.org/abs/1", "", []),
            _item("K3", "https://site.org/style.css", "", []),
            _item("K4", "https://fonts.googleapis.com/css2", "", []),
            _item("K5", "", "", []),
        ],
        trash={"K3": False, "K4": RuntimeError("HTTP 500")},
    )
    result = prune(zotero, sleep_s=0)
    assert format_prune_report(result, dry_run=False) == [
        "  trashed: https://cdn.site.org/logo.png",
        "  refused: https://site.org/style.css  (moved since it was selected)",
        "  error:   https://fonts.googleapis.com/css2",
        "examined  : 4",
        "trashed   : 1",
        "refused   : 1",
        "errors    : 1",
        "",
        "These are in the Zotero trash, not deleted. Restore from any client.",
    ]
    # Control: the source that is a document was never sent to the trash.
    trashed_keys = [c[1] for c in zotero.calls if c[0] == "trash"]
    assert trashed_keys == ["K1", "K3", "K4"]


# -------------------------------------------------------------------------- drain


def _queue(db: Path, url: str, *, attempts: int, first_failed: str) -> None:
    for _ in range(attempts):
        enqueue_retry(
            db,
            url_canonical=url,
            project="proj",
            context="general",
            seen_date="2026-12-01",
            error="HTTP 503",
            now=first_failed,
        )


def test_drain_report_golden_applied(tmp_path):
    db = tmp_path / "url_index.db"
    init_db(db)
    _queue(db, "https://ok.example/a", attempts=1, first_failed="2026-12-01T00:00:01+00:00")
    _queue(db, "https://bad.example/b", attempts=2, first_failed="2026-12-01T00:00:02+00:00")
    _queue(db, "https://dead.example/c", attempts=5, first_failed="2026-12-01T00:00:03+00:00")

    def replay(entry):
        failing = entry["url_canonical"] == "https://bad.example/b"
        if not failing:
            # A replay that succeeds indexes the item it wrote. drain() checks
            # the index, not just the absence of an error, before it calls a
            # URL recovered.
            insert_url(db, entry["url_canonical"], "OKAY2345", date(2026, 12, 1))
        return SimpleNamespace(
            errors=[SimpleNamespace(url=entry["url_canonical"])] if failing else [],
            urls_deferred=[],
        )

    result = drain(db, replay=replay)
    assert format_drain_report(result, dry_run=False) == [
        "  recovered: https://ok.example/a",
        "  still failing: https://bad.example/b",
        "  abandoned: https://dead.example/c  (after 5 attempts)",
        "examined      : 3",
        "recovered     : 1",
        "still failing : 1",
        "abandoned     : 1",
        "",
        "Abandoned entries are no longer queued. They failed 5 times; the last error for each is in the log.",
    ]
    # The sentence above is true here: only the still-failing entry remains.
    assert retry_queue_depth(db) == 1


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="drain dry run says abandoned entries 'are no longer queued' but removes nothing",
)
def test_drain_dry_run_does_not_claim_entries_were_removed(tmp_path):
    """drain.py:142-147 prints the post-removal sentence whenever `abandoned` is
    non-zero, and the dry run (drain.py:74-78) counts into `abandoned` without
    dequeuing. `drain_queue.py --dry-run` shows it to the operator."""
    db = tmp_path / "url_index.db"
    init_db(db)
    _queue(db, "https://ok.example/a", attempts=1, first_failed="2026-12-01T00:00:01+00:00")
    _queue(db, "https://dead.example/c", attempts=5, first_failed="2026-12-01T00:00:03+00:00")

    def unreachable(entry):
        raise AssertionError("a dry run must not replay")

    lines = format_drain_report(drain(db, replay=unreachable, dry_run=True), dry_run=True)
    assert retry_queue_depth(db) == 2  # control: the dry run removed nothing
    assert "  would abandon: https://dead.example/c" in lines
    body = "\n".join(lines)
    with known_defect():
        assert "no longer queued" not in body, body


def test_drain_queue_cli_dry_run_golden(monkeypatch, tmp_path, capsys):
    import drain_queue

    _patch_script(monkeypatch, drain_queue, tmp_path)
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    db = tmp_path / "url_index.db"

    # Empty queue first: one line, and it never builds a client.
    monkeypatch.setattr(sys, "argv", ["drain_queue.py", "--dry-run"])
    assert drain_queue.main() == 0
    assert capsys.readouterr().out == "the retry queue is empty\n"

    init_db(db)
    _queue(db, "https://ok.example/a", attempts=1, first_failed="2026-12-01T00:00:01+00:00")
    _queue(db, "https://ok.example/b", attempts=4, first_failed="2026-12-01T00:00:02+00:00")
    assert drain_queue.main() == 0
    assert capsys.readouterr().out == (
        "queued: 2\n  would retry: 2\nexamined      : 2\nwould retry   : 2\nabandoned     : 0\n"
    )


# ----------------------------------------------------------------------- snapshot


def _snapshot_result(**overrides) -> SnapshotResult:
    base = dict(
        examined=6,
        hashed=2,
        unreachable=3,
        internal_errors=1,
        stamp_refused=1,
        hashed_urls=["https://a.example/1", "https://a.example/2"],
        unreachable_urls=["https://b.example/3", "https://c.example/4", "https://c.example/5"],
        stamp_refused_urls=["https://a.example/6"],
        by_outcome={"ok": 3, "blocked": 1, "gone": 2},
        refused_by={"b.example": 1},
        gone_at={"c.example": 2},
    )
    base.update(overrides)
    return SnapshotResult(**base)


def test_snapshot_report_golden():
    lines = format_snapshot_report(_snapshot_result(), dry_run=False)
    # The "of those partial" line is pinned by its own (xfail) test below.
    assert [line for line in lines if "of those partial" not in line] == [
        "  hashed: https://a.example/1",
        "  hashed: https://a.example/2",
        "  unreachable: https://b.example/3",
        "  unreachable: https://c.example/4",
        "  unreachable: https://c.example/5",
        "  stamp refused: https://a.example/6  (item moved)",
        "examined      : 6",
        "hashed        : 2",
        "unreachable   : 3",
        "OUR BUGS      : 1  (nothing recorded)",
        "stamp refused : 1",
        "why they could not be read:",
        "  gone          : 2",
        "  blocked       : 1",
        "who refused us (401/403/429, after redirects):",
        "  b.example                       : 1",
        "where the dead links are (404/410, after redirects):",
        "  c.example                       : 2",
    ]
    # Control: a clean run prints none of the failure lines or tallies.
    clean = format_snapshot_report(
        SnapshotResult(
            examined=1, hashed=1, hashed_urls=["https://a.example/1"], by_outcome={"ok": 1}
        ),
        dry_run=False,
    )
    assert [line for line in clean if "of those partial" not in line] == [
        "  hashed: https://a.example/1",
        "examined      : 1",
        "hashed        : 1",
        "unreachable   : 0",
        "stamp refused : 0",
    ]
    assert format_snapshot_report(SnapshotResult(examined=4, would_hash=3), dry_run=True) == [
        "would hash    : 3",
        "examined      : 4",
    ]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="snapshot report prints the partial-hash count as a subset of 'unreachable'",
)
def test_snapshot_report_partial_count_sits_under_hashed():
    """snapshot.py:1473 indents "of those partial" under "unreachable", but
    snapshot.py:1166-1168 counts `partial` only for rows that WERE hashed. A run
    with one capped page and one dead link reads "unreachable: 1 / of those
    partial: 1", i.e. the dead link was partially hashed."""
    result = SnapshotResult(
        examined=2,
        hashed=1,
        unreachable=1,
        partial=1,
        hashed_urls=["https://big.example/a"],
        partial_urls=["https://big.example/a"],
        unreachable_urls=["https://dead.example/b"],
        by_outcome={"ok": 1, "gone": 1},
    )
    lines = format_snapshot_report(result, dry_run=False)
    assert "  partial: https://big.example/a  (hashed to the cap; the tail is not covered)" in lines
    hashed_at = lines.index("hashed        : 1")
    with known_defect():
        assert lines[hashed_at + 1] == "  of those partial: 1", lines


def test_verify_report_golden():
    result = VerifyResult(
        examined=12,
        unchanged=1,
        changed=3,
        unreachable=1,
        partial_match=1,
        partial_match_urls=["https://p.example/1"],
        incomparable=1,
        incomparable_urls=["https://i.example/1"],
        changed_urls=["https://c.example/none", "https://c.example/one", "https://c.example/half"],
        changed_similarity={"https://c.example/one": 1.0, "https://c.example/half": 0.5},
        unreachable_urls=["https://u.example/1"],
        by_outcome={"blocked": 1},
        unstable=1,
        unstable_urls=["https://s.example/1"],
        stable_baseline=1,
        stable_rebaselined=2,
        stable_unchanged=1,
        stable_changed=1,
        stable_changed_urls=["https://d.example/1"],
        unverified_remaining=7,
    )
    assert format_verify_report(result) == [
        "  CHANGED: https://c.example/none  (no sketch of the hashed bytes; size unknown)",
        "  CHANGED: https://c.example/one  (no difference the sketch can resolve; a small edit hides here)",
        "  CHANGED: https://c.example/half  (0.500 of the sampled chunks shared)",
        "  prefix agreed: https://p.example/1  (only the first bytes are covered; this is not 'unchanged')",
        "  incomparable: https://i.example/1  (stored whole, re-read short; nothing compared)",
        "  DOCUMENT CHANGED: https://d.example/1  (its per-request bytes aside)",
        "  unstable: https://s.example/1  (differs from itself; says nothing about drift)",
        "  unreachable: https://u.example/1",
        "examined      : 12",
        "unchanged     : 1",
        "prefix agreed : 1  (tail never compared)",
        "incomparable  : 1  (spans differ; nothing compared)",
        "CHANGED       : 3",
        "unreachable   : 1",
        "unstable      : 1  (no usable alignment; nothing concluded)",
        "stable baseline  : 1  (first look; recorded)",
        "re-baselined     : 2  (stored digest predates the current method; NOT a change in the source)",
        "stable unchanged : 1  (document agreed)",
        "DOCUMENT CHANGED : 1",
        "never verified: 7  (rows remaining)",
        "why they could not be re-read:",
        "  blocked       : 1",
        "",
        "A changed page still carries its ORIGINAL hash: that is the record of what was consulted,"
        " and it is not overwritten with what the page says today.",
    ]
    # Control: an all-quiet pass omits the optional lines entirely.
    assert format_verify_report(VerifyResult(examined=1, unchanged=1)) == [
        "examined      : 1",
        "unchanged     : 1",
        "prefix agreed : 0  (tail never compared)",
        "incomparable  : 0  (spans differ; nothing compared)",
        "CHANGED       : 0",
        "unreachable   : 0",
        "unstable      : 0  (no usable alignment; nothing concluded)",
        "stable baseline  : 0  (first look; recorded)",
        "stable unchanged : 0  (document agreed)",
        "DOCUMENT CHANGED : 0",
        "never verified: 0  (rows remaining)",
    ]


# ------------------------------------------------------------------------- health

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _log(**record) -> str:
    return json.dumps(record) + "\n"


def _seed_ledger(ledger: Path, *rows: tuple[str, str, str]) -> None:
    for incident_id, kind, ts in rows:
        open_incident(
            ledger,
            incident_id=incident_id,
            url=f"https://x.example/{incident_id}",
            root="/old/root",
            pinned_root="/new/root",
            kind=kind,
            ts=ts,
        )


def test_health_warnings_golden(tmp_path):
    ledger = tmp_path / "health.db"
    _seed_ledger(
        ledger,
        ("inc-a", "stale", "2026-12-01T10:00:00+00:00"),
        ("inc-b", "unverified", "2026-12-02T10:00:00+00:00"),
    )
    lines = [
        _log(ts="2026-12-15T11:00:00+00:00", event="stale-root-refused"),
        # Written by the 0.66 CLI in its own colon-less offset form.
        _log(
            ts="2026-12-15T06:30:00-0400", refused="prose for a human", refused_kind="forward-loop"
        ),
        _log(ts="2026-12-15T09:00:00+00:00", refused="no class recorded"),
        # Outside the 24 h window: not counted.
        _log(ts="2026-12-13T09:00:00+00:00", event="configuration-error"),
        _log(
            ts="2026-12-15T08:00:00+00:00",
            urls_seen=2,
            errors=[{"url": "https://e.example/old", "code": "http-503", "message": "older"}],
        ),
        _log(
            ts="2026-12-15T10:00:00+00:00",
            urls_seen=1,
            errors=[{"url": "https://e.example/new", "code": "http-500", "message": "boom"}],
        ),
        _log(ts="2027-01-01T00:00:00+00:00", event="hook-terminated"),
        # Torn final append (no newline): ordinary, not a fault.
        '{"ts": "2026-12-15T11:59',
    ]
    assert evaluate(
        lines, pinned_root=None, now=NOW, window=timedelta(hours=24), ledger_path=ledger
    ) == [
        "2 open integrity incident(s) [stale, unverified]: inc-a, inc-b — see --list-incidents,"
        " then --ack <id> once the rows are checked",
        "1 record(s) are dated in the future — a clock is wrong, and they would otherwise be"
        " treated as recent faults indefinitely",
        "3 refusal(s) recorded in the last 24 hours (forward-loop, stale-root-refused, unlabelled;"
        " newest 2026-12-15T11:00:00+00:00) — capture declined to write rather than writing",
        "2 capture error(s) in the last 24 hours: http-500 (boom) for https://e.example/new",
    ]
    # Control: a quiet log and an empty ledger say nothing at all.
    quiet = [_log(ts="2026-12-15T11:00:00+00:00", urls_seen=1, urls_new=1, errors=[])]
    assert evaluate(quiet, pinned_root=None, now=NOW, window=timedelta(hours=24)) == []


def test_health_unreadable_log_golden():
    window = timedelta(hours=1)
    junk_only = ["not json\n", "also not json\n"]
    assert evaluate(junk_only, pinned_root=None, now=NOW, window=window) == [
        "the capture log has 2 line(s) but no readable records — it cannot be assessed, which"
        " is not the same as healthy"
    ]
    finished_junk = [_log(ts="2026-12-15T11:00:00+00:00", urls_seen=1), "garbage\n"]
    assert evaluate(finished_junk, pinned_root=None, now=NOW, window=window) == [
        "the last 1 line(s) of the capture log are unreadable — the writer may have stopped"
        " recording structured events"
    ]
    # Control: the same junk without its newline is a torn append and is not reported.
    torn = [_log(ts="2026-12-15T11:00:00+00:00", urls_seen=1), "garbage"]
    assert evaluate(torn, pinned_root=None, now=NOW, window=window) == []
    # A one-hour window is "hour", singular.
    refusal = [_log(ts="2026-12-15T11:30:00+00:00", event="detach-failed")]
    assert evaluate(refusal, pinned_root=None, now=NOW, window=window) == [
        "1 refusal(s) recorded in the last hour (detach-failed; newest 2026-12-15T11:30:00+00:00)"
        " — capture declined to write rather than writing"
    ]


def test_health_sub_hour_window_is_named_truthfully():
    """health.py:380-382 floors the window to whole hours. The README documents
    ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS and health_cli._window (health_cli.py:63)
    accepts 0.5, so the SessionStart banner reads "in the last 0 hours"."""
    refusal = [_log(ts="2026-12-15T11:50:00+00:00", event="hook-terminated")]
    warnings = evaluate(refusal, pinned_root=None, now=NOW, window=timedelta(minutes=30))
    assert len(warnings) == 1 and warnings[0].startswith("1 refusal(s) recorded in the last ")
    assert "last 0 hours" not in warnings[0], warnings[0]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="health: the incident-kind summary omits kinds past the first five incidents",
)
def test_health_ledger_kinds_cover_every_open_incident(tmp_path):
    """health.py:340-350 states the TOTAL count, then a [kinds] list computed
    from only the five incidents it shows. Five old stale rows and one newer
    unverified row read as "6 open integrity incident(s) [stale]"."""
    ledger = tmp_path / "health.db"
    _seed_ledger(
        ledger,
        *[(f"inc-{i}", "stale", f"2026-12-0{i}T10:00:00+00:00") for i in range(1, 6)],
        ("inc-6", "unverified", "2026-12-09T10:00:00+00:00"),
    )
    (warning,) = evaluate(
        [], pinned_root=None, now=NOW, window=timedelta(hours=24), ledger_path=ledger
    )
    assert warning.startswith("6 open integrity incident(s) [")
    assert "inc-1, inc-2, inc-3, inc-4, inc-5 (+1 more)" in warning
    with known_defect():
        assert "unverified" in warning, warning


# --------------------------------------------------------------------- health CLI


def _health(monkeypatch, capsys, state: Path, *argv: str) -> tuple[int, str, str]:
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(state))
    monkeypatch.setattr(health_cli, "_installed", lambda: (None, None))
    rc = health_cli.main(list(argv))
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_health_cli_incident_table_and_ack_golden(monkeypatch, capsys, tmp_path):
    assert _health(monkeypatch, capsys, tmp_path, "--list-incidents") == (
        0,
        "zotero-provenance: no open integrity incidents\n",
        "",
    )
    _seed_ledger(
        tmp_path / "health.db",
        ("inc-a", "stale", "2026-12-01T10:00:00+00:00"),
        ("inc-b", "unverified", "2026-12-02T10:00:00+00:00"),
    )
    # The kind column is ten wide: "stale" is padded, "unverified" fills it.
    assert _health(monkeypatch, capsys, tmp_path, "--list-incidents") == (
        0,
        "inc-a  2026-12-01T10:00:00+00:00  stale      /old/root  https://x.example/inc-a\n"
        "inc-b  2026-12-02T10:00:00+00:00  unverified /old/root  https://x.example/inc-b\n",
        "",
    )
    assert _health(monkeypatch, capsys, tmp_path, "--list-incidents", "--limit", "1") == (
        0,
        "inc-a  2026-12-01T10:00:00+00:00  stale      /old/root  https://x.example/inc-a\n"
        "... 1 more (use --limit to show them)\n",
        "",
    )
    # A typo beside a real id: the real one resolves, the typo is named, exit 1.
    assert _health(monkeypatch, capsys, tmp_path, "--ack", "inc-a", "inc-typo") == (
        1,
        "zotero-provenance: resolved inc-a\n",
        "zotero-provenance: no open incident with id inc-typo\n",
    )
    assert _health(monkeypatch, capsys, tmp_path, "--ack-all") == (
        0,
        "zotero-provenance: resolved 1 incident(s)\n",
        "",
    )
    assert _health(monkeypatch, capsys, tmp_path) == (0, "", "")


def _journal(state: Path, *events: dict) -> Path:
    path = state / "url_index.db.operations.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        for event in events:
            fh.write(json.dumps(event) + "\n")
    return path


def test_health_cli_session_banner_golden(monkeypatch, capsys, tmp_path):
    _seed_ledger(tmp_path / "health.db", ("inc-a", "stale", "2026-12-01T10:00:00+00:00"))
    db = tmp_path / "url_index.db"
    init_db(db)
    _queue(db, "https://q.example/a", attempts=1, first_failed="2026-12-01T00:00:01+00:00")
    _journal(
        tmp_path,
        {"op_id": "op1", "command": "prune", "event": "start", "ts": "2026-12-14T09:00:00+0000"},
        {"op_id": "op1", "command": "prune", "event": "step", "seq": 1, "target": "KEY1"},
        {"op_id": "op1", "command": "prune", "event": "step", "seq": 2, "target": "KEY2"},
        # A run that ended is not reported.
        {"op_id": "op2", "command": "repair", "event": "start", "ts": "2026-12-14T10:00:00+0000"},
        {"op_id": "op2", "command": "repair", "event": "end", "ts": "2026-12-14T10:01:00+0000"},
    )
    rc, out, err = _health(monkeypatch, capsys, tmp_path)
    assert (rc, err) == (0, "")
    assert out == (
        "zotero-provenance: capture faults were recorded\n"
        "  - 1 open integrity incident(s) [stale]: inc-a — see --list-incidents, then --ack <id>"
        " once the rows are checked\n"
        "  - 1 capture(s) failed and are queued for retry — run"
        " `python3 scripts/drain_queue.py --dry-run` to see them\n"
        "  - a `prune` run started 2026-12-14T09:00:00+0000 never finished (2 step(s); last"
        f" touched KEY2) — see {tmp_path / 'url_index.db.operations.jsonl'}\n"
    )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="health CLI prints 'last touched None' for a run killed before its first step",
)
def test_health_cli_unfinished_run_with_no_steps_names_no_none(monkeypatch, capsys, tmp_path):
    """health_cli.py:258-263 formats `op['last_target']`, which
    opjournal.unfinished_operations (opjournal.py:158) sets to None when a run
    has no steps -- e.g. a prune killed during its collection walk, which runs
    before any step is journalled."""
    _journal(
        tmp_path,
        {"op_id": "op1", "command": "prune", "event": "start", "ts": "2026-12-14T09:00:00+0000"},
    )
    rc, out, _ = _health(monkeypatch, capsys, tmp_path)
    assert rc == 0
    assert "  - a `prune` run started 2026-12-14T09:00:00+0000 never finished (0 step(s)" in out
    with known_defect():
        assert "None" not in out, out


def test_health_cli_real_process_golden(tmp_path):
    """The installed entry script, run as the SessionStart hook runs it."""
    state = tmp_path / "state"
    state.mkdir()
    _seed_ledger(state / "health.db", ("inc-a", "stale", "2026-12-01T10:00:00+00:00"))
    script = PLUGIN_ROOT / "scripts" / "zotero_capture_health.py"

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(script), *args],
            env=clean_env(state),
            capture_output=True,
            text=True,
            timeout=60,
        )

    listed = run("--list-incidents")
    assert (listed.returncode, listed.stderr) == (0, "")
    assert (
        listed.stdout
        == "inc-a  2026-12-01T10:00:00+00:00  stale      /old/root  https://x.example/inc-a\n"
    )
    acked = run("--ack", "inc-a")
    assert (acked.returncode, acked.stdout) == (0, "zotero-provenance: resolved inc-a\n")
    # Control: once acknowledged the banner is silent.
    quiet = run()
    assert (quiet.returncode, quiet.stdout, quiet.stderr) == (0, "", "")


# ------------------------------------------------------------------------- claims


def _claims_db(tmp_path: Path) -> Path:
    db = tmp_path / "url_index.db"
    init_db(db)
    for claim, now in (
        ("Rates rose 50% in 2020 https://a.example/r", "2026-12-01T09:00:00+00:00"),
        ("Rates rose 500 points in 2020 https://a.example/r", "2026-12-02T09:00:00+00:00"),
        ("Rates rose 50% in 2020 https://a.example/r", "2026-12-03T09:00:00+00:00"),
    ):
        record_claim(
            db,
            url_canonical="https://a.example/r",
            claim=claim,
            project="proj",
            context="general",
            origin="assistant",
            now=now,
        )
    return db


def test_claims_format_and_cli_golden(monkeypatch, tmp_path, capsys):
    import show_claims

    db = _claims_db(tmp_path)
    _patch_script(monkeypatch, show_claims, tmp_path)

    monkeypatch.setattr(sys, "argv", ["show_claims.py"])
    assert show_claims.main() == 0
    assert capsys.readouterr().out == "claim links  : 2\nURLs covered : 1\n"

    monkeypatch.setattr(sys, "argv", ["show_claims.py", "--url", "https://a.example/r"])
    assert show_claims.main() == 0
    # Newest last_seen first; the repeated sentence is one link seen twice.
    assert capsys.readouterr().out == (
        "  2026-12-03 (x2)  [proj] Rates rose 50% in 2020 https://a.example/r\n"
        "  2026-12-02  [proj] Rates rose 500 points in 2020 https://a.example/r\n"
    )

    monkeypatch.setattr(sys, "argv", ["show_claims.py", "--url", "https://none.example/"])
    assert show_claims.main() == 0
    assert capsys.readouterr().out == (
        "no claims recorded for https://none.example/\n"
        "(the URL may be captured but only ever cited without context)\n"
    )

    assert format_claims(search_claims(db, "points")) == [
        "https://a.example/r",
        "  2026-12-02  [proj] Rates rose 500 points in 2020 https://a.example/r",
    ]


def test_claims_cli_empty_index_golden(monkeypatch, tmp_path, capsys):
    import show_claims

    init_db(tmp_path / "url_index.db")
    _patch_script(monkeypatch, show_claims, tmp_path)
    monkeypatch.setattr(sys, "argv", ["show_claims.py"])
    assert show_claims.main() == 0
    assert capsys.readouterr().out == (
        "claim links  : 0\n"
        "URLs covered : 0\n"
        "\n"
        "Nothing recorded yet. Claims are captured going forward only:\n"
        "there is no way to recover the sentence around a URL that was\n"
        "cited before this was built -- the conversation is not kept.\n"
    )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="show_claims --search treats % and _ as SQL LIKE wildcards, not text",
)
def test_claims_search_is_a_substring_match(monkeypatch, tmp_path, capsys):
    """claims.py:138-146 passes the term into LIKE unescaped, so "50%" matches
    "500 points" too and the CLI reports "2 claim(s) matching '50%'". The
    --search help (show_claims.py:42) promises a substring."""
    import show_claims

    _claims_db(tmp_path)
    _patch_script(monkeypatch, show_claims, tmp_path)

    monkeypatch.setattr(sys, "argv", ["show_claims.py", "--search", "rose"])
    assert show_claims.main() == 0
    assert capsys.readouterr().out.endswith("\n2 claim(s) matching 'rose'\n")  # control

    monkeypatch.setattr(sys, "argv", ["show_claims.py", "--search", "50%"])
    assert show_claims.main() == 0
    with known_defect():
        assert capsys.readouterr().out == (
            "https://a.example/r\n"
            "  2026-12-03 (x2)  [proj] Rates rose 50% in 2020 https://a.example/r\n"
            "\n"
            "1 claim(s) matching '50%'\n"
        )


# -------------------------------------------------------------- retire and repair


def _index(tmp_path: Path, rows: list[tuple[str, str]]) -> Path:
    db = tmp_path / "url_index.db"
    init_db(db)
    for url, key in rows:
        insert_url(db, url, key, date(2026, 12, 1))
    return db


def test_retire_rows_dry_run_golden(monkeypatch, tmp_path, capsys):
    import retire_rows

    db = _index(
        tmp_path,
        [
            ("https://{host}/x", "KEY1"),
            ("https://foo.test/a", ""),
            ("https://bar.test/b", "KEY3"),
            ("https://fonts.googleapis.com/css2", "KEY4"),
            ("https://arxiv.org/abs/1", "KEY5"),
        ],
    )
    _patch_script(monkeypatch, retire_rows, tmp_path)
    assert retire_rows.main(["--db-path", str(db)]) == 0
    assert capsys.readouterr().out == (
        "(1 more are policy exclusions; pass --policy to include them)\n"
        "index rows: 5\n"
        "to retire:  3  (2 left alone)\n"
        "     2  a name the standards reserve (RFC 2606/6761)\n"
        "     1  template placeholder, not an address\n"
        "\n"
        "-- a name the standards reserve (RFC 2606/6761)\n"
        "  (no item)    https://foo.test/a\n"
        "  KEY3         https://bar.test/b\n"
        "\n"
        "-- template placeholder, not an address\n"
        "  KEY1         https://{host}/x\n"
        "\n"
        "Dry run. Nothing was changed. Re-run with --apply to carry this out.\n"
        "Applied runs journal every removed row to url_index.db.retired.jsonl first: Zotero's"
        " trash restores the item, not the sighting history.\n"
    )
    # Control: --policy takes the infrastructure row too, and drops the hint.
    assert retire_rows.main(["--db-path", str(db), "--policy"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(
        "index rows: 5\n"
        "to retire:  4  (1 left alone)\n"
        "     2  a name the standards reserve (RFC 2606/6761)\n"
        "     1  template placeholder, not an address\n"
        "     1  infrastructure (font CDN, DNS-over-HTTPS)\n"
    ), out
    # --limit 0 is a cap of zero, not "no cap".
    assert retire_rows.main(["--db-path", str(db), "--policy", "--limit", "0"]) == 0
    assert capsys.readouterr().out.startswith("index rows: 5\nto retire:  0  (5 left alone)\n")


def test_repair_urls_dry_run_golden(monkeypatch, tmp_path, capsys):
    import repair_urls

    db = _index(
        tmp_path,
        [
            ("https://h.example/abs/2602.06718)**", "K1"),
            ("https://h.example/p)", "K2"),
            ("https://h.example/p", "K3"),
            ("https://*.example.com/*", "K4"),
            ("https://h.example/q)", ""),
            ("https://ok.example/a", "K5"),
        ],
    )
    _patch_script(monkeypatch, repair_urls, tmp_path)
    assert repair_urls.main(["--db-path", str(db)]) == 0
    out = capsys.readouterr().out.splitlines()
    # Steps follow the rows in insertion (rowid) order, each correction on the
    # line under the URL it corrects.
    assert out == [
        "index rows: 6",
        "  rewrite  1",
        "  merge    1",
        "  skip     2",
        "  REWRITE https://h.example/abs/2602.06718)**",
        "          -> https://h.example/abs/2602.06718",
        "  MERGE   https://h.example/p)",
        "          -> https://h.example/p",
        "  SKIP    https://*.example.com/*  (not a URL (regex or wildcard))",
        "  SKIP    https://h.example/q)  (claim never completed)",
        "",
        "Dry run. Nothing was changed. Re-run with --apply to carry this out.",
    ]


# ---------------------------------------------------------------------- verify index


def test_verify_index_report_golden(monkeypatch, tmp_path, capsys):
    import verify_index

    db = _index(
        tmp_path,
        [
            ("https://a.example/1", "KA"),
            ("https://b.example/2", "KB"),
            ("https://gone.example/3", "KG"),
            ("https://nokey.example/4", ""),
        ],
    )

    def item(key: str, url: str) -> dict:
        return {
            "key": key,
            "data": {"key": key, "url": url, "title": "t", "dateAdded": "2026-11-30T08:00:00Z"},
        }

    zotero = FakeZotero(
        [
            item("KA", "https://a.example/1"),
            item("KB", "https://b.example/2-drifted"),
            item("KD", "https://a.example/1"),
            item("KS", "https://stranded.example/9"),
        ]
    )
    _patch_script(monkeypatch, verify_index, tmp_path, zotero)
    assert verify_index.main(["--db-path", str(db), "--strict"]) == 1
    assert zotero.calls == [("iter", 100)]
    assert capsys.readouterr().out == (
        "index rows: 4    collection items: 4\n"
        "\n"
        "    1  index row and item hold DIFFERENT urls\n"
        "       (the two copies of one identity have drifted apart)\n"
        "       KB  index: https://b.example/2\n"
        "                 item : https://b.example/2-drifted\n"
        "\n"
        "    1  items nothing indexes, whose url IS indexed elsewhere\n"
        "       (already duplicated: a second item exists for a captured url)\n"
        "       KD  added 2026-11-30  https://a.example/1\n"
        "\n"
        "    1  items nothing indexes\n"
        "       (invisible to every index-driven tool; citing the url again creates a duplicate)\n"
        "       KS  added 2026-11-30  https://stranded.example/9\n"
        "\n"
        "    0  items held by an unresolved claim\n"
        "       (NOT a fault: _resolve_claim completes these on the next citation)\n"
        "\n"
        "    1  index rows whose item is trashed or deleted\n"
        "       (the index claims a source the library no longer shows)\n"
        "       KG          https://gone.example/3\n"
        "\n"
        "    1  index rows with no zotero key\n"
        "       (in flight if seconds old; older than that, the POST was cut off)\n"
        "       (none)      https://nokey.example/4  claimed before 0.10.0; no timestamp\n"
        "\n"
        "disagreements: 4\n"
    )
    # Control: without --strict the same disagreement exits 0.
    assert verify_index.main(["--db-path", str(db)]) == 0


def test_claim_age_note_golden():
    import verify_index

    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)

    def note(delta: timedelta) -> str:
        return verify_index.claim_age_note({"claimed_at": (now - delta).isoformat()}, now=now)

    assert note(timedelta(seconds=12)) == "claimed 12s ago; in flight"
    assert note(timedelta(minutes=5)) == "claimed 5m ago; cut off -- drain_queue settles it"
    assert (
        note(timedelta(hours=3, minutes=59)) == "claimed 3h ago; cut off -- drain_queue settles it"
    )
    assert note(timedelta(days=6, hours=1)) == "claimed 6d ago; cut off -- drain_queue settles it"
    assert (
        verify_index.claim_age_note({"claimed_at": ""}, now=now)
        == "claimed before 0.10.0; no timestamp"
    )


# --------------------------------------------------------------- capture CLI output


def test_capture_log_line_golden(monkeypatch, tmp_path):
    """One JSON line per capture, with the fields the health check reads."""
    from zotero_capture import cli
    from zotero_capture.capture import CaptureFailure, CaptureResult

    monkeypatch.delenv("CLAUDE_CODE_BRIDGE_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    # Only _emit_log's own clock is replaced, not the process-wide time module.
    monkeypatch.setattr(
        cli, "time", SimpleNamespace(strftime=lambda fmt, *a: "2026-12-15T12:00:00+0000")
    )
    result = CaptureResult(urls_seen=3, urls_new=1, urls_recurring=1, urls_excluded=1)
    result.errors.append(CaptureFailure(url="https://e.example/x", code="http-500", message="boom"))
    log = tmp_path / "logs" / "capture.log"
    cli._emit_log(
        log,
        project="proj",
        context="general",
        result=result,
        latency_ms=42,
        identity={"library_id": "1", "collection_key": "COLL0001"},
        pinned_root=None,
        incident_id="abc123",
        session="sess-1",
    )
    (line,) = log.read_text().splitlines()
    record = json.loads(line)
    assert list(record) == [
        "ts", "version", "root", "project", "context", "surface", "urls_seen", "urls_new",
        "urls_recurring", "urls_excluded", "claims_recorded", "incident_id", "session",
        "pin_observation", "latency_ms", "library", "collection", "errors",
    ]  # fmt: skip
    assert {k: v for k, v in record.items() if k not in ("version", "root")} == {
        "ts": "2026-12-15T12:00:00+0000",
        "project": "proj",
        "context": "general",
        "surface": "remote",
        "urls_seen": 3,
        "urls_new": 1,
        "urls_recurring": 1,
        "urls_excluded": 1,
        "claims_recorded": 0,
        "incident_id": "abc123",
        "session": "sess-1",
        "pin_observation": "unknown",
        "latency_ms": 42,
        "library": "1",
        "collection": "COLL0001",
        "errors": [{"url": "https://e.example/x", "code": "http-500", "message": "boom"}],
    }
    assert record["version"] == cli.__version__
    assert record["root"] == str(PLUGIN_ROOT)
    # Control: the health check reads this very line back as one capture error.
    assert evaluate(
        [line + "\n"],
        pinned_root=None,
        now=datetime(2026, 12, 15, 12, 30, tzinfo=timezone.utc),
        window=timedelta(hours=24),
    ) == ["1 capture error(s) in the last 24 hours: http-500 (boom) for https://e.example/x"]


def test_triage_messages_golden(tmp_path, capsys):
    from zotero_capture import cli

    db = _index(tmp_path, [("https://arxiv.org/abs/2401.00001", "KEY1")])
    zotero = FakeZotero()
    assert cli.run_triage(url="https://arxiv.org/abs/2401.99999", db_path=db, zotero=zotero) == 2
    assert (
        capsys.readouterr().err
        == "URL not found in capture cache: https://arxiv.org/abs/2401.99999\n"
    )
    assert zotero.calls == []
    # Control: a captured URL is tagged and nothing is printed.
    assert cli.run_triage(url="https://arxiv.org/abs/2401.00001", db_path=db, zotero=zotero) == 0
    assert zotero.calls == [("add_tags", "KEY1", ("triaged",))]
    assert capsys.readouterr() == ("", "")


def test_config_error_message_golden():
    from zotero_capture.config import ConfigError, load_config

    with pytest.raises(ConfigError) as caught:
        load_config({"ZOTERO_API_KEY": "k"})
    assert str(caught.value) == (
        "missing required environment variable(s): ZOTERO_LIBRARY_ID,"
        " ZOTERO_WEBSOURCES_COLLECTION_KEY\n"
        "Set them in your shell or in ~/.config/zotero-provenance/secrets.env"
        " (run `/zotero-setup` to create it)."
    )
    with pytest.raises(ConfigError) as bad_type:
        load_config(
            {
                "ZOTERO_API_KEY": "k",
                "ZOTERO_LIBRARY_ID": "1",
                "ZOTERO_WEBSOURCES_COLLECTION_KEY": "C",
                "ZOTERO_LIBRARY_TYPE": "team",
            }
        )
    assert str(bad_type.value) == "ZOTERO_LIBRARY_TYPE must be 'user' or 'group', got 'team'"
    # Control: a complete environment loads.
    ok = load_config(
        {"ZOTERO_API_KEY": "k", "ZOTERO_LIBRARY_ID": "1", "ZOTERO_WEBSOURCES_COLLECTION_KEY": "C"}
    )
    assert (ok.library_type, ok.collection_key) == ("user", "C")

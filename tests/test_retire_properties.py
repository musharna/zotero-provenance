"""The retire module's invariants, held over a combinatorial table of inputs.

hypothesis is not a dev dependency here, so the generator is a cross product of
hand-picked parts: schemes x hosts x paths. Each part is chosen for a boundary
the classifier has to get right (the empty host, a bracketed IPv6 literal cut
short, a reserved TLD, a name that resolves only in context, unicode, a control
byte, a template brace, a host past the DNS length limit), and the product puts
each one in front of each path shape.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from zotero_capture.opjournal import read_events
from zotero_capture.repair import repaired_url
from zotero_capture.retire import (
    HARD,
    POLICY,
    RESOLVES_IN_CONTEXT,
    RetireStep,
    apply_retire,
    classify,
    journal_path,
    plan_retire,
    retire_reason,
)
from zotero_capture.sqlite_cache import init_db

SCHEMES = ["https://", "http://", "HTTPS://", "", "ftp://"]
HOSTS = [
    "",
    "github.com",
    "de.wikipedia.org",
    "münchen.de",
    "xn--mnchen-3ya.de",
    "cited.example",
    "a.test",
    "localhost",
    "printer.local",
    "abc.onion",
    "svc.internal",
    "1.0.0.127.in-addr.arpa",
    "wiki",
    "127.0.0.1",
    "10.0.0.1",
    "8.8.8.8",
    "[::1]",
    "[::1",
    "[2001:db8::1]",
    "fonts.googleapis.com",
    "cloudflare-dns.com",
    "box.tail1234.ts.net",
    "user:pw@github.com:8080",
    "github.com:99999",
    "*.example.com",
    r"data\.gramene\.org",
    "{host}",
    "a\x1b[0m.com",
    "…",
    "a" * 70 + ".com",
    ("a." * 140) + "com",
]
PATHS = [
    "",
    "/",
    "/paper.pdf",
    "/static/app.js",
    "/download/{ID}.pdb",
    "/x\x1b[0m",
    "/a*b.txt",
    "/" + "p" * 5000,
    "/wiki/Aestivation_(botany)",
    "?q=1#frag",
]
URLS = ["".join(parts) for parts in itertools.product(SCHEMES, HOSTS, PATHS)]


def test_the_table_is_the_size_it_claims() -> None:
    """A table that silently shrank would hold every invariant below vacuously."""
    assert len(URLS) == len(SCHEMES) * len(HOSTS) * len(PATHS) > 1500


def test_classify_is_total_and_its_two_halves_agree() -> None:
    """Never raises; a tier exactly when there is a reason; only the two tiers.

    `retire_reason` is the tier-agnostic view and must say the same thing.
    """
    seen: set[str] = set()
    for url in URLS:
        tier, reason = classify(url)
        assert tier in ("", HARD, POLICY), (url, tier)
        assert (tier == "") == (reason == ""), (url, tier, reason)
        assert retire_reason(url) == reason, url
        seen.add(tier)
    # Positive control: the table reaches all three outcomes, so the agreement
    # above is not true merely because every row came back the same.
    assert seen == {"", HARD, POLICY}


def test_a_row_repair_can_recover_is_never_retired() -> None:
    """Repair goes first: judging a recoverable row alone would trash a citation."""
    recoverable = [u for u in URLS if repaired_url(u)]
    assert recoverable, "the table holds no repairable row, so this checks nothing"
    for url in recoverable:
        assert classify(url) == ("", ""), url
    # Positive control: the same addresses without their damage stay unjudged
    # for the right reason -- and the damage alone, with no address in front of
    # it, is retired.
    assert classify("https://\x1b[0m")[0] == HARD


@pytest.mark.parametrize("name", sorted(RESOLVES_IN_CONTEXT))
@pytest.mark.parametrize("prefix", ["", "a.", "deep.sub."])
def test_a_name_that_resolves_in_context_is_never_hard(name: str, prefix: str) -> None:
    """HARD is proof the text is no address. These ARE addresses, somewhere.

    Over the paths that carry no proof of their own: a template brace is proof
    whatever the host, and is held HARD below as the positive control.
    """
    for scheme, path in itertools.product(("https://", "http://"), PATHS):
        if "{" in path:
            continue
        url = f"{scheme}{prefix}{name}{path}"
        assert classify(url)[0] != HARD, url
    # Positive controls: a reserved name that resolves nowhere is still HARD,
    # and so is a template on one of these hosts.
    assert classify(f"https://{prefix}cited.example/")[0] == HARD
    assert classify(f"https://{prefix}{name}/download/{{ID}}.pdb")[0] == HARD


def test_host_case_does_not_change_the_verdict() -> None:
    """DNS names are case-insensitive, so the tier cannot depend on case."""
    for host in HOSTS:
        if not host or any(c in host for c in "{\x1b\\"):
            continue
        lower = classify(f"https://{host}/paper")
        upper = classify(f"https://{host.upper()}/paper")
        assert lower == upper, host


# --- plan_retire --------------------------------------------------------------


def _rows() -> list[dict]:
    rows = []
    for i, url in enumerate(URLS):
        # Cycle through the three key states a stored row can be in.
        state = i % 3
        rows.append(
            {
                "url_canonical": url,
                "zotero_key": "" if state else f"K{i}",
                "pending_key": "P" if state == 2 else "",
                "claimed_at": "",
            }
        )
    return rows


def test_the_plan_is_exactly_classify_applied_to_eligible_rows() -> None:
    rows = _rows()
    snapshot = json.dumps(rows)
    for include_policy in (False, True):
        steps = plan_retire(rows, include_policy=include_policy)
        expected = []
        for row in rows:
            if not row["zotero_key"] and row["pending_key"]:
                continue
            tier, reason = classify(row["url_canonical"])
            if reason and (tier == HARD or include_policy):
                expected.append(RetireStep(row["url_canonical"], row["zotero_key"], reason, tier))
        # Same steps, same order: the dry run prints in plan order.
        assert steps == expected
    assert json.dumps(rows) == snapshot, "planning mutated its input"


def test_the_default_plan_is_the_hard_subset_of_the_policy_plan() -> None:
    rows = _rows()
    default = plan_retire(rows)
    wide = plan_retire(rows, include_policy=True)
    assert all(s.tier == HARD for s in default)
    assert default == [s for s in wide if s.tier == HARD]
    # Positive control: --policy really does add rows, or the subset is vacuous.
    assert len(wide) > len(default) > 0


def test_a_claim_in_flight_is_never_planned_whatever_its_url() -> None:
    rows = [r for r in _rows() if not r["zotero_key"] and r["pending_key"]]
    assert rows
    assert plan_retire(rows, include_policy=True) == []
    # Positive control: the same URLs without the claim are planned.
    unclaimed = [{**r, "pending_key": ""} for r in rows]
    assert plan_retire(unclaimed, include_policy=True)


def test_an_empty_index_plans_nothing() -> None:
    assert plan_retire([]) == [] and plan_retire([], include_policy=True) == []


# --- apply_retire: one bad step is that step's failure, not the run's ----------


def _connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


class _Zotero:
    """Answers per key: True (trashed), False (refused), or an exception."""

    def __init__(self, answers: dict[str, object]) -> None:
        self.answers = answers
        self.asked: list[tuple[str, str | None]] = []

    def trash_item(self, key: str, *, expect_url: str | None = None) -> bool:
        self.asked.append((key, expect_url))
        answer = self.answers.get(key, True)
        if isinstance(answer, BaseException):
            raise answer
        return bool(answer)


TEMPLATES = [f"https://files.rcsb.org/download/{{ID{i}}}.pdb" for i in range(6)]


@pytest.mark.parametrize(
    "answers, expected",
    [
        ({}, {"trashed": 5, "row_only": 1, "failed": 0, "skipped": 0}),
        ({"K1": False}, {"trashed": 4, "row_only": 1, "failed": 0, "skipped": 1}),
        ({"K1": RuntimeError("503")}, {"trashed": 4, "row_only": 1, "failed": 1, "skipped": 0}),
        (
            {"K0": ConnectionError("reset"), "K4": False},
            {"trashed": 3, "row_only": 1, "failed": 1, "skipped": 1},
        ),
    ],
)
def test_every_step_is_accounted_for_and_only_finished_rows_go(
    tmp_path: Path, answers: dict, expected: dict
) -> None:
    db = tmp_path / "idx.db"
    init_db(db)
    with closing(_connect(db)) as conn:
        for i, url in enumerate(TEMPLATES):
            key = "" if i == 5 else f"K{i}"
            conn.execute(
                "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
                " VALUES (?, ?, '2026-01-01', '2026-01-01')",
                (url, key),
            )
        conn.execute(
            "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
            " VALUES ('https://github.com/a/b', 'GOOD', '2026-01-01', '2026-01-01')"
        )
        rows = [dict(r) for r in conn.execute("SELECT * FROM url_index")]
    steps = plan_retire(rows)
    assert len(steps) == 6

    zotero = _Zotero(answers)
    counts = apply_retire(steps, db_path=db, zotero=zotero, connect=_connect)

    assert counts == expected
    assert sum(counts.values()) == len(steps)
    # A failure or a refusal did not stop the steps after it.
    assert [k for k, _ in zotero.asked] == [s.zotero_key for s in steps if s.zotero_key]
    assert all(url == s.url for (_, url), s in zip(zotero.asked, steps))
    with closing(_connect(db)) as conn:
        left = {r[0]: r[1] for r in conn.execute("SELECT zotero_key, url_canonical FROM url_index")}
    # The real row is never touched; a row whose item was not trashed stays.
    assert "GOOD" in left
    kept = {k for k, a in answers.items() if a is not True}
    assert set(left) - {"GOOD"} == kept

    events = [e for e in read_events(db) if e.get("command") == "retire"]
    outcomes = [e["state"] for e in events if e["event"] == "outcome"]
    assert len(outcomes) == len(steps)
    assert outcomes.count("failed") == counts["failed"]
    assert outcomes.count("refused") == counts["skipped"]
    assert outcomes.count("done") == counts["trashed"] + counts["row_only"]
    assert [e["event"] for e in events][0] == "start" and events[-1]["event"] == "end"
    assert events[-1]["failed"] is None, "a per-step failure ended the whole run"


def test_a_failure_is_logged_with_the_url_and_recorded_in_the_journal(
    tmp_path: Path, caplog
) -> None:
    db = tmp_path / "idx.db"
    init_db(db)
    step = RetireStep(TEMPLATES[0], "K0", "template placeholder, not an address")
    counts = apply_retire(
        [step],
        db_path=db,
        zotero=_Zotero({"K0": RuntimeError("zotero said 503")}),
        connect=_connect,
    )
    assert counts["failed"] == 1
    assert any(TEMPLATES[0] in r.getMessage() and "503" in r.getMessage() for r in caplog.records)
    outcome = [e for e in read_events(db) if e.get("event") == "outcome"][-1]
    assert outcome["state"] == "failed" and "503" in outcome["detail"]


def test_a_plan_applied_twice_does_nothing_the_second_time(tmp_path: Path) -> None:
    """Re-running a stale plan must not invent work or remove anything new."""
    db = tmp_path / "idx.db"
    init_db(db)
    with closing(_connect(db)) as conn:
        conn.execute(
            "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
            " VALUES (?, 'K0', '2026-01-01', '2026-01-01')",
            (TEMPLATES[0],),
        )
        rows = [dict(r) for r in conn.execute("SELECT * FROM url_index")]
    steps = plan_retire(rows)
    first = apply_retire(steps, db_path=db, zotero=_Zotero({}), connect=_connect)
    second = apply_retire(steps, db_path=db, zotero=_Zotero({}), connect=_connect)
    assert first == {"trashed": 1, "row_only": 0, "failed": 0, "skipped": 0}
    # The trash is idempotent in Zotero, but the row is already gone, so the
    # step did not complete and is not counted as work done.
    assert second == {"trashed": 0, "row_only": 0, "failed": 0, "skipped": 1}
    refused = [e for e in read_events(db) if e.get("event") == "outcome"][-1]
    assert refused["state"] == "refused"
    journal = [json.loads(x) for x in journal_path(db).read_text().splitlines()]
    assert journal[0]["row"]["zotero_key"] == "K0"
    assert journal[1]["row"] is None, "the second run journalled a row it did not remove"

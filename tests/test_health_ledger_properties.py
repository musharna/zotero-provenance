"""Invariants of the incident ledger, checked against a model over many inputs.

hypothesis is not a dev dependency of this repo, so these are table-driven and
seeded: every seed replays the same operation sequence on every run, and a
failure names the seed and the step that diverged.

What must hold after ANY sequence of opens and acknowledgements:

- an incident id is written once: a later open of the same id, open or
  acknowledged, changes nothing (the replay and retry guarantee);
- `count_open` equals the number of open rows, and `open_incidents` lists
  exactly those, ordered by (opened_at, incident_id), each with the fields of
  its FIRST open;
- a limit returns a prefix of the full listing, never a different selection;
- `roots_recorded` is every root ever journalled, whatever the status;
- `acknowledge` returns exactly the requested ids that were open, in request
  order and once each, and closes exactly those;
- `acknowledge_all` returns how many were open and leaves none.

Seen to fail: each property was run against a copy of the module with one
mutation applied -- `DO NOTHING` made `DO UPDATE` (first-write-wins), the
`status = 'open'` filter dropped from the listing, the ORDER BY reversed, the
`rowcount` check removed from `acknowledge`, and the root query restricted to
open rows -- and each mutant failed here.
"""

from __future__ import annotations

import hashlib
import random
import uuid
from pathlib import Path

import pytest

from zotero_capture.health_ledger import (
    MUTATION_NS,
    acknowledge,
    acknowledge_all,
    count_open,
    mutation_id,
    open_incident,
    open_incidents,
    roots_recorded,
)

# Values a field can hold: empty, unicode in several planes, NUL, SQL
# metacharacters, whitespace, and one long enough to cross a page boundary.
TEXT = [
    "",
    "/c/OLD",
    "/c/NEW",
    "https://fixturehost.org/a?b=c#d",
    "https://例え.jp/パス",
    "emoji \U0001f9ea and RTL ‮ text",
    "nul\x00inside",
    "x'); DROP TABLE incidents;--",
    "  leading and trailing  ",
    "line\nbreak",
    "z" * 70_000,
]
IDS = ["a", "b", "c", "d", "e", "ü", "x'--", "0" * 32, "legacy:abc"]
TIMES = ["2026-08-25", "2026-08-26", "2026-08-25T11:00:00-04:00", ""]
KINDS = ["stale", "unverified", "kind with spaces"]


class Model:
    """The ledger's contract, as plain Python."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    def open(self, row: dict) -> None:
        self.rows.setdefault(row["incident_id"], {**row, "status": "open"})

    def ack(self, ids: list[str]) -> list[str]:
        resolved = []
        for i in ids:
            row = self.rows.get(i)
            if row and row["status"] == "open":
                row["status"] = "acknowledged"
                resolved.append(i)
        return resolved

    def ack_all(self) -> int:
        n = 0
        for row in self.rows.values():
            if row["status"] == "open":
                row["status"] = "acknowledged"
                n += 1
        return n

    def listing(self) -> list[dict]:
        rows = [r for r in self.rows.values() if r["status"] == "open"]
        rows.sort(key=lambda r: (r["opened_at"], r["incident_id"]))
        return [{k: v for k, v in r.items() if k != "status"} for r in rows]

    def roots(self) -> frozenset[str]:
        return frozenset(r["root"] for r in self.rows.values())


def _random_row(rng: random.Random) -> dict:
    return {
        "incident_id": rng.choice(IDS),
        "opened_at": rng.choice(TIMES),
        "url": rng.choice([None, *TEXT]),
        "root": rng.choice(TEXT),
        "pinned_root": rng.choice([None, *TEXT]),
        "kind": rng.choice(KINDS),
    }


def _open(db: Path, row: dict) -> None:
    open_incident(
        db,
        incident_id=row["incident_id"],
        url=row["url"],
        root=row["root"],
        pinned_root=row["pinned_root"],
        kind=row["kind"],
        ts=row["opened_at"],
    )


def _check(db: Path, model: Model, where: str) -> None:
    expected = model.listing()
    assert count_open(db) == len(expected), where
    assert open_incidents(db) == expected, where
    for limit in {0, 1, len(expected), len(expected) + 1}:
        assert open_incidents(db, limit=limit) == expected[:limit], f"{where} limit={limit}"
    assert roots_recorded(db) == model.roots(), where


@pytest.mark.parametrize("seed", range(20))
def test_the_ledger_agrees_with_its_model_under_any_operation_sequence(
    tmp_path: Path, seed: int
) -> None:
    rng = random.Random(seed)
    db = tmp_path / "health.db"
    model = Model()

    for step in range(30):
        where = f"seed={seed} step={step}"
        op = rng.random()
        if op < 0.6:
            row = _random_row(rng)
            _open(db, row)
            model.open(row)
        elif op < 0.9:
            # Duplicates, unknown ids and an empty batch are all in range.
            ids = [rng.choice([*IDS, "never-opened"]) for _ in range(rng.randrange(0, 5))]
            assert acknowledge(db, ids, now="2026-12-15") == model.ack(ids), where
        else:
            assert acknowledge_all(db, now="2026-12-15") == model.ack_all(), where
        if db.exists():
            _check(db, model, where)


@pytest.mark.parametrize(
    ("capture", "url"),
    [
        ("cap", "https://x.test/1"),
        ("cap", None),
        ("", ""),
        ("0123456789abcdef0123456789abcdef", "https://例え.jp/パス"),
        ("c" * 10_000, "u" * 10_000),
    ],
)
def test_a_mutation_id_is_the_uuid5_of_capture_newline_url(capture: str, url: str | None) -> None:
    """Derived independently of `uuid.uuid5`, so the test is not the code twice."""
    digest = hashlib.sha1(MUTATION_NS.bytes + f"{capture}\n{url or ''}".encode()).digest()
    expected = uuid.UUID(bytes=digest[:16], version=5).hex

    got = mutation_id(capture, url)

    assert got == expected
    assert len(got) == 32 and set(got) <= set("0123456789abcdef")
    assert mutation_id(capture, url) == got, "not a pure function of its inputs"


def test_mutation_ids_already_in_ledgers_never_change() -> None:
    """Golden values. A new namespace or format would reopen acknowledged incidents."""
    assert MUTATION_NS == uuid.UUID("8b1f2c6a-4d3e-5f70-9a21-6c0d7e4b8f13")
    assert mutation_id("cap", "https://x.test/1") == "7483c0fae6255dee92e28221cfe2f039"
    assert mutation_id("cap", None) == "f2f9aa0ece07573299aae0764048329c"
    assert mutation_id("", "") == "bb9029d38b8559689be853db4475f078"
    assert (
        mutation_id("0123456789abcdef0123456789abcdef", "https://例え.jp/パス")
        == "ee519affd5f35cd5866a2899c166126d"
    )


def test_one_capture_citing_many_urls_gets_one_id_per_url() -> None:
    urls = [f"https://fixturehost.org/{n}" for n in range(500)] + TEXT[1:]
    ids = {mutation_id("cap", u) for u in urls}

    assert len(ids) == len(set(urls)), "two URLs of one capture collided on one row"
    assert mutation_id("cap", None) == mutation_id("cap", ""), (
        "no url and an empty url are the same write by construction"
    )
    assert mutation_id("cap", "u") != mutation_id("cap2", "u"), "capture is part of the key"


@pytest.mark.parametrize("value", TEXT, ids=lambda v: repr(v[:16]))
def test_every_field_round_trips_unchanged(tmp_path: Path, value: str) -> None:
    db = tmp_path / "health.db"
    row = {
        "incident_id": value or "empty-url-row",
        "opened_at": value,
        "url": value,
        "root": value,
        "pinned_root": value,
        "kind": value,
    }

    _open(db, row)

    assert open_incidents(db) == [row]
    assert roots_recorded(db) == frozenset({value})
    assert acknowledge(db, [row["incident_id"]]) == [row["incident_id"]]
    assert count_open(db) == 0


def test_an_acknowledgement_keeps_the_row_and_its_root(tmp_path: Path) -> None:
    """Resolving UPDATEs; a deleted row would let the log replay reopen it."""
    db = tmp_path / "health.db"
    row = {
        "incident_id": "a",
        "opened_at": "2026-08-25",
        "url": "u",
        "root": "/c/OLD",
        "pinned_root": "/c/NEW",
        "kind": "stale",
    }
    _open(db, row)

    assert acknowledge(db, ["a", "a"], now="2026-12-15") == ["a"], "an id resolves once"
    _open(db, {**row, "url": "different"})

    assert count_open(db) == 0
    assert roots_recorded(db) == frozenset({"/c/OLD"})
    assert acknowledge_all(db) == 0

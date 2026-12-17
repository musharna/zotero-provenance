"""Invariants of `health.py`, checked over generated tables of inputs.

Hypothesis is not a dev dependency of this repo, so these are table-driven: a
corpus of hostile lines, every offset a writer can emit, every window age, and
a seeded shuffle for the order-independence properties. Each property names
the promise in the module docstring it holds the module to.
"""

from __future__ import annotations

import itertools
import json
import random
import re
from datetime import datetime, timedelta, timezone


from zotero_capture.health import (
    MAX_FUTURE_SKEW,
    REFUSAL_EVENTS,
    _hours,
    _legacy_id,
    _parse_ts,
    evaluate,
    incident_keys,
    incidents,
)

TZ = timezone(timedelta(hours=-4))
NOW = datetime(2026, 8, 25, 12, 0, tzinfo=TZ)
WINDOW = timedelta(hours=24)
TS = "2026-08-25T11:00:00-0400"
STAMP = "%Y-%m-%dT%H:%M:%S%z"


def _record(**fields) -> str:
    base = {
        "ts": TS,
        "version": "x",
        "root": "/c/OLD",
        "pinned_root": "/c/NEW",
        "project": "p",
        "urls_seen": 1,
        "urls_new": 1,
        "urls_recurring": 0,
        "errors": [],
        "incident_id": "good",
    }
    base.update(fields)
    return json.dumps(base)


def _refusal(ts: str = TS) -> str:
    return json.dumps({"ts": ts, "event": "hook-terminated"})


# Lines that are not a valid record, each a shape some writer or some damage has
# produced or could produce. None of them is a refusal or an integrity incident.
HOSTILE = [
    "",
    "   ",
    "Traceback (most recent call last):",
    "\x00\x00\x00",
    "﻿{}",
    "null",
    "[]",
    "42",
    '"a string"',
    "{}",
    "[" * 100_000,
    "{" * 50_000,
    '{"ts": null}',
    '{"ts": 1724598000}',
    '{"ts": "yesterday"}',
    '{"ts": "2026-08-25T11:00:00"}',
    '{"ts": "2026-08-25T11:00:00+2400"}',
    '{"ts": "2026-08-25T11:00:00+٤٠٠"}',
    '{"ts": "0000-01-01T00:00:00+0000"}',
    '{"ts": "2026-08-25T11:00:00-0400", "urls_new": Infinity, "version": "x",'
    ' "root": "/c/OLD", "pinned_root": "/c/NEW", "incident_id": "inf"}',
    '{"ts": "2026-08-25T11:00:00-0400", "urls_new": NaN, "version": "x",'
    ' "root": "/c/OLD", "pinned_root": "/c/NEW", "incident_id": "nan"}',
    '{"ts": "2026-08-25T11:00:00-0400", "urls_new": -7, "version": "x",'
    ' "root": "/c/OLD", "pinned_root": "/c/NEW", "incident_id": "neg"}',
    '{"ts": "2026-08-25T11:00:00-0400", "version": "x", "root": ["/c/OLD"],'
    ' "pinned_root": "/c/NEW", "urls_new": 1, "incident_id": "rootlist"}',
    '{"ts": "2026-08-25T11:00:00-0400", "version": "x", "errors": {"a": 1}}',
    '{"ts": "2026-08-25T11:00:00-0400", "version": "x", "errors": [1, "x", null]}',
    "1" * 5000,
    '{"ts": "2026-08-25T11:0',
]


def _refusal_count(warnings: list[str]) -> int:
    for w in warnings:
        m = re.match(r"(\d+) refusal\(s\)", w)
        if m:
            return int(m.group(1))
    return 0


def _evaluate(lines, *, window: timedelta = WINDOW) -> list[str]:
    return evaluate(lines, pinned_root="/c/NEW", now=NOW, window=window)


# --- totality: the check always answers --------------------------------------


def test_every_mix_of_hostile_lines_gets_an_answer() -> None:
    for seed in range(200):
        rng = random.Random(seed)
        lines = [rng.choice(HOSTILE) + rng.choice(["\n", ""]) for _ in range(rng.randint(1, 12))]

        warnings = _evaluate(lines)
        found = incidents(lines, pinned_root="/c/NEW", require_id=rng.random() < 0.5)

        assert all(isinstance(w, str) for w in warnings), seed
        for item in found:
            assert isinstance(item["id"], str), seed
            assert item["url"] is None or isinstance(item["url"], str), seed
            assert item["kind"] in ("stale", "unverified"), seed
            assert isinstance(item["root"], str) and isinstance(item["project"], str), seed


# --- one corrupt line must not blind the rest ----------------------------------


def _both_orders(good: str, bad: str):
    yield [good + "\n", bad + "\n"]
    yield [bad + "\n", good + "\n"]


def test_no_hostile_line_hides_a_refusal() -> None:
    hidden = [
        (bad[:24], lines.index(_refusal() + "\n"))
        for bad in HOSTILE
        for lines in _both_orders(_refusal(), bad)
        if _refusal_count(_evaluate(lines)) != 1
    ]

    assert hidden == []


def test_no_hostile_line_hides_an_incident() -> None:
    hidden = []
    for bad in HOSTILE:
        for lines in _both_orders(_record(), bad):
            for require_id in (True, False):
                found = incidents(lines, pinned_root="/c/NEW", require_id=require_id)
                if [i["id"] for i in found] != ["good"]:
                    hidden.append((bad[:24], require_id))
            if incident_keys(lines, pinned_root="/c/NEW") != {"good"}:
                hidden.append((bad[:24], "keys"))

    assert hidden == []


# --- timestamps: both offset spellings, one meaning ----------------------------


def test_both_offset_spellings_parse_to_the_same_instant() -> None:
    for minutes in range(-14 * 60, 14 * 60 + 1, 15):
        offset = timedelta(minutes=minutes)
        moment = datetime(2026, 8, 25, 11, 0, tzinfo=timezone(offset))
        bare = moment.strftime(STAMP)  # -0400
        colon = moment.isoformat()  # -04:00

        assert ":" not in bare[-5:], bare
        assert _parse_ts(bare) == _parse_ts(colon) == moment, bare
        assert _parse_ts(bare).utcoffset() == offset, bare


def test_a_timestamp_without_an_offset_or_not_a_string_is_none() -> None:
    for raw in (None, 0, 1724598000, 1.5, [], {}, b"2026-08-25T11:00:00-0400", ""):
        assert _parse_ts(raw) is None, raw
    assert _parse_ts("2026-08-25T11:00:00") is None
    # Positive control: the same instant with an offset is read.
    assert _parse_ts("2026-08-25T11:00:00-0400") == datetime(2026, 8, 25, 11, tzinfo=TZ)


# --- the recency window ----------------------------------------------------------

AGES_H = [-5, -1, -0.5, 0, 0.5, 1, 6, 23, 24, 25, 48, 24 * 365, 24 * 365 * 50]
WINDOWS_H = [0, 0.5, 1, 24, 25, 48, 24 * 365 * 10, 1e9]


def _aged_refusals() -> list[str]:
    return [_refusal((NOW - timedelta(hours=age)).strftime(STAMP)) + "\n" for age in AGES_H]


def test_the_refusal_count_is_exactly_the_records_inside_the_window() -> None:
    lines = _aged_refusals()
    for window_h in WINDOWS_H:
        window = timedelta(hours=window_h)
        expected = sum(
            1
            for age in AGES_H
            if timedelta(hours=age) <= window and -timedelta(hours=age) <= MAX_FUTURE_SKEW
        )

        assert _refusal_count(_evaluate(lines, window=window)) == expected, window_h


def test_the_refusal_count_never_falls_as_the_window_grows() -> None:
    lines = _aged_refusals()
    counts = [_refusal_count(_evaluate(lines, window=timedelta(hours=h))) for h in WINDOWS_H]

    assert counts == sorted(counts)
    assert counts[-1] > counts[0]


def test_every_refusal_class_is_counted_and_named() -> None:
    for event in REFUSAL_EVENTS:
        warnings = _evaluate([json.dumps({"ts": TS, "event": event}) + "\n"])

        assert _refusal_count(warnings) == 1, event
        assert any(event in w for w in warnings), event


# --- the window's label ------------------------------------------------------------


def test_a_whole_number_of_hours_reads_as_that_number() -> None:
    assert _hours(timedelta(hours=1)) == "hour"
    for hours in range(2, 24 * 400):
        assert _hours(timedelta(hours=hours)) == f"{hours} hours"


def test_a_nonzero_window_is_never_labelled_as_zero() -> None:
    for seconds in [1, 30, 59, 60, 61, 600, 1799, 3599, 3600, 3601, 5400, 86399, 86401]:
        label = _hours(timedelta(seconds=seconds))

        assert not re.fullmatch(r"0 (hours|minutes|seconds)", label), (seconds, label)
        assert re.fullmatch(r"(hour|minute|second|[0-9.]+ (hours|minutes|seconds))", label), (
            seconds,
            label,
        )


# --- order and identity ----------------------------------------------------------


def test_the_incident_set_does_not_depend_on_line_order() -> None:
    lines = [
        _record(incident_id=f"id{n}", root=f"/c/{n}", ts=f"2026-08-25T{10 + n % 2}:00:00-0400")
        + "\n"
        for n in range(6)
    ] + [_record(incident_id=None, root="/c/legacy") + "\n", "junk\n"]
    keys = incident_keys(lines, pinned_root="/c/NEW")
    legacy = sorted(i["id"] for i in incidents(lines, pinned_root="/c/NEW", require_id=False))
    assert len(keys) == 6 and len(legacy) == 7

    for seed in range(20):
        shuffled = list(lines)
        random.Random(seed).shuffle(shuffled)

        assert incident_keys(shuffled, pinned_root="/c/NEW") == keys, seed
        found = incidents(shuffled, pinned_root="/c/NEW", require_id=False)
        assert sorted(i["id"] for i in found) == legacy, seed


def test_a_legacy_id_ignores_key_order_and_sees_every_field() -> None:
    record = json.loads(_record(incident_id=None))
    reordered = dict(reversed(list(record.items())))

    assert _legacy_id(record) == _legacy_id(reordered)
    seen = {_legacy_id(record)}
    for key, value in record.items():
        changed = dict(record)
        changed[key] = [value]
        seen.add(_legacy_id(changed))
    assert len(seen) == len(record) + 1


# --- the unreadable-log accounting --------------------------------------------------


def test_only_finished_lines_count_as_unreadable() -> None:
    for junk, torn, records in itertools.product(range(4), (False, True), (0, 1)):
        lines = [_record() + "\n"] * records + ["fatal\n"] * junk
        if torn:
            lines.append('{"ts": "2026-08-2')

        warnings = _evaluate(lines)
        unreadable = [w for w in warnings if "readable" in w]
        case = (junk, torn, records, warnings)

        if not junk:
            assert unreadable == [], case
        elif records:
            assert unreadable == [
                f"the last {junk} line(s) of the capture log are unreadable — the "
                f"writer may have stopped recording structured events"
            ], case
        else:
            assert unreadable == [
                f"the capture log has {junk} line(s) but no readable records — it "
                f"cannot be assessed, which is not the same as healthy"
            ], case

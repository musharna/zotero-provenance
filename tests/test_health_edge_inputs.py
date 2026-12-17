"""One bad record must not cost the health check its answer about the others.

`health.py` reads a log that many processes append to, across releases, and a
crash anywhere in it ends the whole check: the SessionStart hook then prints
"the health check itself failed" and every real fault in the same log -- an
open incident, a run of refusals -- goes unreported. These are the inputs that
did that on 0.66.0, each reproduced through the real hook before the fix:

- a line nested past the interpreter's recursion limit (`json.loads` raises
  `RecursionError`, which is neither `ValueError` nor `TypeError`);
- a count written as `Infinity` (`int(inf)` raises `OverflowError`);
- a capture record whose `url` is not a string (the legacy import binds it into
  SQLite, which refuses a dict);
- a recency window larger than the calendar (`now - window` overflows).

Plus wrong answers that did not crash: the window was labelled by its whole
hours ("in the last 0 hours" for a 30-minute window); a log holding only a torn
first append -- the ordinary mid-write read the tail check already exempts --
was reported as an unreadable log; and one unreadable or negative count hid the
other count's evidence of a write.

Each defect test carries its positive control: the valid record beside the bad
one is still reported. Tables are looped inside one test rather than
parametrized, so the README's suite size stays honest.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import PLUGIN_ROOT, clean_env
from zotero_capture.health import _hours, evaluate, incident_keys, incidents

TZ = timezone(timedelta(hours=-4))
NOW = datetime(2026, 8, 25, 12, 0, tzinfo=TZ)
WINDOW = timedelta(hours=24)
TS = "2026-08-25T11:00:00-0400"
HEALTH_HOOK = PLUGIN_ROOT / "hooks" / "session-health.sh"

# Past the interpreter's default recursion limit at any call depth.
DEEP = "[" * 100_000


def _stale(incident_id="good", **overrides) -> str:
    record = {
        "ts": TS,
        "version": "x",
        "root": "/c/OLD",
        "pinned_root": "/c/NEW",
        "project": "p",
        "urls_seen": 1,
        "urls_new": 1,
        "urls_recurring": 0,
        "errors": [],
        "incident_id": incident_id,
    }
    record.update(overrides)
    return json.dumps(record)


def _refusal(ts: str = TS, event: str = "hook-terminated") -> str:
    return json.dumps({"ts": ts, "event": event, "self": "/c/OLD"})


def _check(lines, *, window: timedelta = WINDOW) -> list[str]:
    return evaluate(lines, pinned_root="/c/NEW", now=NOW, window=window)


def _refusal_lines(warnings: list[str]) -> list[str]:
    return [w for w in warnings if "refusal(s)" in w]


# --- a line nested past the recursion limit ---------------------------------


def test_a_deeply_nested_line_does_not_blind_the_check() -> None:
    warnings = _check([_refusal() + "\n", DEEP + "\n"])

    # Positive control: the real fault beside the bad line is still reported.
    assert len(_refusal_lines(warnings)) == 1, warnings
    # And the bad line is what it is: a complete line that is not a record.
    assert any("unreadable" in w for w in warnings), warnings


def test_a_deeply_nested_line_does_not_cost_the_incident_listing() -> None:
    found = incidents([DEEP + "\n", _stale() + "\n"], pinned_root="/c/NEW")

    assert [i["id"] for i in found] == ["good"]


# --- counts that are not finite integers ------------------------------------


def test_a_non_finite_count_does_not_cost_the_incident_listing() -> None:
    for bad in ("Infinity", "-Infinity", "NaN", "1e999"):
        # json.dumps cannot emit these spellings; json.loads accepts all of them.
        poisoned = _stale("poisoned").replace('"urls_new": 1', f'"urls_new": {bad}')
        assert bad in poisoned

        found = incidents([poisoned + "\n", _stale() + "\n"], pinned_root="/c/NEW")

        assert [i["id"] for i in found] == ["good"], bad


# (urls_new, urls_recurring, wrote)
COUNTS = [
    # One unreadable count must not hide the other's evidence of a write.
    ("n/a", 3, True),
    ([1], 3, True),
    (float("inf"), 2, True),
    # A negative count is not evidence, and it must not cancel evidence.
    (5, -5, True),
    (-5, 5, True),
    # Positive controls: the ordinary answers are unchanged.
    (1, 0, True),
    (0, 1, True),
    ("2", 0, True),
    (0, 0, False),
    (None, None, False),
    ("n/a", "n/a", False),
    (-1, -1, False),
]


def test_each_count_is_read_on_its_own() -> None:
    wrong = []
    for urls_new, urls_recurring, wrote in COUNTS:
        line = _stale(urls_new=urls_new, urls_recurring=urls_recurring)
        found = incidents([line + "\n"], pinned_root="/c/NEW")
        if bool(found) is not wrote:
            wrong.append((urls_new, urls_recurring, wrote))

    assert wrong == []


# --- fields that are not the type the reader assumed ------------------------


def test_an_incident_id_of_any_json_type_is_a_string_handle() -> None:
    for bad_id in (["a"], {"a": 1}, 7, 1.5, True):
        lines = [_stale(incident_id=bad_id) + "\n", _stale() + "\n"]

        found = incidents(lines, pinned_root="/c/NEW")
        keys = incident_keys(lines, pinned_root="/c/NEW")

        assert [i["id"] for i in found] == [str(bad_id), "good"], bad_id
        assert keys == frozenset({str(bad_id), "good"}), bad_id


def test_a_url_that_is_not_a_string_is_not_passed_on() -> None:
    for bad_url in ({"a": 1}, ["https://fixturehost.org/a"], 7, True):
        found = incidents([_stale(url=bad_url) + "\n"], pinned_root="/c/NEW")

        assert [i["url"] for i in found] == [None], bad_url

    # Positive control: a string url is passed on unchanged.
    found = incidents([_stale(url="https://fixturehost.org/a") + "\n"], pinned_root="/c/NEW")
    assert [i["url"] for i in found] == ["https://fixturehost.org/a"]


def test_a_record_with_a_dict_url_is_imported_into_the_real_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller binds every field into SQLite, which refuses a dict."""
    from zotero_capture import health_cli

    state = tmp_path / "state"
    state.mkdir()
    for key, value in clean_env(state).items():
        monkeypatch.setenv(key, value)
    lines = [
        _stale(incident_id=None, url={"a": 1}),
        _stale(incident_id=None, url="https://fixturehost.org/b", project="q"),
    ]
    (state / "capture.log").write_text("".join(line + "\n" for line in lines))

    assert health_cli.main([]) == 0

    with sqlite3.connect(state / "health.db") as conn:
        urls = sorted((row[0] or "") for row in conn.execute("SELECT url FROM incidents"))
    assert urls == ["", "https://fixturehost.org/b"]


# --- a window larger than the calendar --------------------------------------


def test_a_window_past_the_calendar_counts_everything() -> None:
    old = _refusal(ts="1990-01-01T00:00:00+0000")

    for hours in (1e9, 2e10):
        warnings = _check([old + "\n"], window=timedelta(hours=hours))

        assert len(_refusal_lines(warnings)) == 1, (hours, warnings)


def test_a_negative_window_past_the_calendar_counts_nothing() -> None:
    warnings = _check([_refusal() + "\n"], window=-timedelta(days=999_999_999))

    assert _refusal_lines(warnings) == [], warnings


# --- the window's label ------------------------------------------------------

LABELS = [
    (timedelta(hours=1), "hour"),
    (timedelta(hours=24), "24 hours"),
    (timedelta(hours=0), "0 hours"),
    (timedelta(minutes=30), "30 minutes"),
    (timedelta(minutes=1), "minute"),
    (timedelta(minutes=90), "1.5 hours"),
    (timedelta(hours=36), "36 hours"),
    (timedelta(hours=25, minutes=20), "25.33 hours"),
    (timedelta(seconds=30), "30 seconds"),
    (timedelta(hours=1e9), "1000000000 hours"),
    (timedelta(hours=-2), "-2 hours"),
]


def test_the_window_is_labelled_by_its_real_length() -> None:
    assert [(w, _hours(w)) for w, _ in LABELS] == LABELS


def test_a_ninety_minute_window_is_not_reported_as_an_hour() -> None:
    warnings = _check([_refusal() + "\n"], window=timedelta(minutes=90))

    (line,) = _refusal_lines(warnings)
    assert "in the last 1.5 hours" in line, line


# --- a torn first append ------------------------------------------------------


def test_a_log_holding_only_a_torn_append_is_not_an_unreadable_log() -> None:
    """The writer is mid-append on the very first record of a fresh log."""
    assert _check(['{"ts": "2026-08-25T11:0']) == []


def test_a_torn_append_is_not_counted_among_the_unreadable_lines() -> None:
    warnings = _check(["fatal\n", "fatal\n", '{"ts": "2026-08-2'])
    assert any("has 2 line(s) but no readable records" in w for w in warnings), warnings

    # Positive control: only the missing newline exempts a line.
    warnings = _check(['{"ts": "2026-08-25T11:0\n'])
    assert any("has 1 line(s) but no readable records" in w for w in warnings), warnings


# --- the real hook -------------------------------------------------------------


def test_the_session_hook_reports_through_every_poisoned_line(tmp_path: Path) -> None:
    """System boundary: the shipped SessionStart hook, its interpreter, a real log."""
    state = tmp_path / "state"
    state.mkdir()
    recent = datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    lines = [
        _refusal(ts=recent),
        DEEP,
        _stale("inf", ts=recent).replace('"urls_new": 1', '"urls_new": Infinity'),
        _stale(incident_id=None, ts=recent, url={"a": 1}),
    ]
    (state / "capture.log").write_text("".join(line + "\n" for line in lines))
    env = clean_env(state)
    env["ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS"] = "1e9"

    result = subprocess.run(
        ["bash", str(HEALTH_HOOK)], env=env, capture_output=True, text=True, timeout=60
    )

    errors = state / "health-errors.log"
    assert result.returncode == 0
    assert "health check itself failed" not in result.stdout, (
        errors.read_text() if errors.exists() else result.stdout
    )
    assert "1 refusal(s) recorded in the last 1000000000 hours" in result.stdout
    assert "1 open integrity incident(s) [stale]" in result.stdout

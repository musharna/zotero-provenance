"""Where a maintenance run got to, and what it destroyed on the way.

`retire` has journalled the rows it removes since it was written. Nothing else
did, and the gaps were not the same size:

  * `prune` trashes items with no record of which ones. The items sit in
    Zotero's trash so a human can get them back, but "which of these did that
    run put here" was unanswerable — which is the question you have when a pass
    surprises you.
  * `repair` REWRITES a URL, on the Zotero item and the index row, and the
    previous address was recorded nowhere at all. Not in a trash, not in a
    journal: it existed only in the in-memory plan and on stdout. That is the
    one maintenance path whose damage a human cannot undo.
  * and no run marked its own start or finish, so an interrupted pass left no
    way to ask where it stopped. The counts printed at the end are the only
    record, and an interrupted run never prints them.

The design turns on one distinction: a run whose BODY raises still writes its
end record, with the exception named, because a run that died is finished.
Only a process that never reached its handlers — SIGKILL, a power cut — leaves
an open run. Without that, every ordinary failure would be reported forever as
an unexplained interruption, which is the noise 0.15.0–0.18.0 kept having to cut
back out of the health check.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zotero_capture.opjournal import (
    OperationJournal,
    journal_path,
    read_events,
    unfinished_operations,
)
from zotero_capture.prune import prune
from zotero_capture.repair import RepairStep, apply_repair

EXCLUDED = "https://evil.example.com/x"


def test_a_completed_run_is_not_unfinished(tmp_path: Path) -> None:
    db = tmp_path / "index.db"
    with OperationJournal(db, "prune") as journal:
        journal.outcome(journal.step(target="K1", action="trash"), "done")

    assert unfinished_operations(db) == []


def test_an_interrupted_run_is_reported_with_where_it_stopped(tmp_path: Path) -> None:
    """The defect this exists for. No end record means the process never got to
    run its handlers at all."""
    db = tmp_path / "index.db"
    journal = OperationJournal(db, "prune")
    journal.__enter__()
    journal.step(target="K1", action="trash", before={"url": EXCLUDED})
    journal.step(target="K2", action="trash", before={"url": "https://x.test/y"})
    # and then the process dies, with no __exit__

    open_ops = unfinished_operations(db)

    assert len(open_ops) == 1
    assert open_ops[0]["command"] == "prune"
    assert open_ops[0]["steps"] == 2
    assert open_ops[0]["last_target"] == "K2"


def test_a_run_whose_body_raised_is_finished(tmp_path: Path) -> None:
    """The distinction the whole design turns on. A run that died IS finished;
    reporting it as an unexplained interruption forever would turn every
    ordinary failure into permanent noise."""
    db = tmp_path / "index.db"
    try:
        with OperationJournal(db, "repair") as journal:
            journal.step(target="K1", action="rewrite")
            raise RuntimeError("network went away")
    except RuntimeError:
        pass

    assert unfinished_operations(db) == []
    end = [e for e in read_events(db) if e["event"] == "end"][0]
    assert "RuntimeError: network went away" in end["failed"]


def test_a_torn_final_line_does_not_hide_the_rest(tmp_path: Path) -> None:
    """A torn write is what an interruption looks like. Skipping the bad line is
    right; treating the whole journal as unreadable is not."""
    db = tmp_path / "index.db"
    journal = OperationJournal(db, "prune")
    journal.__enter__()
    journal.step(target="K1", action="trash")
    with journal_path(db).open("a", encoding="utf-8") as fh:
        fh.write('{"event": "step", "target": "K2"')  # no newline, no close brace

    open_ops = unfinished_operations(db)

    assert len(open_ops) == 1 and open_ops[0]["steps"] == 1


def test_the_journal_records_what_is_about_to_be_destroyed(tmp_path: Path) -> None:
    """`before` is what makes this a journal rather than a log."""
    db = tmp_path / "index.db"
    with OperationJournal(db, "repair") as journal:
        journal.step(target="K1", action="rewrite", before={"url": EXCLUDED, "corrected": "x"})

    step = [e for e in read_events(db) if e["event"] == "step"][0]
    assert step["before"]["url"] == EXCLUDED


# --- wired into the destructive paths ---------------------------------------


class _Zotero:
    def __init__(self, *, trash_ok: bool = True) -> None:
        self.trash_ok = trash_ok

    def iter_collection_items(self):
        yield {"key": "ITEM1234", "data": {"url": EXCLUDED}}

    def trash_item(self, key, *, expect_url=None):
        return self.trash_ok


def test_prune_journals_each_trash_before_it_happens(tmp_path: Path) -> None:
    db = tmp_path / "index.db"

    with OperationJournal(db, "prune") as journal:
        prune(_Zotero(), sleep_s=0, journal=journal)

    events = read_events(db)
    step = [e for e in events if e["event"] == "step"][0]
    outcome = [e for e in events if e["event"] == "outcome"][0]
    assert step["before"]["url"] == EXCLUDED
    assert step["action"] == "trash"
    assert outcome["state"] == "done"


def test_prune_journals_a_refusal_as_a_refusal(tmp_path: Path) -> None:
    db = tmp_path / "index.db"

    with OperationJournal(db, "prune") as journal:
        prune(_Zotero(trash_ok=False), sleep_s=0, journal=journal)

    outcome = [e for e in read_events(db) if e["event"] == "outcome"][0]
    assert outcome["state"] == "refused"


def test_a_dry_run_journals_no_steps(tmp_path: Path) -> None:
    """Positive control for the two above: a run that destroys nothing must not
    fill the journal, or the runs that did destroy something get buried."""
    db = tmp_path / "index.db"

    with OperationJournal(db, "prune") as journal:
        prune(_Zotero(), dry_run=True, sleep_s=0, journal=journal)

    assert [e for e in read_events(db) if e["event"] == "step"] == []


def test_repair_journals_the_url_it_is_about_to_overwrite(tmp_path: Path) -> None:
    """The irreplaceable datum. Once the rewrite lands, the previous address
    exists nowhere else."""
    import sqlite3
    from contextlib import closing, contextmanager

    from zotero_capture.sqlite_cache import init_db, insert_url
    from datetime import date

    db = tmp_path / "index.db"
    init_db(db)
    old = "https://fixturehost.org/a**"
    insert_url(db, old, "K1", date(2026, 5, 5))

    @contextmanager
    def connect(path):
        with closing(sqlite3.connect(path)) as conn:
            yield conn
            conn.commit()

    class _Repairer:
        def _patch_item_url(self, key, corrected, *, expect_url=None):
            return True

    steps = [
        RepairStep(
            url=old,
            corrected="https://fixturehost.org/a",
            zotero_key="K1",
            action="rewrite",
        )
    ]
    apply_repair(steps, db_path=db, zotero=_Repairer(), connect=connect)

    step = [e for e in read_events(db) if e["event"] == "step"][0]
    assert step["before"]["url"] == old, "the overwritten URL was not recorded"
    assert step["command"] == "repair"
    outcome = [e for e in read_events(db) if e["event"] == "outcome"][0]
    assert outcome["state"] == "done"


# --- correctness review of opjournal itself -----------------------------------
#
# Each test below was run against the unfixed module and failed for the reason
# its docstring names before the module was changed.


def _interrupted(db: Path, command: str, *targets: str) -> OperationJournal:
    """A run whose process died: entered, stepped, never exited."""
    journal = OperationJournal(db, command)
    journal.__enter__()
    for target in targets:
        journal.step(target=target, action="trash")
    return journal


def test_a_torn_tail_does_not_swallow_the_next_run_s_start(tmp_path: Path) -> None:
    """A run killed mid-write leaves a line with no newline. The next run's
    start record was appended onto that same line, so the two parsed as one
    bad line and were skipped together: if that next run was ALSO interrupted,
    it vanished from `unfinished_operations`, the one tool meant to see it."""
    db = tmp_path / "index.db"
    _interrupted(db, "prune", "K1")
    with journal_path(db).open("a", encoding="utf-8") as fh:
        fh.write('{"event": "step", "target": "K2"')  # SIGKILL mid-write

    _interrupted(db, "repair", "K9")

    open_ops = unfinished_operations(db)
    assert [op["command"] for op in open_ops] == ["repair", "prune"], open_ops
    assert open_ops[0]["last_target"] == "K9" and open_ops[0]["steps"] == 1
    # positive control: the torn record alone is lost, nothing before it
    assert open_ops[1]["last_target"] == "K1" and open_ops[1]["steps"] == 1


def test_a_well_formed_journal_gains_no_blank_lines(tmp_path: Path) -> None:
    """Positive control for the torn-tail repair: it adds a newline only
    where one is missing, so an intact journal stays one record per line."""
    db = tmp_path / "index.db"
    with OperationJournal(db, "prune") as journal:
        journal.outcome(journal.step(target="K1", action="trash"), "done")
    with OperationJournal(db, "prune"):
        pass

    lines = journal_path(db).read_text(encoding="utf-8").split("\n")
    assert lines[-1] == "" and "" not in lines[:-1], lines
    assert len(lines) - 1 == len(read_events(db)) == 6


GARBAGE_LINES = [
    "[]",
    "null",
    "42",
    '"a string"',
    "true",
    '{"event": "start", "op_id": ["unhashable"], "ts": "x"}',
    '{"event": "step", "op_id": {"also": "unhashable"}}',
    '{"event": "start", "op_id": 7, "ts": 7}',
    "[" * 200_000,  # nests past the recursion limit
]


def test_one_corrupt_record_cannot_break_the_listing(tmp_path: Path) -> None:
    """`read_events` promised to skip what it cannot read, but it skipped only
    lines that were not JSON. A line that was JSON and not an object, or an
    object with an unhashable `op_id`, raised AttributeError / TypeError out of
    `unfinished_operations`, and so out of the SessionStart health check: one
    bad line hid every real interruption in the journal. A line nested past
    the recursion limit raised RecursionError, which is not a ValueError."""
    for case, garbage in enumerate(GARBAGE_LINES):
        db = tmp_path / f"case{case}" / "index.db"
        _interrupted(db, "prune", "K1")
        with journal_path(db).open("a", encoding="utf-8") as fh:
            fh.write(garbage + "\n")
        _interrupted(db, "repair", "K2")

        open_ops = unfinished_operations(db)

        assert [op["command"] for op in open_ops] == ["repair", "prune"], (case, open_ops)
        assert all(isinstance(e, dict) for e in read_events(db)), case


def test_a_step_record_without_a_target_still_lists_its_run(tmp_path: Path) -> None:
    """`last_target` subscripted the last step, so a step record missing its
    `target` raised KeyError and took the whole listing with it."""
    db = tmp_path / "index.db"
    journal = _interrupted(db, "prune", "K1")
    with journal_path(db).open("a", encoding="utf-8") as fh:
        fh.write('{"event": "step", "op_id": "%s", "seq": 2}\n' % journal.op_id)
    _interrupted(db, "repair", "K2")

    open_ops = unfinished_operations(db)

    assert [op["command"] for op in open_ops] == ["repair", "prune"]
    assert open_ops[1]["steps"] == 2 and open_ops[1]["last_target"] is None
    assert open_ops[0]["last_target"] == "K2"  # positive control


def test_newest_first_survives_a_clock_that_moved_back(tmp_path: Path, monkeypatch) -> None:
    """ "Newest first" was a sort on the LOCAL-time string. At the autumn
    clock change, or after a laptop crosses a time zone, a later run's local
    time reads earlier, and the newest interruption was listed last. The
    journal is append-only, so its order is the order the runs started in."""
    import time as _time

    db = tmp_path / "index.db"
    try:
        monkeypatch.setenv("TZ", "Etc/GMT-14")  # UTC+14
        _time.tzset()
        _interrupted(db, "prune", "OLDER")
        monkeypatch.setenv("TZ", "Etc/GMT+12")  # UTC-12: 26 h earlier on the wall
        _time.tzset()
        _interrupted(db, "repair", "NEWER")
    finally:
        monkeypatch.undo()
        _time.tzset()

    open_ops = unfinished_operations(db)

    # the wall clock does say the newer run started "earlier"
    assert open_ops and {op["command"] for op in open_ops} == {"prune", "repair"}
    stamps = {op["command"]: op["started"] for op in open_ops}
    assert stamps["repair"] < stamps["prune"], stamps
    assert [op["last_target"] for op in open_ops] == ["NEWER", "OLDER"]


def test_newest_first_within_one_second(tmp_path: Path) -> None:
    """Timestamps have one-second resolution, and a stable reverse sort keeps
    ties in file order, so two runs that started in the same second were
    listed OLDEST first."""
    db = tmp_path / "index.db"
    targets = [f"K{i}" for i in range(5)]
    for target in targets:
        _interrupted(db, "prune", target)

    open_ops = unfinished_operations(db)

    assert [op["last_target"] for op in open_ops] == targets[::-1]


def test_a_journal_removed_between_check_and_read_reads_as_empty(
    tmp_path: Path, monkeypatch
) -> None:
    """`read_events` checked `exists()` and then read: a journal rotated away in
    between raised FileNotFoundError out of the health check instead of reading
    as the empty journal it now was."""
    db = tmp_path / "index.db"
    _interrupted(db, "prune", "K1")
    assert len(unfinished_operations(db)) == 1  # positive control: it is read

    # Any existence check saw the journal; another process rotated it away
    # before the read.
    monkeypatch.setattr(Path, "exists", lambda self, *a, **kw: True)
    journal_path(db).unlink()

    assert read_events(db) == []
    assert unfinished_operations(db) == []


def test_an_unreadable_journal_is_not_read_as_empty(tmp_path: Path) -> None:
    """Positive control for the race above: only an ABSENT journal is empty.
    One that is there and cannot be read must not pass for a clean history,
    or the health check would report silence over a broken evidence channel."""
    db = tmp_path / "index.db"
    journal_path(db).mkdir()

    with pytest.raises(IsADirectoryError):
        read_events(db)


def test_a_step_that_could_not_be_journalled_is_not_counted(tmp_path: Path) -> None:
    """`step` advanced `seq` before writing, so a step whose record could not be
    written (here, a `before` that is not JSON) was still counted in the end
    record and its number was skipped: `steps` said 2 over one step record."""
    db = tmp_path / "index.db"
    with OperationJournal(db, "repair") as journal:
        with pytest.raises(TypeError):
            journal.step(target="K1", action="rewrite", before={"url": object()})
        seq = journal.step(target="K2", action="rewrite", before={"url": "u"})

    events = read_events(db)
    steps = [e for e in events if e["event"] == "step"]
    end = [e for e in events if e["event"] == "end"][0]
    assert [s["seq"] for s in steps] == [seq] == [1]
    assert end["steps"] == len(steps) == 1


class _Unprintable(Exception):
    def __str__(self) -> str:
        raise RuntimeError("__str__ itself failed")


def test_a_run_whose_exception_cannot_be_printed_still_ends(tmp_path: Path) -> None:
    """The class docstring: the end record is written even when the body raises.
    Formatting the exception called its `__str__`; one that raised there left
    no end record, so the run read as interrupted forever, and the original
    exception was replaced by the formatting error."""
    db = tmp_path / "index.db"
    with pytest.raises(_Unprintable):
        with OperationJournal(db, "prune") as journal:
            journal.step(target="K1", action="trash")
            raise _Unprintable()

    assert unfinished_operations(db) == []
    end = [e for e in read_events(db) if e["event"] == "end"][0]
    assert end["failed"].startswith("_Unprintable"), end
    assert end["steps"] == 1


def test_a_journal_entered_while_open_is_refused_and_the_open_run_still_ends(
    tmp_path: Path,
) -> None:
    """A nested entry would start a second run inside the first; its exit then
    closed a run that was still going. Refused, and the outer run is untouched."""
    db = tmp_path / "index.db"
    with OperationJournal(db, "prune") as journal:
        first = journal.op_id
        journal.step(target="K1", action="trash")
        with pytest.raises(RuntimeError, match="already open"):
            journal.__enter__()
        # Positive control: the open run goes on journalling under its own id.
        journal.outcome(journal.step(target="K2", action="trash"), "done")
        assert journal.op_id == first

    events = read_events(db)
    assert [e["event"] for e in events] == ["start", "step", "step", "outcome", "end"]
    assert {e["op_id"] for e in events} == {first}
    assert unfinished_operations(db) == []


def test_an_outcome_outside_a_run_is_refused(tmp_path: Path) -> None:
    """step() and outcome() both write into a run; outside one, neither has a
    start record to belong to, so neither is written."""
    db = tmp_path / "index.db"
    journal = OperationJournal(db, "repair")
    with journal:
        seq = journal.step(target="K1", action="rewrite")
        journal.outcome(seq, "done")  # positive control: inside the run
    with pytest.raises(RuntimeError, match=r"outcome\(\) outside a run"):
        journal.outcome(seq, "done")
    assert [e["event"] for e in read_events(db)] == ["start", "step", "outcome", "end"]


def test_a_journal_that_reused_an_op_id_still_reports_the_interrupted_later_run(
    tmp_path: Path,
) -> None:
    """Journals written before op_id was minted per run reuse one id across the
    runs of one object. The first run's end record must not close the second."""
    db = tmp_path / "index.db"
    lines = [
        {"event": "start", "op_id": "a" * 32, "command": "prune", "ts": "t1", "args": ""},
        {"event": "step", "op_id": "a" * 32, "command": "prune", "seq": 1, "target": "K1"},
        {"event": "end", "op_id": "a" * 32, "command": "prune", "steps": 1, "failed": None},
        {"event": "start", "op_id": "b" * 32, "command": "repair", "ts": "t2", "args": ""},
        {"event": "start", "op_id": "a" * 32, "command": "prune", "ts": "t3", "args": ""},
        {"event": "step", "op_id": "a" * 32, "command": "prune", "seq": 1, "target": "K2"},
    ]
    journal_path(db).write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")

    unfinished = unfinished_operations(db)
    # The later run is the newest, ahead of the repair it started after, and
    # counts only its own step.
    assert [(o["op_id"], o["started"], o["steps"], o["last_target"]) for o in unfinished] == [
        ("a" * 32, "t3", 1, "K2"),
        ("b" * 32, "t2", 0, None),
    ]

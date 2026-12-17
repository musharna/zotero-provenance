"""Invariants of the operation journal, checked over tables rather than examples.

hypothesis is not a dev dependency here, so these are table-driven: every
combination of a small alphabet of run shapes, every byte at which a record can
be torn, and a fixed table of hostile strings. Each table is small enough to be
exhaustive, which a sampled property is not.

The invariants:

  * a run appears in `unfinished_operations` if and only if it never reached
    `__exit__`, newest first, with its own step count and last target;
  * a record torn at ANY byte loses that record and nothing else, including
    the records appended after it;
  * whatever string a caller journals reads back unchanged, one line per record;
  * `seq` numbers a run's journalled steps 1..n and the end record counts them.
"""

from __future__ import annotations

import itertools
import os
import signal
import subprocess
import sys
from pathlib import Path

from conftest import PLUGIN_ROOT, clean_env
from zotero_capture.opjournal import (
    OperationJournal,
    journal_path,
    read_events,
    unfinished_operations,
)

# How a run can end. "killed" never reaches __exit__ (SIGKILL, power cut).
DONE, RAISED, KILLED = "done", "raised", "killed"


def _run(db: Path, index: int, how: str, n_steps: int) -> None:
    targets = [f"run{index}-step{s}" for s in range(n_steps)]
    journal = OperationJournal(db, f"cmd{index}")
    if how == KILLED:
        journal.__enter__()
        for t in targets:
            journal.step(target=t, action="trash")
        return
    try:
        with journal:
            for t in targets:
                journal.outcome(journal.step(target=t, action="trash"), "done")
            if how == RAISED:
                raise RuntimeError(f"run {index} failed")
    except RuntimeError:
        pass


SHAPES = list(itertools.product([DONE, RAISED, KILLED], [0, 1, 3]))


def test_exactly_the_killed_runs_are_unfinished_newest_first(tmp_path: Path) -> None:
    """Every sequence of three runs over every shape: 729 journals."""
    for case, runs in enumerate(itertools.product(SHAPES, repeat=3)):
        db = tmp_path / f"case{case}" / "index.db"
        for index, (how, n_steps) in enumerate(runs):
            _run(db, index, how, n_steps)

        expected = [
            {
                "command": f"cmd{index}",
                "steps": n_steps,
                "last_target": f"run{index}-step{n_steps - 1}" if n_steps else None,
            }
            for index, (how, n_steps) in enumerate(runs)
            if how == KILLED
        ][::-1]
        got = [
            {k: op[k] for k in ("command", "steps", "last_target")}
            for op in unfinished_operations(db)
        ]
        assert got == expected, runs

        # Every run that reached __exit__ has exactly one end record, and a
        # raised one names its exception; a clean one does not.
        ends = [e for e in read_events(db) if e["event"] == "end"]
        assert len(ends) == len({e["command"] for e in ends}), runs
        by_command = {e["command"]: e for e in ends}
        for index, (how, n_steps) in enumerate(runs):
            end = by_command.get(f"cmd{index}")
            if how == KILLED:
                assert end is None, runs
            else:
                assert end["steps"] == n_steps, runs
                assert (end["failed"] is not None) == (how == RAISED), runs


def _one_record_line(tmp_path: Path) -> bytes:
    scratch = tmp_path / "scratch.db"
    with OperationJournal(scratch, "prune") as journal:
        journal.step(target="K-torn", action="trash", before={"url": "https://x.test/\u00e9"})
    lines = journal_path(scratch).read_bytes().splitlines(keepends=True)
    return lines[1]  # the step record


def test_a_record_torn_at_any_byte_loses_only_itself(tmp_path: Path) -> None:
    line = _one_record_line(tmp_path)
    assert line.endswith(b"\n") and len(line) > 40

    # Every proper prefix: from one byte to the whole record minus its newline.
    for cut in range(1, len(line) - 1):
        db = tmp_path / f"cut{cut}" / "index.db"
        db.parent.mkdir()
        _run(db, 0, KILLED, 2)
        with journal_path(db).open("ab") as fh:
            fh.write(line[:cut])  # the kill landed here
        _run(db, 1, KILLED, 1)
        _run(db, 2, DONE, 1)

        open_ops = unfinished_operations(db)
        assert [op["command"] for op in open_ops] == ["cmd1", "cmd0"], (cut, open_ops)
        assert [op["steps"] for op in open_ops] == [1, 2], cut
        targets = [e.get("target") for e in read_events(db) if e["event"] == "step"]
        assert targets == ["run0-step0", "run0-step1", "run1-step0", "run2-step0"], cut


HOSTILE = [
    "",
    "plain",
    "\u00e9 \u00fc \u6f22\u5b57 \U0001f9ea",
    "line\nbreak",
    "carriage\rreturn",
    chr(0x2028) + chr(0x2029),  # str.splitlines splits on these
    "".join(map(chr, (0x85, 0x0B, 0x0C, 0x1C, 0x1D, 0x1E))),  # and on these
    chr(0) + "nul",
    chr(0xDCFF),  # lone surrogate, as surrogateescape produces
    '"}{"event": "end", "op_id": "forged"}',
    chr(0x202E) + "gpj.exe",  # right-to-left override
    "x" * 200_000,
]


def test_any_string_round_trips_one_record_per_line(tmp_path: Path) -> None:
    for case, value in enumerate(HOSTILE):
        db = tmp_path / f"case{case}" / "index.db"
        journal = OperationJournal(db, value, args=value)
        journal.__enter__()
        seq = journal.step(target=value, action=value, before={value: value})
        journal.outcome(seq, value, value)

        events = read_events(db)
        raw_lines = journal_path(db).read_bytes().split(b"\n")
        assert raw_lines[-1] == b"" and len(raw_lines) - 1 == len(events) == 3, case
        start, step, outcome = events
        assert start["args"] == value and start["command"] == value, case
        assert step["target"] == value and step["action"] == value, case
        assert step["before"] == {value: value}, case
        assert outcome["detail"] == value[:500] and outcome["state"] == value, case
        # A value shaped like a record is data inside one, never a record itself.
        open_ops = unfinished_operations(db)
        assert [(op["command"], op["last_target"]) for op in open_ops] == [(value, value)], case


def test_outcome_detail_is_capped_at_500_characters(tmp_path: Path) -> None:
    for length in (0, 1, 499, 500, 501, 10_000):
        db = tmp_path / f"len{length}" / "index.db"
        with OperationJournal(db, "prune") as journal:
            journal.outcome(journal.step(target="K", action="trash"), "failed", "\u00e9" * length)

        outcome = [e for e in read_events(db) if e["event"] == "outcome"][0]
        assert outcome["detail"] == "\u00e9" * min(length, 500), length


def test_seq_numbers_steps_one_to_n_and_the_end_counts_them(tmp_path: Path) -> None:
    for n_steps in (0, 1, 2, 7):
        db = tmp_path / f"n{n_steps}" / "index.db"
        with OperationJournal(db, "repair") as journal:
            returned = [journal.step(target=f"K{i}", action="rewrite") for i in range(n_steps)]

        events = read_events(db)
        assert returned == [e["seq"] for e in events if e["event"] == "step"]
        assert returned == list(range(1, n_steps + 1))
        end = [e for e in events if e["event"] == "end"]
        assert len(end) == 1 and end[0]["steps"] == n_steps and end[0]["failed"] is None
        assert {e["op_id"] for e in events} == {journal.op_id}


def test_an_absent_journal_has_no_events_and_no_open_runs(tmp_path: Path) -> None:
    db = tmp_path / "never-written" / "index.db"
    assert read_events(db) == []
    assert unfinished_operations(db) == []
    with OperationJournal(db, "prune"):  # positive control: the dir is created
        pass
    assert [e["event"] for e in read_events(db)] == ["start", "end"]


def test_the_journal_sits_beside_the_index() -> None:
    assert journal_path(Path("/s/url_index.db")) == Path("/s/url_index.db.operations.jsonl")
    assert journal_path(Path("rel/x")) == Path("rel/x.operations.jsonl")


# --- real processes ----------------------------------------------------------

_CHILD = r"""
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from zotero_capture.opjournal import OperationJournal, journal_path

db, command, torn = Path(sys.argv[2]), sys.argv[3], sys.argv[4] == "torn"
journal = OperationJournal(db, command)
journal.__enter__()
journal.step(target=command + "-K1", action="trash", before={"url": "https://x.test/"})
if torn:
    # a write the kill cut short
    fd = os.open(journal_path(db), os.O_WRONLY | os.O_APPEND)
    os.write(fd, b'{"event": "step", "seq": 2, "tar')
os.kill(os.getpid(), signal.SIGKILL)
"""


def test_a_sigkilled_run_after_a_torn_write_is_reported_by_the_health_check(
    tmp_path: Path,
) -> None:
    """Real processes, real SIGKILL, and the real health-check entry point: the
    path the torn-tail defect hid a second interrupted run on."""
    state = tmp_path / "state"
    state.mkdir()
    db = state / "url_index.db"
    scripts = str(PLUGIN_ROOT / "scripts")
    for command, torn in (("prune", "torn"), ("repair", "clean")):
        proc = subprocess.run(
            [sys.executable, "-c", _CHILD, scripts, str(db), command, torn],
            capture_output=True,
            timeout=60,
        )
        assert proc.returncode == -signal.SIGKILL, proc.stderr

    env = clean_env(state)
    env["PYTHONPATH"] = scripts + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "zotero_capture.health_cli"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    unfinished = [line for line in proc.stdout.splitlines() if "never finished" in line]
    assert len(unfinished) == 2, proc.stdout
    assert "`repair`" in unfinished[0] and "repair-K1" in unfinished[0], unfinished
    assert "`prune`" in unfinished[1] and "prune-K1" in unfinished[1], unfinished
    # a SIGKILLed process cannot leave an end record
    assert not [e for e in read_events(db) if e["event"] == "end"]

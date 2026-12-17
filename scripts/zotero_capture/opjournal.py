"""A record of what a maintenance run was doing, and where it stopped.

`retire` has journalled the rows it destroys since it was written, because
Zotero's trash restores an item but not its sighting history. Nothing else did.
That left two gaps, and they are not the same size:

  * `prune` trashes items with no record of which ones. Recoverable in practice —
    the items are in Zotero's trash — but "which of these did that run put here"
    is unanswerable, which is the question you have when a pass surprises you.

  * `repair` REWRITES a URL, on the Zotero item and on the index row, and the
    previous address is recorded nowhere. Not in a trash, not in a journal; it
    exists only in the in-memory plan and on stdout. A trashed item can be
    restored by a human who disagrees. An overwritten URL cannot, because
    nothing on disk remembers what it was.

  * And no run of any kind marked its own start or finish, so an interrupted
    pass — SIGTERM, a dropped connection, a laptop lid — left no way to ask
    where it got to. The counts printed at the end are the only record, and an
    interrupted run never prints them.

So this journals the BEFORE state of each step ahead of the mutation, and frames
each run with a start and an end. A run that started and never ended is exactly
an interrupted one; that is what `unfinished_operations` reads.

Append-only JSONL, one line per event, flushed per line. A journal that buffers
is a journal that loses precisely the tail you needed — the steps closest to the
interruption.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections import defaultdict
from pathlib import Path


def journal_path(db_path: Path) -> Path:
    """Beside the index, like the retire journal it generalises."""
    return db_path.with_name(f"{db_path.name}.operations.jsonl")


class OperationJournal:
    """One maintenance run. Use as a context manager so the end is not optional.

    The end record is written even when the body raises, with the exception
    named: a run that died is finished, and marking it unfinished forever would
    turn a real signal into permanent noise. Only a process that never got to
    run its handlers at all — SIGKILL, a power cut — leaves an open run, which
    is the case worth reporting.
    """

    def __init__(self, db_path: Path, command: str, *, args: str = "") -> None:
        self.path = journal_path(db_path)
        self.op_id = uuid.uuid4().hex
        self.command = command
        self.args = args
        self.seq = 0

    def _write(self, record: dict) -> None:
        record["op_id"] = self.op_id
        record["command"] = self.command
        record["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        line = (json.dumps(record) + "\n").encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a+b") as fh:
            # A run killed mid-write leaves a final line with no newline. Appended
            # straight after it, this record would share that line, parse as part
            # of the same torn record, and be skipped with it -- and when this is
            # a start record, the run it opens would be invisible if it, too,
            # were interrupted. Close the torn line first; only it is lost.
            if fh.seek(0, os.SEEK_END) > 0:
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    line = b"\n" + line
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())

    def __enter__(self) -> "OperationJournal":
        self._write({"event": "start", "args": self.args, "pid": os.getpid()})
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._write(
            {
                "event": "end",
                "steps": self.seq,
                "failed": None if exc_type is None else _describe(exc_type, exc),
            }
        )
        return False

    def step(self, *, target: str, action: str, before: dict | None = None) -> int:
        """Record a mutation BEFORE it happens, with what it is about to replace.

        `before` is the part that makes this a journal rather than a log. For a
        repair it carries the URL being overwritten, which exists nowhere else
        once the write lands.
        """
        # Counted only once written: a step whose record could not be written
        # (a `before` that is not JSON, a full disk) was never journalled, and
        # the end record's `steps` counts journalled steps.
        seq = self.seq + 1
        self._write(
            {
                "event": "step",
                "seq": seq,
                "target": target,
                "action": action,
                "before": before or {},
            }
        )
        self.seq = seq
        return seq

    def outcome(self, seq: int, state: str, detail: str = "") -> None:
        """Close one step: done, refused, or failed."""
        self._write({"event": "outcome", "seq": seq, "state": state, "detail": detail[:500]})


def _describe(exc_type: type[BaseException], exc: BaseException | None) -> str:
    """`Type: message`, even for an exception whose `__str__` raises.

    The end record must not depend on the body's exception being printable: if
    formatting it raised, no end record was written and the run read as
    interrupted forever.
    """
    try:
        message = str(exc)
    except Exception:
        message = "<exception str() failed>"
    return f"{exc_type.__name__}: {message}"


def read_events(db_path: Path) -> list[dict]:
    """Every record in the journal that is a JSON object, in the order written.

    An absent journal is an empty one. A journal that is there and cannot be
    read raises: an unreadable record of destructive runs is not a clean one.
    """
    try:
        text = journal_path(db_path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        # Checked by reading, not by `exists()` first: a journal rotated away
        # between the check and the read is absent, not an error.
        return []
    events: list[dict] = []
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            # A torn final line is what an interruption looks like. Skipping it
            # is right; treating the whole journal as unreadable is not.
            continue
        if isinstance(event, dict):
            # Anything else is not a record this module wrote. One bad line
            # is skipped; it must not take the readable ones with it.
            events.append(event)
    return events


def unfinished_operations(db_path: Path) -> list[dict]:
    """Runs that started and never ended, newest first.

    A run whose body raised still ends — with the exception recorded — so this
    reports only the ones that could not run their handlers at all.

    Newest means latest in the journal, which is append-only: the order runs
    started in. `ts` is local wall-clock time to the second, which steps back
    at a clock change and ties within a second, so it is reported, not sorted on.
    """
    by_op: dict[str, dict] = {}
    ended: set[str] = set()
    steps: dict[str, list[dict]] = defaultdict(list)
    for event in read_events(db_path):
        op_id = event.get("op_id")
        if not op_id or not isinstance(op_id, str):
            # Every op_id this module writes is a uuid hex string; anything
            # else is a damaged record, and an unhashable one would raise.
            continue
        if event.get("event") == "start":
            by_op[op_id] = event
        elif event.get("event") == "end":
            ended.add(op_id)
        elif event.get("event") == "step":
            steps[op_id].append(event)

    out = []
    for op_id, start in by_op.items():
        if op_id in ended:
            continue
        op_steps = steps.get(op_id, [])
        out.append(
            {
                "op_id": op_id,
                "command": start.get("command"),
                "started": start.get("ts"),
                "args": start.get("args", ""),
                "steps": len(op_steps),
                "last_target": op_steps[-1].get("target") if op_steps else None,
            }
        )
    # by_op is in insertion order, which is journal order.
    out.reverse()
    return out

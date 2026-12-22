"""The `retire_rows` CLI: what it prints, what it reads, and what it leaves open.

`tests/test_destructive_safety.py` covers the guards this script wires in (the
limit, the identity check, the held count). This file covers the script's own
code: the plan a person reads before saying --apply, the reader that feeds the
planner, and the connections the apply pass is handed.

Nothing here reaches Zotero or the network. `build_client` is replaced by a
fake whose only verb is `trash_item`, and the API base points at a closed port
in case anything slips past it.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path

import pytest

import retire_rows
from zotero_capture.retire import HARD, plan_retire
from zotero_capture.sqlite_cache import bind_identity, init_db
from zotero_capture.zotero_client import api_base

TEMPLATE = "https://files.rcsb.org/download/{ID}.pdb"
GOOD = "https://example.org.uk/real"


@pytest.fixture
def _creds(monkeypatch):
    monkeypatch.setenv("ZOTERO_API_KEY", "fake")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "0")
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "user")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "FAKE0000")
    # A closed port: if the fake client below were ever bypassed, the request
    # fails instead of reaching a real library.
    monkeypatch.setenv("ZOTERO_API_BASE", "http://127.0.0.1:9")


def _db(tmp_path: Path) -> Path:
    db = tmp_path / "idx.db"
    init_db(db)
    return db


def _insert(db: Path, url, key="K1", *, pending_key: str = "") -> None:
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO url_index"
            " (url_canonical, zotero_key, first_seen, last_seen, pending_key)"
            " VALUES (?, ?, '2026-01-01', '2026-01-01', ?)",
            (url, key, pending_key),
        )
        conn.commit()


def _insert_sql(db: Path, url_sql: str, key: str = "KBAD") -> None:
    """Insert a url_canonical written as an SQL expression, as another tool could."""
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
            f" VALUES ({url_sql}, ?, '2026-01-01', '2026-01-01')",
            (key,),
        )
        conn.commit()


def _urls(db: Path) -> list:
    with closing(sqlite3.connect(db)) as conn:
        conn.text_factory = bytes
        return [r[0] for r in conn.execute("SELECT url_canonical FROM url_index")]


class _FakeZotero:
    def __init__(self) -> None:
        self.trashed: list[tuple[str, str | None]] = []

    def trash_item(self, key: str, *, expect_url: str | None = None) -> bool:
        self.trashed.append((key, expect_url))
        return True


def _fake_client(monkeypatch) -> _FakeZotero:
    fake = _FakeZotero()
    monkeypatch.setattr(retire_rows, "build_client", lambda config, timeout: nullcontext(fake))
    return fake


def _bind(db: Path) -> None:
    bind_identity(
        db,
        api_origin=api_base(),
        library_type="user",
        library_id="0",
        collection_key="FAKE0000",
    )


# --- the plan is printed to a terminal --------------------------------------

# Every one of these is retired as HARD, so each lands in the plan a person
# reads before saying --apply. The first is a reason a row is retired at all
# ("control character, from pasted terminal output"); printing it verbatim
# hands that terminal output back to a terminal.
HOSTILE = [
    # Erase the line and return the cursor: the plan line vanishes on screen.
    ("https://\x1b[2K\r", "\\x1b"),
    # OSC 52: a write to the clipboard of whoever reads the plan.
    ("https://{x}\x1b]52;c;cm0gLXJmIH4=\x07", "\\x1b"),
    # RIGHT-TO-LEFT OVERRIDE: the URL reads differently from what is trashed.
    ("https://{x}.org/‮gpj.exe", "\\u202e"),
    # A line separator splits one planned row into what looks like two.
    ("https://{x}.org/a (no item)    https://example.org/", "\\u2028"),
]


@pytest.mark.parametrize(("url", "shown"), HOSTILE)
def test_the_plan_does_not_print_terminal_control_sequences(
    tmp_path: Path, capsys, _creds, url: str, shown: str
) -> None:
    """The dry run is the review step of a destructive tool.

    A URL holding ESC or a bidi override was printed raw, so the terminal
    obeyed it: a row could erase its own plan line, write the clipboard, or
    show a different address from the one --apply would trash. The plan must
    show what the row IS, not what it does to a terminal.
    """
    db = _db(tmp_path)
    _insert(db, url, "K1")
    assert plan_retire(retire_rows._read_rows(db))[0].tier == HARD, "positive control: planned"

    assert retire_rows.main(["--db-path", str(db)]) == 0
    out = capsys.readouterr().out

    assert "to retire:  1" in out, out  # positive control: the row is in the plan
    bad = [c for c in out if not (c.isprintable() or c == "\n")]
    assert bad == [], f"raw control characters reached the terminal: {bad!r}"
    assert shown in out, f"the escaped character is not visible in the plan: {out!r}"


def test_an_ordinary_non_ascii_url_is_printed_as_written(tmp_path: Path, capsys, _creds) -> None:
    """Positive control: escaping is for what a terminal obeys, not for non-ASCII.

    An IRI is a legitimate address; showing "\\u00fc" for "ü" would make the plan
    harder to read for exactly the rows that need reading.
    """
    db = _db(tmp_path)
    url = "https://{ID}.例え.jp/Über/naïve"
    _insert(db, url, "K1")

    assert retire_rows.main(["--db-path", str(db)]) == 0
    out = capsys.readouterr().out

    assert f"K1           {url}\n" in out, out


def test_a_hostile_zotero_key_is_escaped_too(tmp_path: Path, capsys, _creds) -> None:
    """The key column is read from the same index and printed on the same line."""
    db = _db(tmp_path)
    _insert(db, TEMPLATE, "K\x1b[8m")

    assert retire_rows.main(["--db-path", str(db)]) == 0
    out = capsys.readouterr().out

    assert "\x1b" not in out
    assert "K\\x1b[8m" in out, out


# --- one unreadable row must not take down the plan --------------------------


@pytest.mark.parametrize(
    "url_sql",
    [
        # Not UTF-8: sqlite3 raised OperationalError for the WHOLE result set.
        "CAST(X'68747470733A2F2F7B787DFF2E6F7267' AS TEXT)",
        # A BLOB: the planner was handed bytes and raised TypeError.
        "X'68747470733A2F2F7B787D2E6F7267'",
        # TEXT PRIMARY KEY admits NULL in SQLite: the planner was handed None.
        "NULL",
    ],
)
def test_one_unreadable_row_does_not_break_the_plan(
    tmp_path: Path, capsys, _creds, url_sql: str
) -> None:
    """The index is written by every session and readable by any tool.

    A single row this reader could not decode aborted the dry run and the apply
    alike, so no other row could be retired until someone found it by hand. The
    row is left alone -- a destructive tool does not act on what it cannot
    read -- and every other row is planned as usual.
    """
    db = _db(tmp_path)
    _insert(db, TEMPLATE, "K1")
    _insert(db, GOOD, "GOOD1")
    _insert_sql(db, url_sql)

    assert retire_rows.main(["--db-path", str(db)]) == 0
    out = capsys.readouterr().out

    assert "index rows: 3" in out, out
    assert "to retire:  1  (2 left alone)" in out, out  # positive control: TEMPLATE
    assert TEMPLATE in out
    assert "1 could not be read" in out, out
    assert len(_urls(db)) == 3, "a dry run changed the index"


def test_an_unreadable_row_is_not_touched_by_apply(tmp_path: Path, capsys, monkeypatch, _creds):
    db = _db(tmp_path)
    _bind(db)
    _insert(db, TEMPLATE, "K1")
    _insert_sql(db, "CAST(X'68747470733A2F2F7B787DFF2E6F7267' AS TEXT)", "KBAD")
    fake = _fake_client(monkeypatch)

    assert retire_rows.main(["--db-path", str(db), "--apply"]) == 0

    assert fake.trashed == [("K1", TEMPLATE)], "positive control: the readable row was retired"
    assert _urls(db) == [b"https://{x}\xff.org"], "the unreadable row was removed"


def test_a_row_whose_date_cannot_be_read_is_left_alone(tmp_path: Path, capsys, _creds) -> None:
    """The date decides whether repair or retire owns a row, so it must be readable too."""
    db = _db(tmp_path)
    _insert(db, "http://localhost:3000/a)", "KBAD")
    _insert(db, TEMPLATE, "K1")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE url_index SET first_seen = X'FF' WHERE zotero_key = 'KBAD'")
    conn.close()

    assert retire_rows.main(["--db-path", str(db), "--policy"]) == 0
    out = capsys.readouterr().out
    assert TEMPLATE in out  # positive control: a readable row is planned
    assert "localhost" not in out and "1 could not be read" in out, out


def test_read_rows_returns_the_columns_the_planner_needs(tmp_path: Path) -> None:
    """Positive control for the reader: an ordinary row comes back whole."""
    db = _db(tmp_path)
    _insert(db, TEMPLATE, "", pending_key="P1")

    assert retire_rows._read_rows(db) == [
        {
            "url_canonical": TEMPLATE,
            "zotero_key": "",
            "pending_key": "P1",
            "claimed_at": "",
            "first_seen": "2026-01-01",
        }
    ]


# --- connections handed to the apply pass ------------------------------------


def test_apply_closes_every_connection_it_opens(tmp_path: Path, monkeypatch, _creds) -> None:
    """`apply_retire` opens two connections per row from the factory it is given.

    A sqlite3 connection's `with` commits; it does not close. Every row once
    left two open handles behind for the garbage collector, each a
    ResourceWarning on 3.13. apply_retire now closes each one itself, so this
    holds whatever closing this script's factory does or does not do; the
    planned rows being gone is the positive control that the close did not
    cost the commit.
    """
    db = _db(tmp_path)
    _bind(db)
    _insert(db, TEMPLATE, "K1")
    _insert(db, "https://atted.jp/api/coex/Ath-u/{locus}/{top_n", "K2")
    _insert(db, GOOD, "GOOD1")
    fake = _fake_client(monkeypatch)

    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def tracking(*a, **k):
        conn = real_connect(*a, **k)
        opened.append(conn)  # holding it keeps the GC from closing it for us
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracking)

    assert retire_rows.main(["--db-path", str(db), "--apply"]) == 0

    assert sorted(k for k, _ in fake.trashed) == ["K1", "K2"], "positive control: applied"
    assert _urls(db) == [GOOD.encode()], "positive control: the planned rows were dropped"

    def is_open(conn: sqlite3.Connection) -> bool:
        try:
            conn.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            return False
        return True

    left_open = [c for c in opened if is_open(c)]
    assert left_open == [], f"{len(left_open)} of {len(opened)} connections were never closed"


def test_one_failing_trash_does_not_stop_the_rest(tmp_path: Path, monkeypatch, capsys, _creds):
    """A Zotero error on one row is that row's failure, reported in the exit code."""
    db = _db(tmp_path)
    _bind(db)
    _insert(db, TEMPLATE, "K1")
    _insert(db, "https://atted.jp/api/coex/Ath-u/{locus}/{top_n", "K2")
    fake = _fake_client(monkeypatch)
    real_trash = fake.trash_item

    def trash_item(key, *, expect_url=None):
        if key == "K1":
            raise RuntimeError("HTTP 503")
        return real_trash(key, expect_url=expect_url)

    fake.trash_item = trash_item

    assert retire_rows.main(["--db-path", str(db), "--apply"]) == 1
    out = capsys.readouterr().out

    assert "trashed 1," in out and "failed 1" in out, out
    assert [k for k, _ in fake.trashed] == ["K2"], "positive control: the other row was retired"
    assert _urls(db) == [TEMPLATE.encode()], "the failed row must stay indexed"


# --- invariants over many index shapes (table-driven; hypothesis is not a dev
# dependency, and adding it would touch the lockfile) --------------------------

# One row of each kind the reader and planner distinguish.
KINDS = {
    "hard": [
        "https://files.rcsb.org/download/{ID}.pdb",
        "https://atted.jp/api/coex/Ath-u/{locus}/{top_n",
        "https://ftp.ebi.ac.uk/pub/${VERSION}/x.tar.gz",
        "https://\x1b[0m",
        "https://{x}.org/‮gpj.exe",
    ],
    "policy": [
        "http://localhost:8080/x",
        "https://printer.local/manual",
        "http://expyuzz4wqqyqhjn.onion/about",
    ],
    "good": [GOOD, "https://example.org.uk/über", "https://doi.org/10.1000/182"],
}


def _shape(seed: int) -> list[tuple[str, str, str]]:
    """A deterministic index: (kind, url, key) rows, keys sometimes empty or pending."""
    import random

    rnd = random.Random(seed)
    rows = []
    for kind, urls in KINDS.items():
        for url in rnd.sample(urls, rnd.randint(0, len(urls))):
            key = rnd.choice(["K", "", "pending"])
            rows.append((kind, url, key))
    rnd.shuffle(rows)
    return rows


def _load(db: Path, shape) -> None:
    for i, (_kind, url, key) in enumerate(shape):
        if key == "pending":
            _insert(db, url, "", pending_key=f"P{i}")
        else:
            _insert(db, url, f"{key}{i}" if key else "")


def _summary(out: str) -> dict:
    lines = out.splitlines()
    total = int(next(ln for ln in lines if ln.startswith("index rows:")).split()[2])
    head = next(ln for ln in lines if ln.startswith("to retire:")).split()
    held = [ln for ln in lines if "more are policy exclusions" in ln]
    reasons = {}
    i = lines.index(next(ln for ln in lines if ln.startswith("to retire:"))) + 1
    while i < len(lines) and lines[i].startswith("  ") and lines[i].split()[0].isdigit():
        n, reason = lines[i].strip().split(None, 1)
        reasons[reason] = int(n)
        i += 1
    listed = {}
    for ln in lines:
        if ln.startswith("-- "):
            current = ln[3:]
            listed[current] = 0
        elif ln.startswith("  ") and listed and not ln.strip().split()[0].isdigit():
            listed[current] += 1
    return {
        "total": total,
        "retire": int(head[2]),
        "left": int(head[3].lstrip("(")),
        "held": int(held[0].split()[0].lstrip("(")) if held else 0,
        "reasons": reasons,
        "listed": listed,
    }


SEEDS = range(24)
LIMITS = [None, 0, 1, 2, 100]


def test_dry_run_invariants(tmp_path: Path, capsys, _creds) -> None:
    """For every index shape, flag and limit:

    - the dry run changes no row;
    - retired + left alone == index rows, and the per-reason counts and listed
      lines both add up to the retired count;
    - the retired count is the plan capped by --limit, never more;
    - the held count is about the plan, the same whatever --limit is;
    - every printed character is printable;
    - a pending claim and a good row are never listed.

    The seeds loop inside one test rather than parametrizing it: the README
    states the suite's size, and 24 ids for one invariant would move it.
    """
    for seed in SEEDS:
        _dry_run_invariants_hold(tmp_path / f"s{seed}", capsys, seed)


def _dry_run_invariants_hold(tmp_path: Path, capsys, seed: int) -> None:
    tmp_path.mkdir()
    db = _db(tmp_path)
    shape = _shape(seed)
    _load(db, shape)
    before = _urls(db)
    rows = retire_rows._read_rows(db)
    hard = len(plan_retire(rows))
    every = len(plan_retire(rows, include_policy=True))
    never = [url for kind, url, key in shape if kind == "good" or key == "pending"]

    for policy in (False, True):
        for limit in LIMITS:
            argv = ["--db-path", str(db)] + (["--policy"] if policy else [])
            argv += [] if limit is None else ["--limit", str(limit)]
            assert retire_rows.main(argv) == 0
            out = capsys.readouterr().out
            got = _summary(out)
            planned = every if policy else hard
            want = planned if limit is None else min(limit, planned)

            argv = [seed, *argv]  # name the shape in every failure message
            assert got["total"] == len(shape), (argv, out)
            assert got["retire"] == want, (argv, out)
            assert got["retire"] + got["left"] == got["total"], (argv, out)
            assert sum(got["reasons"].values()) == want, (argv, out)
            assert got["listed"] == got["reasons"], (argv, out)
            assert got["held"] == (0 if policy else every - hard), (argv, out)
            assert all(c.isprintable() or c == "\n" for c in out), (argv, out)
            for url in never:
                assert f" {retire_rows._shown(url)}\n" not in out, (argv, url, out)
            assert _urls(db) == before, f"a dry run changed the index: {argv}"


def test_apply_touches_only_the_planned_rows(tmp_path: Path, monkeypatch, capsys, _creds):
    """Applied, exactly the (capped) plan is retired: every keyed step trashed
    with the URL it was judged for, every other row still indexed."""
    for seed in range(0, 24, 3):
        for limit in (None, 1):
            _apply_touches_only_the_plan(tmp_path / f"s{seed}-{limit}", monkeypatch, seed, limit)
            capsys.readouterr()


def _apply_touches_only_the_plan(tmp_path: Path, monkeypatch, seed: int, limit) -> None:
    tmp_path.mkdir()
    db = _db(tmp_path)
    _bind(db)
    _load(db, _shape(seed))
    before = set(_urls(db))
    steps = plan_retire(retire_rows._read_rows(db))
    if limit is not None:
        steps = steps[:limit]
    fake = _fake_client(monkeypatch)

    argv = ["--db-path", str(db), "--apply"] + ([] if limit is None else ["--limit", str(limit)])
    assert retire_rows.main(argv) == 0, (seed, limit)

    assert fake.trashed == [(s.zotero_key, s.url) for s in steps if s.zotero_key], (seed, limit)
    assert set(_urls(db)) == before - {s.url.encode() for s in steps}, (seed, limit)


SHOWN = [
    ("", ""),
    ("https://example.org/a b", "https://example.org/a b"),
    ("https://例え.jp/Über", "https://例え.jp/Über"),
    ("\x00\x1f\x7f", "\\x00\\x1f\\x7f"),
    ("\x85\x9f", "\\x85\\x9f"),  # C1, NEL included
    ("\t\n\r", "\\t\\n\\r"),
    ("​‎‮⁦", "\\u200b\\u200e\\u202e\\u2066"),  # Cf: zero-width, bidi
    ("  ", "\\u2028\\u2029"),
    ("\ud800", "\\ud800"),  # a lone surrogate would not even encode to UTF-8
    ("\U000e0001", "\\U000e0001"),  # a tag character
    ("a\\x1b", "a\\x1b"),  # a literal backslash is printable and left as written
]


@pytest.mark.parametrize(("raw", "want"), SHOWN)
def test_shown_escapes_exactly_what_a_terminal_would_obey(raw: str, want: str) -> None:
    got = retire_rows._shown(raw)
    assert got == want
    assert got.isprintable()
    got.encode("utf-8")  # always writable: a lone surrogate would raise here
    assert retire_rows._shown(got) == got, "escaping must be idempotent on its output"


def test_the_script_runs_as_a_program(tmp_path: Path) -> None:
    """Real execution: the shim's own entry point, its stdout a real pipe.

    The tests above call main() in-process with pytest's capture; this runs
    `python scripts/retire_rows.py` the way the README says to, against a temp
    index and a closed API port, and reads what a terminal would receive.
    """
    import os
    import subprocess
    import sys

    db = _db(tmp_path)
    _insert(db, "https://\x1b[2K\r", "K1")
    _insert(db, GOOD, "GOOD1")
    script = Path(retire_rows.__file__)
    env = {
        **os.environ,
        "ZOTERO_API_KEY": "fake",
        "ZOTERO_LIBRARY_ID": "0",
        "ZOTERO_LIBRARY_TYPE": "user",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "FAKE0000",
        "ZOTERO_API_BASE": "http://127.0.0.1:9",
    }
    done = subprocess.run(
        [sys.executable, str(script), "--db-path", str(db)],
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert b"to retire:  1  (1 left alone)" in done.stdout, done.stdout  # positive control
    assert b"\x1b" not in done.stdout and b"\r" not in done.stdout, done.stdout
    assert b"K1           https://\\x1b[2K\\r\n" in done.stdout, done.stdout

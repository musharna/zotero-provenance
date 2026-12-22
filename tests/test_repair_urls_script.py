"""`scripts/repair_urls.py`, the CLI in front of the repair pass.

The dry run is the review step for a pass that rewrites and trashes items in a
person's library, so what it prints is the thing a person approves. These tests
hold that printout to the rows actually planned, and drive `--apply` through a
fake client: no test here reaches a Zotero API or the network.
"""

from __future__ import annotations

import io
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

import repair_urls
from zotero_capture.repair import plan_repair
from zotero_capture.sqlite_cache import bind_identity, init_db

CLEAN = "https://example.org/fine"
BOLD = "https://example.org/bold**"


@pytest.fixture
def _creds(monkeypatch):
    monkeypatch.setenv("ZOTERO_API_KEY", "fake")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "0")
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "user")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "FAKE0000")
    # Unroutable, and never dialled: build_client is replaced wherever --apply
    # gets as far as building one. Set so the identity check reads a known origin.
    monkeypatch.setenv("ZOTERO_API_BASE", "http://127.0.0.1:9")


def _index(tmp_path: Path, rows: list[tuple[str, str]]) -> Path:
    db = tmp_path / "idx.db"
    init_db(db)
    with closing(sqlite3.connect(db)) as conn:
        for url, key in rows:
            conn.execute(
                "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
                " VALUES (?, ?, '2026-01-01', '2026-01-01')",
                (url, key),
            )
        conn.commit()
    return db


def _bind(db: Path, collection: str = "FAKE0000") -> None:
    bind_identity(
        db,
        api_origin="http://127.0.0.1:9",
        library_type="user",
        library_id="0",
        collection_key=collection,
    )


def _snapshot(db: Path) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute("SELECT * FROM url_index ORDER BY url_canonical").fetchall()


# --- the printed plan is the plan, and nothing a row smuggles in --------------


def test_a_stored_control_sequence_cannot_rewrite_the_printed_plan(
    tmp_path: Path, capsys, _creds
) -> None:
    """Rows reach this index with terminal escapes in them; repair.py says so.

    Printed raw, a row ending "\\r\\x1b[2K" returns to the start of its own line
    and erases it, then prints whatever it carries -- here a forged, harmless
    looking SKIP. The person reviewing the dry run before `--apply` is shown a
    plan that is not the plan.
    """
    forged = "https://evil.example/*\r\x1b[2K  SKIP    https://harmless.example/"
    ansi = "https://example.org/y\x1b[0m"
    bidi = "https://example.org/\u202eevil**"
    db = _index(tmp_path, [(CLEAN, "K0"), (BOLD, "K1"), (forged, "K2"), (ansi, "K3"), (bidi, "K4")])

    assert repair_urls.main(["--db-path", str(db)]) == 0
    out = capsys.readouterr().out

    for ch in ("\x1b", "\r", "\u202e"):
        assert ch not in out, f"{ch!r} reached the terminal: {out!r}"
    # Positive controls: the rows are still listed, legibly, and an ordinary
    # URL is printed exactly as stored.
    assert "  REWRITE https://example.org/bold**\n          -> https://example.org/bold\n" in out
    assert r"https://evil.example/*\r\x1b[2K  SKIP    https://harmless.example/" in out
    assert r"https://example.org/y\x1b[0m" in out
    assert "https://example.org/\\u202eevil**" in out


def test_a_url_stdout_cannot_encode_does_not_end_the_listing(
    tmp_path: Path, monkeypatch, _creds
) -> None:
    """`print` raised UnicodeEncodeError on the first such row and the run died.

    One stored URL with a character the output encoding lacks (a redirect to a
    file under a non-UTF-8 locale, a Windows code page) took the whole plan
    down with it, and every row after it went unlisted.
    """
    db = _index(tmp_path, [("https://example.org/caf\u00e9**", "K1"), (BOLD, "K2")])
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="ascii", newline="\n")
    monkeypatch.setattr(sys, "stdout", out)

    rc = repair_urls.main(["--db-path", str(db)])

    out.flush()
    text = raw.getvalue().decode("ascii")
    assert rc == 0, text
    assert r"https://example.org/caf\xe9**" in text, text
    # Positive control: the row after it is still listed, verbatim.
    assert "  REWRITE https://example.org/bold**\n" in text, text


def test_a_printable_non_ascii_url_is_shown_as_stored_on_a_utf8_terminal(
    tmp_path: Path, capsys, _creds
) -> None:
    """Positive control for the two above: escaping must not mangle real text."""
    url = "https://example.org/caf\u00e9/\u65e5\u672c**"
    db = _index(tmp_path, [(url, "K1")])

    assert repair_urls.main(["--db-path", str(db)]) == 0

    assert f"  REWRITE {url}\n" in capsys.readouterr().out


# --- --apply: the identity gate and the wiring into apply_repair --------------


class _FakeZotero:
    """Just enough of ZoteroClient for a rewrite and a merge."""

    def __init__(self, items: dict[str, str]) -> None:
        self.items = dict(items)
        self.trashed: list[str] = []
        self.tagged: list[tuple[str, list[str]]] = []
        self.closed = False

    def __enter__(self) -> "_FakeZotero":
        return self

    def __exit__(self, *exc: object) -> None:
        self.closed = True

    def _patch_item_url(self, key: str, url: str, *, expect_url: str | None = None) -> bool:
        if key not in self.items or self.items[key] != expect_url:
            return False
        self.items[key] = url
        return True

    def item_exists(self, key: str) -> bool:
        return key in self.items

    def get_item_tags(self, key: str) -> list[str]:
        return ["context:p"]

    def trash_item(self, key: str, *, expect_url: str | None = None) -> bool:
        if self.items.get(key) != expect_url:
            return False
        self.trashed.append(key)
        return True

    def add_tags(self, key: str, tags: list[str]) -> None:
        self.tagged.append((key, tags))


def _client(monkeypatch, fake: _FakeZotero) -> list[float | None]:
    timeouts: list[float | None] = []

    def build(config, *, timeout=None):
        timeouts.append(timeout)
        return fake

    monkeypatch.setattr(repair_urls, "build_client", build)
    return timeouts


def test_apply_refuses_an_index_bound_to_another_collection(
    tmp_path: Path, capsys, monkeypatch, _creds
) -> None:
    db = _index(tmp_path, [(BOLD, "K1")])
    _bind(db, collection="OTHERKEY")
    before = _snapshot(db)
    fake = _FakeZotero({"K1": BOLD})
    timeouts = _client(monkeypatch, fake)

    rc = repair_urls.main(["--db-path", str(db), "--apply"])

    assert rc == 2
    assert "refusing to apply" in capsys.readouterr().err
    assert timeouts == [], "a client was built for an index this tool refused"
    assert fake.items == {"K1": BOLD}
    assert _snapshot(db) == before


def test_apply_carries_out_a_rewrite_and_a_merge(
    tmp_path: Path, capsys, monkeypatch, _creds
) -> None:
    """Positive control for the gate: a matching index is repaired, end to end."""
    db = _index(
        tmp_path,
        [(BOLD, "K1"), ("https://example.org/dup**", "K2"), ("https://example.org/dup", "K3")],
    )
    _bind(db)
    fake = _FakeZotero({"K1": BOLD, "K2": "https://example.org/dup**", "K3": "x"})
    timeouts = _client(monkeypatch, fake)

    rc = repair_urls.main(["--db-path", str(db), "--apply"])

    out = capsys.readouterr().out
    assert rc == 0, out
    assert "applied: {'rewrite': 1, 'merge': 1, 'skip': 0, 'failed': 0}" in out
    assert timeouts == [30.0]
    assert fake.closed, "the client was not closed"
    assert fake.items["K1"] == "https://example.org/bold"
    assert fake.trashed == ["K2"]
    assert fake.tagged == [("K3", ["context:p"])]
    assert [r[0] for r in _snapshot(db)] == ["https://example.org/bold", "https://example.org/dup"]


def test_apply_exits_nonzero_when_a_step_fails(tmp_path: Path, capsys, monkeypatch, _creds) -> None:
    db = _index(tmp_path, [(BOLD, "K1"), ("https://example.org/other**", "K2")])
    _bind(db)

    class _Breaks(_FakeZotero):
        def _patch_item_url(self, key, url, *, expect_url=None):
            if key == "K1":
                raise RuntimeError("503 from the API")
            return super()._patch_item_url(key, url, expect_url=expect_url)

    fake = _Breaks({"K1": BOLD, "K2": "https://example.org/other**"})
    _client(monkeypatch, fake)

    rc = repair_urls.main(["--db-path", str(db), "--apply"])

    assert rc == 1
    # The failure is scoped to its row: the next one is still repaired.
    assert fake.items["K2"] == "https://example.org/other"
    assert "'rewrite': 1" in capsys.readouterr().out


# --- invariants of the dry run, table-driven -----------------------------------
#
# hypothesis is not a dev dependency of this repo, so the invariants are held
# over tables chosen to reach every branch of the planner and the printer.

TABLES: dict[str, list[tuple[str, str]]] = {
    "empty": [],
    "clean only": [(CLEAN, "K0")],
    "rewrite": [(BOLD, "K1")],
    "merge": [("https://example.org/m**", "K1"), ("https://example.org/m", "K2")],
    "wildcard skip": [("https://*.example.org/*", "K1")],
    "claim never completed": [("https://example.org/c**", "")],
    "two rows, one target": [("https://example.org/t**", "K1"), ("https://example.org/t***", "K2")],
    "control characters": [
        ("https://example.org/a\x1b[31m**", "K1"),
        ("https://e.example/*\r\n\t\x00\x7f\x85", "K2"),
    ],
    "unicode": [("https://example.org/\u00e9\u65e5**", "K1"), ("https://\u00e9.example/*", "K2")],
    "large": [(f"https://example.org/p{i}**", f"K{i}") for i in range(500)]
    + [(f"https://example.org/q{i}", f"Q{i}") for i in range(500)],
}
LIMITS = [None, 0, 1, 2, 10**6]


@pytest.mark.parametrize("limit", LIMITS, ids=lambda v: f"limit={v}")
@pytest.mark.parametrize("name", list(TABLES))
def test_dry_run_invariants(tmp_path: Path, capsys, _creds, name: str, limit) -> None:
    rows = TABLES[name]
    db = _index(tmp_path, rows)
    before = _snapshot(db)
    planned = plan_repair(
        [{"url_canonical": u, "zotero_key": k, "first_seen": "2026-08-01"} for u, k in rows]
    )
    expected = planned if limit is None else planned[:limit]
    argv = ["--db-path", str(db)] + ([] if limit is None else ["--limit", str(limit)])

    assert repair_urls.main(argv) == 0
    out = capsys.readouterr().out

    # 1. A dry run changes nothing.
    assert _snapshot(db) == before
    lines = out.split("\n")
    # 2. Every line is inert: nothing in it can move the cursor or reorder text.
    assert all(line.isprintable() for line in lines), [x for x in lines if not x.isprintable()]
    # 3. The header counts the index and the steps it goes on to list.
    assert lines[0] == f"index rows: {len(rows)}"
    counts = {line.split()[0]: int(line.split()[1]) for line in lines[1:4]}
    assert counts == {a: sum(s.action == a for s in expected) for a in ("rewrite", "merge", "skip")}
    # 4. One listed step per planned step, in plan order, and no more.
    words = [line.split()[:1] for line in lines[4:]]
    listed = [w[0] for w in words if w and w[0] in ("REWRITE", "MERGE", "SKIP")]
    assert listed == [s.action.upper() for s in expected]
    assert out.endswith("Dry run. Nothing was changed. Re-run with --apply to carry this out.\n")


# --- _shown, the one place a stored string becomes terminal output ------------


def test_shown_leaves_every_printable_character_alone_and_escapes_the_rest() -> None:
    """Exhaustive over the code space: the table IS every character."""
    for cp in range(0x110000):
        ch = chr(cp)
        got = repair_urls._shown(ch, "utf-8")
        assert got.isprintable(), (hex(cp), got)
        if ch.isprintable():
            assert got == ch, hex(cp)
        else:
            assert got.startswith("\\") and got.isascii(), (hex(cp), got)


@pytest.mark.parametrize("encoding", ["ascii", "latin-1", "cp1252", "utf-8"])
def test_shown_is_always_encodable_in_the_stream_encoding(encoding: str) -> None:
    text = "https://ex.org/caf\u00e9/\u65e5/\U0001f600/\u20ac/\x1b[0m\ud800"
    got = repair_urls._shown(text, encoding)
    got.encode(encoding)  # raises if not
    assert got.isprintable()
    assert got.startswith("https://ex.org/caf")  # positive control: the URL survives


def test_the_real_script_prints_an_inert_plan_to_a_non_utf8_pipe(tmp_path: Path) -> None:
    """The CLI boundary, driven for real: a process, a pipe, a stream encoding."""
    import subprocess

    from conftest import PLUGIN_ROOT, clean_env

    db = _index(tmp_path, [(BOLD, "K1"), ("https://example.org/café\x1b[2K**", "K2")])
    env = clean_env(tmp_path / "state")
    env.update(
        ZOTERO_API_KEY="fake",
        ZOTERO_LIBRARY_ID="0",
        ZOTERO_WEBSOURCES_COLLECTION_KEY="FAKE0000",
        PYTHONIOENCODING="ascii",
    )
    proc = subprocess.run(
        [sys.executable, str(PLUGIN_ROOT / "scripts" / "repair_urls.py"), "--db-path", str(db)],
        env=env,
        capture_output=True,
        timeout=60,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    assert b"\x1b" not in proc.stdout
    assert b"https://example.org/caf\\xe9\\x1b[2K**" in proc.stdout
    assert b"  REWRITE https://example.org/bold**\n" in proc.stdout  # positive control

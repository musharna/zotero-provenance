"""A correctness review of repair.py: each defect below was seen failing first.

Every Zotero call is a fake that records what it was asked; every index is a
real SQLite file built by `init_db`, because the merge and rewrite paths are
SQL and a fixture standing in for the database could not fail on the SQL.
"""

from __future__ import annotations

import itertools
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from zotero_capture.opjournal import OperationJournal, read_events, unfinished_operations
from zotero_capture.repair import (
    RepairStep,
    apply_repair,
    correct_url,
    plan_repair,
    repaired_url,
)
from zotero_capture.retire import classify
from zotero_capture.sqlite_cache import init_db, lookup_url, peek_pending_tags, queue_pending_tags
from zotero_capture.url_processing import canonicalize, is_storable_url, split_url, strip_ansi
from zotero_capture.zotero_client import ZoteroError

# Real, resolvable-looking hosts. A reserved name such as h.example would be
# retired as "a name the standards reserve" whatever repair decided, which
# would hide the hand-off between the two passes that the first test is about.
NATURE = "https://www.nature.com/articles/s41586-020-2012-7"
CRAN = "https://cloud.r-project.org"


def _connect(path: Path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _closing_connect(path: Path):
    """What scripts/repair_urls.py passes: a connection closed on exit."""
    return closing(_connect(path))


def _index(tmp_path: Path, rows) -> Path:
    db = tmp_path / "index.db"
    init_db(db)
    with closing(_connect(db)) as conn:
        for url, key in rows:
            conn.execute(
                "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
                " VALUES (?, ?, '2026-01-01', '2026-01-02')",
                (url, key),
            )
    return db


def _rows(db: Path) -> list[dict]:
    with closing(_connect(db)) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM url_index")]


def _index_contents(db: Path) -> dict[str, str]:
    return {r["url_canonical"]: r["zotero_key"] for r in _rows(db)}


class _Library:
    """A Zotero stand-in that holds item URLs, so both stores can be compared.

    Every write honours `expect_url` the way the real client does: an item that
    is no longer at the URL the caller decided on is refused, not written.
    """

    def __init__(self, items: dict[str, str]) -> None:
        self.urls = dict(items)
        self.trashed: list[str] = []
        self.tags: dict[str, list[str]] = {}

    def _patch_item_url(self, key, url, *, expect_url=None):
        if key not in self.urls or key in self.trashed:
            return False
        if expect_url is not None and self.urls[key] != expect_url:
            return False
        self.urls[key] = url
        return True

    def item_exists(self, key):
        return key in self.urls and key not in self.trashed

    def get_item_tags(self, key):
        return ["project:x"]

    def add_tags(self, key, tags, **kw):
        self.tags.setdefault(key, []).extend(tags)
        return True

    def trash_item(self, key, *, expect_url=None):
        if key not in self.urls:
            return False
        if expect_url is not None and self.urls[key] != expect_url:
            return False
        self.trashed.append(key)
        return True


# --- 1. a tail AFTER the emphasis was read as a wildcard ----------------------


@pytest.mark.parametrize(
    "damaged, recovered",
    [
        # An unpadded table cell around a bold link: `|**[x](url)**|`.
        (NATURE + "**|", NATURE),
        (NATURE + ")**|", NATURE),
        # Bold text copied out of a terminal, colour reset and all.
        (NATURE + "**\x1b[0m", NATURE),
        # A bold URL on a shell line that continues.
        (CRAN + "**\\", CRAN),
    ],
)
def test_a_tail_after_the_bold_run_is_repaired_not_retired(damaged, recovered):
    """The bold run was stripped only when it was the LAST thing in the string.

    With a pipe, a backslash or an escape after it, the "**" survived, the row
    read as a wildcard, and plan_repair() reported it as "not a URL": the pipe
    rows then sat in the library for good, repaired by neither pass. Worse,
    retire asks repaired_url() first and, hearing "nothing to recover", judged
    the escape and backslash rows on their own and called them HARD junk -- "a
    control character", "not a hostname" -- so a bare `retire --apply` trashed
    a source whose address was sitting in plain sight. The docstring's own rule, that the order of the
    strips is what caused the damage, applied here too and was not followed.
    """
    assert repaired_url(damaged) == recovered
    steps = plan_repair(
        [{"url_canonical": damaged, "zotero_key": "K1", "first_seen": "2026-08-01"}]
    )
    assert [(s.action, s.corrected) for s in steps] == [("rewrite", recovered)]
    assert classify(damaged) == ("", ""), "retire must leave a repairable row to repair"

    # Positive controls in the same test: a real wildcard with the same tail is
    # still refused, and the address once repaired is left alone.
    wildcard = "https://lepanthes.example/lepanthes*.htm|"
    assert plan_repair([{"url_canonical": wildcard, "zotero_key": "K2"}])[0].action == "skip"
    assert repaired_url(recovered) == ""


def test_a_bold_run_uncovered_by_canonicalizing_is_stripped_too():
    """ ".../p**/**": the first pass strips "**", canonicalizing drops the slash,
    and that uncovers another "**". Stopping after one pass stored "…/p**",
    which the next run would have "repaired" again."""
    assert correct_url(NATURE + "**/**") == NATURE
    assert correct_url(NATURE + "/**") == NATURE  # positive control: one pass


# --- 2. two damaged rows with one correction were both rewrites ---------------


def test_two_damaged_rows_for_one_address_rewrite_once_and_merge_once(tmp_path):
    """Both were planned as rewrites, because `known` held only the stored URLs.

    The second rewrite then moved its ZOTERO item to the corrected URL and hit
    the index's primary key -- the first rewrite had taken it -- so the pass
    counted a failure with the library and the index disagreeing about that
    item. Every later run then planned a merge whose compare-and-swap refused,
    because the item no longer held the URL the index said it did: stuck.
    """
    a, b = NATURE + "**", NATURE + "|"
    other = CRAN + "**"
    db = _index(tmp_path, [(a, "KA"), (b, "KB"), (other, "KC")])
    lib = _Library({"KA": a, "KB": b, "KC": other})

    steps = plan_repair(_rows(db))
    by_url = {s.url: s.action for s in steps}
    assert sorted(by_url[u] for u in (a, b)) == ["merge", "rewrite"]
    assert by_url[other] == "rewrite", "positive control: an unrelated row still rewrites"

    counts = apply_repair(steps, db_path=db, zotero=lib, connect=_closing_connect)

    assert counts == {"rewrite": 2, "merge": 1, "skip": 0, "failed": 0}
    index = _index_contents(db)
    assert set(index) == {NATURE, CRAN}
    # Both stores agree: every live item sits at the URL its index row names.
    for url, key in index.items():
        assert lib.urls[key] == url and key not in lib.trashed
    (loser,) = lib.trashed
    assert lib.urls[loser] in (a, b), "the merged duplicate was trashed, not rewritten"
    assert unfinished_operations(db) == []


# --- 3. the journal's end record hid an exception that ended the run ----------


class _Interrupting(_Library):
    def trash_item(self, key, *, expect_url=None):
        raise KeyboardInterrupt


def test_an_interrupted_repair_says_so_in_its_journal(tmp_path):
    """apply_repair() closed the journal it owned with `__exit__(None, None, None)`
    from a `finally`, so a run that Ctrl-C or a SystemExit ended wrote the same
    end record as a clean one. OperationJournal promises the opposite: "The end
    record is written even when the body raises, with the exception named"."""
    db = _index(tmp_path, [(NATURE + "**", "KA"), (NATURE, "KB")])
    lib = _Interrupting({"KA": NATURE + "**", "KB": NATURE})

    with pytest.raises(KeyboardInterrupt):
        apply_repair(plan_repair(_rows(db)), db_path=db, zotero=lib, connect=_closing_connect)

    (end,) = [e for e in read_events(db) if e["event"] == "end"]
    assert end["failed"] is not None and end["failed"].startswith("KeyboardInterrupt")


def test_a_clean_repair_run_ends_with_no_failure_recorded(tmp_path):
    """Positive control for the test above."""
    db = _index(tmp_path, [(NATURE + "**", "KA")])
    lib = _Library({"KA": NATURE + "**"})
    apply_repair(plan_repair(_rows(db)), db_path=db, zotero=lib, connect=_closing_connect)
    (end,) = [e for e in read_events(db) if e["event"] == "end"]
    assert end["failed"] is None
    assert end["steps"] == 1


# --- 4. one row with no URL in it ended the whole plan ------------------------


@pytest.mark.parametrize("stored", [None, b"https://www.nature.com/x**"])
def test_a_row_with_no_text_url_is_skipped_not_fatal(tmp_path, stored):
    """`url_canonical TEXT PRIMARY KEY` is not NOT NULL -- SQLite lets a
    non-integer primary key hold NULL -- and a BLOB keeps its type under TEXT
    affinity. Either one raised TypeError out of plan_repair(), so one bad row
    cost the plan for all ~4,900."""
    db = _index(tmp_path, [(NATURE + "**", "KA")])
    with closing(_connect(db)) as conn:
        conn.execute(
            "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
            " VALUES (?, 'KN', '2026-01-01', '2026-01-01')",
            (stored,),
        )
    rows = _rows(db)
    assert stored in [r["url_canonical"] for r in rows], "the bad row really is in the index"

    steps = plan_repair(rows)

    assert [(s.url, s.action) for s in steps if s.zotero_key == "KN"] == [(stored, "skip")]
    assert [(s.action, s.corrected) for s in steps if s.zotero_key == "KA"] == [("rewrite", NATURE)]
    lib = _Library({"KA": NATURE + "**"})
    counts = apply_repair(steps, db_path=db, zotero=lib, connect=_closing_connect)
    assert counts == {"rewrite": 1, "merge": 0, "skip": 1, "failed": 0}


# --- 5. the bracket that closes an IPv6 literal was cut as a tail ------------


@pytest.mark.parametrize(
    "damaged, recovered",
    [
        ("https://[2606:4700::1111]**", "https://[2606:4700::1111]"),
        ("https://[2606:4700::1111]|", "https://[2606:4700::1111]"),
        ("https://[2606:4700::1111]\x1b[0m", "https://[2606:4700::1111]"),
    ],
)
def test_an_ipv6_address_keeps_its_closing_bracket(damaged, recovered):
    """strip_illegal_tail() is capture's helper, and "]" is not a URL character
    outside the authority, so it took the bracket that closes the IPv6 literal:
    "https://[2606:4700::1111]**" "corrected" to "https://[2606:4700::1111" --
    the very truncation #53 was about -- and repaired_url() then found no host
    and recovered nothing. A healthy authority-only IPv6 address was altered too.
    """
    assert repaired_url(damaged) == recovered
    assert correct_url(recovered) == recovered, "a healthy IPv6 address is left alone"
    # Positive control: a stray "]" outside the authority is still a tail.
    assert repaired_url(NATURE + "]") == NATURE


# --- apply paths the existing tests never drove -------------------------------


def test_one_failing_row_does_not_stop_the_rest_of_the_pass(tmp_path):
    """A ZoteroError on one merge is that row's failure, journalled as such."""

    class _Flaky(_Library):
        def get_item_tags(self, key):
            if key == "KB":
                raise ZoteroError("GET /items/KB failed: 503")
            return super().get_item_tags(key)

    b = NATURE + "|"
    other = CRAN + "**"
    db = _index(tmp_path, [(NATURE, "KA"), (b, "KB"), (other, "KC")])
    lib = _Flaky({"KA": NATURE, "KB": b, "KC": other})

    counts = apply_repair(plan_repair(_rows(db)), db_path=db, zotero=lib, connect=_closing_connect)

    assert counts == {"rewrite": 1, "merge": 0, "skip": 0, "failed": 1}
    assert lib.urls["KC"] == CRAN, "the row after the failure was still repaired"
    assert lib.trashed == []
    assert _index_contents(db) == {NATURE: "KA", b: "KB", CRAN: "KC"}
    states = [e["state"] for e in read_events(db) if e["event"] == "outcome"]
    assert sorted(states) == ["done", "failed"]
    assert unfinished_operations(db) == []


def test_a_rewrite_whose_item_moved_is_refused_and_counted_as_a_skip(tmp_path):
    damaged = NATURE + "**"
    db = _index(tmp_path, [(damaged, "KA"), (CRAN + "**", "KC")])
    # KA was edited by hand since the plan: it no longer holds the damaged URL.
    lib = _Library({"KA": "https://elsewhere.org/edited", "KC": CRAN + "**"})

    counts = apply_repair(plan_repair(_rows(db)), db_path=db, zotero=lib, connect=_closing_connect)

    assert counts == {"rewrite": 1, "merge": 0, "skip": 1, "failed": 0}
    assert lib.urls["KA"] == "https://elsewhere.org/edited"
    assert _index_contents(db) == {damaged: "KA", CRAN: "KC"}
    outcomes = {e["state"] for e in read_events(db) if e["event"] == "outcome"}
    assert outcomes == {"refused", "done"}


def test_skip_steps_are_counted_and_never_journalled_as_mutations(tmp_path):
    db = _index(tmp_path, [])
    steps = [RepairStep("https://*.example.com/*", "K1", "skip", reason="not a URL")]
    counts = apply_repair(steps, db_path=db, zotero=_Library({}), connect=_closing_connect)
    assert counts == {"rewrite": 0, "merge": 0, "skip": 1, "failed": 0}
    assert [e["event"] for e in read_events(db)] == ["start", "end"]


def test_a_caller_s_journal_is_used_and_left_open(tmp_path):
    """A caller that passes its own journal owns its lifetime: apply_repair()
    writes its steps there and does not end the caller's run for it."""
    damaged = NATURE + "**"
    db = _index(tmp_path, [(damaged, "KA")])
    lib = _Library({"KA": damaged})
    with OperationJournal(db, "maintenance") as journal:
        apply_repair(
            plan_repair(_rows(db)),
            db_path=db,
            zotero=lib,
            connect=_closing_connect,
            journal=journal,
        )
        events = read_events(db)
        assert [e["event"] for e in events] == ["start", "step", "outcome"]
        assert {e["op_id"] for e in events} == {journal.op_id}
    assert [e["event"] for e in read_events(db)][-1] == "end"


def test_a_merge_carries_queued_sightings_and_the_wider_date_range(tmp_path):
    """Through the CLI's connect, which closes each connection it opens."""
    dup = NATURE + "|"
    db = tmp_path / "index.db"
    init_db(db)
    with closing(_connect(db)) as conn:
        conn.executemany(
            "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
            " VALUES (?, ?, ?, ?)",
            [(NATURE, "KA", "2026-03-01", "2026-03-05"), (dup, "KB", "2026-01-01", "2026-04-01")],
        )
    queue_pending_tags(db, dup, ["context:user-shared"])
    lib = _Library({"KA": NATURE, "KB": dup})

    counts = apply_repair(plan_repair(_rows(db)), db_path=db, zotero=lib, connect=_closing_connect)

    assert counts["merge"] == 1 and lib.trashed == ["KB"]
    assert sorted(lib.tags["KA"]) == ["context:user-shared", "project:x"]
    assert peek_pending_tags(db, dup) == []
    survivor = lookup_url(db, NATURE)
    assert (survivor["first_seen"], survivor["last_seen"]) == ("2026-01-01", "2026-04-01")
    assert lookup_url(db, dup) is None


# --- invariants over a generated table of damage ------------------------------

# hypothesis is not a dev dependency of this repo (see LESSONS.md, 2026-12-08),
# so the properties run over a deterministic grid instead: every canonical base
# address crossed with every kind of damage the old extractor is known to have
# left on one, alone and in combination.
BASES = [
    NATURE,
    CRAN,
    "https://en.wikipedia.org/wiki/Aestivation_(botany)",
    "https://foo.example.org/release_",
    "https://www.example.org/s?q=a+b",
    "https://de.wikipedia.org/wiki/Stra%C3%9Fe",
    "https://www.example.org/a/b/c.pdf",
    "http://www.example.org:8080/x",
    "https://[2606:4700::1111]",
    "https://[2606:4700::1111]:8443/dns",
]
DAMAGE = ["**", ")", "|", "\\", "`", "\x1b[0m", "\x1b[4;94m", "***"]
SUFFIXES = [""] + ["".join(p) for n in (1, 2, 3) for p in itertools.product(DAMAGE, repeat=n)]
# Shapes the repair must refuse, whatever is appended to them.
NOT_ADDRESSES = [
    "https://*.example.com/*",
    "https://data\\.gramene\\.org/v69/genes.*",
    "https://files.rcsb.org/download/{ID}.pdb",
    "https://h.example/path*",
    "https://\x1b[0m",
    "",
]


def test_every_base_is_already_canonical_and_storable():
    """The grid's premise, checked rather than assumed."""
    for base in BASES:
        assert canonicalize(base) == base and is_storable_url(base), base


@pytest.mark.parametrize("base", BASES)
def test_damage_of_any_known_kind_repairs_back_to_the_address(base):
    """The pass's purpose: strip what the extractor kept, and only that."""
    for suffix in SUFFIXES:
        damaged = base + suffix
        assert repaired_url(damaged) == ("" if not suffix else base), repr(damaged)


def test_a_row_stored_in_the_plain_spelling_is_rewritten_only_when_it_is_damaged():
    """Capture stored non-ASCII as typed until it was encoded. Those rows are not
    damage, so the pass leaves them; one it repairs anyway takes today's form."""
    plain = "https://de.wikipedia.org/wiki/Straße"
    assert repaired_url(plain) == ""
    assert repaired_url(plain + "**") == "https://de.wikipedia.org/wiki/Stra%C3%9Fe"


@pytest.mark.parametrize("stem", BASES + NOT_ADDRESSES)
def test_correct_url_is_idempotent_and_repaired_url_is_final(stem):
    """A repaired address needs no second repair, and is one capture would store.

    Idempotence is what makes a re-run of the pass a no-op rather than a second
    round of rewrites against rows the first round produced.
    """
    for suffix in SUFFIXES:
        url = stem + suffix
        once = correct_url(url)
        assert correct_url(once) == once, repr(url)
        assert len(once) <= len(url), repr(url)
        out = repaired_url(url)
        if out:
            parts = split_url(out)
            assert parts is not None and parts.hostname, repr(url)
            assert is_storable_url(out), repr(url)
            assert repaired_url(out) == "", repr(url)


@pytest.mark.parametrize("stem", NOT_ADDRESSES)
def test_a_shape_that_is_not_an_address_never_gains_a_correction(stem):
    for suffix in SUFFIXES:
        if stem.endswith("*") and strip_ansi(suffix).startswith("*"):
            # "…/path*" + "**" is "…/path***", one run of three, read as bold.
            # The same limit test_repair.py asserts for "?q=**": the string
            # cannot say where the data ends and the emphasis begins. An escape
            # between them changes nothing, because the VISIBLE text -- what
            # strip_ansi reconstructs, and what was cited -- is the same run.
            continue
        assert repaired_url(stem + suffix) == "", repr(stem + suffix)


def _plan_invariants(rows: list[dict], steps: list[RepairStep]) -> None:
    stored = {r["url_canonical"] for r in rows}
    # Order preserved, one step per row at most, and every step names its row.
    by_row = [(r["url_canonical"], r["zotero_key"]) for r in rows]
    positions = [by_row.index((s.url, s.zotero_key)) for s in steps]
    assert positions == sorted(set(positions))
    claimed: set[str] = set()
    for s in steps:
        if s.action == "skip":
            continue
        assert s.corrected and s.corrected != s.url and s.zotero_key
        assert s.corrected == repaired_url(s.url)
        if s.action == "rewrite":
            # Two rewrites to one address is two writes to one primary key.
            assert s.corrected not in stored and s.corrected not in claimed
            claimed.add(s.corrected)
        else:
            assert s.corrected in stored or s.corrected in claimed
    # A corrected address is never itself a row the plan wants to change.
    changed = {s.url for s in steps if s.action != "skip"}
    assert not ({s.corrected for s in steps if s.corrected} & changed)
    # And a row the plan says nothing about is one with nothing to recover.
    for r in rows:
        if r["url_canonical"] not in {s.url for s in steps}:
            assert repaired_url(r["url_canonical"]) == ""


@pytest.mark.parametrize("base", BASES)
def test_plan_invariants_hold_over_every_mix_of_damaged_rows(base):
    variants = [base + suffix for suffix in SUFFIXES[:40]]
    for i in range(len(variants)):
        rows = [
            {
                "url_canonical": u,
                "zotero_key": f"K{j}" if j % 7 else "",
                "first_seen": "2026-08-01",
            }
            for j, u in enumerate(variants[i:] + variants[:i])
        ]
        _plan_invariants(rows, plan_repair(rows))


@pytest.mark.parametrize("base", BASES[:3])
def test_applying_any_plan_leaves_both_stores_agreeing(tmp_path, base):
    """Run the plan for real: whatever mix of damaged copies of one address is
    in the index, one item ends up at the address, the rest are trashed, and no
    row is counted as a failure."""
    variants = [base + s for s in ("**", "|", ")**", "**|", "\x1b[0m", "\\")]
    rows = [(u, f"K{i}") for i, u in enumerate(variants)]
    db = _index(tmp_path, rows)
    lib = _Library({key: url for url, key in rows})

    counts = apply_repair(plan_repair(_rows(db)), db_path=db, zotero=lib, connect=_closing_connect)

    assert counts == {"rewrite": 1, "merge": len(variants) - 1, "skip": 0, "failed": 0}
    index = _index_contents(db)
    assert list(index) == [base]
    assert lib.urls[index[base]] == base
    assert sorted(lib.trashed) == sorted(k for _, k in rows if k != index[base])

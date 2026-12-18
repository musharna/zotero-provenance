"""prune on the inputs its happy-path tests never reached.

Each defect test below was run against the unfixed module and seen to fail for
the reason its docstring gives; each sits beside a positive control that the
ordinary path still works. Every Zotero call is a fake or an httpx
MockTransport: nothing here can reach a real library.
"""

from __future__ import annotations

import json
import math
import random

import httpx
import pytest

from zotero_capture import prune as prune_mod
from zotero_capture.prune import PruneResult, format_prune_report, prune
from zotero_capture.url_processing import is_excluded
from zotero_capture.zotero_client import ZoteroClient, ZoteroError

JUNK = "https://fonts.gstatic.com/a.woff2"
JUNK2 = "https://evil.example.com/x"
REAL = "https://arxiv.org/abs/2401.00001"


class _Zotero:
    """A collection whose trash outcome is decided per key."""

    def __init__(self, items, outcome=lambda key: True) -> None:
        self._items = items
        self._outcome = outcome
        self.asked: list[tuple[str, str | None]] = []

    def iter_collection_items(self):
        for key, url in self._items:
            yield {"key": key, "data": {"url": url}}

    def trash_item(self, key, *, expect_url=None):
        self.asked.append((key, expect_url))
        result = self._outcome(key)
        if isinstance(result, Exception):
            raise result
        return result


class _Journal:
    def __init__(self, fail_outcome_once: str | None = None) -> None:
        self.seq = 0
        self.steps: list[tuple[int, str]] = []
        self.outcomes: list[tuple[int, str]] = []
        self._fail = fail_outcome_once

    def step(self, *, target, action, before=None):
        self.seq += 1
        self.steps.append((self.seq, target))
        return self.seq

    def outcome(self, seq, state, detail=""):
        if self._fail == state:
            self._fail = None
            raise OSError(28, "No space left on device")
        self.outcomes.append((seq, state))


def _item(key: str, url: str) -> dict:
    return {"key": key, "version": 7, "data": {"key": key, "title": url, "url": url}}


def _paged_client(pages: dict[int, object], calls: list, gets: list) -> ZoteroClient:
    """A real ZoteroClient over a transport that serves fixed pages by offset.

    A page is a list of items, or an int status code to fail with. Trashing
    marks the item deleted the way Zotero does: a flag, still 200 on GET.
    """
    by_key: dict[str, dict] = {}
    for page in pages.values():
        if isinstance(page, list):
            for i in page:
                by_key[i["key"]] = i

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/items/top"):
            start = int(req.url.params.get("start", 0))
            gets.append(start)
            page = pages.get(start, [])
            if isinstance(page, int):
                return httpx.Response(page, text="server error")
            return httpx.Response(200, json=page)
        key = path.rsplit("/", 1)[-1]
        if req.method == "GET":
            return httpx.Response(200, headers={"Last-Modified-Version": "7"}, json=by_key[key])
        if req.method == "PATCH":
            calls.append(key)
            if json.loads(req.content).get("deleted") == 1:
                by_key[key]["data"]["deleted"] = 1
            return httpx.Response(204)
        return httpx.Response(405)

    return ZoteroClient(
        api_key="fake",
        library_id="0000",
        library_type="user",
        web_sources_collection_key="COLL1",
        transport=httpx.MockTransport(handler),
    )


# --- one item seen twice by the offset walk -------------------------------------


def test_an_item_the_walk_yields_twice_is_trashed_and_counted_once() -> None:
    """Offset paging over a collection that grows mid-walk repeats an item.

    An item added or edited between two page GETs that sorts before the
    current offset shifts every later entry right by one, and the next page
    starts with the item the previous page ended on. prune trashed it twice -- the second
    PATCH succeeds, because trash_item allows an already-trashed item -- and
    reported two removals, two journal steps and two examined items for one.
    """
    page1 = [_item(f"R{n:03d}", f"https://arxiv.org/abs/2401.{n:05d}") for n in range(99)]
    page1.append(_item("JUNK1", JUNK))
    page2 = [_item("JUNK1", JUNK), _item("R100", REAL)]
    calls: list = []
    gets: list = []
    zotero = _paged_client({0: page1, 100: page2}, calls, gets)

    result = prune(zotero, sleep_s=0)

    assert calls == ["JUNK1"], f"one item trashed {len(calls)} times"
    assert result.trashed == 1
    assert result.trashed_urls == [JUNK]
    assert result.examined == 101, "a repeated item was examined twice"
    # Positive control: everything distinct was still walked and kept.
    assert gets == [0, 100]


def test_a_repeated_item_is_judged_on_its_latest_url() -> None:
    """If the item changed between the two sightings, the later one is current.

    Positive control in the same test: a distinct junk item is still trashed.
    """
    zotero = _Zotero([("K1", JUNK), ("K2", JUNK2), ("K1", REAL)])

    result = prune(zotero, sleep_s=0)

    assert zotero.asked == [("K2", JUNK2)]
    assert result.examined == 2


def test_two_items_with_the_same_url_are_both_trashed() -> None:
    """Dedup is by item key, not by URL: two items are two removals."""
    zotero = _Zotero([("K1", JUNK), ("K2", JUNK)])

    result = prune(zotero, sleep_s=0)

    assert [k for k, _ in zotero.asked] == ["K1", "K2"]
    assert result.trashed == 2


# --- --limit -------------------------------------------------------------------


def test_a_limit_met_on_a_page_boundary_fetches_no_further_page() -> None:
    """The limit was checked only when the NEXT item arrived.

    So `--limit 100` over a 200-item collection requested page two just to
    discard its first item, and when that unneeded page failed the whole run
    raised -- having already got every item it was asked for.
    """
    page1 = [_item(f"R{n:03d}", f"https://arxiv.org/abs/2401.{n:05d}") for n in range(99)]
    page1.append(_item("JUNK1", JUNK))
    calls: list = []
    gets: list = []
    zotero = _paged_client({0: page1, 100: 500}, calls, gets)

    result = prune(zotero, limit=100, sleep_s=0)

    assert gets == [0], f"fetched pages past the limit: {gets}"
    assert result.examined == 100
    assert calls == ["JUNK1"]


def test_a_failing_page_inside_the_limit_still_aborts_before_any_write() -> None:
    """Positive control for the test above: a page the run NEEDS still fails it,
    and because the walk completes first, nothing has been written."""
    page1 = [_item(f"J{n:03d}", JUNK) for n in range(100)]
    calls: list = []
    zotero = _paged_client({0: page1, 100: 500}, calls, [])

    with pytest.raises(ZoteroError, match="500"):
        prune(zotero, limit=150, sleep_s=0)
    assert calls == []


@pytest.mark.parametrize(
    "limit, expected",
    [(None, 3), (0, 0), (-1, 0), (1, 1), (2, 2), (3, 3), (4, 3)],
)
def test_limit_counts_items_with_a_url(limit, expected) -> None:
    items = [("K1", JUNK), ("NOURL", ""), ("K2", REAL), ("K3", JUNK2)]
    result = prune(_Zotero(items), limit=limit, sleep_s=0, dry_run=True)
    assert result.examined == expected


# --- pacing ----------------------------------------------------------------------


def test_every_write_attempt_is_paced_including_refusals(monkeypatch) -> None:
    """A refusal skipped the sleep with `continue`.

    trash_item made its GET either way, so a run of refused items hit the API
    back to back -- the pacing exists for the API, not for the outcome.
    """
    slept: list[float] = []
    monkeypatch.setattr(prune_mod.time, "sleep", slept.append)
    outcomes = {"OK": True, "MOVED": False, "BOOM": RuntimeError("boom")}
    zotero = _Zotero(
        [("OK", JUNK), ("MOVED", JUNK2), ("BOOM", JUNK), ("REAL", REAL)],
        lambda key: outcomes[key],
    )

    result = prune(zotero, sleep_s=0.25)

    assert (result.trashed, result.skipped, result.errors) == (1, 1, 1)
    assert slept == [0.25, 0.25, 0.25], f"write attempts paced: {slept}"


def test_a_dry_run_and_a_kept_item_make_no_request_and_do_not_sleep(monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(prune_mod.time, "sleep", slept.append)

    prune(_Zotero([("J", JUNK)]), dry_run=True, sleep_s=0.25)
    prune(_Zotero([("R", REAL)]), sleep_s=0.25)

    assert slept == []


@pytest.mark.parametrize("bad", [-1, -0.001, math.nan, math.inf, -math.inf])
def test_an_unusable_sleep_is_refused_before_anything_is_written(bad) -> None:
    """A negative or non-finite sleep raised from time.sleep AFTER the first
    trash, so the pass died one item in. Refuse it before the first write."""
    zotero = _Zotero([("K1", JUNK), ("K2", JUNK2)])

    with pytest.raises(ValueError, match="sleep_s"):
        prune(zotero, sleep_s=bad)
    assert zotero.asked == [], "an item was trashed before the bad sleep was noticed"


@pytest.mark.parametrize("ok", [0, 0.0, 0.001, 2])
def test_a_usable_sleep_is_accepted(ok, monkeypatch) -> None:
    """Positive control for the refusal above."""
    monkeypatch.setattr(prune_mod.time, "sleep", lambda s: None)
    result = prune(_Zotero([("K1", JUNK)]), sleep_s=ok)
    assert result.trashed == 1


# --- journal ------------------------------------------------------------------


def test_a_journal_failure_after_a_trash_is_not_recorded_as_a_failed_trash() -> None:
    """The try covered the journal write as well as the trash.

    So when recording "done" failed (a full disk), the item that WAS in the
    trash was counted as an error, listed under `error:`, and journalled as
    "failed" -- the record a human reads to learn what a run put in the trash
    said this one had not.
    """
    zotero = _Zotero([("K1", JUNK)])
    journal = _Journal(fail_outcome_once="done")

    with pytest.raises(OSError, match="No space left"):
        prune(zotero, sleep_s=0, journal=journal)

    assert zotero.asked == [("K1", JUNK)], "trashed exactly once"
    assert journal.outcomes == [], f"journalled a trash that happened as: {journal.outcomes}"


def test_the_journal_records_each_outcome_under_its_own_step() -> None:
    """Positive control: an intact journal closes every step with its outcome."""
    outcomes = {"OK": True, "MOVED": False, "BOOM": RuntimeError("boom")}
    zotero = _Zotero([("OK", JUNK), ("MOVED", JUNK2), ("BOOM", JUNK)], lambda k: outcomes[k])
    journal = _Journal()

    result = prune(zotero, sleep_s=0, journal=journal)

    assert journal.steps == [(1, "OK"), (2, "MOVED"), (3, "BOOM")]
    assert journal.outcomes == [(1, "done"), (2, "refused"), (3, "failed")]
    assert result.error_urls == [JUNK]


# --- the report -----------------------------------------------------------------


_HOSTILE = [
    "https://fonts.gstatic.com/a.woff2\x1b[2K\r",  # erases its own line
    "https://evil.example.com/x\n  trashed   : 0",  # forges a summary line
    "https://evil.example.com/‮ftp.exe",  # bidi override
    "https://evil.example.com/\x00",
]


@pytest.mark.parametrize("url", _HOSTILE)
def test_a_control_character_in_a_url_cannot_rewrite_the_report(url) -> None:
    """Rows with control characters are real: retire has a tier for URLs that
    came from pasted terminal output. prune selects them and printed them raw,
    so `ESC[2K CR` erased the very line that said the item was trashed, and a
    newline forged a line of its own."""
    result = PruneResult(
        trashed=1,
        selected=[url],
        trashed_urls=[url],
        skipped_urls=[url],
        error_urls=[url],
    )
    for dry_run in (False, True):
        lines = format_prune_report(result, dry_run=dry_run)
        for line in lines:
            assert line.isprintable(), f"unescaped control character in {line!r}"
        assert any(
            line.startswith("  would trash: " if dry_run else "  trashed: ") for line in lines
        )


def test_a_printable_url_is_rendered_exactly_as_stored() -> None:
    """Positive control: escaping is for control characters only. Non-ASCII
    paths and IDN hosts are what the user stored and must read as such."""
    urls = ["https://de.wikipedia.org/wiki/Möbius", "https://例え.jp/パス?q=1#ä", REAL]
    result = PruneResult(trashed=3, selected=urls, trashed_urls=urls)

    lines = format_prune_report(result, dry_run=False)

    assert lines[:3] == [f"  trashed: {u}" for u in urls]


def test_an_escaped_url_still_names_the_offending_character() -> None:
    url = "https://fonts.gstatic.com/a.woff2\x1b[2K\r"
    lines = format_prune_report(PruneResult(trashed=1, trashed_urls=[url]), dry_run=False)
    assert lines[0] == "  trashed: https://fonts.gstatic.com/a.woff2\\x1b[2K\\r"


def test_report_summary_lines_for_each_mode() -> None:
    empty_dry = format_prune_report(PruneResult(examined=4), dry_run=True)
    assert empty_dry == ["examined  : 4", "would trash: 0", "errors    : 0"]

    empty_live = format_prune_report(PruneResult(examined=4), dry_run=False)
    assert empty_live == ["examined  : 4", "trashed   : 0", "refused   : 0", "errors    : 0"]

    live = format_prune_report(
        PruneResult(examined=2, trashed=1, trashed_urls=[JUNK]), dry_run=False
    )
    assert live[-2:] == ["", "These are in the Zotero trash, not deleted. Restore from any client."]
    assert "These are in the Zotero trash" not in "\n".join(
        format_prune_report(PruneResult(would_trash=1, selected=[JUNK]), dry_run=True)
    )


# --- invariants over generated collections (table-driven; no hypothesis dep) ------

_URL_POOL = [
    JUNK,
    JUNK2,
    REAL,
    "https://doi.org/10.1016/s0092-8674(00)80876-3",
    "http://localhost:8080/x",
    "https://10.0.0.1/admin",
    "https://en.wikipedia.org/wiki/Möbius_strip",
    "https://fonts.gstatic.com/a.woff2\x1b[2K\r",
    "not a url",
    "",
    "https://[::1",
    "https://xn--r8jz45g.jp/",
]


def _generate(seed: int):
    rng = random.Random(seed)
    n = rng.randint(0, 40)
    keys = [f"K{rng.randint(0, 25):03d}" for _ in range(n)]  # duplicates on purpose
    items = [(k, rng.choice(_URL_POOL)) for k in keys]
    fate = {k: rng.choice([True, False, RuntimeError("x")]) for k in keys}
    limit = rng.choice([None, None, 0, rng.randint(-2, 45)])
    return items, fate, limit


def test_prune_invariants_over_generated_collections() -> None:
    """One test over 300 seeds, not 300 parametrized ids: the README states the
    suite's size and a guard holds it to within ten percent."""
    for seed in range(300):
        try:
            _check_invariants(seed)
        except AssertionError as e:
            raise AssertionError(f"seed {seed}: {e}") from e


def _check_invariants(seed: int) -> None:
    items, fate, limit = _generate(seed)

    # The model: the first `limit` distinct keys with a url, each judged on the
    # url it was last seen with.
    latest: dict[str, str] = {}
    for key, url in items if limit is None or limit > 0 else []:
        if not url:
            continue
        latest[key] = url
        if limit is not None and len(latest) >= limit:
            break
    expected_selected = [k for k, u in latest.items() if is_excluded(u)]

    for dry_run in (True, False):
        zotero = _Zotero(items, lambda k: fate[k])
        journal = _Journal()
        r = prune(zotero, dry_run=dry_run, limit=limit, sleep_s=0, journal=journal)

        assert r.examined == len(latest)
        assert r.selected == [latest[k] for k in expected_selected]
        assert all(is_excluded(u) for u in r.selected)
        assert len(r.trashed_urls) == r.trashed
        assert len(r.skipped_urls) == r.skipped
        assert len(r.error_urls) == r.errors
        if dry_run:
            assert zotero.asked == [] and journal.steps == []
            assert r.would_trash == len(r.selected)
            assert r.trashed == r.skipped == r.errors == 0
        else:
            assert r.would_trash == 0
            asked_keys = [k for k, _ in zotero.asked]
            assert asked_keys == expected_selected, "each selected key asked exactly once"
            assert all(expect == latest[k] for k, expect in zotero.asked)
            assert r.trashed + r.skipped + r.errors == len(r.selected)
            assert r.trashed == sum(1 for k in asked_keys if fate[k] is True)
            assert len(journal.steps) == len(journal.outcomes) == len(asked_keys)

        lines = format_prune_report(r, dry_run=dry_run)
        assert all(line.isprintable() for line in lines)
        itemised = len(r.selected) if dry_run else r.trashed + r.skipped + r.errors
        assert len([ln for ln in lines if ln.startswith("  ")]) == itemised

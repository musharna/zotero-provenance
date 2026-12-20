"""delta edge cases found by a correctness review of `zotero_capture/delta.py`.

Each test here was seen failing on the unfixed module for the reason its
docstring names, and each carries a positive control for the ordinary path.
"""

from __future__ import annotations

from datetime import date

import pytest
from markdown_it import MarkdownIt

from zotero_capture.delta import _code_span, _md_link, emit_markdown
from zotero_capture.url_processing import extract_urls

RUN = date(2026, 5, 5)


def _item(key: str, url: str | None, title: str | None, tags: list[str]) -> dict:
    data: dict = {"tags": [{"tag": t} for t in tags]}
    if url is not None:
        data["url"] = url
    if title is not None:
        data["title"] = title
    return {"key": key, "data": data}


def _report(items: list[dict], *, run_started: date = RUN, since_days: int = 90) -> str:
    return emit_markdown(
        items, run_started=run_started, context_name="lit-review", since_days=since_days
    )


def _code_contents(markdown: str) -> list[str]:
    """What a CommonMark renderer shows inside each code span, in order."""
    out = []
    for token in MarkdownIt("commonmark").parse(markdown):
        for child in token.children or []:
            if child.type == "code_inline":
                out.append(child.content)
    return out


# --- a line ending in a title or URL must not end the code span ---
#
# A code span cannot cross a blank line, and a line that starts with `#`, `>`
# or `-` interrupts the paragraph it sits in. Either way the span's opening
# fence is left unmatched, so the title AND every URL after it in the report
# become prose, which the Stop hook reads back as fresh citations.

BREAKERS = [
    "\n\n",
    "\r\r",
    "\r\n\r\n",
    "\n# ",
    "\n> ",
    "\n- ",
    "\n    ",
    "\n```\n",
]


@pytest.mark.parametrize("breaker", BREAKERS)
def test_a_line_ending_in_a_title_cannot_cite_anything(breaker):
    injected = "https://injected.example/from-title"
    report = _report(
        [
            _item(
                "A", "https://fixturehost.org/a", f"A Paper{breaker}{injected}", ["seen:2026-05-05"]
            ),
            _item("B", "https://fixturehost.org/b", "B Paper", ["seen:2026-05-05"]),
        ]
    )
    assert extract_urls(report) == []
    # Positive control: both sources are still shown, and as literals.
    shown = _code_contents(report)
    assert "https://fixturehost.org/a" in shown
    assert "https://fixturehost.org/b" in shown
    assert any(injected in s for s in shown)


@pytest.mark.parametrize("breaker", BREAKERS)
def test_a_line_ending_in_a_url_cannot_cite_anything(breaker):
    report = _report(
        [
            _item(
                "A",
                f"https://fixturehost.org/a{breaker}https://injected.example/u",
                "T",
                ["seen:2026-05-05"],
            )
        ]
    )
    assert "T" in _code_contents(report)
    assert extract_urls(report) == []


def test_a_single_newline_still_renders_as_the_space_it_always_was():
    """CommonMark shows a line ending inside a code span as a space; so do we."""
    assert _code_contents(_code_span("two\nlines")) == ["two lines"]
    assert _code_contents(_code_span("one line")) == ["one line"]


def test_a_title_padded_with_spaces_is_shown_as_stored():
    """CommonMark strips one space from each end of a span when both are spaces."""
    for text in (" padded ", "  two  ", " `tick` ", " lead", "trail "):
        assert _code_contents(_code_span(text)) == [text], text


# --- one item without a url must not take the whole report down ---


def test_an_item_with_no_url_is_listed_not_fatal():
    """A Zotero note or a hand-tagged item carries no `url` field at all.

    query_by_tag returns every item type that bears the context tag, so one such
    item raised KeyError out of emit_markdown and the user got no report.
    """
    report = _report(
        [
            _item("NOTE1", None, None, ["seen:2026-05-05"]),
            _item("NOTE2", None, "A titled note", ["seen:2026-04-29", "seen:2026-05-05"]),
            _item("A", "https://fixturehost.org/a", "A Paper", ["seen:2026-05-05"]),
        ]
    )
    # Positive control: the ordinary item is still reported, uncited.
    assert "https://fixturehost.org/a" in _code_contents(report)
    assert "### New (2)" in report
    assert "### Persisting (1)" in report
    assert "NOTE1" in _code_contents(report)
    assert "A titled note" in _code_contents(report)
    assert extract_urls(report) == []


def test_an_empty_url_falls_back_to_the_key_not_an_empty_span():
    line = _md_link(_item("K1", "", "", []))
    assert "K1" in _code_contents(line)
    assert "``" not in line.replace(_code_span("K1"), "")


# --- seen dates after the run must not leak into the run's report ---
#
# `--run-started` re-runs the report as of an earlier date. Bucketing already
# ignores later `seen:` tags; the per-item details did not.


def test_dropped_reports_the_last_sighting_before_the_run():
    report = _report(
        [_item("D", "https://fixturehost.org/d", "D", ["seen:2026-04-29", "seen:2026-05-10"])]
    )
    assert "### Dropped since last run (1)" in report
    assert "last seen 2026-04-29, not surfaced this run" in report
    assert "2026-05-10" not in report


def test_persisting_counts_only_sightings_up_to_the_run():
    report = _report(
        [
            _item(
                "P",
                "https://fixturehost.org/p",
                "P",
                ["seen:2026-04-29", "seen:2026-05-05", "seen:2026-05-10"],
            )
        ]
    )
    assert "seen 2× (2026-04-29, 2026-05-05)" in report
    assert "2026-05-10" not in report


def test_recurring_span_ends_at_the_run():
    tags = ["seen:2026-04-16", "seen:2026-04-29", "seen:2026-05-05", "seen:2026-06-30"]
    report = _report(
        [
            _item("R", "https://fixturehost.org/r", "R", tags),
            _item("T", "https://fixturehost.org/t", "T", [*tags, "triaged"]),
        ]
    )
    assert "seen 3× over 19 days" in report
    assert "seen 3× (triaged)" in report
    assert "2026-06-30" not in report


def test_a_report_on_the_latest_run_is_unchanged():
    """Positive control: with no later sightings the details are as before."""
    report = _report(
        [
            _item("D", "https://fixturehost.org/d", "D", ["seen:2026-04-20", "seen:2026-04-29"]),
            _item("P", "https://fixturehost.org/p", "P", ["seen:2026-04-29", "seen:2026-05-05"]),
        ]
    )
    assert "last seen 2026-04-29, not surfaced this run" in report
    assert "seen 2× (2026-04-29, 2026-05-05)" in report


# --- "Prior runs in window" must only list runs in the window ---


def test_prior_runs_outside_the_window_are_not_counted_as_in_it():
    """source_delta keeps an item if ANY sighting is in the window, so its older
    sightings reached the header and were listed as runs "in window"."""
    report = _report(
        [
            _item("P", "https://fixturehost.org/p", "P", ["seen:2025-01-01", "seen:2026-05-05"]),
            _item("Q", "https://fixturehost.org/q", "Q", ["seen:2026-04-29", "seen:2026-05-05"]),
        ],
        since_days=90,
    )
    assert "**Prior runs in window:** 1 (2026-04-29)" in report
    # Nor in the item's own bucket: in a 90-day report it first surfaced today.
    assert "- **`P`** — `https://fixturehost.org/p` — first surfaced today" in report


def test_a_sighting_before_the_window_is_not_part_of_an_items_history():
    """bucket_items counted every `seen:` date, so a 2025 sighting moved an item
    a 90-day report should call Persisting into Recurring, and its details
    quoted that sighting as if the window held it."""
    tags = ["seen:2025-01-01", "seen:2026-04-29", "seen:2026-05-05"]
    recurring = ["seen:2025-01-01", "seen:2026-04-16", "seen:2026-04-29", "seen:2026-05-05"]
    items = [
        _item("P", "https://fixturehost.org/p", "P", tags),
        _item("R", "https://fixturehost.org/r", "R", recurring),
    ]
    report = _report(items, since_days=90)
    assert "### Persisting (1)" in report
    assert "seen 2× (2026-04-29, 2026-05-05)" in report
    assert "seen 3× over 19 days" in report
    assert "2025-01-01" not in report
    # Positive control: a window that reaches 2025 counts that sighting.
    wide = _report(items, since_days=10**6)
    assert "### Persisting" not in wide
    assert "### Recurring (untriaged) (2)" in wide
    assert "seen 3× over 489 days" in wide
    assert "seen 4× over 489 days" in wide


def test_the_widest_window_reaches_year_one_and_no_further():
    """`--since` past the calendar raised OverflowError; it is now a message."""
    import source_delta

    widest = (date.max - date.min).days
    assert source_delta.window_start(f"{widest}d", date.max) == date.min
    assert source_delta.window_start("0d", RUN) == RUN
    with pytest.raises(SystemExit) as exc:
        source_delta.window_start(f"{widest + 1}d", date.max)
    assert exc.value.code == f"--since {widest + 1}d reaches back past year 1 from 9999-12-31"


def test_the_window_boundary_day_is_inside_the_window():
    """source_delta keeps `d >= run_started - since_days`; the header agrees."""
    report = _report(
        [_item("P", "https://fixturehost.org/p", "P", ["seen:2026-02-04", "seen:2026-02-03"])],
        since_days=90,
    )
    assert "**Prior runs in window:** 1 (2026-02-04)" in report


@pytest.mark.parametrize("since_days", [0, 10**6, 10**9])
def test_any_window_length_the_cli_accepts_renders(since_days):
    """`--since` takes any run of digits; a window wider than the calendar is all of it."""
    report = _report(
        [_item("P", "https://fixturehost.org/p", "P", ["seen:2026-04-29", "seen:2026-05-05"])],
        since_days=since_days,
    )
    expected = "0 (none)" if since_days == 0 else "1 (2026-04-29)"
    assert f"**Prior runs in window:** {expected}" in report
    assert f"last {since_days} days" in report

"""Property tests for `zotero_capture/delta.py`, table-driven over seeded cases.

hypothesis is not a dev dependency of this repo, so each property is checked
against an independent oracle over a few hundred deterministic, seeded cases
drawn from the inputs that have broken this module: backticks, line endings,
markdown punctuation and bare URLs in titles; missing urls and titles; seen
dates before the window, on its edge and after the run; malformed seen tags.
A failing case names its seed, so it can be replayed exactly. The seeds run
inside one test per property, not as parametrized ids: the README states the
suite's test count, and 400 ids per property would be most of it.
"""

from __future__ import annotations

import random
import re
from datetime import date, timedelta

from markdown_it import MarkdownIt

from zotero_capture.delta import (
    BUCKET_KEYS,
    _code_span,
    bucket_items,
    emit_markdown,
    seen_dates,
)
from zotero_capture.url_processing import NO_CAPTURE_MARKER, extract_urls

SEEDS = range(400)
RUN = date(2026, 5, 5)
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

# Pieces a hostile or merely messy title is made of. No em dash: the report
# separates fields with one, and the detail check below splits on it.
PIECES = [
    "a",
    "Paper",
    " ",
    "  ",
    "`",
    "``",
    "```",
    "\n",
    "\n\n",
    "\r",
    "\r\n",
    "\n# ",
    "\n> ",
    "\n- ",
    "\n    ",
    "*",
    "**",
    "_",
    "[",
    "]",
    "(",
    ")",
    "<",
    ">",
    "!",
    "|",
    "\\",
    "#",
    "https://injected.example/p",
    "http://injected.example",
    "www.injected.example",
    "[x](https://injected.example/l)",
    '<a href="https://injected.example/h">h</a>',
    "<https://injected.example/auto>",
    "ü",
    "日本",
    " ",
    "\t",
    "2026-06-30",
]


def _text(rng: random.Random, max_pieces: int = 8) -> str:
    return "".join(rng.choice(PIECES) for _ in range(rng.randint(1, max_pieces)))


def _date(rng: random.Random) -> date:
    # Weighted towards the interesting places: the run day, the 90-day window
    # edge, just inside and outside it, and after the run.
    anchors = [RUN, RUN - timedelta(days=90), RUN - timedelta(days=91), RUN + timedelta(days=1)]
    if rng.random() < 0.4:
        return rng.choice(anchors)
    return RUN + timedelta(days=rng.randint(-200, 30))


NOISE_TAGS = [
    "triaged",
    "context:lit-review",
    "seen:2026-02-30",
    "seen:2026-5-5",
    "Seen:2026-05-05",
    "seen: 2026-05-05",
    "seen:2026-05-05 ",
    "seen:2026-05-05\n",
    " seen:2026-05-05",
    "seen:2026-05-05T00:00",
    "seen:20260505",
    "seen:٢٠٢٦-٠٥-٠٥",
    "seen:",
    "",
]


def _item(rng: random.Random, key: str) -> tuple[dict, set[date]]:
    """A random item, and the seen dates it truly carries (the oracle's view)."""
    dates = {_date(rng) for _ in range(rng.randint(0, 4))}
    tags = [f"seen:{d.isoformat()}" for d in dates]
    tags += rng.sample(NOISE_TAGS, rng.randint(0, 3))
    rng.shuffle(tags)
    data: dict = {"tags": [{"tag": t} for t in tags]}
    if rng.random() < 0.85:
        data["url"] = rng.choice(["", f"https://fixturehost.org/{key}", _text(rng)])
    if rng.random() < 0.85:
        data["title"] = rng.choice(["", _text(rng)])
    return {"key": key, "data": data}, dates


def _items(seed: int) -> tuple[list[dict], list[set[date]]]:
    rng = random.Random(seed)
    pairs = [_item(rng, f"K{seed}x{n}") for n in range(rng.randint(0, 8))]
    return [p[0] for p in pairs], [p[1] for p in pairs]


def _expected_bucket(dates: set[date], triaged: bool) -> str | None:
    prior = {d for d in dates if d < RUN}
    if RUN in dates:
        if not prior:
            return "new"
        if len(prior) == 1:
            return "persisting"
        return "recurring_triaged" if triaged else "recurring_untriaged"
    return "dropped" if prior else None


def _code_contents(markdown: str) -> list[str]:
    return [
        child.content
        for token in MarkdownIt("commonmark").parse(markdown)
        for child in token.children or []
        if child.type == "code_inline"
    ]


# --- seen_dates ---


def _seen_dates_are_exactly_the_well_formed_seen_tags_sorted(seed: int) -> None:
    items, truths = _items(seed)
    for item, truth in zip(items, truths):
        assert seen_dates(item) == sorted(truth), seed


# --- bucket_items ---


def _buckets_partition_the_items_the_way_the_command_documents(seed: int) -> None:
    items, truths = _items(seed)
    buckets = bucket_items(items, run_started=RUN)
    assert tuple(buckets) == BUCKET_KEYS
    placed = {id(i): k for k, members in buckets.items() for i in members}
    # Each item lands in at most one bucket, and never twice in one.
    assert sum(len(v) for v in buckets.values()) == len(placed), seed
    for item, truth in zip(items, truths):
        triaged = any(t["tag"] == "triaged" for t in item["data"]["tags"])
        assert placed.get(id(item)) == _expected_bucket(truth, triaged), (seed, truth)
    # Each bucket keeps the input order.
    for members in buckets.values():
        order = [items.index(i) for i in members]
        assert order == sorted(order), seed


# --- emit_markdown ---


def _a_report_never_cites_and_lists_every_bucketed_item_once(seed: int) -> None:
    items, truths = _items(seed)
    since = random.Random(seed).choice([0, 1, 30, 90, 91, 365, 10**6])
    report = emit_markdown(items, run_started=RUN, context_name="lit-review", since_days=since)

    assert report.startswith(NO_CAPTURE_MARKER), seed
    assert extract_urls(report) == [], seed

    # Only sightings inside the window are part of the report: the header's
    # count below, and every item's bucket.
    cutoff = RUN - timedelta(days=min(since, (RUN - date.min).days))
    expected = [_expected_bucket({d for d in t if d >= cutoff}, False) for t in truths]
    bucketed = sum(b is not None for b in expected)
    # Split on "\n" only: str.splitlines also splits on U+2028, which markdown
    # does not, and a title may hold one.
    item_lines = [line for line in report.split("\n") if line.startswith("- ")]
    assert len(item_lines) == bucketed, seed
    if bucketed == 0:
        assert "_No URLs surfaced this run match prior runs in the window._" in report

    # Every url is shown, as a literal, with line endings as spaces.
    shown = _code_contents(report)
    for item, b in zip(items, expected):
        url = item["data"].get("url")
        if b is not None and url:
            assert re.sub(r"\r\n|\r|\n", " ", url) in shown, (seed, url)

    # The header counts distinct prior runs inside the window only.
    runs = sorted({d for t in truths for d in t if cutoff <= d < RUN})
    listed = ", ".join(d.isoformat() for d in runs) or "none"
    assert f"**Prior runs in window:** {len(runs)} ({listed})" in report, seed

    # No item's detail quotes a sighting after the run.
    for line in item_lines:
        detail = line.rsplit(" — ", 1)[-1]
        for found in DATE_RE.findall(detail):
            assert date.fromisoformat(found) <= RUN, (seed, line)


def _dropped_items_report_their_last_prior_sighting(seed: int) -> None:
    items, truths = _items(seed)
    report = emit_markdown(items, run_started=RUN, context_name="c", since_days=90)
    lines = iter(report.split("\n"))
    for line in lines:
        if line.startswith("### Dropped since last run"):
            break
    dropped = [line for line in lines if line.startswith("- ")]
    windowed = [{d for d in t if d >= RUN - timedelta(days=90)} for t in truths]
    wanted = [
        max(d for d in t if d < RUN) for t in windowed if _expected_bucket(t, False) == "dropped"
    ]
    assert len(dropped) == len(wanted), seed
    for line, last in zip(dropped, wanted):
        assert line.endswith(f"last seen {last.isoformat()}, not surfaced this run"), seed


# --- _code_span ---


def _a_code_span_shows_exactly_its_text(seed: int) -> None:
    """The span renders as one literal whose content is the text, line endings
    shown as spaces — whatever backticks, spaces or markdown the text holds."""
    text = _text(random.Random(seed), max_pieces=12)
    expected = re.sub(r"\r\n|\r|\n", " ", text)
    tokens = [t for t in MarkdownIt("commonmark").parse(_code_span(text)) if t.type == "inline"]
    assert len(tokens) == 1, (seed, text)
    assert [(c.type, c.content) for c in tokens[0].children] == [("code_inline", expected)], (
        seed,
        text,
    )


# --- the tests: each runs every seed; a failure message names its seed ---


def test_seen_dates_are_exactly_the_well_formed_seen_tags_sorted():
    for seed in SEEDS:
        _seen_dates_are_exactly_the_well_formed_seen_tags_sorted(seed)


def test_buckets_partition_the_items_the_way_the_command_documents():
    for seed in SEEDS:
        _buckets_partition_the_items_the_way_the_command_documents(seed)


def test_a_report_never_cites_and_lists_every_bucketed_item_once():
    for seed in SEEDS:
        _a_report_never_cites_and_lists_every_bucketed_item_once(seed)


def test_dropped_items_report_their_last_prior_sighting():
    for seed in SEEDS:
        _dropped_items_report_their_last_prior_sighting(seed)


def test_a_code_span_shows_exactly_its_text():
    for seed in SEEDS:
        _a_code_span_shows_exactly_its_text(seed)

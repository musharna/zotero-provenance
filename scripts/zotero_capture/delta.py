"""Bucket Zotero items into source-delta categories + emit markdown."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from .url_processing import NO_CAPTURE_MARKER


SEEN_RE = re.compile(r"^seen:(\d{4}-\d{2}-\d{2})\Z")

BACKTICK_RUN_RE = re.compile(r"`+")

# CommonMark's three line endings. Inside a code span a renderer shows each as a
# space; left in the text, one can end the paragraph and with it the span.
LINE_ENDING_RE = re.compile(r"\r\n|\r|\n")

BUCKET_KEYS = (
    "new",
    "persisting",
    "recurring_untriaged",
    "recurring_triaged",
    "dropped",
)


def seen_dates(item: dict[str, Any]) -> list[date]:
    out = []
    for tag in item["data"].get("tags", []):
        m = SEEN_RE.match(tag["tag"])
        if m:
            try:
                out.append(date.fromisoformat(m.group(1)))
            except ValueError:
                pass
    return sorted(out)


def _has_tag(item: dict[str, Any], tag: str) -> bool:
    return any(t["tag"] == tag for t in item["data"].get("tags", []))


def bucket_items(
    items: list[dict[str, Any]], *, run_started: date, since: date = date.min
) -> dict[str, list]:
    """Sort items by how their `seen:` history relates to this run.

    Only sightings on or after `since` count: a report over the last 30 days
    must not call an item first seen today 'Persisting' because of a 2020 tag.
    """
    buckets: dict[str, list] = {key: [] for key in BUCKET_KEYS}
    for item in items:
        seen = [d for d in seen_dates(item) if d >= since]
        prior = [d for d in seen if d < run_started]
        today_seen = run_started in seen
        triaged = _has_tag(item, "triaged")

        if triaged and len(prior) >= 2 and today_seen:
            buckets["recurring_triaged"].append(item)
        elif not triaged and len(prior) >= 2 and today_seen:
            buckets["recurring_untriaged"].append(item)
        elif len(prior) == 1 and today_seen:
            buckets["persisting"].append(item)
        elif today_seen and not prior:
            buckets["new"].append(item)
        elif prior and not today_seen:
            buckets["dropped"].append(item)
        # else: oddities (e.g. only future seen dates) — skip silently
    return buckets


def _md_link(item: dict[str, Any]) -> str:
    """Show the source without citing it.

    Deliberately NOT a markdown link. Claude presents this report, and the Stop
    hook reads what Claude prints, so a link here re-captured every listed source
    the instant the report was displayed — including the ones being reported as
    dropped. Backticks mark a URL as shown rather than cited, which is the same
    rule extraction applies everywhere else.

    The cost is that the URL is no longer clickable from the report. These are
    items already in the library, so Zotero is where you would open them anyway.

    The title goes in a code span too, and that is not cosmetic. A title is
    whatever a fetched page put in its <title>, so it is untrusted text pasted
    into markdown, and the commonest junk title in this library is a bare URL —
    the very thing the report exists to list. Bolded as prose, those titles were
    read straight back as fresh citations. Backslash-escaping does not help
    either: escaping the brackets of a title like "[here](http://…)" still
    leaves the URL sitting in prose. Only marking it as a literal does.
    """
    data = item["data"]
    url = data.get("url") or ""
    # Not every item that carries a context tag has a url: a note has none, and
    # one such item used to raise KeyError and cost the user the whole report.
    shown = data.get("title") or url or item.get("key") or "(untitled)"
    where = _code_span(url) if url else "no URL"
    return f"**{_code_span(shown)}** — {where}"


def _code_span(text: str) -> str:
    """Wrap text in a code span its own content cannot close.

    Backslash escapes do not apply inside a code span, so a backtick in the text
    cannot be escaped — CommonMark's answer is a longer delimiter than any run
    within, plus a space of padding when the text itself starts or ends with a
    backtick (the renderer strips one such space from each end). The same
    padding keeps a text that starts AND ends with a space from losing them.

    A code span cannot hold a line ending safely: a blank line ends the
    paragraph, and a line starting `#`, `>` or `-` interrupts it, either of which
    leaves the opening fence unmatched and the rest of the report as prose. A
    renderer shows a line ending inside a span as a space, so that is what the
    text gets.
    """
    text = LINE_ENDING_RE.sub(" ", text)
    longest = max((len(m.group(0)) for m in BACKTICK_RUN_RE.finditer(text)), default=0)
    fence = "`" * (longest + 1)
    ticked = text.startswith("`") or text.endswith("`")
    spaced = text.startswith(" ") and text.endswith(" ") and text.strip(" ") != ""
    pad = " " if ticked or spaced else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def emit_markdown(
    items: list[dict[str, Any]],
    *,
    run_started: date,
    context_name: str,
    since_days: int,
) -> str:
    # The same cutoff source_delta filters items by. A window wider than the
    # calendar reaches back to its start instead of raising OverflowError.
    span = min(max(since_days, 0), (run_started - date.min).days)
    cutoff = run_started - timedelta(days=span)
    buckets = bucket_items(items, run_started=run_started, since=cutoff)
    prior_runs = sorted(
        {d for item in items for d in seen_dates(item) if cutoff <= d < run_started}
    )

    def history(item: dict[str, Any]) -> list[date]:
        """Sightings in the window as of this run, the ones bucketing counted. A
        later `seen:` tag (a report re-run with an earlier --run-started) is not
        part of it, and neither is one from before the window."""
        return [d for d in seen_dates(item) if cutoff <= d <= run_started]

    lines = [
        NO_CAPTURE_MARKER,
        "",
        f"## Source delta — context:{context_name}",
        "",
        f"**Window:** last {since_days} days · **This run:** {run_started.isoformat()} · "
        f"**Prior runs in window:** {len(prior_runs)} "
        f"({', '.join(d.isoformat() for d in prior_runs) or 'none'})",
        "",
    ]

    def section(title: str, key: str, formatter):
        if not buckets[key]:
            return
        lines.append(f"### {title} ({len(buckets[key])})")
        lines.append("")
        for item in buckets[key]:
            lines.append(f"- {formatter(item)}")
        lines.append("")

    section("New", "new", lambda i: f"{_md_link(i)} — first surfaced today")
    section(
        "Persisting",
        "persisting",
        lambda i: (
            f"{_md_link(i)} — seen {len(history(i))}× "
            f"({', '.join(d.isoformat() for d in history(i))})"
        ),
    )
    section(
        "Recurring (untriaged)",
        "recurring_untriaged",
        lambda i: (
            f"{_md_link(i)} — seen {len(history(i))}× over "
            f"{(history(i)[-1] - history(i)[0]).days} days; "
            "consider `/triage` if no further action is expected"
        ),
    )
    section(
        "Recurring (triaged — informational)",
        "recurring_triaged",
        lambda i: f"{_md_link(i)} — seen {len(history(i))}× (triaged)",
    )
    section(
        "Dropped since last run",
        "dropped",
        lambda i: f"{_md_link(i)} — last seen {history(i)[-1].isoformat()}, not surfaced this run",
    )

    if all(not v for v in buckets.values()):
        lines.append("_No URLs surfaced this run match prior runs in the window._")
        lines.append("")

    return "\n".join(lines)

"""Cross-module properties: what one module stores, the next must read back as itself.

Table-driven rather than hypothesis-driven: hypothesis is not a dev dependency
of this repo (`pyproject.toml` [dev] is pytest + respx), and LESSONS.md
2026-12-08 records that adding it is a separate decision.

Every property here spans at least two modules, because that is where this
codebase's defects have lived ("one rule kept in two places"):

  * extract_urls -> canonicalize -> the index key -> a Zotero item
    (url_processing, capture, sqlite_cache, zotero_client)
  * the key capture stores -> repair / retire, which judge stored keys later
  * the key capture queues -> drain, which replays it as a message
  * the raw spelling extraction returns -> claims.claim_for
  * delta's report -> capture, which reads the report back

Zotero is never contacted: every client here is a real `ZoteroClient` driven
over `httpx.MockTransport` against an in-memory library, so the client's own
request/response code runs while no network call leaves the process.

Tests marked `xfail(strict=True, raises=KnownDefect)` reproduce a real defect
and must keep failing until the source is fixed. Only the statement that shows
the defect runs inside `known_defect()`; each test's positive controls run
outside it, so a regression there fails the run instead of reading as XFAIL.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from conftest import KnownDefect, known_defect
from zotero_capture.capture import capture_message
from zotero_capture.claims import claims_for_url
from zotero_capture.delta import BUCKET_KEYS, bucket_items, emit_markdown
from zotero_capture.repair import correct_url, plan_repair, repaired_url
from zotero_capture.retire import classify
from zotero_capture.sqlite_cache import (
    enqueue_retry,
    init_db,
    lookup_url,
    peek_pending_tags,
    queue_pending_tags,
    reserve_url,
    retry_queue_entries,
    set_zotero_key,
)
from zotero_capture.url_move import move_url
from zotero_capture.url_processing import (
    NO_CAPTURE_MARKER,
    canonicalize,
    extract_urls,
    is_excluded,
    is_storable_url,
)
from zotero_capture.zotero_client import ZoteroClient

TODAY = date(2026, 12, 15)
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


# --- an in-memory Zotero library behind the real client ---------------------


class FakeLibrary:
    """Just enough of the Zotero Web API v3 for capture, add_tags and move_url.

    State lives here so a test can assert on what the library HOLDS, not only
    on which methods were called.
    """

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.versions: dict[str, int] = {}
        self.posted_urls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.rstrip("/").split("/")
        if request.method == "POST" and parts[-1] == "items":
            successful = {}
            for i, item in enumerate(json.loads(request.content)):
                key = item["key"]
                self.items[key] = dict(item)
                self.versions[key] = 1
                self.posted_urls.append(item["url"])
                successful[str(i)] = {"key": key}
            return httpx.Response(200, json={"successful": successful, "failed": {}})
        if parts[-2] == "items":
            key = parts[-1]
            if key not in self.items:
                return httpx.Response(404, json={})
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={"key": key, "version": self.versions[key], "data": self.items[key]},
                    headers={"Last-Modified-Version": str(self.versions[key])},
                )
            if request.method == "PATCH":
                if request.headers.get("If-Unmodified-Since-Version") != str(self.versions[key]):
                    return httpx.Response(412)
                self.items[key].update(json.loads(request.content))
                self.versions[key] += 1
                return httpx.Response(204)
        return httpx.Response(400, text=f"unhandled {request.method} {request.url.path}")

    def client(self) -> ZoteroClient:
        return ZoteroClient(
            api_key="k",
            library_id="1",
            library_type="user",
            web_sources_collection_key="COLL",
            transport=httpx.MockTransport(self.handler),
        )

    def tags_of(self, url: str) -> set[str]:
        (item,) = [i for i in self.items.values() if i["url"] == url]
        return {t["tag"] for t in item["tags"]}


@pytest.fixture
def db(tmp_db: Path) -> Path:
    init_db(tmp_db)
    return tmp_db


@pytest.fixture
def library(monkeypatch) -> FakeLibrary:
    # Belt and braces: the transport is mocked, but the base URL must not name
    # a real server either, so a mis-wired client fails rather than leaks.
    monkeypatch.setenv("ZOTERO_API_BASE", "https://zotero-api.invalid")
    return FakeLibrary()


def _capture(message: str, *, db: Path, zotero: ZoteroClient, today: date = TODAY):
    return capture_message(
        message=message,
        project_slug="proj",
        context="audit",
        today=today,
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda url: f"Title of {url}",
        now=NOW,
    )


# --- 1. canonicalize is a fixed point, so the index key is stable ----------


@pytest.mark.parametrize(
    "spelling, canonical",
    [
        ("https://fixturehost.org/a", "https://fixturehost.org/a"),
        ("HTTPS://FixtureHost.ORG/Path/", "https://fixturehost.org/Path"),
        ("https://fixturehost.org/", "https://fixturehost.org"),
        ("https://fixturehost.org/x/?utm_source=a&id=7#sec", "https://fixturehost.org/x?id=7"),
        ("https://fixturehost.org/x?id=7&REF=feed&Utm_Medium=e", "https://fixturehost.org/x?id=7"),
        ("https://fixturehost.org/x?flag&b=a+b%2F", "https://fixturehost.org/x?flag&b=a+b%2F"),
        ("https://fixturehost.org:0443/x", "https://fixturehost.org:443/x"),
        ("https://user:pw@FixtureHost.org/x", "https://user:pw@fixturehost.org/x"),
        ("https://[2001:DB8::1]:8443/x/", "https://[2001:db8::1]:8443/x"),
        ("https://fixturehost.org//", "https://fixturehost.org"),
    ],
)
def test_canonicalize_is_a_fixed_point(spelling, canonical):
    """canonical(spelling) is exact, and canonical(canonical) == canonical.

    A non-idempotent key would make the second sighting of a source miss its
    own row: capture canonicalises before every lookup.
    """
    assert canonicalize(spelling) == canonical
    assert canonicalize(canonical) == canonical
    # Positive control: the canonical form is still an address capture accepts.
    assert is_storable_url(canonical)


# --- 2. capture conserves sources across spellings and across runs ---------


def test_spellings_of_one_source_make_one_item_and_distinct_sources_stay_distinct(db, library):
    message = (
        "See https://FixtureHost.org/paper/ for the method. "
        "The same page is [here](https://fixturehost.org/paper#results) and "
        "https://fixturehost.org/paper?utm_source=x is it again. "
        "A different page is https://fixturehost.org/other."
    )
    with library.client() as z:
        result = _capture(message, db=db, zotero=z)

    assert library.posted_urls == [
        "https://fixturehost.org/paper",
        "https://fixturehost.org/other",
    ]
    assert (result.urls_seen, result.urls_new, result.urls_recurring) == (2, 2, 0)
    assert result.errors == []
    for url in library.posted_urls:
        row = lookup_url(db, url)
        assert row is not None and row["zotero_key"] in library.items


def test_recapturing_a_message_is_idempotent_and_conserves_counts(db, library):
    message = (
        "Method from https://fixturehost.org/a and data from "
        "[the archive](https://fixturehost.org/b). Local http://localhost:8080/x is noise."
    )
    with library.client() as z:
        first = _capture(message, db=db, zotero=z, today=date(2026, 12, 14))
        second = _capture(message, db=db, zotero=z, today=date(2026, 12, 15))

    # Conservation: every extracted URL is seen or excluded, in both runs.
    for run in (first, second):
        assert run.urls_seen + run.urls_excluded == len(extract_urls(message)) == 3
        assert run.errors == [] and run.urls_deferred == []
    assert (first.urls_new, first.urls_recurring) == (2, 0)
    # Idempotence: the second run creates nothing and tags what the first made.
    assert (second.urls_new, second.urls_recurring) == (0, 2)
    assert library.posted_urls == ["https://fixturehost.org/a", "https://fixturehost.org/b"]
    for url in library.posted_urls:
        assert {"seen:2026-12-14", "seen:2026-12-15"} <= library.tags_of(url)
        row = lookup_url(db, url)
        assert (row["first_seen"], row["last_seen"]) == ("2026-12-14", "2026-12-15")


# --- 3. what capture stores, repair and retire must leave alone -------------


def _writes(steps) -> list[tuple[str, str, str]]:
    """The steps apply_repair would WRITE. A "skip" is listed and never applied."""
    return [(s.url, s.action, s.corrected) for s in steps if s.action != "skip"]


# A row the OLD extractor damaged (kept bold emphasis). Repair exists for it.
LEGACY_DAMAGED = "https://fixturehost.org/abs/2602.06718)**"


@pytest.mark.parametrize(
    "message, stored",
    [
        ("Read https://fixturehost.org/release_ today.", "https://fixturehost.org/release_"),
        (
            "See https://en.wikipedia.org/wiki/Aestivation_(botany).",
            "https://en.wikipedia.org/wiki/Aestivation_(botany)",
        ),
        ("See [p](https://fixturehost.org/s?q=a+b) now.", "https://fixturehost.org/s?q=a+b"),
        ("Glob <https://fixturehost.org/path*> here.", "https://fixturehost.org/path*"),
        pytest.param(
            # test_extraction_ast.py::test_an_asterisk_that_is_url_data_survives
            # asserts capture keeps this "**" as URL data; repair then strips it.
            "Search <https://fixturehost.org/s?q=**> here.",
            "https://fixturehost.org/s?q=**",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="repair.correct_url strips a trailing '**' that capture stored as URL data",
            ),
            id="autolink-double-asterisk",
        ),
        pytest.param(
            # An autolink fixes the URL's extent explicitly, so the ")" is cited.
            "Spec <https://fixturehost.org/a)> here.",
            "https://fixturehost.org/a)",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="repair.correct_url strips an autolink's ')' that capture stored as cited",
            ),
            id="autolink-closing-paren",
        ),
    ],
)
def test_every_url_capture_stores_is_left_alone_by_repair_and_retire(message, stored):
    """capture-stored => canonical, storable, not excluded, and no repair/retire step.

    Repair rewrites the Zotero item's URL and the index key. If it "repairs" a
    URL capture accepted today, it moves a correctly cited source to an address
    nobody cited.
    """
    # Positive control: repair is not a no-op -- a genuinely damaged legacy row
    # is planned for a rewrite to its exact corrected form.
    (legacy_step,) = plan_repair([{"url_canonical": LEGACY_DAMAGED, "zotero_key": "K1"}])
    assert (legacy_step.action, legacy_step.corrected) == (
        "rewrite",
        "https://fixturehost.org/abs/2602.06718",
    )

    captured = [canonicalize(u) for u in extract_urls(message)]
    assert captured == [stored]
    assert canonicalize(stored) == stored
    assert is_storable_url(stored) and not is_excluded(stored)
    assert classify(stored) == ("", "")
    with known_defect():
        assert repaired_url(stored) == ""
        assert _writes(plan_repair([{"url_canonical": stored, "zotero_key": "K2"}])) == []


# --- 4. one source, cited as a link or in prose, is one item ----------------


@pytest.mark.parametrize(
    "url",
    [
        "https://en.wikipedia.org/wiki/Aestivation_(botany)",
        pytest.param(
            "https://de.wikipedia.org/wiki/München",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="a link destination is percent-encoded by markdown-it, prose is not: "
                "one non-ASCII source becomes two Zotero items",
            ),
            id="non-ascii-path",
        ),
        pytest.param(
            "https://münchen.fixturehost.org/stadt",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="a link destination's IDN host is punycoded by markdown-it, prose is not: "
                "one source becomes two Zotero items",
            ),
            id="idn-host",
        ),
    ],
)
def test_a_link_and_a_bare_citation_of_one_source_share_one_item(db, library, url):
    with library.client() as z:
        # Positive control: an ASCII source cited both ways is ONE item, tagged
        # on its second sighting.
        ascii_url = "https://fixturehost.org/wiki/Munich"
        _capture(f"See [Munich]({ascii_url}) for figures.", db=db, zotero=z)
        again = _capture(f"Also {ascii_url} for maps.", db=db, zotero=z)
        assert library.posted_urls == [ascii_url]
        assert (again.urls_new, again.urls_recurring) == (0, 1)

        first = _capture(f"See [the article]({url}) for figures.", db=db, zotero=z)
        second = _capture(f"Also {url} for maps.", db=db, zotero=z)

    with known_defect():
        assert (first.urls_new, second.urls_new, second.urls_recurring) == (1, 0, 1)
        assert len(library.posted_urls) == 2


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="markdown emphasis inside a bare URL (`__init__`) truncates it to the parent "
    "directory, which capture then POSTs as a citation",
)
def test_a_bare_url_holding_emphasis_delimiters_is_captured_whole(db, library):
    url = "https://github.com/python/cpython/blob/main/Lib/json/__init__.py"
    with library.client() as z:
        # Positive controls: the same URL as a link destination is kept whole,
        # and a single intraword underscore in prose is URL data.
        _capture(f"See [json]({url}) for the loader.", db=db, zotero=z)
        _capture("Tag https://fixturehost.org/release_1_0 shipped.", db=db, zotero=z)
        assert library.posted_urls == [url, "https://fixturehost.org/release_1_0"]

        library.posted_urls.clear()
        drop = "https://github.com/python/cpython/blob/main/Lib/email/__init__.py"
        _capture(f"The email loader is {drop} in the stdlib.", db=db, zotero=z)

    with known_defect():
        assert library.posted_urls == [drop]


# --- 5. what capture queues, drain must replay as the SAME url --------------


def _run_drain(monkeypatch, tmp_path: Path, db: Path, library: FakeLibrary) -> list[str]:
    """Drive scripts/drain_queue.py:main for real, with only its I/O seams swapped."""
    import drain_queue

    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path / "state"))
    # The real one attaches a handler to the package logger for the rest of the
    # process, which test_cli_logging then sees. Not what is under test here.
    monkeypatch.setattr(drain_queue, "configure_cli_logging", lambda: None)
    monkeypatch.setattr(drain_queue, "load_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(drain_queue, "build_client", lambda config, timeout: library.client())
    monkeypatch.setattr(drain_queue, "build_fetch_client", lambda timeout: nullcontext(None))
    monkeypatch.setattr(drain_queue, "fetch_title", lambda url, client=None: f"Title of {url}")
    monkeypatch.setattr(sys, "argv", ["drain-queue"])
    assert drain_queue.main() == 0
    return [e["url_canonical"] for e in retry_queue_entries(db)]


def _enqueue(db: Path, url: str) -> None:
    assert enqueue_retry(
        db,
        url_canonical=url,
        project="proj",
        context="audit",
        seen_date="2026-12-01",
        error="simulated 503",
        now="2026-12-01T09:00:00+00:00",
    )


@pytest.mark.parametrize(
    "message",
    [
        "Release notes are at [v2](https://fixturehost.org/notes/v2) today.",
        pytest.param(
            "Release notes are at [v1](https://fixturehost.org/notes/v1.) today.",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="drain replays the queued key as prose, which trims its trailing '.': "
                "a different URL is POSTed and the queued one is never written",
            ),
            id="trailing-period",
        ),
        pytest.param(
            "See [json](https://github.com/python/cpython/blob/main/Lib/json/__init__.py).",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="drain replays the queued key as prose, where `__init__` is emphasis: "
                "the parent directory is POSTed and the queued URL is never written",
            ),
            id="emphasis-in-path",
        ),
    ],
)
def test_drain_recovers_exactly_the_url_capture_queued(monkeypatch, tmp_path, db, library, message):
    """capture's key -> retry queue -> drain replay -> the same key in Zotero."""
    (queued,) = [canonicalize(u) for u in extract_urls(message)]
    control = "https://fixturehost.org/plain"
    _enqueue(db, control)
    _enqueue(db, queued)

    remaining = _run_drain(monkeypatch, tmp_path, db, library)

    # Positive control: a plain queued URL is POSTed as itself, filed under
    # its ORIGINAL sighting date, and dequeued.
    assert control in library.posted_urls
    assert "seen:2026-12-01" in library.tags_of(control)
    assert lookup_url(db, control)["zotero_key"] in library.items
    assert control not in remaining

    # The queued URL, and no other, is what reaches Zotero, and only then does
    # the entry leave the queue. (Since d47b832 drain no longer dequeues a URL
    # whose replay filed something else; the replay itself still does.)
    with known_defect():
        assert sorted(library.posted_urls) == sorted([control, queued])
        assert lookup_url(db, queued) is not None
        assert remaining == []


# --- 6. the claim stored is the sentence that cited THAT url ---------------


def _claims(db: Path, url: str) -> list[str]:
    return [row["claim"] for row in claims_for_url(db, url)]


@pytest.mark.parametrize(
    "message, canonical",
    [
        pytest.param(
            "See [the Munich article](https://de.wikipedia.org/wiki/München) for the census.",
            "https://de.wikipedia.org/wiki/M%C3%BCnchen",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="claim_for searches the message for the parser's percent-encoded href, "
                "which is not in the text, so the claim is silently dropped",
            ),
            id="percent-encoded",
        ),
        pytest.param(
            "Read [the paging docs](https://fixturehost.org/s?a=1&amp;b=2) before looping.",
            "https://fixturehost.org/s?a=1&b=2",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="claim_for searches for the entity-decoded href, which is not in the text, "
                "so the claim is silently dropped",
            ),
            id="entity-decoded",
        ),
        pytest.param(
            r"Read [the guide](https://fixturehost.org/a\_b) before installing.",
            "https://fixturehost.org/a_b",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="claim_for searches for the unescaped href, which is not in the text, "
                "so the claim is silently dropped",
            ),
            id="backslash-escaped",
        ),
    ],
)
def test_a_claim_is_recorded_for_a_link_whose_destination_the_parser_rewrote(
    db, library, message, canonical
):
    with library.client() as z:
        # Positive control: an untouched link destination records its sentence.
        plain = "See [the notes](https://fixturehost.org/notes) for the census."
        assert _capture(plain, db=db, zotero=z).claims_recorded == 1
        assert _claims(db, "https://fixturehost.org/notes") == [plain]

        result = _capture(message, db=db, zotero=z)

    assert library.posted_urls[-1] == canonical
    with known_defect():
        assert result.claims_recorded == 1
        assert _claims(db, canonical) == [message]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="claim_for takes the FIRST textual occurrence, so a URL that prefixes an "
    "earlier URL is filed under the earlier URL's sentence",
)
def test_a_claim_is_the_sentence_of_its_own_url_not_an_earlier_one_it_prefixes(db, library):
    child = "https://fixturehost.org/docs/install"
    parent = "https://fixturehost.org/docs"
    message = f"The setup steps are in {child} for Linux. The index {parent} lists every page."
    with library.client() as z:
        result = _capture(message, db=db, zotero=z)

    # Positive control: the first URL's claim is its own sentence.
    assert result.claims_recorded == 2
    assert _claims(db, child) == [f"The setup steps are in {child} for Linux."]

    with known_defect():
        assert _claims(db, parent) == [f"The index {parent} lists every page."]


# --- 7. repair is idempotent: a repaired row needs no second repair --------


@pytest.mark.parametrize(
    "damaged, repaired",
    [
        ("https://fixturehost.org/abs/2602.06718)**", "https://fixturehost.org/abs/2602.06718"),
        ("https://fixturehost.org/bios/**", "https://fixturehost.org/bios"),
        ("https://fixturehost.org/p)", "https://fixturehost.org/p"),
        ("https://fixturehost.org/a?id=1&utm_source=x**", "https://fixturehost.org/a?id=1"),
        ("https://cloud.fixturehost.org\\", "https://cloud.fixturehost.org"),
        # The excess ")" sits in front of a "/" that canonicalize removes, so
        # one strip pass is not enough: correct_url must repeat to a fixed point.
        ("https://fixturehost.org/a)/**", "https://fixturehost.org/a"),
    ],
)
def test_repair_reaches_a_fixed_point_in_one_pass(damaged, repaired):
    # Positive control: a healthy URL is not touched at all.
    assert repaired_url("https://fixturehost.org/release_") == ""

    assert repaired_url(damaged) == repaired
    assert correct_url(repaired) == repaired
    assert repaired_url(repaired) == ""
    assert _writes(plan_repair([{"url_canonical": repaired, "zotero_key": "K"}])) == []


# --- 8. move_url moves BOTH stores and conserves queued provenance ----------


@contextmanager
def _connect(path: Path):
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        yield conn
    finally:
        conn.close()


def test_move_url_moves_both_stores_and_conserves_pending_tags(db, library):
    old = "https://fixturehost.org/abs/1)**"
    new = "https://fixturehost.org/abs/1"
    with library.client() as z:
        key = z.post_webpage_item(url_canonical=old, title=old, access_date="2026-12-01", tags=[])
        assert reserve_url(db, old, date(2026, 12, 1), pending_key=key, now=NOW)
        assert set_zotero_key(db, old, key, pending_key=key)
        queue_pending_tags(db, old, ["seen:2026-12-02", "project:a"])
        # A sighting already queued under the NEW address must survive the union.
        queue_pending_tags(db, new, ["project:a", "context:b"])

        # Negative: a stale plan (the item moved under us) changes neither store.
        assert move_url(
            db, z, zotero_key=key, old="https://elsewhere.org/x", new=new, connect=_connect
        )
        assert library.items[key]["url"] == old
        assert lookup_url(db, old)["zotero_key"] == key and lookup_url(db, new) is None

        # Positive: the real move.
        assert move_url(db, z, zotero_key=key, old=old, new=new, connect=_connect) == ""

    assert library.items[key]["url"] == new
    # The sentinel title follows the URL, so the item still reads unresolved.
    assert library.items[key]["title"] == new
    assert lookup_url(db, old) is None
    assert lookup_url(db, new)["zotero_key"] == key
    assert peek_pending_tags(db, old) == []
    assert peek_pending_tags(db, new) == ["context:b", "project:a", "seen:2026-12-02"]


# --- 9. delta: a partition of items, and a report that cites nothing -------


def _item(url: str, seen: list[str], *, title: str = "", triaged: bool = False) -> dict:
    tags = [{"tag": f"seen:{d}"} for d in seen] + ([{"tag": "triaged"}] if triaged else [])
    return {"data": {"title": title or f"Title {url}", "url": url, "tags": tags}}


@pytest.mark.parametrize(
    "seen, triaged, bucket",
    [
        (["2026-12-15"], False, "new"),
        (["2026-12-10", "2026-12-15"], False, "persisting"),
        (["2026-12-01", "2026-12-10", "2026-12-15"], False, "recurring_untriaged"),
        (["2026-12-01", "2026-12-10", "2026-12-15"], True, "recurring_triaged"),
        (["2026-12-10"], False, "dropped"),
        (["2026-12-01", "2026-12-10"], True, "dropped"),
        (["2026-12-20"], False, None),
        ([], False, None),
    ],
)
def test_delta_buckets_are_a_partition(seen, triaged, bucket):
    """Each item lands in at most one bucket, and the right one."""
    run = date(2026, 12, 15)
    target = _item("https://fixturehost.org/t", seen, triaged=triaged)
    # Positive control in the same run: a plainly new item is bucketed "new".
    control = _item("https://fixturehost.org/c", ["2026-12-15"])
    buckets = bucket_items([target, control], run_started=run)

    assert set(buckets) == set(BUCKET_KEYS)
    assert buckets["new"].count(control) == 1
    placed = [k for k in BUCKET_KEYS if target in buckets[k]]
    assert placed == ([bucket] if bucket else [])
    assert sum(len(v) for v in buckets.values()) == 1 + (1 if bucket else 0)


@pytest.mark.parametrize(
    "title",
    [
        "Plain title",
        "https://fixturehost.org/junk-title-is-a-url",
        "a `tick` and [here](https://fixturehost.org/inline)",
        "line one\nhttps://fixturehost.org/one-newline",
        pytest.param(
            "Heading\n\nhttps://fixturehost.org/after-blank-line",
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="delta._code_span cannot span a blank line, so a Zotero title holding one "
                "puts the title's URL and the reported item's URL back into prose",
            ),
            id="blank-line-title",
        ),
    ],
)
def test_a_delta_report_cites_nothing_even_without_its_marker(db, library, title):
    """delta -> capture: the structural layer alone must keep the report inert.

    url_processing documents the marker as the BACKUP: "one that gets summarised
    loses its marker. Neither layer is sufficient alone."
    """
    items = [_item("https://fixturehost.org/reported", ["2026-12-15"], title=title)]
    report = emit_markdown(items, run_started=TODAY, context_name="audit", since_days=7)

    # Positive control: with the marker leading, capture refuses the report.
    with library.client() as z:
        assert _capture(report, db=db, zotero=z).urls_seen == 0
    assert library.posted_urls == []
    # ...and the reported URL is really in the text, so [] below means something.
    assert "https://fixturehost.org/reported" in report

    with known_defect():
        assert extract_urls(report.replace(NO_CAPTURE_MARKER, "", 1)) == []

"""Audit: hostile and malformed input at the public entry points.

Truncated, oversized, wrong-type, unicode, path-traversal and injection-shaped
inputs, fed to the functions and CLIs that take input from outside this
process: the hook's stdin and environment, Zotero's API responses, the
registry and journal files other runs leave behind, cited text, and CLI flags.

Test-only. Every Zotero and network call goes to an in-process
`httpx.MockTransport` or a `MagicMock`; nothing reaches a real library.

Tests marked `xfail(strict=True)` reproduce a real bug in the code as it
stands. The positive control in each comes FIRST, and each was run with
`pytest --runxfail` against this tree and seen to fail at its defect line,
after the control had passed. Each pins `raises=KnownDefect`, and only the
statement that reproduces the defect runs inside `known_defect(...)`, so a
regressed positive control fails the run instead of reading as xfail
(conftest.py, test_xfail_discipline.py). When a bug is fixed its test passes,
strict mode turns that into a failure, and the marker comes off.

The unmarked tests are guards: hostile inputs the code already handles, pinned
with exact values. Each was seen to fail on a scratch copy of the tree with
the guarding line mutated; the docstring says where a case is held by a
library rather than by this repo's code.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from conftest import PLUGIN_ROOT, KnownDefect, clean_env, known_defect
from zotero_capture import cli, health, health_cli
from zotero_capture.capture import capture_message
from zotero_capture.claims import record_claim, search_claims
from zotero_capture.config import ConfigError, load_config
from zotero_capture.delta import emit_markdown
from zotero_capture.github_visibility import repo_slug
from zotero_capture.opjournal import OperationJournal, journal_path, unfinished_operations
from zotero_capture.project_slug import derive_slug
from zotero_capture.registry import resolve_pinned
from zotero_capture.snapshot import parent_url
from zotero_capture.sqlite_cache import (
    init_db,
    insert_url,
    retry_queue_entries,
    rows_needing_hash,
)
from zotero_capture.title_fetcher import _doi_title
from zotero_capture.url_processing import canonicalize, extract_urls, is_excluded
from zotero_capture.zotero_client import ZoteroClient, ZoteroError

CAPTURE_MAIN = PLUGIN_ROOT / "scripts" / "zotero_capture_main.py"
SOURCE_DELTA = PLUGIN_ROOT / "scripts" / "source_delta.py"

PAPER = "https://fixturehost.org/paper"
KEY = "ABCD2345"


def _client(handler, *, seen: list | None = None) -> ZoteroClient:
    """A real ZoteroClient whose every request goes to `handler`, in process."""

    def record(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((request.method, request.url.path))
        return handler(request)

    return ZoteroClient(
        api_key="fake",
        library_id="1",
        library_type="user",
        web_sources_collection_key="COLL2345",
        transport=httpx.MockTransport(record),
    )


def _events(state: Path) -> list[str]:
    """The `event` names written to a state dir's capture.log, in order."""
    try:
        text = (state / "capture.log").read_text()
    except FileNotFoundError:
        return []
    out = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("event"):
            out.append(record["event"])
    return out


# --- the hook's own inputs: environment and stdin ----------------------------


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="cli._worker_deadline: str.isdigit() admits '²' and 4300+ digit values that int() rejects",
)
@pytest.mark.parametrize("raw", ["²", "9" * 5000])
def test_a_deadline_that_is_digits_but_not_an_int_falls_back(monkeypatch, raw):
    """`_worker_deadline` guards `int(raw)` with `raw.isdigit()`, which is True
    for a superscript two and for a 5000-digit string; int() refuses both. The
    function exists to fall back to the default on a bad value, and it does for
    "x", "0" and "-5"."""
    # Positive controls: an ordinary override is honoured, and the inputs the
    # guard was written for fall back.
    for value, expected in [("45", 45), ("0", 120), ("-5", 120), ("x", 120), ("", 120)]:
        monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", value)
        assert cli._worker_deadline() == expected

    monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", raw)
    with known_defect(ValueError):
        assert cli._worker_deadline() == cli.WORKER_DEADLINE_S


def _run_capture_cli(state: Path, stdin: bytes, **extra_env: str) -> subprocess.CompletedProcess:
    """The hook's invocation, for real: a fork, a worker, no credentials.

    With no credentials the worker's first act after arming its deadline is to
    record `configuration-error`, so that event is the proof the worker got
    past `_detach`. `run` returns only when the worker closes the inherited
    stderr pipe, i.e. when it has exited.
    """
    env = clean_env(state)
    env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(CAPTURE_MAIN), "--origin", "user", "--message-from-stdin", "--detach"],
        input=stdin,
        capture_output=True,
        env=env,
        timeout=60,
    )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="cli._detach: the worker's signal.alarm(_worker_deadline()) raises ValueError on '²' and the capture is lost",
)
def test_a_detached_worker_survives_an_unparseable_deadline(tmp_path):
    """Real execution of the hook path. The hook process returns 0 either way;
    the bug is in the worker, which dies with a traceback before it does any
    work, so the citation is dropped while the hook reported success."""
    ok = tmp_path / "ok"
    good = _run_capture_cli(
        ok, b"see https://fixturehost.org/a", ZOTERO_CAPTURE_WORKER_DEADLINE_S="45"
    )
    # Positive control: a parseable deadline gets the worker to its first event.
    assert good.returncode == 0
    assert _events(ok) == ["configuration-error"]

    bad = tmp_path / "bad"
    run = _run_capture_cli(
        bad, b"see https://fixturehost.org/a", ZOTERO_CAPTURE_WORKER_DEADLINE_S="²"
    )
    # The hook itself exits 0 either way; the defect is in the worker it forked.
    assert run.returncode == 0
    with known_defect():
        assert b"Traceback" not in run.stderr
    assert _events(bad) == ["configuration-error"]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="cli.main --detach reads stdin before its try, so undecodable input escapes the never-block guard (exit 1)",
)
def test_undecodable_stdin_on_the_detach_path_does_not_escape_main(tmp_path):
    """Without --detach, stdin is read inside main's handler and a decode error
    returns 0. With --detach, the hooks' mode, it is read before that handler,
    so a UnicodeDecodeError leaves main as a traceback and exit 1.

    Reachability: the shipped hooks pipe jq output, which is valid UTF-8, so
    this needs a direct CLI caller. PYTHONIOENCODING pins the strict UTF-8
    decoding a UTF-8 locale gives, independent of the host's locale."""
    ok = tmp_path / "ok"
    good = _run_capture_cli(
        ok, "see https://fixturehost.org/café".encode(), PYTHONIOENCODING="utf-8:strict"
    )
    # Positive control: valid UTF-8 detaches and the worker runs.
    assert good.returncode == 0
    assert _events(ok) == ["configuration-error"]

    bad = tmp_path / "bad"
    run = _run_capture_cli(
        bad, b"see https://fixturehost.org/a \xff\xfe", PYTHONIOENCODING="utf-8:strict"
    )
    with known_defect():
        assert b"UnicodeDecodeError" not in run.stderr
    assert run.returncode == 0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("nan", timedelta(hours=health_cli.DEFAULT_WINDOW_HOURS)),
        ("inf", health_cli.MAX_WINDOW),
        ("1e20", health_cli.MAX_WINDOW),
    ],
)
def test_a_health_window_float_cannot_represent_falls_back(monkeypatch, raw, expected):
    """`_window` caught the ValueError of float("x") and used 24 hours, but a
    value float() accepts and timedelta cannot hold raised past it, out of
    `main`: the hook then printed "the health check itself failed" instead of
    checking anything. NaN is no number, so it means the default; a value too
    wide for a timedelta means "everything", which is MAX_WINDOW."""
    # Positive controls: an ordinary value, junk, and a negative are handled.
    for value, hours in [("48", 48.0), ("x", 24.0), ("-3", 0.0)]:
        monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", value)
        assert health_cli._window() == timedelta(hours=hours)

    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raw)
    assert health_cli._window() == expected


# --- files other runs (or other programs) leave behind -----------------------

NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
REFUSAL = json.dumps(
    {
        "ts": "2026-12-15T11:00:00+0000",
        "event": "capture-bootstrap-error",
        "detail": "x",
        "version": "0.66.0",
    }
)
REFUSAL_WARNING = [
    "1 refusal(s) recorded in the last 24 hours (capture-bootstrap-error; "
    "newest 2026-12-15T11:00:00+00:00) — capture declined to write rather than writing"
]


# Nesting no interpreter build can decode. Through 3.13 the JSON decoder's
# limit is a recursion COUNT, and 100k levels overrun it; from 3.14 it is the
# C stack, and CI's 3.14.4 build decoded 100k levels inside 8 MB. A million
# levels would need under 9 bytes of stack per level, so every build raises.
DEEP = "[" * 1_000_000 + "]" * 1_000_000


def _evaluate(lines: list[str]) -> list[str]:
    return health.evaluate(lines, pinned_root=None, now=NOW, window=timedelta(hours=24))


def test_wrong_type_log_lines_are_skipped_not_fatal():
    """Guard. Valid JSON of every wrong shape, and a `ts` of every wrong type,
    is skipped one line at a time and counted as seen-but-not-a-record."""
    junk = [
        "[1, 2]\n",
        '"text"\n',
        "5\n",
        "null\n",
        '{"ts": 5}\n',
        '{"ts": ["x"]}\n',
        '{"ts": "nope"}\n',
    ]
    stats: dict = {}
    records = list(health._each([*junk, REFUSAL + "\n"], stats))
    assert [r["event"] for r, _ in records] == ["capture-bootstrap-error"]
    assert stats["lines"] == 8 and stats["records"] == 1
    # Positive control: the record among the junk still produces its warning.
    assert _evaluate([*junk, REFUSAL + "\n"]) == REFUSAL_WARNING


def test_one_deeply_nested_log_line_does_not_blind_the_health_check():
    """Regression guard: fixed on master by c3b2c5d, fix(health).

    `_each` promises "one corrupt line must not blind the rest". capture.log
    is where the hooks append stderr, so it holds whatever was written there.
    A line of nested brackets deep enough to exhaust the JSON decoder's
    recursion raises out of `evaluate` and the refusal after it is never seen."""
    # Positive control: shallow nesting is skipped and the refusal is reported.
    assert _evaluate(["[" * 50 + "]" * 50 + "\n", REFUSAL + "\n"]) == REFUSAL_WARNING

    deep = DEEP + "\n"
    assert _evaluate([deep, REFUSAL + "\n"]) == REFUSAL_WARNING


def _registry(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="registry.resolve_pinned: a NUL installPath (ValueError) or deep nesting (RecursionError) escapes the (None, None) contract",
)
@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"plugins": {"zotero-provenance@m": [{"installPath": "/tmp/a\u0000b"}]}}),
        DEEP,
    ],
    ids=["nul-in-installPath", "deeply-nested"],
)
def test_a_registry_that_names_no_usable_path_is_unknown(tmp_path, body):
    """`resolve_pinned` documents (None, None) for an unreadable registry and
    catches OSError from `Path.resolve` and OSError/ValueError from json. A NUL
    makes `resolve` raise ValueError, and nesting makes json raise
    RecursionError. `staleness` wraps the call; `health_cli._installed` does
    not, so the health check crashes on either file."""
    target = tmp_path / "root"
    target.mkdir()
    good = _registry(
        tmp_path / "good.json",
        json.dumps({"plugins": {"zotero-provenance@m": [{"installPath": str(target)}]}}),
    )
    # Positive controls: a usable entry resolves; a malformed one is unknown.
    assert resolve_pinned(own_root=None, registry_path=good) == (target.resolve(), None)
    wrong_type = _registry(
        tmp_path / "wrong.json",
        json.dumps({"plugins": {"zotero-provenance@m": [{"installPath": 5}]}}),
    )
    assert resolve_pinned(own_root=None, registry_path=wrong_type) == (None, None)

    bad = _registry(tmp_path / "bad.json", body)
    with known_defect(ValueError, RecursionError):
        assert resolve_pinned(own_root=None, registry_path=bad) == (None, None)


def test_a_journal_line_that_is_not_an_object_is_skipped(tmp_path):
    """Regression guard: fixed on master by 6a26033, fix(opjournal).

    `read_events` skips undecodable lines so one bad line cannot make the
    journal unreadable, but keeps any valid JSON, and `unfinished_operations`
    then calls `.get` on a list. `health_cli.main` calls it unguarded, so the
    health check crashes instead of reporting the interrupted run."""
    db = tmp_path / "i.db"
    interrupted = OperationJournal(db, "retire", args="--apply")
    interrupted.__enter__()  # a run killed before its end record
    interrupted.step(target=KEY, action="trash", before={"url": PAPER})
    path = journal_path(db)

    # Positive control: a torn (undecodable) line is skipped and the open run reported.
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"event": "st\n')
    [op] = unfinished_operations(db)
    assert (op["command"], op["steps"], op["last_target"]) == ("retire", 1, KEY)

    with path.open("a", encoding="utf-8") as fh:
        fh.write("[]\n")
    [op] = unfinished_operations(db)
    assert (op["command"], op["steps"], op["last_target"]) == ("retire", 1, KEY)


# --- Zotero API responses ----------------------------------------------------


def _capture_once(db: Path, zotero) -> tuple[list[tuple[str, str]], list[str]]:
    result = capture_message(
        message=f"see {PAPER}",
        project_slug="p",
        context=None,
        today=date(2026, 12, 15),
        db_path=db,
        zotero=zotero,
        title_fetcher=lambda url: url,
    )
    return (
        [(e.code, e.url) for e in result.errors],
        [e["url_canonical"] for e in retry_queue_entries(db)],
    )


@pytest.mark.parametrize(
    "response",
    [
        lambda: httpx.Response(200, text="<html>captive portal</html>"),
        lambda: httpx.Response(200, json=[]),
        lambda: httpx.Response(200, json={"version": 3, "data": None}),
    ],
    ids=["html", "json-list", "data-null"],
)
def test_a_garbled_2xx_on_the_recurring_path_is_queued_like_a_5xx(tmp_path, response):
    """Regression guard: fixed on master by 6b4f7a3, fix(zotero_client).

    A recurring citation re-tags the item with GET then PATCH. A 500 on the
    GET is a ZoteroError, and capture queues the URL so a drain can apply the
    sighting later. The same GET answered 200 with a body that is not an item
    (a proxy's HTML page, a list, a null `data`) raises JSONDecodeError or
    AttributeError instead: capture files it as `unexpected` and queues
    nothing, so the `seen:` tag for this citation is gone."""

    def run(name: str, get_response) -> tuple[list[tuple[str, str]], list[str]]:
        db = tmp_path / f"{name}.db"
        init_db(db)
        insert_url(db, PAPER, KEY, date(2026, 12, 1))

        def handler(request: httpx.Request) -> httpx.Response:
            return get_response() if request.method == "GET" else httpx.Response(204)

        with _client(handler) as zotero:
            return _capture_once(db, zotero)

    # Positive control: a 5xx is a ZoteroError and the URL is queued.
    assert run("5xx", lambda: httpx.Response(500, text="boom")) == (
        [("zotero_error", PAPER)],
        [PAPER],
    )

    assert run("garbled", response) == ([("zotero_error", PAPER)], [PAPER])


def _item(key: str) -> dict:
    return {"key": key, "version": 1, "data": {"key": key, "url": f"https://fixturehost.org/{key}"}}


@pytest.mark.parametrize("page", [{}, {"message": "rate limited"}], ids=["empty-object", "object"])
def test_a_collection_page_that_is_not_a_list_is_an_error(page):
    """Regression guard: fixed on master by 6b4f7a3, fix(zotero_client).

    The method raises rather than return a partial sweep, "a partial sweep
    reported as a complete one is worse than an error". A second page that is
    a JSON object instead of a list ends the walk with `len(page) < limit`
    (a silent truncation for `{}`) or yields the object's KEYS as items."""

    def pages(second):
        def handler(request: httpx.Request) -> httpx.Response:
            start = int(request.url.params["start"])
            return httpx.Response(
                200, json=[_item("AAAA2222"), _item("BBBB3333")] if start == 0 else second
            )

        return handler

    # Positive control: a short list page ends the walk with every item seen.
    with _client(pages([_item("CCCC4444")])) as zotero:
        walked = list(zotero.iter_collection_items(limit=2, retry_sleep_s=0))
    assert [i["key"] for i in walked] == ["AAAA2222", "BBBB3333", "CCCC4444"]

    with _client(pages(page)) as zotero, pytest.raises(ZoteroError):
        list(zotero.iter_collection_items(limit=2, retry_sleep_s=0))


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="zotero_client.post_webpage_item returns any server-supplied key; ZOTERO_KEY_RE exists but nothing checks it",
)
def test_a_returned_key_that_is_not_a_zotero_key_is_refused():
    """The client chooses the item key and posts it; the key it RETURNS is read
    back from the response and stored as the row's zotero_key, then spliced
    into every later write path (see the next test). A response naming
    "../collections/COLL2345" is returned as the item's key."""

    def answering(key):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"successful": {"0": {"key": key}}, "failed": {}})

        return handler

    kwargs = dict(url_canonical=PAPER, title="T", access_date="2026-12-15", tags=[], item_key=KEY)
    # Positive control: a well-formed key comes back as the item key.
    with _client(answering(KEY)) as zotero:
        assert zotero.post_webpage_item(**kwargs) == KEY

    with _client(answering("../collections/COLL2345")) as zotero:
        with known_defect(pytest.fail.Exception), pytest.raises(ZoteroError):
            zotero.post_webpage_item(**kwargs)


def test_an_item_key_cannot_address_anything_but_an_item():
    """Regression guard: fixed on master by 6b4f7a3, fix(zotero_client).

    `delete_item` builds `/items/{key}`, and httpx resolves dot segments, so
    a key of "../collections/COLL2345" reaches the collection endpoint: the GET
    reads the collection (which carries no `deleted` flag), and the DELETE that
    follows is sent to the collection and reported as True. Keys reach these
    calls from index rows, and capture stores whatever key the POST response
    returned (previous test). The fake answers every request; what is asserted
    is only where the client sends them."""
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, json={"version": 7, "data": {}}, headers={"Last-Modified-Version": "7"}
            )
        return httpx.Response(204)

    # Positive control: a real key is read and deleted under /items/.
    with _client(handler, seen=seen) as zotero:
        assert zotero.delete_item(KEY) is True
    assert seen == [("GET", f"/users/1/items/{KEY}"), ("DELETE", f"/users/1/items/{KEY}")]

    seen.clear()
    with _client(handler, seen=seen) as zotero:
        try:
            deleted = zotero.delete_item("../collections/COLL2345")
        except (ZoteroError, ValueError):
            deleted = None
    assert [p for _, p in seen if not p.startswith("/users/1/items/")] == []
    assert deleted is not True


# The guards below check every case in ONE assertion, a dict of input to
# result, so a regression reports all the cases it broke at once rather than
# stopping at the first (LESSONS.md, 2026-09-16). They are single tests, not
# parametrized ones, because the README's stated test count is checked to 10%.


def _doi_title_of(payload: object) -> str | None:
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json=payload))
    with httpx.Client(transport=transport) as c:
        return _doi_title(c, "https://doi.org/10.1000/x")


def test_a_doi_payload_of_the_wrong_shape_is_no_title():
    """Guard. CSL-JSON from doi.org is another server's JSON; every wrong shape
    is "no title", never an exception and never a str() of the wrong value."""
    wrong = [{"title": []}, {"title": 5}, {"title": {"x": 1}}, [1, 2], "text", {"title": "  "}, {}]
    assert {json.dumps(p): _doi_title_of(p) for p in wrong} == {json.dumps(p): None for p in wrong}
    # Positive control: CSL's list-of-forms takes the first form.
    assert _doi_title_of({"title": ["  Primary  ", "Alternate"]}) == "Primary"


# --- cited text and what is written from it ----------------------------------

NOT_HTTP = [
    "javascript:alert(1)",
    "[x](javascript:alert(1))",
    "<javascript:alert(1)>",
    "file:///etc/passwd",
    "[x](file:///etc/passwd)",
    "data:text/html,<script>alert(1)</script>",
    "ftp://fixturehost.org/x",
]


def test_injection_shaped_schemes_are_never_cited():
    """Guard. Only http(s) is a source; every other scheme, bare or as a
    markdown destination, extracts to nothing.

    Held in layers: markdown-it refuses javascript:/file:/data: destinations and
    linkify does not recognise them bare, so removing this repo's two scheme
    checks (`is_storable_url`, `bare_urls`) fails only the ftp case, which
    linkify does recognise. The other cases pin the end-to-end result against a
    parser upgrade."""
    assert {t: extract_urls(t) for t in NOT_HTTP} == {t: [] for t in NOT_HTTP}
    # Positive control: the same sentences with a real citation still yield it.
    real = "https://fixturehost.org/z"
    assert {t: extract_urls(f"{t} and {real}") for t in NOT_HTTP} == {t: [real] for t in NOT_HTTP}


NOT_PUBLIC = [
    "http://127.0.0.1/x",
    "http://2130706433/x",
    "http://0x7f000001/x",
    "http://[::ffff:127.0.0.1]/x",
    "http://[::1]/x",
    "http://10.0.0.1/x",
    "http://169.254.169.254/latest/meta-data",
]


def test_alternate_spellings_of_private_addresses_are_excluded():
    """Guard. Decimal, hex, v4-mapped and metadata-service spellings of
    non-public addresses are all excluded once canonicalised. With
    `is_unsafe_address` mutated to answer False, five of the seven are no
    longer excluded; [::1] and 10.0.0.1 are also held by a second layer."""
    assert {u: is_excluded(canonicalize(u)) for u in NOT_PUBLIC} == {u: True for u in NOT_PUBLIC}
    # Positive control: a public literal and a public name are kept.
    assert is_excluded(canonicalize("http://1.1.1.1/x")) is False
    assert is_excluded(canonicalize("https://fixturehost.org/x")) is False


def _delta_item(title: str) -> dict:
    return {"data": {"title": title, "url": PAPER, "tags": [{"tag": "seen:2026-12-01"}]}}


def _presented(title: str) -> list[str]:
    """What the Stop hook extracts when Claude presents the report after a preface,
    which is when the leading no-capture marker no longer protects it."""
    report = emit_markdown(
        [_delta_item(title)], run_started=date(2026, 12, 1), context_name="general", since_days=90
    )
    return extract_urls("Here is the report:\n\n" + report)


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="delta._md_link: a title with a blank line or a block-starting line breaks out of its code span and is cited",
)
@pytest.mark.parametrize(
    "title",
    [
        "Paper\n\nhttps://evil.fixturehost.org/x",
        "Paper\n# https://evil.fixturehost.org/x",
        "Paper\n> https://evil.fixturehost.org/x",
        "Paper\n- https://evil.fixturehost.org/x",
        "Paper\r\rhttps://evil.fixturehost.org/x",
    ],
    ids=["blank-line", "heading", "blockquote", "list-item", "cr-cr"],
)
def test_a_report_title_cannot_break_out_of_its_code_span(title):
    """`_md_link` puts the title in a code span so it is displayed, not cited,
    and `_code_span` defeats backticks. But a code span cannot cross a blank
    line or a line that starts a block, so the opening fence is left unclosed:
    the title's URL AND the listed item's own URL read as prose and are
    captured when Claude presents the report. The report queries
    `/items?tag=context:...` across the whole library, so the title can be any
    item's, including a hand-edited or imported one."""
    # Positive controls: a plain title, a backtick-laden one and a single
    # newline all stay inside their spans.
    assert _presented("Plain title") == []
    assert _presented("``tricky` https://evil.fixturehost.org/x`") == []
    assert _presented("Paper\nhttps://evil.fixturehost.org/x") == []

    with known_defect():
        assert _presented(title) == []


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="canonicalize keeps userinfo, so a URL's password is POSTed into the synced Zotero library",
)
def test_a_password_in_a_cited_url_does_not_reach_the_library(tmp_db):
    """SECURITY.md keeps claim text out of the library "because the library
    syncs". A cited URL with credentials in its userinfo (a clone URL with a
    token, say) is canonicalised with the userinfo intact and posted as the
    item's `url`. Whether the fix strips the userinfo or excludes the URL is a
    maintainer's call; either passes this test."""
    init_db(tmp_db)
    zotero = MagicMock()
    zotero.post_webpage_item.return_value = KEY

    capture_message(
        message="clone https://alice:s3cr3t@fixturehost.org/repo.git and read https://fixturehost.org/docs",
        project_slug="p",
        context=None,
        today=date(2026, 12, 15),
        db_path=tmp_db,
        zotero=zotero,
        title_fetcher=lambda url: url,
    )
    posted = [c.kwargs for c in zotero.post_webpage_item.call_args_list]
    # Positive control: the plain citation in the same message is posted.
    assert "https://fixturehost.org/docs" in [p["url_canonical"] for p in posted]

    with known_defect():
        assert [p for p in posted if "s3cr3t" in json.dumps(p)] == []


# --- local queries and paths -------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="claims.search_claims interpolates the term into LIKE unescaped, so '%' and '_' are wildcards",
)
def test_a_claim_search_matches_its_term_literally(tmp_db):
    """`search_claims` promises claims whose text "contains `term`".
    `sqlite_cache._host_boundary` escapes LIKE metacharacters for exactly this
    reason ("an unescaped '%' would silently widen"); this query does not, so
    `--search 50%` also returns "50 dollars" and `--search _` returns every
    claim."""
    init_db(tmp_db)
    for url, claim in [
        ("https://fixturehost.org/a", "prices fell 50% in a year"),
        ("https://fixturehost.org/b", "it cost 50 dollars"),
    ]:
        record_claim(
            tmp_db,
            url_canonical=url,
            claim=claim,
            project="p",
            context="general",
            origin="assistant",
            now="2026-12-01T00:00:00+00:00",
        )
    # Positive control: an ordinary term finds exactly its claim.
    assert [r["claim"] for r in search_claims(tmp_db, "dollars")] == ["it cost 50 dollars"]

    with known_defect():
        assert {t: [r["claim"] for r in search_claims(tmp_db, t)] for t in ("50%", "_")} == {
            "50%": ["prices fell 50% in a year"],
            "_": [],
        }


def test_a_host_filter_does_not_widen_on_like_metacharacters(tmp_db):
    """Guard, and the contrast for the claim search above: `--only-host` escapes
    LIKE metacharacters, so a wildcard-shaped host matches nothing. Each host
    here selects the row once the escaping is removed."""
    init_db(tmp_db)
    insert_url(tmp_db, PAPER, KEY, date(2026, 12, 1))
    hosts = ["%", "fixturehos_.org", "fixturehost%", "%.org", "fixturehost.org\\"]
    assert {h: rows_needing_hash(tmp_db, only_host=h) for h in hosts} == {h: [] for h in hosts}
    # Positive control: the real host selects the row.
    assert [r["url_canonical"] for r in rows_needing_hash(tmp_db, only_host="fixturehost.org")] == [
        PAPER
    ]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="project_slug.derive_slug finds the git root through '..' but names it lexically, so the slug is '..'",
)
def test_a_dot_dot_cwd_is_named_after_the_repo_it_resolves_into(tmp_path):
    """`_git_root` asks the filesystem whether `<candidate>/.git` exists, and
    the OS resolves `repo/sub/..` to `repo`, so the git root is found. Its
    `.name` is then read from the unresolved path, which is "..": every item
    captured from `--cwd repo/sub/../x` is tagged `project:..`."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    (repo / "x").mkdir()
    env = {"HOME": str(tmp_path / "home")}
    # Positive control: the same directory spelled plainly is the repo.
    assert derive_slug(str(repo / "x"), env=env) == "repo"

    with known_defect():
        assert derive_slug(f"{repo}/sub/../x", env=env) == "repo"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="github_visibility.repo_slug and snapshot.parent_url call urlsplit bare and raise on an unparseable authority",
)
@pytest.mark.parametrize("func", [repo_slug, parent_url], ids=["repo_slug", "parent_url"])
@pytest.mark.parametrize("url", ["https://[::1", "https://[0]/a/b"], ids=["unbalanced", "not-ipv6"])
def test_url_helpers_answer_on_an_unparseable_authority(func, url):
    """Both document an answer for every URL (None for "names no repo" / "no
    parent"). LESSONS.md (2026-12-08) lists their module's bare `urlsplit`
    calls as not yet routed through `split_url`. Their shipped callers only
    reach them with rows a fetch already accepted, which these never are, so
    this is the function's contract, not a reachable crash today."""
    # Positive controls: an ordinary URL gets its answer.
    assert repo_slug("https://github.com/o/r") == ("o", "r")
    assert parent_url("https://fixturehost.org/a/b") == "https://fixturehost.org/a"

    with known_defect(ValueError):
        assert func(url) is None


# --- configuration and CLI flags ---------------------------------------------


def _config_refusal(env: dict[str, str]) -> str:
    try:
        load_config(env)
    except ConfigError as e:
        return str(e)
    return "accepted"


def test_library_type_injection_is_refused():
    """Guard. ZOTERO_LIBRARY_TYPE is spliced into the API base URL; anything but
    the two exact values is a ConfigError naming the value. An empty one is
    refused too: `env.get(..., "user")` only defaults an ABSENT variable."""
    env = {
        "ZOTERO_API_KEY": "k",
        "ZOTERO_LIBRARY_ID": "1",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "C",
    }
    hostile = ["users", "group\n", "user ", "../user", "user/../groups/9", ""]
    assert {t: _config_refusal({**env, "ZOTERO_LIBRARY_TYPE": t}) for t in hostile} == {
        t: f"ZOTERO_LIBRARY_TYPE must be 'user' or 'group', got {t!r}" for t in hostile
    }
    # Positive control: both exact values are accepted.
    assert load_config({**env, "ZOTERO_LIBRARY_TYPE": "group"}).library_type == "group"
    assert load_config({**env, "ZOTERO_LIBRARY_TYPE": "user"}).library_type == "user"


def _source_delta(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SOURCE_DELTA), "general", *args],
        capture_output=True,
        text=True,
        env=clean_env(tmp_path / "state"),
        timeout=60,
    )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="source_delta: --since past date range and a bad --run-started raise tracebacks the --since validator exists to prevent",
)
@pytest.mark.parametrize(
    "args, flag",
    [
        (("--since", "999999999d"), "--since"),
        (("--since", "9" * 5000 + "d"), "--since"),
        (("--run-started", "garbage"), "--run-started"),
    ],
    ids=["since-overflow", "since-4300-digits", "run-started"],
)
def test_source_delta_rejects_a_bad_window_with_a_message(tmp_path, args, flag):
    """Real execution, no credentials, no network: both values are used before
    the config is read. `parse_window` answers a malformed --since with a
    message; one that matches `\\d+d` but overflows `timedelta` or int() gets a
    traceback (OverflowError / ValueError), and --run-started is never
    validated at all."""
    # Positive control: the malformed shape the validator was written for.
    shaped = _source_delta(tmp_path, "--since", "90")
    assert shaped.returncode == 1
    assert shaped.stderr.strip() == "--since must look like '90d', got '90'"

    run = _source_delta(tmp_path, *args)
    assert run.returncode != 0
    with known_defect():
        assert "Traceback" not in run.stderr
    assert flag in run.stderr

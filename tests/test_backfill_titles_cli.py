"""scripts/backfill_titles.py -- the CLI around backfill() and prune().

Every Zotero and network call is faked here: `build_client` serves an
`httpx.MockTransport`, `build_fetch_client` is a transport that answers nothing,
and `fetch_title` is a stub. Nothing in this file can reach a real library.

The defects these tests hold (each seen failing on 0.66.0):

* `--sleep -1`, `nan`, `inf` were accepted, the first item was REPAIRED, and
  only then did `time.sleep` raise -- a traceback after a write, with no report.
* `--prune --host X` ignored `--host` and swept every host: a scope the operator
  asked for, dropped silently, on the one path that trashes items.
* `--limit -1` and a `--host` that no URL can have (a URL, a port, userinfo)
  ran a full sweep of nothing and reported a clean pass.
"""

from __future__ import annotations

import io
import json
import logging
import math
import subprocess
import sys
import threading
from contextlib import redirect_stderr, redirect_stdout
from urllib.parse import urlsplit

import httpx
import pytest

import backfill_titles as bt
from conftest import PLUGIN_ROOT, clean_env
from zotero_capture.backfill import BackfillResult
from zotero_capture.config import Config
from zotero_capture.logging_setup import PACKAGE_LOGGER
from zotero_capture.zotero_client import ZoteroClient

SCRIPT = PLUGIN_ROOT / "scripts" / "backfill_titles.py"


def _item(key: str, url: str, title: str | None = None) -> dict:
    """An item whose title is the URL sentinel, i.e. still unresolved."""
    return {
        "key": key,
        "version": 1,
        "data": {"key": key, "title": title or url, "url": url, "tags": []},
    }


class FakeZotero:
    """Records every request the CLI makes; serves `items` as one collection."""

    def __init__(self, items: list[dict]) -> None:
        self.items = items
        self.by_key = {i["key"]: i for i in items}
        self.requests: list[tuple[str, str]] = []
        self.patches: list[tuple[str, dict]] = []
        self.timeouts: list[float | None] = []
        self.fetch_timeouts: list[float | None] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append((req.method, req.url.path))
        path = req.url.path
        if path.endswith("/items/top"):
            start = int(req.url.params.get("start", 0))
            return httpx.Response(200, json=self.items[start : start + 100])
        key = path.rsplit("/", 1)[-1]
        if req.method == "GET":
            return httpx.Response(
                200, headers={"Last-Modified-Version": "1"}, json=self.by_key[key]
            )
        if req.method == "PATCH":
            self.patches.append((key, json.loads(req.content)))
            return httpx.Response(204)
        return httpx.Response(405)

    @property
    def written(self) -> list[str]:
        return [k for k, _ in self.patches]

    @property
    def trashed(self) -> list[str]:
        return [k for k, body in self.patches if body.get("deleted") == 1]


@pytest.fixture(autouse=True)
def _package_logger_restored():
    """main() configures the package logger, against whatever sys.stderr is
    while it runs (here, a StringIO). Put it back, or a later test that asserts
    the UNconfigured state sees this file's handler instead."""
    logger = logging.getLogger(PACKAGE_LOGGER)
    saved_handlers, saved_level = list(logger.handlers), logger.level
    yield
    logger.handlers[:] = saved_handlers
    logger.setLevel(saved_level)


@pytest.fixture
def fake(monkeypatch, tmp_path):
    """Install fakes for every boundary main() crosses; return the recorder."""
    zot = FakeZotero([])

    def build_client(config, *, timeout=None):
        zot.timeouts.append(timeout)
        return ZoteroClient(
            api_key="fake",
            library_id="0000",
            library_type="user",
            web_sources_collection_key="COLL1",
            transport=httpx.MockTransport(zot.handler),
        )

    def build_fetch_client(*, timeout=None):
        zot.fetch_timeouts.append(timeout)
        # A fetch must never leave this process; the stub below is the fetcher.
        return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(599)))

    def load_config():
        return Config(
            api_key="fake",
            library_id="0000",
            library_type="user",
            collection_key="COLL1",
            state_dir=tmp_path / "state",
        )

    monkeypatch.setattr(bt, "build_client", build_client)
    monkeypatch.setattr(bt, "build_fetch_client", build_fetch_client)
    monkeypatch.setattr(bt, "load_config", load_config)
    monkeypatch.setattr(bt, "fetch_title", lambda url, client=None: f"Title of {url}")
    return zot


def _run(argv: list[str]) -> tuple[int, str, str]:
    """main() as the shell calls it: argv from sys.argv, exit status returned."""
    out, err = io.StringIO(), io.StringIO()
    saved = sys.argv
    sys.argv = [str(SCRIPT), *argv]
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = bt.main()
            except SystemExit as e:
                rc = e.code
    finally:
        sys.argv = saved
    return rc, out.getvalue(), err.getvalue()


# --- --sleep -----------------------------------------------------------------


# 1e10 and 9.3e9 are FINITE: `isfinite` passes them, and `time.sleep` then
# overflows converting them to nanoseconds, after the first write.
@pytest.mark.parametrize(
    "bad", ["-1", "-0.001", "nan", "inf", "-inf", "NaN", "1e10", "9.3e9", "1e300"]
)
@pytest.mark.parametrize("prune", [False, True])
def test_sleep_that_time_sleep_cannot_take_is_refused_before_any_write(fake, bad, prune):
    # An excluded URL (.test is reserved) so the prune path has something to trash.
    fake.items[:] = [_item("A", "https://a.test/x"), _item("B", "https://b.test/y")]
    fake.by_key.update({i["key"]: i for i in fake.items})
    argv = ["--sleep", bad] + (["--prune"] if prune else [])

    rc, _, err = _run(argv)

    assert rc == 2, "an unusable --sleep must be an argument error"
    assert "--sleep" in err
    assert fake.requests == [], "refused before Zotero is contacted, not after a write"

    # Positive control: the same run with a usable pause writes both items.
    rc, out, _ = _run(["--sleep", "0"] + (["--prune"] if prune else []))
    assert rc == 0
    if prune:
        assert fake.trashed == ["A", "B"]
    else:
        assert fake.written == ["A", "B"]
        assert "fixed            : 2" in out


@pytest.mark.parametrize(
    "good", ["0", "0.0", "0.4", "2", "1e-3", "86400", repr(threading.TIMEOUT_MAX)]
)
def test_sleep_accepts_every_value_time_sleep_can_take(fake, monkeypatch, good):
    seen = {}

    def spy(zotero, fetcher, **kw):
        seen.update(kw)
        return BackfillResult()

    monkeypatch.setattr(bt, "backfill", spy)
    rc, _, _ = _run(["--sleep", good])
    assert rc == 0
    assert seen["sleep_s"] == float(good)
    assert math.isfinite(seen["sleep_s"]) and seen["sleep_s"] >= 0
    # The real conversion, without the wait: a free lock returns at once, but
    # its timeout goes through the same seconds-to-nanoseconds conversion and
    # raises OverflowError on anything `time.sleep` could not take.
    lock = threading.Lock()
    assert lock.acquire(timeout=seen["sleep_s"])
    lock.release()


# --- --limit -----------------------------------------------------------------


@pytest.mark.parametrize("prune", [False, True])
def test_negative_limit_is_refused_and_zero_is_a_real_value(fake, prune):
    fake.items[:] = [_item("A", "https://a.test/x"), _item("B", "https://b.test/y")]
    fake.by_key.update({i["key"]: i for i in fake.items})
    extra = ["--prune"] if prune else []

    rc, _, err = _run(["--limit", "-1", "--sleep", "0", *extra])
    assert rc == 2
    assert "--limit" in err
    assert fake.requests == []

    # 0 is a real value: it examines nothing and still reports.
    rc, out, _ = _run(["--limit", "0", "--sleep", "0", *extra])
    assert rc == 0
    assert "examined" in out and fake.patches == []

    # 1 stops after exactly one item.
    rc, out, _ = _run(["--limit", "1", "--sleep", "0", *extra])
    assert rc == 0
    assert len(fake.patches) == 1


@pytest.mark.parametrize(
    "flag,value", [("--limit", "1.5"), ("--limit", "ten"), ("--sleep", "soon"), ("--sleep", "")]
)
def test_a_value_that_is_not_a_number_is_refused(fake, flag, value):
    rc, _, err = _run([flag, value])
    assert rc == 2 and flag in err
    assert fake.requests == []


# --- --host ------------------------------------------------------------------

# Values no `urlsplit(url).hostname.lower()` can ever equal, so the filter they
# build can match nothing. Each used to run a full walk and report 0 examined.
UNMATCHABLE_HOSTS = [
    "https://a.test",  # a URL, not a host
    "https://a.test/x",
    "a.test/x",  # a path
    "a.test:443",  # a port: .hostname never carries one
    "user@a.test",  # userinfo
    "a.test?q=1",
    "a.test#frag",
    "",  # would select exactly the items with NO host
    " a.test",  # whitespace a shell quote let through
    "a.test ",
    "a .test",
    "[::1]",  # .hostname reports an IPv6 literal without brackets
    "a.test]",  # urlsplit itself raises on an unbalanced bracket
    "[a.test",
]

# Values a stored URL CAN have as its host. Each must be accepted, lowercased.
MATCHABLE_HOSTS = [
    ("a.test", "https://a.test/x"),
    ("A.TEST", "https://a.test/x"),
    ("en.wikipedia.org", "https://EN.Wikipedia.org/wiki/X"),
    ("a.test.", "https://a.test./x"),  # a trailing dot is its own spelling
    ("127.0.0.1", "http://127.0.0.1:8080/x"),
    ("::1", "http://[::1]/x"),
    ("2001:db8::1", "http://[2001:DB8::1]:80/x"),
    ("bücher.de", "https://bücher.de/x"),
    ("xn--bcher-kva.de", "https://xn--bcher-kva.de/x"),
    ("localhost", "http://localhost/x"),
]


@pytest.mark.parametrize("bad", UNMATCHABLE_HOSTS)
def test_host_that_no_url_can_have_is_refused(fake, bad):
    fake.items[:] = [_item("A", "https://a.test/x")]
    fake.by_key.update({i["key"]: i for i in fake.items})

    rc, _, err = _run(["--host", bad, "--sleep", "0"])
    assert rc == 2, f"{bad!r} can match no item; running would report a clean empty pass"
    assert "--host" in err
    assert fake.requests == []

    # Positive control: the host spelled as a host repairs the item.
    rc, out, _ = _run(["--host", "a.test", "--sleep", "0"])
    assert rc == 0
    assert fake.written == ["A"]
    assert "examined         : 1" in out


@pytest.mark.parametrize("host,url", MATCHABLE_HOSTS)
def test_host_that_a_url_can_have_is_accepted_and_selects_it(fake, host, url):
    fake.items[:] = [_item("IN", url), _item("OUT", "https://elsewhere.example.org/y")]
    fake.by_key.update({i["key"]: i for i in fake.items})

    rc, out, _ = _run(["--host", host, "--sleep", "0"])

    assert rc == 0
    assert fake.written == ["IN"], "selects the item on that host and nothing else"
    assert "examined         : 1" in out


def test_repeated_host_flags_union_and_dedupe(fake, monkeypatch):
    seen = {}

    def spy(zotero, fetcher, **kw):
        seen.update(kw)
        return BackfillResult()

    monkeypatch.setattr(bt, "backfill", spy)
    rc, _, _ = _run(["--host", "A.test", "--host", "a.TEST", "--host", "b.test"])
    assert rc == 0
    assert seen["hosts"] == {"a.test", "b.test"}

    rc, _, _ = _run([])
    assert rc == 0
    assert seen["hosts"] is None, "no --host means every host, not an empty filter"


# --- --prune -----------------------------------------------------------------


def test_prune_refuses_host_rather_than_sweeping_every_host(fake):
    # Both URLs are on reserved .test hosts, so the exclusion rules reject both.
    fake.items[:] = [_item("A", "https://a.test/x"), _item("B", "https://b.test/y")]
    fake.by_key.update({i["key"]: i for i in fake.items})

    rc, _, err = _run(["--prune", "--host", "b.test", "--sleep", "0"])
    assert rc == 2, "--host is not honoured by --prune; accepting it trashed a.test too"
    assert "--host" in err and "--prune" in err
    assert fake.trashed == []
    assert fake.requests == []

    # Positive controls: each flag on its own still does its job.
    rc, _, _ = _run(["--host", "b.test", "--sleep", "0"])
    assert rc == 0 and fake.written == ["B"]
    fake.patches.clear()
    rc, out, _ = _run(["--prune", "--sleep", "0"])
    assert rc == 0 and fake.trashed == ["A", "B"]
    assert "trashed   : 2" in out


def test_prune_dry_run_writes_neither_zotero_nor_the_journal(fake, tmp_path):
    fake.items[:] = [_item("A", "https://a.test/x")]
    fake.by_key.update({i["key"]: i for i in fake.items})

    rc, out, _ = _run(["--prune", "--dry-run", "--sleep", "0"])

    assert rc == 0
    assert fake.patches == []
    assert "would trash: https://a.test/x" in out
    assert not (tmp_path / "state").exists(), "a dry run journals nothing"
    assert fake.timeouts == [bt.ZOTERO_TIMEOUT_S]
    assert fake.fetch_timeouts == [], "prune fetches no titles"


def test_prune_journals_each_trash_under_the_configured_state_dir(fake, tmp_path):
    fake.items[:] = [_item("A", "https://a.test/x"), _item("K", "https://en.wikipedia.org/w")]
    fake.by_key.update({i["key"]: i for i in fake.items})

    rc, _, _ = _run(["--prune", "--limit", "5", "--sleep", "0"])

    assert rc == 0
    assert fake.trashed == ["A"], "only the excluded URL is trashed"
    journals = list((tmp_path / "state").rglob("*.jsonl"))
    assert len(journals) == 1
    records = [json.loads(line) for line in journals[0].read_text().splitlines()]
    assert [r["event"] for r in records] == ["start", "step", "outcome", "end"]
    assert records[0]["args"] == "limit=5"
    assert records[1]["target"] == "A" and records[1]["before"] == {"url": "https://a.test/x"}


# --- repair path: wiring and report ------------------------------------------


def test_repair_wires_the_long_timeouts_and_reports_what_it_did(fake):
    fake.items[:] = [
        _item("A", "https://a.test/x"),
        _item("R", "https://r.test/y", title="Already Resolved"),
    ]
    fake.by_key.update({i["key"]: i for i in fake.items})

    rc, out, _ = _run(["--sleep", "0"])

    assert rc == 0
    assert fake.timeouts == [bt.ZOTERO_TIMEOUT_S]
    assert fake.fetch_timeouts == [bt.BACKFILL_TIMEOUT_S]
    assert fake.written == ["A"]
    assert fake.patches[0][1]["title"] == "Title of https://a.test/x"
    assert out.splitlines() == [
        "examined         : 1",
        "fixed            : 1",
        "still unresolved : 0",
        "errors           : 0",
    ]


def test_dry_run_fetches_but_writes_nothing_and_says_would_fix(fake, monkeypatch):
    fake.items[:] = [_item("A", "https://a.test/x"), _item("B", "https://b.test/y")]
    fake.by_key.update({i["key"]: i for i in fake.items})
    # One title resolves, one comes back as the URL sentinel.
    monkeypatch.setattr(
        bt, "fetch_title", lambda url, client=None: url if "b.test" in url else "Found"
    )

    rc, out, _ = _run(["--dry-run", "--sleep", "0"])

    assert rc == 0
    assert fake.patches == []
    assert out.splitlines() == [
        "examined         : 2",
        "would fix        : 1",
        "still unresolved : 1",
        "errors           : 0",
    ]


def test_progress_line_every_25_items_on_stderr(fake):
    fake.items[:] = [_item(f"K{i}", f"https://h{i}.test/x") for i in range(51)]
    fake.by_key.update({i["key"]: i for i in fake.items})

    rc, out, err = _run(["--dry-run", "--sleep", "0"])

    assert rc == 0
    progress = [line for line in err.splitlines() if "examined |" in line]
    assert [line.split()[0] for line in progress] == ["25", "50"]
    assert "25 resolved" in progress[0] and "0 errors" in progress[0]
    assert "examined         : 51" in out


# --- the report is a faithful copy of the result (table-driven) --------------

RESULTS = [
    BackfillResult(),
    BackfillResult(examined=1, fixed=1),
    BackfillResult(examined=3, would_fix=2, still_unresolved=1),
    BackfillResult(examined=10, fixed=4, still_unresolved=3, errors=3),
    BackfillResult(examined=10**9, fixed=10**9 - 1, errors=1),
]


@pytest.mark.parametrize("result", RESULTS)
@pytest.mark.parametrize("dry_run", [False, True])
def test_report_prints_exactly_the_result_it_was_given(fake, monkeypatch, result, dry_run):
    monkeypatch.setattr(bt, "backfill", lambda *a, **k: result)
    rc, out, _ = _run(["--dry-run"] if dry_run else [])

    assert rc == 0
    lines = out.splitlines()
    assert len(lines) == 4
    # Every label is padded to one column, so the counts line up.
    assert len({line.index(":") for line in lines}) == 1
    parsed = {k.strip(): int(v) for k, v in (line.split(":") for line in lines)}
    assert parsed["examined"] == result.examined
    assert parsed["would fix" if dry_run else "fixed"] == (
        result.would_fix if dry_run else result.fixed
    )
    assert parsed["still unresolved"] == result.still_unresolved
    assert parsed["errors"] == result.errors


# --- the --host acceptance rule, as a property over a table ------------------

HOST_TABLE = (
    [h for h, _ in MATCHABLE_HOSTS]
    + UNMATCHABLE_HOSTS
    + [
        "a",
        "A-B.C_D.test",
        "ﬁ.test",  # lowercases to itself; NFKC would not
        "İ.test",  # .lower() lengthens it; both sides lower the same way
        "x" * 300 + ".test",
        "a.test:",
        "a..test",
        "1.2.3.4:80",
        "::ffff:1.2.3.4",
        "a.test\n",
        "a\tb",
        "%41.test",
    ]
)


def _a_url_on(host: str) -> str:
    return f"http://[{host}]/x" if ":" in host else f"http://{host}/x"


def _reachable(value: str) -> bool:
    try:
        url = _a_url_on(value.lower())
        reported = urlsplit(url).hostname
    except ValueError:
        return False
    return reported == value.lower() and value != "" and not any(c.isspace() for c in value)


def test_accepted_iff_some_url_reports_that_host():
    """`--host V` is accepted exactly when a URL built on V reports V as its host.

    That is the comparison backfill() makes (`urlsplit(url).hostname.lower()`),
    so an accepted value can select something and a refused one never could.
    One test over the whole table, so every disagreement is listed at once.
    """
    wrong = []
    accepted = refused = 0
    for value in HOST_TABLE:
        reachable = _reachable(value)
        try:
            got = bt._hostname(value)
        except Exception as e:  # argparse turns ArgumentTypeError into exit 2
            refused += 1
            if type(e).__name__ != "ArgumentTypeError":
                wrong.append(f"{value!r} leaked {e!r}")
            elif reachable:
                wrong.append(f"{value!r} names a real host but was refused")
            continue
        accepted += 1
        if not reachable:
            wrong.append(f"{value!r} was accepted but no URL can have it as host")
        elif got != value.lower():
            wrong.append(f"{value!r} came back as {got!r}, not lowercased")
    assert wrong == []
    # Not vacuous: the table exercises both sides of the rule.
    assert accepted >= 10 and refused >= 10


# --- the real script, as a process -------------------------------------------


def test_script_refuses_bad_sleep_as_a_usage_error_before_reading_config(tmp_path):
    """Drives the real CLI. No credentials exist in this env, so a run that got
    as far as loading config fails differently from one argparse refused."""
    env = clean_env(tmp_path / "state")

    bad = subprocess.run(
        [sys.executable, str(SCRIPT), "--sleep", "-1"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
    )
    assert bad.returncode == 2, bad.stderr
    assert "--sleep" in bad.stderr
    assert "Traceback" not in bad.stderr

    # Positive control: a usable value is parsed and the run proceeds to config,
    # which this sandbox does not have.
    good = subprocess.run(
        [sys.executable, str(SCRIPT), "--sleep", "0", "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
    )
    assert good.returncode != 0
    assert "missing required environment variable" in good.stderr
    assert "--sleep" not in good.stderr

"""Warnings hygiene: the public paths, run with every warning as an error.

A warning the code triggers is a defect that the default filters hide.
`ResourceWarning` is ignored by default, so an unclosed sqlite connection is
invisible until someone runs with `-X dev` or `PYTHONWARNINGS`, and then it
prints over a hook's stderr or a CLI's report.

How each check works. `_strict` runs a call with every warning turned into an
exception EXCEPT `ResourceWarning`, which is recorded instead: it fires from a
finalizer, where raising cannot reach the caller (CPython reports "Exception
ignored" and moves on), so an error filter would hide a leak from the test
rather than fail it.

sqlite3 only emits that warning from Python 3.13, and CI also runs 3.11, so a
warning alone cannot be the detector. For the length of the call,
`sqlite3.connect` hands out a subclass that notes whether `close()` was called,
and `unclosed` counts the connections opened during the call that never were.
That count is the same on every version; on 3.13 the ResourceWarnings must
also be absent. The collector runs before the call, so garbage left by an
earlier test cannot be charged to this one, and again after it, so this call's
own leaks are finalized inside the window.

Zotero is never contacted: every client is a fake or an `httpx.MockTransport`,
`ZOTERO_API_BASE` points at a reserved `.invalid` name, and the outbound guard
is given a resolver so no DNS lookup is made.

Each xfail below is a bug that exists in the code today. Its reason names the
file and line; the PR body lists the inputs and what a caller sees. Per
test_xfail_discipline.py, each pins `raises=KnownDefect` and wraps only the
assertion that reproduces the defect in `known_defect()`, so a positive control
that breaks fails the run instead of being counted as the known bug.
"""

from __future__ import annotations

import gc
import hashlib
import ipaddress
import json
import logging
import sqlite3
import subprocess
import sys
import warnings
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import NamedTuple
from unittest.mock import MagicMock

import httpx
import pytest

from conftest import PLUGIN_ROOT, KnownDefect, clean_env, known_defect

FAKE_API = "http://zotero.invalid/api"
NOT_A_DATABASE = b"this file is not an sqlite database, it is text " * 8
WARNS_ON_LEAK = sys.version_info >= (3, 13)


class _Run(NamedTuple):
    outcome: tuple[str, object]
    unclosed: int
    resource_warnings: list[str]


_closed_flags: list[bool] = []


class _CountedConnection(sqlite3.Connection):
    """A real connection that records whether its owner closed it."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._slot = len(_closed_flags)
        _closed_flags.append(False)

    def close(self) -> None:
        if self._slot < len(_closed_flags):
            _closed_flags[self._slot] = True
        super().close()


def _strict(fn) -> _Run:
    """Call `fn` with every warning an error, counting unclosed connections.

    `outcome` is ("ok", return value) or ("raised", "Type: message"). The
    exception object is dropped before the second collection, because the
    traceback it carries keeps the failing frame -- and the connection in it --
    alive.
    """
    real_connect = sqlite3.connect

    def counted_connect(*args, **kwargs):
        kwargs.setdefault("factory", _CountedConnection)
        return real_connect(*args, **kwargs)

    gc.collect()
    _closed_flags.clear()
    sqlite3.connect = counted_connect
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("error")
            warnings.simplefilter("always", ResourceWarning)
            try:
                outcome: tuple[str, object] = ("ok", fn())
            except Exception as e:  # noqa: BLE001 - the type and text are asserted exactly
                outcome = ("raised", f"{type(e).__name__}: {e}")
            gc.collect()
    finally:
        sqlite3.connect = real_connect
    unclosed = _closed_flags.count(False)
    _closed_flags.clear()
    resource = [str(w.message) for w in caught if issubclass(w.category, ResourceWarning)]
    # The two filters above raise every other category, so with them in force
    # nothing but a ResourceWarning can reach `caught`. Something else can only
    # get here if `fn` loosened the filters itself (`simplefilter("always")`,
    # say), and that would turn a warning this window exists to fail on into a
    # quiet record. Proven live by
    # test_the_detector_fails_when_the_code_under_test_loosens_the_filters.
    others = [w for w in caught if not issubclass(w.category, ResourceWarning)]
    if others:
        raise AssertionError(
            "a non-resource warning was recorded, not raised -- the code under "
            f"test loosened the warning filters: {[str(w.message) for w in others]}"
        )
    return _Run(outcome, unclosed, resource)


# --- the detector itself ----------------------------------------------------


def test_the_detector_counts_a_leaked_connection_and_not_a_closed_one(tmp_path: Path) -> None:
    """Every leak assertion below is only as good as this.

    Seen to fail: with the gc.collect() after the call removed from `_strict`,
    the leaked connection here (held in a reference cycle) is finalized after
    the window closes, and the 3.13 ResourceWarning assertion fails.
    """
    db = tmp_path / "x.db"

    def leak():
        conn = sqlite3.connect(db)
        conn.execute("SELECT 1")
        holder: list = [conn]
        holder.append(holder)  # a cycle: only the collector can free this
        return "leaked"

    def no_leak():
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("SELECT 1")
        return "closed"

    run = _strict(leak)
    assert run.outcome == ("ok", "leaked")
    assert run.unclosed == 1
    assert len(run.resource_warnings) == (1 if WARNS_ON_LEAK else 0), run.resource_warnings
    assert all(m.startswith("unclosed database in <") for m in run.resource_warnings)

    run = _strict(no_leak)
    assert run == _Run(("ok", "closed"), 0, [])
    # The real connect is back once the window closes.
    assert type(sqlite3.connect(":memory:")) is sqlite3.Connection


def test_the_detector_raises_a_deprecation_warning_rather_than_recording_it() -> None:
    def deprecated():
        warnings.warn("old", DeprecationWarning, stacklevel=1)
        return "unreached"

    assert _strict(deprecated) == _Run(("raised", "DeprecationWarning: old"), 0, [])
    assert _strict(lambda: "quiet") == _Run(("ok", "quiet"), 0, [])


def test_the_detector_fails_when_the_code_under_test_loosens_the_filters() -> None:
    """The only way a non-resource warning reaches the record is code that
    replaces the window's filters; that must fail the test, not pass it.

    Seen to fail: with the `if others:` check removed from `_strict`, the
    loosened call returns ("ok", "loosened") and `pytest.raises` reports
    DID NOT RAISE.
    """

    def loosens():
        warnings.simplefilter("always")
        warnings.warn("old", DeprecationWarning, stacklevel=1)
        return "loosened"

    with pytest.raises(AssertionError, match=r"loosened the warning filters: \['old'\]"):
        _strict(loosens)

    # Positive control: the same warning with the filters left alone is raised
    # out of the call, and reported as its outcome rather than as a failure.
    def keeps():
        warnings.warn("old", DeprecationWarning, stacklevel=1)
        return "unreached"

    assert _strict(keeps) == _Run(("raised", "DeprecationWarning: old"), 0, [])


# --- regressions: leaks this file found that master has since fixed -----------


def test_opening_a_corrupt_index_closes_the_connection(tmp_path: Path) -> None:
    """sqlite_cache._connect used to leave its connection open when the schema
    step raised (a file that is not a database): one unclosed connection and,
    on 3.13, a ResourceWarning. Seen failing here as a strict xfail on the code
    before #75; #75 wrapped the steps after `connect` in a close-on-failure."""
    from zotero_capture.sqlite_cache import init_db, lookup_url

    # Positive control: a fresh index is created, and nothing leaks.
    good = tmp_path / "good.db"
    assert _strict(lambda: init_db(good)) == _Run(("ok", None), 0, [])
    url = "https://arxiv.org/abs/2401.00001"
    assert _strict(lambda: lookup_url(good, url)) == _Run(("ok", None), 0, [])

    bad = tmp_path / "bad.db"
    bad.write_bytes(NOT_A_DATABASE)
    run = _strict(lambda: init_db(bad))
    # The error itself is right and must stay: a corrupt index is refused.
    assert run.outcome == ("raised", "DatabaseError: file is not a database")
    # And the connection that raised is closed, not left to the collector.
    assert (run.unclosed, run.resource_warnings) == (0, [])


def test_recording_an_incident_in_a_corrupt_ledger_closes_the_connection(
    tmp_path: Path,
) -> None:
    """health_ledger._connect(create=True) used to leave its connection open
    when the schema script raised on a corrupt ledger. Seen failing here as a
    strict xfail before master fixed it (close-on-failure after the open)."""
    from zotero_capture.health_ledger import open_incident, open_incidents

    def record(path: Path):
        return open_incident(
            path,
            incident_id="inc-1",
            url="https://arxiv.org/abs/2401.00001",
            root="/plugins/zp/0.66.0",
            pinned_root="/plugins/zp/0.66.0",
            kind="stale_root",
            ts="2026-12-01T00:00:00+00:00",
        )

    # Positive control: a fresh ledger records the incident, and nothing leaks.
    good = tmp_path / "good-ledger.db"
    assert _strict(lambda: record(good)) == _Run(("ok", None), 0, [])
    ids = _strict(lambda: [r["incident_id"] for r in open_incidents(good)])
    assert ids == _Run(("ok", ["inc-1"]), 0, [])

    bad = tmp_path / "bad-ledger.db"
    bad.write_bytes(NOT_A_DATABASE)
    # The read path already closes on the same error: it is only create=True.
    run = _strict(lambda: open_incidents(bad))
    assert run == _Run(("raised", "DatabaseError: file is not a database"), 0, [])

    run = _strict(lambda: record(bad))
    assert run.outcome == ("raised", "DatabaseError: file is not a database")
    assert (run.unclosed, run.resource_warnings) == (0, [])


# --- maintenance CLIs: what they open, they close ------------------------------


class _FakeZotero:
    """Stands in for ZoteroClient. Nothing here reaches a library."""

    def __init__(self) -> None:
        self.trashed: list[tuple[str, str | None]] = []

    def trash_item(self, key: str, *, expect_url: str | None = None) -> bool:
        self.trashed.append((key, expect_url))
        return True

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        return None


TEMPLATE_URLS = [
    "https://files.rcsb.org/download/{ID}.pdb",
    "https://ftp.ebi.ac.uk/pub/${VERSION}/interproscan.tar.gz",
]


def _fake_credentials(monkeypatch, state: Path) -> None:
    monkeypatch.setenv("ZOTERO_API_BASE", FAKE_API)
    monkeypatch.setenv("ZOTERO_API_KEY", "fake")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "0")
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "user")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "FAKE0000")
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(state))


def _retire_index(tmp_path: Path, monkeypatch) -> Path:
    from zotero_capture.sqlite_cache import bind_identity, init_db

    _fake_credentials(monkeypatch, tmp_path / "state")
    db = tmp_path / "idx.db"
    init_db(db)
    bind_identity(
        db,
        api_origin=FAKE_API,
        library_type="user",
        library_id="0",
        collection_key="FAKE0000",
    )
    with closing(sqlite3.connect(db)) as conn:
        for i, url in enumerate(TEMPLATE_URLS):
            conn.execute(
                "INSERT INTO url_index (url_canonical, zotero_key, first_seen, last_seen)"
                " VALUES (?, ?, '2026-01-01', '2026-01-01')",
                (url, f"KEY{i}AAAA"),
            )
        conn.commit()
    return db


@pytest.fixture
def _package_logger_restored():
    """An in-process CLI run calls configure_cli_logging, which raises the
    package logger to INFO and attaches a handler for the life of the process.
    Left in place, it turns test_cli_logging's "INFO is dropped before
    configuring" red for every test that runs after this one."""
    logger = logging.getLogger("zotero_capture")
    saved_handlers, saved_level = list(logger.handlers), logger.level
    yield
    logger.handlers[:] = saved_handlers
    logger.setLevel(saved_level)


def _remaining(db: Path) -> list[str]:
    with closing(sqlite3.connect(db)) as conn:
        return [r[0] for r in conn.execute("SELECT url_canonical FROM url_index")]


def test_apply_retire_closes_the_connections_it_is_handed(tmp_path: Path, monkeypatch) -> None:
    """`apply_retire` now owns the close: it wraps each connection `connect`
    returns in `closing(...)`, so a caller hands it a bare one, as
    retire_rows.py does."""
    from zotero_capture.retire import apply_retire, plan_retire

    db = _retire_index(tmp_path, monkeypatch)
    rows = [{"url_canonical": u, "zotero_key": f"KEY{i}AAAA"} for i, u in enumerate(TEMPLATE_URLS)]
    steps = plan_retire(rows)
    zotero = _FakeZotero()

    def connect(path: Path):
        conn = sqlite3.connect(path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    run = _strict(lambda: apply_retire(steps, db_path=db, zotero=zotero, connect=connect))
    assert run == _Run(("ok", {"trashed": 2, "row_only": 0, "failed": 0, "skipped": 0}), 0, [])
    assert sorted(zotero.trashed) == [
        ("KEY0AAAA", TEMPLATE_URLS[0]),
        ("KEY1AAAA", TEMPLATE_URLS[1]),
    ]
    assert _remaining(db) == []


def test_retire_rows_apply_closes_every_connection(
    tmp_path: Path, monkeypatch, capsys, _package_logger_restored
) -> None:
    """`retire_rows --apply` used to leave two connections open per retired row
    (a bare connection used as `with conn:` commits and never closes). Seen
    failing here as a strict xfail (4 unclosed for 2 rows) before master fixed
    it inside `apply_retire`."""
    import retire_rows

    db = _retire_index(tmp_path, monkeypatch)
    zotero = _FakeZotero()
    monkeypatch.setattr(retire_rows, "build_client", lambda config, timeout=None: zotero)

    run = _strict(lambda: retire_rows.main(["--apply", "--db-path", str(db)]))

    # Positive control: the run itself is correct.
    assert run.outcome == ("ok", 0)
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == (
        "trashed 2, rows dropped without an item 0, skipped 0, failed 0"
    ), out
    assert sorted(zotero.trashed) == [
        ("KEY0AAAA", TEMPLATE_URLS[0]),
        ("KEY1AAAA", TEMPLATE_URLS[1]),
    ]
    assert _remaining(db) == []
    # 2 rows x (journal read + compare-and-swap delete): all 4 closed.
    assert (run.unclosed, run.resource_warnings) == (0, [])


def _seed_dois(state: Path) -> None:
    from zotero_capture.sqlite_cache import init_db, insert_url

    state.mkdir(parents=True, exist_ok=True)
    db = state / "url_index.db"
    init_db(db)
    insert_url(db, "https://doi.org/10.1000/xyz", "KEY0AAAA", date(2026, 12, 1))
    insert_url(db, "https://github.com/owner/repo", "KEY1AAAA", date(2026, 12, 1))


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "verify_dois.py:47 `with sqlite3.connect(db) as conn` commits but never "
        "closes: an unclosed connection (ResourceWarning) on every run, even --dry-run"
    ),
)
def test_verify_dois_dry_run_closes_its_connection(
    tmp_path: Path, monkeypatch, capsys, _package_logger_restored
) -> None:
    import verify_dois

    state = tmp_path / "state"
    _seed_dois(state)
    _fake_credentials(monkeypatch, state)
    monkeypatch.setattr(sys, "argv", ["verify_dois.py", "--dry-run"])

    run = _strict(verify_dois.main)

    # Positive control: the count is right and the run succeeds.
    assert run.outcome == ("ok", 0)
    assert capsys.readouterr().out == "library rows : 2\nDOIs found   : 1\n"
    # The defect: the one connection it opens is never closed.
    with known_defect():
        assert (run.unclosed, run.resource_warnings) == (0, [])


def _run_script(script: str, args: list[str], state: Path) -> subprocess.CompletedProcess:
    env = clean_env(state)
    env.update(
        {
            "ZOTERO_API_KEY": "fake",
            "ZOTERO_LIBRARY_ID": "0",
            "ZOTERO_LIBRARY_TYPE": "user",
            "ZOTERO_WEBSOURCES_COLLECTION_KEY": "FAKE0000",
            "ZOTERO_API_BASE": FAKE_API,
            # Warnings visible and fatal in the real process, not a fixture of it.
            "PYTHONWARNINGS": "error,always::ResourceWarning",
            "PYTHONDEVMODE": "1",
        }
    )
    return subprocess.run(
        [sys.executable, str(PLUGIN_ROOT / "scripts" / script), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_show_claims_runs_clean_under_dev_mode(tmp_path: Path) -> None:
    """Positive control for the subprocess check below: dev mode and an error
    filter print nothing on stderr for a CLI that closes its connections."""
    state = tmp_path / "state"
    _seed_dois(state)

    proc = _run_script("show_claims.py", ["--url", "https://github.com/owner/repo"], state)

    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    assert proc.stdout.splitlines()[0] == "no claims recorded for https://github.com/owner/repo"


@pytest.mark.skipif(not WARNS_ON_LEAK, reason="sqlite3 warns on an unclosed connection from 3.13")
@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason=(
        "verify_dois.py:47 (the real process): under -X dev it prints "
        "'ResourceWarning: unclosed database' on stderr"
    ),
)
def test_verify_dois_dry_run_prints_no_warning_in_a_real_process(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _seed_dois(state)

    proc = _run_script("verify_dois.py", ["--dry-run"], state)

    # Positive control: the count is right and the run succeeds.
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "library rows : 2\nDOIs found   : 1\n"
    # The defect: "ResourceWarning: unclosed database in <sqlite3.Connection ...>".
    with known_defect():
        assert proc.stderr == ""


# --- clean paths: these pass today and must keep passing ----------------------


def test_extraction_and_canonicalization_raise_no_warning() -> None:
    from zotero_capture.url_processing import canonicalize, extract_urls, is_excluded

    message = (
        "See [the paper](https://Example.org/Paper?utm_source=x&id=3#frag) and "
        "https://arxiv.org/abs/2401.00001.\n"
        "Also <https://github.com/owner/repo>, http://[2001:db8::1]/x and "
        "https://localhost/admin.\n\n```\nhttps://inside.example.com/code\n```\n"
    )

    def run():
        urls = extract_urls(message)
        canon = [canonicalize(u) for u in urls]
        return urls, canon, [is_excluded(c) for c in canon]

    expected = (
        [
            "https://Example.org/Paper?utm_source=x&id=3#frag",
            "https://arxiv.org/abs/2401.00001",
            "https://github.com/owner/repo",
            "http://[2001:db8::1]/x",
            "https://localhost/admin",
        ],
        [
            "https://example.org/Paper?id=3",
            "https://arxiv.org/abs/2401.00001",
            "https://github.com/owner/repo",
            "http://[2001:db8::1]/x",
            "https://localhost/admin",
        ],
        # The negative half: reserved, documentation and loopback names are
        # refused; the two real sources are kept.
        [True, False, False, True, True],
    )
    assert _strict(run) == _Run(("ok", expected), 0, [])


def test_capture_message_new_then_known_raises_no_warning(tmp_path: Path) -> None:
    from zotero_capture.capture import capture_message
    from zotero_capture.sqlite_cache import lookup_url

    db = tmp_path / "idx.db"
    zotero = MagicMock()
    zotero.post_webpage_item.return_value = "NEWKEY23"
    zotero.add_tags.return_value = True

    def capture(day: date):
        r = capture_message(
            message="See https://arxiv.org/abs/2401.00001 and https://localhost/admin.",
            project_slug="home",
            context=None,
            today=day,
            db_path=db,
            zotero=zotero,
            title_fetcher=lambda url: f"Title of {url}",
        )
        return r.urls_new, r.urls_excluded, len(r.errors)

    assert _strict(lambda: capture(date(2026, 12, 1))) == _Run(("ok", (1, 1, 0)), 0, [])
    assert zotero.post_webpage_item.call_count == 1
    assert zotero.post_webpage_item.call_args.kwargs["title"] == (
        "Title of https://arxiv.org/abs/2401.00001"
    )

    # A second day: the known URL is re-tagged, not posted again.
    assert _strict(lambda: capture(date(2026, 12, 2))) == _Run(("ok", (0, 1, 0)), 0, [])
    assert zotero.post_webpage_item.call_count == 1
    assert zotero.add_tags.call_count == 1
    assert lookup_url(db, "https://arxiv.org/abs/2401.00001") is not None


PUBLIC = [ipaddress.ip_address("93.184.216.34")]
LOOPBACK = [ipaddress.ip_address("127.0.0.1")]
PROSE = "<p>" + ("A paragraph of real prose about the cited result. " * 40) + "</p>"
PAGE = f"<html><head><title>The Cited Page</title></head><body>{PROSE}</body></html>".encode()


def _page(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content=PAGE)


def test_fetch_title_and_hash_page_raise_no_warning() -> None:
    from zotero_capture.snapshot import hash_page
    from zotero_capture.title_fetcher import build_fetch_client, fetch_title

    def fetch(resolve):
        with build_fetch_client(
            transport=httpx.MockTransport(_page), resolve=lambda h: resolve
        ) as c:
            title = fetch_title("https://site.test/paper", client=c)
            if resolve is not PUBLIC:
                return title, None
            read = hash_page("https://site.test/paper", client=c)
            return title, read.digest

    run = _strict(lambda: fetch(PUBLIC))
    assert run == _Run(("ok", ("The Cited Page", hashlib.sha256(PAGE).hexdigest())), 0, [])

    # The negative half: a host that resolves to loopback is refused, and the
    # URL sentinel comes back -- still without a warning.
    run = _strict(lambda: fetch(LOOPBACK))
    assert run == _Run(("ok", ("https://site.test/paper", None)), 0, [])


def test_zotero_client_post_and_close_raise_no_warning(monkeypatch) -> None:
    from zotero_capture.zotero_client import ZoteroClient

    monkeypatch.setenv("ZOTERO_API_BASE", FAKE_API)
    seen: list[tuple[str, str]] = []

    def api(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url)))
        key = json.loads(request.content)[0]["key"]
        if key == "FAILKEY2":
            return httpx.Response(412, text="precondition failed")
        return httpx.Response(200, json={"successful": {"0": {"key": key}}, "failed": {}})

    def post(key: str):
        with ZoteroClient(
            api_key="fake",
            library_id="0",
            library_type="user",
            web_sources_collection_key="FAKE0000",
            transport=httpx.MockTransport(api),
        ) as z:
            return z.post_webpage_item(
                url_canonical="https://arxiv.org/abs/2401.00001",
                title="A title",
                access_date="2026-12-01",
                tags=["project:home"],
                item_key=key,
            )

    assert _strict(lambda: post("ABCD2345")) == _Run(("ok", "ABCD2345"), 0, [])
    assert seen == [("POST", f"{FAKE_API}/users/0/items")]

    # The negative half: a refused write raises the client's own error, and
    # still nothing is left open or warned about.
    run = _strict(lambda: post("FAILKEY2"))
    assert run == _Run(
        ("raised", "ZoteroError: POST /items failed: 412 precondition failed"), 0, []
    )
    assert seen[-1] == ("POST", f"{FAKE_API}/users/0/items")

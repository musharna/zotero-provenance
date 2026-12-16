"""A downgrade stamps its own moment and keeps the host that answered.

`corroborate_github --apply` took ONE `now` before the loop and wrote it into
`last_attempt_at` for every row (the `hashed_at` shape: a per-run value where
a per-event one belongs), and wrote `final_url=""` -- which means "we never
found out where the request ended" -- over a host the original fetch HAD
recorded. Downgrading the outcome must not erase the address that produced it.
"""

from __future__ import annotations

import contextlib
import datetime
import ipaddress
import sqlite3
from pathlib import Path

import httpx
import pytest

import corroborate_github
from zotero_capture.opjournal import read_events
from zotero_capture.snapshot import GONE, NOT_VISIBLE, OK
from zotero_capture.title_fetcher import build_fetch_client as real_build_fetch_client
from zotero_capture.sqlite_cache import init_db, insert_url, set_fetch_outcome


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv("ZOTERO_API_KEY", "fake")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "0")
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "user")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "FAKE0000")


def _seeded(tmp_path: Path) -> Path:
    db = tmp_path / "i.db"
    init_db(db)
    for i, (url, answered) in enumerate(
        [
            ("https://github.com/o/r1", "https://github.com/o/r1"),
            ("https://github.com/o/r2", "https://github.com/o/r2-renamed"),
        ]
    ):
        insert_url(db, url, f"K{i}", datetime.date(2026, 9, 1))
        set_fetch_outcome(db, url, outcome=GONE, at="T0", final_url=answered)
    return db


def _rows(db: Path) -> list[dict]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    with conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT url_canonical, last_outcome, last_attempt_at, final_url FROM url_index ORDER BY 1"
            )
        ]


def _run(db: Path, monkeypatch, clock):
    monkeypatch.setattr(
        corroborate_github, "repo_visibility", lambda slug, **kw: corroborate_github.VISIBLE
    )
    monkeypatch.setattr(corroborate_github, "read_token", lambda: "t")
    monkeypatch.setattr(
        corroborate_github, "build_fetch_client", lambda **kw: contextlib.nullcontext(object())
    )
    return corroborate_github.main(["--apply", "--db-path", str(db), "--sleep", "0"], clock=clock)


def test_each_downgrade_is_stamped_when_IT_happened(tmp_path, monkeypatch, creds) -> None:
    db = _seeded(tmp_path)
    ticks = iter(["T1", "T2", "T3"])
    reads: list[str] = []

    def clock() -> str:
        reads.append(next(ticks))
        return reads[-1]

    assert _run(db, monkeypatch, clock) == 0
    rows = _rows(db)
    assert [r["last_outcome"] for r in rows] == [NOT_VISIBLE, NOT_VISIBLE]
    stamps = [r["last_attempt_at"] for r in rows]
    assert len(set(stamps)) == 2, stamps
    assert len(reads) == 2, "the clock is read per ROW, not per run"


def test_a_downgrade_keeps_the_host_that_answered(tmp_path, monkeypatch, creds) -> None:
    db = _seeded(tmp_path)
    _run(db, monkeypatch, lambda: "T1")
    assert [r["final_url"] for r in _rows(db)] == [
        "https://github.com/o/r1",
        "https://github.com/o/r2-renamed",
    ]


# --- review of corroborate_github (2026-12-15) ------------------------------
#
# Each test below drives the REAL fetch client (`build_fetch_client`, address
# guard included) and the REAL `repo_visibility` against a mock GitHub. Only
# the transport and the resolver are fakes; nothing leaves the process.

_PUBLIC = ipaddress.ip_address("140.82.112.6")


def _seed(tmp_path: Path, urls: list[str]) -> Path:
    db = tmp_path / "i.db"
    init_db(db)
    for i, url in enumerate(urls):
        insert_url(db, url, f"K{i}", datetime.date(2026, 9, 1))
        set_fetch_outcome(db, url, outcome=GONE, at="T0", final_url=url)
    return db


def _by_url(db: Path) -> dict[str, dict]:
    return {r["url_canonical"]: r for r in _rows(db)}


def _github(monkeypatch, answer, *, resolve=None) -> list[str]:
    """Route the script's client to `answer(owner, repo, request)`.

    `answer` returns a status code or raises. Returns the slugs asked, in order.
    """
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        _, _, owner, repo = request.url.path.split("/")
        asked.append(f"{owner}/{repo}")
        return httpx.Response(answer(owner, repo, request), json={})

    def build(**kw):
        return real_build_fetch_client(
            transport=httpx.MockTransport(handler),
            resolve=resolve or (lambda host: [_PUBLIC]),
            **kw,
        )

    monkeypatch.setattr(corroborate_github, "build_fetch_client", build)
    monkeypatch.setattr(corroborate_github, "read_token", lambda: "t")
    return asked


def _main(db: Path, *extra: str) -> int:
    return corroborate_github.main(
        ["--db-path", str(db), "--sleep", "0", *extra], clock=lambda: "T1"
    )


@pytest.mark.parametrize("failure", ["timeout", "connect", "resolver"])
def test_one_request_that_cannot_be_asked_costs_only_its_own_row(
    tmp_path, monkeypatch, creds, capsys, failure
) -> None:
    """A transport failure on one repo aborted the whole run: a traceback, no
    summary, and under --apply not one of the rows GitHub HAD confirmed was
    downgraded, because the writes happen after the loop. `repo_visibility`
    documents UNKNOWN for "we could not ask"; the script now gives it that."""
    urls = [f"https://github.com/o/r{i}" for i in (1, 2, 3)]
    db = _seed(tmp_path, urls)
    resolves = iter([[_PUBLIC], None, [_PUBLIC]])

    def resolve(host):
        got = next(resolves)
        if got is None:
            raise OSError("Temporary failure in name resolution")
        return got

    def answer(owner, repo, request):
        if repo == "r2" and failure == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if repo == "r2" and failure == "connect":
            raise httpx.ConnectError("refused", request=request)
        return 200

    asked = _github(monkeypatch, answer, resolve=resolve if failure == "resolver" else None)
    assert _main(db, "--apply") == 0
    rows = _by_url(db)
    # The failed row is untouched: an unasked question proves nothing.
    assert rows[urls[1]]["last_outcome"] == GONE
    assert rows[urls[1]]["last_attempt_at"] == "T0"
    # Positive control: the rows on either side of it were asked and settled.
    assert rows[urls[0]]["last_outcome"] == NOT_VISIBLE
    assert rows[urls[2]]["last_outcome"] == NOT_VISIBLE
    if failure != "resolver":
        assert asked == ["o/r1", "o/r2", "o/r3"]
    out = capsys.readouterr().out
    assert "could not ask" in out and "o/r2" in out
    assert "downgraded: 2" in out


@pytest.mark.parametrize("bad", ["-1", "-0.001", "nan", "inf", "-inf", "ten"])
def test_an_impossible_sleep_is_refused_before_anything_is_asked(
    tmp_path, monkeypatch, creds, bad
) -> None:
    """`--sleep -1` was accepted, read the token, made the first API call, and
    only then crashed in `time.sleep` (ValueError; `inf` an OverflowError).
    `--sleep=` so that `-inf` reaches the type check rather than argparse's
    "looks like an option" refusal."""
    db = _seed(tmp_path, ["https://github.com/o/r1", "https://github.com/o/r2"])
    asked = _github(monkeypatch, lambda *a: 200)
    with pytest.raises(SystemExit) as refused:
        corroborate_github.main(["--db-path", str(db), f"--sleep={bad}"])
    assert refused.value.code == 2
    assert asked == []
    assert {r["last_outcome"] for r in _rows(db)} == {GONE}


@pytest.mark.parametrize("ok", ["0", "-0.0", "0.001", "1e-4"])
def test_a_possible_sleep_is_slept(tmp_path, monkeypatch, creds, ok) -> None:
    db = _seed(tmp_path, ["https://github.com/o/r1"])
    asked = _github(monkeypatch, lambda *a: 200)
    slept: list[float] = []
    monkeypatch.setattr(corroborate_github.time, "sleep", slept.append)
    assert corroborate_github.main(["--db-path", str(db), "--sleep", ok]) == 0
    assert asked == ["o/r1"]
    assert slept == [float(ok)]


@pytest.mark.parametrize(
    "concurrent",
    [
        # snapshot re-read it and it is back
        dict(outcome=OK, at="T9", final_url="https://github.com/o/r1"),
        # snapshot re-read it, still 404, from a different address
        dict(outcome=GONE, at="T9", final_url="https://github.com/o/r1-moved"),
    ],
    ids=["came-back", "re-recorded"],
)
def test_a_row_rewritten_during_the_run_is_not_overwritten(
    tmp_path, monkeypatch, creds, capsys, concurrent
) -> None:
    """Rows are read once, then every repo is asked (0.7 s apart by default),
    then the downgrades are written blind. A snapshot that recorded a newer
    outcome in between was overwritten with `not_visible` -- turning an `ok`
    into a downgrade the docstring says cannot happen ("`gone` becomes
    `not_visible`", nothing else) and erasing the newer `final_url`."""
    url1, url2 = "https://github.com/o/r1", "https://github.com/o/r2"
    db = _seed(tmp_path, [url1, url2])

    def answer(owner, repo, request):
        if repo == "r1":
            set_fetch_outcome(db, url1, **concurrent)
        return 200

    _github(monkeypatch, answer)
    assert _main(db, "--apply") == 0
    rows = _by_url(db)
    assert {k: rows[url1][k] for k in ("last_outcome", "last_attempt_at", "final_url")} == {
        "last_outcome": concurrent["outcome"],
        "last_attempt_at": concurrent["at"],
        "final_url": concurrent["final_url"],
    }
    # Positive control: the row nobody touched is downgraded as before.
    assert rows[url2]["last_outcome"] == NOT_VISIBLE
    assert rows[url2]["last_attempt_at"] == "T1"
    outcomes = {
        e["seq"]: (e["state"], e["detail"]) for e in read_events(db) if e["event"] == "outcome"
    }
    assert outcomes[1][0] == "refused" and "changed" in outcomes[1][1]
    assert outcomes[2] == ("done", "")
    assert "refused: 1" in capsys.readouterr().out


def test_a_row_deleted_during_the_run_is_refused_not_written(
    tmp_path, monkeypatch, creds, capsys
) -> None:
    url1, url2 = "https://github.com/o/r1", "https://github.com/o/r2"
    db = _seed(tmp_path, [url1, url2])

    def answer(owner, repo, request):
        if repo == "r1":
            with contextlib.closing(sqlite3.connect(db)) as c, c:
                c.execute("DELETE FROM url_index WHERE url_canonical = ?", (url1,))
        return 200

    _github(monkeypatch, answer)
    assert _main(db, "--apply") == 0
    assert list(_by_url(db)) == [url2]
    assert _by_url(db)[url2]["last_outcome"] == NOT_VISIBLE
    states = [(e["state"], e["detail"]) for e in read_events(db) if e["event"] == "outcome"]
    assert states == [("refused", "row disappeared"), ("done", "")]
    out = capsys.readouterr().out
    assert "downgraded: 1" in out and "refused: 1" in out


def test_an_unparseable_row_does_not_abort_the_listing(tmp_path, monkeypatch, creds) -> None:
    """`https://[::1` -- what the library once stored for every IPv6 URL (#53) --
    made `repo_slug`'s bare `urlsplit` raise inside the candidate listing, so no
    row was asked about at all. It names no repository; it is skipped."""
    good = "https://github.com/o/r1"
    db = _seed(tmp_path, ["https://[::1", good, "https://[github.com]/o/r"])
    asked = _github(monkeypatch, lambda *a: 200)
    assert _main(db, "--apply") == 0
    assert asked == ["o/r1"]
    rows = _by_url(db)
    assert rows[good]["last_outcome"] == NOT_VISIBLE
    assert rows["https://[::1"]["last_outcome"] == GONE


def test_the_journal_records_the_attempt_time_it_overwrites(tmp_path, monkeypatch, creds) -> None:
    """A step journals what it is about to REPLACE (opjournal.step). The
    downgrade overwrites `last_attempt_at`, and the journal kept only the URL
    and the outcome, so the earlier attempt time existed nowhere afterwards."""
    db = _seed(tmp_path, ["https://github.com/o/r1"])
    _github(monkeypatch, lambda *a: 200)
    assert _main(db, "--apply") == 0
    (step,) = [e for e in read_events(db) if e["event"] == "step"]
    assert step["before"] == {
        "url": "https://github.com/o/r1",
        "outcome": GONE,
        "last_attempt_at": "T0",
    }
    assert _rows(db)[0]["last_attempt_at"] == "T1"


def test_the_real_script_refuses_a_bad_pause_and_reads_a_clean_index(tmp_path) -> None:
    """The script as a user runs it: its own interpreter, `__main__`, argparse,
    exit status. No row names a repo root, so nothing reaches the token or the
    network."""
    import os
    import subprocess
    import sys

    script = Path(corroborate_github.__file__)
    db = _seed(tmp_path, ["https://example.org/gone"])
    env = {
        **os.environ,
        "ZOTERO_API_KEY": "fake",
        "ZOTERO_LIBRARY_ID": "0",
        "ZOTERO_LIBRARY_TYPE": "user",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "FAKE0000",
    }

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(script), "--db-path", str(db), *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

    bad = run("--sleep=-1")
    assert bad.returncode == 2
    assert "must be finite and >= 0" in bad.stderr
    good = run("--sleep=0")
    assert good.returncode == 0, good.stderr
    assert "1 rows marked gone; 0 of them name a repo root" in good.stdout

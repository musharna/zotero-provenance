"""The invariants of `corroborate_github`, over generated indexes.

hypothesis is not a dev dependency, so the generator is a seeded `random`:
each seed builds an index of up to a dozen rows drawn from URL shapes that do
and do not name a repo root, with every recorded outcome, and a GitHub that
answers each repo with any status or a transport failure. The run then goes
through the REAL fetch client and `repo_visibility`; only the transport and
the resolver are fakes.

What must hold for every such index:

  * a row changes only if it was `gone`, names a repo root, and GitHub said 200;
  * a changed row becomes `not_visible`, stamped with the clock, and keeps
    `final_url` (or "" for NULL) and every other column;
  * every other row, and every other column, is byte-for-byte unchanged;
  * a dry run changes nothing and journals nothing;
  * without a token nothing is asked, and nothing changes;
  * each candidate row is asked exactly once, in index order.
"""

from __future__ import annotations

import datetime
import ipaddress
import random
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest

import corroborate_github
from zotero_capture.opjournal import journal_path, read_events
from zotero_capture.snapshot import BLOCKED, GONE, MALFORMED, NOT_VISIBLE, OK
from zotero_capture.sqlite_cache import init_db, insert_url, set_fetch_outcome
from zotero_capture.title_fetcher import build_fetch_client as real_build_fetch_client

_PUBLIC = ipaddress.ip_address("140.82.112.6")

# (url, the owner/repo it names or None). Written out, not computed: the table
# is the claim, and computing it with `repo_slug` would test nothing.
URLS: list[tuple[str, tuple[str, str] | None]] = [
    ("https://github.com/o/r", ("o", "r")),
    ("https://www.github.com/o/r", ("o", "r")),
    ("https://github.com/o/r/", ("o", "r")),
    ("https://github.com/O-1/r.git", ("O-1", "r")),
    ("https://github.com/a_b/c.d", ("a_b", "c.d")),
    ("https://github.com/o/r2#readme", ("o", "r2")),
    ("https://github.com/o/r3?tab=readme", ("o", "r3")),
    ("http://github.com/x/y", ("x", "y")),
    # GitHub caps an owner at 39 characters; past that `repo_slug` names
    # nothing (and an unbounded name failed to build as a request at all).
    ("https://github.com/" + "o" * 39 + "/r", ("o" * 39, "r")),
    ("https://github.com/" + "o" * 300 + "/r", None),
    ("https://github.com/o/r/issues/1", None),
    ("https://github.com/o", None),
    ("https://github.com/o/.git", None),
    ("https://github.com/settings/profile", None),
    ("https://github.com/orgs/x", None),
    ("https://gist.github.com/o/abc", None),
    ("https://raw.githubusercontent.com/o/r/HEAD/x", None),
    ("https://example.org/o/r", None),
    ("https://github.com/ö/r", None),
    ("https://github.com/o/r@main", None),
    ("https://github.com/o/r.git@0123abc", None),
    ("https://[::1", None),
    ("https://[github.com]/o/r", None),
    ("not a url", None),
    ("", None),
]

# None: never fetched, so last_outcome stays NULL.
OUTCOMES = [GONE, GONE, GONE, OK, NOT_VISIBLE, BLOCKED, MALFORMED, None]
# What GitHub answers; "timeout" raises from the transport.
ANSWERS = [200, 200, 404, 401, 403, 301, 429, 500, "timeout"]

SEEDS = range(60)


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv("ZOTERO_API_KEY", "fake")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "0")
    monkeypatch.setenv("ZOTERO_LIBRARY_TYPE", "user")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "FAKE0000")


def _plan(seed: int):
    """One generated world: the rows (url, outcome, final_url) and GitHub's answers."""
    rng = random.Random(seed)
    rows = []
    for url, _ in rng.sample(URLS, rng.randint(0, 12)):
        outcome = rng.choice(OUTCOMES)
        final = rng.choice([url, url + "-moved", ""]) if outcome is not None else None
        rows.append((url, outcome, final))
    answers = {f"{o}/{r}": rng.choice(ANSWERS) for (o, r) in filter(None, dict(URLS).values())}
    return rows, answers


def _snapshot(db: Path) -> dict[str, dict]:
    with closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        return {r["url_canonical"]: dict(r) for r in conn.execute("SELECT * FROM url_index")}


def _github(monkeypatch, answers: dict[str, object], *, token: str = "t") -> list[str]:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {token}"
        _, _, owner, repo = request.url.path.split("/")
        asked.append(f"{owner}/{repo}")
        a = answers[f"{owner}/{repo}"]
        if a == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(a, json={})

    def build(**kw):
        return real_build_fetch_client(
            transport=httpx.MockTransport(handler), resolve=lambda host: [_PUBLIC], **kw
        )

    monkeypatch.setattr(corroborate_github, "build_fetch_client", build)
    monkeypatch.setattr(corroborate_github, "read_token", lambda: token)
    return asked


def _world(seed: int, tmp_path: Path):
    rows, answers = _plan(seed)
    db = tmp_path / "i.db"
    init_db(db)
    for i, (url, outcome, final) in enumerate(rows):
        insert_url(db, url, f"K{i}", datetime.date(2026, 9, 1))
        if outcome is not None:
            set_fetch_outcome(db, url, outcome=outcome, at=f"T0-{i}", final_url=final)
    slug_of = dict(URLS)
    candidates = [(u, slug_of[u]) for u, outcome, _ in rows if outcome == GONE and slug_of[u]]
    return db, answers, candidates


# The seeds run in a loop inside each test, not as parameters: the README's
# test count is held within ten percent of the collected total
# (test_version.py), and 140 parametrized cases would break it. Every
# assertion names its seed instead.


def _seeded_worlds(tmp_path: Path, seeds=SEEDS):
    for seed in seeds:
        here = tmp_path / f"seed{seed}"
        here.mkdir()
        yield (seed, *_world(seed, here))


def test_apply_changes_exactly_the_confirmed_gone_repo_roots(tmp_path, monkeypatch, creds) -> None:
    for seed, db, answers, candidates in _seeded_worlds(tmp_path):
        before = _snapshot(db)
        asked = _github(monkeypatch, answers)
        code = corroborate_github.main(
            ["--apply", "--db-path", str(db), "--sleep", "0"], clock=lambda: "T1"
        )
        after = _snapshot(db)

        assert code == 0, seed
        assert asked == [f"{o}/{r}" for _, (o, r) in candidates], seed
        confirmed = {u for u, (o, r) in candidates if answers[f"{o}/{r}"] == 200}
        assert set(after) == set(before), seed
        for url, row in before.items():
            if url in confirmed:
                assert after[url] == {
                    **row,
                    "last_outcome": NOT_VISIBLE,
                    "last_attempt_at": "T1",
                    "final_url": row["final_url"] or "",
                }, (seed, url)
            else:
                assert after[url] == row, (seed, url)

        steps = [e for e in read_events(db) if e["event"] == "step"]
        states = [e["state"] for e in read_events(db) if e["event"] == "outcome"]
        assert sorted(s["before"]["url"] for s in steps) == sorted(confirmed), seed
        assert states == ["done"] * len(confirmed), seed


def test_a_dry_run_changes_nothing_and_journals_nothing(
    tmp_path, monkeypatch, creds, capsys
) -> None:
    for seed, db, answers, candidates in _seeded_worlds(tmp_path):
        before = _snapshot(db)
        asked = _github(monkeypatch, answers)
        assert corroborate_github.main(["--db-path", str(db), "--sleep", "0"]) == 0, seed
        assert _snapshot(db) == before, seed
        assert not journal_path(db).exists(), seed
        assert asked == [f"{o}/{r}" for _, (o, r) in candidates], seed
        out = capsys.readouterr().out
        n = sum(1 for _, (o, r) in candidates if answers[f"{o}/{r}"] == 200)
        if candidates:
            assert f"would downgrade {n}; leaving {len(candidates) - n} unchanged" in out, seed
            assert "Dry run. Nothing changed." in out, seed


def test_without_a_token_nothing_is_asked_and_nothing_changes(tmp_path, monkeypatch, creds) -> None:
    for seed, db, answers, candidates in _seeded_worlds(tmp_path, SEEDS[:20]):
        before = _snapshot(db)
        asked = _github(monkeypatch, answers, token="")
        code = corroborate_github.main(["--apply", "--db-path", str(db), "--sleep", "0"])
        assert code == (2 if candidates else 0), seed
        assert asked == [], seed
        assert _snapshot(db) == before, seed
        assert not journal_path(db).exists(), seed


def test_the_generator_reaches_every_branch_it_claims_to() -> None:
    """A generator that never produced a confirmed row, a refused one or an
    empty index would make the properties above vacuous."""
    seen = {"empty": 0, "confirmed": 0, "not_confirmed": 0, "non_gone_root": 0, "null": 0}
    slug_of = dict(URLS)
    for seed in SEEDS:
        rows, answers = _plan(seed)
        seen["empty"] += not rows
        for url, outcome, _ in rows:
            slug = slug_of[url]
            seen["null"] += outcome is None
            if slug and outcome == GONE:
                key = "confirmed" if answers[f"{slug[0]}/{slug[1]}"] == 200 else "not_confirmed"
                seen[key] += 1
            elif slug:
                seen["non_gone_root"] += 1
    assert all(seen.values()), seen


def test_a_row_is_a_candidate_exactly_when_it_names_a_repo_root() -> None:
    wrong = [(u, corroborate_github._repo_root(u), s) for u, s in URLS]
    wrong = [w for w in wrong if w[1] != w[2]]
    assert wrong == []


def test_a_finite_non_negative_pause_parses() -> None:
    for text, value in [("0", 0.0), ("0.7", 0.7), ("1e3", 1000.0), ("-0", 0.0), (" 2 ", 2.0)]:
        assert corroborate_github._seconds(text) == value, text


def test_any_other_pause_is_an_argument_error() -> None:
    for text in ["-1", "-1e-9", "nan", "NaN", "inf", "-inf", "1e400", "", "x"]:
        with pytest.raises(corroborate_github.argparse.ArgumentTypeError):
            corroborate_github._seconds(text)
    # positive control in the same test: the boundary itself is accepted
    assert corroborate_github._seconds("0") == 0.0

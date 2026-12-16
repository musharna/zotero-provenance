"""`snapshot_pages.py` driven in-process, end to end, with only Zotero faked.

Every other test of this CLI ran it as a subprocess that argparse stopped before
`load_config`, so no line past the argument checks had ever executed under the
suite. These run `main()` through the real `build_fetch_client` (with its
address guard, over a mock transport and a fixed resolver), the real
`hash_page`, `page_is_visible`, `snapshot` and `verify`, and a real index on
disk. The Zotero client is the one thing replaced: a recorder that never opens
a socket, so no run here can write to a library.

Time is faked where spacing is the claim. A wall-clock budget cannot tell a
slow host from a broken test; a clock that only moves when something sleeps can
say exactly how far apart two requests were.
"""

from __future__ import annotations

import datetime
import hashlib
import ipaddress
import math
import random
import runpy
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

import snapshot_pages
from zotero_capture import title_fetcher
from zotero_capture.snapshot import MAX_PENALTY_S
from zotero_capture.sqlite_cache import init_db, insert_url, row_for_url, set_content_hash

CLI = Path(snapshot_pages.__file__)
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


# --- harness ------------------------------------------------------------------


class FakeZotero:
    """Records stamps; never touches the network."""

    def __init__(self) -> None:
        self.stamps: list[tuple[str, str, str | None]] = []
        self.built = 0

    def __enter__(self) -> FakeZotero:
        return self

    def __exit__(self, *exc) -> None:
        return None

    def record_content_hash(self, key: str, digest: str, *, expect_url: str | None = None) -> bool:
        self.stamps.append((key, digest, expect_url))
        return True


class FakeTime:
    """`time` as the CLI sees it, on a clock that moves only when slept on."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        # The real `time.sleep` refuses these; the fake must too, or it would
        # hide the crash the arguments are checked for.
        if math.isnan(seconds) or seconds < 0:
            raise ValueError(f"sleep length must be non-negative, got {seconds}")
        # Not `isinf`: a FINITE delay past ~9.2e9 s overflows the conversion to
        # nanoseconds too, and a fake that knew only `inf` hid exactly that.
        # An unlocked lock's `acquire(timeout=)` runs the same C conversion,
        # bounded by `threading.TIMEOUT_MAX`, and returns at once.
        unlocked = threading.Lock()
        unlocked.acquire(timeout=seconds)
        unlocked.release()
        self.slept.append(seconds)
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


class Site:
    """The internet, as a table: url -> (status, body)."""

    def __init__(self, pages: dict[str, tuple[int, bytes]], clock: FakeTime | None = None):
        self.pages = pages
        self.clock = clock
        self.requests: list[tuple[float, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        # The address guard pins the request to the resolved IP and carries the
        # name in Host, so the URL the site sees is rebuilt from that.
        host = request.headers["host"]
        url = f"{request.url.scheme}://{host}{request.url.raw_path.decode('ascii')}"
        if url.endswith("/") and request.url.raw_path == b"/":
            url = url[:-1]
        self.requests.append((self.clock.now if self.clock else 0.0, url))
        status, body = self.pages.get(url, (404, b"not here"))
        if 300 <= status < 400:
            return httpx.Response(status, headers={"location": body.decode("ascii")})
        if status == 429:
            # The longest backoff the engine will honour, so the pacer's wait
            # is the base delay plus everything it can add to it.
            return httpx.Response(status, headers={"retry-after": str(int(MAX_PENALTY_S))})
        return httpx.Response(status, content=body, headers={"content-type": "text/plain"})


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """Configure a run of `main()` that can reach nothing real."""
    for name in [k for k in list(__import__("os").environ) if k.startswith("ZOTERO_")]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / ".home"))
    monkeypatch.setenv("ZOTERO_SECRETS_FILE", str(tmp_path / "no-such-secrets.env"))
    monkeypatch.setenv("ZOTERO_API_KEY", "fake-key")
    monkeypatch.setenv("ZOTERO_LIBRARY_ID", "0")
    monkeypatch.setenv("ZOTERO_WEBSOURCES_COLLECTION_KEY", "FAKECOLL")
    # Logging setup rebinds stdout and parks a handler on the capture stream of
    # whichever test ran first; neither is what these tests are about.
    monkeypatch.setattr(snapshot_pages, "configure_cli_logging", lambda: None)

    real_snapshot, real_verify = snapshot_pages.snapshot, snapshot_pages.verify
    runs = iter(range(1_000_000))

    class Run:
        def __init__(self) -> None:
            state = tmp_path / f"state{next(runs)}"
            state.mkdir()
            monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(state))
            self.db = db = state / "url_index.db"
            init_db(db)
            self.zotero = FakeZotero()
            self.site = Site({})
            self.time: FakeTime | None = None

        def fresh(self) -> Run:
            """A new index, library and site, for a test that runs many batches."""
            return Run()

        def seed(self, *urls: str, hashed: dict[str, tuple[str, int, bool]] | None = None):
            db = self.db
            for i, url in enumerate(urls):
                insert_url(db, url, f"K{i}", datetime.date(2026, 1, 1) + datetime.timedelta(i))
            for url, (digest, covers, complete) in (hashed or {}).items():
                set_content_hash(
                    db,
                    url,
                    content_hash=digest,
                    hashed_at="EARLIER",
                    covers_bytes=covers,
                    complete=complete,
                    sketch="",
                    sketch_algo="",
                )

        def serve(self, pages: dict[str, tuple[int, bytes]]) -> None:
            self.site.pages = pages

        def fake_time(self) -> FakeTime:
            """Route every sleep the run makes -- the engine's pacer and the
            CLI's own -- onto one fake clock."""
            self.time = FakeTime()
            self.site.clock = self.time
            monkeypatch.setattr(snapshot_pages, "time", self.time)

            def timed_snapshot(*a, **kw):
                return real_snapshot(
                    *a, sleeper=self.time.sleep, monotonic=self.time.monotonic, **kw
                )

            def timed_verify(*a, **kw):
                return real_verify(*a, sleeper=self.time.sleep, monotonic=self.time.monotonic, **kw)

            monkeypatch.setattr(snapshot_pages, "snapshot", timed_snapshot)
            monkeypatch.setattr(snapshot_pages, "verify", timed_verify)
            return self.time

        def __call__(self, *argv: str) -> int:
            real_builder = title_fetcher.build_fetch_client

            def fetch_client(*, timeout: float) -> httpx.Client:
                return real_builder(
                    timeout=timeout,
                    transport=httpx.MockTransport(self.site.handler),
                    # A public documentation address: the guard runs, and passes.
                    resolve=lambda host: [ipaddress.ip_address("93.184.216.34")],
                )

            def zotero_client(config, *, timeout: float) -> FakeZotero:
                self.zotero.built += 1
                return self.zotero

            monkeypatch.setattr(snapshot_pages, "build_fetch_client", fetch_client)
            monkeypatch.setattr(snapshot_pages, "build_client", zotero_client)
            monkeypatch.setattr(sys, "argv", ["snapshot_pages.py", *argv])
            try:
                return snapshot_pages.main()
            except SystemExit as e:
                return int(e.code or 0)

        def row(self, url: str) -> dict:
            got = row_for_url(self.db, url)
            assert got is not None
            return got

    return Run()


# --- --max-bytes: a cap of nothing is not a hash of something -----------------


@pytest.mark.parametrize("cap", ["0", "-1", "-3", "-4096"])
def test_a_non_positive_cap_is_refused_before_anything_is_stamped(cli, capsys, cap) -> None:
    """`--max-bytes 0` read zero bytes of every page, called that a truncated
    hash of it, stamped sha256("") onto the Zotero item and wrote it into the
    index -- where a row with a hash is never selected for hashing again, and
    every later verify "agrees" over the same empty prefix. A negative cap was
    worse: `chunk[:max_bytes - read]` slices from the END, so `-3` hashed all
    but the last three bytes of whichever chunk came first (a span set by the
    transport) and recorded it as covering -3 bytes.

    Seen failing on the unfixed CLI: exit 0, one stamp of sha256("") for "0",
    and of sha256(b"hello wo") with covers_bytes == -3 for "-3".
    """
    url = "https://h.test/a"
    cli.seed(url)
    cli.serve({url: (200, b"hello world")})

    code = cli("--max-bytes", cap, "--sleep", "0")

    assert cli.zotero.stamps == [], f"--max-bytes {cap} stamped {cli.zotero.stamps} as provenance"
    assert cli.row(url)["content_hash"] == ""
    assert cli.site.requests == [], "a refused run still fetched"
    assert code == 2
    assert "--max-bytes" in capsys.readouterr().err


@pytest.mark.parametrize("cap", ["0", "-1"])
def test_a_non_positive_cap_is_refused_on_verify_too(cli, capsys, cap) -> None:
    """A whole row is re-read under the current cap, so on this path the cap
    decides the comparison: 0 re-reads nothing and compares "" with the stored
    digest, and a negative cap again slices from the end of a chunk."""
    url = "https://h.test/a"
    cli.seed(url, hashed={url: (hashlib.sha256(b"hello world").hexdigest(), 11, True)})
    cli.serve({url: (200, b"hello world")})

    code = cli("--verify", "--max-bytes", cap, "--sleep", "0")

    assert cli.site.requests == []
    assert cli.row(url)["verify_outcome"] == ""
    assert code == 2
    assert "--max-bytes" in capsys.readouterr().err


def test_the_smallest_real_cap_is_still_honoured(cli) -> None:
    """Positive control for the refusal: 1 is a cap, and a cap below the page
    length is a stated prefix, hashed to exactly that many bytes."""
    url = "https://h.test/a"
    cli.seed(url)
    cli.serve({url: (200, b"hello world")})

    assert cli("--max-bytes", "1", "--sleep", "0") == 0

    assert cli.zotero.stamps == [("K0", hashlib.sha256(b"h").hexdigest(), url)]
    row = cli.row(url)
    assert row["hash_bytes"] == 1
    assert row["hash_truncated"] == 1


# --- --sleep: a delay the clock cannot keep -----------------------------------


# The largest base delay the run can keep: the pacer sleeps up to this plus the
# largest penalty a host can ask for, and `time.sleep` cannot convert more than
# `threading.TIMEOUT_MAX`.
LONGEST_SLEEP_S = threading.TIMEOUT_MAX - MAX_PENALTY_S


@pytest.mark.parametrize(
    "delay",
    # "1e400" parses to inf, so it is the inf case again; "1e20" and "9.3e9"
    # are the FINITE floats `time.sleep` cannot convert, which `isfinite` let
    # through (PR #96 review).
    ["-1", "-0.5", "nan", "inf", "-inf", "1e400", "1e20", "9.3e9"],
)
def test_an_unkeepable_delay_is_refused_before_the_run_starts(cli, capsys, delay) -> None:
    """`--sleep -1` parsed, the engine's pacer quietly treated it as "no delay",
    and the run went ahead -- until the first 404 under a parent, where the
    corroboration probe called `time.sleep(-1)` and the ValueError escaped the
    loop. Every row already read was written; the report of them never
    printed; every row after it was abandoned. `nan` did the same, and `inf`
    raised OverflowError there instead -- as does any finite delay too long to
    convert to nanoseconds, which the first fix (`math.isfinite`) still let in.

    Seen failing on the unfixed CLI: ValueError ("sleep length must be
    non-negative") out of `main()` after its first request, for -1; and on the
    `isfinite` fix, OverflowError ("timestamp out of range for C PyTime_t")
    after its first request, for 1e20 and 9.3e9.

    Real `time.sleep` on purpose: the crash is a property of the real call.
    """
    dead, alive = "https://h.test/x/a", "https://other.test/b"
    cli.seed(dead, alive)
    cli.serve({"https://h.test/x": (200, b"listing"), alive: (200, b"page")})

    code = cli("--sleep", delay)

    assert cli.site.requests == [], f"--sleep {delay} ran {cli.site.requests} before failing"
    assert code == 2
    assert "--sleep" in capsys.readouterr().err


def test_a_zero_delay_still_runs_the_whole_batch(cli) -> None:
    """Positive control: 0 is a delay (none), and the batch with the probe in it
    completes: the dead page is corroborated as gone and the live one stamped."""
    dead, alive = "https://h.test/x/a", "https://other.test/b"
    cli.seed(dead, alive)
    cli.serve({"https://h.test/x": (200, b"listing"), alive: (200, b"page")})

    assert cli("--sleep", "0") == 0

    assert cli.row(dead)["last_outcome"] == "gone"
    assert cli.zotero.stamps == [("K1", hashlib.sha256(b"page").hexdigest(), alive)]


def test_the_longest_keepable_delay_is_kept_even_under_the_largest_penalty(cli) -> None:
    """Positive control at the bound: the largest accepted `--sleep`, on a host
    that has asked for the largest backoff, is a wait `time.sleep` can make.
    The fake clock converts each delay the way the real call does, so a bound
    one penalty too generous fails here with OverflowError."""
    clock = cli.fake_time()
    refused, after = "https://h.test/a", "https://h.test/b"
    cli.seed(refused, after)
    cli.serve({refused: (429, b""), after: (200, b"page")})

    assert cli("--sleep", repr(LONGEST_SLEEP_S)) == 0

    assert [u for _, u in cli.site.requests] == [refused, after]
    assert max(clock.slept) == LONGEST_SLEEP_S + MAX_PENALTY_S == threading.TIMEOUT_MAX
    assert cli.row(refused)["last_outcome"] == "rate_limited"
    assert cli.zotero.stamps == [("K1", hashlib.sha256(b"page").hexdigest(), after)]


def test_a_delay_past_the_longest_keepable_one_is_refused(cli, capsys) -> None:
    """The other side of the bound, one second past it. Below the conversion
    limit on its own, so `isfinite` and the probe's own sleep both accepted it;
    the pacer then overflowed on the first host that asked for a backoff.

    Seen failing on the `isfinite` fix: it ran and exited 0, but the second
    request's wait (bound + 1 + 120 s) raised OverflowError in the pacer, which
    the engine logged as "bug while reading", so that row went unread and
    unstamped while the run reported success.
    """
    cli.fake_time()
    refused, after = "https://h.test/a", "https://h.test/b"
    cli.seed(refused, after)
    cli.serve({refused: (429, b""), after: (200, b"page")})

    code = cli("--sleep", repr(LONGEST_SLEEP_S + 1))

    assert cli.site.requests == [], f"ran {cli.site.requests} before failing"
    assert code == 2
    assert "--sleep" in capsys.readouterr().err


# --- the corroboration probe is a request too ---------------------------------


def _gaps_by_host(requests: list[tuple[float, str]]) -> dict[str, list[float]]:
    last: dict[str, float] = {}
    gaps: dict[str, list[float]] = {}
    for at, url in requests:
        host = urlsplit(url).netloc
        if host in last:
            gaps.setdefault(host, []).append(at - last[host])
        last[host] = at
    return gaps


def test_the_request_after_a_probe_waits_for_the_probe(cli) -> None:
    """`--sleep` promises a minimum interval between two requests to the SAME
    host. The probe that corroborates a 404 slept before it went, but the
    engine's pacer never saw it, so the next row on that host was paced from
    the 404 -- whose interval the probe's own sleep had already used up -- and
    went out the instant the probe returned.

    Seen failing on the unfixed CLI: h.test requests at t=0, 2, 2 (a gap of 0).

    The other host is the control on the cost: a row on a different host after
    the probe is not delayed by it at all.
    """
    clock = cli.fake_time()
    dead, elsewhere, same = "https://h.test/x/a", "https://other.test/b", "https://h.test/y"
    cli.seed(dead, elsewhere, same)
    cli.serve({"https://h.test/x": (200, b"listing"), elsewhere: (200, b"o"), same: (200, b"s")})

    assert cli("--sleep", "2") == 0

    assert [u for _, u in cli.site.requests] == [dead, "https://h.test/x", elsewhere, same]
    gaps = _gaps_by_host(cli.site.requests)
    assert min(gaps["h.test"]) >= 2, f"h.test requests at {cli.site.requests}"
    # The probe left at 2 and other.test had never been asked: no wait for it.
    assert cli.site.requests[2][0] == cli.site.requests[1][0]
    # Positive control: the run still did its work.
    assert cli.row(dead)["last_outcome"] == "gone"
    assert {s[2] for s in cli.zotero.stamps} == {elsewhere, same}
    assert clock.now == 4.0


def test_a_probe_after_a_redirect_still_waits_for_the_host_that_404d(cli) -> None:
    """Why the probe keeps its full delay. A resolver redirected to the host
    that answered 404, and the probe goes to THAT host's parent -- a host the
    pacer has only ever heard of by the resolver's name, so pacing by name
    alone would send the probe the instant the 404 came back.

    Seen failing with the probe's own sleep deleted: pub.test at t=0 and 0.
    """
    cli.fake_time()
    cited = "https://doi.test/10.1/x"
    cli.seed(cited)
    cli.serve(
        {
            cited: (302, b"https://pub.test/x/a"),
            "https://pub.test/x": (200, b"listing"),
        }
    )

    assert cli("--sleep", "2") == 0

    assert [u for _, u in cli.site.requests] == [
        cited,
        "https://pub.test/x/a",
        "https://pub.test/x",
    ]
    assert min(_gaps_by_host(cli.site.requests)["pub.test"]) >= 2
    # Positive control: the probe was asked and answered, so the absence stands.
    assert cli.row(cited)["last_outcome"] == "gone"


def test_no_two_requests_to_one_host_are_closer_than_the_delay(cli) -> None:
    """The invariant the flag states, over generated batches.

    hypothesis is not a dev dependency of this project, so the generator is a
    seeded `random.Random`: each seed is a reproducible batch of rows drawn
    over three hosts, each row either live, dead under a visible parent (a
    probe), dead under a hidden one (a probe that sees nothing), or dead at a
    site root (no probe at all). Each batch runs on a fresh index; a failure
    names its seed.
    """
    for seed in range(60):
        _one_generated_batch(cli.fresh(), seed)


def _one_generated_batch(cli, seed: int) -> None:
    rng = random.Random(seed)
    delay = rng.choice([0.5, 1.0, 2.0, 3.0])
    cli.fake_time()
    pages: dict[str, tuple[int, bytes]] = {}
    urls: list[str] = []
    for i in range(rng.randint(1, 12)):
        host = rng.choice(["a.test", "b.test", "c.test"])
        kind = rng.choice(["live", "dead_visible", "dead_hidden", "dead_root"])
        if kind == "dead_root":
            url = f"https://{host}"
            if url in urls:
                continue
        else:
            url = f"https://{host}/d{i}/p{i}"
        urls.append(url)
        if kind == "live":
            pages[url] = (200, f"page {i}".encode())
        elif kind == "dead_visible":
            pages[f"https://{host}/d{i}"] = (200, b"listing")
    cli.seed(*urls)
    cli.serve(pages)

    assert cli("--sleep", str(delay)) == 0

    for host, gaps in _gaps_by_host(cli.site.requests).items():
        assert min(gaps) >= delay, f"seed {seed}: {host} at {cli.site.requests}"
    # Every row was attempted exactly once, and every live one stamped.
    asked = [u for _, u in cli.site.requests]
    assert all(asked.count(u) == 1 for u in urls)
    assert {s[2] for s in cli.zotero.stamps} == {u for u in urls if pages.get(u, (0,))[0] == 200}


# --- --only-host: a filter that names nothing ---------------------------------


@pytest.mark.parametrize("mode", [[], ["--dry-run"], ["--verify"]], ids=["run", "dry", "verify"])
def test_an_empty_host_filter_is_a_usage_error_not_a_traceback(cli, capsys, mode) -> None:
    """`--only-host "$HOST"` with HOST unset reached `_host_boundary`, which
    refuses it -- as a ValueError traceback out of `main()`, after both clients
    were built, exit 1. The engine is right to refuse; the CLI should say so the
    way it says every other bad argument.

    Seen failing on the unfixed CLI: ValueError("only_host must name a host").
    """
    for host in ["", "   ", ".", " .. "]:
        run = cli.fresh()
        url = "https://h.test/a"
        run.seed(url, hashed={url: ("D", 1, True)} if mode == ["--verify"] else None)
        run.serve({url: (200, b"x")})

        code = run(*mode, "--only-host", host, "--sleep", "0")

        assert run.site.requests == [], repr(host)
        assert code == 2, repr(host)
        assert "--only-host" in capsys.readouterr().err, repr(host)


def test_a_real_host_filter_still_narrows_the_run(cli) -> None:
    """Positive control: the check refuses only a filter that names nothing.
    Case and a leading dot are the engine's to normalise, and still are."""
    keep, drop = "https://en.wiki.test/a", "https://other.test/b"
    cli.seed(keep, drop)
    cli.serve({keep: (200, b"k"), drop: (200, b"d")})

    assert cli("--only-host", ".WIKI.test", "--sleep", "0") == 0

    assert [u for _, u in cli.site.requests] == [keep]


# --- the three paths, end to end ----------------------------------------------


def test_dry_run_counts_and_touches_nothing(cli, capsys) -> None:
    urls = ["https://h.test/a", "https://h.test/b"]
    cli.seed(*urls)
    cli.serve({u: (200, b"x") for u in urls})

    assert cli("--dry-run") == 0

    assert cli.site.requests == []
    assert cli.zotero.built == 0, "a dry run opened the library"
    assert all(cli.row(u)["content_hash"] == "" for u in urls)
    assert "2" in capsys.readouterr().out


def test_verify_never_opens_the_library_and_never_rewrites_a_hash(cli, capsys) -> None:
    """The module docstring's promise: a verify pass never rewrites a stored
    hash. Positive control alongside: the unchanged row is concluded."""
    same, moved = "https://h.test/same", "https://h.test/moved"
    cli.seed(
        same,
        moved,
        hashed={
            same: (hashlib.sha256(b"same").hexdigest(), 4, True),
            moved: (hashlib.sha256(b"before").hexdigest(), 6, True),
        },
    )
    cli.serve({same: (200, b"same"), moved: (200, b"after")})
    cli.fake_time()

    assert cli("--verify", "--sleep", "1") == 0

    assert cli.zotero.built == 0, "verify opened the library"
    assert cli.row(moved)["content_hash"] == hashlib.sha256(b"before").hexdigest()
    assert cli.row(same)["verify_outcome"] == "unchanged"
    assert cli.row(moved)["verify_outcome"] == "changed"
    assert "changed" in capsys.readouterr().out.lower()


def test_hashed_at_is_an_aware_utc_timestamp_per_page(cli) -> None:
    urls = ["https://h.test/a", "https://other.test/b"]
    cli.seed(*urls)
    cli.serve({u: (200, u.encode()) for u in urls})

    assert cli("--sleep", "0") == 0

    for u in urls:
        stamped = datetime.datetime.fromisoformat(cli.row(u)["hashed_at"])
        assert stamped.utcoffset() == datetime.timedelta(0)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"x",
        "café — \U0001f4da".encode(),
        bytes(range(256)) * 300,
    ],
    ids=["empty", "one-byte", "unicode", "multi-chunk"],
)
@pytest.mark.parametrize("cap_offset", [-1, 0, 1, None])
def test_a_stamped_hash_is_exactly_the_first_cap_bytes(cli, body, cap_offset) -> None:
    """The invariant `--max-bytes` documents, over a table of bodies and caps on
    either side of the body's length: the stamp is sha256 of exactly the first
    `cap` bytes, the row says it covers exactly that many, and it is marked
    truncated only when bytes were left unread."""
    url = "https://h.test/a"
    cli.seed(url)
    cli.serve({url: (200, body)})
    argv = ["--sleep", "0"]
    cap = None if cap_offset is None else max(1, len(body) + cap_offset)
    if cap is not None:
        argv += ["--max-bytes", str(cap)]

    assert cli(*argv) == 0

    kept = body if cap is None else body[:cap]
    assert cli.zotero.stamps == [("K0", hashlib.sha256(kept).hexdigest(), url)]
    row = cli.row(url)
    assert row["hash_bytes"] == len(kept)
    assert bool(row["hash_truncated"]) == (len(kept) < len(body))


def test_the_script_runs_as_a_program() -> None:
    """`python3 scripts/snapshot_pages.py` is how the README runs it; `--help`
    goes through the `__main__` guard without loading any configuration."""
    argv = sys.argv
    sys.argv = [str(CLI), "--help"]
    try:
        with pytest.raises(SystemExit) as stopped:
            runpy.run_path(str(CLI), run_name="__main__")
    finally:
        sys.argv = argv
    assert stopped.value.code == 0

"""Numerics audit: float precision, rounding, overflow, boundaries, accumulation.

Test-only. Every Zotero API and page fetch here goes through an
`httpx.MockTransport` or a stub object; nothing reaches the network and nothing
writes to a real library or to the developer's state directory.

Tests marked `xfail(strict=True)` reproduce a real defect in the current code.
Each names the exception or assertion it fails on (`raises=`), so a test that
starts failing for some OTHER reason is reported as a failure, not absorbed as
the expected one. Each also holds a positive control that runs FIRST, so the
valid path is proved to work in the same test that shows the broken one. When a
defect is fixed its test XPASSes, strict turns that red, and the marker is
removed in the fixing commit.

The other tests pin the exact arithmetic of code that is correct today, at the
boundaries where a plausible edit (a `>` for a `>=`, a dropped clamp, a
per-chunk rather than per-stream cut) would change a result silently.
"""

from __future__ import annotations

import hashlib
import json
import signal
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from conftest import KnownDefect, known_defect

from zotero_capture import capture, cli, health, health_cli, title_fetcher
from zotero_capture.doi_gate import _count
from zotero_capture.health import _hours, _parse_ts, evaluate
from zotero_capture.snapshot import (
    CHUNK_MAX,
    CHUNK_MIN,
    MAX_PENALTY_S,
    MIN_STABLE_COVERAGE,
    SKETCH_SIZE,
    PageRead,
    UnitRead,
    _ChunkDigester,
    _HostPacer,
    _paced_fetch,
    _retry_after,
    hash_page,
    sketch_of,
    stable_digest,
    stable_similarity,
)
from zotero_capture.sqlite_cache import init_db, lookup_url, reserve_url
from zotero_capture.staleness import CURRENT, MISMATCH, classify
from zotero_capture.zotero_client import ZoteroClient, ZoteroError

# --- helpers -----------------------------------------------------------------


def _hex(n: int) -> str:
    """A deterministic sha256 hexdigest, the only input `sketch_of` accepts."""
    return hashlib.sha256(str(n).encode()).hexdigest()


def _sketch(values) -> str:
    """A stored sketch spelled exactly as `sketch_of` spells one."""
    return ",".join(f"{v:016x}" for v in sorted(values))


def _bytes(n: int) -> bytes:
    """n pseudo-random but reproducible bytes, so chunk boundaries are content-driven."""
    out = bytearray()
    seed = b"numerics"
    while len(out) < n:
        seed = hashlib.sha256(seed).digest()
        out += seed
    return bytes(out[:n])


def _fake_pacer(sleep_s: float):
    """A pacer whose clock moves only when it sleeps, so every wait is exact."""
    slept: list[float] = []
    clock = [0.0]

    def sleeper(s: float) -> None:
        slept.append(s)
        clock[0] += s

    return _HostPacer(sleep_s, sleeper=sleeper, monotonic=lambda: clock[0]), slept


def _throttled(retry_after: str | None):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}

    def hasher(url: str, max_bytes: int):
        request = httpx.Request("GET", url)
        raise httpx.HTTPStatusError(
            "429", request=request, response=httpx.Response(429, headers=headers, request=request)
        )

    return hasher


def _ok(url: str, max_bytes: int) -> PageRead:
    return PageRead(digest="D", final_url=url, covers_bytes=1, complete=True)


def _page_client(body_chunks, content_type: str = "text/plain") -> httpx.Client:
    """A client whose every GET streams `body_chunks` (a list of bytes), offline."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": content_type}, content=iter(list(body_chunks))
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def _units(*sizes: int, salt: str = "") -> tuple[UnitRead, ...]:
    return tuple(UnitRead(_hex(f"{salt}{i}"), n) for i, n in enumerate(sizes))


def _read(units) -> PageRead:
    return PageRead(
        digest="x",
        final_url="https://a.test/",
        covers_bytes=sum(u.nbytes for u in units),
        complete=True,
        units=units,
    )


# --- stable_similarity: exact values on each of its three paths ---------------


def test_similarity_is_the_exact_jaccard_when_neither_sketch_was_truncated() -> None:
    a = _sketch({1, 2, 3, 4})
    b = _sketch({3, 4, 5})
    assert stable_similarity(a, b) == 2 / 5
    # Positive control: identical sets agree completely, disjoint ones not at all.
    assert stable_similarity(a, a) == 1.0
    assert stable_similarity(a, _sketch({9, 10})) == 0.0


def test_similarity_samples_both_full_sketches_at_the_same_points() -> None:
    """Bottom-k: over the 128 smallest values of the union, the fraction in both.

    A = 0..127 and B = 64..191. The window is 0..127, of which 64..127 are in
    both: exactly one half. Keeping the FIRST k of each, or the union's size as
    the denominator, would give a different number.
    """
    a = _sketch(range(0, SKETCH_SIZE))
    b = _sketch(range(SKETCH_SIZE // 2, SKETCH_SIZE // 2 + SKETCH_SIZE))
    assert stable_similarity(a, b) == 0.5
    assert stable_similarity(b, a) == 0.5
    assert stable_similarity(a, a) == 1.0


def test_similarity_window_shrinks_to_the_smaller_complete_sketch() -> None:
    """k = min(128, |A|, |B|): a full sketch against a 3-value one compares 3."""
    a = _sketch(range(0, SKETCH_SIZE))
    b = _sketch({0, 2, 10_000})
    # Window = the 3 smallest of the union = {0, 1, 2}; 0 and 2 are in both.
    assert stable_similarity(a, b) == 2 / 3


def test_similarity_of_unreadable_or_empty_sketches() -> None:
    good = _sketch({1})
    assert stable_similarity("", good) is None
    assert stable_similarity(good, "zz") is None
    assert stable_similarity(good, "0" * 15) is None  # one digit short of a value
    assert stable_similarity(good, good) == 1.0


# --- sketch_of: bottom-k of a SET --------------------------------------------


def test_sketch_keeps_exactly_the_128_smallest_values_independent_of_order() -> None:
    digests = [_hex(i) for i in range(300)]
    expected = sorted({int(d[:16], 16) for d in digests})[:SKETCH_SIZE]
    sketch = sketch_of(digests)
    assert sketch == ",".join(f"{v:016x}" for v in expected)
    assert len(sketch.split(",")) == SKETCH_SIZE
    # Order and multiplicity are not information.
    assert sketch_of(reversed(digests + digests)) == sketch
    # Positive control: dropping the smallest value changes the sketch.
    smallest = min(digests, key=lambda d: int(d[:16], 16))
    assert sketch_of(d for d in digests if d != smallest) != sketch


def test_sketch_pads_small_values_to_a_fixed_width() -> None:
    """Lexical order of the stored text must equal numeric order of the values."""
    tiny = "0" * 15 + "1" + "f" * 48
    assert sketch_of([tiny]) == "0000000000000001"
    with pytest.raises(ValueError, match="sha256 hex digests"):
        sketch_of(["not-a-digest"])


# --- the content-defined chunker ---------------------------------------------


@pytest.mark.parametrize("piece", [1, 7, 1000, 4096])
def test_chunking_does_not_depend_on_how_the_transport_split_the_body(piece: int) -> None:
    data = _bytes(50_000)
    whole = _ChunkDigester()
    whole.update(data)
    expected = whole.finish()

    split = _ChunkDigester()
    for i in range(0, len(data), piece):
        split.update(data[i : i + piece])
    assert split.finish() == expected

    # The units tile the body exactly: no byte lost or counted twice.
    assert expected is not None
    assert sum(u.nbytes for u in expected) == len(data)
    # Every unit but the last ends on a hash hit after the floor, or at the cap.
    for u in expected[:-1]:
        assert CHUNK_MIN < u.nbytes <= CHUNK_MAX, u.nbytes


def test_chunker_distinguishes_no_units_from_too_many() -> None:
    empty = _ChunkDigester()
    assert empty.finish() == ()
    over = _ChunkDigester(max_units=2)
    over.update(_bytes(10_000))
    assert over.finish() is None
    # Positive control: the same body under the default bound is recorded.
    ok = _ChunkDigester()
    ok.update(_bytes(10_000))
    assert ok.finish()


# --- stable_digest: the coverage floor ---------------------------------------


def test_coverage_exactly_at_the_floor_is_accepted_with_the_exact_span() -> None:
    left = _units(*([10] * 10))
    right = left[:9] + _units(10, salt="other")
    stable = stable_digest(_read(left), _read(right))
    assert MIN_STABLE_COVERAGE == 0.90
    assert stable is not None
    assert stable.covers_bytes == 90
    assert stable.digest == sketch_of(u.digest for u in left[:9])


def test_coverage_one_byte_under_the_floor_is_refused() -> None:
    left = _units(*([10] * 9), 11)  # 101 bytes, 90 of them agreed: 0.891
    right = left[:9] + _units(11, salt="other")
    assert stable_digest(_read(left), _read(right)) is None
    # Positive control: the same pair with the volatile unit agreeing is accepted whole.
    whole = stable_digest(_read(left), _read(left))
    assert whole is not None and whole.covers_bytes == 101


def test_coverage_of_an_empty_document_is_no_answer_not_a_division() -> None:
    assert stable_digest(_read(()), _read(())) is None


# --- hash_page: the byte cap -------------------------------------------------


@pytest.mark.parametrize("pieces", [1, 3, 64])
def test_a_body_of_exactly_the_cap_is_complete(pieces: int) -> None:
    body = _bytes(300)
    step = max(1, len(body) // pieces)
    chunks = [body[i : i + step] for i in range(0, len(body), step)]
    read = hash_page("https://a.test/x", client=_page_client(chunks), max_bytes=300)
    assert read.complete is True
    assert read.covers_bytes == 300
    assert read.digest == hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize("pieces", [1, 3, 64])
def test_one_byte_over_the_cap_is_cut_at_the_cap_whatever_the_chunking(pieces: int) -> None:
    body = _bytes(301)
    step = max(1, len(body) // pieces)
    chunks = [body[i : i + step] for i in range(0, len(body), step)]
    read = hash_page("https://a.test/x", client=_page_client(chunks), max_bytes=300)
    assert read.complete is False
    assert read.covers_bytes == 300
    assert read.digest == hashlib.sha256(body[:300]).hexdigest()
    units = read.units
    assert units is not None and sum(u.nbytes for u in units) == 300


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="hash_page uses a negative max_bytes as a negative slice index: covers_bytes<0",
)
def test_a_negative_cap_is_refused_rather_than_used_as_a_slice_from_the_end() -> None:
    """snapshot.py:594-601. `--max-bytes -5` reaches here unvalidated from
    scripts/snapshot_pages.py. `chunk[: max_bytes - read]` is `chunk[:-5]`, so the
    digest covers the body minus its last five bytes while `covers_bytes` is
    recorded as -5 and `complete` as False: a span no byte count can have."""
    body = b"A" * 100
    # Positive control: a zero cap is a legal, empty prefix.
    zero = hash_page("https://a.test/x", client=_page_client([body]), max_bytes=0)
    assert (zero.covers_bytes, zero.complete) == (0, False)
    assert zero.digest == hashlib.sha256(b"").hexdigest()

    try:
        read = hash_page("https://a.test/x", client=_page_client([body]), max_bytes=-5)
    except ValueError:
        return  # refusing the cap is a correct answer
    with known_defect():
        assert 0 <= read.covers_bytes <= len(body), read.covers_bytes
    assert read.digest == hashlib.sha256(body[: read.covers_bytes]).hexdigest()


# --- title_fetcher: the completeness check and the cap measure different spans


def _title_client(body: bytes) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, content=body)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _body_with_title_at(offset: int) -> bytes:
    head = b"<html><head><!--"
    pad = b"x" * (offset - len(head) - 3)
    return head + pad + b"-->" + b"<title>Real Title Here</title></head><body>"


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="title_fetcher stores a title cut at MAX_BYTES when </title> lies past the cap",
)
def test_a_title_straddling_the_byte_cap_is_not_stored_as_a_fragment() -> None:
    """title_fetcher.py:403 vs :425. Whether the title is WHOLE is decided by
    searching the entire buffer, but the body parsed is `buffer[:MAX_BYTES]`.
    When the chunk that crosses the cap holds `</title>`, the flag says complete
    and the parse sees an unclosed <title> -- exactly the "Real Tit" fragment the
    closing-tag rule was written to stop, and it clears title:unresolved."""
    url = "https://example.test/a"
    cap = title_fetcher.MAX_BYTES
    # Positive control: the same title well inside the cap is read whole.
    inside = _body_with_title_at(1000) + b"word " * 20_000
    assert title_fetcher.fetch_title(url, client=_title_client(inside)) == "Real Title Here"
    # Positive control: a title wholly past the cap is not taken at all.
    beyond = _body_with_title_at(cap + 10) + b"word " * 20_000
    assert title_fetcher.fetch_title(url, client=_title_client(beyond)) == url

    straddling = _body_with_title_at(cap - 15) + b"word " * 20_000
    got = title_fetcher.fetch_title(url, client=_title_client(straddling))
    with known_defect():
        assert got in ("Real Title Here", url), got


# --- the host pacer ----------------------------------------------------------


def test_backoff_doubles_from_the_base_and_is_capped() -> None:
    p, _ = _fake_pacer(2.0)
    seen = []
    for _ in range(8):
        p.penalise("https://a.test/x")
        seen.append(p.interval_for("https://a.test/y") - 2.0)
    assert seen == [2.0, 4.0, 8.0, 16.0, 32.0, 64.0, MAX_PENALTY_S, MAX_PENALTY_S]
    # Halving gives it back; below half a second the penalty is cleared, not kept.
    for _ in range(7):
        p.relax("https://a.test/x")
    assert p.interval_for("https://a.test/x") == 2.0 + MAX_PENALTY_S / 2**7
    p.relax("https://a.test/x")
    assert p.interval_for("https://a.test/x") == 2.0


def test_retry_after_is_parsed_as_non_negative_finite_seconds_and_capped() -> None:
    def header(value: str) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": value})

    assert _retry_after(header(" 7 ")) == 7.0
    assert _retry_after(header("0")) == 0.0
    assert _retry_after(header("-1")) is None
    assert _retry_after(header("nan")) is None
    assert _retry_after(header("Wed, 21 Oct 2015 07:28:00 GMT")) is None
    assert _retry_after(httpx.Response(429)) is None
    # Infinity parses, and the pacer's cap is what keeps it finite.
    p, _ = _fake_pacer(2.0)
    p.penalise("https://a.test/", _retry_after(header("inf")))
    assert p.interval_for("https://a.test/") == 2.0 + MAX_PENALTY_S


def test_the_wait_is_the_interval_minus_time_already_spent() -> None:
    slept: list[float] = []
    clock = [100.0]

    def sleeper(s: float) -> None:
        slept.append(s)
        clock[0] += s

    p = _HostPacer(2.0, sleeper=sleeper, monotonic=lambda: clock[0])
    p.wait("https://a.test/1")
    clock[0] += 0.5
    p.wait("https://a.test/2")
    clock[0] += 5.0
    p.wait("https://a.test/3")
    assert slept == [1.5]


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="with --sleep 0 the request right after a 429 ignores Retry-After entirely",
)
def test_retry_after_is_honoured_on_the_next_request_even_with_no_base_interval() -> None:
    """snapshot.py:951-952. `wait` returns before stamping when the interval is
    0, which it is for every host before its first 429 when `sleep_s` is 0 (the
    library default, and `--sleep 0`). The 429 then sets a penalty, but the next
    `wait` finds no previous stamp and sends at once: a host that said
    `Retry-After: 30` is hit again 0 s later. Only the request after THAT waits."""
    # Positive control: with a base interval the stated 30 s is waited (30 + 2).
    p, slept = _fake_pacer(2.0)
    with pytest.raises(httpx.HTTPStatusError):
        _paced_fetch(p, _throttled("30"), "https://a.test/1", 0)
    _paced_fetch(p, _ok, "https://a.test/2", 0)
    assert slept == [32.0]

    p, slept = _fake_pacer(0.0)
    with pytest.raises(httpx.HTTPStatusError):
        _paced_fetch(p, _throttled("30"), "https://a.test/1", 0)
    _paced_fetch(p, _ok, "https://a.test/2", 0)
    with known_defect():
        assert slept == [30.0], f"the host asked for 30 s and got {slept}"


# --- Zotero pagination and retry arithmetic (mock transport) ------------------


def _zotero(handler) -> ZoteroClient:
    return ZoteroClient(
        api_key="k",
        library_id="1",
        library_type="user",
        web_sources_collection_key="C",
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.parametrize(("total", "starts"), [(200, [0, 100, 200]), (150, [0, 100]), (0, [0])])
def test_pagination_offsets_advance_by_exactly_one_page(total: int, starts: list[int]) -> None:
    asked: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["start"])
        limit = int(request.url.params["limit"])
        asked.append(start)
        page = [{"key": f"K{i}"} for i in range(start, min(start + limit, total))]
        return httpx.Response(200, json=page)

    with _zotero(handler) as z:
        got = [item["key"] for item in z.iter_collection_items(retry_sleep_s=0)]
    assert asked == starts
    assert got == [f"K{i}" for i in range(total)]


def test_a_timed_out_page_backs_off_linearly_then_raises(monkeypatch) -> None:
    import zotero_capture.zotero_client as zc

    slept: list[float] = []
    monkeypatch.setattr(zc.time, "sleep", slept.append)
    failures = [2]

    def flaky(request: httpx.Request) -> httpx.Response:
        if failures[0]:
            failures[0] -= 1
            raise httpx.ConnectTimeout("t", request=request)
        # One short page, then nothing: finite even if the stop rule regresses.
        page = [{"key": "A"}] if request.url.params["start"] == "0" else []
        return httpx.Response(200, json=page)

    with _zotero(flaky) as z:
        assert [i["key"] for i in z.iter_collection_items(retry_sleep_s=1.5)] == ["A"]
    assert slept == [1.5, 3.0]

    slept.clear()

    def dead(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("t", request=request)

    with _zotero(dead) as z, pytest.raises(ZoteroError, match="after 3 attempts"):
        list(z.iter_collection_items(retry_sleep_s=1.5))
    assert slept == [1.5, 3.0]  # no sleep after the last attempt


# --- health: timestamps, windows, and how a window is described ---------------

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


def _refusal(ts: datetime) -> str:
    return json.dumps({"ts": ts.isoformat(), "event": "configuration-error"})


def test_both_offset_spellings_name_the_same_instant() -> None:
    a = _parse_ts("2026-12-15T08:00:00-0400")
    b = _parse_ts("2026-12-15T08:00:00-04:00")
    assert a == b == NOW
    assert _parse_ts("2026-12-15T08:00:00") is None  # naive: no instant at all
    assert _parse_ts(1734264000) is None


def test_the_window_includes_its_cutoff_and_excludes_anything_older() -> None:
    window = timedelta(hours=24)
    at_cutoff = evaluate([_refusal(NOW - window)], pinned_root=None, now=NOW, window=window)
    assert at_cutoff and at_cutoff[0].startswith("1 refusal(s) recorded in the last 24 hours")
    older = NOW - window - timedelta(microseconds=1)
    assert evaluate([_refusal(older)], pinned_root=None, now=NOW, window=window) == []


def test_capture_errors_use_the_same_inclusive_cutoff() -> None:
    window = timedelta(hours=24)

    def failed_capture(ts: datetime) -> str:
        error = {"code": "zotero_error", "message": "503", "url": "https://a.test/"}
        return json.dumps({"ts": ts.isoformat(), "urls_seen": 1, "errors": [error]})

    at_cutoff = evaluate([failed_capture(NOW - window)], pinned_root=None, now=NOW, window=window)
    assert at_cutoff == [
        "1 capture error(s) in the last 24 hours: zotero_error (503) for https://a.test/"
    ]
    older = NOW - window - timedelta(microseconds=1)
    assert evaluate([failed_capture(older)], pinned_root=None, now=NOW, window=window) == []


def test_the_future_horizon_is_exactly_one_hour() -> None:
    window = timedelta(hours=24)
    on_edge = evaluate(
        [_refusal(NOW + health.MAX_FUTURE_SKEW)], pinned_root=None, now=NOW, window=window
    )
    assert len(on_edge) == 1 and "1 refusal(s)" in on_edge[0]
    past_edge = NOW + health.MAX_FUTURE_SKEW + timedelta(microseconds=1)
    beyond = evaluate([_refusal(past_edge)], pinned_root=None, now=NOW, window=window)
    assert len(beyond) == 1 and beyond[0].startswith("1 record(s) are dated in the future")


@pytest.mark.parametrize(
    "window",
    [
        pytest.param(
            timedelta(minutes=30),
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="health._hours floors a 30-minute window to '0 hours'",
            ),
        ),
        pytest.param(
            timedelta(hours=1.5),
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="health._hours floors a 90-minute window to 'hour'",
            ),
        ),
    ],
)
def test_a_fractional_window_is_not_described_as_a_shorter_one(window: timedelta) -> None:
    """health.py:381. ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS is parsed as a float, so
    fractional windows are supported input, but `int(seconds // 3600)` floors the
    description: a refusal 20 minutes old is reported "in the last 0 hours", and
    one 80 minutes old "in the last hour"."""
    # Positive control: whole-hour windows are described exactly.
    assert _hours(timedelta(hours=24)) == "24 hours"
    assert _hours(timedelta(hours=1)) == "hour"

    recent = NOW - window * 0.9
    warnings = evaluate([_refusal(recent)], pinned_root=None, now=NOW, window=window)
    assert len(warnings) == 1 and warnings[0].startswith("1 refusal(s) recorded in the last ")
    floor_text = "0 hours" if window < timedelta(hours=1) else "hour"
    with known_defect():
        assert _hours(window) != floor_text, _hours(window)


@pytest.fixture
def health_state(tmp_path, monkeypatch):
    """An isolated state dir with one recent refusal, and no registry lookup."""
    monkeypatch.setenv("ZOTERO_CAPTURE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(health_cli, "_installed", lambda: (None, None))
    recent = datetime.now().astimezone() - timedelta(minutes=10)
    (tmp_path / "capture.log").write_text(_refusal(recent) + "\n")
    return tmp_path


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        pytest.param(
            "nan",
            ValueError,
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="health_cli._window passes NaN to timedelta and crashes the health check",
            ),
        ),
        pytest.param(
            "inf",
            OverflowError,
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="health_cli._window passes inf to timedelta and crashes the health check",
            ),
        ),
        pytest.param(
            "1e10",
            OverflowError,
            marks=pytest.mark.xfail(
                strict=True,
                raises=KnownDefect,
                reason="a window past year 1 overflows `now - window` in health.evaluate",
            ),
        ),
    ],
)
def test_an_out_of_range_health_window_does_not_crash_the_check(
    raw: str, error: type[Exception], health_state, monkeypatch, capsys
) -> None:
    """health_cli.py:66-69 and health.py:274. `_window` guards only `float()`;
    the values it then hands on can still raise. NaN survives `max(nan, 0.0)`
    and `timedelta(hours=nan)` raises ValueError; inf raises OverflowError; and
    1e10 hours is a valid timedelta whose subtraction from now leaves year 1,
    so `evaluate` raises. The SessionStart hook then prints a traceback and
    exits 3 instead of reporting the refusal in the log."""
    # Positive control: an ordinary value reports the refusal and exits 0.
    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", "24")
    assert health_cli.main([]) == 0
    assert "1 refusal(s) recorded in the last 24 hours" in capsys.readouterr().out

    monkeypatch.setenv("ZOTERO_CAPTURE_HEALTH_WINDOW_HOURS", raw)
    with known_defect(error):
        assert health_cli.main([]) == 0
    assert "1 refusal(s) recorded" in capsys.readouterr().out


# --- the detached worker's deadline ------------------------------------------


def _arm(seconds: int) -> None:
    """Hand the value to the real `signal.alarm`, then put the old alarm back."""
    previous = signal.alarm(0)
    try:
        signal.alarm(seconds)
    finally:
        signal.alarm(previous)


def _deadline_bug(raw: str, error: type[Exception], why: str, ident: str):
    return pytest.param(
        raw,
        error,
        id=ident,
        marks=pytest.mark.xfail(strict=True, raises=KnownDefect, reason=why),
    )


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        _deadline_bug(
            "²",
            ValueError,
            "cli._worker_deadline: '²'.isdigit() is True but int('²') raises",
            "superscript-two",
        ),
        _deadline_bug(
            "9" * 5000,
            ValueError,
            "cli._worker_deadline: int() refuses a 5000-digit override",
            "5000-digits",
        ),
        _deadline_bug(
            str(2**31),
            OverflowError,
            "cli._worker_deadline accepts 2**31, which signal.alarm refuses",
            "2pow31",
        ),
    ],
)
def test_a_deadline_override_always_arms_a_real_alarm(
    raw: str, error: type[Exception], monkeypatch
) -> None:
    """cli.py:67 and :114. `raw.isdigit()` is True for '²' (int() refuses it),
    for 5000 nines (past CPython's 4300-digit int() limit), and for 2**31,
    which int() takes but `signal.alarm` refuses as too large for a C int. Each
    raises in the DETACHED worker after the hook has already exited 0, so the
    capture is lost with only a traceback in capture.log."""
    for good, expected in (("4", 4), ("", 120), ("0", 120), ("-3", 120), ("abc", 120)):
        monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", good)
        assert cli._worker_deadline() == expected
        _arm(cli._worker_deadline())

    monkeypatch.setenv("ZOTERO_CAPTURE_WORKER_DEADLINE_S", raw)
    with known_defect(error):
        deadline = cli._worker_deadline()
        _arm(deadline)
    assert deadline > 0


# --- stale-claim age ---------------------------------------------------------


class _Exists:
    def __init__(self, answer: bool) -> None:
        self.answer = answer
        self.asked: list[str] = []

    def item_exists(self, key: str) -> bool:
        self.asked.append(key)
        return self.answer


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefect,
    reason="a claim stamped in the future has negative age and is held live until then",
)
def test_a_claim_dated_a_year_ahead_is_not_held_as_live_for_a_year(tmp_path) -> None:
    """capture.py:158-161. `age = now - claimed_at` is negative for a claim
    stamped by a clock that was ahead, and `age < STALE_CLAIM_S` holds it as
    another session's in-flight POST until the wall clock catches up -- for a
    year here, during which every sighting of the URL is deferred. health.py
    already treats records more than MAX_FUTURE_SKEW ahead as a clock fault."""
    db = tmp_path / "idx.db"
    init_db(db)
    real_now = datetime.now(timezone.utc)
    url = "https://a.test/page"

    # Positive control: a claim just past STALE_CLAIM_S is questioned and released.
    old = real_now - timedelta(seconds=capture.STALE_CLAIM_S + 1)
    assert reserve_url(db, url, date.today(), pending_key="ABCD2345", now=old)
    stub = _Exists(False)
    assert (
        capture._resolve_claim(lookup_url(db, url), url=url, db_path=db, zotero=stub, now=real_now)
        is None
    )
    assert stub.asked == ["ABCD2345"] and lookup_url(db, url) is None
    # ...and one younger than it is left strictly alone.
    young = real_now - timedelta(seconds=capture.STALE_CLAIM_S - 1)
    assert reserve_url(db, url, date.today(), pending_key="ABCD2346", now=young)
    stub = _Exists(False)
    row = lookup_url(db, url)
    assert capture._resolve_claim(row, url=url, db_path=db, zotero=stub, now=real_now) == row
    assert stub.asked == []

    future_url = "https://a.test/future"
    ahead = real_now + timedelta(days=365)
    assert reserve_url(db, future_url, date.today(), pending_key="ABCD2347", now=ahead)
    stub = _Exists(False)
    capture._resolve_claim(
        lookup_url(db, future_url), url=future_url, db_path=db, zotero=stub, now=real_now
    )
    with known_defect():
        assert stub.asked == ["ABCD2347"], "a claim a year in the future was trusted as in flight"


# --- small exact conversions --------------------------------------------------


def test_a_count_is_a_non_negative_int_and_nothing_else() -> None:
    assert _count(7) == 7
    assert _count(0) == 0
    assert _count(-3) == 0
    assert _count(True) == 0  # a bool is an int to Python, not a count
    assert _count(7.0) == 0
    assert _count("7") == 0


def test_version_segments_compare_by_value_at_any_length() -> None:
    long_zero = "0" * 4999 + "2"
    assert classify(f"1.{long_zero}.0", "1.2.0") == CURRENT
    assert classify("1.02.0", "1.2.0") == CURRENT
    assert classify("1.2.0", "1.20.0") == MISMATCH
    assert classify(f"1.{'9' * 5000}", f"1.{'9' * 4999}") == MISMATCH

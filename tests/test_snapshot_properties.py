"""Invariants of `snapshot.py`, driven over tables of edge inputs.

`hypothesis` is not a dev dependency of this repository, so the generators here
are seeded `random.Random` tables: every case is reproducible from its seed and
its id, and a failure names the input that broke the property.

What each block holds, independent of any one example:

  * content-defined chunking does not depend on how the transport split the
    body, partitions it exactly, and respects CHUNK_MIN / CHUNK_MAX;
  * `hash_page` covers exactly `min(len(body), cap)` bytes, says whether that was
    all of them, and its units describe the same span as its digest;
  * a sketch is a function of the SET of digests (order and multiplicity free),
    bounded, and readable back; similarity is symmetric and in [0, 1];
  * `stable_digest` agrees with itself, and its coverage floor sits where
    MIN_STABLE_COVERAGE says;
  * the pacer never waits longer than its interval and never holds a penalty
    above MAX_PENALTY_S;
  * the remaining `verify` arms -- a corroborating read that fails, and a stored
    stable sketch that cannot be read -- conclude what their comments promise.

No network: every fetch is an `httpx.MockTransport`.
"""

from __future__ import annotations

import hashlib
import random
from datetime import date
from pathlib import Path

import httpx
import pytest

from zotero_capture.snapshot import (
    BLOCKED,
    CHUNK_MAX,
    CHUNK_MIN,
    GONE,
    MALFORMED,
    MAX_PENALTY_S,
    MIN_STABLE_COVERAGE,
    NO_CONTENT,
    RATE_LIMITED,
    SERVER_ERROR,
    SKETCH_SIZE,
    STABLE_ALGO,
    TIMEOUT,
    UNREACHABLE,
    UNSTABLE,
    NoRepresentation,
    NotTheResource,
    PageRead,
    SnapshotResult,
    UnitRead,
    VerifyResult,
    _ChunkDigester,
    _HostPacer,
    _retry_after,
    _sketch_values,
    absence_is_corroborated,
    classify_failure,
    format_snapshot_report,
    format_verify_report,
    hash_page,
    page_is_visible,
    parent_url,
    responding_url,
    sketch_of,
    stable_digest,
    stable_similarity,
    verify,
)
from zotero_capture.sqlite_cache import (
    init_db,
    insert_url,
    row_for_url,
    set_content_hash,
    set_stable_digest,
)

URL = "https://fixturehost.org/a"


def _bodies() -> list[tuple[str, bytes]]:
    """Edge bodies: empty, either side of CHUNK_MIN and CHUNK_MAX, random,
    repetitive text, and a run of one byte that never hits the mask."""
    rng = random.Random(20261215)
    out = [
        ("empty", b""),
        ("one", b"x"),
        ("min-1", bytes(rng.randrange(256) for _ in range(CHUNK_MIN - 1))),
        ("min", bytes(rng.randrange(256) for _ in range(CHUNK_MIN))),
        ("min+1", bytes(rng.randrange(256) for _ in range(CHUNK_MIN + 1))),
        ("max-1", bytes(rng.randrange(256) for _ in range(CHUNK_MAX - 1))),
        ("max", bytes(rng.randrange(256) for _ in range(CHUNK_MAX))),
        ("max+1", bytes(rng.randrange(256) for _ in range(CHUNK_MAX + 1))),
        ("zeros", b"\0" * (3 * CHUNK_MAX + 7)),
        ("text", ("Ünïcode line ✓ %d\n" * 400 % tuple(range(400))).encode()),
    ]
    for n in (5_000, 40_000):
        out.append((f"random-{n}", rng.randbytes(n)))
    return out


BODIES = _bodies()


def _whole(body: bytes, max_units: int = 10**9) -> tuple[UnitRead, ...] | None:
    d = _ChunkDigester(max_units)
    d.update(body)
    return d.finish()


def _splits(body: bytes, seed: int) -> list[bytes]:
    rng = random.Random(seed)
    pieces, i = [], 0
    while i < len(body):
        step = rng.choice((1, 2, 7, 15, 16, 17, 63, 64, 1023, 1024, 1025, 4096))
        pieces.append(body[i : i + step])
        i += step
    # Empty transport chunks are legal and must not move a boundary.
    pieces.insert(rng.randrange(len(pieces) + 1), b"")
    return pieces


# --- content-defined chunking -----------------------------------------------


@pytest.mark.parametrize("name,body", BODIES, ids=[n for n, _ in BODIES])
@pytest.mark.parametrize("seed", range(4))
def test_chunking_is_independent_of_transport_and_partitions_the_body(
    name: str, body: bytes, seed: int
) -> None:
    whole = _whole(body)
    d = _ChunkDigester()
    for piece in _splits(body, seed):
        d.update(piece)
    assert d.finish() == whole

    assert whole is not None
    assert sum(u.nbytes for u in whole) == len(body)
    offset = 0
    for i, unit in enumerate(whole):
        assert unit.nbytes <= CHUNK_MAX
        if i < len(whole) - 1:
            # A unit may only END after the rolling hash has been fed, which
            # starts at CHUNK_MIN; only the tail of the document is exempt.
            assert unit.nbytes > CHUNK_MIN
        assert unit.digest == hashlib.sha256(body[offset : offset + unit.nbytes]).hexdigest()
        offset += unit.nbytes


def test_the_unit_cap_is_exact_and_overflow_ignores_later_bytes() -> None:
    body = dict(BODIES)["random-40000"]
    n = len(_whole(body))
    assert n > 2

    assert len(_whole(body, max_units=n)) == n
    assert _whole(body, max_units=n - 1) is None

    d = _ChunkDigester(1)
    d.update(body)
    d.update(b"more bytes after the overflow are ignored, not buffered")
    assert d.finish() is None
    # Positive control: an empty document has zero units, not "not recorded".
    assert _whole(b"") == ()


# --- hash_page ---------------------------------------------------------------


def _streaming_client(body: bytes, piece: int) -> httpx.Client:
    def handler(req: httpx.Request) -> httpx.Response:
        chunks = [body[i : i + piece] for i in range(0, len(body), piece)] or [b""]
        return httpx.Response(200, content=iter(chunks))

    return httpx.Client(transport=httpx.MockTransport(handler))


CAP_CASES = [
    (0, 0),
    (0, 10),
    (10, 0),
    (10, 9),
    (10, 10),
    (10, 11),
    (5_000, 4_999),
    (5_000, 5_000),
    (5_000, 5_001),
    (70_000, 69_999),  # past HEAD_SNIFF_BYTES, so the head fills and stops
    (70_000, 1_000_000),
]


@pytest.mark.parametrize(
    "size,cap,piece",
    # Byte-at-a-time only where it is cheap: over 70 KB it adds seconds and no
    # boundary the other piece sizes do not already cross.
    [(s, c, p) for s, c in CAP_CASES for p in (1, 7, 1024, 10_000) if p > 1 or s <= 5_000],
)
def test_a_hash_covers_exactly_what_it_says(size: int, cap: int, piece: int) -> None:
    body = random.Random(size * 31 + cap).randbytes(size)
    with _streaming_client(body, piece) as http:
        read = hash_page(URL, client=http, max_bytes=cap)

    covered = body[:cap]
    assert read.covers_bytes == len(covered)
    assert read.complete is (size <= cap)
    assert read.digest == hashlib.sha256(covered).hexdigest()
    assert read.final_url == URL
    # The units are cut from the SAME bytes the digest is, so they agree with
    # a one-shot chunking of exactly that span, whatever the transport did.
    assert read.units == _whole(covered)


@pytest.mark.parametrize("status", [202, 204, 205])
def test_a_success_with_no_representation_is_not_hashed(status: int) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status))) as http:
        with pytest.raises(NoRepresentation) as caught:
            hash_page(URL, client=http)
    assert caught.value.status == status
    assert classify_failure(caught.value) == NO_CONTENT
    # Positive control: 200 with the same empty body IS a document.
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as http:
        assert hash_page(URL, client=http).digest == hashlib.sha256(b"").hexdigest()


# --- sketches ----------------------------------------------------------------


def _digests(n: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    return [hashlib.sha256(rng.randbytes(8)).hexdigest() for _ in range(n)]


@pytest.mark.parametrize("n", [0, 1, SKETCH_SIZE - 1, SKETCH_SIZE, SKETCH_SIZE + 1, 1_000])
@pytest.mark.parametrize("seed", range(3))
def test_a_sketch_is_a_bounded_function_of_the_set(n: int, seed: int) -> None:
    digests = _digests(n, seed)
    sketch = sketch_of(digests)

    shuffled = digests * 2
    random.Random(seed).shuffle(shuffled)
    assert sketch_of(shuffled) == sketch, "order and multiplicity must not matter"

    if n == 0:
        assert sketch == ""
        assert _sketch_values(sketch) is None
        return
    values = _sketch_values(sketch)
    expected = sorted({int(d[:16], 16) for d in digests})[:SKETCH_SIZE]
    assert values == set(expected)
    assert sketch.split(",") == [f"{v:016x}" for v in expected]


@pytest.mark.parametrize(
    "bad",
    ["", "short", "A" * 64, "g" * 64, "0" * 63, "0" * 65],
    ids=["empty", "short", "upper", "non-hex", "63", "65"],
)
def test_a_sketch_refuses_what_is_not_a_sha256_hexdigest(bad: str) -> None:
    with pytest.raises(ValueError, match="sha256 hex"):
        sketch_of(["0" * 64, bad])
    assert sketch_of(["0" * 64]) == "0" * 16


SIM_CASES = [
    # (|A only|, |both|, |B only|)
    (0, 1, 0),
    (1, 0, 1),
    (5, 5, 5),
    (0, 50, 10),
    (200, 0, 200),
    (0, 500, 0),
    (100, 400, 100),
    (10, 20, 300),
]


@pytest.mark.parametrize("a_only,both,b_only", SIM_CASES)
def test_similarity_is_symmetric_bounded_and_exact_when_untruncated(
    a_only: int, both: int, b_only: int
) -> None:
    pool = _digests(a_only + both + b_only, a_only * 7 + both * 3 + b_only)
    shared = pool[:both]
    a = shared + pool[both : both + a_only]
    b = shared + pool[both + a_only :]
    sa, sb = sketch_of(a), sketch_of(b)

    s = stable_similarity(sa, sb)
    assert s is not None
    assert s == stable_similarity(sb, sa)
    assert 0.0 <= s <= 1.0
    assert stable_similarity(sa, sa) == 1.0
    if len(set(a)) < SKETCH_SIZE and len(set(b)) < SKETCH_SIZE:
        assert s == len(set(a) & set(b)) / len(set(a) | set(b))
    if both == 0:
        assert s == 0.0
    if a_only == b_only == 0:
        assert s == 1.0


# --- stable_digest -----------------------------------------------------------


def _units(sizes: list[int], tag: str) -> tuple[UnitRead, ...]:
    return tuple(
        UnitRead(hashlib.sha256(f"{tag}{i}".encode()).hexdigest(), n) for i, n in enumerate(sizes)
    )


def _read(units) -> PageRead:
    return PageRead(digest="d", final_url=URL, covers_bytes=0, complete=True, units=units)


@pytest.mark.parametrize("differing", range(0, 4))
def test_the_coverage_floor_sits_where_it_says(differing: int) -> None:
    left = _units([10] * 10, "same")
    right = left[: 10 - differing] + _units([10] * differing, "other")

    stable = stable_digest(_read(left), _read(right))

    kept = (10 - differing) * 10
    if kept / 100 >= MIN_STABLE_COVERAGE:
        assert stable is not None
        assert stable.covers_bytes == kept
        assert stable.digest == sketch_of(u.digest for u in left[: 10 - differing])
    else:
        assert stable is None


def test_stable_digest_declines_without_units_or_bytes() -> None:
    some = _units([10, 10], "x")
    assert stable_digest(_read(None), _read(some)) is None
    assert stable_digest(_read(some), _read(None)) is None
    assert stable_digest(_read(()), _read(())) is None
    assert stable_digest(_read(some), _read(some)).covers_bytes == 20


# --- failure vocabulary ------------------------------------------------------


def _status_error(code: int, url: str = URL) -> httpx.HTTPStatusError:
    req = httpx.Request("GET", url)
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req))


@pytest.mark.parametrize(
    "exc,outcome",
    [
        (_status_error(404), GONE),
        (_status_error(410), GONE),
        (_status_error(401), BLOCKED),
        (_status_error(403), BLOCKED),
        (_status_error(429), RATE_LIMITED),
        (_status_error(500), SERVER_ERROR),
        (_status_error(599), SERVER_ERROR),
        (_status_error(400), UNREACHABLE),
        (_status_error(302), UNREACHABLE),
        (_status_error(600), UNREACHABLE),
        (httpx.ReadTimeout("t"), TIMEOUT),
        (httpx.ConnectError("c"), UNREACHABLE),
        (httpx.InvalidURL("bad"), MALFORMED),
        (NotTheResource(declared="https://wall.example/", requested=URL), BLOCKED),
        (NoRepresentation(status=204, final_url=URL), NO_CONTENT),
        (ValueError("not ours to name"), UNREACHABLE),
    ],
)
def test_every_failure_gets_exactly_one_word(exc: BaseException, outcome: str) -> None:
    assert classify_failure(exc) == outcome


class _Raises:
    def __get__(self, obj, owner):
        raise RuntimeError("unset httpx property")


class _Carrier:
    def __init__(self, url):
        self.url = url


def test_responding_url_prefers_what_answered_and_never_invents_one() -> None:
    redirected = _status_error(403, "https://publisher.example/paper")
    assert responding_url(redirected, URL) == "https://publisher.example/paper"
    wall = NotTheResource(declared="https://wall.example/", requested=URL)
    assert responding_url(wall, URL) == "https://wall.example/"

    class NoAddress(Exception):
        response = _Raises()
        request = _Raises()

    assert responding_url(NoAddress(), URL) == URL

    class EmptyResponseUrl(Exception):
        response = _Carrier("")
        request = _Carrier("https://asked.example/")

    assert responding_url(EmptyResponseUrl(), URL) == "https://asked.example/"
    assert responding_url(httpx.ConnectError("dns"), URL) == URL


@pytest.mark.parametrize(
    "url,parent",
    [
        ("https://h.org", None),
        ("https://h.org/", None),
        ("https://h.org/a", None),
        ("https://h.org/a/", None),
        ("https://h.org/a/b", "https://h.org/a"),
        ("https://h.org/a/b/", "https://h.org/a"),
        ("https://h.org/a/b?q=1#f", "https://h.org/a"),
        ("https://h.org/ü/ß", "https://h.org/ü"),
    ],
)
def test_parent_url_and_corroboration(url: str, parent: str | None) -> None:
    assert parent_url(url) == parent
    asked: list[str] = []

    def visible(u: str) -> bool:
        asked.append(u)
        return False

    corroborated = absence_is_corroborated(url, visible=visible)
    if parent is None:
        # A site root is decided without a probe, and keeps `gone`.
        assert corroborated is True and asked == []
    else:
        assert corroborated is False and asked == [parent]


@pytest.mark.parametrize(
    "answer,visible",
    [(200, True), (403, True), (500, True), (404, False), (410, False), ("boom", False)],
)
def test_page_is_visible(answer, visible: bool) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if answer == "boom":
            raise httpx.ConnectError("refused")
        return httpx.Response(answer)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        assert page_is_visible(URL, client=http) is visible


# --- pacing ------------------------------------------------------------------


@pytest.mark.parametrize(
    "header,seconds",
    [
        (None, None),
        ("5", 5.0),
        (" 7 ", 7.0),
        ("0", 0.0),
        ("-1", None),
        ("nan", None),
        ("soon", None),
        ("Wed, 21 Oct 2015 07:28:00 GMT", None),
    ],
)
def test_retry_after_reads_only_non_negative_seconds(header, seconds) -> None:
    headers = {} if header is None else {"Retry-After": header}
    assert _retry_after(httpx.Response(429, headers=headers)) == seconds


@pytest.mark.parametrize("sleep_s", [0.0, 0.5, 2.0])
@pytest.mark.parametrize("seed", range(5))
def test_the_penalty_is_bounded_and_decays(sleep_s: float, seed: int) -> None:
    rng = random.Random(seed)
    pacer = _HostPacer(sleep_s, sleeper=lambda s: None, monotonic=lambda: 0.0)
    for _ in range(200):
        op = rng.random()
        if op < 0.4:
            pacer.penalise(URL)
        elif op < 0.6:
            pacer.penalise(URL, rng.choice((0.0, 3.0, 500.0, float("inf"))))
        else:
            pacer.relax(URL)
        extra = pacer.interval_for(URL) - sleep_s
        assert 0.0 <= extra <= MAX_PENALTY_S

    for _ in range(20):
        pacer.relax(URL)
    assert pacer.interval_for(URL) == sleep_s, "repeated success must clear the penalty"


def test_a_first_penalty_starts_at_the_floor_and_doubles() -> None:
    no_base = _HostPacer(0.0)
    no_base.penalise(URL)
    assert no_base.interval_for(URL) == 1.0
    no_base.penalise(URL)
    assert no_base.interval_for(URL) == 2.0

    base = _HostPacer(3.0)
    base.penalise(URL)
    assert base.interval_for(URL) == 6.0
    # Another host is untouched.
    assert base.interval_for("https://other.org/") == 3.0


@pytest.mark.parametrize("gap", [0.0, 0.4, 1.0, 1.5, 5.0])
def test_the_pacer_never_waits_longer_than_the_interval(gap: float) -> None:
    now = [10.0]
    slept: list[float] = []
    pacer = _HostPacer(1.0, sleeper=slept.append, monotonic=lambda: now[0])
    pacer.wait(URL)
    now[0] += gap
    pacer.wait(URL)
    assert slept == ([pytest.approx(1.0 - gap)] if gap < 1.0 else [])


# --- verify arms the suite did not reach -------------------------------------


@pytest.fixture
def db(tmp_db: Path) -> Path:
    init_db(tmp_db)
    insert_url(tmp_db, URL, "K1", date(2026, 5, 5))
    set_content_hash(
        tmp_db,
        URL,
        content_hash="0" * 64,
        hashed_at="THEN",
        covers_bytes=10,
        complete=True,
        sketch="",
        sketch_algo="",
    )
    return tmp_db


def _sequence(*answers):
    """A hasher that answers each call with the next item, raising exceptions."""
    queue = list(answers)

    def hasher(url: str, max_bytes: int) -> PageRead:
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return hasher


def test_a_failed_corroboration_concludes_its_failure(db: Path) -> None:
    first = PageRead(digest="1" * 64, final_url=URL, covers_bytes=10, complete=True)
    result = verify(
        db, hasher=_sequence(first, _status_error(403)), clock=lambda: "NOW", sleeper=lambda s: 0
    )
    assert result.by_outcome == {BLOCKED: 1}
    assert result.unreachable_urls == [URL]
    assert result.changed == 0, "one observation is not a change"
    assert row_for_url(db, URL)["verify_outcome"] == BLOCKED


def test_a_bug_in_the_corroboration_concludes_nothing(db: Path) -> None:
    first = PageRead(digest="1" * 64, final_url=URL, covers_bytes=10, complete=True)
    result = verify(db, hasher=_sequence(first, TypeError("ours")), clock=lambda: "NOW")
    assert result.internal_errors == 1
    assert result.by_outcome == {}
    assert row_for_url(db, URL)["verify_outcome"] in (None, "")


def test_an_unreadable_stored_stable_sketch_concludes_nothing(db: Path) -> None:
    assert set_stable_digest(db, URL, digest="not,a,sketch", covers_bytes=10, algo=STABLE_ALGO)
    agreed = _units([10] * 19, "page")
    first = PageRead(
        digest="1" * 64,
        final_url=URL,
        covers_bytes=200,
        complete=True,
        units=agreed + _units([10], "nonce-a"),
    )
    second = PageRead(
        digest="2" * 64,
        final_url=URL,
        covers_bytes=200,
        complete=True,
        units=agreed + _units([10], "nonce-b"),
    )
    result = verify(db, hasher=_sequence(first, second), clock=lambda: "NOW")

    assert result.unstable_urls == [URL]
    assert result.stable_changed == result.stable_unchanged == 0
    assert row_for_url(db, URL)["verify_outcome"] == UNSTABLE
    assert row_for_url(db, URL)["stable_digest"] == "not,a,sketch", "never overwritten"


# --- reports -----------------------------------------------------------------


def test_the_snapshot_report_says_every_bucket_it_has() -> None:
    dry = format_snapshot_report(SnapshotResult(examined=3, would_hash=2), dry_run=True)
    assert dry == ["would hash    : 2", "examined      : 3"]

    r = SnapshotResult(examined=2, internal_errors=1, internal_error_urls=[URL])
    lines = format_snapshot_report(r, dry_run=False)
    assert "OUR BUGS      : 1  (nothing recorded)" in lines
    assert not any(line.startswith("why") for line in lines)


def test_the_verify_report_says_every_bucket_it_has() -> None:
    r = VerifyResult(
        examined=4,
        internal_errors=1,
        stable_rebaselined=2,
        changed=1,
        changed_urls=[URL],
        changed_similarity={URL: 0.5},
        by_outcome={GONE: 1, BLOCKED: 3},
    )
    lines = format_verify_report(r)
    assert f"  CHANGED: {URL}  (0.500 of the sampled chunks shared)" in lines
    assert "OUR BUGS      : 1  (nothing concluded)" in lines
    assert any(line.startswith("re-baselined     : 2") for line in lines)
    why = lines.index("why they could not be re-read:")
    assert lines[why + 1 : why + 3] == [f"  {BLOCKED:<14}: 3", f"  {GONE:<14}: 1"]
    assert lines[-1].startswith("A changed page still carries its ORIGINAL hash")

    # Positive control: a quiet run prints none of those lines.
    quiet = format_verify_report(VerifyResult())
    assert not any(
        line.startswith(("OUR BUGS", "re-baselined", "why", "A changed")) for line in quiet
    )

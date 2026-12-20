"""zotero_client edge-input defects, each reproduced against a mocked Zotero.

Every test here drives the real `ZoteroClient` over `httpx.MockTransport`; no
request leaves the process and no real library is touched. Each defect test
holds its positive control (the legitimate path still works) beside it.
"""

from __future__ import annotations

import json

import httpx
import pytest

from zotero_capture.backfill import backfill
from zotero_capture.zotero_client import (
    UNRESOLVED_TITLE_TAG,
    ItemGone,
    ZoteroClient,
    ZoteroError,
    title_is_unresolved,
)

GOOD_KEY = "ABCD2345"


class _Runaway(Exception):
    """Raised by a fake server that has answered far more requests than any
    correct client could need -- turns an infinite loop into a test failure."""


def _client(handler) -> ZoteroClient:
    return ZoteroClient(
        api_key="fake",
        library_id="1",
        library_type="group",
        web_sources_collection_key="COLL2345",
        transport=httpx.MockTransport(handler),
    )


def _item_handler(seen: list[tuple[str, str]], *, data: dict | None = None):
    """One live item at every path; records every request it is sent."""
    item = {"url": "https://example.org/p", "title": "T", "tags": []} | (data or {})

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        if req.method == "GET":
            return httpx.Response(
                200,
                json={"key": GOOD_KEY, "version": 3, "data": item},
                headers={"Last-Modified-Version": "3"},
            )
        return httpx.Response(204)

    return handler


# --- 1. an item key is a path segment, never a path ------------------------------

TRAVERSING_KEYS = [
    "../../collections/COLL2345",  # PATCH deleted:1 landed on a collection
    "../../../users/1/keys/current",  # DELETE landed on the API key itself
    "..",
    ".",
    "",
    "ABCD2345/children",
    "ABCD2345?format=keys",
    "ABCD2345#frag",
    "ABCD%2F..",
    " ABCD2345",
    "ABCD\n2345",
]

WRITERS = {
    "trash_item": lambda c, k: c.trash_item(k),
    "delete_item": lambda c, k: c.delete_item(k),
    "record_content_hash": lambda c, k: c.record_content_hash(k, "deadbeef"),
    "_patch_item_url": lambda c, k: c._patch_item_url(k, "https://example.org/q"),
}


@pytest.mark.parametrize("op", sorted(WRITERS))
def test_a_writer_never_sends_a_request_for_a_key_that_is_not_one_segment(op):
    """A key was interpolated raw into the URL, and httpx resolves dot-segments.

    So `trash_item("../../collections/X")` PATCHed `deleted: 1` onto a
    collection and reported True, and `delete_item` with a key read from a
    corrupt index row could DELETE the API key. A key with a separator in it
    cannot name any Zotero item, so it is answered exactly as one the library
    does not hold -- refused (False), with no request -- which keeps every bulk
    pass that calls these scoped to the bad row.

    Every key runs and is reported, not only the first to fail.
    """
    wrong = []
    for key in TRAVERSING_KEYS:
        seen: list[tuple[str, str]] = []
        try:
            answer = WRITERS[op](_client(_item_handler(seen)), key)
        except Exception as e:  # noqa: BLE001 - reported per key below
            answer = e
        if answer is not False or seen:
            wrong.append((key, answer, seen))
    assert not wrong, "\n".join(f"{op}({k!r}) -> {a!r}, sent {s}" for k, a, s in wrong)

    # Positive control: a real key is written, and only under /items/<key>.
    seen = []
    assert WRITERS[op](_client(_item_handler(seen)), GOOD_KEY) is True
    assert seen and all(path == f"/groups/1/items/{GOOD_KEY}" for _, path in seen), seen


def test_readers_answer_not_there_for_a_key_that_is_not_one_segment():
    wrong = []
    for key in TRAVERSING_KEYS:
        seen: list[tuple[str, str]] = []
        client = _client(_item_handler(seen, data={"tags": [{"tag": "a"}]}))
        try:
            answers = (client.item_exists(key), client.get_item_tags(key))
        except Exception as e:  # noqa: BLE001 - reported per key below
            answers = (e, e)
        if answers != (False, []) or seen:
            wrong.append((key, answers, seen))
    assert not wrong, "\n".join(f"{k!r} -> {a!r}, sent {s}" for k, a, s in wrong)

    # Positive control.
    seen = []
    client = _client(_item_handler(seen, data={"tags": [{"tag": "a"}]}))
    assert client.item_exists(GOOD_KEY) is True
    assert client.get_item_tags(GOOD_KEY) == ["a"]
    assert {p for _, p in seen} == {f"/groups/1/items/{GOOD_KEY}"}


def test_add_tags_on_a_key_that_is_not_one_segment_is_item_gone():
    """add_tags signals a missing item with ItemGone, so capture drops the row."""
    for key in ["../../collections/COLL2345", "", "A/B"]:
        seen: list[tuple[str, str]] = []
        with pytest.raises(ItemGone):
            _client(_item_handler(seen)).add_tags(key, ["seen:2026-12-15"])
        assert seen == [], (key, seen)

    seen = []
    assert _client(_item_handler(seen)).add_tags(GOOD_KEY, ["seen:2026-12-15"]) is True
    assert ("PATCH", f"/groups/1/items/{GOOD_KEY}") in seen


# --- 2. pagination -------------------------------------------------------------

ZOTERO_MAX_LIMIT = 100  # https://www.zotero.org/support/dev/web_api/v3/basics: limit 1-100


def _paged_server(n_items: int, *, max_requests: int = 50):
    """A collection of n items served the way Zotero does: `limit` capped at 100."""
    items = [{"key": f"K{i:07d}", "data": {"url": f"https://e.org/{i}"}} for i in range(n_items)]
    calls: list[dict[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(dict(req.url.params))
        if len(calls) > max_requests:
            raise _Runaway(f"{len(calls)} page requests: {calls[-3:]}")
        limit = int(req.url.params.get("limit", 25))
        if limit < 1:
            # The real API's answer to limit=0 is not documented; a 25-item
            # default page is the one that makes a client that trusts it loop.
            limit = 25
        start = int(req.url.params.get("start", 0))
        page = items[start : start + min(limit, ZOTERO_MAX_LIMIT)]
        return httpx.Response(200, json=page, headers={"Total-Results": str(n_items)})

    return items, calls, handler


@pytest.mark.parametrize("limit", [101, 150, 250])
def test_iter_collection_items_does_not_stop_at_the_server_s_page_cap(limit):
    """A short page was read as the end. Zotero serves at most 100 per page, so
    `limit=150` got 100 back, judged it short, and stopped: a 250-item
    collection reported as 100 items, which is exactly the "partial sweep
    reported as a complete one" this generator's docstring rules out."""
    items, _calls, handler = _paged_server(250)
    got = [i["key"] for i in _client(handler).iter_collection_items(limit=limit)]
    assert got == [i["key"] for i in items]


def test_iter_collection_items_default_limit_still_reads_everything():
    """Positive control, at the boundaries: exact multiple, one over, one under."""
    for n in (0, 1, 99, 100, 101, 200, 201):
        items, calls, handler = _paged_server(n)
        got = [i["key"] for i in _client(handler).iter_collection_items()]
        assert got == [i["key"] for i in items], n
        assert len(calls) == n // 100 + 1, (n, calls)


@pytest.mark.parametrize("limit", [150, 250])
def test_query_by_tag_does_not_stop_at_the_server_s_page_cap(limit):
    items, _calls, handler = _paged_server(250)
    got = [i["key"] for i in _client(handler).query_by_tag("context:x", limit=limit)]
    assert got == [i["key"] for i in items]
    # Positive control.
    assert len(_client(handler).query_by_tag("context:x")) == 250


@pytest.mark.parametrize("limit", [0, -1])
def test_a_non_positive_page_size_is_rejected_not_looped_on(limit):
    """`start += limit` with limit 0 re-requested the same page forever, and
    `len(page) < limit` can never hold for a negative one."""
    _items, calls, handler = _paged_server(30, max_requests=200)
    client = _client(handler)
    with pytest.raises(ValueError, match="limit"):
        next(client.iter_collection_items(limit=limit))
    with pytest.raises(ValueError, match="limit"):
        client.query_by_tag("context:x", limit=limit)
    assert calls == []
    # Positive control: the smallest legal page walks the whole collection.
    assert len(list(client.iter_collection_items(limit=1))) == 30
    assert len(client.query_by_tag("context:x", limit=1)) == 30


@pytest.mark.parametrize("attempts", [0, -2])
def test_zero_attempts_is_a_value_error_not_a_crash_from_inside(attempts):
    """attempts=0 ran no attempt at all: iter_collection_items then read an
    unbound `resp` (UnboundLocalError) and add_tags hit the
    `AssertionError("unreachable")` it had declared unreachable."""
    seen: list[tuple[str, str]] = []
    client = _client(_item_handler(seen))
    with pytest.raises(ValueError, match="attempts"):
        next(client.iter_collection_items(attempts=attempts))
    with pytest.raises(ValueError, match="attempts"):
        client.add_tags(GOOD_KEY, ["x"], attempts=attempts)
    assert seen == []
    # Positive control: one attempt is enough when nothing goes wrong.
    assert client.add_tags(GOOD_KEY, ["x"], attempts=1) is True


# --- 3. a stale unresolved tag is retired even when no tag is new ----------------


def _one_item(state: dict):
    patches: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path.endswith("/items/top"):
            return httpx.Response(200, json=[{"key": GOOD_KEY, "data": _data(state)}])
        if req.method == "GET":
            return httpx.Response(
                200,
                json={"key": GOOD_KEY, "version": state["version"], "data": _data(state)},
                headers={"Last-Modified-Version": str(state["version"])},
            )
        body = json.loads(req.content)
        patches.append(body)
        if "tags" in body:
            state["tags"] = [t["tag"] for t in body["tags"]]
        if "title" in body:
            state["title"] = body["title"]
        state["version"] += 1
        return httpx.Response(204)

    return patches, handler


def _data(state: dict) -> dict:
    return {
        "url": state["url"],
        "title": state["title"],
        "tags": [{"tag": t} for t in state["tags"]],
    }


def test_a_stale_unresolved_tag_is_dropped_when_no_tag_is_new():
    """The hand-fixed-title branch DISCARDED the stale tag from `merged`, then
    returned False without writing because `to_add` was empty. Backfill always
    calls add_tags with no new tags, so the tag it was meant to retire stayed
    forever: the item was re-selected every pass and counted unresolved, while
    holding a real title."""
    state = {
        "url": "https://example.org/p",
        "title": "A Title A Person Typed",
        "tags": [UNRESOLVED_TITLE_TAG, "seen:2026-01-01"],
        "version": 4,
    }
    patches, handler = _one_item(state)
    fetched: list[str] = []
    client = _client(handler)
    assert client.add_tags(GOOD_KEY, [], title_resolver=lambda u: fetched.append(u) or "X")
    assert state["tags"] == ["seen:2026-01-01"]
    assert state["title"] == "A Title A Person Typed"
    assert fetched == [], "the evidence already says resolved; nothing to fetch"
    assert patches == [{"tags": [{"tag": "seen:2026-01-01"}]}]

    # Positive control: now nothing is stale, and nothing is written.
    assert client.add_tags(GOOD_KEY, [], title_resolver=lambda u: "X") is False
    assert len(patches) == 1


def test_backfill_retires_a_stale_tag_instead_of_revisiting_it_forever():
    """The same defect seen from the caller: two passes, and the second has
    nothing left to examine."""
    state = {
        "url": "https://example.org/p",
        "title": "A Title A Person Typed",
        "tags": [UNRESOLVED_TITLE_TAG],
        "version": 1,
    }
    _patches, handler = _one_item(state)
    client = _client(handler)
    first = backfill(client, lambda u: u, sleep_s=0)
    assert (first.examined, first.fixed, first.still_unresolved) == (1, 1, 0)
    second = backfill(client, lambda u: u, sleep_s=0)
    assert second.examined == 0

    # Positive control: a genuinely unresolved item is still only as fixed as
    # the fetcher can make it.
    state.update(title=state["url"], tags=[UNRESOLVED_TITLE_TAG])
    third = backfill(client, lambda u: u, sleep_s=0)
    assert (third.examined, third.fixed, third.still_unresolved) == (1, 0, 1)
    assert state["tags"] == [UNRESOLVED_TITLE_TAG]


# --- 4. the two title predicates agree on whitespace ------------------------------


@pytest.mark.parametrize(
    "title,url",
    [
        ("https://e.org/p ", "https://e.org/p "),
        (" https://e.org/p", " https://e.org/p"),
        ("https://e.org/p", "https://e.org/p\n"),
    ],
)
def test_a_url_shaped_title_is_unresolved_whatever_whitespace_surrounds_the_url(title, url):
    """`title_is_unresolved` stripped the title but not the url, while
    `_title_is_real` stripped both. With whitespace around the stored url they
    disagreed: the title was neither real nor unresolved, so backfill skipped
    an item `add_tags` would have treated as a fallback."""
    assert title_is_unresolved({"title": title, "url": url}, set())
    # Positive control: a real title beside the same url is resolved.
    assert not title_is_unresolved({"title": "Real", "url": url}, set())


# --- 5. a url the stdlib cannot split does not abort the write ---------------------


@pytest.mark.parametrize("url", ["https://[::1", "https://[not-ipv6]/p", "http://]x["])
def test_post_webpage_item_survives_a_url_urlsplit_raises_on(url):
    """`_domain` called `urlsplit` bare, which RAISES "Invalid IPv6 URL" on an
    unbalanced bracket, so the cosmetic `websiteTitle` field aborted the POST
    with a ValueError. #53 routed four callers through `split_url` and named
    this one as not yet done."""
    posted: list = []

    def handler(req: httpx.Request) -> httpx.Response:
        posted.append(json.loads(req.content))
        # Zotero stores the item under the key the client posted.
        key = posted[-1][0]["key"]
        return httpx.Response(200, json={"successful": {"0": {"key": key}}, "failed": {}})

    client = _client(handler)
    assert (
        client.post_webpage_item(
            url_canonical=url, title="t", access_date="d", tags=[], item_key=GOOD_KEY
        )
        == GOOD_KEY
    )
    assert posted[-1][0]["websiteTitle"] == ""
    # Positive control: an ordinary url still names its host, lowercased.
    client.post_webpage_item(url_canonical="https://Ex.ORG/p", title="t", access_date="d", tags=[])
    assert posted[-1][0]["websiteTitle"] == "ex.org"


# --- 6. a 200 that is not the documented JSON is a ZoteroError -------------------

READERS = {
    "item_exists": lambda c: c.item_exists(GOOD_KEY),
    "get_item_tags": lambda c: c.get_item_tags(GOOD_KEY),
    "add_tags": lambda c: c.add_tags(GOOD_KEY, ["x"]),
    "trash_item": lambda c: c.trash_item(GOOD_KEY),
    "iter_collection_items": lambda c: list(c.iter_collection_items()),
    "query_by_tag": lambda c: c.query_by_tag("x"),
    "post_webpage_item": lambda c: c.post_webpage_item(
        url_canonical="https://e.org/", title="t", access_date="d", tags=[]
    ),
}

WRONG_SHAPES = {
    "html": b"<html>captive portal</html>",
    "empty": b"",
    "list-for-object": b"[]",
    "object-for-list": b'{"error": "nope"}',
    "null-data": b'{"key": "ABCD2345", "data": null}',
    "string-tag": b'{"key": "ABCD2345", "data": {"tags": ["a"]}}',
    "scalar": b"7",
}


# A list is a legitimate (empty) page; an object with no `data` is an item with
# no fields set; and the calls that never read an item's tags have no reason to
# judge them. Each of these is a valid answer for that call, not a malformed one.
SHAPES_THAT_FIT = {
    "iter_collection_items": {"list-for-object"},
    "query_by_tag": {"list-for-object"},
    "item_exists": {"object-for-list", "string-tag"},
    "get_item_tags": {"object-for-list"},
    "add_tags": {"object-for-list"},
    "trash_item": {"object-for-list", "string-tag"},
}


@pytest.mark.parametrize("op", sorted(READERS))
def test_a_200_that_is_not_the_documented_shape_is_a_zotero_error(op):
    """A proxy's HTML page or a truncated body leaked as JSONDecodeError,
    AttributeError or TypeError -- or, for a page that was an object rather
    than a list, was yielded key by key as if each key were an item.
    ZoteroError is "any unrecoverable Zotero API failure", and capture keys
    its retry queue on it: anything else is recorded `unexpected` and the
    sighting is not retried. Every shape runs and is reported."""
    wrong = []
    for shape, body in sorted(WRONG_SHAPES.items()):
        if shape in SHAPES_THAT_FIT.get(op, set()):
            continue

        def handler(req: httpx.Request, body: bytes = body) -> httpx.Response:
            return httpx.Response(200, content=body)

        try:
            answer = READERS[op](_client(handler))
        except ZoteroError:
            continue
        except Exception as e:  # noqa: BLE001 - the leak this test exists to see
            answer = e
        wrong.append((shape, answer))
    assert not wrong, "\n".join(f"{op} on {s}: {a!r}" for s, a in wrong)


def test_well_formed_bodies_still_parse():
    """Positive control for the shape checks: each call's documented body."""
    seen: list[tuple[str, str]] = []
    c = _client(_item_handler(seen, data={"tags": [{"tag": "a"}]}))
    assert c.item_exists(GOOD_KEY) is True
    assert c.get_item_tags(GOOD_KEY) == ["a"]
    assert c.trash_item(GOOD_KEY) is True
    # An item with no `data` at all is an item with no tags, not a malformed one.
    bare = _client(lambda req: httpx.Response(200, json={"key": GOOD_KEY}))
    assert bare.get_item_tags(GOOD_KEY) == []
    assert bare.item_exists(GOOD_KEY) is True


# --- 7. `extra` keeps the user's own line separators -------------------------------


def test_record_content_hash_leaves_the_user_s_extra_text_byte_for_byte():
    """`extra` was split with `splitlines()` and rejoined with "\\n".
    `splitlines` also breaks on \\r, \\x0b, \\x0c, \\x1c-\\x1e, \\x85, U+2028 and
    U+2029, so a note holding any of them -- or written with CRLF -- was
    rewritten by a write whose docstring says other lines are preserved."""
    wrong = []
    for note in ["note A note B", "line1\r\nline2", "a\x0cb", "x\x85y", "p q"]:
        sent: dict = {}

        def handler(req: httpx.Request, note: str = note) -> httpx.Response:
            if req.method == "GET":
                return httpx.Response(
                    200,
                    json={"version": 1, "data": {"url": "u", "extra": note}},
                    headers={"Last-Modified-Version": "1"},
                )
            sent.update(json.loads(req.content))
            return httpx.Response(204)

        assert _client(handler).record_content_hash(GOOD_KEY, "d")
        if sent["extra"] != f"{note}\nContent-SHA256: d":
            wrong.append((note, sent["extra"]))
    assert not wrong, wrong

    # Positive control: a previous hash line is still replaced, not duplicated,
    # including one written with a CRLF ending.
    for old in ["Content-SHA256: old\nkeep", "Content-SHA256: old\r\nkeep"]:
        sent = {}

        def handler(req: httpx.Request, old: str = old) -> httpx.Response:
            if req.method == "GET":
                return httpx.Response(
                    200,
                    json={"version": 1, "data": {"url": "u", "extra": old}},
                    headers={"Last-Modified-Version": "1"},
                )
            sent.update(json.loads(req.content))
            return httpx.Response(204)

        assert _client(handler).record_content_hash(GOOD_KEY, "d")
        assert sent["extra"] == "keep\nContent-SHA256: d", (old, sent)

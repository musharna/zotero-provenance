"""zotero_client invariants, table-driven, plus every status-code branch.

hypothesis is not a dev dependency here (see LESSONS.md, 2026-12-08), so each
invariant is checked over an explicit cross-product of edge inputs: empty,
None, whitespace, unicode, duplicates and the page-size boundaries. Every case
in a table runs and is reported, not only the first to fail. All traffic goes
to an in-process `httpx.MockTransport`; nothing touches a real library.
"""

from __future__ import annotations

import itertools
import json
import re

import httpx
import pytest

from zotero_capture import zotero_client as zc
from zotero_capture.zotero_client import (
    UNRESOLVED_TITLE_TAG,
    ZOTERO_MAX_LIMIT,
    ItemGone,
    ZoteroClient,
    ZoteroError,
    _title_is_real,
    title_is_unresolved,
)

KEY = "ABCD2345"
ZOTERO_KEY_RE = re.compile(r"[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}")


def _client(handler) -> ZoteroClient:
    return ZoteroClient(
        api_key="fake",
        library_id="1",
        library_type="group",
        web_sources_collection_key="COLL2345",
        transport=httpx.MockTransport(handler),
    )


class FakeLibrary:
    """One mutable item behind GET/PATCH/DELETE, with optimistic versioning."""

    def __init__(self, **data) -> None:
        self.data = {"url": "https://e.org/p", "title": "T", "tags": []} | data
        self.version = 5
        self.requests: list[tuple[str, str]] = []
        self.patches: list[dict] = []
        self.get_status = 200
        self.write_status: list[int] = []  # consumed one per write; default 204

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append((req.method, req.url.path))
        if req.method == "GET":
            if self.get_status != 200:
                return httpx.Response(self.get_status, text="boom")
            return httpx.Response(
                200,
                json={"key": KEY, "version": self.version, "data": dict(self.data)},
                headers={"Last-Modified-Version": str(self.version)},
            )
        status = self.write_status.pop(0) if self.write_status else 204
        if status == 204 and req.method == "PATCH":
            assert req.headers["If-Unmodified-Since-Version"] == str(self.version)
            body = json.loads(req.content)
            self.patches.append(body)
            self.data.update(body)
            if "tags" in body:
                self.data["tags"] = body["tags"]
            self.version += 1
        return httpx.Response(status, text="" if status == 204 else "nope")

    def tags(self) -> list[str]:
        return [t["tag"] for t in self.data["tags"]]


# --- invariant: the two title predicates are complements, modulo the tag ----------

TITLES = [None, "", " ", "Real Title", "https://e.org/p", " https://e.org/p ", "Ünïcødé 標題"]
URLS = [None, "", "https://e.org/p", "https://e.org/p ", "\thttps://e.org/p\n", "https://e.org/q"]


def test_unresolved_is_exactly_not_real_without_the_tag_and_always_with_it():
    wrong = []
    for title, url in itertools.product(TITLES, URLS):
        data = {"title": title, "url": url}
        if title_is_unresolved(data, set()) == _title_is_real(data):
            wrong.append(("untagged", title, url))
        if not title_is_unresolved(data, {UNRESOLVED_TITLE_TAG, "other"}):
            wrong.append(("tagged", title, url))
    assert not wrong, wrong
    # Positive control, concretely: both outcomes occur in the table.
    assert title_is_unresolved({"title": "https://e.org/p", "url": "https://e.org/p "}, set())
    assert not title_is_unresolved({"title": "Real Title", "url": "https://e.org/p"}, set())


# --- invariant: no request ever leaves /items/<key> -------------------------------

KEYS = [KEY, "K", "abc_DEF-9", "", ".", "..", "../x", "a/b", "a?b", "a#b", "a%2e", "ä", "a b"]
ITEM_CALLS = {
    "item_exists": lambda c, k: c.item_exists(k),
    "get_item_tags": lambda c, k: c.get_item_tags(k),
    "add_tags": lambda c, k: c.add_tags(k, ["n"]),
    "_patch_item_url": lambda c, k: c._patch_item_url(k, "https://e.org/new"),
    "record_content_hash": lambda c, k: c.record_content_hash(k, "d"),
    "trash_item": lambda c, k: c.trash_item(k),
    "delete_item": lambda c, k: c.delete_item(k),
}


def test_every_item_request_is_for_exactly_that_key_or_is_not_sent():
    wrong = []
    sent_for = set()
    for (name, call), key in itertools.product(sorted(ITEM_CALLS.items()), KEYS):
        lib = FakeLibrary()
        try:
            call(_client(lib), key)
        except ItemGone:
            pass
        paths = {p for _, p in lib.requests}
        if paths - {f"/groups/1/items/{key}"}:
            wrong.append((name, key, paths))
        if paths:
            sent_for.add(key)
    assert not wrong, wrong
    # Positive control: the plain keys did reach the server, the rest did not.
    assert sent_for == {KEY, "K", "abc_DEF-9"}


def test_a_generated_key_is_a_valid_zotero_key_and_survives_the_path_rule():
    posted: list = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        posted.append(body)
        return httpx.Response(200, json={"successful": {"0": {"key": body[0]["key"]}}})

    keys = {
        _client(handler).post_webpage_item(
            url_canonical="https://e.org/", title="t", access_date="d", tags=[]
        )
        for _ in range(50)
    }
    assert len(keys) == 50
    assert all(ZOTERO_KEY_RE.fullmatch(k) and zc._item_path(k) for k in keys), keys


# --- invariant: pagination yields each item once, in order, within legal limits ---


def _paged(n: int):
    items = [{"key": f"K{i:07d}"} for i in range(n)]
    limits: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        limit, start = int(req.url.params["limit"]), int(req.url.params["start"])
        limits.append(limit)
        if len(limits) > 400:
            raise RuntimeError("runaway pagination")
        return httpx.Response(200, json=items[start : start + min(limit, ZOTERO_MAX_LIMIT)])

    return items, limits, handler


def test_pagination_yields_every_item_once_in_order_for_every_size_and_limit():
    wrong = []
    for n, limit in itertools.product(
        (0, 1, 2, 99, 100, 101, 199, 200, 201), (1, 7, 99, 100, 101, 250)
    ):
        if n > 30 and limit < 7:
            continue  # same arithmetic, hundreds of requests
        for name in ("iter", "query"):
            items, limits, handler = _paged(n)
            c = _client(handler)
            got = (
                list(c.iter_collection_items(limit=limit, retry_sleep_s=0))
                if name == "iter"
                else c.query_by_tag("t", limit=limit)
            )
            page = min(limit, ZOTERO_MAX_LIMIT)
            if got != items:
                wrong.append((name, n, limit, "items", len(got)))
            if any(not 1 <= x <= ZOTERO_MAX_LIMIT for x in limits):
                wrong.append((name, n, limit, "limit", set(limits)))
            if len(limits) != n // page + 1:
                wrong.append((name, n, limit, "requests", len(limits)))
    assert not wrong, wrong


# --- invariant: add_tags is a set union, written once, idempotent -----------------

EXISTING = [[], ["a"], ["a", "b"], ["ü", "日本"], [UNRESOLVED_TITLE_TAG]]
NEW = [[], ["a"], ["c", "c"], ["日本", "z"], [""]]


def test_add_tags_is_an_idempotent_union():
    wrong = []
    for existing, new in itertools.product(EXISTING, NEW):
        lib = FakeLibrary(tags=[{"tag": t} for t in existing], title="Real")
        c = _client(lib)
        first = c.add_tags(KEY, new)
        # No resolver is passed, so an unresolved tag is left exactly as it is.
        expected = set(existing) | set(new)
        if set(lib.tags()) != expected or lib.tags() != sorted(lib.tags()):
            wrong.append(("union", existing, new, lib.tags()))
        if first != bool(set(new) - set(existing)):
            wrong.append(("first", existing, new, first))
        n = len(lib.patches)
        if c.add_tags(KEY, new) is not False or len(lib.patches) != n:
            wrong.append(("idempotent", existing, new))
    assert not wrong, wrong


def test_the_title_resolver_is_asked_once_per_url_across_retries():
    """A 412 refetches and retries; the memo answers for the same url, and a url
    that changed between attempts is asked about afresh."""
    asked: list[str] = []

    def resolver(url: str) -> str:
        asked.append(url)
        return "Fetched"

    lib = FakeLibrary(title="https://e.org/p", tags=[{"tag": UNRESOLVED_TITLE_TAG}])
    lib.write_status = [412, 204]
    assert _client(lib).add_tags(KEY, ["s"], title_resolver=resolver) is True
    assert asked == ["https://e.org/p"]
    assert lib.data["title"] == "Fetched" and UNRESOLVED_TITLE_TAG not in lib.tags()

    class Moving(FakeLibrary):
        def __call__(self, req):
            if req.method == "PATCH" and self.write_status[:1] == [412]:
                # The concurrent write that earns the 412 is the one that moved it.
                self.data["url"] = self.data["title"] = "https://e.org/moved"
            return super().__call__(req)

    asked.clear()
    lib = Moving(title="https://e.org/p", tags=[{"tag": UNRESOLVED_TITLE_TAG}])
    lib.write_status = [412, 204]
    assert _client(lib).add_tags(KEY, [], title_resolver=resolver) is True
    assert asked == ["https://e.org/p", "https://e.org/moved"]


# --- invariant: record_content_hash keeps one hash line and every other line ------

EXTRAS = [
    None,
    "",
    "note",
    "note\n",
    "a\nb",
    "Content-SHA256: old",
    "  Content-SHA256: x\nk",
    "日本\r\nü",
]


def test_record_content_hash_keeps_other_lines_and_exactly_one_hash():
    wrong = []
    for extra in EXTRAS:
        lib = FakeLibrary(extra=extra)
        c = _client(lib)
        assert c.record_content_hash(KEY, "d1") is True
        out = lib.data["extra"].split("\n")
        others = [x for x in (extra or "").split("\n") if x and "Content-SHA256:" not in x]
        if out[-1] != "Content-SHA256: d1" or out[:-1] != others:
            wrong.append((extra, lib.data["extra"]))
        before = lib.data["extra"]
        c.record_content_hash(KEY, "d1")
        if lib.data["extra"] != before:
            wrong.append(("not idempotent", extra, lib.data["extra"]))
    assert not wrong, wrong


# --- every status-code branch, one table ------------------------------------------

# (call, GET status, write status) -> expected answer, or the exception type.
STATUS_TABLE = [
    ("item_exists", 404, None, False),
    ("item_exists", 500, None, ZoteroError),
    ("get_item_tags", 404, None, []),
    ("get_item_tags", 500, None, ZoteroError),
    ("add_tags", 404, None, ItemGone),
    ("add_tags", 500, None, ZoteroError),
    ("add_tags", 200, 500, ZoteroError),
    ("add_tags", 200, 200, True),
    ("_patch_item_url", 404, None, False),
    ("_patch_item_url", 200, 404, False),
    ("_patch_item_url", 200, 500, ZoteroError),
    ("record_content_hash", 404, None, False),
    ("record_content_hash", 200, 404, False),
    ("record_content_hash", 200, 412, ZoteroError),
    ("trash_item", 404, None, False),
    ("trash_item", 200, 404, False),
    ("trash_item", 200, 500, ZoteroError),
    ("delete_item", 404, None, False),
    ("delete_item", 200, 404, False),
    ("delete_item", 200, 500, ZoteroError),
    ("delete_item", 500, None, ZoteroError),
]


def test_each_status_code_gets_its_documented_answer():
    wrong = []
    for name, get_status, write_status, expected in STATUS_TABLE:
        lib = FakeLibrary()
        lib.get_status = get_status
        lib.write_status = [] if write_status is None else [write_status]
        try:
            got = ITEM_CALLS[name](_client(lib), KEY)
        except Exception as e:  # noqa: BLE001 - compared by type below
            got = type(e)
        if isinstance(expected, type):
            ok = isinstance(got, type) and issubclass(got, expected)
            ok = ok and not (expected is ZoteroError and issubclass(got, ItemGone))
        else:
            ok = got == expected
        if not ok:
            wrong.append((name, get_status, write_status, expected, got))
    assert not wrong, wrong
    # Positive control: on a healthy library every call succeeds.
    for name, call in ITEM_CALLS.items():
        got = call(_client(FakeLibrary()), KEY)
        assert got not in (False, None), (name, got)


def test_a_write_refused_by_expect_url_sends_no_write_and_whitespace_is_not_a_change():
    for name in ("trash_item", "record_content_hash", "_patch_item_url"):
        call = {
            "trash_item": lambda c, u: c.trash_item(KEY, expect_url=u),
            "record_content_hash": lambda c, u: c.record_content_hash(KEY, "d", expect_url=u),
            "_patch_item_url": lambda c, u: c._patch_item_url(KEY, "https://n/", expect_url=u),
        }[name]
        lib = FakeLibrary()
        assert call(_client(lib), "https://e.org/other") is False, name
        assert [m for m, _ in lib.requests] == ["GET"], (name, lib.requests)
        lib = FakeLibrary()
        assert call(_client(lib), " https://e.org/p\n") is True, name


@pytest.mark.parametrize(
    "body,match",
    [
        ({"successful": {}, "failed": {"0": {"code": 412}}}, "failed entries"),
        ({"successful": {}}, "no successful"),
        ({"successful": []}, "no successful"),
        ({"successful": {"0": {"version": 1}}}, "no key"),
        ({"successful": {"0": "ABCD2345"}}, "no key"),
    ],
)
def test_post_webpage_item_rejects_a_body_that_names_no_created_key(body, match):
    c = _client(lambda req: httpx.Response(200, json=body))
    with pytest.raises(ZoteroError, match=match):
        c.post_webpage_item(url_canonical="https://e.org/", title="t", access_date="d", tags=[])
    ok = _client(lambda req: httpx.Response(200, json={"successful": {"0": {"key": KEY}}}))
    assert ok.post_webpage_item(
        url_canonical="https://e.org/", title="t", access_date="d", tags=[], item_key=KEY
    )


def test_listing_errors_are_zotero_errors_and_a_retry_backs_off(monkeypatch):
    for call in (lambda c: list(c.iter_collection_items()), lambda c: c.query_by_tag("t")):
        with pytest.raises(ZoteroError, match="503"):
            call(_client(lambda req: httpx.Response(503, text="down")))
    with pytest.raises(ZoteroError, match="400"):
        _client(lambda req: httpx.Response(400, text="bad")).post_webpage_item(
            url_canonical="https://e.org/", title="t", access_date="d", tags=[]
        )

    slept: list[float] = []
    monkeypatch.setattr(zc.time, "sleep", slept.append)
    failures = iter([httpx.ConnectTimeout("t"), httpx.ReadError("r")])

    def flaky(req: httpx.Request) -> httpx.Response:
        exc = next(failures, None)
        if exc is not None:
            raise exc
        return httpx.Response(200, json=[{"key": KEY}])

    assert [i["key"] for i in _client(flaky).iter_collection_items(retry_sleep_s=0.5)] == [KEY]
    assert slept == [0.5, 1.0]

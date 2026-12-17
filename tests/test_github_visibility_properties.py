"""Invariants of `github_visibility`, checked over generated and tabled inputs.

hypothesis is not a dev dependency of this repo, so these are table-driven, and
the generated corpus comes from a seeded `random.Random`: deterministic, so a
failure reproduces from the seed, and wide enough (brackets, dot segments,
percent signs, unicode, NUL, very long names) to reach the edges a fixed table
would miss.

The invariants, each the property a caller relies on:

  * `repo_slug` is total: it answers None or a pair of names, never raises.
  * A slug it returns cannot steer the request: the API path built from it is
    `/repos/{owner}/{repo}` byte for byte after httpx has normalised it.
  * It answers only for a repo ROOT on github.com, and decoration that does not
    change which repo is named (slash, query, fragment, `.git`, host case,
    `www.`) does not change the answer.
  * `repo_visibility` has two answers, VISIBLE exactly on a 200, and makes one
    request, for exactly the repo it was named, or none.
  * `read_token` returns "" or the stripped value, and "" only when there is
    nothing or the value cannot be encoded into a header (non-ASCII).
"""

from __future__ import annotations

import random
import re

import httpx
import pytest

from zotero_capture import github_visibility as gv
from zotero_capture.github_visibility import (
    UNKNOWN,
    VISIBLE,
    read_token,
    repo_slug,
    repo_visibility,
)

_SEED = 20261215
_NAME_FULL = re.compile(r"[A-Za-z0-9_.-]+")

# Pieces a hostile or merely odd URL is made of.
_PIECES = [
    "a",
    "B",
    "0",
    "-",
    "_",
    ".",
    "..",
    "/",
    "//",
    "?",
    "#",
    "@",
    ":",
    "%2e",
    "%2F",
    "[",
    "]",
    "[::1]",
    "~",
    " ",
    "\t",
    "\x00",
    "\u00e9",
    "\u200b",
    "\uff47",
    ".git",
    "repo",
    "owner",
    "settings",
    "orgs",
    "github.com",
]
_HOSTS = [
    "github.com",
    "GitHub.COM",
    "www.github.com",
    "github.com.",
    "github.com:443",
    "user@github.com",
    "github.com.evil.test",
    "evilgithub.com",
    "api.github.com",
    "gist.github.com",
    "[github.com",
    "github.com]",
    "\uff47ithub.com",
    "",
]
_SEG_PIECES = ["a", "Z", "9", "-", "_", ".", "..", ".git", "x" * 39, "y" * 61, "\u00e9"]
_TAILS = ["", "/", ".git", "?q=1", "#f", "/pull/1", "/.."]


def _corpus(n: int = 3000) -> list[str]:
    rng = random.Random(_SEED)
    out = [
        "",
        "github.com/a/b",
        "https://",
        "https:///a/b",
        "https://github.com",
        "https://github.com/",
        "https://github.com//",
        "https://github.com/a/b/" + "x" * 100_000,
        "https://github.com/" + "a" * 100_000 + "/b",
        "\x00",
        "\u00e9" * 50,
    ]
    for _ in range(n):
        scheme = rng.choice(["https://", "http://", "HTTPS://", "ftp://", "", "//"])
        host = rng.choice(_HOSTS)
        path = "/" + "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 8)))
        out.append(scheme + host + path)
        # Two segments built from name-ish pieces, so the answering branch --
        # and its dot-segment and length edges -- is reached often, not by luck.
        seg = lambda: "".join(rng.choice(_SEG_PIECES) for _ in range(rng.randint(1, 4)))  # noqa: E731
        out.append(f"https://{rng.choice(_HOSTS[:3])}/{seg()}/{seg()}{rng.choice(_TAILS)}")
    return out


CORPUS = _corpus()


def test_repo_slug_is_total_and_answers_only_names() -> None:
    answered = 0
    for url in CORPUS:
        got = repo_slug(url)  # must not raise, for any of them
        if got is None:
            continue
        answered += 1
        owner, repo = got
        for part in (owner, repo):
            assert _NAME_FULL.fullmatch(part), (url, got)
            assert part not in (".", ".."), (url, got)
    # The corpus must exercise the answering branch too, or the loop above
    # proves nothing about the slugs it returns.
    assert answered > 20


def test_no_slug_can_steer_the_request_to_another_endpoint() -> None:
    """The safety invariant behind the dot-segment fix: whatever `repo_slug`
    returns, httpx sends the request to the path that names that repo."""
    slugs = {s for s in map(repo_slug, CORPUS) if s}
    slugs |= {("someone", ".github"), ("a", "b..c"), ("a-b", "c_d.e")}
    for owner, repo in slugs:
        url = httpx.URL(f"https://api.github.com/repos/{owner}/{repo}")
        assert url.host == "api.github.com"
        assert url.path == f"/repos/{owner}/{repo}", (owner, repo)


_ROOTS = [("someone", "private-repo"), ("A-1", "b_2.c"), ("x", ".github"), ("o", "a..b")]
_SAME_REPO = [
    "https://github.com/{o}/{r}",
    "https://github.com/{o}/{r}/",
    "https://github.com/{o}/{r}.git",
    "https://github.com/{o}/{r}.git/",
    "https://github.com/{o}/{r}?tab=readme",
    "https://github.com/{o}/{r}#readme",
    "https://GITHUB.com/{o}/{r}",
    "https://www.github.com/{o}/{r}",
    "http://github.com/{o}/{r}",
]


@pytest.mark.parametrize("o,r", _ROOTS)
def test_decoration_that_names_the_same_repo_gives_the_same_slug(o: str, r: str) -> None:
    for form in _SAME_REPO:
        assert repo_slug(form.format(o=o, r=r)) == (o, r), form


@pytest.mark.parametrize("o,r", _ROOTS)
@pytest.mark.parametrize("deeper", ["pull/1", "issues", "tree/main", "blob/main/x.py", "x"])
def test_anything_below_a_repo_root_is_not_asked_about(o: str, r: str, deeper: str) -> None:
    assert repo_slug(f"https://github.com/{o}/{r}") == (o, r)
    assert repo_slug(f"https://github.com/{o}/{r}/{deeper}") is None


@pytest.mark.parametrize(
    "host",
    ["github.com.evil.test", "evilgithub.com", "api.github.com", "gist.github.com", "github.io"],
)
def test_only_github_dot_com_itself_is_a_repository_host(host: str) -> None:
    assert repo_slug("https://github.com/a/b") == ("a", "b")
    assert repo_slug(f"https://{host}/a/b") is None


@pytest.mark.parametrize("owner", ["settings", "ORGS", "Sponsors", "features", "about"])
def test_reserved_first_segments_are_not_owners(owner: str) -> None:
    assert repo_slug(f"https://github.com/{owner}/x") is None
    assert repo_slug(f"https://github.com/{owner}x/x") == (f"{owner}x", "x")


def _recording(status: int, seen: list) -> httpx.Client:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.path, req.headers.get("authorization")))
        return httpx.Response(status)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_two_answers_and_visible_exactly_on_200() -> None:
    """There is no third answer, for any status GitHub could send."""
    for status in range(100, 600):
        seen: list = []
        with _recording(status, seen) as c:
            got = repo_visibility(("a", "b"), client=c, token="t")
        assert got == (VISIBLE if status == 200 else UNKNOWN), status
        assert len(seen) == 1, status
    assert not hasattr(gv, "GONE")


def test_one_request_for_exactly_the_named_repo_or_none() -> None:
    """Over every slug-shaped pair the corpus yields, valid or not."""
    rng = random.Random(_SEED + 1)
    pairs = [s for s in map(repo_slug, CORPUS) if s]
    for _ in range(500):
        pairs.append(
            (
                "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 3))),
                "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 3))),
            )
        )
    assert any(gv._is_name(o, gv._OWNER_MAX) and gv._is_name(r) for o, r in pairs)
    assert any(not (gv._is_name(o, gv._OWNER_MAX) and gv._is_name(r)) for o, r in pairs)
    for owner, repo in pairs:
        seen: list = []
        with _recording(200, seen) as c:
            got = repo_visibility((owner, repo), client=c, token="tok")
        if gv._is_name(owner, gv._OWNER_MAX) and gv._is_name(repo):
            assert seen == [(f"/repos/{owner}/{repo}", "Bearer tok")], (owner, repo)
            assert got == VISIBLE
        else:
            assert seen == [], (owner, repo)
            assert got == UNKNOWN


def test_no_token_means_no_request_for_any_slug() -> None:
    for slug in [("a", "b"), ("..", "user"), ("", "")]:
        seen: list = []
        with _recording(200, seen) as c:
            assert repo_visibility(slug, client=c, token="") == UNKNOWN
        assert seen == []


def test_read_token_returns_empty_or_a_sendable_value(tmp_path, monkeypatch) -> None:
    """For any GITHUB_TOKEN value. `gh` is made absent, so a value that strips
    to nothing cannot be rescued by a real login on the machine running this."""
    monkeypatch.setenv("PATH", str(tmp_path / "no-gh-here"))
    rng = random.Random(_SEED + 2)
    values = ["", " ", "\n", "ghp_ok", " ghp_ok\n", "\tghp_ok\t"]
    for _ in range(1000):
        values.append("".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 6))))
    sendable_seen = 0
    for v in values:
        got = read_token({"GITHUB_TOKEN": v})
        stripped = v.strip()
        if got:
            sendable_seen += 1
            assert got == stripped, repr(v)
            assert got.isascii(), repr(v)
        else:
            # "" only for nothing, or for a value that cannot be encoded.
            assert not stripped or not stripped.isascii(), f"refused a sendable token {v!r}"
    assert sendable_seen > 10
    assert sendable_seen < len(values)

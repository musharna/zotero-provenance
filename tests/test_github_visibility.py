"""A credential may settle whether a repo exists. It may not manufacture absence.

0.39.0 corrected 204 rows that claimed the owner's own private PRs were dead,
using containment: a 404 whose immediate parent is also hidden is consistent with
absence, one whose parent is visible is not. That leaves repo ROOTS, whose parent
is a public profile page and therefore visible either way -- 17 rows in the live
index still asserting `gone` about repositories that are simply private.

The asymmetry below is the whole design. A token can prove PRESENCE (200: it
exists, we merely could not see it anonymously) and cannot prove ABSENCE (404:
this token cannot see it either, which is the same ambiguity with more confidence
behind it). So VISIBLE downgrades `gone` to `not_visible`, and nothing ever
promotes anything to `gone`.
"""

from __future__ import annotations

import httpx
import pytest

from zotero_capture.github_visibility import (
    UNKNOWN,
    VISIBLE,
    read_token,
    repo_slug,
    repo_visibility,
)


@pytest.mark.parametrize(
    "url,slug",
    [
        ("https://github.com/someone/private-repo", ("someone", "private-repo")),
        ("https://github.com/someone/private-repo/", ("someone", "private-repo")),
        # `.git` is a suffix of the clone URL, not part of the name.
        (
            "https://github.com/someone/other-repo.git",
            ("someone", "other-repo"),
        ),
        # Deeper paths are already discriminated by containment; asking about
        # them here would query a repo the URL does not name.
        ("https://github.com/someone/repo/pull/332", None),
        ("https://github.com/someone/repo/issues", None),
        # Not a repository at all.
        ("https://github.com/someone", None),
        ("https://github.com/settings/tokens", None),
        ("https://gist.github.com/someone/abc123", None),
        ("https://raw.githubusercontent.com/a/b", None),
        ("https://notgithub.com/a/b", None),
        # A host that merely CONTAINS github.com must not match -- this project
        # has shipped a substring where it meant a token three times.
        ("https://github.com.evil.test/a/b", None),
    ],
)
def test_repo_slug(url: str, slug) -> None:
    assert repo_slug(url) == slug


def _client(status: int, seen: list | None = None) -> httpx.Client:
    def handler(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((str(req.url), dict(req.headers)))
        return httpx.Response(status, json={})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_a_private_repo_that_exists_is_visible() -> None:
    """The finding: 17 rows call these dead links."""
    with _client(200) as c:
        assert repo_visibility(("someone", "private-repo"), client=c, token="t") == VISIBLE


def test_a_404_with_a_token_is_still_unknown_not_gone() -> None:
    """THE rule. A token that cannot see it either has not proved deletion, and
    a module that returned GONE here would rebuild the original defect with more
    confidence behind it. There is deliberately no GONE in this vocabulary."""
    with _client(404) as c:
        assert repo_visibility(("someone", "deleted"), client=c, token="t") == UNKNOWN


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_or_rate_limited_token_says_nothing_about_the_repo(
    status: int,
) -> None:
    """A bad credential is a fact about the credential. Reading it as evidence
    about the resource is the same error one layer along."""
    with _client(status) as c:
        assert repo_visibility(("a", "b"), client=c, token="t") == UNKNOWN


def test_without_a_token_nothing_is_asked_and_nothing_changes() -> None:
    """No token must mean "no answer", never a fallback guess -- and it must not
    spend a request finding that out."""
    seen: list = []
    with _client(200, seen) as c:
        assert repo_visibility(("a", "b"), client=c, token="") == UNKNOWN
    assert seen == [], "asked GitHub without a credential"


def test_the_token_is_sent_as_a_bearer_credential() -> None:
    seen: list = []
    with _client(200, seen) as c:
        repo_visibility(("a", "b"), client=c, token="SECRET")
    url, headers = seen[0]
    assert url == "https://api.github.com/repos/a/b"
    assert headers["authorization"] == "Bearer SECRET"


def test_only_existence_is_requested() -> None:
    """The privacy property, asserted rather than promised: the request is for
    repo METADATA and nothing reads content. A change that started fetching
    files would fail here."""
    seen: list = []
    with _client(200, seen) as c:
        repo_visibility(("a", "b"), client=c, token="t")
    assert len(seen) == 1
    url, _ = seen[0]
    assert url.endswith("/repos/a/b"), "asked for something other than existence"


def test_read_token_prefers_the_environment_and_returns_empty_when_absent() -> None:
    assert read_token({"GITHUB_TOKEN": "abc"}) == "abc"
    assert read_token({"GITHUB_TOKEN": "   "}) in ("", read_token({}))


# --- Deep review of this module (2026-12-15). Every test below was run
# against the unfixed module and seen to fail for the reason in its docstring;
# each holds a positive control, so a fix that answers by refusing everything
# fails it too.


@pytest.mark.parametrize(
    "url",
    [
        "https://[::1",  # the historical IPv6 truncation (#53)
        "https://github.com]/a/b",
        "https://[github.com/a/b",
    ],
)
def test_repo_slug_answers_none_for_an_authority_urlsplit_cannot_parse(url: str) -> None:
    """`urlsplit` RAISES "Invalid IPv6 URL" on an unbalanced bracket, and
    `repo_slug` called it bare: one such row among the `gone` rows raised out
    of `corroborate_github`'s candidate list and cost the whole run."""
    assert repo_slug(url) is None
    assert repo_slug("https://github.com/a/b") == ("a", "b")


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/../user",  # -> api.github.com/user: 200 for ANY token
        "https://github.com/../..",  # -> api.github.com/: 200
        "https://github.com/a/..",  # -> api.github.com/repos
        "https://github.com/./x",
        "https://github.com/a/.",
        "https://github.com/a/..git",  # "." once `.git` is stripped
        "https://github.com/a/...git",  # ".."
    ],
)
def test_a_dot_segment_is_not_a_repository_name(url: str) -> None:
    """GitHub reserves "." and ".." as names, and httpx resolves them as path
    segments: `github.com/../user` became a request for `/user`, the token's
    own account, which answers 200 -- so a dead link was "corroborated" by
    the requester's existence."""
    assert repo_slug(url) is None
    # Positive control: a leading dot is legal and common (`.github`).
    assert repo_slug("https://github.com/someone/.github") == ("someone", ".github")
    assert repo_slug("https://github.com/someone/a..b") == ("someone", "a..b")


def _only_repo_ab_exists_and_user_answers(seen: list) -> httpx.Client:
    """200 for /repos/a/b and for /user (any token's own account), else 404."""

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200 if req.url.path in ("/repos/a/b", "/user") else 404)

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    "slug",
    [("..", "user"), ("a", "b/../../../user"), ("a", "b?x=1"), ("a", ""), ("", "b"), ("a", "..")],
)
def test_repo_visibility_asks_only_about_the_repository_it_was_named(slug) -> None:
    """`repo_visibility` is public and built the API URL by interpolating
    whatever tuple it was handed: a slug that is not a name redirected the
    credential to another endpoint and read that endpoint's 200 as VISIBLE."""
    seen: list = []
    with _only_repo_ab_exists_and_user_answers(seen) as c:
        assert repo_visibility(slug, client=c, token="t") == UNKNOWN
        assert seen == [], f"asked {seen} for {slug!r}"
        assert repo_visibility(("a", "b"), client=c, token="t") == VISIBLE
    assert seen == ["/repos/a/b"]


@pytest.mark.parametrize(
    "exc",
    [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError, httpx.RemoteProtocolError],
)
def test_a_failed_request_raises_a_type_the_caller_reports_and_the_next_repo_is_asked(exc) -> None:
    """A request that could not be made is not a GitHub answer. Since master's
    corroborate_github review (merged here), the caller catches exactly
    `_COULD_NOT_ASK` per row and prints "could not ask", distinct from a 404's
    "unknown". So this module must RAISE the transport's own error -- swallowing
    it into UNKNOWN would hide that distinction -- and must not raise anything
    the caller does not catch."""
    import corroborate_github

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/repos/a/slow":
            raise exc("simulated", request=req)
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(exc) as info:
            repo_visibility(("a", "slow"), client=c, token="t")
        assert isinstance(info.value, corroborate_github._COULD_NOT_ASK)
        assert repo_visibility(("a", "b"), client=c, token="t") == VISIBLE


def test_the_real_client_s_dns_refusal_is_a_could_not_ask_error() -> None:
    """Drives the production builder, address guard included. When
    api.github.com does not resolve, the guard raises `UnsafeHostError` -- not
    an httpx error -- and the caller must be able to catch it as "could not
    ask"."""
    import ipaddress

    import corroborate_github
    from zotero_capture.title_fetcher import UnsafeHostError, build_fetch_client

    def no_dns(host: str):
        raise OSError("Temporary failure in name resolution")

    ok = httpx.MockTransport(lambda req: httpx.Response(200))
    with build_fetch_client(transport=ok, resolve=no_dns) as c:
        with pytest.raises(UnsafeHostError) as info:
            repo_visibility(("a", "b"), client=c, token="t")
    assert isinstance(info.value, corroborate_github._COULD_NOT_ASK)
    # Positive control: same builder, a public answer, and the guard lets it by.
    public = lambda host: [ipaddress.ip_address("140.82.112.6")]  # noqa: E731
    with build_fetch_client(transport=ok, resolve=public) as c:
        assert repo_visibility(("a", "b"), client=c, token="t") == VISIBLE


def _fake_gh(tmp_path, monkeypatch, script: str) -> None:
    """A real `gh` executable on PATH, so `read_token` runs a real subprocess."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text("#!/bin/sh\n" + script)
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))


def test_read_token_from_gh_that_prints_undecodable_bytes_is_empty(tmp_path, monkeypatch) -> None:
    """`read_token` promises a token or "". `gh` output that is not UTF-8
    raised UnicodeDecodeError -- caught by neither OSError nor
    SubprocessError -- out of the corroboration command before it began."""
    _fake_gh(tmp_path, monkeypatch, "printf '\\377 not utf-8\\n' >&2\nexit 1\n")
    assert read_token({}) == ""


def test_read_token_from_gh_whose_token_is_undecodable_is_empty(tmp_path, monkeypatch) -> None:
    _fake_gh(tmp_path, monkeypatch, "printf 'gho_\\377\\n'\n")
    assert read_token({}) == ""


def test_read_token_asks_gh_for_real_and_strips_its_newline(tmp_path, monkeypatch) -> None:
    """Positive control for the two above: the same real subprocess path,
    with a well-formed answer, still yields the token."""
    _fake_gh(tmp_path, monkeypatch, "printf 'gho_abc123\\n'\n")
    assert read_token({}) == "gho_abc123"
    assert read_token({"GITHUB_TOKEN": "  env_wins  "}) == "env_wins"


def test_read_token_is_empty_when_gh_refuses_or_is_missing(tmp_path, monkeypatch) -> None:
    _fake_gh(tmp_path, monkeypatch, "echo 'not logged in' >&2\nexit 1\n")
    assert read_token({}) == ""
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    assert read_token({}) == ""


@pytest.mark.parametrize("bad", ["ghp_abc\u200bdef", "ghp_ab\u00e9", "\u201cghp_abc\u201d"])
def test_a_token_that_cannot_be_sent_is_no_token(bad: str, tmp_path, monkeypatch, caplog) -> None:
    """A pasted token carrying a zero-width space reached `repo_visibility`,
    where encoding the Authorization header raised UnicodeEncodeError out of
    the first request. A value that cannot be sent is not a credential; it is
    reported, not used -- and not silently swapped for `gh`'s identity."""
    _fake_gh(tmp_path, monkeypatch, "printf 'gho_from_gh\\n'\n")
    with caplog.at_level("WARNING", logger="zotero_capture.github_visibility"):
        assert read_token({"GITHUB_TOKEN": bad}) == ""
    assert "GITHUB_TOKEN" in caplog.text, "refused without saying why"
    assert bad not in caplog.text, "a credential was written to the log"
    assert read_token({"GITHUB_TOKEN": "ghp_" + "A1_b" * 9}) == "ghp_" + "A1_b" * 9


def test_one_bad_row_does_not_cost_the_corroboration_run(tmp_path, monkeypatch) -> None:
    """The batch this module serves. Three `gone` rows: one whose URL `urlsplit`
    cannot parse, one whose request times out, one private repo that exists.
    Before the fix the first row raised out of the candidate list and nothing
    was asked at all; the run must instead downgrade the one it could settle
    and leave the other two exactly as they were."""
    import datetime
    import sqlite3

    import corroborate_github
    from zotero_capture.snapshot import GONE, NOT_VISIBLE
    from zotero_capture.sqlite_cache import init_db, insert_url, set_fetch_outcome

    for k, v in {
        "ZOTERO_API_KEY": "fake",
        "ZOTERO_LIBRARY_ID": "0",
        "ZOTERO_LIBRARY_TYPE": "user",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "FAKE0000",
    }.items():
        monkeypatch.setenv(k, v)
    db = tmp_path / "i.db"
    init_db(db)
    urls = ["https://[::1", "https://github.com/o/slow", "https://github.com/o/private"]
    for i, url in enumerate(urls):
        insert_url(db, url, f"K{i}", datetime.date(2026, 9, 1))
        set_fetch_outcome(db, url, outcome=GONE, at="T0", final_url=url)

    asked: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        asked.append(req.url.path)
        if req.url.path == "/repos/o/slow":
            raise httpx.ReadTimeout("simulated", request=req)
        return httpx.Response(200)

    monkeypatch.setattr(corroborate_github, "read_token", lambda: "t")
    monkeypatch.setattr(
        corroborate_github,
        "build_fetch_client",
        lambda **kw: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    rc = corroborate_github.main(
        ["--apply", "--db-path", str(db), "--sleep", "0"], clock=lambda: "T1"
    )
    assert rc == 0
    assert sorted(asked) == ["/repos/o/private", "/repos/o/slow"]
    conn = sqlite3.connect(db)
    with conn:
        got = dict(conn.execute("SELECT url_canonical, last_outcome FROM url_index"))
    conn.close()
    assert got == {
        "https://[::1": GONE,
        "https://github.com/o/slow": GONE,
        "https://github.com/o/private": NOT_VISIBLE,
    }


def test_repo_visibility_with_an_unsendable_token_answers_without_asking() -> None:
    """Called directly (not via `read_token`), a non-ASCII token raised
    UnicodeEncodeError out of building the request."""
    seen: list = []
    with _only_repo_ab_exists_and_user_answers(seen) as c:
        assert repo_visibility(("a", "b"), client=c, token="ghp_\u00e9") == UNKNOWN
        assert seen == []
        assert repo_visibility(("a", "b"), client=c, token="ghp_ok") == VISIBLE


def test_a_name_longer_than_github_allows_is_not_asked_about() -> None:
    """`_NAME` had no length bound. A 100,000-character "repo" became a slug,
    and building its request raised `httpx.InvalidURL` ("URL too long") --
    which is not an `httpx.HTTPError` -- out of `repo_visibility`. GitHub caps
    an owner at 39 characters and a repository at 100."""
    huge = "b" * 100_000
    assert repo_slug(f"https://github.com/a/{huge}") is None
    assert repo_slug(f"https://github.com/{'a' * 40}/b") is None
    assert repo_slug(f"https://github.com/a/{'b' * 101}") is None
    seen: list = []
    with _only_repo_ab_exists_and_user_answers(seen) as c:
        assert repo_visibility(("a", huge), client=c, token="t") == UNKNOWN
        assert seen == []
    # Positive control: names at the limits are names.
    o, r = "o" * 39, "r" * 100
    assert repo_slug(f"https://github.com/{o}/{r}.git") == (o, r)
    with _client(200) as c:
        assert repo_visibility((o, r), client=c, token="t") == VISIBLE

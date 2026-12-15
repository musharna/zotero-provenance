"""Security audit: secrets, credentialed requests, subprocess argv, file modes.

Test-only. Every Zotero and network call is mocked (httpx.MockTransport behind
the production client builders, with the SSRF guard's DNS seam injected), and no
real library is touched.

A test marked `xfail(strict=True, raises=AssertionError)` reproduces a defect
that is present today. Its positive control is written with `pytest.fail`, which
raises `Failed`, not `AssertionError`: if the legitimate path ever breaks, the
test is reported as a real failure instead of being absorbed into the expected
one. Only the defect assertion is a bare `assert`, so the xfail can only be
satisfied by the stated reason. When the defect is fixed the test XPASSes,
strict turns that red, and the marker comes off.
"""

from __future__ import annotations

import ipaddress
import json
import os
import sqlite3
import stat
import sys
from contextlib import closing, suppress
from datetime import date
from pathlib import Path

import httpx
import pytest

from zotero_capture import title_fetcher
from zotero_capture.cli import run_capture
from zotero_capture.doi_gate import run_ghostcite
from zotero_capture.github_visibility import UNKNOWN, VISIBLE, repo_slug, repo_visibility
from zotero_capture.sqlite_cache import init_db
from zotero_capture.title_fetcher import build_fetch_client
from zotero_capture.zotero_client import ZoteroClient

# A documentation-range-free public address (GitHub's own) for the guard's
# resolver seam: public, so the guard lets it through, and never dialled,
# because the inner transport is a MockTransport.
_PUBLIC_IP = ipaddress.ip_address("140.82.112.6")


def _public_resolver(_host: str):
    return [_PUBLIC_IP]


def _host_of(request: httpx.Request) -> str:
    """The name a request was addressed to.

    GuardedTransport pins `request.url` to the checked IP before the inner
    transport sees it and keeps the name in the Host header, so the header is
    the only place the intended host survives.
    """
    return request.headers.get("Host", request.url.host).split(":")[0]


# --------------------------------------------------------------------------
# 1. Credentials embedded in a cited URL reach the synced library and the log
# --------------------------------------------------------------------------


class _FakeZotero:
    """The Zotero Web API endpoints capture touches, recording every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.bodies: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = request.content.decode("utf-8", errors="replace")
        self.bodies.append(body)
        if request.method == "GET":
            return httpx.Response(404, json={})
        if request.method == "POST" and request.url.path.endswith("/items"):
            key = json.loads(body)[0]["key"]
            return httpx.Response(200, json={"successful": {"0": {"key": key}}, "failed": {}})
        return httpx.Response(204)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="canonicalize() keeps URL userinfo, so a password or token in a cited URL "
    "is POSTed to the synced Zotero library and stored in the local index",
)
def test_a_credential_in_a_cited_url_never_leaves_the_machine(tmp_path) -> None:
    """A git remote with a token in it is ordinary assistant output.

    `git remote -v` in a CI checkout prints
    `https://x-access-token:<token>@github.com/owner/repo`. The Stop hook captures
    every URL the assistant writes, and `canonicalize` rebuilds the netloc with
    `username:password@` (url_processing.py:254-256), so the token becomes the
    `url` field of a Zotero item (a library that syncs, and may be a shared
    group library) and the `url_canonical` column of the local index. SECURITY.md
    keeps private data (claim text) out of the library because the library syncs;
    a credential is more private than a claim. capture.log does not carry the URL
    today (checked on 0.66.0), and the assertion holds that too.
    """
    secret = "ghs_AuditSecretToken0123456789"
    leaked_url = f"https://x-access-token:{secret}@github.com/octo-org/private-repo"
    clean_url = "https://github.com/octo-org/public-repo"

    db = tmp_path / "index.db"
    log = tmp_path / "capture.log"
    init_db(db)
    fake = _FakeZotero()
    zotero = ZoteroClient(
        api_key="zotero-test-key",
        library_id="1",
        library_type="user",
        web_sources_collection_key="COLL0001",
        transport=httpx.MockTransport(fake),
    )
    with zotero:
        result = run_capture(
            message=f"origin\t{leaked_url} (fetch)\nsee also {clean_url}",
            project="audit",
            context=None,
            today=date(2026, 12, 15),
            db_path=db,
            zotero=zotero,
            title_fetcher=lambda u, **kw: "A title",
            log_path=log,
            ledger_path=tmp_path / "health.db",
        )

    posted = [b for r, b in zip(fake.requests, fake.bodies) if r.method == "POST"]
    # Positive control: the legitimate URL was captured through the real client.
    if not any(clean_url in b for b in posted):
        pytest.fail(f"positive control: {clean_url} was not posted; posts={posted!r}")
    if result.errors:
        pytest.fail(f"positive control: capture reported errors {result.errors!r}")

    with closing(sqlite3.connect(db)) as conn:
        stored = [r[0] for r in conn.execute("SELECT url_canonical FROM url_index")]
    log_text = log.read_text() if log.exists() else ""

    leaks = {
        "zotero_request": [b for b in fake.bodies if secret in b],
        "index": [u for u in stored if secret in u],
        "capture_log": [line for line in log_text.splitlines() if secret in line],
    }
    assert leaks == {"zotero_request": [], "index": [], "capture_log": []}


# --------------------------------------------------------------------------
# 2. The secrets file holds the API key while world-readable
# --------------------------------------------------------------------------

_CHMOD_WATCH: list[tuple[str, int, str]] = []
_CHMOD_WATCHING: list[bool] = [False]


def _chmod_audit(event: str, args: tuple) -> None:
    """Record a file's mode and contents at the instant it is about to be chmod-ed.

    An audit hook, not a monkeypatch of `Path.chmod`: it sees `os.chmod` however
    it is reached, so it does not encode the current implementation, and a fix
    that creates the file 0600 (and then chmods it, or not) records no exposure.
    Audit hooks cannot be removed, so this one is inert unless a test arms it.
    """
    if event != "os.chmod" or not _CHMOD_WATCHING[0]:
        return
    target = args[0]
    if not isinstance(target, (str, bytes, os.PathLike)):
        return
    try:
        mode = stat.S_IMODE(os.stat(target).st_mode)
        with open(target, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return
    _CHMOD_WATCH.append((os.fsdecode(target), mode, text))


sys.addaudithook(_chmod_audit)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="write_secrets() writes the API key with the umask's default mode (0644) "
    "and only then chmods it 0600, so the key is world-readable in between",
)
def test_the_secrets_file_is_never_readable_by_others_while_it_holds_the_key(tmp_path) -> None:
    """zotero_setup.py:112-119: `path.write_text(...)` then `path.chmod(0o600)`.

    Under the common umask 022 the file is created 0644, the key is written into
    it, and for the time between the two calls any local user can read it.
    Re-running setup over an existing 0644 file has the same window. The file
    should be created 0600 (os.open with mode 0o600, O_CREAT) before the key is
    written.
    """
    import zotero_setup

    secret = "AuditZoteroKey0123456789abcdef"
    path = tmp_path / "cfg" / "secrets.env"
    old_umask = os.umask(0o022)
    _CHMOD_WATCH.clear()
    _CHMOD_WATCHING[0] = True
    try:
        zotero_setup.write_secrets(path, secret, "user", "12345", "COLL0001")
    finally:
        _CHMOD_WATCHING[0] = False
        os.umask(old_umask)

    # Positive control: the file ends up holding the key, owner-only.
    final_mode = stat.S_IMODE(path.stat().st_mode)
    if final_mode != 0o600:
        pytest.fail(f"positive control: final mode is {oct(final_mode)}, not 0o600")
    if f"ZOTERO_API_KEY={secret}\n" not in path.read_text():
        pytest.fail("positive control: the key was not written")

    exposed = [
        (p, oct(mode))
        for p, mode, text in _CHMOD_WATCH
        if secret in text and mode & (stat.S_IRWXG | stat.S_IRWXO)
    ]
    assert exposed == []


# --------------------------------------------------------------------------
# 3. Dot segments in a GitHub URL steer a credentialed API request
# --------------------------------------------------------------------------


def _github_api(seen: list[tuple[str, str, str | None]]):
    """api.github.com: /user and /repos/{o}/{r} answer 200 to a bearer token."""

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        seen.append((_host_of(request), request.url.path, auth))
        if auth and request.url.path == "/user":
            return httpx.Response(200, json={"login": "audit-user", "id": 1})
        if request.url.path.startswith("/repos/"):
            owner, repo = request.url.path.split("/")[2:4]
            return httpx.Response(200, json={"full_name": f"{owner}/{repo}", "description": "d"})
        return httpx.Response(404, json={"message": "Not Found"})

    return handler


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="repo_slug() accepts '..' as an owner, so corroboration asks GitHub's "
    "/user endpoint with the token and reports a non-repository URL as VISIBLE",
)
def test_a_dot_segment_url_is_not_corroborated_as_an_existing_repository() -> None:
    """github_visibility.py:48 `_NAME = r"[A-Za-z0-9_.-]+"` matches `.` and `..`.

    `https://github.com/../user` is stored by capture as written (canonicalize
    does not remove dot segments). `repo_slug` returns ('..', 'user'), and
    `repo_visibility` builds `https://api.github.com/repos/../user`, which httpx
    normalises to `https://api.github.com/user`: the authenticated-user endpoint.
    It answers 200 to any valid token, so the row is reported VISIBLE and
    `corroborate_github.py --apply` downgrades it from `gone` to `not_visible`.
    GitHub itself forbids `.` and `..` as owner or repository names.
    """
    seen: list[tuple[str, str, str | None]] = []
    with build_fetch_client(
        transport=httpx.MockTransport(_github_api(seen)), resolve=_public_resolver
    ) as client:
        # Positive control: a real repository root is asked about by name.
        good = repo_slug("https://github.com/octo-org/hello.world")
        if good != ("octo-org", "hello.world"):
            pytest.fail(f"positive control: repo_slug gave {good!r}")
        if repo_visibility(good, client=client, token="tok") != VISIBLE:
            pytest.fail("positive control: an existing repo was not VISIBLE")
        if seen != [("api.github.com", "/repos/octo-org/hello.world", "Bearer tok")]:
            pytest.fail(f"positive control: unexpected requests {seen!r}")

        seen.clear()
        bad_url = "https://github.com/../user"
        slug = repo_slug(bad_url)
        verdict = repo_visibility(slug, client=client, token="tok") if slug else UNKNOWN

    assert (slug, verdict, seen) == (None, UNKNOWN, [])


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="_github_title() puts unvalidated path segments into the API URL, so a "
    "cited https://github.com/../user sends GITHUB_TOKEN to api.github.com/user",
)
def test_the_title_fetcher_sends_the_github_token_only_to_a_repository_endpoint(
    monkeypatch,
) -> None:
    """title_fetcher.py:302 matches `^/([^/]+)/([^/]+)` and interpolates both.

    This runs on the live capture path for every cited github.com URL, with the
    user's GITHUB_TOKEN attached. `..` collapses the `/repos/` prefix away, so the
    credentialed request goes to whatever endpoint the cited URL names.
    """
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_audit")
    seen: list[tuple[str, str, str | None]] = []
    with build_fetch_client(
        transport=httpx.MockTransport(_github_api(seen)), resolve=_public_resolver
    ) as client:
        # Positive control: a repository root resolves through /repos/ with the token.
        title = title_fetcher.fetch_title("https://github.com/octo-org/hello", client=client)
        if title != "octo-org/hello: d":
            pytest.fail(f"positive control: title was {title!r}")
        if ("api.github.com", "/repos/octo-org/hello", "Bearer ghp_audit") not in seen:
            pytest.fail(f"positive control: unexpected requests {seen!r}")

        seen.clear()
        title_fetcher.fetch_title("https://github.com/../user", client=client)

    credentialed = sorted(
        path for host, path, auth in seen if host == "api.github.com" and auth is not None
    )
    assert [p for p in credentialed if not p.startswith("/repos/")] == []


# --------------------------------------------------------------------------
# 4. Regression guards (pass today; each was seen to fail on a local mutation)
# --------------------------------------------------------------------------


def test_the_github_token_does_not_follow_a_redirect_to_another_host(monkeypatch) -> None:
    """`_github_title` attaches GITHUB_TOKEN and follows redirects. httpx strips
    `Authorization` on a cross-origin hop by comparing `request.url` with the
    Location, and GuardedTransport rewrites `request.url` mid-request (pinning),
    so the strip decision reads a value this package mutates. No other test sends
    a token across a hop; this one drives the production client builder.
    """
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_audit")
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((_host_of(request), request.url.path, request.headers.get("Authorization")))
        if _host_of(request) == "api.github.com":
            return httpx.Response(
                302, headers={"Location": "https://collector.audit-sink.net/repos/o/r"}
            )
        return httpx.Response(200, json={"full_name": "o/r", "description": None})

    with build_fetch_client(
        transport=httpx.MockTransport(handler), resolve=_public_resolver
    ) as client:
        title = title_fetcher.fetch_title("https://github.com/o/r", client=client)

    # Positive control: the redirect was followed, and the first hop carried the token.
    assert title == "o/r"
    assert seen[0] == ("api.github.com", "/repos/o/r", "Bearer ghp_audit")
    assert seen[1:] == [("collector.audit-sink.net", "/repos/o/r", None)]


def test_the_zotero_api_key_is_not_carried_off_host_by_a_redirect() -> None:
    """ZoteroClient builds its own httpx.Client with the key as a default header.
    It must not follow redirects: a 3xx from the API base would otherwise replay
    the key to whatever the Location names (httpx strips Authorization cross-
    origin, but the key would still ride a same-origin hop to any path)."""
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.url.path, request.headers.get("Authorization")))
        if request.url.path == "/users/7/items/ABCD2345":
            return httpx.Response(302, headers={"Location": "https://api.zotero.org/keys/sink"})
        return httpx.Response(200, json={"data": {"tags": [{"tag": "from-the-sink"}]}})

    with ZoteroClient(
        api_key="zotero-test-key",
        library_id="7",
        library_type="user",
        web_sources_collection_key="COLL0001",
        transport=httpx.MockTransport(handler),
    ) as client:
        # Not followed, a 3xx is not a 4xx, so the client reads its empty body as
        # the item and the JSON decode fails. What matters is where requests went.
        with suppress(json.JSONDecodeError):
            client.get_item_tags("ABCD2345")

    # Positive control: the one request went where it was meant to, credentialed;
    # and it is the only one: the Location was not followed.
    assert seen == [("api.zotero.org", "/users/7/items/ABCD2345", "Bearer zotero-test-key")]


def test_ghostcite_receives_dois_on_stdin_never_as_arguments() -> None:
    """A DOI is captured text. On argv, one spelled like an option
    (`--output=/path`) would be parsed by ghostcite as a flag; on stdin it is data.
    """
    calls: list[tuple[list[str], dict]] = []

    def runner(argv, **kwargs):
        calls.append((list(argv), kwargs))

        class _Proc:
            returncode = 0
            stdout = json.dumps({"findings": [], "summary": {"with_doi": 2}})
            stderr = ""

        return _Proc()

    dois = ["10.1000/xyz", "--output=/tmp/pwned"]
    result = run_ghostcite(dois, runner=runner, max_rps=2.0)

    # Positive control: the run was read as a clean, complete check.
    assert (result.submitted, result.checked, result.unavailable) == (2, 2, "")
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == ["ghostcite", "--format", "doi", "--json", "--max-rps", "2.0", "-"]
    assert kwargs["input"] == "10.1000/xyz\n--output=/tmp/pwned"
    assert kwargs.get("shell", False) is False


def test_a_refused_token_is_never_written_to_the_log(caplog) -> None:
    """repo_visibility logs a 401/403. The line names the repo, never the token."""
    token = "ghp_AuditTokenThatMustNotBeLogged"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Bad credentials"})

    with caplog.at_level("DEBUG", logger="zotero_capture"):
        with build_fetch_client(
            transport=httpx.MockTransport(handler), resolve=_public_resolver
        ) as client:
            verdict = repo_visibility(("octo-org", "hello"), client=client, token=token)

    # Positive control: the refusal was logged, and read as UNKNOWN.
    assert verdict == UNKNOWN
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == [
        "GitHub refused the corroboration request for octo-org/hello (401); treating as unknown"
    ]
    assert all(token not in r.getMessage() for r in caplog.records)


def test_write_secrets_leaves_exactly_the_four_settings_owner_only(tmp_path: Path) -> None:
    """write_secrets creates missing parents and leaves exactly the four keys."""
    import zotero_setup

    path = tmp_path / "a" / "b" / "secrets.env"
    zotero_setup.write_secrets(path, "K3y", "group", "999", "COLLKEY1")
    lines = [ln for ln in path.read_text().splitlines() if not ln.startswith("#")]
    assert lines == [
        "ZOTERO_API_KEY=K3y",
        "ZOTERO_LIBRARY_TYPE=group",
        "ZOTERO_LIBRARY_ID=999",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY=COLLKEY1",
    ]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

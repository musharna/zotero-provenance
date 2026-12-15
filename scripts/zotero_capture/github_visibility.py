"""Asking GitHub whether a repository exists, when anonymity cannot tell.

0.39.0 established that a GitHub 404 is a fact about THIS REQUESTER's view, not
about the resource: GitHub 404s a private repository on purpose, so "deleted" and
"you may not see this" are the same response. Containment discriminated the ones
whose immediate parent is itself a repo, but a repo ROOT's parent is a public
profile page, which is visible whether or not the repo is. For those there is no
credential-free discriminator, and 0.39.0 stopped rather than guess. The library
has since carried rows asserting that the owner's own private repositories are
dead links.

A credential settles it, and the design is shaped entirely by what a credential
may be used FOR here:

  * **Existence only.** This asks `/repos/{owner}/{repo}` and reads the status
    code. It never fetches, hashes, or stores private content. The only thing
    that changes is an outcome label on a URL the library already holds, so no
    private information enters the library that was not already in it.
  * **It may only DOWNGRADE.** A 200 means the repo exists and we simply could
    not see it anonymously, which is `not_visible` -- a fact about us. A 404 is
    NOT promoted to `gone`, even with a token: it means this token cannot see it
    either, which is exactly the ambiguity we started with. Manufacturing absence
    from a stronger failure to observe would rebuild the original defect with
    more confidence behind it.
  * **Opt-in, never the live path.** Capture and snapshot stay credential-free.
    This runs only when a person invokes the corroboration command.

The token is read at call time and never stored. `GITHUB_TOKEN` wins if set,
otherwise `gh auth token` is asked, and if neither is available every answer is
UNKNOWN -- which changes nothing, rather than falling back to a guess.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from collections.abc import Mapping
from typing import Any

import httpx

from .title_fetcher import UnsafeHostError
from .url_processing import split_url

logger = logging.getLogger(__name__)

# owner and repo as GitHub itself allows them. Deliberately not `[^/]+`: a
# fragment, a query, or a trailing `.git@sha` must not be swallowed into the
# name and then queried as if it were one.
_NAME = r"[A-Za-z0-9_.-]+"
_SLUG_RE = re.compile(rf"^/({_NAME})/({_NAME})/?$")
_NAME_RE = re.compile(_NAME)
# "." and ".." pass `_NAME` but are not names: GitHub reserves them, and httpx
# resolves them as path segments, so `/repos/../user` is a request for `/user`.
_DOT_SEGMENTS = frozenset({".", ".."})
# GitHub's own caps. Past them a string names nothing GitHub can hold, and an
# unbounded one fails to build as a request at all (httpx: "URL too long").
_OWNER_MAX = 39
_REPO_MAX = 100


def _is_name(part: object, limit: int = _REPO_MAX) -> bool:
    """Whether `part` can stand as an owner or repo in an API path unchanged."""
    return (
        isinstance(part, str)
        and len(part) <= limit
        and part not in _DOT_SEGMENTS
        and _NAME_RE.fullmatch(part) is not None
    )


def _is_sendable_token(token: str) -> bool:
    """Whether `token` can be encoded into an Authorization header at all.

    httpx encodes header values as ASCII, so a non-ASCII character -- a pasted
    zero-width space, a smart quote -- raises UnicodeEncodeError while the
    request is being built. Narrower checks (whitespace, control characters)
    are deliberately not made here: those values reach the transport as
    before, which refuses or GitHub answers 401, and either is UNKNOWN.
    """
    return token.isascii()


VISIBLE = "visible"  # exists; we could not see it anonymously
UNKNOWN = "unknown"  # this token cannot see it either, or we could not ask


def repo_slug(url: str) -> tuple[str, str] | None:
    """The owner/repo a URL names, or None when it does not name one.

    Only a repo ROOT. A deeper path is already discriminated by containment, and
    a URL that is merely hosted on github.com -- a gist, a raw file, an org
    profile -- is not a repository and must not be asked about as one.
    """
    # `urlsplit` raises on an unbalanced bracket; a URL whose authority cannot
    # be parsed names no repository.
    parts = split_url(url)
    if parts is None or parts.hostname not in ("github.com", "www.github.com"):
        return None
    m = _SLUG_RE.match(parts.path)
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    if repo.endswith(".git"):
        repo = repo[: -len(".git")]
    # "github.com/settings" style single-segment paths never reach here, but
    # reserved first segments do look like owners. None of these is a user.
    if owner.lower() in {"settings", "orgs", "sponsors", "features", "about"}:
        return None
    # After the strip: "..git" leaves ".", and "." is not a repository.
    if not _is_name(owner, _OWNER_MAX) or not _is_name(repo):
        return None
    return owner, repo


def read_token(env: Mapping[str, str] | None = None) -> str:
    """A token, or "" when there is none. Never cached, never written down.

    A value that cannot be sent as a credential at all (non-ASCII) is no token:
    it is reported and "" is returned. Such a `GITHUB_TOKEN` is NOT replaced
    by `gh`'s identity -- the person named a credential, and silently using a
    different one would be a guess.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    token = (source.get("GITHUB_TOKEN") or "").strip()
    if token:
        return _sendable_or_empty(token, "GITHUB_TOKEN")
    try:
        out = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.info("no GitHub token available (%s)", e)
        return ""
    if out.returncode != 0:
        # Decoded leniently: this is only ever logged, and a stray byte in an
        # error message must not turn "no token" into a crash.
        err = (out.stderr or b"").decode("utf-8", "replace").strip()
        logger.info("gh could not supply a token: %s", err[:120])
        return ""
    try:
        token = (out.stdout or b"").decode("utf-8").strip()
    except UnicodeDecodeError:
        logger.warning("gh printed a token that is not UTF-8; not using it")
        return ""
    return _sendable_or_empty(token, "gh auth token") if token else ""


def _sendable_or_empty(token: str, source: str) -> str:
    if _is_sendable_token(token):
        return token
    # The value itself is never logged: it is a credential, malformed or not.
    logger.warning(
        "%s holds a non-ASCII value, which cannot be sent as a credential; not using it",
        source,
    )
    return ""


def repo_visibility(slug: tuple[str, str], *, client: Any, token: str) -> str:
    """VISIBLE when the repo exists for this token, UNKNOWN otherwise.

    Two answers, not three, and the missing one is the point: there is no
    "GONE". A 404 here means this credential cannot see it, which is a fact
    about the credential. Reporting that as deletion is the very error this
    module exists to stop making.
    """
    if not token:
        return UNKNOWN
    if not _is_sendable_token(token):
        # Encoding the header would raise out of the request; no request can
        # be made with this value, so the answer is "could not ask".
        logger.warning("the token cannot be sent as a credential; treating as unknown")
        return UNKNOWN
    owner, repo = slug
    # The parts are interpolated into a path that carries the credential. One
    # that is not a name -- "..", "b/../../user", "b?x" -- would send the token
    # to another endpoint and read THAT endpoint's 200 as this repo's.
    if not _is_name(owner, _OWNER_MAX) or not _is_name(repo):
        logger.warning("not a repository name, not asked: %.120r", slug)
        return UNKNOWN
    try:
        resp = client.get(
            f"https://api.github.com/repos/{owner}/{repo}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    except (httpx.HTTPError, UnsafeHostError) as e:
        # "We could not ask" is UNKNOWN by this module's own vocabulary. Raised,
        # one slow request cost the caller every answer it had already
        # collected. `UnsafeHostError` is the production client's address
        # guard, which is how a DNS failure for api.github.com arrives.
        logger.warning(
            "could not ask GitHub about %s/%s (%s); treating as unknown",
            owner,
            repo,
            type(e).__name__,
        )
        return UNKNOWN
    if resp.status_code == 200:
        return VISIBLE
    if resp.status_code in (401, 403):
        # A bad or rate-limited token says nothing about the repository.
        logger.warning(
            "GitHub refused the corroboration request for %s/%s (%s); treating as unknown",
            owner,
            repo,
            resp.status_code,
        )
        return UNKNOWN
    return UNKNOWN

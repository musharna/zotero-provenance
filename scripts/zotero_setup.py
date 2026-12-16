#!/usr/bin/env python3
"""Interactive first-run setup: pick a library, ensure a collection, write secrets.

Ends with a real round-trip against the Zotero API (create -> read back -> delete)
so a green run means the credentials actually work, not merely that they parsed.
"""

from __future__ import annotations

import argparse
import os
import shlex
import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402

from zotero_capture import USER_AGENT  # noqa: E402
from zotero_capture.config import DEFAULT_SECRETS_FILE  # noqa: E402
from zotero_capture.zotero_client import ZoteroClient  # noqa: E402
from zotero_capture.logging_setup import configure_cli_logging  # noqa: E402

API_BASE = os.environ.get("ZOTERO_API_BASE", "https://api.zotero.org").rstrip("/")
DEFAULT_COLLECTION_NAME = "web-sources"
# Zotero's ceiling for `limit`; every listing here is read page by page under it.
PAGE_SIZE = 100


def _headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Zotero-API-Version": "3",
        "User-Agent": USER_AGENT,
    }


def key_info(api_key: str) -> dict:
    resp = httpx.get(f"{API_BASE}/keys/current", headers=_headers(api_key), timeout=15)
    if resp.status_code == 403:
        raise SystemExit("That API key was rejected by Zotero (403). Check the key.")
    resp.raise_for_status()
    return resp.json()


def _get_all(api_key: str, url: str) -> list[dict]:
    """Every row of a Zotero listing, not just its first page.

    Zotero returns at most `PAGE_SIZE` rows per request. Reading one page made
    the 101st collection invisible (so setup created a duplicate `web-sources`
    beside it) and the 101st group unselectable. A server that ignores `start`
    would repeat page one forever, so a repeated page stops setup instead.
    """
    rows: list[dict] = []
    previous: list[dict] | None = None
    while True:
        resp = httpx.get(
            url,
            headers=_headers(api_key),
            params={"limit": PAGE_SIZE, "start": len(rows)},
            timeout=15,
        )
        resp.raise_for_status()
        page = resp.json()
        if page and page == previous:
            raise SystemExit(
                f"{url} returned the same page twice; the server does not honour `start`."
            )
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
        previous = page


def list_groups(api_key: str, user_id: str) -> list[dict]:
    return _get_all(api_key, f"{API_BASE}/users/{user_id}/groups")


def find_or_create_collection(api_key: str, library_type: str, library_id: str, name: str) -> str:
    base = f"{API_BASE}/{library_type}s/{library_id}"
    for coll in _get_all(api_key, f"{base}/collections"):
        if coll["data"]["name"] == name:
            return coll["key"]
    resp = httpx.post(
        f"{base}/collections", headers=_headers(api_key), json=[{"name": name}], timeout=15
    )
    if resp.status_code >= 400:
        raise SystemExit(f"Could not create collection {name!r}: {resp.status_code} {resp.text}")
    body = resp.json()
    if not isinstance(body, dict):
        raise SystemExit(f"Could not create collection {name!r}: unexpected reply {body!r}")
    if body.get("failed"):
        raise SystemExit(f"Could not create collection {name!r}: {body['failed']}")
    # A 2xx with no created object is a refusal too; reading it as one used to
    # leak StopIteration or KeyError out of setup instead of this sentence.
    for created in (body.get("successful") or {}).values():
        if isinstance(created, dict) and created.get("key"):
            return created["key"]
    raise SystemExit(f"Could not create collection {name!r}: no collection in reply {body!r}")


def verify_round_trip(
    api_key: str, library_type: str, library_id: str, collection_key: str
) -> None:
    """Create a throwaway item, confirm it came back, then delete it."""
    probe_url = "https://example.invalid/zotero-provenance-setup-probe"
    with ZoteroClient(
        api_key=api_key,
        library_id=library_id,
        library_type=library_type,
        web_sources_collection_key=collection_key,
    ) as client:
        item_key = client.post_webpage_item(
            url_canonical=probe_url,
            title="zotero-provenance setup probe (safe to delete)",
            access_date=date.today().isoformat(),
            tags=["zotero-provenance:setup-probe"],
        )
        # The read-back is inside the try: if it raises, the probe still goes.
        # Outside it, a failed tag query left the probe in the user's library.
        try:
            found = client.query_by_tag("zotero-provenance:setup-probe")
            if not any(i["key"] == item_key for i in found):
                raise SystemExit(
                    "Setup probe was created but did not come back from a tag query — "
                    "the library is reachable for writes but not for reads. Stopping."
                )
        finally:
            client.delete_item(item_key)


def write_secrets(
    path: Path, api_key: str, library_type: str, library_id: str, collection_key: str
) -> None:
    """Write the credentials file the hooks `source` with bash, mode 0600 from birth.

    Every value is shell-quoted: the collection key and library id come from
    the server (`ZOTERO_API_BASE` may name any compatible one), and the file is
    executed by every hook. `shlex.quote` leaves a plain key, id or collection
    key unchanged, so the documented `KEY=value` lines are byte-identical.

    The file is written to a 0600 temp file beside the target and renamed over
    it. `write_text` then `chmod` put the key on disk at the umask's mode first,
    and truncated a working file before the new one was complete. A symlink at
    `path` is followed, so a dotfile-managed link stays a link.
    """
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    text = "# Written by zotero-provenance setup. Keep this file private.\n" + "".join(
        f"{name}={shlex.quote(value)}\n"
        for name, value in (
            ("ZOTERO_API_KEY", api_key),
            ("ZOTERO_LIBRARY_TYPE", library_type),
            ("ZOTERO_LIBRARY_ID", library_id),
            ("ZOTERO_WEBSOURCES_COLLECTION_KEY", collection_key),
        )
    )
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def choose_library(api_key: str, info: dict, requested: str | None) -> tuple[str, str]:
    user_id = str(info["userID"])
    groups = list_groups(api_key, user_id)
    options: list[tuple[str, str, str]] = [
        ("user", user_id, f"your personal library ({info.get('username', user_id)})")
    ]
    options.extend(("group", str(g["id"]), f"group: {g['data']['name']}") for g in groups)

    if requested:
        for lib_type, lib_id, _label in options:
            if requested in (lib_id, _label) or requested == f"{lib_type}:{lib_id}":
                return lib_type, lib_id
        raise SystemExit(f"--library {requested!r} did not match any accessible library.")

    if not sys.stdin.isatty():
        raise SystemExit(
            "Multiple libraries are available; re-run with --library <id> "
            "(non-interactive mode cannot prompt).\nAvailable: "
            + "; ".join(
                f"{i} = {label} [{lib_id}]" for i, (_t, lib_id, label) in enumerate(options, 1)
            )
        )

    print("\nWhich library should captured sources go into?")
    for i, (_t, lib_id, label) in enumerate(options, 1):
        print(f"  {i}. {label}  [{lib_id}]")
    while True:
        raw = input(f"Choice [1-{len(options)}]: ").strip()
        # isdecimal, not isdigit: "²" is a digit that int() cannot read.
        if raw.isdecimal() and 1 <= int(raw) <= len(options):
            lib_type, lib_id, _ = options[int(raw) - 1]
            return lib_type, lib_id
        print("Please enter one of the listed numbers.")


def main() -> int:
    configure_cli_logging()
    p = argparse.ArgumentParser(description="Set up zotero-provenance.")
    p.add_argument("--api-key", default=os.environ.get("ZOTERO_API_KEY"))
    p.add_argument("--library", default=None, help="library id to use, skipping the prompt")
    p.add_argument("--collection", default=DEFAULT_COLLECTION_NAME)
    # The hooks load ${ZOTERO_SECRETS_FILE:-default} (hooks/lib.sh); empty means unset there too.
    p.add_argument(
        "--secrets-file", default=os.environ.get("ZOTERO_SECRETS_FILE") or DEFAULT_SECRETS_FILE
    )
    p.add_argument("--no-verify", action="store_true", help="skip the live round-trip check")
    args = p.parse_args()

    api_key = args.api_key
    if not api_key:
        if not sys.stdin.isatty():
            raise SystemExit("No API key. Pass --api-key or set ZOTERO_API_KEY.")
        print("Create a key at https://www.zotero.org/settings/keys (needs library write access).")
        api_key = input("Zotero API key: ").strip()
    if not api_key:
        raise SystemExit("No API key given.")

    info = key_info(api_key)
    library_type, library_id = choose_library(api_key, info, args.library)
    collection_key = find_or_create_collection(api_key, library_type, library_id, args.collection)
    print(
        f"Using {library_type} library {library_id}, collection {args.collection} [{collection_key}]"
    )

    if not args.no_verify:
        print("Verifying with a live create/read/delete round-trip...")
        verify_round_trip(api_key, library_type, library_id, collection_key)
        print("Round-trip OK.")

    secrets_path = Path(args.secrets_file).expanduser()
    write_secrets(secrets_path, api_key, library_type, library_id, collection_key)
    print(f"Wrote {secrets_path} (mode 0600).")
    print("\nSetup complete. Sources cited in this project will be captured from the next turn.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

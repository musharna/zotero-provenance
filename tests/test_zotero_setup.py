"""zotero_setup.py: library choice, collection lookup, round-trip probe, secrets file.

Every Zotero call goes to `FakeZotero`, an in-process httpx.MockTransport. No
test here can reach the network or a real library: the module's API root is
pointed at `https://zotero.test`, and both the module-level `httpx.get/post`
and the `ZoteroClient` the probe opens are routed through the fake transport.

The secrets file has one real reader, `zp_load_secrets` in hooks/lib.sh, which
`source`s it with bash. The tests that care what the file MEANS drive that
reader rather than parsing the file in Python, because a Python parser would
encode our belief about bash and could not fail on it.
"""

from __future__ import annotations

import functools
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import zotero_setup  # noqa: E402
from zotero_capture.zotero_client import ZoteroClient, ZoteroError  # noqa: E402

BASE = "https://zotero.test"
USER_ID = 111
KEY_RE = re.compile(r"^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}\Z")
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="bash is the secrets file's only reader")


def _key(n: int) -> str:
    """A deterministic, valid Zotero key for the n-th object."""
    alphabet = "23456789ABCDEFGHIJKLMNPQRSTUVWXYZ"
    out = []
    for _ in range(8):
        n, r = divmod(n, len(alphabet))
        out.append(alphabet[r])
    return "".join(out)


class FakeZotero:
    """Enough of the Zotero v3 web API for setup, with paging that honours `start`."""

    def __init__(self, *, groups: int = 0, collections: list[str] | None = None):
        self.groups = [
            {"id": 5000 + i, "data": {"id": 5000 + i, "name": f"group-{i}"}} for i in range(groups)
        ]
        self.collections: dict[str, list[dict]] = {
            f"users/{USER_ID}": [
                {"key": _key(i), "data": {"key": _key(i), "name": name}}
                for i, name in enumerate(collections or [])
            ]
        }
        self.items: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.overrides: dict[tuple[str, str], httpx.Response] = {}
        self._next = 10_000
        self.transport = httpx.MockTransport(self.handle)

    # -- helpers ---------------------------------------------------------------
    def calls(self, method: str, path_re: str) -> list[httpx.Request]:
        return [
            r for r in self.requests if r.method == method and re.fullmatch(path_re, r.url.path)
        ]

    def _page(self, request: httpx.Request, rows: list) -> httpx.Response:
        q = parse_qs(request.url.query.decode())
        start = int(q.get("start", ["0"])[0])
        limit = int(q.get("limit", ["25"])[0])
        assert limit <= 100, "Zotero caps limit at 100"
        return httpx.Response(
            200, json=rows[start : start + limit], headers={"Total-Results": str(len(rows))}
        )

    def _new_key(self) -> str:
        self._next += 1
        return _key(self._next)

    # -- the API -----------------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "zotero.test", f"escaped the fake: {request.url}"
        path = request.url.path
        for (method, pattern), resp in self.overrides.items():
            if request.method == method and re.fullmatch(pattern, path):
                return resp
        if path == "/keys/current":
            return httpx.Response(200, json={"userID": USER_ID, "username": "alice"})
        if path == f"/users/{USER_ID}/groups":
            return self._page(request, self.groups)
        m = re.fullmatch(r"/((?:users|groups)/\d+)/collections", path)
        if m:
            colls = self.collections.setdefault(m.group(1), [])
            if request.method == "GET":
                return self._page(request, colls)
            (spec,) = json.loads(request.content)
            key = self._new_key()
            obj = {"key": key, "version": 1, "data": {"key": key, "name": spec["name"]}}
            colls.append(obj)
            return httpx.Response(
                200,
                json={
                    "successful": {"0": obj},
                    "success": {"0": key},
                    "unchanged": {},
                    "failed": {},
                },
            )
        m = re.fullmatch(r"/(?:users|groups)/\d+/items", path)
        if m and request.method == "POST":
            (spec,) = json.loads(request.content)
            key = spec["key"]
            self.items[key] = {"key": key, "version": 1, "data": {**spec, "version": 1}}
            return httpx.Response(
                200,
                json={
                    "successful": {"0": self.items[key]},
                    "success": {"0": key},
                    "unchanged": {},
                    "failed": {},
                },
            )
        if m and request.method == "GET":
            tag = parse_qs(request.url.query.decode()).get("tag", [None])[0]
            rows = [
                i for i in self.items.values() if any(t["tag"] == tag for t in i["data"]["tags"])
            ]
            return self._page(request, rows)
        m = re.fullmatch(r"/(?:users|groups)/\d+/items/(\w+)", path)
        if m:
            item = self.items.get(m.group(1))
            if item is None:
                return httpx.Response(404, text="Not found")
            if request.method == "GET":
                return httpx.Response(200, json=item, headers={"Last-Modified-Version": "1"})
            if request.method == "DELETE":
                del self.items[m.group(1)]
                return httpx.Response(204)
        return httpx.Response(501, text=f"fake has no route for {request.method} {path}")


@pytest.fixture
def fake(monkeypatch) -> FakeZotero:
    server = FakeZotero()
    _install(monkeypatch, server)
    return server


def _install(monkeypatch, server: FakeZotero) -> None:
    monkeypatch.setattr(zotero_setup, "API_BASE", BASE)
    monkeypatch.setenv("ZOTERO_API_BASE", BASE)

    def _via(method):
        def call(url, **kw):
            kw.pop("timeout", None)
            with httpx.Client(transport=server.transport) as c:
                return c.request(method, url, **kw)

        return call

    monkeypatch.setattr(zotero_setup.httpx, "get", _via("GET"))
    monkeypatch.setattr(zotero_setup.httpx, "post", _via("POST"))
    monkeypatch.setattr(
        zotero_setup, "ZoteroClient", functools.partial(ZoteroClient, transport=server.transport)
    )


def _source_with_bash(path: Path, cwd: Path, extra_env: dict[str, str] | None = None) -> dict:
    """What the hooks see: run lib.sh's real loader against `path` and dump ZOTERO_*."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ZOTERO_")}
    env.update(extra_env or {})
    env.setdefault("ZOTERO_SECRETS_FILE", str(path))
    script = (
        f'. "{ROOT}/hooks/lib.sh"; zp_load_secrets; '
        "python3 -c 'import json,os; print(json.dumps({k: v for k, v in os.environ.items() "
        'if k.startswith("ZOTERO_") and k != "ZOTERO_SECRETS_FILE"}))\''
    )
    proc = subprocess.run(
        [BASH, "-c", script], cwd=cwd, env=env, capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# =============================================================================
# Defect 1: the round-trip probe leaked into the user's library when the read-back failed.
# =============================================================================


def test_probe_is_deleted_even_when_the_read_back_query_fails(fake):
    """The docstring: create, confirm, THEN DELETE. A failing tag query skipped the delete.

    `query_by_tag` ran outside the try/finally, so a 5xx on the read-back raised
    with the probe already created: a junk item left in the user's real library.
    """
    fake.overrides[("GET", r"/users/\d+/items")] = httpx.Response(503, text="busy")
    with pytest.raises(ZoteroError, match="503"):
        zotero_setup.verify_round_trip("k", "user", str(USER_ID), "AAAAAAAA")
    assert fake.calls("POST", r"/users/\d+/items"), "the probe was never created"
    assert fake.calls("DELETE", r"/users/\d+/items/\w+"), "the probe was left behind"
    assert fake.items == {}


def test_probe_round_trip_succeeds_and_leaves_nothing(fake):
    """Positive control: the legitimate path creates, reads back and deletes exactly once."""
    assert zotero_setup.verify_round_trip("k", "user", str(USER_ID), "AAAAAAAA") is None
    assert len(fake.calls("POST", r"/users/\d+/items")) == 1
    assert len(fake.calls("DELETE", r"/users/\d+/items/\w+")) == 1
    assert fake.items == {}


def test_probe_that_does_not_come_back_stops_setup_and_is_still_deleted(fake):
    fake.overrides[("GET", r"/users/\d+/items")] = httpx.Response(200, json=[])
    with pytest.raises(SystemExit, match="did not come back"):
        zotero_setup.verify_round_trip("k", "user", str(USER_ID), "AAAAAAAA")
    assert fake.items == {}


# =============================================================================
# Defect 2: lists were read one page deep, so the 101st collection or group was invisible.
# =============================================================================


def test_existing_collection_past_the_first_page_is_found_not_duplicated(monkeypatch):
    """A library with >100 collections got a SECOND `web-sources` on every setup run."""
    names = [f"c{i:03d}" for i in range(150)]
    names[120] = "web-sources"
    server = FakeZotero(collections=names)
    _install(monkeypatch, server)
    key = zotero_setup.find_or_create_collection("k", "user", str(USER_ID), "web-sources")
    assert key == _key(120)
    assert not server.calls("POST", r"/users/\d+/collections"), "a duplicate was created"


def test_collection_on_the_first_page_is_found(monkeypatch):
    """Positive control for the paging fix: the old, one-page case still resolves."""
    server = FakeZotero(collections=["a", "web-sources", "b"])
    _install(monkeypatch, server)
    assert zotero_setup.find_or_create_collection("k", "user", str(USER_ID), "web-sources") == _key(
        1
    )
    assert not server.calls("POST", r"/users/\d+/collections")


def test_group_past_the_first_page_can_be_chosen(monkeypatch):
    """`--library` named a group the key can reach, and setup said it matched nothing."""
    server = FakeZotero(groups=130)
    _install(monkeypatch, server)
    info = zotero_setup.key_info("k")
    assert zotero_setup.choose_library("k", info, "group:5125") == ("group", "5125")
    assert zotero_setup.choose_library("k", info, "5001") == ("group", "5001")
    with pytest.raises(SystemExit, match="did not match"):
        zotero_setup.choose_library("k", info, "group:5130")


def test_a_server_that_ignores_start_cannot_loop_setup_forever(monkeypatch):
    """Paging must not trust `start` blindly: a server that ignores it repeats page one."""
    server = FakeZotero(collections=[f"c{i}" for i in range(100)])
    _install(monkeypatch, server)
    rows = server.collections[f"users/{USER_ID}"]
    server.overrides[("GET", r"/users/\d+/collections")] = httpx.Response(200, json=rows)
    with pytest.raises(SystemExit, match="start"):
        zotero_setup.find_or_create_collection("k", "user", str(USER_ID), "web-sources")
    assert len(server.calls("GET", r"/users/\d+/collections")) == 2


# =============================================================================
# Defect 3: a create answered with no successful entry leaked StopIteration / KeyError.
# =============================================================================


@pytest.mark.parametrize(
    "body",
    [
        {"successful": {}, "success": {}, "unchanged": {}, "failed": {}},
        {"success": {}, "unchanged": {}, "failed": {}},
        {"successful": {"0": {"data": {}}}, "failed": {}},
        [],
    ],
    ids=["empty-successful", "no-successful", "entry-without-key", "not-an-object"],
)
def test_create_without_a_successful_entry_stops_with_a_sentence(fake, body):
    fake.overrides[("POST", r"/users/\d+/collections")] = httpx.Response(200, json=body)
    with pytest.raises(SystemExit) as exc:
        zotero_setup.find_or_create_collection("k", "user", str(USER_ID), "web-sources")
    assert "Could not create collection 'web-sources'" in str(exc.value.code)


def test_create_with_a_successful_entry_returns_its_key(fake):
    """Positive control for defect 3, on the same fake."""
    key = zotero_setup.find_or_create_collection("k", "user", str(USER_ID), "web-sources")
    assert KEY_RE.match(key)
    assert [c["data"]["name"] for c in fake.collections[f"users/{USER_ID}"]] == ["web-sources"]


def test_create_refused_by_status_or_failed_entry_stops(fake):
    fake.overrides[("POST", r"/users/\d+/collections")] = httpx.Response(403, text="Write denied")
    with pytest.raises(SystemExit, match="403 Write denied"):
        zotero_setup.find_or_create_collection("k", "user", str(USER_ID), "x")
    fake.overrides[("POST", r"/users/\d+/collections")] = httpx.Response(
        200, json={"successful": {}, "failed": {"0": {"code": 400, "message": "bad"}}}
    )
    with pytest.raises(SystemExit, match="bad"):
        zotero_setup.find_or_create_collection("k", "user", str(USER_ID), "x")


# =============================================================================
# Defect 4: values were written unquoted into a file bash `source`s.
# =============================================================================


@needs_bash
def test_a_hostile_value_is_data_to_bash_not_code(tmp_path):
    """The collection key comes from the server (ZOTERO_API_BASE may be any
    compatible one) and lands in a file every hook `source`s. Unquoted, a key of
    `X;touch PWNED` ran `touch PWNED` on every hook fire."""
    secrets = tmp_path / "secrets.env"
    hostile = "ABCD2345;touch PWNED"
    zotero_setup.write_secrets(secrets, "k3y", "user", str(USER_ID), hostile)
    seen = _source_with_bash(secrets, cwd=tmp_path)
    assert not (tmp_path / "PWNED").exists(), "the secrets file executed a server-chosen command"
    assert seen["ZOTERO_WEBSOURCES_COLLECTION_KEY"] == hostile


@needs_bash
def test_ordinary_values_round_trip_and_keep_the_documented_format(tmp_path):
    """Positive control: a real key, id and collection key read back exactly, and the
    file is byte-for-byte the KEY=value lines users have been hand-editing."""
    secrets = tmp_path / "secrets.env"
    zotero_setup.write_secrets(secrets, "AbC123xyz", "group", "5001", "ABCD2345")
    assert secrets.read_text().splitlines()[1:] == [
        "ZOTERO_API_KEY=AbC123xyz",
        "ZOTERO_LIBRARY_TYPE=group",
        "ZOTERO_LIBRARY_ID=5001",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY=ABCD2345",
    ]
    seen = _source_with_bash(secrets, cwd=tmp_path)
    assert seen == {
        "ZOTERO_API_KEY": "AbC123xyz",
        "ZOTERO_LIBRARY_TYPE": "group",
        "ZOTERO_LIBRARY_ID": "5001",
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": "ABCD2345",
    }


# =============================================================================
# Defect 5: the key sat in a umask-mode file until a later chmod.
# =============================================================================


def test_the_key_is_never_on_disk_in_a_file_others_can_read(tmp_path, monkeypatch):
    """write_text() created the file at 0666 & ~umask WITH the key in it, and only
    then chmod'ed it to 0600. Anything that stops the chmod (a signal, an
    EPERM on the mount) left the key world-readable. Simulated here by making
    every chmod fail: correct code never relies on one."""
    secrets = tmp_path / "cfg" / "secrets.env"

    def no_chmod(*a, **k):
        raise PermissionError("chmod interrupted")

    old = os.umask(0o022)
    try:
        monkeypatch.setattr(os, "chmod", no_chmod)
        monkeypatch.setattr(os, "fchmod", no_chmod)
        try:
            zotero_setup.write_secrets(secrets, "SECRETKEY", "user", "1", "ABCD2345")
        except PermissionError:
            pass
    finally:
        os.umask(old)
    if secrets.exists() and "SECRETKEY" in secrets.read_text():
        mode = stat.S_IMODE(secrets.stat().st_mode)
        assert mode & 0o077 == 0, f"key on disk at mode {oct(mode)}"
    # Positive control: with chmod still unavailable, the write completed.
    assert "ZOTERO_API_KEY=SECRETKEY" in secrets.read_text()


def test_rewriting_an_existing_world_readable_file_leaves_it_0600(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("ZOTERO_API_KEY=old\n")
    secrets.chmod(0o644)
    zotero_setup.write_secrets(secrets, "new", "user", "1", "ABCD2345")
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600
    assert "ZOTERO_API_KEY=new" in secrets.read_text()
    assert [p.name for p in tmp_path.iterdir()] == ["secrets.env"], "a temp file was left"


def test_a_failed_write_keeps_the_old_file_and_leaves_no_temp_file(tmp_path, monkeypatch):
    """A re-run that dies mid-write must not destroy a working configuration."""
    secrets = tmp_path / "secrets.env"
    secrets.write_text("ZOTERO_API_KEY=old\n")

    def full_disk(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", full_disk)
    with pytest.raises(OSError, match="No space"):
        zotero_setup.write_secrets(secrets, "new", "user", "1", "ABCD2345")
    assert secrets.read_text() == "ZOTERO_API_KEY=old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["secrets.env"]


def test_a_symlinked_secrets_file_is_written_through_not_replaced(tmp_path):
    """Dotfile managers symlink this path; the link must survive a re-run."""
    real = tmp_path / "dotfiles" / "zotero.env"
    real.parent.mkdir()
    real.write_text("old\n")
    link = tmp_path / "secrets.env"
    link.symlink_to(real)
    zotero_setup.write_secrets(link, "new", "user", "1", "ABCD2345")
    assert link.is_symlink()
    assert "ZOTERO_API_KEY=new" in real.read_text()
    assert stat.S_IMODE(real.stat().st_mode) == 0o600


# =============================================================================
# Defect 6: setup ignored ZOTERO_SECRETS_FILE, the path the hooks read.
# =============================================================================


def _run_main(monkeypatch, argv: list[str], *, tty: bool = False, inputs=()) -> int:
    monkeypatch.setattr(sys, "argv", ["zotero_setup.py", *argv])
    monkeypatch.setattr(zotero_setup, "configure_cli_logging", lambda: None)
    monkeypatch.setattr(sys, "stdin", _Stdin(tty))
    answers = iter(inputs)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    return zotero_setup.main()


class _Stdin(io.StringIO):
    def __init__(self, tty: bool):
        super().__init__("")
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@needs_bash
def test_setup_writes_where_the_hooks_read_when_zotero_secrets_file_is_set(
    fake, tmp_path, monkeypatch
):
    """README: ZOTERO_SECRETS_FILE is the 'alternate credentials file'. The hooks
    load it; setup wrote to ~/.config/... regardless, so the hooks never saw it."""
    home = tmp_path / "home"
    home.mkdir()
    alt = tmp_path / "alt" / "zp.env"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ZOTERO_SECRETS_FILE", str(alt))
    assert _run_main(monkeypatch, ["--api-key", "k3y", "--library", str(USER_ID)]) == 0
    assert alt.exists(), "setup did not write the file the hooks read"
    assert not (home / ".config").exists()
    seen = _source_with_bash(alt, cwd=tmp_path, extra_env={"HOME": str(home)})
    assert seen["ZOTERO_API_KEY"] == "k3y"
    assert seen["ZOTERO_LIBRARY_ID"] == str(USER_ID)


@needs_bash
@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_setup_writes_the_default_path_when_zotero_secrets_file_is_unset_or_empty(
    fake, tmp_path, monkeypatch, value
):
    """Positive control, with bash's `${VAR:-default}` meaning of empty."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    if value is None:
        monkeypatch.delenv("ZOTERO_SECRETS_FILE", raising=False)
    else:
        monkeypatch.setenv("ZOTERO_SECRETS_FILE", value)
    assert _run_main(monkeypatch, ["--api-key", "k3y", "--library", str(USER_ID)]) == 0
    default = home / ".config" / "zotero-provenance" / "secrets.env"
    assert default.exists()
    env = {"HOME": str(home)}
    if value is not None:
        env["ZOTERO_SECRETS_FILE"] = value
    seen = _source_with_bash(default, cwd=tmp_path, extra_env=env)
    assert seen["ZOTERO_API_KEY"] == "k3y"


def test_an_explicit_secrets_file_flag_beats_the_environment(fake, tmp_path, monkeypatch):
    flag = tmp_path / "flag.env"
    monkeypatch.setenv("ZOTERO_SECRETS_FILE", str(tmp_path / "env.env"))
    _run_main(monkeypatch, ["--api-key", "k", "--library", "111", "--secrets-file", str(flag)])
    assert flag.exists() and not (tmp_path / "env.env").exists()


# =============================================================================
# Defect 7: a non-ASCII digit at the library prompt crashed setup.
# =============================================================================


@pytest.mark.parametrize("typed", ["²", "①", "¹"])
def test_a_digit_int_cannot_read_reprompts_instead_of_crashing(fake, monkeypatch, typed):
    """str.isdigit() is True for superscripts and circled digits; int() raises on them."""
    monkeypatch.setattr(sys, "stdin", _Stdin(True))
    answers = iter([typed, "1"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    info = zotero_setup.key_info("k")
    assert zotero_setup.choose_library("k", info, None) == ("user", str(USER_ID))


def test_a_decimal_digit_from_another_script_is_accepted(monkeypatch):
    """Positive control: int() reads Arabic-Indic and full-width digits, so they stay valid."""
    server = FakeZotero(groups=1)
    _install(monkeypatch, server)
    monkeypatch.setattr(sys, "stdin", _Stdin(True))
    answers = iter(["٢"])  # ARABIC-INDIC DIGIT TWO
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    info = zotero_setup.key_info("k")
    assert zotero_setup.choose_library("k", info, None) == ("group", "5000")


# =============================================================================
# Invariants, table-driven (hypothesis is not a dev dependency of this repo).
# =============================================================================

HOSTILE_VALUES = [
    "plain",
    "",
    " leading and trailing ",
    "it's",
    'say "hi"',
    "$HOME",
    "${HOME}",
    "$(touch PWNED)",
    "`touch PWNED`",
    "a;touch PWNED",
    "a&&touch PWNED",
    "a|touch PWNED",
    "a\ntouch PWNED",
    "a\rb",
    "~",
    "~root",
    "a=b=c",
    "#not a comment",
    "a #b",
    "\\",
    "trailing\\",
    "*",
    "?[a]",
    "!!",
    "{a,b}",
    "\t",
    "ünïcödé ✓ 引用",
    "‮RTL",
    "x" * 10_000,
]


@needs_bash
@pytest.mark.parametrize("value", HOSTILE_VALUES, ids=range(len(HOSTILE_VALUES)))
def test_every_value_reads_back_from_bash_exactly_and_runs_nothing(tmp_path, value):
    """For any value (NUL aside: no file bash reads can hold one), what the hooks
    load is what setup wrote, the file is 0600, and sourcing it has no side effect."""
    secrets = tmp_path / "secrets.env"
    zotero_setup.write_secrets(secrets, value, "user", value, value)
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600
    seen = _source_with_bash(secrets, cwd=tmp_path)
    assert seen == {
        "ZOTERO_API_KEY": value,
        "ZOTERO_LIBRARY_TYPE": "user",
        "ZOTERO_LIBRARY_ID": value,
        "ZOTERO_WEBSOURCES_COLLECTION_KEY": value,
    }
    assert sorted(p.name for p in tmp_path.iterdir()) == ["secrets.env"]


@pytest.mark.parametrize("value", ["AbCdEf0123456789xyzABCDE", "12345678", "ABCD2345", "user"])
def test_a_real_zotero_value_is_written_verbatim(tmp_path, value):
    """The format users hand-edit is unchanged for every shape Zotero actually issues."""
    secrets = tmp_path / "secrets.env"
    zotero_setup.write_secrets(secrets, value, "user", value, value)
    assert f"ZOTERO_API_KEY={value}\n" in secrets.read_text()


PAGING_SIZES = [0, 1, 99, 100, 101, 199, 200, 201, 350]


@pytest.mark.parametrize("n", PAGING_SIZES)
@pytest.mark.parametrize("where", ["absent", "first", "page-end", "page-start", "last"])
def test_find_or_create_is_idempotent_at_every_page_boundary(monkeypatch, n, where):
    """Present anywhere -> its key, no create. Absent -> exactly one create, and a
    second run finds that one. Every page is read and none twice."""
    names = [f"c{i}" for i in range(n)]
    pos = {"first": 0, "page-end": 99, "page-start": 100, "last": n - 1}.get(where)
    if pos is not None and 0 <= pos < n:
        names[pos] = "web-sources"
    else:
        pos = None
    server = FakeZotero(collections=names)
    _install(monkeypatch, server)
    first = zotero_setup.find_or_create_collection("k", "user", str(USER_ID), "web-sources")
    posts = server.calls("POST", r"/users/\d+/collections")
    if pos is None:
        assert len(posts) == 1
    else:
        assert first == _key(pos) and not posts
    starts = [
        int(parse_qs(r.url.query.decode())["start"][0])
        for r in server.calls("GET", r"/users/\d+/collections")
    ]
    # One request per full page, plus the short (possibly empty) page that ends it.
    assert starts == list(range(0, (n // 100) * 100 + 1, 100))
    assert len(starts) == len(set(starts))
    again = zotero_setup.find_or_create_collection("k", "user", str(USER_ID), "web-sources")
    assert again == first
    assert len(server.calls("POST", r"/users/\d+/collections")) == len(posts)
    names_now = [c["data"]["name"] for c in server.collections[f"users/{USER_ID}"]]
    assert names_now.count("web-sources") == 1


@pytest.mark.parametrize("n", [0, 1, 100, 101, 250])
def test_every_reachable_library_is_selectable_by_each_documented_spelling(monkeypatch, n):
    server = FakeZotero(groups=n)
    _install(monkeypatch, server)
    info = zotero_setup.key_info("k")
    choose = functools.partial(zotero_setup.choose_library, "k", info)
    for spelling in (str(USER_ID), f"user:{USER_ID}", "your personal library (alice)"):
        assert choose(spelling) == ("user", str(USER_ID))
    for g in server.groups:
        gid = str(g["id"])
        for spelling in (gid, f"group:{gid}", f"group: {g['data']['name']}"):
            assert choose(spelling) == ("group", gid)
    for bad in ("999999", "group:999999", f"group:{USER_ID}", f"user:{5000 + n}", "nope"):
        with pytest.raises(SystemExit, match="did not match"):
            choose(bad)


@pytest.mark.parametrize(
    "typed, expected",
    [
        (["1"], ("user", str(USER_ID))),
        (["2"], ("group", "5000")),
        (["  3  "], ("group", "5001")),
        (["0", "4", "-1", "", "x", "1.0", "²", "3"], ("group", "5001")),
        (["٣"], ("group", "5001")),
    ],
)
def test_the_prompt_returns_the_listed_choice_and_rejects_everything_else(
    monkeypatch, capsys, typed, expected
):
    server = FakeZotero(groups=2)
    _install(monkeypatch, server)
    monkeypatch.setattr(sys, "stdin", _Stdin(True))
    answers = iter(typed)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    info = zotero_setup.key_info("k")
    assert zotero_setup.choose_library("k", info, None) == expected
    out = capsys.readouterr().out
    assert out.count("Please enter one of the listed numbers.") == len(typed) - 1
    assert "1. your personal library (alice)  [111]" in out


# =============================================================================
# The remaining paths: key check, non-interactive refusal, main().
# =============================================================================


def test_a_rejected_key_stops_with_a_sentence_and_a_server_error_raises(fake):
    fake.overrides[("GET", "/keys/current")] = httpx.Response(403, text="Forbidden")
    with pytest.raises(SystemExit, match="rejected by Zotero"):
        zotero_setup.key_info("bad")
    fake.overrides[("GET", "/keys/current")] = httpx.Response(500, text="oops")
    with pytest.raises(httpx.HTTPStatusError):
        zotero_setup.key_info("k")
    del fake.overrides[("GET", "/keys/current")]
    assert zotero_setup.key_info("k")["userID"] == USER_ID


def test_the_key_is_sent_as_a_bearer_header_never_in_the_url(fake):
    zotero_setup.key_info("s3cret")
    zotero_setup.find_or_create_collection("s3cret", "user", str(USER_ID), "web-sources")
    assert fake.requests
    for r in fake.requests:
        assert r.headers["Authorization"] == "Bearer s3cret"
        assert "s3cret" not in str(r.url)


def test_non_interactive_without_library_lists_the_choices(fake, monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(False))
    info = zotero_setup.key_info("k")
    with pytest.raises(SystemExit) as exc:
        zotero_setup.choose_library("k", info, None)
    assert "re-run with --library" in exc.value.code
    assert "1 = your personal library (alice) [111]" in exc.value.code


def test_main_end_to_end_verifies_then_writes(fake, tmp_path, monkeypatch, capsys):
    secrets = tmp_path / "s.env"
    rc = _run_main(
        monkeypatch, ["--api-key", "k", "--secrets-file", str(secrets)], tty=True, inputs=["1"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Round-trip OK." in out and f"Wrote {secrets} (mode 0600)." in out
    assert len(fake.calls("DELETE", r"/users/\d+/items/\w+")) == 1 and fake.items == {}
    coll = fake.collections[f"users/{USER_ID}"]
    assert [c["data"]["name"] for c in coll] == ["web-sources"]
    assert f"ZOTERO_WEBSOURCES_COLLECTION_KEY={coll[0]['key']}\n" in secrets.read_text()


def test_main_no_verify_skips_the_probe(fake, tmp_path, monkeypatch):
    secrets = tmp_path / "s.env"
    _run_main(
        monkeypatch,
        [
            "--api-key",
            "k",
            "--library",
            "111",
            "--no-verify",
            "--collection",
            "mine",
            "--secrets-file",
            str(secrets),
        ],
    )
    assert not fake.calls("POST", r"/users/\d+/items")
    assert secrets.exists()


def test_main_does_not_write_secrets_when_the_probe_fails(fake, tmp_path, monkeypatch):
    secrets = tmp_path / "s.env"
    fake.overrides[("GET", r"/users/\d+/items")] = httpx.Response(200, json=[])
    with pytest.raises(SystemExit, match="did not come back"):
        _run_main(
            monkeypatch, ["--api-key", "k", "--library", "111", "--secrets-file", str(secrets)]
        )
    assert not secrets.exists()


def test_main_asks_for_the_key_on_a_terminal(fake, tmp_path, monkeypatch):
    monkeypatch.delenv("ZOTERO_API_KEY", raising=False)
    secrets = tmp_path / "s.env"
    _run_main(
        monkeypatch,
        ["--library", "111", "--no-verify", "--secrets-file", str(secrets)],
        tty=True,
        inputs=["  typed-key  "],
    )
    assert "ZOTERO_API_KEY=typed-key\n" in secrets.read_text()
    assert fake.requests[0].headers["Authorization"] == "Bearer typed-key"


def test_main_takes_the_key_from_the_environment(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("ZOTERO_API_KEY", "envkey")
    secrets = tmp_path / "s.env"
    _run_main(monkeypatch, ["--library", "111", "--no-verify", "--secrets-file", str(secrets)])
    assert "ZOTERO_API_KEY=envkey\n" in secrets.read_text()


@pytest.mark.parametrize(
    "tty, inputs, message",
    [
        (False, [], "No API key. Pass --api-key"),
        (True, ["   "], "No API key given."),
    ],
)
def test_main_without_a_key_stops_before_any_request(fake, monkeypatch, tty, inputs, message):
    monkeypatch.delenv("ZOTERO_API_KEY", raising=False)
    with pytest.raises(SystemExit, match=message):
        _run_main(monkeypatch, [], tty=tty, inputs=inputs)
    assert fake.requests == []


def test_the_script_runs_as_a_program(tmp_path):
    """Real execution of the entry point: --help, and the no-key refusal, which
    stops before any request so the subprocess never touches the network."""
    from conftest import clean_env

    env = clean_env(tmp_path / "state")
    env["ZOTERO_API_BASE"] = BASE
    script = str(ROOT / "scripts" / "zotero_setup.py")
    ok = subprocess.run(
        [sys.executable, script, "--help"],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    assert ok.returncode == 0 and "--secrets-file" in ok.stdout
    refused = subprocess.run(
        [sys.executable, script],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    assert refused.returncode == 1
    assert "No API key. Pass --api-key or set ZOTERO_API_KEY." in refused.stderr

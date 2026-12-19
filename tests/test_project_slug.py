"""Project-slug derivation — the tag that says which project cited a source."""

from __future__ import annotations

from zotero_capture.project_slug import derive_slug

HOME_ENV = {"HOME": "/home/someone"}


def test_explicit_override_wins_over_everything(tmp_path):
    env = {**HOME_ENV, "ZOTERO_CAPTURE_PROJECT": "chosen"}
    assert derive_slug(tmp_path, env=env) == "chosen"


def test_first_segment_under_home():
    assert derive_slug("/home/someone/agrigen", env=HOME_ENV) == "agrigen"


def test_nested_path_collapses_to_top_level_project():
    assert derive_slug("/home/someone/agrigen/backend/api", env=HOME_ENV) == "agrigen"


def test_home_itself_is_the_fallback_slug():
    assert derive_slug("/home/someone", env=HOME_ENV) == "home"


def test_extra_roots_are_honoured():
    env = {**HOME_ENV, "ZOTERO_CAPTURE_PROJECT_ROOTS": "/mnt/c/Users/someone"}
    assert derive_slug("/mnt/c/Users/someone/antgame/wt/x", env=env) == "antgame"


def test_git_root_beats_home_segment(tmp_path):
    """A repo checked out at ~/code/thing must tag as 'thing', not 'code'."""
    repo = tmp_path / "code" / "thing"
    (repo / ".git").mkdir(parents=True)
    nested = repo / "src" / "deep"
    nested.mkdir(parents=True)
    assert derive_slug(nested, env={"HOME": str(tmp_path)}) == "thing"


def test_git_worktree_file_counts_as_a_repo(tmp_path):
    """`git worktree` writes .git as a FILE, not a directory."""
    repo = tmp_path / "wt-checkout"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n")
    assert derive_slug(repo, env={"HOME": str(tmp_path)}) == "wt-checkout"


def test_unrecognised_path_uses_basename():
    assert derive_slug("/srv/data/scratchpad", env=HOME_ENV) == "scratchpad"


def test_empty_cwd_falls_back():
    assert derive_slug("", env=HOME_ENV) == "home"
    assert derive_slug(None, env=HOME_ENV) == "home"


def test_a_path_the_filesystem_cannot_hold_is_not_a_crash(tmp_path):
    """Issue #14: `Path.exists()` re-raises every errno but four, so probing for
    `.git` under a component longer than NAME_MAX raised ENAMETOOLONG out of the
    hook. A path that cannot exist has no `.git` beneath it; the answer is "not a
    repository here", not an exception."""
    too_long = "/" + "a" * 300 + "/project"
    assert derive_slug(too_long, env=HOME_ENV) == "project"

    # Not a regression test: a NUL never raised here (`Path.exists` already
    # returned False for it on 3.10 and 3.13, checked). Kept so the swap to
    # `os.path.exists` is held to the same answer.
    assert derive_slug("/srv/a\x00b", env=HOME_ENV) == "a\x00b"

    # Positive control: the probe still finds a real repository.
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    (tmp_path / "repo" / "sub").mkdir()
    assert derive_slug(tmp_path / "repo" / "sub", env=HOME_ENV) == "repo"


def test_a_tilde_root_without_a_home_in_the_mapping_is_not_the_process_home(tmp_path, monkeypatch):
    """The mapping is the whole environment: with no HOME in it, `~/code` in
    ZOTERO_CAPTURE_PROJECT_ROOTS does not borrow the process HOME."""
    monkeypatch.setenv("HOME", str(tmp_path))
    cwd = tmp_path / "code" / "proj" / "deep"
    cwd.mkdir(parents=True)
    # Positive control: the same root spelled absolutely gives the project.
    assert derive_slug(cwd, env={"ZOTERO_CAPTURE_PROJECT_ROOTS": str(tmp_path / "code")}) == "proj"

    assert derive_slug(cwd, env={"ZOTERO_CAPTURE_PROJECT_ROOTS": "~/code"}) == "deep"


def test_a_relative_dot_dot_cwd_is_named_after_the_repo_it_resolves_into(tmp_path, monkeypatch):
    """A relative cwd is probed from the process cwd; it is named from there too,
    not after its own ".." component."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    (repo / "x").mkdir()
    monkeypatch.chdir(repo / "sub")
    # Positive control: the same directory spelled absolutely is the repo.
    assert derive_slug(repo / "x", env=HOME_ENV) == "repo"

    assert derive_slug("../x", env=HOME_ENV) == "repo"

"""Every strict xfail in tests/ can fail only on the defect it documents.

`xfail(strict=True)` with no `raises=` records ANY exception as the known bug,
and `raises=AssertionError` records any failed `assert`, the positive controls
in the same body included. Both were all over the audit suites: a regression in
the path a test calls healthy came back XFAIL, a pass. In one case it already
had: a positive control that pinned the old order of `unfinished_operations`
failed for weeks inside an xfail whose defect had been fixed.

The rule this file holds:

* every `pytest.mark.xfail` is `strict=True, raises=KnownDefect`;
* every test it marks wraps the statement that reproduces the defect, and only
  that statement, in `known_defect(...)` (conftest.py), which re-raises that
  statement's failure as KnownDefect. Nothing else in the body can raise it.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import textwrap
from pathlib import Path

from conftest import KnownDefect, known_defect

import pytest

TESTS = Path(__file__).resolve().parent


def _is_xfail(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and ast.unparse(node) == "pytest.mark.xfail"


def problems(source: str, name: str = "<src>") -> list[str]:
    """What breaks the rule in one test module's source, as `name:line: why`."""
    tree = ast.parse(source)
    found: list[str] = []
    # Where each xfail call sits: a test (its decorators or body) or a helper
    # that builds `pytest.param(..., marks=xfail)` for a test's parametrize.
    owners: dict[int, ast.FunctionDef] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for node in ast.walk(fn):
                owners.setdefault(id(node), fn)
    funcs = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
    marked: set[str] = set()

    for node in ast.walk(tree):
        if _is_xfail(node):
            parent_call = next(
                (c for c in ast.walk(tree) if isinstance(c, ast.Call) and c.func is node),
                None,
            )
            if parent_call is None:
                found.append(
                    f"{name}:{node.lineno}: bare pytest.mark.xfail; call it with "
                    "strict=True, raises=KnownDefect"
                )
                continue
            kw = {k.arg: ast.unparse(k.value) for k in parent_call.keywords}
            if kw.get("strict") != "True":
                found.append(f"{name}:{node.lineno}: xfail without strict=True")
            if kw.get("raises") != "KnownDefect":
                found.append(
                    f"{name}:{node.lineno}: xfail raises={kw.get('raises')}, not KnownDefect; "
                    "any failure of that type in the body, a positive control's included, "
                    "would be recorded as the known bug"
                )
            owner = owners.get(id(node))
            if owner is None:
                found.append(f"{name}:{node.lineno}: xfail outside any function")
            elif owner.name.startswith("test_"):
                marked.add(owner.name)
            else:
                # A param helper: every test whose decorators call it is marked.
                users = [
                    f.name
                    for f in funcs
                    if f.name.startswith("test_")
                    and any(
                        isinstance(c, ast.Call) and ast.unparse(c.func) == owner.name
                        for d in f.decorator_list
                        for c in ast.walk(d)
                    )
                ]
                if not users:
                    found.append(f"{name}:{node.lineno}: xfail in {owner.name}, used by no test")
                marked.update(users)

    for fn in funcs:
        if fn.name in marked and not any(
            isinstance(c, ast.Call) and ast.unparse(c.func) == "known_defect"
            for stmt in fn.body
            for c in ast.walk(stmt)
        ):
            found.append(
                f"{name}:{fn.lineno}: {fn.name} is a strict xfail with no known_defect(...) "
                "block, so nothing in it can raise KnownDefect"
            )
    return found


def test_every_xfail_in_the_suite_pins_its_defect() -> None:
    modules = sorted(TESTS.glob("test_*.py"))
    # Positive control: the walk reaches the suites that hold the xfails.
    assert len(modules) > 50
    found = [p for m in modules for p in problems(m.read_text(), m.name)]
    assert found == [], "\n".join(found)


GOOD = textwrap.dedent(
    """
    import pytest
    from conftest import KnownDefect, known_defect

    def _bug(raw):
        return pytest.param(raw, marks=pytest.mark.xfail(strict=True, raises=KnownDefect, reason="r"))

    @pytest.mark.xfail(strict=True, raises=KnownDefect, reason="r")
    def test_a():
        assert 1 == 1
        with known_defect():
            assert 1 == 2

    @pytest.mark.parametrize("raw", [_bug("x"), "ok"])
    def test_b(raw):
        with known_defect(ValueError):
            int(raw)
    """
)


@pytest.mark.parametrize(
    ("old", "new", "why"),
    [
        (
            'strict=True, raises=KnownDefect, reason="r")\ndef test_a',
            'strict=True, reason="r")\ndef test_a',
            "raises=None",
        ),
        (
            'strict=True, raises=KnownDefect, reason="r")\ndef test_a',
            'strict=True, raises=AssertionError, reason="r")\ndef test_a',
            "raises=AssertionError",
        ),
        (
            'strict=True, raises=KnownDefect, reason="r")\ndef test_a',
            'raises=KnownDefect, reason="r")\ndef test_a',
            "without strict=True",
        ),
        (
            "    with known_defect():\n        assert 1 == 2\n",
            "    assert 1 == 2\n",
            "test_a is a strict xfail with no known_defect",
        ),
        (
            "    with known_defect(ValueError):\n        int(raw)\n",
            "    int(raw)\n",
            "test_b is a strict xfail with no known_defect",
        ),
        ('@pytest.mark.parametrize("raw", [_bug("x"), "ok"])\n', "", "used by no test"),
    ],
    ids=[
        "no-raises",
        "bare-assertion-error",
        "not-strict",
        "no-wrap",
        "no-wrap-via-param-helper",
        "orphan-helper",
    ],
)
def test_the_checker_names_each_way_to_break_the_rule(old: str, new: str, why: str) -> None:
    # Positive control: the well-formed module passes.
    assert problems(GOOD) == []
    assert GOOD.count(old) == 1, old
    bad = problems(GOOD.replace(old, new))
    assert any(why in p for p in bad), bad


def test_known_defect_converts_only_the_wrapped_statements_named_failure() -> None:
    with pytest.raises(KnownDefect, match="AssertionError"):
        with known_defect():
            assert 1 == 2
    with pytest.raises(KnownDefect, match="ValueError"):
        with known_defect(ValueError):
            int("x")
    # Another type passes through unchanged, and a clean statement raises nothing.
    with pytest.raises(TypeError):
        with known_defect(ValueError):
            int(None)  # type: ignore[arg-type]
    with known_defect():
        assert 1 == 1


def test_pytest_records_a_broken_positive_control_as_a_failure(tmp_path: Path) -> None:
    """The point of the rule, through pytest's own xfail handling: the defect is
    XFAIL, a positive control failing in the same body is FAILED. Under the old
    `raises=AssertionError` the second was XFAIL too."""
    module = tmp_path / "test_synthetic.py"
    module.write_text(
        textwrap.dedent(
            f"""
            import sys
            sys.path.insert(0, {str(TESTS)!r})
            import pytest
            from conftest import KnownDefect, known_defect

            @pytest.mark.xfail(strict=True, raises=KnownDefect, reason="r")
            def test_defect_only():
                assert 1 == 1  # positive control holds
                with known_defect():
                    assert 1 == 2  # the documented defect

            @pytest.mark.xfail(strict=True, raises=KnownDefect, reason="r")
            def test_positive_control_broken():
                assert 1 == 3  # positive control regressed
                with known_defect():
                    assert 1 == 2

            @pytest.mark.xfail(strict=True, raises=AssertionError, reason="r")
            def test_old_marker_hides_it():
                assert 1 == 3
                assert 1 == 2
            """
        )
    )
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rfx", "-p", "no:cacheprovider", str(module)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=120,
    )
    out = run.stdout
    assert "XFAIL test_synthetic.py::test_defect_only" in out, out
    assert "FAILED test_synthetic.py::test_positive_control_broken" in out, out
    assert "XFAIL test_synthetic.py::test_old_marker_hides_it" in out, out
    assert run.returncode == 1, out

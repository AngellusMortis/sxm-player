"""Checks that keep the test suite in one style."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).parent
MODULES = sorted(TESTS_DIR.rglob("*.py"))

# a module-level function, plain or async
FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def _fixture_decorator(function: FunctionNode) -> ast.expr | None:
    for decorator in function.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute) and target.attr == "fixture":
            return decorator
    return None


def _registered_name(decorator: ast.expr) -> str | None:
    if not isinstance(decorator, ast.Call):
        return None
    for keyword in decorator.keywords:
        value = keyword.value
        if (
            keyword.arg == "name"
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            return value.value
    return None


def _has_test_docstring(function: FunctionNode) -> bool:
    docstring = ast.get_docstring(function, clean=False)
    return (
        docstring is not None
        and "\n" not in docstring
        and docstring.startswith("Test ")
        and docstring.endswith(".")
    )


def _style_problems(module: Path) -> list[str]:
    problems: list[str] = []
    for node in ast.parse(module.read_text()).body:
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            problems.append(f"{node.name}: a test is a function, not a class")
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue

        if node.name.startswith("test_") and not _has_test_docstring(node):
            problems.append(f'{node.name}: needs a one-line """Test ....""" docstring')

        decorator = _fixture_decorator(node)
        if decorator is None:
            continue
        registered = _registered_name(decorator)
        if registered is None or node.name != f"{registered}_fixture":
            problems.append(
                f"{node.name}: a fixture is `<name>_fixture`, "
                'registered with name="<name>"'
            )
    return problems


@pytest.mark.parametrize(
    "module", MODULES, ids=[str(module.relative_to(TESTS_DIR)) for module in MODULES]
)
def test_module_style(module: Path) -> None:
    """Test a test module following the style of the suite."""
    assert _style_problems(module) == []

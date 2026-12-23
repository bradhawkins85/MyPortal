"""Whole-app checks for two mistakes that only show up when a line runs."""

from __future__ import annotations

import ast
import io
import sys
import tokenize
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FILES = [ROOT / "manage.py", *sorted((ROOT / "app").rglob("*.py"))]
SCOPES = (
    ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef,
    ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
)


def _own_nodes(function: ast.AST):
    """The nodes of a function, without those of scopes inside it."""

    waiting = list(ast.iter_child_nodes(function))
    while waiting:
        node = waiting.pop()
        yield node
        if not isinstance(node, SCOPES):
            waiting.extend(ast.iter_child_nodes(node))


def _bound_names(node: ast.AST) -> list[str]:
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return [(alias.asname or alias.name).split(".")[0] for alias in node.names]
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        return [node.id]
    return []


def hidden_names(source: str) -> list[tuple[str, int]]:
    """Module names a function uses above the line where it makes its own."""

    tree = ast.parse(source)
    shared = {name for node in tree.body for name in _bound_names(node)}
    found = []
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        nodes = list(_own_nodes(function))
        declared = {name for node in nodes if isinstance(node, (ast.Global, ast.Nonlocal)) for name in node.names}
        first_bound: dict[str, int] = {}
        for node in nodes:
            for name in _bound_names(node):
                first_bound[name] = min(first_bound.get(name, node.lineno), node.lineno)
        arguments = {argument.arg for argument in ast.walk(function.args) if isinstance(argument, ast.arg)}
        for node in nodes:
            if (
                isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and node.id in shared - declared - arguments
                and node.lineno < first_bound.get(node.id, 0)
            ):
                found.append((node.id, node.lineno))
    return found


def test_the_check_finds_a_name_hidden_by_a_later_import():
    source = "import json\ndef f(x):\n    if x:\n        return json.dumps(x)\n    import json\n    return json\n"
    assert hidden_names(source) == [("json", 4)]


def test_no_function_uses_a_module_name_before_replacing_it():
    problems = [
        f"{path.relative_to(ROOT)}:{line} {name}"
        for path in FILES
        for name, line in hidden_names(path.read_text(encoding="utf-8"))
    ]
    assert problems == []


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Older versions refuse these files themselves")
def test_f_strings_work_on_python_3_11():
    problems = []
    for path in FILES:
        inside: list[str] = []
        for token in tokenize.generate_tokens(io.StringIO(path.read_text(encoding="utf-8")).readline):
            name = tokenize.tok_name[token.type]
            if name == "FSTRING_START":
                quote = token.string.lstrip("rRfFbBuU")
                if inside and quote == inside[-1]:
                    problems.append(f"{path.relative_to(ROOT)}:{token.start[0]}")
                inside.append(quote)
            elif name == "FSTRING_END":
                inside.pop()
            elif inside and name == "STRING":
                quote = token.string.lstrip("rRfFbBuU")[: len(inside[-1])]
                if "\\" in token.string or quote == inside[-1]:
                    problems.append(f"{path.relative_to(ROOT)}:{token.start[0]}")
    assert problems == []

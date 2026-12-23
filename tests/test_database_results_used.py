"""``db.execute`` returns nothing, so no code may use its result.

A new row's id comes from ``db.execute_returning_lastrowid`` and a row count
from ``db.execute_rowcount``. Tests that replace ``db.execute`` with a mock
hide the mistake, because the mock returns whatever it is told to.
"""

from __future__ import annotations

import ast
from pathlib import Path

from app.core.database import Database, db

ROOT = Path(__file__).resolve().parents[1]
_NO_RESULT = {"execute", "execute_many"}


def _problems(source: str) -> list[str]:
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    problems = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "db"):
            continue
        if not hasattr(db, node.attr) and node.attr not in Database.__annotations__:
            problems.append(f"line {node.lineno}: db.{node.attr} does not exist")
        call = parents.get(node)
        if node.attr in _NO_RESULT and isinstance(call, ast.Call) and call.func is node:
            user = parents[call]
            if isinstance(user, ast.Await):
                user = parents[user]
            if not isinstance(user, ast.Expr):
                problems.append(f"line {node.lineno}: db.{node.attr} returns nothing")
    return problems


def test_the_check_finds_the_mistake() -> None:
    assert _problems("async def f():\n    row_id = await db.execute('x')") == ["line 2: db.execute returns nothing"]
    assert _problems("async def f():\n    return bool(await db.execute('x'))") == ["line 2: db.execute returns nothing"]
    assert _problems("async def f():\n    await db.execute_insert('x')") == ["line 2: db.execute_insert does not exist"]
    assert _problems("async def f():\n    await db.execute('x')\n    return await db.execute_rowcount('x')") == []


def test_no_code_uses_a_result_the_database_does_not_give() -> None:
    found = {}
    for folder in ("app", "scripts"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if "app.core.database import" in source and (problems := _problems(source)):
                found[str(path.relative_to(ROOT))] = problems

    assert found == {}

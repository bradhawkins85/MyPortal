"""Keeps stored secrets out of report results.

Results are redacted by column name (see :mod:`app.services.reporting`), so a
secret is only hidden while its column keeps that name. The checks here refuse
queries that would give a secret another name, test it, or sort by it.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Mapping

# Columns whose names match contain secrets and must never be returned.
SENSITIVE_COLUMN_PATTERN = re.compile(
    r"(?<![a-zA-Z])(password[s]?|passwd|secret[s]?|token[s]?|api[_\-]?key[s]?|totp|otp[s]?|credential[s]?|private[_\-]?key[s]?|encrypted)(?![a-zA-Z])",
    re.IGNORECASE,
)

# Facts about a secret rather than the secret itself, such as
# ``client_secret_expires_at``, ``api_key_id`` and AI ``input_tokens``.
_NOT_SECRET_PATTERN = re.compile(
    r"(?:_(?:id|at|count|version|revision|type|estimated|up)|(?:^|_)tokens)$", re.IGNORECASE
)

_TOKEN_PATTERNS = {
    dialect: re.compile(
        rf"""
        (?P<string>'(?:[^'{escape}]|''{backslash})*')
      | (?P<double>"(?:[^"{escape}]|""{backslash})*")
      | (?P<quoted>`(?:[^`]|``)*`)
      | (?P<comment>/\*|\#|--(?=\s|$))
      | (?P<word>[^\W\d][\w$]*|\d[\w$]*)
      | (?P<space>\s+)
      | (?P<symbol>.)
        """,
        re.VERBOSE | re.DOTALL,
    )
    for dialect, escape, backslash in (("mysql", r"\\", r"|\\."), ("sqlite", "", ""))
}

_SET_OPERATORS = {"UNION", "INTERSECT", "EXCEPT"}
# A subquery after one of these is a table, so its columns keep their names.
_BEFORE_TABLE_SUBQUERY = {"FROM", "JOIN", "AS", "EXISTS", "ALL", ","} | _SET_OPERATORS


class UnreadableQueryError(ValueError):
    """The query's quotes or comments do not add up."""


def is_secret_name(name: str) -> bool:
    return bool(SENSITIVE_COLUMN_PATTERN.search(name)) and not _NOT_SECRET_PATTERN.search(name)


def _tokenise(sql: str, *, sqlite: bool) -> list[tuple[str, str]]:
    """Split ``sql`` into ``(kind, text)`` pairs, leaving out string contents.

    Kinds are ``name`` (quoted identifiers), ``word`` (keywords and plain
    identifiers), ``string`` and ``symbol``.
    """
    tokens: list[tuple[str, str]] = []
    for match in _TOKEN_PATTERNS["sqlite" if sqlite else "mysql"].finditer(sql):
        kind, text = str(match.lastgroup), match.group()
        if kind == "space":
            continue
        # Comments were removed before this point, so one that is left means
        # the quotes were read differently from how the database reads them.
        if kind == "comment" or (kind == "symbol" and text in "'\"`"):
            raise UnreadableQueryError("Check the quotes and comments in this query.")
        if kind == "quoted" or (kind == "double" and sqlite):
            tokens.append(("name", _normalise(text[1:-1])))
        elif kind == "word":
            tokens.append(("word", _normalise(text)))
        elif kind in {"string", "double"}:
            tokens.append(("string", ""))
        else:
            tokens.append(("symbol", text))
    return tokens


def _normalise(name: str) -> str:
    # The database ignores case and some look-alike characters in names.
    return unicodedata.normalize("NFKC", name).casefold()


def _text(tokens: list[tuple[str, str]], index: int) -> str:
    """Return a keyword or symbol in upper case, or nothing for quoted text."""
    if not 0 <= index < len(tokens):
        return ""
    kind, text = tokens[index]
    return text.upper() if kind in {"word", "symbol"} else ""


def keywords(sql: str, *, sqlite: bool) -> str:
    """Return the query's words outside strings and quoted names, upper-cased."""
    tokens = _tokenise(sql, sqlite=sqlite)
    return " ".join(_text(tokens, index) for index in range(len(tokens)))


def _changes_names_by_position(tokens: list[tuple[str, str]]) -> bool:
    """Return whether any part of the query can rename columns it does not name.

    ``UNION`` takes names from its first half, ``t(a, b) AS (…)`` lists its own,
    and a subquery compared with a row has none.
    """
    for index in range(len(tokens)):
        text = _text(tokens, index)
        if text in _SET_OPERATORS:
            return True
        if text != "(":
            continue
        if _text(tokens, index + 1) in {"SELECT", "WITH"}:
            if index and _text(tokens, index - 1) not in _BEFORE_TABLE_SUBQUERY:
                return True
            continue
        # ``name (a, b) AS (`` or ``) AS name (a, b)``
        end = index + 1
        while end < len(tokens) and (tokens[end][0] in {"word", "name"} or _text(tokens, end) == ","):
            end += 1
        if _text(tokens, end) != ")" or end == index + 1:
            continue
        if _text(tokens, end + 1) == "AS" and _text(tokens, end + 2) == "(":
            return True
        if _text(tokens, index - 2) == ")" or (
            _text(tokens, index - 2) == "AS" and _text(tokens, index - 3) == ")"
        ):
            return True
    return False


def find_exposed_secret(sql: str, *, sqlite: bool) -> str | None:
    """Return a secret column the query uses in a way that could reveal it.

    Selecting the column under its own name is fine, as the result is
    redacted, and so is testing whether it is empty with ``IS NULL``.
    """
    tokens = _tokenise(sql, sqlite=sqlite)
    renamed = _changes_names_by_position(tokens)
    depth = 0
    for index, (kind, name) in enumerate(tokens):
        if kind == "symbol":
            depth += {"(": 1, ")": -1}.get(name, 0)
            continue
        if kind == "string" or not is_secret_name(name) or _text(tokens, index + 1) == ".":
            continue
        # The name given to a result, which is then redacted.
        if _text(tokens, index - 1) == "AS":
            continue
        if _text(tokens, index + 1) == "IS":
            continue
        before = index - 1
        if _text(tokens, before) == ".":
            before -= 2
        listed = _text(tokens, before) in {"SELECT", "DISTINCT", ","}
        if (
            listed
            and depth == 0
            and not renamed
            and _text(tokens, index + 1) in {",", "FROM"}
            and _in_select_list(tokens, index)
        ):
            continue
        return name
    return None


def _in_select_list(tokens: list[tuple[str, str]], index: int) -> bool:
    """Return whether an item at the top level comes before that query's FROM."""
    depth = 0
    for position in range(index - 1, -1, -1):
        text = _text(tokens, position)
        depth += {")": 1, "(": -1}.get(text, 0)
        if depth == 0 and text in {"SELECT", "FROM", "ORDER", "GROUP"}:
            return text == "SELECT"
    return False


def tables_exposed_by_wildcard(
    sql: str, columns: Iterable[Mapping[str, object]], *, sqlite: bool
) -> str | None:
    """Return a table whose secrets ``*`` would copy under other names.

    ``columns`` holds ``table_name`` and ``column_name`` for the whole database.
    """
    names = {text for kind, text in _tokenise(sql, sqlite=sqlite) if kind in {"word", "name"}}
    for column in columns:
        table = str(column["table_name"])
        if is_secret_name(str(column["column_name"])) and _normalise(table) in names:
            return table
    return None


def wildcard_needs_checking(sql: str, *, sqlite: bool) -> bool:
    """Return whether the query mixes ``*`` with something that renames columns."""
    tokens = _tokenise(sql, sqlite=sqlite)
    wildcard = any(
        _text(tokens, index) == "*"
        and _text(tokens, index - 1) in {"SELECT", "DISTINCT", "ALL", ",", "."}
        for index in range(len(tokens))
    ) or any(_text(tokens, index) == "TABLE" for index in range(len(tokens)))
    return wildcard and _changes_names_by_position(tokens)

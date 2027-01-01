"""A throwaway database where company B owns one recognisable row in every table.

Every table is filled by reading its own definition, so a table added later is
covered without touching this file. In the row that belongs to a company, its
own id and every ``*_id`` column hold the same number: ``COMPANY_A`` or
``COMPANY_B``. Any route can then be aimed at company B by using that number for
every id it takes. Free text in company B's rows carries :data:`CANARY`, which
must never appear in anything company A receives.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

import pymysql

COMPANY_A = 800001
COMPANY_B = 900001
CANARY = "bcanary"

# Values the code compares with. Other columns that are not free text keep
# their own default, or a harmless one for their type.
_VALUES: dict[str, object] = {
    "status": "active",
    "state": "active",
    "priority": "normal",
    "method": "GET",
    "language": "powershell",
    "os": "windows",
    "platform": "windows",
    "arch": "amd64",
    "scope": "company",
    "scope_type": "company",
    "visibility": "company",
    "color": "#336699",
    "colour": "#336699",
    "timezone": "UTC",
    "cron": "0 3 * * *",
}
_TABLE_VALUES: dict[tuple[str, str], object] = {
    ("access_reviews", "status"): "open",
    ("api_key_endpoint_permissions", "route"): "/api/companies",
    ("api_key_endpoint_permissions", "method"): "GET",
    ("automations", "kind"): "scheduled",
    ("bc_process", "dependencies_json"): None,
    ("m365_standard_results", "mode"): "report",
    ("automations", "trigger_filters"): None,
    ("bc_plan", "template_id"): None,
    ("bc_audit", "details_json"): None,
    ("rmm_disk_forecasts", "status"): "steady",
    ("rmm_remote_sessions", "provider"): "rustdesk",
    ("webhook_deletion_rules", "conditions"): '[{"field": "name", "operator": "contains", "value": "probe"}]',
    ("webhook_events", "headers"): None,
    ("webhook_deletion_rules", "execution_type"): "scheduled",
    ("tickets", "status"): "open",
    ("user_sessions", "is_active"): 0,
    ("users", "is_super_admin"): 0,
}
# References that addresses use in place of an id.
IN_ADDRESSES = {"order_number", "quote_number", "ticket_number", "sku", "webhook_token", "file_path", "stored_name"}
_FREE_TEXT = re.compile(
    r"(^|_)(name|title|subject|summary|description|notes?|body|content|message|comment|text|details?|label|"
    r"email|hostname|address|phone|username|filename|file|remark|reason|question|answer|output|stdout|sku|model|"
    r"serial|number|vendor|manufacturer|upn|display|first|last|city|contact|recipient|sender|domain|goal|purpose|"
    r"instructions?|excerpt|value|asset|location|tag|key)($|_)"
)
# What would make a row old news, and so hide it from the lists being tested.
_RETIRED = re.compile(
    r"archiv|delet|revok|disabl|clos|resolv|cancel|merge|remov|dismiss|reject|expired|complet|used_|end(ed)?_|finish|"
    r"block|suspend|supersed|replac|duplicate|hidden|ignor|redact|lock|terminat|retire|deactivat|snooz|parent|exclu"
)
# Plural JSON columns that hold one object. Every other plural one holds a list.
_JSON_OBJECTS = re.compile(r"details|facts|stats|settings|rules|fields_json|values|preferences|status")
_NUMBER_TYPES = {"int", "bigint", "smallint", "tinyint", "mediumint", "decimal", "float", "double", "bit"}
_DATE_TYPES = {"datetime", "timestamp", "date"}


class Column:
    def __init__(self, row: dict[str, Any], allowed: list[str]) -> None:
        self.name = str(row["COLUMN_NAME"])
        self.lower = self.name.lower()
        self.type = str(row["DATA_TYPE"]).lower()
        self.required = row["IS_NULLABLE"] == "NO"
        self.default = row["COLUMN_DEFAULT"]
        self.key = row["COLUMN_KEY"] == "PRI"
        self.generated = "GENERATED" in str(row["EXTRA"]).upper()
        self.length = int(row["CHARACTER_MAXIMUM_LENGTH"] or 0)
        self.allowed = re.findall(r"'([^']*)'", str(row["COLUMN_TYPE"])) if self.type == "enum" else allowed


class Database:
    """Company B's rows, and a note of every change made to one of them."""

    def __init__(self, **connection: Any) -> None:
        self.conn = pymysql.connect(autocommit=True, cursorclass=pymysql.cursors.DictCursor, **connection)
        self.execute(
            "SET foreign_key_checks = 0, check_constraint_checks = 0, sql_mode = '', time_zone = '+00:00', "
            "@probe_paused = 1"
        )
        checks = self.execute(
            "SELECT TABLE_NAME, CHECK_CLAUSE FROM information_schema.CHECK_CONSTRAINTS "
            "WHERE CONSTRAINT_SCHEMA = DATABASE()"
        )
        allowed: dict[tuple[str, str], list[str]] = {}
        json_columns: set[tuple[str, str]] = set()
        for check in checks:
            as_json = re.fullmatch(r"json_valid\(`(\w+)`\)", check["CHECK_CLAUSE"])
            if as_json:
                json_columns.add((check["TABLE_NAME"], as_json[1]))
            match = re.search(r"`(\w+)` in \((.*)\)", check["CHECK_CLAUSE"], re.IGNORECASE)
            if match:
                allowed[(check["TABLE_NAME"], match[1])] = re.findall(r"'([^']*)'", match[2])
        self.columns: dict[str, list[Column]] = {}
        for row in self.execute(
            "SELECT c.* FROM information_schema.COLUMNS c JOIN information_schema.TABLES t "
            "USING (TABLE_SCHEMA, TABLE_NAME) "
            "WHERE t.TABLE_SCHEMA = DATABASE() AND t.TABLE_TYPE = 'BASE TABLE' "
            "ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION"
        ):
            table = str(row["TABLE_NAME"])
            if table != "migrations" and not table.startswith("_probe"):
                name = (table, row["COLUMN_NAME"])
                column = Column(row, allowed.get(name, []))
                column.type = "json" if name in json_columns else column.type
                self.columns.setdefault(table, []).append(column)
        self.company_tables = self._company_tables()

    def _company_tables(self) -> set[str]:
        """Tables whose rows belong to a company, directly or through a parent.

        A link that says who made a row (``created_by_user_id``), or one that is
        only cleared when the parent goes, does not make it a company's:
        articles, products and service catalogue requests are shared.
        """
        # Read separately: MariaDB takes over half a minute to join the two.
        cleared = {
            (rule["TABLE_NAME"], rule["CONSTRAINT_NAME"]) for rule in self.execute(
                "SELECT TABLE_NAME, CONSTRAINT_NAME FROM information_schema.REFERENTIAL_CONSTRAINTS "
                "WHERE CONSTRAINT_SCHEMA = DATABASE() AND DELETE_RULE = 'SET NULL'"
            )
        }
        links = [
            link for link in self.execute(
                "SELECT TABLE_NAME, COLUMN_NAME, CONSTRAINT_NAME, REFERENCED_TABLE_NAME "
                "FROM information_schema.KEY_COLUMN_USAGE "
                "WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME IS NOT NULL"
            )
            if (link["TABLE_NAME"], link["CONSTRAINT_NAME"]) not in cleared
        ]
        owned = {"companies", *(t for t, columns in self.columns.items() if any(c.lower == "company_id" for c in columns))}
        while True:
            more = {
                str(link["TABLE_NAME"]) for link in links
                if link["REFERENCED_TABLE_NAME"] in owned and not re.search(r"(^|_)by(_|$)", link["COLUMN_NAME"])
            }
            if more <= owned:
                return owned
            owned |= more

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.conn.cursor() as cursor:
            cursor.execute(sql, params or None)
            return list(cursor.fetchall() or [])

    def prepare(self) -> list[str]:
        """Fill an empty, migrated database; return what could not be stored."""
        problems = self.fill()
        self.watch()
        return problems

    @property
    def prepared(self) -> bool:
        return bool(self.execute("SHOW TABLES LIKE '\\_probe\\_writes'"))

    def fill(self) -> list[str]:
        """Give both companies their rows; return what could not be stored."""
        problems = []
        self.conn.begin()
        for table in self.columns:
            for owner in (COMPANY_A, COMPANY_B):
                try:
                    self.add_row(table, owner)
                except pymysql.MySQLError as exc:
                    problems.append(f"{table}: {exc}")
        self.conn.commit()
        return problems

    def add_row(self, table: str, owner: int) -> None:
        values = {
            column.name: _value(table, column, owner, private=table in self.company_tables)
            for column in self.columns[table] if not column.generated
        }
        names = ", ".join(f"`{name}`" for name in values)
        marks = ", ".join("%s" for _ in values)
        self.execute(f"REPLACE INTO `{table}` ({names}) VALUES ({marks})", tuple(values.values()))

    def watch(self) -> None:
        """Note every change to a row of company B's, whichever route makes it."""
        self.execute("CREATE TABLE _probe_writes (table_name VARCHAR(100), operation VARCHAR(10)) ENGINE=InnoDB")
        for table in sorted(self.company_tables):
            for operation, row in (("UPDATE", "OLD"), ("DELETE", "OLD"), ("INSERT", "NEW")):
                test = self._belongs_to_b(table, row)
                if test:
                    self.execute(
                        f"CREATE TRIGGER `{_trigger_name(operation, table)}` AFTER {operation} ON `{table}` "
                        "FOR EACH ROW BEGIN "
                        f"IF @probe_paused IS NULL AND ({test}) THEN "
                        f"INSERT INTO _probe_writes VALUES ('{table}', '{operation}'); END IF; END"
                    )

    def _belongs_to_b(self, table: str, row: str) -> str:
        names = [column.lower for column in self.columns[table]]
        owned = [name for name in ("id", "company_id") if name in names]
        owned = owned or [name for name in names if name.endswith("_id")]
        return " OR ".join(f"{row}.`{name}` = '{COMPANY_B}'" for name in owned)

    def changes(self) -> list[str]:
        """What has changed in company B since the last call, after putting it back."""
        rows = self.execute("SELECT DISTINCT table_name, operation FROM _probe_writes")
        if not rows:
            return []
        for table in {str(row["table_name"]) for row in rows}:
            names = [column.lower for column in self.columns[table]]
            if "id" in names and "company_id" in names:
                self.execute(f"DELETE FROM `{table}` WHERE company_id = %s AND id <> %s", (COMPANY_B, COMPANY_B))
            self.add_row(table, COMPANY_B)
        self.execute("DELETE FROM _probe_writes")
        return sorted(f"{row['operation']} {row['table_name']}" for row in rows)


def _value(table: str, column: Column, owner: int, *, private: bool) -> object:
    name = column.lower
    number = column.type in _NUMBER_TYPES
    if (table, name) in _TABLE_VALUES:
        return _TABLE_VALUES[(table, name)]
    if not column.key and _RETIRED.search(name) and (name.endswith(("_at", "_id", "_by", "_on", "_until", "_date")) or number):
        if not column.required:
            return None
        if column.type not in _DATE_TYPES:
            return 0
    if column.type in _DATE_TYPES:
        when = datetime.utcnow() + timedelta(days=30 if re.search("expir|due|^end_", name) else -1)
        return when.date() if column.type == "date" else when.replace(microsecond=0)
    if column.type in {"time", "year", "blob", "longblob", "mediumblob", "binary", "varbinary"}:
        return {"time": "09:00:00", "year": 2026}.get(column.type, b"x")
    if name == "id" or name.endswith("_id") or column.key and number:
        return owner if number else str(owner)[: column.length or None]
    if number:
        if column.type in {"decimal", "float", "double"}:
            return 1
        if any(word in name for word in ("active", "enabled", "published", "visible")):
            return 1
        return column.default if re.fullmatch(r"-?\d+(\.\d+)?", str(column.default)) else 1 if column.required or not name.endswith("_by") else None
    default = str(column.default).strip("'") if column.default not in (None, "NULL") else None
    if column.allowed:
        wanted = str(_VALUES.get(name, default))
        return wanted if wanted in column.allowed else default or column.allowed[0]
    if name in _VALUES:
        return _VALUES[name]
    if name.endswith("_json") or column.type == "json" or name in {"permissions", "metadata", "settings", "config"}:
        if name.removesuffix("_json").endswith("s") and not _JSON_OBJECTS.search(name):
            return "[]"
        return "{}" if "rules" in name else json.dumps({"name": _text(table, name, owner, private)})
    if name in IN_ADDRESSES:
        text = str(owner)
    elif any(word in name for word in ("slug", "token", "hash", "uid", "guid", "uuid")):
        text = f"{owner}-{name}"
    elif _FREE_TEXT.search(name) or default is None and column.required:
        text = _text(table, name, owner, private)
    else:
        return default
    return text[: column.length] if column.length else text


def _text(table: str, column: str, owner: int, private: bool) -> str:
    prefix = "shared" if not private else CANARY if owner == COMPANY_B else "acompany"
    text = f"{prefix}-{table}-{column}"
    if "domain" in column:
        return f"{text}.example".replace("_", "-")
    return f"{text}@example.com".replace("_", "-") if "email" in column or "upn" in column else text


def _trigger_name(operation: str, table: str) -> str:
    return f"_probe_{operation[0]}_{table}"[:64]

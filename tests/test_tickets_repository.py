import sqlite3

import pytest

from app.repositories import tickets


from datetime import datetime, timezone


class _DummyTicketDB:
    def __init__(self, fetched_row):
        self.insert_sql: str | None = None
        self.insert_params: tuple | None = None
        self.fetch_sql: str | None = None
        self.fetch_params: tuple | None = None
        self._fetched_row = fetched_row

    async def execute_returning_lastrowid(self, sql, params):
        self.insert_sql = sql.strip()
        self.insert_params = params
        return 42

    async def fetch_one(self, sql, params):
        self.fetch_sql = sql.strip()
        self.fetch_params = params
        return self._fetched_row


class _UpdateTicketDB:
    def __init__(self, row):
        self.execute_sql = None
        self.execute_params = None
        self.fetch_sql = None
        self.fetch_params = None
        self._row = row

    async def execute(self, sql, params):
        self.execute_sql = sql.strip()
        self.execute_params = params

    async def fetch_one(self, sql, params):
        self.fetch_sql = sql.strip()
        self.fetch_params = params
        return self._row


class _FetchReplyDB:
    def __init__(self, row):
        self.fetch_sql = None
        self.fetch_params = None
        self._row = row

    async def fetch_one(self, sql, params):
        self.fetch_sql = sql.strip()
        self.fetch_params = params
        return self._row


class _BulkDeleteDB:
    def __init__(self, count):
        self.execute_sql = None
        self.execute_params = None
        self.fetch_sql = None
        self.fetch_params = None
        self._count = count

    async def fetch_one(self, sql, params):
        self.fetch_sql = sql.strip()
        self.fetch_params = params
        return {"total": self._count}

    async def execute(self, sql, params):
        self.execute_sql = sql.strip()
        self.execute_params = params


class _ListTicketsDB:
    def __init__(self):
        self.fetch_sql = None
        self.fetch_params = None

    async def fetch_all(self, sql, params):
        self.fetch_sql = sql.strip()
        self.fetch_params = params
        return []


class _ListTicketAssetsDB:
    def __init__(self, rows):
        self.fetch_sql = None
        self.fetch_params = None
        self._rows = rows

    async def fetch_all(self, sql, params):
        self.fetch_sql = sql.strip()
        self.fetch_params = params
        return self._rows


class _AutomationContextDB:
    def __init__(self):
        self.fetch_calls = []

    async def fetch_one(self, sql, params):
        self.fetch_calls.append((sql.strip(), params))
        return {"expense_total": 0, "expense_count": 0}

    async def fetch_all(self, sql, params):
        self.fetch_calls.append((sql.strip(), params))
        if "SUM(CASE WHEN is_billable" in sql:
            return []
        if "FROM ticket_attachments" in sql:
            return []
        if "FROM ticket_tasks" in sql:
            return []
        if "FROM ticket_replies AS tr" in sql:
            return [
                {
                    "ticket_id": 5,
                    "id": 12,
                    "created_at": None,
                    "is_internal": 1,
                    "kind": "internal_note",
                    "ticket_update_actor_type": "technician",
                }
            ]
        return []


class _AssetAutomationContextDB:
    async def fetch_one(self, sql, params):
        assert params == ((42, 42) if "FROM call_recordings" in sql else (42,))
        if "FROM ticket_assets" in sql:
            return {"linked_asset_count": 2}
        if "FROM ticket_suggested_assets" in sql:
            return {"suggested_asset_count": 3}
        return {}

    async def fetch_all(self, sql, params):
        assert params == (42,)
        return []


class _AttachmentAutomationContextDB:
    def __init__(self, rows):
        self._rows = rows

    async def fetch_one(self, sql, params):
        return {}

    async def fetch_all(self, sql, params):
        if "FROM ticket_attachments" in sql:
            return self._rows
        return []


class _ReplaceTicketAssetsDB:
    def __init__(self, existing_rows, final_rows):
        self.fetch_calls: list[tuple[str, tuple]] = []
        self.execute_calls: list[tuple[str, tuple]] = []
        self._existing_rows = existing_rows
        self._final_rows = final_rows

    async def fetch_all(self, sql, params):
        sql_clean = sql.strip()
        self.fetch_calls.append((sql_clean, params))
        if "INNER JOIN assets" in sql_clean:
            return self._final_rows
        return self._existing_rows

    async def execute(self, sql, params):
        self.execute_calls.append((sql.strip(), params))


class _CountTicketsDB:
    def __init__(self, count):
        self.fetch_sql = None
        self.fetch_params = None
        self._count = count

    async def fetch_one(self, sql, params):
        self.fetch_sql = sql.strip()
        self.fetch_params = params
        return {"count": self._count}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_create_ticket_returns_inserted_record(monkeypatch):
    fetched = {
        "id": 42,
        "company_id": None,
        "requester_id": 7,
        "assigned_user_id": None,
        "subject": "Test Ticket",
        "description": "Body",
        "status": "open",
        "priority": "normal",
        "category": None,
        "module_slug": None,
        "external_reference": None,
        "ai_summary": None,
        "ai_summary_status": None,
        "ai_summary_model": None,
        "ai_resolution_state": None,
        "ai_summary_updated_at": None,
        "ai_tags": '["printer", "hardware"]',
        "ai_tags_status": "succeeded",
        "ai_tags_model": "llama3",
        "ai_tags_updated_at": None,
        "created_at": None,
        "updated_at": None,
        "closed_at": None,
    }
    dummy_db = _DummyTicketDB(fetched)
    monkeypatch.setattr(tickets, "db", dummy_db)

    record = await tickets.create_ticket(
        subject="Test Ticket",
        description="Body",
        requester_id=7,
        company_id=None,
        assigned_user_id=None,
        priority="normal",
        status="open",
        category=None,
        module_slug=None,
        external_reference=None,
    )

    assert record["id"] == 42
    assert record["ai_tags"] == ["printer", "hardware"]
    assert dummy_db.fetch_sql == "SELECT * FROM tickets WHERE id = %s"
    assert dummy_db.fetch_params == (42,)


@pytest.mark.anyio
async def test_create_ticket_falls_back_when_fetch_missing(monkeypatch):
    dummy_db = _DummyTicketDB(fetched_row=None)
    monkeypatch.setattr(tickets, "db", dummy_db)

    record = await tickets.create_ticket(
        subject="Fallback",
        description=None,
        requester_id=None,
        company_id=5,
        assigned_user_id=11,
        priority="urgent",
        status="new",
        category="support",
        module_slug="tickets",
        external_reference="ABC",
    )

    assert record["id"] == 42
    assert record["company_id"] == 5
    assert record["assigned_user_id"] == 11
    assert record["priority"] == "urgent"
    assert record["ai_summary"] is None
    assert record["ai_tags"] == []


@pytest.mark.anyio
async def test_list_ticket_assets_formats_records(monkeypatch):
    rows = [
        {
            "asset_id": 5,
            "created_at": datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc),
            "name": "Device",
            "serial_number": "SER123",
            "status": "online",
            "type": "laptop",
            "os_name": "Windows",
            "tactical_asset_id": "agent-5",
        }
    ]
    dummy_db = _ListTicketAssetsDB(rows)
    monkeypatch.setattr(tickets, "db", dummy_db)

    assets = await tickets.list_ticket_assets(12)

    assert dummy_db.fetch_sql.startswith("SELECT")
    assert dummy_db.fetch_params == (12,)
    assert assets[0]["asset_id"] == 5
    assert assets[0]["name"] == "Device"
    assert assets[0]["serial_number"] == "SER123"
    assert assets[0]["linked_at"].tzinfo is not None
    assert assets[0]["tactical_asset_id"] == "agent-5"


@pytest.mark.anyio
async def test_replace_ticket_assets_updates_links(monkeypatch):
    existing = [{"asset_id": 1}, {"asset_id": 2}]
    final_rows = [
        {
            "asset_id": 2,
            "created_at": None,
            "name": "Device B",
            "serial_number": "B",
            "status": "online",
            "type": "laptop",
            "os_name": "Windows",
        },
        {
            "asset_id": 3,
            "created_at": None,
            "name": "Device C",
            "serial_number": "C",
            "status": "offline",
            "type": "server",
            "os_name": "Linux",
        },
    ]
    dummy_db = _ReplaceTicketAssetsDB(existing, final_rows)
    monkeypatch.setattr(tickets, "db", dummy_db)

    assets = await tickets.replace_ticket_assets(77, [2, 3])

    delete_calls = [
        call
        for call in dummy_db.execute_calls
        if call[0].startswith("DELETE FROM ticket_assets")
    ]
    insert_calls = [
        call
        for call in dummy_db.execute_calls
        if call[0].startswith("INSERT INTO ticket_assets")
    ]

    assert delete_calls
    assert insert_calls
    assert delete_calls[0][1][0] == 77
    assert insert_calls[0][1] == (77, 3)
    assert len(assets) == 2


@pytest.mark.anyio
async def test_create_reply_returns_inserted_record(monkeypatch):
    fetched = {
        "id": 42,
        "ticket_id": 3,
        "author_id": 4,
        "body": "Reply",
        "is_internal": 0,
        "minutes_spent": 15,
        "is_billable": 1,
        "created_at": None,
    }
    dummy_db = _DummyTicketDB(fetched)
    monkeypatch.setattr(tickets, "db", dummy_db)

    record = await tickets.create_reply(
        ticket_id=3,
        author_id=4,
        body="Reply",
        is_internal=False,
    )

    assert record["id"] == 42
    assert record["minutes_spent"] == 15
    assert record["is_billable"] is True
    assert "SELECT tr.*, lt.name AS labour_type_name" in dummy_db.fetch_sql
    assert "FROM ticket_replies tr" in dummy_db.fetch_sql
    assert (
        "LEFT JOIN ticket_labour_types lt ON tr.labour_type_id = lt.id"
        in dummy_db.fetch_sql
    )
    assert dummy_db.fetch_params == (42,)
    assert record["kind"] == "message"


@pytest.mark.anyio
async def test_create_reply_falls_back_when_fetch_missing(monkeypatch):
    dummy_db = _DummyTicketDB(fetched_row=None)
    monkeypatch.setattr(tickets, "db", dummy_db)

    record = await tickets.create_reply(
        ticket_id=9,
        author_id=None,
        body="Internal",
        is_internal=True,
    )

    assert record["id"] == 42
    assert record["ticket_id"] == 9
    assert record["author_id"] is None
    assert record["body"] == "Internal"
    assert record["is_internal"] == 1
    assert record["minutes_spent"] is None
    assert record["is_billable"] is False
    assert record["kind"] == "internal_note"


@pytest.mark.anyio
async def test_automation_filter_context_derives_latest_reply_kind(monkeypatch):
    dummy_db = _AutomationContextDB()
    monkeypatch.setattr(tickets, "db", dummy_db)

    context = await tickets.get_automation_filter_context_by_ticket_ids([5])

    latest_query = dummy_db.fetch_calls[-1][0]
    assert "tr.kind" not in latest_query
    assert (
        "CASE WHEN tr.is_internal = 1 THEN 'internal_note' ELSE 'message' END AS kind"
        in latest_query
    )
    assert context[5]["latest_reply_id"] == 12
    assert context[5]["latest_reply_kind"] == "internal_note"
    assert context[5]["ticket_update_actor_type"] == "technician"


class _TimeAutomationContextDB:
    async def fetch_one(self, sql, params):
        if "SUM(CASE WHEN is_billable" in sql:
            return {"billable_minutes": 45, "non_billable_minutes": 15}
        return {}

    async def fetch_all(self, sql, params):
        if "SUM(CASE WHEN is_billable" in sql:
            return [
                {"ticket_id": 5, "billable_minutes": 30, "non_billable_minutes": 20}
            ]
        return []


@pytest.mark.anyio
async def test_automation_filter_context_includes_total_minutes(monkeypatch):
    monkeypatch.setattr(tickets, "db", _TimeAutomationContextDB())

    context = await tickets.get_automation_filter_context(42)

    assert context["billable_minutes"] == 45
    assert context["non_billable_minutes"] == 15
    assert context["total_minutes"] == 60


@pytest.mark.anyio
async def test_bulk_automation_filter_context_includes_total_minutes(monkeypatch):
    monkeypatch.setattr(tickets, "db", _TimeAutomationContextDB())

    context = await tickets.get_automation_filter_context_by_ticket_ids([5, 6])

    assert context[5]["total_minutes"] == 50
    assert context[6]["total_minutes"] == 0


class _TimeEntriesDB:
    """Run the time total queries against real rows."""

    def __init__(self):
        self._connection = sqlite3.connect(":memory:")
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(
            """
            CREATE TABLE ticket_replies (ticket_id INT, is_billable INT, minutes_spent INT);
            CREATE TABLE call_recordings (linked_ticket_id INT, is_billable INT, minutes_spent INT);
            INSERT INTO ticket_replies VALUES (5, 1, 30), (5, 0, 5), (5, 1, NULL), (7, 1, 12);
            INSERT INTO call_recordings VALUES (5, 1, 45), (5, 0, 10), (6, 1, 20), (6, 1, NULL), (NULL, 1, 99);
            """
        )

    async def fetch_all(self, sql, params):
        if "minutes_spent" not in sql:
            return []
        return [dict(row) for row in self._connection.execute(sql.replace("%s", "?"), params)]

    async def fetch_one(self, sql, params):
        return next(iter(await self.fetch_all(sql, params)), None)


@pytest.mark.anyio
async def test_time_totals_include_call_recordings(monkeypatch):
    monkeypatch.setattr(tickets, "db", _TimeEntriesDB())

    # Ticket 6 only has call time, ticket 7 only has reply time.
    assert await tickets.get_time_totals_by_ticket_ids([5, 6, 7]) == {
        5: {"billable_minutes": 75, "non_billable_minutes": 15},
        6: {"billable_minutes": 20, "non_billable_minutes": 0},
        7: {"billable_minutes": 12, "non_billable_minutes": 0},
    }
    listed = await tickets.get_automation_filter_context_by_ticket_ids([5, 6, 8])
    assert [listed[ticket]["billable_minutes"] for ticket in (5, 6, 8)] == [75, 20, 0]
    assert listed[5]["total_minutes"] == 90
    single = await tickets.get_automation_filter_context(5)
    assert (single["billable_minutes"], single["non_billable_minutes"]) == (75, 15)


@pytest.mark.anyio
async def test_automation_filter_context_includes_asset_counts(monkeypatch):
    monkeypatch.setattr(tickets, "db", _AssetAutomationContextDB())

    context = await tickets.get_automation_filter_context(42)

    assert context["linked_asset_count"] == 2
    assert context["suggested_asset_count"] == 3


@pytest.mark.anyio
async def test_automation_filter_context_lists_attachment_extensions(monkeypatch):
    rows = [
        {"original_filename": "Voicemail.M4A", "filename": "a1b2.m4a"},
        {"original_filename": "second.m4a", "filename": "c3d4.m4a"},
        {"original_filename": None, "filename": "recording.mp3"},
        {"original_filename": "README", "filename": "e5f6"},
        {"original_filename": ".hidden", "filename": "g7h8"},
    ]
    monkeypatch.setattr(tickets, "db", _AttachmentAutomationContextDB(rows))

    context = await tickets.get_automation_filter_context(42)

    assert context["attachment_count"] == 5
    assert context["has_attachments"] is True
    assert context["attachment_extensions"] == ["m4a", "mp3"]


@pytest.mark.anyio
async def test_bulk_automation_filter_context_lists_attachment_extensions(monkeypatch):
    rows = [
        {"ticket_id": 5, "original_filename": "call.mp3", "filename": "x.mp3"},
        {"ticket_id": 5, "original_filename": "notes.PDF", "filename": "y.pdf"},
        {"ticket_id": 99, "original_filename": "other.m4a", "filename": "z.m4a"},
    ]
    monkeypatch.setattr(tickets, "db", _AttachmentAutomationContextDB(rows))

    context = await tickets.get_automation_filter_context_by_ticket_ids([5, 6])

    assert context[5]["attachment_count"] == 2
    assert context[5]["attachment_extensions"] == ["mp3", "pdf"]
    assert context[6]["attachment_count"] == 0
    assert context[6]["attachment_extensions"] == []
    assert 99 not in context


@pytest.mark.anyio
async def test_automation_filter_context_treats_shipment_reply_as_system(monkeypatch):
    dummy_db = _AutomationContextDB()
    monkeypatch.setattr(tickets, "db", dummy_db)

    await tickets.get_automation_filter_context_by_ticket_ids([5])

    latest_query = dummy_db.fetch_calls[-1][0]
    assert (
        "WHEN tr.external_reference LIKE 'shipment-watch:%%' THEN 'system'"
        in latest_query
    )
    assert "external_reference NOT LIKE 'automation:%%'" in latest_query


@pytest.mark.anyio
async def test_get_reply_by_id_fetches_normalised_record(monkeypatch):
    fetched = {
        "id": 15,
        "ticket_id": 2,
        "author_id": 7,
        "body": "Reply",
        "is_internal": 0,
        "minutes_spent": "10",
        "is_billable": 1,
        "created_at": None,
    }
    dummy_db = _FetchReplyDB(fetched)
    monkeypatch.setattr(tickets, "db", dummy_db)

    record = await tickets.get_reply_by_id(15)

    assert "SELECT tr.*, lt.name AS labour_type_name" in dummy_db.fetch_sql
    assert "FROM ticket_replies tr" in dummy_db.fetch_sql
    assert (
        "LEFT JOIN ticket_labour_types lt ON tr.labour_type_id = lt.id"
        in dummy_db.fetch_sql
    )
    assert dummy_db.fetch_params == (15,)
    assert record["id"] == 15
    assert record["minutes_spent"] == 10
    assert record["is_billable"] is True


@pytest.mark.anyio
async def test_update_reply_updates_minutes_and_billable(monkeypatch):
    fetched = {
        "id": 7,
        "ticket_id": 3,
        "author_id": 4,
        "body": "Reply",
        "is_internal": 0,
        "minutes_spent": 15,
        "is_billable": 1,
        "labour_type_id": 6,
        "created_at": None,
    }
    dummy_db = _UpdateTicketDB(fetched)
    monkeypatch.setattr(tickets, "db", dummy_db)

    record = await tickets.update_reply(7, minutes_spent=15, is_billable=True)

    assert "UPDATE ticket_replies" in dummy_db.execute_sql
    assert dummy_db.execute_params == (15, 1, 7)
    assert (
        "SELECT tr.*, lt.name AS labour_type_name, lt.code AS labour_type_code"
        in dummy_db.fetch_sql
    )
    assert "FROM ticket_replies tr" in dummy_db.fetch_sql
    assert (
        "LEFT JOIN ticket_labour_types lt ON tr.labour_type_id = lt.id"
        in dummy_db.fetch_sql
    )
    assert "WHERE tr.id = %s" in dummy_db.fetch_sql
    assert record["minutes_spent"] == 15
    assert record["is_billable"] is True


@pytest.mark.anyio
async def test_update_reply_clears_minutes(monkeypatch):
    fetched = {
        "id": 9,
        "ticket_id": 5,
        "author_id": 8,
        "body": "Reply",
        "is_internal": 0,
        "minutes_spent": None,
        "is_billable": 0,
        "created_at": None,
    }
    dummy_db = _UpdateTicketDB(fetched)
    monkeypatch.setattr(tickets, "db", dummy_db)

    record = await tickets.update_reply(9, minutes_spent=None)

    assert "minutes_spent = NULL" in dummy_db.execute_sql
    assert dummy_db.execute_params == (9,)
    assert record["minutes_spent"] is None


@pytest.mark.anyio
async def test_get_ticket_by_external_reference(monkeypatch):
    sample_row = {
        "id": 7,
        "company_id": None,
        "requester_id": None,
        "assigned_user_id": None,
        "subject": "Example",
        "description": None,
        "status": "open",
        "priority": "normal",
        "category": None,
        "module_slug": None,
        "external_reference": "SYNC-1",
        "ai_summary": None,
        "ai_summary_status": None,
        "ai_summary_model": None,
        "ai_resolution_state": None,
        "ai_summary_updated_at": None,
        "ai_tags": '["sample"]',
        "ai_tags_status": None,
        "ai_tags_model": None,
        "ai_tags_updated_at": None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "closed_at": None,
    }
    dummy_db = _UpdateTicketDB(sample_row)
    monkeypatch.setattr(tickets, "db", dummy_db)

    record = await tickets.get_ticket_by_external_reference("SYNC-1")

    assert record is not None
    assert record["id"] == 7
    assert record["ai_tags"] == ["sample"]


@pytest.mark.anyio
async def test_list_tickets_for_user_supports_multiple_statuses(monkeypatch):
    dummy_db = _ListTicketsDB()
    monkeypatch.setattr(tickets, "db", dummy_db)

    await tickets.list_tickets_for_user(
        5,
        status=["waiting_on_client", "pending_client"],
    )

    assert "t.status IN (%s, %s)" in dummy_db.fetch_sql
    assert dummy_db.fetch_params == (
        5,
        5,
        5,
        "waiting_on_client",
        "pending_client",
        25,
        0,
    )


@pytest.mark.anyio
async def test_list_tickets_for_user_searches_ticket_and_comment_bodies(monkeypatch):
    class _SqliteListTicketsDB(_ListTicketsDB):
        @staticmethod
        def is_sqlite() -> bool:
            return True

    dummy_db = _SqliteListTicketsDB()
    monkeypatch.setattr(tickets, "db", dummy_db)

    await tickets.list_tickets_for_user(
        5,
        company_ids=[12],
        search="Dynamics 365",
    )

    assert "LOWER(t.subject) LIKE LOWER(%s)" in dummy_db.fetch_sql
    assert "LOWER(COALESCE(t.description, '')) LIKE LOWER(%s)" in dummy_db.fetch_sql
    assert "FROM ticket_replies AS tr_search" in dummy_db.fetch_sql
    assert "tr_search.ticket_id = t.id" in dummy_db.fetch_sql
    assert "LOWER(COALESCE(tr_search.body, '')) LIKE LOWER(%s)" in dummy_db.fetch_sql
    assert "WHERE t.requester_id = %s" in dummy_db.fetch_sql
    assert "tw.ticket_id = t.id AND tw.user_id = %s" in dummy_db.fetch_sql
    assert "t.company_id IN (%s)" in dummy_db.fetch_sql
    assert dummy_db.fetch_params == (
        5,
        5,
        "%Dynamics 365%",
        "%Dynamics 365%",
        "%Dynamics 365%",
        "%Dynamics 365%",
        5,
        12,
        25,
        0,
    )


@pytest.mark.anyio
async def test_mysql_ticket_search_uses_fulltext_index_for_comments(monkeypatch):
    class _MysqlListTicketsDB(_ListTicketsDB):
        @staticmethod
        def is_sqlite() -> bool:
            return False

    dummy_db = _MysqlListTicketsDB()
    monkeypatch.setattr(tickets, "db", dummy_db)

    await tickets.list_tickets_for_user(5, search="Dynamics 365")

    assert "MATCH (ts.subject, ts.description, ts.external_reference)" in dummy_db.fetch_sql
    # Both indexes are read once; no per-ticket lookup of its replies.
    assert "t.id IN (SELECT hits.ticket_id FROM (" in dummy_db.fetch_sql
    assert "EXISTS (SELECT 1 FROM ticket_replies" not in dummy_db.fetch_sql
    assert "MATCH (tr_search.body) AGAINST (%s IN BOOLEAN MODE)" in dummy_db.fetch_sql
    assert dummy_db.fetch_params == (
        5,
        5,
        "+Dynamics* +365*",
        "+Dynamics* +365*",
        5,
        25,
        0,
    )


@pytest.mark.anyio
async def test_count_tickets_for_user_supports_multiple_statuses(monkeypatch):
    dummy_db = _CountTicketsDB(count=3)
    monkeypatch.setattr(tickets, "db", dummy_db)

    total = await tickets.count_tickets_for_user(
        8,
        status=("pending_review", "in_progress"),
    )

    assert total == 3
    assert "t.status IN (%s, %s)" in dummy_db.fetch_sql
    assert dummy_db.fetch_params == (
        8,
        8,
        8,
        "pending_review",
        "in_progress",
    )


@pytest.mark.anyio
async def test_update_ticket_allows_updated_at_override(monkeypatch):
    sample_row = {
        "id": 1,
        "company_id": None,
        "requester_id": None,
        "assigned_user_id": None,
        "subject": "Existing",
        "description": None,
        "status": "open",
        "priority": "normal",
        "category": None,
        "module_slug": None,
        "external_reference": None,
        "ai_summary": None,
        "ai_summary_status": None,
        "ai_summary_model": None,
        "ai_resolution_state": None,
        "ai_summary_updated_at": None,
        "ai_tags": None,
        "ai_tags_status": None,
        "ai_tags_model": None,
        "ai_tags_updated_at": None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "closed_at": None,
    }
    dummy_db = _UpdateTicketDB(sample_row)
    monkeypatch.setattr(tickets, "db", dummy_db)

    override = datetime(2025, 1, 5, 12, 0, tzinfo=timezone.utc)
    await tickets.update_ticket(1, status="resolved", updated_at=override)

    assert dummy_db.execute_sql.startswith("UPDATE tickets SET")
    assert "status_changed_at = CASE WHEN status <> %s" in dummy_db.execute_sql
    assert "ELSE COALESCE(status_changed_at, created_at) END" in dummy_db.execute_sql
    assert dummy_db.execute_params[0] == "resolved"
    assert dummy_db.execute_params[-1] == 1
    assert dummy_db.execute_params[-2] == override


@pytest.mark.anyio
async def test_update_ticket_rejects_invalid_sql_field_name(monkeypatch):
    dummy_db = _UpdateTicketDB({"id": 1})
    monkeypatch.setattr(tickets, "db", dummy_db)

    with pytest.raises(ValueError, match="Invalid ticket field name"):
        await tickets.update_ticket(1, **{"status = 'closed' --": "resolved"})

    assert dummy_db.execute_sql is None


@pytest.mark.anyio
async def test_delete_tickets_returns_deleted_count(monkeypatch):
    dummy_db = _BulkDeleteDB(count=2)
    monkeypatch.setattr(tickets, "db", dummy_db)

    deleted = await tickets.delete_tickets([1, "2", "ignored", 0, -5, 2])

    assert deleted == 2
    assert dummy_db.fetch_sql.startswith(
        "SELECT COUNT(*) AS total FROM tickets WHERE id IN"
    )
    assert dummy_db.fetch_params == (1, 2)
    assert dummy_db.execute_sql.startswith("DELETE FROM tickets WHERE id IN")
    assert dummy_db.execute_params == (1, 2)


@pytest.mark.anyio
async def test_delete_tickets_ignores_invalid_values(monkeypatch):
    dummy_db = _BulkDeleteDB(count=0)
    monkeypatch.setattr(tickets, "db", dummy_db)

    deleted = await tickets.delete_tickets([None, "", "abc", -1])

    assert deleted == 0
    assert dummy_db.fetch_sql is None
    assert dummy_db.execute_sql is None


def test_prepare_ticket_search_term_uses_like_for_sqlite(monkeypatch):
    class _SqliteDB:
        @staticmethod
        def is_sqlite() -> bool:
            return True

    monkeypatch.setattr(tickets, "db", _SqliteDB())

    mode, value = tickets._prepare_ticket_search_term("wireless mouse")

    assert mode == "like"
    assert value == "%wireless mouse%"


def test_prepare_ticket_search_term_uses_fulltext_for_mysql(monkeypatch):
    class _MysqlDB:
        @staticmethod
        def is_sqlite() -> bool:
            return False

    monkeypatch.setattr(tickets, "db", _MysqlDB())

    mode, value = tickets._prepare_ticket_search_term("wireless mouse")

    assert mode == "fulltext"
    assert value == "+wireless* +mouse*"


@pytest.mark.anyio
async def test_create_reply_defaults_labour_type_for_time_entry(monkeypatch):
    class _DefaultLabourDB(_DummyTicketDB):
        async def fetch_one(self, sql, params=()):
            sql_clean = sql.strip()
            if "FROM ticket_labour_types" in sql_clean:
                return {"id": 12}
            self.fetch_sql = sql_clean
            self.fetch_params = params
            return self._fetched_row

    fetched = {
        "id": 42,
        "ticket_id": 3,
        "author_id": 4,
        "body": "Reply",
        "is_internal": 0,
        "minutes_spent": 15,
        "is_billable": 1,
        "labour_type_id": 12,
        "created_at": None,
    }
    dummy_db = _DefaultLabourDB(fetched)
    monkeypatch.setattr(tickets, "db", dummy_db)

    record = await tickets.create_reply(
        ticket_id=3,
        author_id=4,
        body="Reply",
        is_internal=False,
        minutes_spent=15,
        is_billable=True,
        labour_type_id=None,
    )

    assert "labour_type_id" in dummy_db.insert_sql
    assert dummy_db.insert_params == (3, 4, "Reply", 0, 1, 15, 12)
    assert record["labour_type_id"] == 12


@pytest.mark.anyio
async def test_update_reply_defaults_labour_type_when_time_entry_has_none(monkeypatch):
    class _DefaultLabourUpdateDB(_UpdateTicketDB):
        def __init__(self):
            super().__init__(
                {
                    "id": 7,
                    "ticket_id": 3,
                    "author_id": 4,
                    "body": "Reply",
                    "is_internal": 0,
                    "minutes_spent": 15,
                    "is_billable": 1,
                    "labour_type_id": None,
                    "created_at": None,
                }
            )

        async def fetch_one(self, sql, params=()):
            sql_clean = sql.strip()
            if "FROM ticket_labour_types" in sql_clean:
                return {"id": 12}
            self.fetch_sql = sql_clean
            self.fetch_params = params
            return self._row

    dummy_db = _DefaultLabourUpdateDB()
    monkeypatch.setattr(tickets, "db", dummy_db)

    await tickets.update_reply(7, minutes_spent=15, is_billable=True)

    assert "labour_type_id = %s" in dummy_db.execute_sql
    assert dummy_db.execute_params == (15, 1, 12, 7)


@pytest.mark.anyio
async def test_automation_scan_orders_by_status_age_candidates(monkeypatch):
    dummy_db = _ListTicketsDB()
    monkeypatch.setattr(tickets, "db", dummy_db)

    records = await tickets.list_tickets_for_automation_scan(limit=250)

    assert records == []
    assert dummy_db.fetch_params == ("automation:%", 250, 0)
    assert "tr.external_reference NOT LIKE %s" in dummy_db.fetch_sql
    assert (
        "ORDER BY COALESCE(t.status_changed_at, t.created_at, t.updated_at) ASC, "
        "t.updated_at ASC, t.id ASC"
    ) in dummy_db.fetch_sql

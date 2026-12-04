"""Booking kinds carry the rules customers book by: durations, contact details and a labour type."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core.database import db
from app.repositories import appointments as repo
from app.services import scheduling

MIGRATIONS = (Path("migrations/582_technician_scheduling.sql"), Path("migrations/585_booking_kinds.sql"),
              Path("migrations/613_booking_kind_rules.sql"))


def _form(**values):
    return {"label": "Phone call", "tone": "success", **values}


def test_parse_kind_form_durations():
    values = scheduling.parse_kind_form(_form(customer_bookable="1", duration_options_json="[60, 5, 15, 30, 15]",
                                              default_duration_minutes="15", requires_phone="1"))
    assert values["duration_options"] == [5, 15, 30, 60]
    assert values["default_duration_minutes"] == 15
    assert values["customer_bookable"] is True
    assert values["requires_phone"] is True and values["requires_address"] is False
    assert values["default_labour_type_id"] is None


def test_parse_kind_form_default_must_be_an_option():
    with pytest.raises(scheduling.AppointmentError) as err:
        scheduling.parse_kind_form(_form(label="Onsite", customer_bookable="1", duration_options_json="[60, 120]",
                                         default_duration_minutes="30"))
    assert "default_duration_minutes" in err.value.errors


def test_parse_kind_form_default_falls_back_to_first_option():
    values = scheduling.parse_kind_form(_form(duration_options_json="[60, 120]"))
    assert values["default_duration_minutes"] == 60


def test_parse_kind_form_bookable_needs_durations():
    with pytest.raises(scheduling.AppointmentError) as err:
        scheduling.parse_kind_form(_form(customer_bookable="1", duration_options_json="[]"))
    assert "duration_options" in err.value.errors


@pytest.mark.parametrize("options", ["[4]", "[1441]", "[" + ",".join(str(5 * n) for n in range(1, 14)) + "]",
                                     "not json", '["x"]'])
def test_parse_kind_form_rejects_bad_durations(options):
    with pytest.raises(scheduling.AppointmentError) as err:
        scheduling.parse_kind_form(_form(duration_options_json=options))
    assert "duration_options" in err.value.errors


def test_parse_kind_form_labour_type():
    values = scheduling.parse_kind_form(_form(default_labour_type_id="7"))
    assert values["default_labour_type_id"] == 7
    assert scheduling.parse_kind_form(_form(default_labour_type_id=""))["default_labour_type_id"] is None


def test_migration_seeds_phone_and_onsite():
    connection = sqlite3.connect(":memory:")
    for table in ("tickets", "companies", "users"):
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    for migration in MIGRATIONS:
        adapted = db._adapt_sql_for_sqlite(migration.read_text(encoding="utf-8"))
        for statement in db._split_sql_statements(adapted):
            connection.execute(statement.replace("INSERT IGNORE INTO", "INSERT OR IGNORE INTO"))
    rows = {row[0]: row[1:] for row in connection.execute(
        "SELECT kind_key, customer_bookable, duration_options, default_duration_minutes, requires_phone, "
        "requires_address FROM booking_kinds")}
    assert rows["phone"] == (1, "[5, 15, 30, 60]", 15, 1, 0)
    assert rows["onsite"] == (1, "[60, 120, 240, 480]", 60, 0, 1)
    assert rows["remote"][0] == 0
    assert MIGRATIONS[2].read_text(encoding="utf-8").splitlines()[0] == "-- phase: expand"


def test_kind_rows_parse_rules():
    record = repo._kind({"id": 1, "kind_key": "phone", "label": "Phone call", "tone": "success", "sort_order": 1,
                         "is_default": 0, "is_archived": 0, "appointment_count": 0, "customer_bookable": 1,
                         "duration_options": "[5, 15]", "default_duration_minutes": 15, "default_labour_type_id": None,
                         "requires_phone": 1, "requires_address": 0})
    assert record["customer_bookable"] is True and record["duration_options"] == [5, 15]
    assert record["requires_phone"] is True and record["requires_address"] is False
    broken = repo._kind({"id": 2, "kind_key": "x", "label": "X", "duration_options": "garbage"})
    assert broken["duration_options"] == [] and broken["customer_bookable"] is False


@pytest.mark.asyncio
async def test_customer_kinds_only_bookable_active_with_durations(monkeypatch):
    monkeypatch.setattr(repo, "list_kinds", AsyncMock(return_value=[
        {"kind_key": "phone", "label": "Phone", "is_archived": False, "customer_bookable": True, "duration_options": [15]},
        {"kind_key": "old", "label": "Old", "is_archived": True, "customer_bookable": True, "duration_options": [15]},
        {"kind_key": "remote", "label": "Remote", "is_archived": False, "customer_bookable": False, "duration_options": [15]},
        {"kind_key": "empty", "label": "Empty", "is_archived": False, "customer_bookable": True, "duration_options": []},
    ]))
    assert [kind["kind_key"] for kind in await scheduling.customer_kinds()] == ["phone"]


@pytest.mark.asyncio
async def test_kind_writes_bind_every_value(monkeypatch):
    calls = []

    async def capture(sql, params=None):
        calls.append((sql, tuple(params or ())))
        return 1

    monkeypatch.setattr(db, "execute", capture)
    monkeypatch.setattr(db, "execute_returning_lastrowid", capture)
    monkeypatch.setattr(db, "fetch_one", AsyncMock(return_value={"top": 10}))
    rules = {"customer_bookable": True, "duration_options": [5, 15], "default_duration_minutes": 15,
             "default_labour_type_id": 3, "requires_phone": True, "requires_address": False}
    await repo.create_kind(kind_key="phone", label="Phone", tone="success", is_default=False, rules=rules)
    await repo.update_kind(1, label="Phone", tone="success", rules=rules)
    for sql, params in calls:
        assert sql.count("%s") == len(params), sql
    assert "[5, 15]" in calls[0][1] and "[5, 15]" in calls[1][1]


def test_note_includes_kind_labour_type():
    appointment = {"kind": "phone", "starts_at": "2026-12-01 00:00:00", "ends_at": "2026-12-01 00:15:00",
                   "labour_type_name": "Remote support"}
    note = scheduling._note("booked", appointment, "Sam", scheduling._zone("UTC"))
    assert "<strong>Labour type:</strong> Remote support" in note
    assert scheduling.appointment_context(appointment, scheduling.Settings())["labour_type"] == "Remote support"


@pytest.mark.asyncio
async def test_store_kind_saves_rules(monkeypatch):
    from app.features.scheduling import routes

    monkeypatch.setattr(repo, "list_kinds", AsyncMock(return_value=[]))
    create = AsyncMock(return_value=9)
    update = AsyncMock()
    monkeypatch.setattr(repo, "create_kind", create)
    monkeypatch.setattr(repo, "update_kind", update)
    monkeypatch.setattr(scheduling, "refresh_kinds", AsyncMock())
    values = scheduling.parse_kind_form(_form(customer_bookable="1", duration_options_json="[5, 15]", requires_phone="1"))
    await routes._store_kind(values, None, None)
    assert create.await_args.kwargs["rules"]["duration_options"] == [5, 15]
    await routes._store_kind(values, 9, {"is_default": False})
    assert update.await_args.kwargs["rules"]["requires_phone"] is True


def test_kind_json_includes_rules():
    from app.features.scheduling import routes

    data = routes._kind_json({"id": 1, "kind_key": "phone", "label": "Phone", "customer_bookable": True,
                              "duration_options": [5, 15], "default_duration_minutes": 15,
                              "default_labour_type_id": 2, "requires_phone": True, "requires_address": False})
    assert data["duration_options"] == [5, 15] and data["customer_bookable"] is True
    assert data["default_labour_type_id"] == 2 and data["requires_phone"] is True


def _render(name, **context):
    import app.main as main_module

    template = main_module.templates.env.get_template(name)
    return template.render(csrf_token="tok", static_url=lambda path: path, **context)


def test_kind_editor_shows_customer_booking_rules():
    kind = {"id": 3, "label": "Phone call", "tone": "success", "is_default": False, "appointment_count": 0,
            "customer_bookable": True, "duration_options": [5, 15, 30, 60], "default_duration_minutes": 15,
            "default_labour_type_id": 2, "requires_phone": True, "requires_address": False}
    html = _render("scheduling/_booking_kinds.html", booking_kinds=[], tones=scheduling.TONES, kinds_open=False,
                   kind_editing=kind, kind_errors={}, labour_types=[{"id": 2, "name": "Remote support"}])
    assert 'name="customer_bookable"' in html and "checked" in html.split('name="customer_bookable"')[1][:40]
    assert 'name="duration_options_json" value="[5, 15, 30, 60]"' in html
    assert '<option value="2" selected>Remote support</option>' in html
    assert 'name="requires_phone" value="1" checked' in html
    assert 'name="requires_address" value="1" checked' not in html
    assert "data-sch-durations" in html


def test_parse_kind_form_reads_rows_without_javascript():
    from starlette.datastructures import FormData

    form = FormData([("label", "Onsite"), ("tone", "warning"), ("customer_bookable", "1"),
                     ("duration_option", "120"), ("duration_option", "60"), ("duration_option", ""),
                     ("default_duration_minutes", "60")])
    values = scheduling.parse_kind_form(form)
    assert values["duration_options"] == [60, 120] and values["default_duration_minutes"] == 60

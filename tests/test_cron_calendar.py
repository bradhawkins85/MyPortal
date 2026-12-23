from datetime import datetime, timezone

import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "cron_calendar", Path("app/services/cron_calendar.py")
)
cron_calendar = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(cron_calendar)
build_calendar_events = cron_calendar.build_calendar_events
calculate_next_run = cron_calendar.calculate_next_run


def test_build_calendar_events_expands_cron_in_utc_order():
    tasks = [
        {
            "id": 1,
            "name": "Nightly sync",
            "command": "sync_staff",
            "cron": "0 0 * * *",
            "company_id": None,
            "company_name": "All companies",
            "active": True,
        },
        {
            "id": 2,
            "name": "Morning mail",
            "command": "sync_m365_mailboxes",
            "cron": "30 6 * * *",
            "company_id": 4,
            "company_name": "Example Co",
            "active": True,
        },
    ]

    events = build_calendar_events(
        tasks,
        start=datetime(2026, 7, 7, tzinfo=timezone.utc),
        end=datetime(2026, 7, 8, tzinfo=timezone.utc),
    )

    assert [event["title"] for event in events] == ["Morning mail"]
    assert events[0]["start"] == "2026-07-07T06:30:00+00:00"
    assert events[0]["company_name"] == "Example Co"


def test_build_calendar_events_skips_invalid_cron():
    events = build_calendar_events(
        [{"id": 1, "name": "Broken", "cron": "not a cron", "active": True}],
        start=datetime(2026, 7, 7, tzinfo=timezone.utc),
        end=datetime(2026, 7, 8, tzinfo=timezone.utc),
    )

    assert events == []


def test_build_calendar_events_uses_configured_cron_timezone():
    events = build_calendar_events(
        [
            {
                "id": 3,
                "name": "Evening Brisbane job",
                "command": "sync_staff",
                "cron": "1 18 * * *",
                "company_id": None,
                "company_name": "All companies",
                "active": True,
            }
        ],
        start=datetime(2026, 7, 7, tzinfo=timezone.utc),
        end=datetime(2026, 7, 8, tzinfo=timezone.utc),
        timezone_name="Australia/Brisbane",
    )

    assert len(events) == 1
    assert events[0]["start"] == "2026-07-07T08:01:00+00:00"


def test_build_calendar_events_falls_back_to_utc_for_invalid_timezone():
    events = build_calendar_events(
        [{"id": 4, "name": "UTC fallback", "cron": "1 18 * * *", "active": True}],
        start=datetime(2026, 7, 7, tzinfo=timezone.utc),
        end=datetime(2026, 7, 8, tzinfo=timezone.utc),
        timezone_name="Invalid/Timezone",
    )

    assert len(events) == 1
    assert events[0]["start"] == "2026-07-07T18:01:00+00:00"


def test_calculate_next_run_returns_utc_timestamp_for_configured_timezone():
    next_run = calculate_next_run(
        {"cron": "1 18 * * *"},
        reference=datetime(2026, 7, 7, tzinfo=timezone.utc),
        timezone_name="Australia/Brisbane",
    )

    assert next_run is not None
    assert next_run.isoformat() == "2026-07-07T08:01:00+00:00"


def test_calculate_next_run_returns_none_for_invalid_cron():
    assert calculate_next_run(
        {"cron": "not a cron"},
        reference=datetime(2026, 7, 7, tzinfo=timezone.utc),
    ) is None


def test_five_fields_and_explicit_wildcard_year_are_equivalent():
    reference = datetime(2026, 12, 31, 10, tzinfo=timezone.utc)
    five_fields = calculate_next_run({"cron": "0 9 1 1 *"}, reference=reference)
    six_fields = calculate_next_run({"cron": "0 9 1 1 * *"}, reference=reference)

    assert five_fields == six_fields == datetime(2027, 1, 1, 9, tzinfo=timezone.utc)


def test_specific_year_runs_once_then_has_no_future_occurrence():
    expression = {"cron": "0 9 1 1 * 2027"}
    assert calculate_next_run(
        expression, reference=datetime(2026, 1, 1, tzinfo=timezone.utc)
    ) == datetime(2027, 1, 1, 9, tzinfo=timezone.utc)
    assert calculate_next_run(
        expression, reference=datetime(2027, 1, 1, 9, tzinfo=timezone.utc)
    ) is None


def test_year_range_and_list_skip_excluded_years():
    ranged = {"cron": "0 9 1 1 * 2027-2029"}
    combined = {"cron": "0 9 1 1 * 2027,2029-2031"}

    assert calculate_next_run(
        ranged, reference=datetime(2027, 1, 2, tzinfo=timezone.utc)
    ) == datetime(2028, 1, 1, 9, tzinfo=timezone.utc)
    assert calculate_next_run(
        combined, reference=datetime(2027, 1, 2, tzinfo=timezone.utc)
    ) == datetime(2029, 1, 1, 9, tzinfo=timezone.utc)


def test_last_day_in_leap_year_includes_february_29():
    events = build_calendar_events(
        [{"id": 8, "name": "Month end", "cron": "0 9 L * * 2028", "active": True}],
        start=datetime(2028, 2, 1, tzinfo=timezone.utc),
        end=datetime(2028, 3, 1, tzinfo=timezone.utc),
    )

    assert [event["start"] for event in events] == ["2028-02-29T09:00:00+00:00"]


def _task(task_id: int, cron: str) -> dict:
    return {"id": task_id, "name": f"Task {task_id}", "command": "sync_staff", "cron": cron, "active": True}


def test_grouped_calendar_events_collapse_tasks_that_repeat_all_day():
    events = cron_calendar.build_grouped_calendar_events(
        [_task(1, "*/5 * * * *"), _task(2, "0 9 * * *")],
        start=datetime(2026, 7, 7, tzinfo=timezone.utc),
        end=datetime(2026, 7, 9, tzinfo=timezone.utc),
    )

    repeating = [event for event in events if event["repeating"]]
    single = [event for event in events if not event["repeating"]]
    assert {event["title"] for event in repeating} == {"Task 1"}
    assert len(repeating) < 5
    assert [event["title"] for event in single] == ["Task 2", "Task 2"]


def test_old_calendar_address_redirects_to_scheduled_tasks():
    source = Path("app/main.py").read_text(encoding="utf-8")
    route = source[source.index('@app.get("/admin/cron-calendar"'):][:500]
    assert "/admin/scheduled-tasks/calendar" in route
    assert "301" in route or "PERMANENTLY" in route

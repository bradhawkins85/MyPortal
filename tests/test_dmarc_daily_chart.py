"""Emails per day on the DMARC page and its PDF export."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.core.local_time import register
from app.repositories import dmarc as repo
from app.services.dmarc import daily_message_chart

TEMPLATES = Path(__file__).resolve().parents[1] / "app" / "templates"
START, END = datetime(2026, 12, 1), datetime(2026, 12, 11)


def _row(begin, end, messages) -> dict:
    return {"date_begin": begin, "date_end": end, "messages": messages}


def _counts(chart: dict) -> dict:
    return {item["date"].day: item["messages"] for item in chart["days"] if item["messages"]}


def test_every_day_is_listed_and_same_day_reports_are_added_together():
    chart = daily_message_chart(
        [
            _row(datetime(2026, 12, 3), datetime(2026, 12, 3, 23, 59, 59), 5),
            # Some providers end a day at the next midnight, or start it at another hour.
            _row(datetime(2026, 12, 3), datetime(2026, 12, 4), 7),
            _row(datetime(2026, 12, 4, 22), datetime(2026, 12, 5, 22), 4),
            # SQLite returns text.
            _row("2026-12-10 00:00:00", "2026-12-10 23:59:59", 1),
        ],
        START, END,
    )
    assert [item["date"] for item in chart["days"]] == [date(2026, 12, day) for day in range(1, 11)]
    assert _counts(chart) == {3: 12, 5: 4, 10: 1}
    assert chart["total"] == 17
    assert chart["outside"] == 0
    assert chart["busiest"] == {"date": date(2026, 12, 3), "messages": 12}


def test_reports_about_days_outside_the_range_are_not_moved_into_it():
    chart = daily_message_chart(
        [
            _row(datetime(2026, 11, 30), datetime(2026, 12, 1), 9),
            _row(datetime(2026, 12, 1), datetime(2026, 12, 2), 2),
        ],
        START, END,
    )
    assert _counts(chart) == {1: 2}
    assert chart["outside"] == 9


def test_a_range_that_ends_now_includes_today():
    now = datetime(2026, 12, 31, 3, 4)
    chart = daily_message_chart([], now - timedelta(days=30), now)
    assert (chart["days"][0]["date"], chart["days"][-1]["date"]) == (date(2026, 12, 1), date(2026, 12, 31))
    assert chart["total"] == 0


@pytest.mark.parametrize(
    ("peak", "ticks"),
    [(1, [0, 1]), (7, [0, 2, 4, 6, 8]), (12, [0, 5, 10, 15]), (1000, [0, 200, 400, 600, 800, 1000])],
)
def test_axis_uses_round_numbers_that_cover_the_busiest_day(peak, ticks):
    chart = daily_message_chart([_row(START, START, peak)], START, END)
    assert [tick["value"] for tick in chart["ticks"]] == ticks


@pytest.mark.parametrize("days", [1, 7, 30, 31, 366])
def test_dates_under_the_graph_stay_few(days):
    chart = daily_message_chart([], START, START + timedelta(days=days))
    assert len(chart["days"]) == days
    assert 1 <= sum(item["labelled"] for item in chart["days"]) <= 6


def test_counts_are_limited_to_the_company_dates_and_domain(monkeypatch):
    fetch_all = AsyncMock(return_value=[])
    monkeypatch.setattr(repo.db, "fetch_all", fetch_all)
    asyncio.run(repo.message_counts_by_period(42, START, END, "mail.example"))
    query, params = fetch_all.await_args.args
    assert params == (42, END, START, "mail.example", "mail.example")
    assert query.count("%s") == len(params)


def _section(chart: dict) -> str:
    source = (TEMPLATES / "dmarc" / "index.html").read_text(encoding="utf-8")
    start = source.index("{% if daily_messages.total %}")
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(default_for_string=True))
    register(env)
    block = source[start: source.index("{% if (metrics.total_messages or 0) > 0 %}")]
    return env.from_string(block).render(daily_messages=chart)


def test_page_shows_a_bar_and_a_figure_for_each_day():
    html = _section(daily_message_chart([_row(START, START, 1), _row(datetime(2026, 12, 2), datetime(2026, 12, 2), 1500)], START, END))
    assert html.count('class="dmarc-daily__bar"') == 2
    assert 'title="2026-12-01: 1 email"' in html
    assert 'title="2026-12-02: 1,500 emails"' in html
    assert html.count("<tr>") == 11
    assert "outside these dates" not in html


def test_page_leaves_the_graph_out_without_email():
    assert _section(daily_message_chart([], START, END)).strip() == ""

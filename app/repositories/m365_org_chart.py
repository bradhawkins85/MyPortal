"""Persistence for staff members hidden from a company's org chart."""

from __future__ import annotations

from app.core.database import db


async def list_hidden_staff_ids(company_id: int) -> set[int]:
    """Return the IDs of staff hidden from the company's org chart."""
    rows = await db.fetch_all(
        "SELECT staff_id FROM m365_org_chart_hidden_staff WHERE company_id = %s",
        (company_id,),
    )
    return {int(row["staff_id"]) for row in rows}


async def hide_staff(company_id: int, staff_id: int, user_id: int | None) -> bool:
    """Hide a staff member from the chart. Returns False when already hidden."""
    existing = await db.fetch_one(
        "SELECT id FROM m365_org_chart_hidden_staff WHERE company_id = %s AND staff_id = %s",
        (company_id, staff_id),
    )
    if existing:
        return False
    await db.execute(
        "INSERT INTO m365_org_chart_hidden_staff (company_id, staff_id, hidden_by) "
        "VALUES (%s, %s, %s)",
        (company_id, staff_id, user_id),
    )
    return True


async def show_staff(company_id: int, staff_id: int) -> None:
    """Show a previously hidden staff member on the chart again."""
    await db.execute(
        "DELETE FROM m365_org_chart_hidden_staff WHERE company_id = %s AND staff_id = %s",
        (company_id, staff_id),
    )

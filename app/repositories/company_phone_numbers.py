"""Labelled phone numbers belonging to companies."""

from __future__ import annotations

from typing import Any

from app.core.database import db


async def list_for_company(company_id: int) -> list[dict[str, Any]]:
    return await db.fetch_all(
        """SELECT id, company_id, label, phone
           FROM company_phone_numbers WHERE company_id = %s ORDER BY label, id""",
        (company_id,),
    )


async def list_all() -> list[dict[str, Any]]:
    return await db.fetch_all(
        "SELECT id, company_id, label, phone FROM company_phone_numbers ORDER BY company_id, label, id"
    )


async def get_for_company(company_id: int, phone_id: int) -> dict[str, Any] | None:
    return await db.fetch_one(
        """SELECT id, company_id, label, phone
           FROM company_phone_numbers WHERE company_id = %s AND id = %s""",
        (company_id, phone_id),
    )


async def create(company_id: int, *, label: str, phone: str) -> dict[str, Any]:
    phone_id = await db.execute_returning_lastrowid(
        "INSERT INTO company_phone_numbers (company_id, label, phone) VALUES (%s, %s, %s)",
        (company_id, label, phone),
    )
    return (await get_for_company(company_id, phone_id)) or {}


async def update(company_id: int, phone_id: int, *, label: str, phone: str) -> dict[str, Any] | None:
    if not await get_for_company(company_id, phone_id):
        return None
    await db.execute(
        """UPDATE company_phone_numbers SET label = %s, phone = %s, updated_at = CURRENT_TIMESTAMP
           WHERE company_id = %s AND id = %s""",
        (label, phone, company_id, phone_id),
    )
    return await get_for_company(company_id, phone_id)


async def delete(company_id: int, phone_id: int) -> bool:
    if not await get_for_company(company_id, phone_id):
        return False
    await db.execute(
        "DELETE FROM company_phone_numbers WHERE company_id = %s AND id = %s",
        (company_id, phone_id),
    )
    return True

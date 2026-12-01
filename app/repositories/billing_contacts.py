"""Repository for managing billing contacts."""
from __future__ import annotations

from typing import Any

from app.core.database import db


async def list_billing_contacts_for_company(company_id: int) -> list[dict[str, Any]]:
    """Get all billing contacts for a company.

    Staff billing contacts come first (with ``kind`` ``"staff"``), followed by
    custom email addresses (``kind`` ``"email"``, ``staff_id`` ``None``).
    """
    staff_contacts = await list_staff_billing_contacts_for_company(company_id)
    custom_contacts = await list_billing_contact_emails_for_company(company_id)
    return staff_contacts + custom_contacts


async def list_staff_billing_contacts_for_company(company_id: int) -> list[dict[str, Any]]:
    """Get the staff billing contacts for a company with staff details."""
    rows = await db.fetch_all(
        """
        SELECT 
            bc.id,
            bc.company_id,
            bc.staff_id,
            bc.created_at,
            s.email,
            s.first_name,
            s.last_name
        FROM billing_contacts bc
        JOIN staff s ON s.id = bc.staff_id
        WHERE bc.company_id = %s
        ORDER BY s.email
        """,
        (company_id,),
    )
    return [{**dict(row), "kind": "staff"} for row in rows]


def _custom_contact(row: Any) -> dict[str, Any]:
    data = dict(row)
    return {
        "kind": "email",
        "email_id": int(data["id"]),
        "company_id": data.get("company_id"),
        "staff_id": None,
        "email": data.get("email"),
        "name": data.get("name"),
        "first_name": data.get("name"),
        "last_name": None,
        "created_at": data.get("created_at"),
    }


async def list_billing_contact_emails_for_company(
    company_id: int,
) -> list[dict[str, Any]]:
    """Get the custom (non-staff) billing email addresses for a company."""
    rows = await db.fetch_all(
        """
        SELECT id, company_id, email, name, created_at
        FROM billing_contact_emails
        WHERE company_id = %s
        ORDER BY email
        """,
        (company_id,),
    )
    return [_custom_contact(row) for row in rows]


async def get_billing_contact_email(
    company_id: int, email: str
) -> dict[str, Any] | None:
    """Return the custom billing email matching ``email`` (case-insensitive)."""
    row = await db.fetch_one(
        """
        SELECT id, company_id, email, name, created_at
        FROM billing_contact_emails
        WHERE company_id = %s AND LOWER(email) = LOWER(%s)
        """,
        (company_id, email),
    )
    return _custom_contact(row) if row else None


async def add_billing_contact_email(
    company_id: int, email: str, name: str | None = None
) -> dict[str, Any]:
    """Add a custom billing email address for a company."""
    existing = await get_billing_contact_email(company_id, email)
    if existing:
        return existing
    await db.execute(
        """
        INSERT INTO billing_contact_emails (company_id, email, name)
        VALUES (%s, %s, %s)
        """,
        (company_id, email, name),
    )
    return await get_billing_contact_email(company_id, email) or {}


async def remove_billing_contact_email(company_id: int, email_id: int) -> None:
    """Remove a custom billing email address from a company."""
    await db.execute(
        "DELETE FROM billing_contact_emails WHERE company_id = %s AND id = %s",
        (company_id, email_id),
    )


async def add_billing_contact(company_id: int, staff_id: int) -> dict[str, Any]:
    """Add a staff member as a billing contact for a company."""
    await db.execute(
        """
        INSERT INTO billing_contacts (company_id, staff_id)
        VALUES (%s, %s)
        ON DUPLICATE KEY UPDATE company_id = company_id
        """,
        (company_id, staff_id),
    )
    
    row = await db.fetch_one(
        """
        SELECT 
            bc.id,
            bc.company_id,
            bc.staff_id,
            bc.created_at,
            s.email,
            s.first_name,
            s.last_name
        FROM billing_contacts bc
        JOIN staff s ON s.id = bc.staff_id
        WHERE bc.company_id = %s AND bc.staff_id = %s
        """,
        (company_id, staff_id),
    )
    return {**dict(row), "kind": "staff"} if row else {}


async def remove_billing_contact(company_id: int, staff_id: int) -> None:
    """Remove a staff member as a billing contact for a company."""
    await db.execute(
        "DELETE FROM billing_contacts WHERE company_id = %s AND staff_id = %s",
        (company_id, staff_id),
    )


async def get_billing_contacts_for_companies(
    company_ids: list[int],
) -> dict[int, list[dict[str, Any]]]:
    """Get billing contacts for multiple companies.
    
    Returns a dictionary mapping company_id to list of contact dictionaries.
    Each contact dictionary contains staff_id and email.
    """
    if not company_ids:
        return {}
    
    placeholders = ", ".join(["%s"] * len(company_ids))
    staff_sql = "SELECT bc.company_id, bc.staff_id, s.email FROM billing_contacts bc JOIN staff s ON s.id = bc.staff_id WHERE bc.company_id IN (" + placeholders + ") ORDER BY bc.company_id, s.email"  # nosec B608 - placeholders only
    rows = await db.fetch_all(staff_sql, tuple(company_ids))

    custom_sql = "SELECT company_id, email FROM billing_contact_emails WHERE company_id IN (" + placeholders + ") ORDER BY company_id, email"  # nosec B608 - placeholders only
    custom_rows = await db.fetch_all(custom_sql, tuple(company_ids))

    result: dict[int, list[dict[str, Any]]] = {}
    seen: dict[int, set[str]] = {}
    for row, staff_id in [
        *((row, int(row["staff_id"])) for row in rows),
        *((row, None) for row in custom_rows),
    ]:
        company_id = int(row["company_id"])
        email = str(row["email"] or "").strip()
        if not email or email.lower() in seen.setdefault(company_id, set()):
            continue
        seen[company_id].add(email.lower())
        result.setdefault(company_id, []).append({
            "staff_id": staff_id,
            "email": email,
        })

    return result

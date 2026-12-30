"""Access reviews: settings, the lists being reviewed, and the reviewer's answers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any

from app.core.database import db

PREPARING, OPEN, COMPLETED = "preparing", "open", "completed"
CANCELLED, NOT_FINISHED, FAILED = "cancelled", "not_finished", "failed"

ACCOUNTS, GROUP, MAILBOX = "accounts", "group", "mailbox"

INSERT_BATCH = 100

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": False, "months": 3, "next_on": None, "reviewer_staff_id": None,
    "include_groups": True, "include_mailboxes": True,
}


def _day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str) and value:
        return date.fromisoformat(value[:10])
    return value or None


def _settings(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "enabled": bool(row["enabled"]), "months": int(row["months"]), "next_on": _day(row["next_on"]),
        "reviewer_staff_id": row["reviewer_staff_id"], "include_groups": bool(row["include_groups"]),
        "include_mailboxes": bool(row["include_mailboxes"]),
    }


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


async def get_settings(company_id: int) -> dict[str, Any]:
    row = await db.fetch_one("SELECT * FROM access_review_settings WHERE company_id = ?", (company_id,))
    return _settings(row) if row else dict(DEFAULT_SETTINGS)


async def save_settings(company_id: int, settings: Mapping[str, Any], now: datetime) -> None:
    values = (
        int(settings["enabled"]), settings["months"], settings["next_on"], settings["reviewer_staff_id"],
        int(settings["include_groups"]), int(settings["include_mailboxes"]), now, company_id,
    )
    if await db.fetch_one("SELECT company_id FROM access_review_settings WHERE company_id = ?", (company_id,)):
        await db.execute(
            "UPDATE access_review_settings SET enabled = ?, months = ?, next_on = ?, reviewer_staff_id = ?, "
            "include_groups = ?, include_mailboxes = ?, updated_at = ? WHERE company_id = ?",
            values,
        )
        return
    await db.execute(
        "INSERT INTO access_review_settings (enabled, months, next_on, reviewer_staff_id, include_groups, "
        "include_mailboxes, updated_at, company_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        values,
    )


async def list_due_companies(today: date) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT s.company_id, s.next_on, s.months FROM access_review_settings s "
        "JOIN companies c ON c.id = s.company_id "
        "WHERE s.enabled = 1 AND s.next_on IS NOT NULL AND s.next_on <= ? AND (c.archived = 0 OR c.archived IS NULL) ORDER BY s.company_id",
        (today,),
    )
    return [{**dict(row), "next_on": _day(row["next_on"])} for row in rows]


async def move_next_date(company_id: int, current: date | None, following: date) -> bool:
    """Set the next review's date. ``False`` when someone else already moved it."""
    if current is None:
        return False
    return await db.execute_rowcount(
        "UPDATE access_review_settings SET next_on = ? WHERE company_id = ? AND next_on = ?",
        (following, company_id, current),
    ) == 1


# --------------------------------------------------------------------------- #
# Reviews
# --------------------------------------------------------------------------- #


async def create_review(values: Mapping[str, Any]) -> int | None:
    """Add a review that is getting its lists. ``None`` when the company already has one under way."""
    try:
        return await db.execute_returning_lastrowid(
            "INSERT INTO access_reviews (company_id, active_company_id, status, token, reviewer_staff_id, "
            "reviewer_name, reviewer_email, include_groups, include_mailboxes, created_at, created_by) "
            "VALUES (?, ?, 'preparing', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                values["company_id"], values["company_id"], values["token"], values["reviewer_staff_id"],
                values["reviewer_name"], values["reviewer_email"], int(values["include_groups"]),
                int(values["include_mailboxes"]), values["created_at"], values["created_by"],
            ),
        )
    except Exception:
        if await get_active(int(values["company_id"])):
            return None
        raise


async def add_failed_review(company_id: int, token: str, error: str, now: datetime) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO access_reviews (company_id, status, token, error, created_at) VALUES (?, 'failed', ?, ?, ?)",
        (company_id, token, error, now),
    )


async def get_review(company_id: int, review_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM access_reviews WHERE id = ? AND company_id = ?", (review_id, company_id))
    return dict(row) if row else None


async def get_by_id(review_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM access_reviews WHERE id = ?", (review_id,))
    return dict(row) if row else None


async def get_by_token(token: str) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM access_reviews WHERE token = ?", (token,))
    return dict(row) if row else None


async def get_active(company_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one("SELECT * FROM access_reviews WHERE active_company_id = ?", (company_id,))
    return dict(row) if row else None


async def list_reviews(company_id: int, limit: int = 100) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT r.*, "
        "(SELECT COUNT(*) FROM access_review_sections s WHERE s.review_id = r.id) AS section_count, "
        "(SELECT COUNT(*) FROM access_review_sections s WHERE s.review_id = r.id AND s.checked_at IS NOT NULL) AS checked_count, "
        "(SELECT COUNT(*) FROM access_review_people p WHERE p.review_id = r.id AND p.remove_access = 1) AS removal_count, "
        "(SELECT COUNT(*) FROM access_review_people p WHERE p.review_id = r.id AND p.remove_access = 1 "
        "AND p.done_at IS NOT NULL) AS done_count "
        "FROM access_reviews r WHERE r.company_id = ? ORDER BY r.id DESC LIMIT ?",
        (company_id, limit),
    )
    return [dict(row) for row in rows]


async def list_needing_work(now: datetime, remind_opened_before: datetime) -> list[int]:
    """Reviews the background job still has something to do for."""
    rows = await db.fetch_all(
        "SELECT id FROM access_reviews WHERE (busy_until IS NULL OR busy_until <= ?) AND ("
        "status = 'preparing' "
        "OR (status = 'open' AND emailed_at IS NULL) "
        "OR (status = 'open' AND reminders_sent = 0 AND opened_at <= ?) "
        "OR (status = 'open' AND reminders_sent < 2 AND due_at <= ?) "
        "OR (status = 'completed' AND reported_at IS NULL)) ORDER BY id",
        (now, remind_opened_before, now),
    )
    return [int(row["id"]) for row in rows]


async def claim(review_id: int, now: datetime, until: datetime) -> bool:
    """Take a review for one step of work, so two processes don't both do it."""
    return await db.execute_rowcount(
        "UPDATE access_reviews SET busy_until = ? WHERE id = ? AND (busy_until IS NULL OR busy_until <= ?)",
        (until, review_id, now),
    ) == 1


async def release(review_id: int, until: datetime | None = None) -> None:
    await db.execute("UPDATE access_reviews SET busy_until = ? WHERE id = ?", (until, review_id))


async def replace_sections(review_id: int, sections: Iterable[Mapping[str, Any]]) -> None:
    """Store the snapshot, replacing what an interrupted attempt left."""
    await db.execute("DELETE FROM access_review_people WHERE review_id = ?", (review_id,))
    await db.execute("DELETE FROM access_review_sections WHERE review_id = ?", (review_id,))
    for position, section in enumerate(sections):
        section_id = await db.execute_returning_lastrowid(
            "INSERT INTO access_review_sections (review_id, kind, name, detail, position) VALUES (?, ?, ?, ?, ?)",
            (review_id, section["kind"], section["name"], section["detail"], position),
        )
        people = section["people"]
        for start in range(0, len(people), INSERT_BATCH):
            batch = people[start:start + INSERT_BATCH]
            # Only placeholders are generated; every value is bound.
            await db.execute(  # nosec B608
                "INSERT INTO access_review_people (review_id, section_id, name, account, details, last_sign_in_at) VALUES "  # nosec B608
                + ", ".join(["(?, ?, ?, ?, ?, ?)"] * len(batch)),
                tuple(
                    value for person in batch for value in (
                        review_id, section_id, person["name"], person["account"], person["details"],
                        person["last_sign_in_at"],
                    )
                ),
            )


async def open_review(review_id: int, *, source: str, note: str | None, now: datetime, due_at: datetime) -> bool:
    return await db.execute_rowcount(
        "UPDATE access_reviews SET status = 'open', source = ?, note = ?, opened_at = ?, due_at = ? "
        "WHERE id = ? AND status = 'preparing'",
        (source, note, now, due_at, review_id),
    ) == 1


async def prepare_failed(review_id: int, error: str, *, give_up_after: int, retry_at: datetime) -> bool:
    """Note a failed attempt. ``True`` when that was the last one."""
    await db.execute(
        "UPDATE access_reviews SET prepare_attempts = prepare_attempts + 1, error = ?, busy_until = ? "
        "WHERE id = ? AND status = 'preparing'",
        (error, retry_at, review_id),
    )
    return await db.execute_rowcount(
        "UPDATE access_reviews SET status = 'failed', active_company_id = NULL WHERE id = ? AND status = 'preparing' "
        "AND prepare_attempts >= ?",
        (review_id, give_up_after),
    ) == 1


async def close_review(review_id: int, status: str) -> bool:
    """End a review that wasn't finished: cancelled, or replaced by the next one."""
    return await db.execute_rowcount(
        "UPDATE access_reviews SET status = ?, active_company_id = NULL, code_hash = NULL "
        "WHERE id = ? AND status IN ('preparing', 'open')",
        (status, review_id),
    ) == 1


async def mark_emailed(review_id: int, now: datetime) -> None:
    await db.execute("UPDATE access_reviews SET emailed_at = ? WHERE id = ?", (now, review_id))


async def set_reminders_sent(review_id: int, count: int) -> None:
    await db.execute("UPDATE access_reviews SET reminders_sent = ? WHERE id = ?", (count, review_id))


async def change_reviewer(
    review_id: int, *, staff_id: int, name: str, email: str, token: str, now: datetime, due_at: datetime
) -> None:
    """Hand an open review to someone else, with the full time to answer. The old link and code stop working."""
    await db.execute(
        "UPDATE access_reviews SET reviewer_staff_id = ?, reviewer_name = ?, reviewer_email = ?, token = ?, "
        "opened_at = ?, due_at = ?, reminders_sent = 0, code_hash = NULL, codes_sent = 0, code_window_at = NULL "
        "WHERE id = ? AND status = 'open'",
        (staff_id, name, email, token, now, due_at, review_id),
    )


# --------------------------------------------------------------------------- #
# The reviewer's code
# --------------------------------------------------------------------------- #


async def take_code_allowance(review_id: int, *, limit: int, now: datetime, window_start: datetime) -> bool:
    """Count one emailed code. ``False`` once this hour's are used up."""
    await db.execute(
        "UPDATE access_reviews SET codes_sent = 0, code_window_at = ? "
        "WHERE id = ? AND (code_window_at IS NULL OR code_window_at <= ?)",
        (now, review_id, window_start),
    )
    return await db.execute_rowcount(
        "UPDATE access_reviews SET codes_sent = codes_sent + 1 WHERE id = ? AND codes_sent < ? AND status = 'open'",
        (review_id, limit),
    ) == 1


async def set_code(review_id: int, code_hash: str, expires_at: datetime) -> None:
    await db.execute(
        "UPDATE access_reviews SET code_hash = ?, code_expires_at = ?, code_attempts = 0 WHERE id = ?",
        (code_hash, expires_at, review_id),
    )


async def take_code_attempt(review_id: int, *, limit: int, now: datetime) -> bool:
    return await db.execute_rowcount(
        "UPDATE access_reviews SET code_attempts = code_attempts + 1 "
        "WHERE id = ? AND code_hash IS NOT NULL AND code_attempts < ? AND code_expires_at > ?",
        (review_id, limit, now),
    ) == 1


async def use_code(review_id: int, code_hash: str) -> bool:
    return await db.execute_rowcount(
        "UPDATE access_reviews SET code_hash = NULL WHERE id = ? AND code_hash = ?", (review_id, code_hash)
    ) == 1


# --------------------------------------------------------------------------- #
# Lists and answers
# --------------------------------------------------------------------------- #


async def list_sections(review_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT s.*, "
        "(SELECT COUNT(*) FROM access_review_people p WHERE p.section_id = s.id) AS people_count, "
        "(SELECT COUNT(*) FROM access_review_people p WHERE p.section_id = s.id AND p.remove_access = 1) AS removal_count "
        "FROM access_review_sections s WHERE s.review_id = ? ORDER BY s.position",
        (review_id,),
    )
    return [dict(row) for row in rows]


async def list_people(review_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT * FROM access_review_people WHERE review_id = ? ORDER BY section_id, name, id", (review_id,)
    )
    return [dict(row) for row in rows]


async def save_section(review_id: int, section_id: int, remove_ids: set[int], now: datetime) -> bool:
    """Store the answers for one list. ``False`` when it isn't open any more, or isn't in this review."""
    if await db.execute_rowcount(
        "UPDATE access_review_sections SET checked_at = ?, revision = revision + 1 WHERE id = ? AND review_id = ? "
        "AND EXISTS (SELECT 1 FROM access_reviews r WHERE r.id = ? AND r.status = 'open')",
        (now, section_id, review_id, review_id),
    ) != 1:
        return False
    chosen = sorted(remove_ids)
    # Only placeholders are generated; every value is bound.
    ticked = "id IN (" + ", ".join(["?"] * len(chosen)) + ")" if chosen else "1 = 0"
    await db.execute(
        "UPDATE access_review_people SET remove_access = CASE WHEN " + ticked + " THEN 1 ELSE 0 END "  # nosec B608
        "WHERE section_id = ? AND review_id = ? "
        "AND EXISTS (SELECT 1 FROM access_reviews r WHERE r.id = ? AND r.status = 'open')",
        (*chosen, section_id, review_id, review_id),
    )
    return True


async def complete(review_id: int, *, comment: str | None, ip: str | None, now: datetime) -> bool:
    """Finish an open review whose lists have all been checked."""
    return await db.execute_rowcount(
        "UPDATE access_reviews SET status = 'completed', active_company_id = NULL, completed_at = ?, reviewer_comment = ?, "
        "completed_ip = ?, busy_until = NULL, code_hash = NULL WHERE id = ? AND status = 'open' "
        "AND NOT EXISTS (SELECT 1 FROM access_review_sections s WHERE s.review_id = ? AND s.checked_at IS NULL)",
        (now, comment, ip, review_id, review_id),
    ) == 1


async def mark_reported(review_id: int, now: datetime, ticket_id: int | None) -> None:
    await db.execute(
        "UPDATE access_reviews SET reported_at = ?, ticket_id = ?, busy_until = NULL WHERE id = ?",
        (now, ticket_id, review_id),
    )


async def set_done(review_id: int, person_id: int, *, user_id: int | None, now: datetime | None) -> bool:
    """Mark one removal of a finished review as done, or as not done."""
    person = await db.fetch_one(
        "SELECT p.id FROM access_review_people p JOIN access_reviews r ON r.id = p.review_id "
        "WHERE p.id = ? AND p.review_id = ? AND p.remove_access = 1 AND r.status = 'completed'",
        (person_id, review_id),
    )
    if not person:
        return False
    await db.execute(
        "UPDATE access_review_people SET done_at = ?, done_by = ? WHERE id = ?",
        (now, user_id if now else None, person_id),
    )
    return True


# --------------------------------------------------------------------------- #
# What a review is made from
# --------------------------------------------------------------------------- #


async def is_connected(company_id: int) -> bool:
    return bool(await db.fetch_one(
        "SELECT company_id FROM company_m365_credentials WHERE company_id = ?", (company_id,)
    ))


async def mailbox_access_read_at(company_id: int) -> datetime | str | None:
    """When who can open each mailbox was last read in full."""
    row = await db.fetch_one(
        "SELECT last_success_at FROM m365_mailbox_sync_state WHERE company_id = ? AND category = 'direct_permissions'",
        (company_id,),
    )
    return row["last_success_at"] if row else None


async def list_shared_mailbox_access(company_id: int) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT b.user_principal_name AS mailbox, b.display_name, m.member_upn, m.member_display_name "
        "FROM m365_mailboxes b JOIN m365_mailbox_members m "
        "ON m.company_id = b.company_id AND LOWER(m.mailbox_email) = LOWER(b.user_principal_name) "
        "WHERE b.company_id = ? AND b.mailbox_type = 'SharedMailbox' "
        "ORDER BY b.display_name, b.user_principal_name, m.member_display_name",
        (company_id,),
    )
    return [dict(row) for row in rows]


async def list_reviewers(company_id: int) -> list[dict[str, Any]]:
    """Current staff with an email address: the people who can be asked."""
    rows = await db.fetch_all(
        "SELECT id, first_name, last_name, email, job_title FROM staff WHERE company_id = ? AND enabled = 1 "
        "AND COALESCE(is_ex_staff, 0) = 0 AND email IS NOT NULL AND email <> '' ORDER BY first_name, last_name",
        (company_id,),
    )
    return [
        {
            "id": int(row["id"]), "email": str(row["email"]).strip().lower(), "job_title": row["job_title"] or "",
            "name": " ".join(filter(None, (row["first_name"], row["last_name"]))).strip() or str(row["email"]),
        }
        for row in rows
    ]

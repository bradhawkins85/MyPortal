"""Find users and staff contacts by phone number, whatever format it was saved in.

Incoming numbers (SMS senders, call recordings) arrive in E.164 form such as
``+61400000000`` while contacts may be saved as ``0400 000 000``,
``+61 (0) 400 000 000`` or with non-breaking spaces copied in from another
system. Numbers are therefore compared on their digits alone: the database
narrows the rows to those containing the caller's last nine digits in order,
with anything between them, and the match is confirmed here.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from app.core.database import db
from app.core.phone_utils import phone_match_variants

NATIONAL_NUMBER_DIGITS = 9
MIN_NUMBER_DIGITS = 6


def phone_digits(value: Any) -> str:
    """ASCII digits only, so any spacing, punctuation or invisible characters are ignored."""
    return re.sub(r"[^0-9]", "", str(value or ""))


def digits_like_pattern(digits: str) -> str:
    """LIKE pattern matching ``digits`` in order with anything between them."""
    return "%" + "%".join(digits)


def pick_phone_match(
    rows: Iterable[Mapping[str, Any]], columns: tuple[str, ...], phone: str
) -> Mapping[str, Any] | None:
    """Choose the row holding ``phone``, preferring a full-number match.

    A full match is the number as given or its international/national form;
    otherwise the first row whose last nine digits agree is returned.
    """
    sender = phone_digits(phone)
    if len(sender) < NATIONAL_NUMBER_DIGITS:
        return None
    variants = set(phone_match_variants(phone)) | {sender}
    national = sender[-NATIONAL_NUMBER_DIGITS:]
    rows = list(rows)
    suffix_match = None
    for column in columns:
        for row in rows:
            stored = phone_digits(row.get(column))
            if len(stored) < NATIONAL_NUMBER_DIGITS:
                continue
            if stored in variants:
                return row
            if suffix_match is None and stored[-NATIONAL_NUMBER_DIGITS:] == national:
                suffix_match = row
    return suffix_match


def _national_pattern(phone: str) -> str | None:
    digits = phone_digits(phone)
    if len(digits) < NATIONAL_NUMBER_DIGITS:
        return None
    return digits_like_pattern(digits[-NATIONAL_NUMBER_DIGITS:])


async def find_user_by_phone(phone: str) -> Mapping[str, Any] | None:
    """Return ``{id, company_id, mobile_phone}`` of the user whose mobile is ``phone``."""
    pattern = _national_pattern(phone)
    if pattern is None:
        return None
    rows = await db.fetch_all(
        "SELECT id, company_id, mobile_phone FROM users "
        "WHERE mobile_phone LIKE %s ORDER BY id ASC LIMIT 50",
        (pattern,),
    )
    return pick_phone_match(rows or [], ("mobile_phone",), phone)


async def find_staff_by_phone(phone: str, *, include_landline: bool = True) -> Mapping[str, Any] | None:
    """Return ``{id, company_id, ...}`` of the staff contact whose number is ``phone``.

    Mobile numbers are preferred over landlines.
    """
    pattern = _national_pattern(phone)
    if pattern is None:
        return None
    if include_landline:
        rows = await db.fetch_all(
            "SELECT id, company_id, mobile_phone, landline_phone FROM staff "
            "WHERE mobile_phone LIKE %s OR landline_phone LIKE %s ORDER BY id ASC LIMIT 50",
            (pattern, pattern),
        )
        return pick_phone_match(rows or [], ("mobile_phone", "landline_phone"), phone)
    rows = await db.fetch_all(
        "SELECT id, company_id, mobile_phone FROM staff "
        "WHERE mobile_phone LIKE %s ORDER BY id ASC LIMIT 50",
        (pattern,),
    )
    return pick_phone_match(rows or [], ("mobile_phone",), phone)


SMS_CONTACT_SEARCH_LIMIT = 10
_SMS_CONTACT_TERMS = 4
_SMS_CONTACT_LOOKUP_ROWS = 500


def _contact_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    name = " ".join(
        part for part in (str(row.get("first_name") or "").strip(), str(row.get("last_name") or "").strip()) if part
    )
    return {
        "staff_id": int(row["id"]),
        "name": name or str(row.get("email") or "").strip() or None,
        "company_name": (str(row.get("company_name") or "").strip() or None),
        "number": str(row.get("mobile_phone") or "").strip(),
    }


def _escape_like(term: str) -> str:
    """Escape LIKE wildcards with ``!`` (backslash is a string escape in MySQL)."""
    return term.replace("!", "!!").replace("%", "!%").replace("_", "!_")


async def search_sms_contacts(query: str, *, limit: int = SMS_CONTACT_SEARCH_LIMIT) -> list[dict[str, Any]]:
    """Enabled staff with a mobile number matching ``query`` by name, email, company or number.

    Words in the query must each match the first name, last name, email or
    company name. A query of digits matches mobile numbers in any spelling.
    """
    needle = (query or "").strip()[:100]
    limit = max(1, min(int(limit), 25))
    if not needle:
        return []
    clauses = [
        "s.enabled = 1",
        "s.mobile_phone IS NOT NULL",
        "s.mobile_phone <> ''",
    ]
    params: list[Any] = []
    digits = phone_digits(needle)
    number_search = not any(ch.isalpha() for ch in needle) and len(digits) >= 3
    if number_search:
        clauses.append("s.mobile_phone LIKE ?")
        params.append(digits_like_pattern(digits.lstrip("0") or digits) + "%")
    else:
        terms = [term for term in needle.split() if term][:_SMS_CONTACT_TERMS]
        if not terms:
            return []
        for term in terms:
            clauses.append(
                "(s.first_name LIKE ? ESCAPE '!' OR s.last_name LIKE ? ESCAPE '!' "
                "OR s.email LIKE ? ESCAPE '!' OR c.name LIKE ? ESCAPE '!')"
            )
            pattern = "%" + _escape_like(term) + "%"
            params.extend((pattern, pattern, pattern, pattern))
    rows = await db.fetch_all(
        "SELECT s.id, s.first_name, s.last_name, s.email, s.mobile_phone, c.name AS company_name "  # nosec B608 - literal fragments only; values bound
        "FROM staff s LEFT JOIN companies c ON c.id = s.company_id WHERE "
        + " AND ".join(clauses)
        + " ORDER BY s.first_name ASC, s.last_name ASC, s.id ASC LIMIT ?",
        tuple(params) + (_SMS_CONTACT_LOOKUP_ROWS if number_search else limit,),
    )
    rows = list(rows or [])
    if number_search:
        wanted = digits.lstrip("0") or digits
        rows = [row for row in rows if wanted in phone_digits(row.get("mobile_phone"))]
    return [_contact_from_row(row) for row in rows[:limit]]


async def find_sms_contacts_by_phones(phones: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Map each phone number to the enabled staff contact whose mobile it is.

    One query covers every number; numbers without a match are left out.
    """
    wanted: dict[str, str] = {}
    for phone in phones:
        pattern = _national_pattern(phone) if phone else None
        if pattern is not None:
            wanted[phone] = pattern
    if not wanted:
        return {}
    patterns = sorted(set(wanted.values()))
    rows = await db.fetch_all(
        "SELECT s.id, s.first_name, s.last_name, s.email, s.mobile_phone, c.name AS company_name "  # nosec B608 - literal fragments and generated placeholders; values bound
        "FROM staff s LEFT JOIN companies c ON c.id = s.company_id "
        "WHERE s.enabled = 1 AND ("
        + " OR ".join("s.mobile_phone LIKE ?" for _ in patterns)
        + ") ORDER BY s.id ASC LIMIT ?",
        tuple(patterns) + (_SMS_CONTACT_LOOKUP_ROWS,),
    )
    rows = list(rows or [])
    found: dict[str, dict[str, Any]] = {}
    for phone in wanted:
        match = pick_phone_match(rows, ("mobile_phone",), phone)
        if match is not None:
            found[phone] = _contact_from_row(match)
    return found

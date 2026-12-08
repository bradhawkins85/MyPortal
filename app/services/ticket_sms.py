"""SMS contact numbers stored on a ticket.

A ticket's ``sms_contact`` holds one or more phone numbers separated by
commas, and ``sms_enabled`` says whether replies are texted by default. The
numbers are editable in Ticket details (saving a changed list switches SMS on);
technicians choose per reply with *Send as SMS*. Both are exposed to ticket
automations. Inbound SMS from a number with no MyPortal contact are threaded by
these numbers.
"""

from __future__ import annotations

import re
from typing import Any

from app.core.database import db
from app.repositories.phone_contacts import (
    MIN_NUMBER_DIGITS,
    NATIONAL_NUMBER_DIGITS,
    phone_digits,
)

SMS_CONTACT_MAX_LENGTH = 255
MAX_NUMBER_DIGITS = 15

_SEPARATORS = re.compile(r"[,;\n]+")


def _canonical_number(value: str) -> str:
    digits = phone_digits(value)
    if len(digits) < MIN_NUMBER_DIGITS or len(digits) > MAX_NUMBER_DIGITS:
        raise ValueError(f"“{value.strip()}” is not a valid phone number.")
    return f"+{digits}" if value.strip().startswith("+") else digits


def normalise_sms_contact(value: Any) -> str | None:
    """Clean a comma-separated list of numbers into ``"+614…, 0400…"`` form.

    Spacing and punctuation inside each number are removed, a leading ``+`` is
    kept and duplicates are dropped. Raises ``ValueError`` for an entry that is
    not a phone number or when the list is too long to store.
    """

    if value is None:
        return None
    numbers: list[str] = []
    seen: set[str] = set()
    for part in _SEPARATORS.split(str(value)):
        if not part.strip():
            continue
        number = _canonical_number(part)
        key = phone_digits(number)
        if key in seen:
            continue
        seen.add(key)
        numbers.append(number)
    if not numbers:
        return None
    joined = ", ".join(numbers)
    if len(joined) > SMS_CONTACT_MAX_LENGTH:
        raise ValueError(f"SMS contact must be {SMS_CONTACT_MAX_LENGTH} characters or fewer.")
    return joined


def sms_contact_numbers(value: Any) -> list[str]:
    """The numbers in a stored ``sms_contact`` value, skipping unusable entries."""

    if not value:
        return []
    numbers: list[str] = []
    for part in _SEPARATORS.split(str(value)):
        part = part.strip()
        if len(phone_digits(part)) >= MIN_NUMBER_DIGITS:
            numbers.append(part)
    return numbers


def numbers_match(left: Any, right: Any) -> bool:
    """Whether two numbers are the same phone, comparing the national digits.

    ``+61400000000``, ``61400000000`` and ``0400 000 000`` all match.
    """

    a, b = phone_digits(left), phone_digits(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) < NATIONAL_NUMBER_DIGITS or len(b) < NATIONAL_NUMBER_DIGITS:
        return False
    return a[-NATIONAL_NUMBER_DIGITS:] == b[-NATIONAL_NUMBER_DIGITS:]


def sms_contact_has_number(sms_contact: Any, phone: Any) -> bool:
    return any(numbers_match(number, phone) for number in sms_contact_numbers(sms_contact))


def add_number(sms_contact: Any, phone: str) -> str | None:
    """``sms_contact`` with ``phone`` added, or ``None`` when it already holds it."""

    if sms_contact_has_number(sms_contact, phone):
        return None
    existing = sms_contact_numbers(sms_contact)
    candidate = ", ".join([*existing, phone])
    try:
        return normalise_sms_contact(candidate)
    except ValueError:
        return None


def is_sms_enabled(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "on", "yes"}
    return bool(value)


async def find_open_ticket_id_by_sms_contact(phone: str) -> int | None:
    """The most recently updated open ticket whose SMS contact holds ``phone``.

    The database narrows the rows to those containing the number's last nine
    digits; the match is confirmed here so ``0400…`` and ``+61400…`` agree.
    """

    digits = phone_digits(phone)
    if len(digits) < MIN_NUMBER_DIGITS:
        return None
    needle = digits[-NATIONAL_NUMBER_DIGITS:]
    rows = await db.fetch_all(
        """
        SELECT id, sms_contact FROM tickets
        WHERE sms_contact LIKE %s
          AND LOWER(COALESCE(status, '')) NOT IN ('closed', 'resolved')
        ORDER BY updated_at DESC, id DESC
        LIMIT 50
        """,
        (f"%{needle}%",),
    )
    for row in rows or []:
        if sms_contact_has_number(row.get("sms_contact"), phone):
            return int(row["id"])
    return None

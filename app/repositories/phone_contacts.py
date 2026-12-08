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

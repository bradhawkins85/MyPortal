"""Utility functions for phone number handling and E.164 formatting."""
from __future__ import annotations

import re

import phonenumbers
from phonenumbers import NumberParseException


def normalize_to_e164(phone_number: str, default_region: str = "AU") -> str | None:
    """
    Normalize a phone number to E.164 format.
    
    E.164 format is the international standard for phone numbers: +[country code][number]
    Example: +61412345678 for Australian mobile, +14155551234 for US number
    
    Args:
        phone_number: The phone number to normalize (can be in various formats)
        default_region: ISO 3166-1 alpha-2 country code to use when parsing 
                       numbers without country code (default: "AU" for Australia)
    
    Returns:
        The phone number in E.164 format (with + prefix), or None if invalid
    
    Examples:
        >>> normalize_to_e164("0412345678")  # Australian mobile
        '+61412345678'
        >>> normalize_to_e164("+61 412 345 678")
        '+61412345678'
        >>> normalize_to_e164("(415) 555-1234", default_region="US")
        '+14155551234'
    """
    if not phone_number:
        return None
    
    try:
        # Parse the phone number
        parsed = phonenumbers.parse(phone_number, default_region)
        
        # Validate that it's a possible number
        if not phonenumbers.is_possible_number(parsed):
            return None
        
        # Format to E.164
        return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    
    except NumberParseException:
        # If parsing fails, return None
        return None


def phone_match_variants(phone_number: str, default_region: str = "AU") -> list[str]:
    """Return digit-only spellings of ``phone_number`` to compare stored numbers against.

    Stored numbers may be international (``61400000000``) or national with a
    trunk prefix (``0400000000``), so both forms are returned alongside the
    digits as given. The original digits come first.
    """
    digits = re.sub(r"\D+", "", phone_number or "")
    if not digits:
        return []
    variants = [digits]
    try:
        parsed = phonenumbers.parse(phone_number, default_region)
    except NumberParseException:
        return variants
    if phonenumbers.is_possible_number(parsed):
        international = re.sub(
            r"\D+", "", phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        )
        national = re.sub(
            r"\D+", "", phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.NATIONAL)
        )
        for candidate in (international, national):
            if candidate and candidate not in variants:
                variants.append(candidate)
    return variants

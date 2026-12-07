"""Redact sensitive identifiers from call transcriptions before storage.

Speech transcripts can capture numbers a caller reads out: payment cards,
card security codes and expiry dates, passport and driver licence numbers,
tax file, Medicare, social security and bank account numbers. These must
never be stored. :func:`redact_sensitive_text` replaces them with a
``[REDACTED …]`` marker while leaving the rest of the conversation intact.

Detection works in two ways:

* Payment card numbers are recognised anywhere by length and Luhn checksum,
  whether transcribed as digits ("4111 1111 1111 1111") or spoken words
  ("four one one one …").
* Other identifiers have no reliable shape, so they are redacted when they
  follow a keyword that names them ("my passport number is PA1234567").

Phone numbers and other ordinary numbers are left alone so transcripts stay
useful for ticketing. Redaction is idempotent: markers contain no digits.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

CARD = "[REDACTED CARD NUMBER]"
CVV = "[REDACTED CARD SECURITY CODE]"
EXPIRY = "[REDACTED CARD EXPIRY]"
PASSPORT = "[REDACTED PASSPORT NUMBER]"
DRIVER_LICENCE = "[REDACTED DRIVER LICENCE NUMBER]"
TAX_FILE_NUMBER = "[REDACTED TAX FILE NUMBER]"
MEDICARE = "[REDACTED MEDICARE NUMBER]"
SOCIAL_SECURITY = "[REDACTED SOCIAL SECURITY NUMBER]"
BANK_ACCOUNT = "[REDACTED BANK ACCOUNT NUMBER]"

_DIGIT_WORDS = {
    "zero": "0",
    "oh": "0",
    "o": "0",
    "nought": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}
_REPEAT_WORDS = {"double": 2, "triple": 3}

_DIGIT_WORD = r"(?:zero|oh|o|nought|one|two|three|four|five|six|seven|eight|nine)"
_SPOKEN_UNIT = rf"(?:(?:double|triple)[\s-]+)?(?:{_DIGIT_WORD}|\d)"
_SPOKEN_SEP = r"(?:\s*[,.-]\s*|\s+)"
# A run of three or more spoken digits ("four one one one"), which may mix in
# numerals ("four 1 1 1") and "double"/"triple" repeats.
_SPOKEN_RUN = re.compile(
    rf"(?<![\w]){_SPOKEN_UNIT}(?:{_SPOKEN_SEP}{_SPOKEN_UNIT}){{2,}}(?![\w])",
    re.IGNORECASE,
)

# Digit groups separated by single spaces, dashes or dots. Colons and brackets
# are excluded so transcript timestamps such as "[01:23]" never match.
_NUMBER_RUN = re.compile(r"(?<![\d:])\d(?:[ .-]?\d)*(?![\d:])")
_CARD_RUN = re.compile(r"(?<![\d:])\d(?:[ -]?\d){12,18}(?![\d:])")

# Identity document numbers: optional uppercase letter prefix ("PA", "P A"),
# five or more digits, optional uppercase letter suffix.
_ID_RUN = re.compile(
    r"(?<![A-Za-z0-9:])"
    r"(?:[A-Z](?:[ .-]?[A-Z]){0,2}[ .-]?)?"
    r"\d(?:[ .-]?\d){4,13}"
    r"(?:[A-Z]{1,2})?"
    r"(?![A-Za-z0-9:])"
)
_EXPIRY_RUN = re.compile(
    r"(?<![\d:])(?:0?[1-9]|1[0-2])\s*(?:/|-|\.|\s|of\s|slash\s)\s*(?:20)?\d{2}(?![\d:])"
    r"|\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(?:20)?\d{2}\b",
    re.IGNORECASE,
)

_WINDOW = 60


@dataclass(frozen=True)
class _Candidate:
    start: int
    end: int
    digits: str


def _spoken_digits(phrase: str) -> str:
    digits: list[str] = []
    repeat = 1
    for word in re.split(r"[\s,.-]+", phrase.lower()):
        if not word:
            continue
        if word in _REPEAT_WORDS:
            repeat = _REPEAT_WORDS[word]
            continue
        digit = _DIGIT_WORDS.get(word, word if word.isdigit() else "")
        digits.append(digit * repeat)
        repeat = 1
    return "".join(digits)


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _numeric_candidates(text: str) -> list[_Candidate]:
    """Digit and spoken-digit runs in *text*, with their digit strings."""
    found = [
        _Candidate(m.start(), m.end(), re.sub(r"\D", "", m.group()))
        for m in _NUMBER_RUN.finditer(text)
    ]
    for match in _SPOKEN_RUN.finditer(text):
        digits = _spoken_digits(match.group())
        # Runs of numerals alone are already covered by _NUMBER_RUN.
        if any(ch.isalpha() for ch in match.group()):
            found.append(_Candidate(match.start(), match.end(), digits))
    return found


def _id_candidates(text: str) -> list[_Candidate]:
    found = [
        _Candidate(m.start(), m.end(), re.sub(r"\D", "", m.group()))
        for m in _ID_RUN.finditer(text)
    ]
    found.extend(c for c in _numeric_candidates(text) if len(c.digits) >= 5)
    return found


def _expiry_candidates(text: str) -> list[_Candidate]:
    return [_Candidate(m.start(), m.end(), "") for m in _EXPIRY_RUN.finditer(text)]


def _digits_between(low: int, high: int) -> Callable[[str], list[_Candidate]]:
    def finder(text: str) -> list[_Candidate]:
        return [c for c in _numeric_candidates(text) if low <= len(c.digits) <= high]

    return finder


@dataclass(frozen=True)
class _ContextRule:
    keyword: re.Pattern[str]
    finder: Callable[[str], list[_Candidate]]
    marker: str
    max_matches: int = 1


def _kw(pattern: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:{pattern})\b", re.IGNORECASE)


_CONTEXT_RULES: tuple[_ContextRule, ...] = (
    _ContextRule(
        _kw(r"(?:credit|debit|bank|payment|visa|master\s?card|amex|american\s+express)\s+card"
            r"|card\s+(?:number|no\.?|num)|visa|master\s?card|amex|american\s+express"),
        _digits_between(12, 19),
        CARD,
        max_matches=2,
    ),
    _ContextRule(
        _kw(r"cvv2?|cvc2?|cv2|ccv|csc|card\s+(?:verification|security)(?:\s+(?:code|value|number))?"
            r"|security\s+(?:code|number)|(?:three|four)[\s-]digit\s+code|digits\s+on\s+the\s+back"),
        _digits_between(3, 4),
        CVV,
    ),
    _ContextRule(
        _kw(r"expiry(?:\s+date)?|expiration(?:\s+date)?|expires|expiring|exp\.?\s+date|valid\s+(?:until|thru|through)"),
        _expiry_candidates,
        EXPIRY,
    ),
    _ContextRule(_kw(r"passport"), _id_candidates, PASSPORT),
    _ContextRule(
        _kw(r"driver'?s?\s+licen[cs]e|drivers?\s+licen[cs]e|driving\s+licen[cs]e|dl\s+(?:number|no\.?)"),
        _id_candidates,
        DRIVER_LICENCE,
        max_matches=2,
    ),
    _ContextRule(_kw(r"tax\s+file(?:\s+number)?|tfn"), _digits_between(8, 9), TAX_FILE_NUMBER),
    _ContextRule(_kw(r"medicare"), _digits_between(9, 11), MEDICARE),
    _ContextRule(_kw(r"social\s+security(?:\s+number)?|ssn"), _digits_between(9, 9), SOCIAL_SECURITY),
    _ContextRule(
        _kw(r"bsb|bank\s+account(?:\s+(?:number|no\.?))?|bank\s+details|routing\s+number|iban|sort\s+code"),
        _digits_between(6, 34),
        BANK_ACCOUNT,
        max_matches=2,
    ),
)

_SSN_SHAPE = re.compile(r"(?<![\d:-])\d{3}-\d{2}-\d{4}(?![\d:-])")


def _apply(text: str, spans: list[tuple[int, int, str]]) -> str:
    """Replace non-overlapping *spans*, preferring the earliest and longest."""
    spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
    pieces: list[str] = []
    cursor = 0
    for start, end, marker in spans:
        if start < cursor:
            continue
        pieces.append(text[cursor:start])
        pieces.append(marker)
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _card_spans(text: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for match in _CARD_RUN.finditer(text):
        digits = re.sub(r"\D", "", match.group())
        if _luhn_valid(digits):
            spans.append((match.start(), match.end(), CARD))
    for match in _SPOKEN_RUN.finditer(text):
        digits = _spoken_digits(match.group())
        if 13 <= len(digits) <= 19 and _luhn_valid(digits):
            spans.append((match.start(), match.end(), CARD))
    return spans


def _context_spans(text: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for rule in _CONTEXT_RULES:
        for keyword in rule.keyword.finditer(text):
            origin = keyword.end()
            region = text[origin : origin + _WINDOW + 64]
            candidates = sorted(
                (c for c in rule.finder(region) if c.start <= _WINDOW),
                key=lambda c: (c.start, -(c.end - c.start)),
            )
            taken = 0
            last_end = -1
            for candidate in candidates:
                if candidate.start < last_end:
                    continue
                spans.append((origin + candidate.start, origin + candidate.end, rule.marker))
                last_end = candidate.end
                taken += 1
                if taken >= rule.max_matches:
                    break
    return spans


def redact_sensitive_text(text: str | None) -> str | None:
    """Return *text* with sensitive identifiers replaced by redaction markers."""
    if not text:
        return text
    spans = _card_spans(text) + _context_spans(text)
    spans.extend((m.start(), m.end(), SOCIAL_SECURITY) for m in _SSN_SHAPE.finditer(text))
    if not spans:
        return text
    return _apply(text, spans)


def contains_redactions(text: str | None) -> bool:
    """Whether *text* holds a marker left by :func:`redact_sensitive_text`."""
    return bool(text) and "[REDACTED " in text

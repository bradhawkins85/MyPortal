"""English names of countries by two-letter code."""

from __future__ import annotations

from functools import lru_cache

from phonenumbers.geodata.locale import LOCALE_DATA


@lru_cache(maxsize=1)
def country_names() -> dict[str, str]:
    """Every country and territory, ordered by name."""
    names: dict[str, str] = {}
    for code, translations in LOCALE_DATA.items():
        name = translations.get("en") or ""
        if name.startswith("*"):  # "same as in this other language"
            name = translations.get(name[1:]) or ""
        if name:
            names[code] = name
    return dict(sorted(names.items(), key=lambda item: item[1]))


def country_name(code: str) -> str:
    return country_names().get(code, code)

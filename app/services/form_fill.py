"""Fill in a custom form from what someone writes in their own words.

The answers are only suggestions for the page: the person checks them and
submits the form themselves, and the submission is validated as usual. An
answer that does not fit its question is left out.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

from app.services import ai_consent, ai_json, custom_forms
from app.services.ai_prompt_security import UntrustedRecord, build_prompt, validate_object

FEATURE = "form_fill"
MAX_TEXT = 3000
FILLABLE = frozenset({"text", "textarea", "email", "number", "time", "url", "date", "select", "radio", "multiselect", "checkbox"})


def _parse(response: Any) -> list[dict[str, Any]]:
    from app.services import modules as modules_service

    def valid(value: Any) -> bool:
        return isinstance(value, list) and all(
            isinstance(item, dict) and isinstance(item.get("field"), int) and isinstance(item.get("values"), list)
            and all(isinstance(entry, str) for entry in item["values"]) for item in value
        )

    return validate_object(modules_service._ai_response_object(response, {"answers"}), {"answers": valid})["answers"]


def _accepted(field: Mapping[str, Any], values: Sequence[str]) -> Any:
    """The answer in the form the page fills in, or ``None`` when it does not fit."""

    kind = field["field_type"]
    given = [value.strip() for value in values if value.strip()]
    if not given:
        return None
    if kind in custom_forms.OPTION_TYPES:
        options = {str(option).casefold(): str(option) for option in field.get("options") or []}
        chosen = [options[value.casefold()] for value in given if value.casefold() in options]
        return (chosen if kind == "multiselect" else chosen[0]) if chosen else None
    value = given[0][:2000]
    if kind == "checkbox":
        return "1" if value.casefold() in {"yes", "true", "1"} else None
    checks = {
        "email": custom_forms._is_valid_email, "number": custom_forms._is_valid_number, "date": custom_forms._is_valid_date,
        "time": custom_forms._is_valid_time, "url": custom_forms._is_valid_url,
    }
    return value if kind not in checks or checks[kind](value) else None


async def suggest_answers(
    form: Mapping[str, Any], fields: Sequence[Mapping[str, Any]], text: str, user: Mapping[str, Any]
) -> dict[int, Any]:
    """Answers by field id for what ``text`` says; questions it does not answer are left out."""

    from app.services import business_hours

    text = str(text or "").strip()[:MAX_TEXT]
    usable = {int(field["id"]): field for field in fields if field.get("field_type") in FILLABLE}
    if len(text) < 10 or not usable or not await ai_consent.is_ai_allowed_for_user(user.get("id")):
        return {}
    today = datetime.now(business_hours.resolve_zone(None))
    records = [UntrustedRecord("description", "what the person wrote", {"text": text}, "Use as the only source of answers")]
    records += [
        UntrustedRecord(
            f"field-{number}", "question on the form",
            {key: value for key, value in {
                "field": number, "question": field.get("label"), "help": field.get("help_text"),
                "type": "yes or no" if field["field_type"] == "checkbox" else field["field_type"], "options": field.get("options") or None,
            }.items() if value},
            "Answer it only when the description does",
        )
        for number, field in usable.items()
    ]
    prompt = build_prompt(
        f"Fill in the form '{str(form.get('name') or 'request')[:120]}' from what the person wrote. Answer a question only when the "
        "description clearly gives the answer; leave the others out and never guess. For questions with options, use the options "
        f"exactly as written. Dates are YYYY-MM-DD, times HH:MM. Today is {today:%A %Y-%m-%d}.",
        records,
        task='Return only a JSON object: {"answers": [{"field": integer, "values": [string, ...]}, ...]}.',
    )
    _, answers = await ai_json.ask(
        {"prompt": prompt, "temperature": 0.0, "max_tokens": 1200, "usage_feature": FEATURE},
        _parse,
        schema=ai_json.shape(answers={"type": "array", "items": ai_json.shape(field=ai_json.INTEGER, values=ai_json.STRINGS)}),
    )
    found = {}
    for item in answers or []:
        field = usable.get(item["field"])
        answer = _accepted(field, item["values"]) if field else None
        if answer is not None:
            found[item["field"]] = answer
    return found

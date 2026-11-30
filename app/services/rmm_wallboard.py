"""RMM NOC wallboard: what needs attention right now, for a screen on the wall.

The board lists failing checks, devices that went offline in the last day
(:data:`RECENT_OFFLINE`; devices offline for longer are left to their offline
checks, so a laptop left in a drawer does not stay on the board) and tickets
whose SLA is breached or at risk (:mod:`app.services.slas`), for one company or
every company.

Technicians open it from the portal (``/rmm/wallboard``). A screen without a
signed-in user uses a kiosk link (``/wallboard/{token}``): a random token whose
SHA-256 alone is stored, shown once when a super admin makes the link, and
revocable. A kiosk link is read-only and reaches nothing but the board.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from app.repositories import rmm_wallboard as repo

REFRESH_SECONDS = 60
OFFLINE_AFTER = timedelta(minutes=15)
RECENT_OFFLINE = timedelta(hours=24)
ONLINE_WINDOW = timedelta(minutes=5)
MAX_TICKETS = 50
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


class LinkError(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(errors.values()))
        self.errors = errors


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str) and value.strip():
        try:
            return _naive(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _iso(value: Any) -> str | None:
    moment = _naive(value)
    return moment.isoformat(timespec="seconds") + "Z" if moment else None


def ago(value: Any, now: datetime) -> str:
    moment = _naive(value)
    if moment is None:
        return "unknown"
    seconds = max(0, int((now - moment).total_seconds()))
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} h {minutes % 60} min ago" if minutes % 60 else f"{hours} h ago"
    return f"{hours // 24} days ago"


def _device(row: Mapping[str, Any]) -> str:
    return str(row.get("asset_name") or row.get("hostname") or f"Agent {row.get('agent_id')}")


async def board(company_ids: Sequence[int] | None, *, now: datetime | None = None) -> dict[str, Any]:
    """Everything the wallboard shows. ``company_ids`` None is every company."""

    from app.services import slas as sla_service

    now = now or _utcnow()
    checks = [{
        "check": row.get("check_name") or "Check", "device": _device(row), "asset_id": row.get("asset_id"),
        "company": row.get("company_name") or "", "result": str(row.get("value_text") or "")[:200],
        "since": _iso(row.get("changed_at") or row.get("problem_since")),
        "since_label": ago(row.get("changed_at") or row.get("problem_since"), now),
        "ticket_id": row.get("ticket_id"),
    } for row in await repo.failing_checks(company_ids)]
    offline = [{
        "device": _device(row), "asset_id": row.get("asset_id"), "company": row.get("company_name") or "",
        "os": row.get("os") or "", "last_seen": _iso(row.get("last_seen_utc")),
        "last_seen_label": ago(row.get("last_seen_utc"), now),
    } for row in await repo.recently_offline(company_ids, offline_before=now - OFFLINE_AFTER,
                                              seen_after=now - RECENT_OFFLINE)]
    tickets: list[dict[str, Any]] = []
    ticket_ids = await repo.open_sla_ticket_ids(company_ids)
    if ticket_ids:
        statuses = await sla_service.statuses_for_tickets(ticket_ids)
        urgent = {ticket_id: state for ticket_id, state in statuses.items()
                  if state.get("state") in ("breached", "at_risk")}
        details = await repo.tickets(list(urgent))
        for ticket_id, state in urgent.items():
            ticket = details.get(ticket_id)
            if not ticket:
                continue
            due = state.get("response_due_at") if state.get("response_breached") else state.get("resolution_due_at")
            tickets.append({
                "id": ticket_id, "number": ticket.get("ticket_number") or str(ticket_id),
                "subject": str(ticket.get("subject") or "")[:200], "company": ticket.get("company_name") or "",
                "priority": str(ticket.get("priority") or "normal").title(),
                "assigned": ticket.get("assigned_email") or "Unassigned",
                "state": state["state"], "state_label": state.get("label") or state["state"],
                "due": _iso(due), "paused": bool(state.get("paused")),
            })
        tickets.sort(key=lambda item: (item["state"] != "breached", item["due"] or ""))
        tickets = tickets[:MAX_TICKETS]
    counts = await repo.agent_counts(company_ids, online_after=now - ONLINE_WINDOW)
    return {
        "generated_at": _iso(now), "refresh_seconds": REFRESH_SECONDS,
        "checks": checks, "offline": offline, "tickets": tickets,
        "counts": {"failing_checks": len(checks), "offline": len(offline),
                   "breached": sum(1 for item in tickets if item["state"] == "breached"),
                   "at_risk": sum(1 for item in tickets if item["state"] == "at_risk"),
                   "devices": counts["total"], "online": counts["online"]},
    }


# --------------------------------------------------------------------------- #
# Kiosk links
# --------------------------------------------------------------------------- #


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def parse_link(form: Mapping[str, Any], *, allowed_company_ids: set[int]) -> dict[str, Any]:
    errors: dict[str, str] = {}
    name = str(form.get("name") or "").strip()
    if not name or len(name) > 255 or re.search(r"[\x00-\x1f]", name):
        errors["name"] = "Name the screen, such as NOC TV, up to 255 characters."
    raw = str(form.get("company_id") or "").strip()
    company_id: int | None = None
    if raw and raw != "all":
        company_id = int(raw) if raw.isdigit() else -1
        if company_id not in allowed_company_ids:
            errors["company_id"] = "Choose a company you can see, or every company."
    if errors:
        raise LinkError(errors)
    return {"name": name, "company_id": company_id}


async def resolve_token(token: str, *, now: datetime | None = None) -> dict[str, Any] | None:
    """The live link for ``token``, or None. Marks it used at most once a minute."""

    if not _TOKEN.match(token or ""):
        return None
    digest = hash_token(token)
    link = await repo.find_link(digest)
    if not link:
        return None
    now = now or _utcnow()
    last = _naive(link.get("last_used_at"))
    if last is None or now - last >= timedelta(minutes=1):
        await repo.touch_link(int(link["id"]), now)
    return link


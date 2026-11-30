"""Change management: plan, approve and carry out changes to a company's systems.

A change request (:mod:`app.repositories.change_requests`) moves through
:data:`STATUSES`:

* **draft** while it is being planned;
* **submit** raises a ticket for it (or uses the one it is linked to) and
  assigns the company's first active change approval configuration
  (:mod:`app.repositories.approval_matrix`), so its approvers decide on the
  ticket as for any change approval: **pending approval**. A **standard**
  change is pre-approved and goes straight to approved, as does any change for
  a company with no approval configuration (the ticket notes it);
* :func:`refresh` reads the approvers' decisions: any denial makes it
  **rejected**, every approver approving makes it **approved**;
* once approved, with *hold alerts* on and RMM available, an RMM maintenance
  window covers each affected device (or the whole company when none are
  chosen) over the planned window, so planned reboots raise no tickets;
* **complete** (with the outcome) or **cancel** ends those windows early.

A background job refreshes changes waiting for approval every few minutes; the
pages refresh the changes they show.
"""

from __future__ import annotations

import asyncio
import html
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loguru import logger

from app.repositories import change_requests as repo

STATUSES = {
    "draft": ("Draft", "neutral"),
    "pending_approval": ("Waiting for approval", "info"),
    "approved": ("Approved", "success"),
    "rejected": ("Rejected", "danger"),
    "completed": ("Completed", "success"),
    "failed": ("Completed with problems", "warning"),
    "cancelled": ("Cancelled", "neutral"),
}
CHANGE_TYPES = {
    "standard": ("Standard", "Routine and pre-approved, such as a monthly patch."),
    "normal": ("Normal", "Planned and needs the company's approval."),
    "emergency": ("Emergency", "Urgent; still asks for approval, but can be carried out straight away."),
}
RISKS = {"low": "Low", "medium": "Medium", "high": "High"}
EDITABLE = ("draft", "rejected")
OPEN = ("draft", "pending_approval", "approved", "rejected")
REFRESH_SECONDS = 300


class ChangeError(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(errors.values()))
        self.errors = errors


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def as_utc(value: Any) -> datetime | None:
    """A stored time as naive UTC (the database may hand back text)."""

    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str) and value.strip():
        try:
            return as_utc(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _zone(name: Any) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _getlist(form: Mapping[str, Any], name: str) -> list[str]:
    if hasattr(form, "getlist"):
        return [str(value) for value in form.getlist(name)]
    value = form.get(name)
    return [str(item) for item in value] if isinstance(value, (list, tuple)) else ([str(value)] if value else [])


def parse_form(form: Mapping[str, Any], *, company_ids: set[int], asset_ids_for: Mapping[int, set[int]],
               zone_name: str) -> dict[str, Any]:
    """A change request from the editor, or :class:`ChangeError`. Times are local in ``zone_name``."""

    errors: dict[str, str] = {}
    company_id = _int(form.get("company_id"))
    if company_id not in company_ids:
        errors["company_id"] = "Choose the company the change is for."
    title = " ".join(str(form.get("title") or "").split())[:255]
    if not title:
        errors["title"] = "Say what is changing, such as Replace the core switch."
    change_type = str(form.get("change_type") or "normal")
    if change_type not in CHANGE_TYPES:
        errors["change_type"] = "Choose the kind of change."
    risk = str(form.get("risk") or "medium")
    if risk not in RISKS:
        errors["risk"] = "Choose the risk."
    zone = _zone(zone_name)

    def moment(field: str) -> datetime | None:
        raw = str(form.get(field) or "").strip()
        if not raw:
            return None
        try:
            local = datetime.fromisoformat(raw)
        except ValueError:
            errors[field] = "Choose a date and time."
            return None
        return local.replace(tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)

    start, end = moment("planned_start"), moment("planned_end")
    if (start is None) != (end is None):
        errors["planned_end" if start else "planned_start"] = "Give both a start and an end, or neither."
    elif start and end and end <= start:
        errors["planned_end"] = "The change must end after it starts."
    allowed_assets = asset_ids_for.get(company_id or 0, set())
    assets = sorted({value for value in (_int(raw) for raw in _getlist(form, "asset_ids")) if value in allowed_assets})
    if errors:
        raise ChangeError(errors)
    return {
        "company_id": company_id, "title": title, "change_type": change_type, "risk": risk,
        "description": str(form.get("description") or "").strip()[:8000] or None,
        "impact": str(form.get("impact") or "").strip()[:4000] or None,
        "rollback_plan": str(form.get("rollback_plan") or "").strip()[:4000] or None,
        "planned_start": start, "planned_end": end, "asset_ids": assets,
        "hold_alerts": str(form.get("hold_alerts") or "").lower() in ("1", "on", "true"),
    }


def ticket_html(change: Mapping[str, Any], asset_names: Mapping[int, str]) -> str:
    def row(label: str, value: Any) -> str:
        shown = html.escape(str(value)).replace("\n", "<br>") if value not in (None, "") else "—"
        return f"<tr><th scope=\"row\">{html.escape(label)}</th><td>{shown}</td></tr>"

    start, end = as_utc(change.get("planned_start")), as_utc(change.get("planned_end"))
    when = f"{start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC" if start and end else "Not scheduled"
    devices = ", ".join(asset_names.get(asset_id, f"Asset {asset_id}") for asset_id in change.get("asset_ids") or [])
    return (f"<p>Change request <strong>#{int(change['id'])}</strong> needs approval.</p><table><tbody>"
            + row("Change", change["title"]) + row("Type", CHANGE_TYPES[change["change_type"]][0])
            + row("Risk", RISKS.get(change["risk"], change["risk"])) + row("When", when)
            + row("Devices", devices or "Not limited to particular devices")
            + row("What and why", change.get("description")) + row("Impact", change.get("impact"))
            + row("Rollback plan", change.get("rollback_plan")) + "</tbody></table>")


async def submit(change: Mapping[str, Any], *, user_id: int) -> str:
    """Send a draft (or rejected) change for approval. Returns the new status."""

    from app.repositories import approval_matrix as approval_repo
    from app.services import tickets as tickets_service

    if change["status"] not in EDITABLE:
        raise ChangeError({"status": "Only draft or rejected changes can be submitted."})
    names = {int(asset["id"]): str(asset["name"]) for asset in await repo.company_assets(int(change["company_id"]))}
    ticket_id = change.get("ticket_id")
    if not ticket_id:
        status_value = await tickets_service.resolve_status_or_default(None)
        ticket = await tickets_service.create_ticket(
            subject=f"Change #{int(change['id'])}: {change['title']}"[:255], description=ticket_html(change, names),
            requester_id=user_id, company_id=int(change["company_id"]), assigned_user_id=user_id,
            priority="urgent" if change["change_type"] == "emergency" else "high" if change["risk"] == "high" else "normal",
            status=status_value, category="Change", module_slug=None,
            external_reference=f"change-request:{int(change['id'])}", trigger_automations=True,
            initial_reply_author_id=user_id,
        )
        ticket_id = int(ticket["id"])
    configurations = [] if change["change_type"] == "standard" else await approval_repo.list_configurations(
        int(change["company_id"]), workflow_type="change")
    if configurations:
        await approval_repo.assign_to_ticket(ticket_id=int(ticket_id), configuration_id=int(configurations[0]["id"]),
                                             assigned_by_user_id=user_id)
        await repo.set_status(int(change["id"]), "pending_approval", ticket_id=int(ticket_id))
        return "pending_approval"
    await repo.set_status(int(change["id"]), "approved", ticket_id=int(ticket_id))
    await _after_approval({**change, "ticket_id": ticket_id, "status": "approved"}, user_id=user_id)
    return "approved"


def decide(workflow: Mapping[str, Any] | None) -> str | None:
    """The change's status from its approval: ``approved``, ``rejected`` or None while waiting."""

    if not workflow:
        return None
    decisions = workflow.get("decisions") or []
    if any(item.get("status") == "denied" for item in decisions):
        return "rejected"
    if decisions and all(item.get("status") == "approved" for item in decisions):
        return "approved"
    return None


async def refresh(change: dict[str, Any]) -> dict[str, Any]:
    """Move a change waiting for approval on when its approvers have decided."""

    from app.repositories import approval_matrix as approval_repo

    if change.get("status") != "pending_approval" or not change.get("ticket_id"):
        return change
    outcome = decide(await approval_repo.get_ticket_workflow(int(change["ticket_id"])))
    if outcome is None:
        return change
    await repo.set_status(int(change["id"]), outcome)
    change = {**change, "status": outcome}
    if outcome == "approved":
        await _after_approval(change, user_id=None)
    return change


async def _after_approval(change: Mapping[str, Any], *, user_id: int | None) -> list[int]:
    """Hold RMM alerts for the change's devices over its planned window."""

    if not change.get("hold_alerts") or not change.get("planned_start") or not change.get("planned_end"):
        return []
    try:
        from app.services import rmm_maintenance
    except ImportError:  # pragma: no cover - RMM not installed
        return []
    created: list[int] = []
    targets: Sequence[int | None] = change.get("asset_ids") or [None]
    for asset_id in targets:
        values = {
            "name": f"Change #{int(change['id'])}: {change['title']}"[:255],
            "reason": "Approved change request", "company_id": int(change["company_id"]), "asset_id": asset_id,
            "check_id": None, "schedule_type": "once", "starts_at": as_utc(change["planned_start"]),
            "ends_at": as_utc(change["planned_end"]), "weekdays": None, "start_time": None, "duration_minutes": None,
            "timezone": "UTC", "is_snooze": False, "is_enabled": True,
        }
        try:
            created.append(await rmm_maintenance.create(values, user_id=user_id))
        except Exception as exc:  # noqa: BLE001 - approval stands even if RMM is unavailable
            logger.warning("Could not hold RMM alerts for change {}: {}", change.get("id"), exc)
    if created:
        await repo.set_status(int(change["id"]), "approved", window_ids=created)
    return created


async def _end_windows(change: Mapping[str, Any]) -> None:
    if not change.get("maintenance_window_ids"):
        return
    from app.services import rmm_maintenance

    now = _utcnow()
    for window_id in change["maintenance_window_ids"]:
        try:
            start = as_utc(change.get("planned_start"))
            if start and start > now:
                await rmm_maintenance.delete(int(window_id))
            else:
                await rmm_maintenance.end_now(int(window_id))
        except Exception as exc:  # noqa: BLE001 - the change still closes
            logger.warning("Could not end maintenance window {}: {}", window_id, exc)


async def close(change: Mapping[str, Any], *, status: str, outcome: str | None) -> None:
    if status not in ("completed", "failed", "cancelled"):
        raise ChangeError({"status": "Choose how the change ended."})
    if change["status"] in ("completed", "failed", "cancelled"):
        raise ChangeError({"status": "This change is already closed."})
    if status in ("completed", "failed") and change["status"] != "approved":
        raise ChangeError({"status": "Only approved changes can be completed."})
    await _end_windows(change)
    await repo.set_status(int(change["id"]), status, outcome=(outcome or "").strip()[:4000] or None,
                          completed_at=_utcnow())


def view(change: Mapping[str, Any], asset_names: Mapping[int, str] | None = None) -> dict[str, Any]:
    label, variant = STATUSES.get(str(change.get("status")), ("Unknown", "neutral"))
    return {**dict(change), "status_label": label, "status_variant": variant,
            "type_label": CHANGE_TYPES.get(str(change.get("change_type")), ("Change", ""))[0],
            "risk_label": RISKS.get(str(change.get("risk")), "Medium"),
            "asset_names": [(asset_names or {}).get(asset_id, f"Asset {asset_id}") for asset_id in change.get("asset_ids") or []],
            "can_edit": change.get("status") in EDITABLE, "can_submit": change.get("status") in EDITABLE,
            "can_complete": change.get("status") == "approved",
            "can_cancel": change.get("status") in OPEN}


async def refresh_job() -> None:
    from app.services.singleton_jobs import singleton_run

    @singleton_run("change_request_refresh", ttl_seconds=REFRESH_SECONDS)
    async def _once() -> None:
        for change in await repo.list_pending():
            try:
                await refresh(change)
            except Exception as exc:  # noqa: BLE001 - the next change is still refreshed
                logger.warning("Change request {} refresh failed: {}", change.get("id"), exc)

    await asyncio.sleep(60)
    while True:
        try:
            await _once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - retried next time
            logger.warning("Change request refresh failed: {}", exc)
        await asyncio.sleep(REFRESH_SECONDS)

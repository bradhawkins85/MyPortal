"""What "this ticket" or "this device" means when the Agent is opened from a page.

The search page is opened with ``?about=ticket:1234`` or ``?about=asset:55``.
The record is used only when the person asking may open it themselves.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence, TypedDict

from app.repositories import assets as assets_repo
from app.repositories import tickets as tickets_repo
from app.services.rag_retrieval import is_staff

ABOUT_PATTERN = r"^(ticket|asset):[1-9][0-9]{0,9}$"
_ASSET_DETAILS = (
    ("type", "Type"), ("os_name", "Operating system"), ("serial_number", "Serial number"),
    ("status", "Status"), ("cpu_name", "Processor"), ("ram_gb", "Memory (GB)"), ("last_user", "Last user"),
    ("last_sync", "Last seen"), ("warranty_status", "Warranty"), ("warranty_end_date", "Warranty ends"),
    ("location", "Location"), ("owner", "Owner"), ("operational_notes", "Notes"),
)


class PageContext(TypedDict):
    about: str
    label: str
    ticket_id: int | None
    evidence: list[dict[str, Any]]


async def _ticket(ticket_id: int, user: Mapping[str, Any], company_ids: set[int]) -> PageContext | None:
    ticket = await tickets_repo.get_ticket(ticket_id)
    if not ticket:
        return None
    user_id = int(user.get("id") or 0)
    allowed = (
        await is_staff(user)
        or (user_id > 0 and ticket.get("requester_id") == user_id)
        or ticket.get("company_id") in company_ids
        or await tickets_repo.is_ticket_watcher(ticket_id, user_id)
    )
    if not allowed:
        return None
    label = f"#{ticket.get('ticket_number') or ticket_id} {str(ticket.get('subject') or '').strip()[:100]}"
    return {"about": f"ticket:{ticket_id}", "label": label.strip(), "ticket_id": ticket_id, "evidence": []}


async def _asset(
    asset_id: int, user: Mapping[str, Any], memberships: Sequence[Mapping[str, Any]]
) -> PageContext | None:
    asset = await assets_repo.get_asset_by_id(asset_id)
    if not asset:
        return None
    if not user.get("is_super_admin"):
        manages = any(
            row.get("company_id") == asset.get("company_id") and row.get("can_manage_assets")
            for row in memberships
        )
        if not manages or not (asset.get("customer_visible", True) or await is_staff(user)):
            return None
    name = str(asset.get("name") or f"Device {asset_id}")
    details = [
        f"{label}: {str(asset[key])[:500]}" for key, label in _ASSET_DETAILS if asset.get(key) not in (None, "")
    ]
    return {
        "about": f"asset:{asset_id}",
        "label": name[:100],
        "ticket_id": None,
        "evidence": [
            {
                "source_type": "assets",
                "source_id": str(asset_id),
                "title": f"{name} (the device on the page the person came from)",
                "excerpt": "\n".join(details) or "No details recorded.",
                "full_excerpt": True,
                "score": 1.0,
                "url": f"/assets/{asset_id}",
                "metadata": {"name": name},
            }
        ],
    }


async def resolve(
    about: str | None, user: Mapping[str, Any], *, memberships: Sequence[Mapping[str, Any]]
) -> PageContext | None:
    if not about:
        return None
    kind, _, identifier = about.partition(":")
    if kind == "ticket":
        company_ids = {int(row["company_id"]) for row in memberships if row.get("company_id")}
        return await _ticket(int(identifier), user, company_ids)
    return await _asset(int(identifier), user, memberships)

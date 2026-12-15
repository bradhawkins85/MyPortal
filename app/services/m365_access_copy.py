"""View a user's mailbox and group access, and copy it to another user.

Used when someone takes over a departing colleague's role: a technician opens
the departing user's access profile, ticks the groups and shared mailboxes to
carry over, and applies them to the replacement in one step.

The source profile is always re-read on the server before a copy, so a caller
can only copy access the source user actually holds.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

from app.core.logging import log_info, log_warning
from app.repositories import m365 as m365_repo
from app.services import m365 as m365_service
from app.services.m365 import M365Error

# How a group's membership is changed: Graph handles Microsoft 365 and
# security groups; Exchange owns distribution lists and mail-enabled security
# groups.
METHOD_GRAPH = "graph"
METHOD_EXCHANGE = "exchange"


def _group_kind(group: dict[str, Any]) -> str:
    group_types = [str(t).lower() for t in (group.get("groupTypes") or [])]
    if "unified" in group_types:
        return "Microsoft 365 group"
    mail_enabled = bool(group.get("mailEnabled"))
    security_enabled = bool(group.get("securityEnabled"))
    if mail_enabled and security_enabled:
        return "Mail-enabled security group"
    if mail_enabled:
        return "Distribution list"
    return "Security group"


def _describe_group(group: dict[str, Any]) -> dict[str, Any]:
    """Turn a Graph group into the profile entry shown to technicians."""
    kind = _group_kind(group)
    group_types = [str(t).lower() for t in (group.get("groupTypes") or [])]
    blocked_reason = ""
    if "dynamicmembership" in group_types:
        blocked_reason = "Dynamic group: membership follows its rules"
    elif group.get("onPremisesSyncEnabled"):
        blocked_reason = "Synced from on-premises Active Directory: change it there"
    elif group.get("isAssignableToRole"):
        blocked_reason = "Grants admin roles: change it in Microsoft Entra"
    method = (
        METHOD_EXCHANGE
        if kind in {"Distribution list", "Mail-enabled security group"}
        else METHOD_GRAPH
    )
    mail = str(group.get("mail") or "").strip().lower()
    return {
        "id": str(group.get("id") or ""),
        "display_name": str(group.get("displayName") or "").strip() or mail or "Unnamed group",
        "mail": mail,
        "kind": kind,
        "method": method,
        "copyable": not blocked_reason,
        "blocked_reason": blocked_reason,
    }


async def _resolve_user(access_token: str, upn: str) -> dict[str, Any]:
    try:
        return await m365_service._graph_get(  # pyright: ignore[reportPrivateUsage]
            access_token,
            "https://graph.microsoft.com/v1.0/users/"
            + m365_service._graph_path_segment(upn)  # pyright: ignore[reportPrivateUsage]
            + "?$select=id,displayName,mail,userPrincipalName",
        )
    except M365Error as exc:
        if exc.http_status == 404:
            raise M365Error("The user was not found in Microsoft 365", http_status=404) from exc
        raise


async def _list_user_groups(access_token: str, user_id: str) -> list[dict[str, Any]]:
    url = (
        "https://graph.microsoft.com/v1.0/users/"
        + m365_service._graph_path_segment(user_id)  # pyright: ignore[reportPrivateUsage]
        + "/memberOf/microsoft.graph.group"
        "?$select=id,displayName,mail,mailEnabled,securityEnabled,groupTypes,"
        "onPremisesSyncEnabled,isAssignableToRole&$top=999"
    )
    groups = await m365_service._graph_get_all(access_token, url)  # pyright: ignore[reportPrivateUsage]
    described = [_describe_group(group) for group in groups if group.get("id")]
    described.sort(key=lambda g: (g["kind"], g["display_name"].lower()))
    return described


async def get_access_profile(company_id: int, upn: str) -> dict[str, Any]:
    """Return the groups and shared mailboxes a user has access to.

    ``groups`` come live from Microsoft Graph (direct memberships only).
    ``mailboxes`` are the mailboxes the user holds FullAccess to, from the
    latest mailbox sync, excluding mailboxes that belong to one of the user's
    groups (copying the group membership carries that access over).
    """
    access_token = await m365_service.acquire_access_token(
        company_id, force_client_credentials=True
    )
    user = await _resolve_user(access_token, upn)
    groups = await _list_user_groups(access_token, str(user.get("id") or upn))
    group_mails = {g["mail"] for g in groups if g["mail"]}

    lookup_keys = list(
        dict.fromkeys(
            key
            for key in (
                str(upn or "").strip().lower(),
                str(user.get("mail") or "").strip().lower(),
                str(user.get("userPrincipalName") or "").strip().lower(),
            )
            if key
        )
    )
    rows = await m365_repo.get_mailboxes_accessible_by_member(company_id, lookup_keys)
    own_addresses = set(lookup_keys)
    mailboxes: dict[str, dict[str, Any]] = {}
    for row in rows:
        email = str(row.get("mailbox_email") or "").strip().lower()
        if not email or email in group_mails or email in own_addresses or email in mailboxes:
            continue
        mailboxes[email] = {
            "email": email,
            "display_name": str(row.get("display_name") or "").strip() or email,
        }
    return {
        "user": {
            "upn": str(user.get("userPrincipalName") or upn),
            "display_name": str(user.get("displayName") or "").strip() or upn,
        },
        "groups": groups,
        "mailboxes": sorted(mailboxes.values(), key=lambda m: m["display_name"].lower()),
    }


def _is_already_member_error(exc: M365Error) -> bool:
    text = str(exc).lower()
    return "already exist" in text or "already a member" in text


async def copy_access(
    company_id: int,
    *,
    source_upn: str,
    target_upn: str,
    group_ids: list[str],
    mailbox_emails: list[str],
) -> dict[str, Any]:
    """Add ``target_upn`` to the chosen groups and mailboxes held by ``source_upn``.

    Only items present in the source user's live profile (and copyable) are
    applied; anything else is reported as ``skipped``. Each item is attempted
    on its own, so one failure does not stop the rest, and items the target
    already has are reported as ``already`` rather than failures, which makes
    a retry safe.

    Returns ``{"groups": [...], "mailboxes": [...], "summary": {...}}`` where
    every entry has ``status`` of ``added``, ``already``, ``skipped`` or
    ``failed`` and, for failures, a ``message``.
    """
    if str(source_upn).strip().lower() == str(target_upn).strip().lower():
        raise M365Error("Choose a different user to copy access to", http_status=400)

    source_profile = await get_access_profile(company_id, source_upn)
    source_groups = {g["id"]: g for g in source_profile["groups"]}
    source_mailboxes = {m["email"]: m for m in source_profile["mailboxes"]}

    access_token = await m365_service.acquire_access_token(
        company_id, force_client_credentials=True
    )
    target = await _resolve_user(access_token, target_upn)
    target_id = str(target.get("id") or "")
    if not target_id:
        raise M365Error("The user was not found in Microsoft 365", http_status=404)
    target_identity = str(target.get("userPrincipalName") or target_upn)
    target_group_ids = {g["id"] for g in await _list_user_groups(access_token, target_id)}

    exo_session: tuple[str, str] | None = None

    async def _exchange() -> tuple[str, str]:
        nonlocal exo_session
        if exo_session is None:
            exo_session = await m365_service.acquire_exchange_session(company_id)
        return exo_session

    group_results: list[dict[str, Any]] = []
    for group_id in dict.fromkeys(str(g).strip() for g in group_ids if str(g).strip()):
        group = source_groups.get(group_id)
        if group is None:
            group_results.append({"id": group_id, "display_name": group_id, "status": "skipped",
                                  "message": "The source user is not a member of this group"})
            continue
        entry = {"id": group_id, "display_name": group["display_name"], "kind": group["kind"]}
        if not group["copyable"]:
            group_results.append({**entry, "status": "skipped", "message": group["blocked_reason"]})
            continue
        if group_id in target_group_ids:
            group_results.append({**entry, "status": "already"})
            continue
        try:
            if group["method"] == METHOD_EXCHANGE:
                exo_token, tenant_id = await _exchange()
                await m365_service._exo_invoke_command(  # pyright: ignore[reportPrivateUsage]
                    exo_token,
                    tenant_id,
                    "Add-DistributionGroupMember",
                    {
                        "Identity": group["mail"] or group_id,
                        "Member": target_identity,
                        "BypassSecurityGroupManagerCheck": True,
                    },
                )
            else:
                await m365_service._graph_post(  # pyright: ignore[reportPrivateUsage]
                    access_token,
                    "https://graph.microsoft.com/v1.0/groups/"
                    + m365_service._graph_path_segment(group_id)  # pyright: ignore[reportPrivateUsage]
                    + "/members/$ref",
                    {
                        "@odata.id": "https://graph.microsoft.com/v1.0/directoryObjects/"
                        + quote(target_id, safe="")
                    },
                )
        except M365Error as exc:
            if _is_already_member_error(exc):
                group_results.append({**entry, "status": "already"})
                continue
            log_warning("M365 copy access: group add failed", company_id=company_id,
                        group_id=group_id, error=str(exc))
            group_results.append({**entry, "status": "failed", "message": str(exc)})
            continue
        group_results.append({**entry, "status": "added"})

    mailbox_results: list[dict[str, Any]] = []
    for email in dict.fromkeys(str(m).strip().lower() for m in mailbox_emails if str(m).strip()):
        mailbox = source_mailboxes.get(email)
        if mailbox is None:
            mailbox_results.append({"email": email, "display_name": email, "status": "skipped",
                                    "message": "The source user does not have access to this mailbox"})
            continue
        entry = {"email": email, "display_name": mailbox["display_name"]}
        try:
            exo_token, tenant_id = await _exchange()
            await m365_service._exo_invoke_command(  # pyright: ignore[reportPrivateUsage]
                exo_token,
                tenant_id,
                "Add-MailboxPermission",
                {
                    "Identity": email,
                    "User": target_identity,
                    "AccessRights": ["FullAccess"],
                    "InheritanceType": "All",
                    "AutoMapping": True,
                },
            )
        except M365Error as exc:
            log_warning("M365 copy access: mailbox grant failed", company_id=company_id,
                        mailbox=email, error=str(exc))
            mailbox_results.append({**entry, "status": "failed", "message": str(exc)})
            continue
        mailbox_results.append({**entry, "status": "added"})

    summary: dict[str, int] = {"added": 0, "already": 0, "skipped": 0, "failed": 0}
    for item in group_results + mailbox_results:
        summary[item["status"]] += 1
    log_info(
        "M365 access copied between users",
        company_id=company_id,
        source_upn=source_upn,
        target_upn=target_identity,
        **summary,
    )
    return {"groups": group_results, "mailboxes": mailbox_results, "summary": summary}

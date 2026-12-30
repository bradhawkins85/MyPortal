"""The lists an access review is made of, read once when the review starts.

With Microsoft 365 connected: active accounts, the members of each group, and
who can open each shared mailbox. Otherwise the company's current staff.

Accounts and groups are read live, and a failure stops the review rather than
leaving a gap nobody would notice. Mailbox access comes from the regular mailbox
sync, because reading it takes a connection to Exchange Online per tenant.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.logging import log_warning
from app.repositories import access_reviews as repo
from app.repositories import staff as staff_repo
from app.services import m365 as m365_service
from app.services.m365 import M365Error
from app.services.m365_group_cleanup import describe_group

GRAPH = "https://graph.microsoft.com/v1.0"
GROUP_SELECT = "id,displayName,mail,mailEnabled,securityEnabled,groupTypes,onPremisesSyncEnabled"
MEMBER_SELECT = "id,displayName,userPrincipalName,mail,accountEnabled"
PARALLEL_READS = 4
STALE_AFTER = timedelta(days=7)

M365, STAFF = "m365", "staff"


class SourceError(Exception):
    """Why the lists couldn't be read, in words for the service desk."""


@dataclass
class Snapshot:
    source: str
    sections: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _moment(value: Any) -> datetime | None:
    """A UTC time without a zone, as the database keeps it."""
    if isinstance(value, str) and value:
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def _text(value: Any, limit: int = 255) -> str:
    return " ".join(str(value or "").split())[:limit]


def _person(name: Any, account: Any, details: str = "", last_sign_in_at: datetime | None = None) -> dict[str, Any]:
    account = _text(account, 320)
    return {
        "name": _text(name) or account or "Unnamed account", "account": account or None,
        "details": _text(details, 500) or None, "last_sign_in_at": last_sign_in_at,
    }


def _section(kind: str, name: Any, detail: str, people: list[dict[str, Any]]) -> dict[str, Any]:
    people.sort(key=lambda person: (person["name"].lower(), person["account"] or ""))
    return {"kind": kind, "name": _text(name) or "Unnamed", "detail": _text(detail) or None, "people": people}


def _address(user: Mapping[str, Any]) -> str:
    """How people know the account: a guest's own address rather than its long internal name."""
    principal = str(user.get("userPrincipalName") or "")
    return str(user.get("mail") or principal) if "#ext#" in principal.lower() else principal


async def snapshot(company_id: int, *, include_groups: bool, include_mailboxes: bool, use_m365: bool = True) -> Snapshot:
    """Read the company's lists. Raises :class:`SourceError` when they can't all be read."""
    if not (use_m365 and await repo.is_connected(company_id)):
        return await _staff(company_id)
    result = Snapshot(M365)
    try:
        await _accounts(company_id, result)
        if include_groups:
            token = await m365_service.acquire_access_token(company_id, force_client_credentials=True)
            await _groups(token, result)
    except M365Error as exc:
        log_warning("Access review: Microsoft 365 could not be read", company_id=company_id, error=str(exc))
        raise SourceError(
            "Microsoft 365 refused access. The connection needs permission to read users, groups and roles."
            if exc.http_status == 403 else "Microsoft 365 couldn't be read. Check the Office 365 connection."
        ) from exc
    if include_mailboxes:
        await _mailboxes(company_id, result)
    return result


async def _staff(company_id: int) -> Snapshot:
    rows = await staff_repo.list_staff(company_id, enabled=True, exclude_ex_staff=True)
    people = [
        _person(" ".join(filter(None, (row.get("first_name"), row.get("last_name")))), row.get("email"),
                row.get("job_title") or "")
        for row in rows
    ]
    if not people:
        raise SourceError("This company has no current staff to review.")
    return Snapshot(STAFF, [_section(repo.ACCOUNTS, "People", "Everyone listed as current staff", people)])


async def _accounts(company_id: int, result: Snapshot) -> None:
    users = [
        user for user in await m365_service.get_all_users(company_id, force_client_credentials=True)
        if user.get("id") and user.get("accountEnabled") is not False
    ]
    if not users:
        raise SourceError("Microsoft 365 returned no active accounts.")
    token = await m365_service.acquire_access_token(company_id, force_client_credentials=True)
    roles = await _roles(token)
    people = []
    for user in users:
        details = [f"Administrator: {', '.join(sorted(roles[user['id']]))}"] if user["id"] in roles else []
        if "#ext#" in str(user.get("userPrincipalName") or "").lower():
            details.append("Guest from outside the company")
        if user.get("jobTitle"):
            details.append(str(user["jobTitle"]))
        activity = user.get("signInActivity") or {}
        people.append(_person(
            user.get("displayName"), _address(user), " · ".join(details), _moment(activity.get("lastSignInDateTime")),
        ))
    result.sections.append(_section(repo.ACCOUNTS, "Accounts", "Everyone who can sign in to Microsoft 365", people))
    if not any(person["last_sign_in_at"] for person in people):
        result.notes.append("Microsoft 365 doesn't share last sign-in dates for this company, so none are shown.")


async def _roles(token: str) -> dict[str, set[str]]:
    held: dict[str, set[str]] = {}
    for role in await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
        token, f"{GRAPH}/directoryRoles?$select=id,displayName"
    ):
        role_id = m365_service._graph_path_segment(str(role["id"]))  # pyright: ignore[reportPrivateUsage]
        for member in await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
            token, f"{GRAPH}/directoryRoles/{role_id}/members?$select=id"
        ):
            held.setdefault(str(member.get("id")), set()).add(str(role.get("displayName") or "Unnamed role"))
    return held


async def _groups(token: str, result: Snapshot) -> None:
    groups = await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
        token, f"{GRAPH}/groups?$select={GROUP_SELECT}&$top=999"
    )
    by_rule = [group for group in groups if "DynamicMembership" in (group.get("groupTypes") or [])]
    limit = asyncio.Semaphore(PARALLEL_READS)

    async def read(group: Mapping[str, Any]) -> dict[str, Any] | None:
        group_id = m365_service._graph_path_segment(str(group["id"]))  # pyright: ignore[reportPrivateUsage]
        async with limit:
            try:
                members = await m365_service._graph_get_all(  # pyright: ignore[reportPrivateUsage]
                    token, f"{GRAPH}/groups/{group_id}/members/microsoft.graph.user?$select={MEMBER_SELECT}&$top=999"
                )
            except M365Error as exc:
                if exc.http_status == 404:  # Deleted since the list of groups was read.
                    return None
                raise
        people = [
            _person(member.get("displayName"), _address(member),
                    "Guest from outside the company" if "#ext#" in str(member.get("userPrincipalName") or "").lower() else "")
            for member in members if member.get("accountEnabled") is not False
        ]
        if not people:
            return None
        info = describe_group(dict(group))
        synced = ", synced from Active Directory" if group.get("onPremisesSyncEnabled") else ""
        return _section(repo.GROUP, group.get("displayName"), info["kind"] + synced, people)

    found = await asyncio.gather(*(read(group) for group in groups if group.get("id") and group not in by_rule))
    result.sections.extend(sorted(filter(None, found), key=lambda section: section["name"].lower()))
    if by_rule:
        count = len(by_rule)
        result.notes.append(
            f"{count} group{'' if count == 1 else 's'} with members chosen by a rule "
            f"{'is' if count == 1 else 'are'} not included."
        )


async def _mailboxes(company_id: int, result: Snapshot) -> None:
    read_at = _moment(await repo.mailbox_access_read_at(company_id))
    if read_at is None:
        result.notes.append("Access to shared mailboxes couldn't be read, so shared mailboxes are not included.")
        return
    if datetime.now(timezone.utc).replace(tzinfo=None) - read_at > STALE_AFTER:
        result.notes.append(f"Access to shared mailboxes was last read on {read_at.day} {read_at:%B %Y}.")
    found: dict[str, tuple[str, dict[str, dict[str, Any]]]] = {}
    for row in await repo.list_shared_mailbox_access(company_id):
        mailbox = str(row["mailbox"])
        _, people = found.setdefault(mailbox, (str(row["display_name"] or mailbox), {}))
        people.setdefault(str(row["member_upn"]).lower(), _person(row["member_display_name"], row["member_upn"]))
    for mailbox, (name, people) in found.items():
        result.sections.append(_section(repo.MAILBOX, name, mailbox, list(people.values())))

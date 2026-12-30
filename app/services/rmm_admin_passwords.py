"""Unique local administrator passwords for Windows devices.

For companies that turn it on, MyPortal gives one local administrator account on
each device its own password, and changes it on a schedule and some hours after
someone views it. A built-in script (``rmm_builtin/admin_password.ps1``) runs as
an ``admin_password`` run.

The password a device uses must never be lost, so each new one is saved as a new
version of the account's credential vault secret *before* it's sent, and noted as
an attempt. Only when the device reports ``set`` does that version become the
confirmed one. An attempt the device may have carried out without telling us
(it timed out, or its result was lost) stays listed, and viewing the password
shows both.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from app.core.database import db
from app.core.logging import log_info, log_warning
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_admin_passwords as repo
from app.repositories import vault as vault_repo
from app.security.encryption import encrypt_secret
from app.services import rmm_scripts
from app.services.rmm_recovery_keys import is_windows, vault_problem
from app.services.rmm_scripts import RunRequestError

RUN_SOURCE = "admin_password"
MARKER = "##myportal-admin-password="
CHANGES_PER_TICK = 25
TIMEOUT_SECONDS = 180
AUTO_EXPIRY = timedelta(minutes=30)
MANUAL_EXPIRY = timedelta(hours=24)
# How long until another try, by how the last one ended.
RETRY_AFTER = {"unknown": timedelta(hours=1), "unchanged": timedelta(hours=24), "skipped": timedelta(days=7)}

ACCOUNT_KINDS = ("managed", "builtin")
CHANGE_DAYS = (7, 14, 30, 60, 90)
AFTER_VIEW_HOURS = (1, 4, 8, 24)
_ACCOUNT_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,18}[A-Za-z0-9])?")
# Names Windows uses itself, or that would be mistaken for the built-in account.
_RESERVED_NAMES = {"administrator", "admin", "guest", "defaultaccount", "wdagutilityaccount", "system", "user", "public",
                   "all", "none", "network", "service", "local", "builtin"}

# No letters or digits that look alike, so a password can be typed from a screen.
_LOWER, _UPPER, _DIGITS = "abcdefghjkmnpqrstuvwxyz", "ABCDEFGHJKLMNPQRSTUVWXYZ", "23456789"
_GROUPS, _GROUP_LENGTH = 5, 4

_BUILTIN = Path(__file__).parent / "rmm_builtin"
_MARKED_LINE = re.compile(re.escape(MARKER) + r"([^\r\n]*)\r?\n?")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_datetime(value: Any) -> Any:
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def generate_password() -> str:
    """Five groups of four, always with upper case, lower case and digits; the hyphens count as symbols."""

    letters = [secrets.choice(_LOWER), secrets.choice(_UPPER), secrets.choice(_DIGITS)]
    letters += [secrets.choice(_LOWER + _UPPER + _DIGITS) for _ in range(_GROUPS * _GROUP_LENGTH - len(letters))]
    secrets.SystemRandom().shuffle(letters)
    text = "".join(letters)
    return "-".join(text[start:start + _GROUP_LENGTH] for start in range(0, len(text), _GROUP_LENGTH))


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #


def clean_settings(form: Mapping[str, Any]) -> dict[str, Any]:
    """Settings from the form, or ValueError with a message for the person."""

    kind = str(form.get("account_kind") or "managed")
    if kind not in ACCOUNT_KINDS:
        raise ValueError("Choose which account to manage.")
    name = str(form.get("account_name") or "").strip() or repo.DEFAULTS["account_name"]
    if kind == "managed" and (not _ACCOUNT_NAME.fullmatch(name) or name.casefold() in _RESERVED_NAMES):
        raise ValueError("Enter an account name of up to 20 letters, numbers, dots, hyphens or underscores that Windows doesn't use itself.")
    try:
        days, hours = int(str(form.get("change_days"))), int(str(form.get("after_view_hours")))
    except ValueError:
        days = hours = 0
    if days not in CHANGE_DAYS or hours not in AFTER_VIEW_HOURS:
        raise ValueError("Choose when passwords change.")
    return {"is_enabled": str(form.get("is_enabled") or "") in ("1", "on"), "account_kind": kind,
            "account_name": name if kind == "managed" else repo.DEFAULTS["account_name"], "change_days": days,
            "after_view_hours": hours, "include_servers": str(form.get("include_servers") or "") in ("1", "on")}


async def save_settings(company_id: int, settings: dict[str, Any], *, user_id: int | None) -> None:
    if settings["is_enabled"] and await vault_problem(company_id):
        raise ValueError("Turn on the credential vault for this company first.")
    await repo.save_settings(company_id, settings, user_id=user_id, now=utcnow())
    # A shorter schedule applies to today's passwords too; a longer one starts with their next change.
    for account in await repo.list_changed(company_id):
        due = _as_datetime(account["changed_at"]) + timedelta(days=int(settings["change_days"]))
        if due < _as_datetime(account["change_after"]):
            await repo.set_change_after(int(account["id"]), due)


def account_key(settings: Mapping[str, Any]) -> str:
    return "builtin" if settings["account_kind"] == "builtin" else str(settings["account_name"]).lower()


# --------------------------------------------------------------------------- #
# Changing a password
# --------------------------------------------------------------------------- #


async def queue_change(agent: Mapping[str, Any] | None, *, user_id: int | None = None,
                       expires_in: timedelta = MANUAL_EXPIRY) -> int | None:
    """Queue a new password for a device, or return ``None`` when a change is already under way."""

    if not is_windows(agent) or agent.get("status") != "active":
        raise RunRequestError({"device": "Admin passwords need an active RMM agent on Windows."})
    agent_id, company_id = int(agent["id"]), int(agent["company_id"])
    settings = await repo.get_settings(company_id)
    if not settings["is_enabled"] or await vault_problem(company_id):
        raise RunRequestError({"device": "Admin passwords are off for this company."})
    content = (_BUILTIN / "admin_password.ps1").read_text(encoding="utf-8")
    script = {"id": None, "name": "Change admin password", "path": "builtin/admin_password.ps1", "language": "powershell",
              "content_sha256": hashlib.sha256(content.encode()).hexdigest()}
    problem = rmm_scripts.device_problem(script, agent)
    if problem:
        raise RunRequestError({"device": problem})
    managed = settings["account_kind"] == "managed"
    async with db.acquire_lock(f"rmm-admin-password:{agent_id}", timeout=10) as acquired:
        if not acquired or await rmm_repo.has_active_source_run(agent_id, run_source=RUN_SOURCE):
            return None
        now = utcnow()
        account = await repo.ensure_account(
            company_id=company_id, agent_id=agent_id, asset_id=agent.get("asset_id"),
            device_name=str(agent.get("hostname") or f"Device {agent_id}")[:255], account_key=account_key(settings),
            account_name=settings["account_name"] if managed else "Administrator")
        password, version, made_at = await _next_password(account, agent, now)
        attempt_id = await repo.add_attempt(int(account["id"]), version, made_at)
        run_id = await rmm_repo.create_run(
            script=script, content=content, agent_id=agent_id, company_id=company_id, asset_id=agent.get("asset_id"),
            requested_by_user_id=user_id, inputs=[],
            payload_encrypted=encrypt_secret(json.dumps({"env": {
                "MYPORTAL_ADMIN_PASSWORD": password, "MYPORTAL_ADMIN_ACCOUNT": settings["account_name"] if managed else "",
                "MYPORTAL_INCLUDE_SERVERS": "1" if settings["include_servers"] else "0"}})),
            timeout_seconds=TIMEOUT_SECONDS, expires_at=now + expires_in, run_source=RUN_SOURCE,
        )
        await repo.set_attempt_run(attempt_id, run_id)
        await repo.set_next_try(int(account["id"]), now + RETRY_AFTER["unknown"])
    rmm_scripts.notify_agent(agent_id)
    return run_id


async def _next_password(account: Mapping[str, Any], agent: Mapping[str, Any], now: datetime) -> tuple[str, int, datetime]:
    """The password to send, its vault version and when it was made. One the device never confirmed
    is sent again, so there are never more than two it could be using."""

    waiting = await repo.newest_unconfirmed(int(account["id"]))
    if waiting and account.get("credential_id") is not None:
        saved = await vault_repo.reveal(int(account["company_id"]), int(account["credential_id"]), int(waiting["version"]))
        if saved is not None:
            return saved[1], saved[0], _as_datetime(waiting["created_at"])
    password = generate_password()
    return password, await _save_version(account, password, agent), now


async def _save_version(account: Mapping[str, Any], password: str, agent: Mapping[str, Any]) -> int:
    """Save a password in the vault and return its version."""

    company_id = int(account["company_id"])
    if account.get("credential_id") is not None:
        saved = await vault_repo.add_version(company_id=company_id, credential_id=int(account["credential_id"]),
                                             plaintext=password, created_by=None)
        if saved is not None:
            return int(saved["current_version"])
    # First password, or someone archived the old secret in the vault.
    links = [("asset", int(agent["asset_id"]))] if agent.get("asset_id") is not None else []
    credential = await vault_repo.create_credential(
        company_id=company_id, name=f"Local admin: {str(account['device_name'])[:120]}", username=account["account_name"],
        credential_class="device", owner="MyPortal admin passwords", intended_recipient=None, expires_on=None, review_on=None,
        plaintext=password, created_by=None, links=links)
    await repo.set_credential(int(account["id"]), int(credential["id"]))
    return int(credential["current_version"])


def take_marker(stdout: str) -> tuple[str, dict[str, Any] | None]:
    """Remove the reported line from ``stdout``; return the rest and what it said."""

    found = _MARKED_LINE.findall(stdout)
    if not found:
        return stdout, None
    try:
        report = json.loads(base64.b64decode(found[-1].strip(), validate=True).decode("utf-8-sig"))
    except ValueError:
        report = None
    return _MARKED_LINE.sub("", stdout), report if isinstance(report, dict) else None


async def capture(agent: Mapping[str, Any], run: Mapping[str, Any], stdout: str) -> str:
    """Note what the device did with its new password."""

    if run.get("run_source") != RUN_SOURCE:
        return stdout
    stdout, report = take_marker(stdout)
    agent_id = int(agent["id"])
    attempt = await repo.find_attempt(agent_id, int(run["id"]))
    if attempt is None:
        return stdout
    now = utcnow()
    account_id, version = int(attempt["account_id"]), int(attempt["version"])
    status = report.get("status") if report else None
    message = str(report.get("message") or "").strip()[:500] if report else ""
    if status == "set":
        settings = await repo.get_settings(int(run.get("company_id") or agent["company_id"]))
        change_after = now + timedelta(days=int(settings["change_days"]))
        viewed = _as_datetime(attempt.get("last_viewed_at"))
        if viewed and viewed >= _as_datetime(attempt["created_at"]):  # it may have been shown while under way
            change_after = min(change_after, viewed + timedelta(hours=int(settings["after_view_hours"])))
        await repo.confirm(account_id, version=version, account_name=str(report.get("account") or "")[:64] or "Administrator",
                           disabled=report.get("disabled") is True, problem=message or None, change_after=change_after, now=now)
    elif status in ("unchanged", "skipped"):
        await repo.delete_attempt(int(attempt["id"]))
        await repo.set_result(account_id, result=status, problem=message or "The device gave no reason.",
                              next_try_at=now + RETRY_AFTER[status])
    else:  # the script stopped partway, so the password may have changed: keep both
        status = "unknown"
        await repo.set_result(account_id, result=status, problem="The device didn't say whether it changed the password.",
                              next_try_at=now + RETRY_AFTER[status])
    log_info("RMM admin password change finished", agent_id=agent_id, run_id=run.get("id"), status=status)
    return stdout


async def strip_live_output(agent: Mapping[str, Any], run_id: int, stdout: str) -> str:
    return take_marker(stdout)[0]


async def tick() -> None:
    """Change passwords that are due on connected devices."""

    if not await repo.any_enabled():
        return
    now = utcnow()
    agents = await repo.list_agents_due(run_source=RUN_SOURCE, now=now, seen_after=now - rmm_scripts.AGENT_CONNECTED_WINDOW,
                                        limit=CHANGES_PER_TICK)
    for agent in agents:
        try:
            await queue_change(agent, expires_in=AUTO_EXPIRY)
        except Exception as exc:  # noqa: BLE001 - one device must not stop the others
            log_warning("Could not queue an admin password change", agent_id=agent.get("id"), error=type(exc).__name__)


# --------------------------------------------------------------------------- #
# Showing
# --------------------------------------------------------------------------- #


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else str(value) if value else None


def _status(account: Mapping[str, Any] | None, possible: list[int], changing: str | None, managed: bool) -> tuple[str, str]:
    """The label and pill variant for a device."""

    if account and not managed:
        return "No longer managed", "neutral"
    if changing:
        return ("Waiting for the device", "neutral") if changing == "queued" else ("Changing now", "info")
    if account is None:
        return "Not set yet", "neutral"
    if possible:
        return "Not confirmed", "warning"
    result = account.get("last_result")
    if result == "skipped":
        return "Skipped", "neutral"
    if result == "unchanged":
        return "Change failed", "danger"
    if account.get("confirmed_version") is None:
        return "Not set yet", "neutral"
    if account.get("is_disabled"):
        return "Account disabled", "warning"
    return ("Password set", "warning" if account.get("problem") else "success")


def _row(device: str, asset_id: Any, account: Mapping[str, Any] | None, *, possible: list[int], changing: str | None,
         managed: bool) -> dict[str, Any]:
    label, variant = _status(account, possible, changing, managed)
    known = account or {}
    return {
        "device": device, "asset_id": asset_id, "label": label, "variant": variant, "managed": managed,
        "account_id": int(known["id"]) if known else None, "account": known.get("account_name"),
        "problem": known.get("problem") if managed and not changing else None,
        "can_show": bool(known) and known.get("credential_id") is not None
        and (known.get("confirmed_version") is not None or bool(possible)),
        "changed_at": _iso(known.get("changed_at")), "change_after": _iso(known.get("change_after")) if managed else None,
        "last_viewed_at": _iso(known.get("last_viewed_at")), "last_viewed_by": known.get("last_viewed_by"),
    }


async def _rows(company_id: int, settings: Mapping[str, Any], *, agent_id: int | None = None) -> list[dict[str, Any]]:
    """One row per device for its managed account, and one per account MyPortal managed before."""

    accounts = await repo.list_accounts(company_id)
    possible = await repo.list_possible(company_id)
    changing = await repo.changing_agents(company_id, RUN_SOURCE)
    key = account_key(settings)
    devices = {int(device["agent_id"]): device for device in await repo.list_devices(company_id)}
    current = {int(item["agent_id"]): item for item in accounts
               if item.get("agent_id") is not None and int(item["agent_id"]) in devices and item["account_key"] == key}
    rows = []
    for device_id, device in devices.items():
        if agent_id is not None and device_id != agent_id:
            continue
        account = current.get(device_id)
        row = _row(device.get("asset_name") or device.get("hostname") or f"Device {device_id}", device.get("asset_id"), account,
                   possible=possible.get(int(account["id"]), []) if account else [], changing=changing.get(device_id),
                   managed=bool(settings["is_enabled"]))
        if settings["is_enabled"] or row["can_show"]:
            rows.append(row)
    listed = {int(item["id"]) for item in current.values()}
    for item in accounts:
        if int(item["id"]) in listed or (agent_id is not None and item.get("agent_id") != agent_id):
            continue
        row = _row(item.get("asset_name") or item["device_name"], item.get("asset_id") if item.get("asset_name") else None, item,
                   possible=possible.get(int(item["id"]), []), changing=None, managed=False)
        if row["can_show"]:
            rows.append(row)
    return sorted(rows, key=lambda row: (row["device"].casefold(), not row["managed"], str(row["account"])))


async def company_report(company_id: int) -> dict[str, Any]:
    settings = await repo.get_settings(company_id)
    rows = await _rows(company_id, settings)
    managed = [row for row in rows if row["managed"]]
    return {"settings": settings, "vault_problem": await vault_problem(company_id), "rows": rows,
            "devices": len({row["device"] for row in managed}),
            "set": sum(row["variant"] == "success" for row in managed),
            "attention": sum(row["variant"] in ("warning", "danger") for row in managed)}


async def for_device(agent: Mapping[str, Any] | None, company_id: int) -> dict[str, Any] | None:
    """The asset page's section, or None when there's nothing to show for this device."""

    if not is_windows(agent):
        return None
    settings = await repo.get_settings(company_id)
    active = bool(settings["is_enabled"]) and await vault_problem(company_id) is None
    rows = await _rows(company_id, settings, agent_id=int(agent["id"]))
    return {"rows": rows, "active": active, "settings": settings} if active or rows else None


async def reveal(company_id: int, account_id: int, *, user_id: int) -> dict[str, Any] | None:
    """The password, or each one the device may be using. Viewing brings the next change forward.
    The caller checks permission and writes the audit entry."""

    account = await repo.get_account(company_id, account_id)
    if account is None or account.get("credential_id") is None:
        return None
    versions = [int(account["confirmed_version"])] if account.get("confirmed_version") is not None else []
    versions += [version for version in (await repo.list_possible(company_id)).get(account_id, []) if version not in versions]
    passwords = []
    for version in versions:
        revealed = await vault_repo.reveal(company_id, int(account["credential_id"]), version)
        if revealed is not None:
            passwords.append(revealed[1])
    if not passwords:
        return None
    settings = await repo.get_settings(company_id)
    managed = bool(settings["is_enabled"]) and account["account_key"] == account_key(settings)
    now = utcnow()
    await repo.mark_viewed(account_id, user_id=user_id, now=now,
                           change_after=now + timedelta(hours=int(settings["after_view_hours"])))
    account = await repo.get_account(company_id, account_id) or account
    changing = await repo.changing_agents(company_id, RUN_SOURCE)
    return {
        "confirmed": account.get("confirmed_version") is not None, "changing": managed and account.get("agent_id") in changing,
        "account_id": account_id, "device": account.get("asset_name") or account["device_name"],
        "account": account["account_name"], "passwords": passwords, "is_disabled": bool(account["is_disabled"]),
        "is_hidden": account["account_key"] != "builtin", "change_after": _iso(account["change_after"]) if managed else None,
        "asset_id": account.get("asset_id") if account.get("asset_name") else None,
        "credential_id": int(account["credential_id"]),
    }


rmm_scripts.register_run_hooks("admin_passwords", live_output=strip_live_output, result=capture)

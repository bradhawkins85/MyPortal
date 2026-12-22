"""Repository for the MyPortal Tray App tables.

All access to ``tray_install_tokens``, ``tray_devices``, ``tray_menu_configs``
and ``tray_command_log`` flows through this module so callers never embed raw
SQL.  Functions accept and return plain ``dict`` objects, matching the style
used by other repositories such as :mod:`app.repositories.chat`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.database import db


# ---------------------------------------------------------------------------
# Install tokens
# ---------------------------------------------------------------------------


async def create_install_token(
    *,
    label: str,
    company_id: int | None,
    token_hash: str,
    token_prefix: str,
    created_by_user_id: int | None,
    expires_at: datetime | None = None,
) -> dict[str, Any]:
    if db.is_sqlite():
        await db.execute(
            """INSERT INTO tray_install_tokens
               (company_id, label, token_hash, token_prefix,
                created_by_user_id, expires_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (company_id, label, token_hash, token_prefix, created_by_user_id, expires_at),
        )
    else:
        await db.execute(
            """INSERT INTO tray_install_tokens
               (company_id, label, token_hash, token_prefix,
                created_by_user_id, expires_at)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (company_id, label, token_hash, token_prefix, created_by_user_id, expires_at),
        )
    row = await db.fetch_one(
        "SELECT * FROM tray_install_tokens WHERE token_hash = %s"
        if not db.is_sqlite()
        else "SELECT * FROM tray_install_tokens WHERE token_hash = ?",
        (token_hash,),
    )
    return dict(row) if row else {}


async def list_install_tokens(*, company_id: int | None = None) -> list[dict[str, Any]]:
    base_query = (
        "SELECT t.*, c.name AS company_name "
        "FROM tray_install_tokens AS t "
        "LEFT JOIN companies AS c ON c.id = t.company_id"
    )
    if company_id is None:
        rows = await db.fetch_all(f"{base_query} ORDER BY t.created_at DESC")
    else:
        placeholder = "?" if db.is_sqlite() else "%s"
        rows = await db.fetch_all(
            f"{base_query} WHERE t.company_id = {placeholder} "
            "ORDER BY t.created_at DESC",
            (company_id,),
        )
    return [dict(r) for r in rows]


async def get_install_token_by_hash(token_hash: str) -> dict[str, Any] | None:
    placeholder = "?" if db.is_sqlite() else "%s"
    row = await db.fetch_one(
        f"SELECT * FROM tray_install_tokens WHERE token_hash = {placeholder}",  # nosec B608
        (token_hash,),
    )
    return dict(row) if row else None


async def mark_install_token_used(token_id: int) -> None:
    placeholder = "?" if db.is_sqlite() else "%s"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"UPDATE tray_install_tokens SET last_used_at = {placeholder}, "  # nosec B608
        f"use_count = use_count + 1 WHERE id = {placeholder}",
        (now, token_id),
    )


async def revoke_install_token(token_id: int) -> None:
    placeholder = "?" if db.is_sqlite() else "%s"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"UPDATE tray_install_tokens SET revoked_at = {placeholder} "  # nosec B608
        f"WHERE id = {placeholder}",
        (now, token_id),
    )


async def delete_revoked_install_tokens() -> int:
    rows = await db.fetch_all(
        "SELECT id FROM tray_install_tokens WHERE revoked_at IS NOT NULL"
    )
    if not rows:
        return 0
    await db.execute("DELETE FROM tray_install_tokens WHERE revoked_at IS NOT NULL")
    return len(rows)


async def get_install_token_by_id(token_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM tray_install_tokens WHERE id = ?",
        (token_id,),
    )
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Deployment links
#
# Queries use ``?`` placeholders throughout; the database layer translates them
# for MySQL, so no SQL string is ever assembled at runtime.
# ---------------------------------------------------------------------------

async def create_deployment_link(
    *,
    company_id: int,
    label: str,
    slug_hash: str,
    slug_prefix: str,
    slug_encrypted: str,
    install_token_id: int | None,
    install_token_encrypted: str,
    created_by_user_id: int | None,
    expires_at: datetime | None,
    provisioning_encrypted: str | None = None,
) -> dict[str, Any]:
    await db.execute(
        """INSERT INTO tray_deployment_links
           (company_id, label, slug_hash, slug_prefix, slug_encrypted,
            install_token_id, install_token_encrypted, created_by_user_id,
            expires_at, provisioning_encrypted)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            company_id,
            label,
            slug_hash,
            slug_prefix,
            slug_encrypted,
            install_token_id,
            install_token_encrypted,
            created_by_user_id,
            expires_at,
            provisioning_encrypted,
        ),
    )
    return await get_deployment_link_by_slug_hash(slug_hash) or {}


async def list_deployment_links(
    *, company_id: int | None = None
) -> list[dict[str, Any]]:
    if company_id is None:
        rows = await db.fetch_all(
            "SELECT l.*, c.name AS company_name "
            "FROM tray_deployment_links AS l "
            "LEFT JOIN companies AS c ON c.id = l.company_id "
            "ORDER BY l.created_at DESC"
        )
    else:
        rows = await db.fetch_all(
            "SELECT l.*, c.name AS company_name "
            "FROM tray_deployment_links AS l "
            "LEFT JOIN companies AS c ON c.id = l.company_id "
            "WHERE l.company_id = ? ORDER BY l.created_at DESC",
            (company_id,),
        )
    return [dict(r) for r in rows]


async def get_deployment_link(link_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM tray_deployment_links WHERE id = ?",
        (link_id,),
    )
    return dict(row) if row else None


async def get_deployment_link_by_slug_hash(slug_hash: str) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT l.*, c.name AS company_name "
        "FROM tray_deployment_links AS l "
        "LEFT JOIN companies AS c ON c.id = l.company_id "
        "WHERE l.slug_hash = ?",
        (slug_hash,),
    )
    return dict(row) if row else None


async def revoke_deployment_link(link_id: int) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.execute(
        "UPDATE tray_deployment_links SET revoked_at = ? WHERE id = ?",
        (now, link_id),
    )


async def list_active_deployment_links(company_id: int | None = None) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if company_id is None:
        rows = await db.fetch_all(
            "SELECT * FROM tray_deployment_links WHERE revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > ?) ORDER BY id",
            (now,),
        )
    else:
        rows = await db.fetch_all(
            "SELECT * FROM tray_deployment_links WHERE revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > ?) AND company_id = ? ORDER BY id",
            (now, company_id),
        )
    return [dict(r) for r in rows]


async def create_deployment_build(link_id: int) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO tray_deployment_builds (deployment_link_id, status) VALUES (?, 'queued')",
        (link_id,),
    )


async def get_deployment_build(build_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM tray_deployment_builds WHERE id = ?",
        (build_id,),
    )
    return dict(row) if row else None


async def list_deployment_builds(link_id: int | None = None) -> list[dict[str, Any]]:
    """Return builds newest first, for one link or for every link."""

    if link_id is None:
        rows = await db.fetch_all("SELECT * FROM tray_deployment_builds ORDER BY id DESC")
    else:
        rows = await db.fetch_all(
            "SELECT * FROM tray_deployment_builds WHERE deployment_link_id = ? ORDER BY id DESC",
            (link_id,),
        )
    return [dict(r) for r in rows]


async def get_latest_ready_deployment_build(link_id: int) -> dict[str, Any] | None:
    row = await db.fetch_one(
        "SELECT * FROM tray_deployment_builds WHERE deployment_link_id = ? "
        "AND status = 'ready' ORDER BY id DESC LIMIT 1",
        (link_id,),
    )
    return dict(row) if row else None


async def get_next_claimable_deployment_build(
    stale_before: datetime, *, supports_ppkg: bool = False
) -> dict[str, Any] | None:
    """Return the oldest queued build, or a build whose agent stopped reporting."""

    row = await db.fetch_one(
        "SELECT b.* FROM tray_deployment_builds AS b "
        "JOIN tray_deployment_links AS l ON l.id = b.deployment_link_id "
        "WHERE l.revoked_at IS NULL AND (b.status = 'queued' "
        "OR (b.status = 'building' AND b.claimed_at < ?)) "
        "AND (? = 1 OR l.provisioning_encrypted IS NULL OR l.provisioning_encrypted = '') "
        "ORDER BY b.id LIMIT 1",
        (stale_before, int(supports_ppkg)),
    )
    return dict(row) if row else None


async def claim_deployment_build(
    build_id: int, *, release_tag: str, stale_before: datetime
) -> bool:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    updated = await db.execute_rowcount(
        "UPDATE tray_deployment_builds SET status = 'building', release_tag = ?, "
        "claimed_at = ?, error = NULL WHERE id = ? AND (status = 'queued' "
        "OR (status = 'building' AND claimed_at < ?))",
        (release_tag, now, build_id, stale_before),
    )
    return updated > 0


async def complete_deployment_build(
    build_id: int, *, msi_sha256: str, exe_sha256: str,
    ppkg_sha256: str | None = None, ppkg_password_encrypted: str | None = None,
) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.execute(
        "UPDATE tray_deployment_builds SET status = 'ready', msi_sha256 = ?, "
        "exe_sha256 = ?, ppkg_sha256 = ?, ppkg_password_encrypted = ?, "
        "completed_at = ?, error = NULL WHERE id = ?",
        (msi_sha256, exe_sha256, ppkg_sha256, ppkg_password_encrypted, now, build_id),
    )


async def fail_deployment_build(build_id: int, *, error: str) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.execute(
        "UPDATE tray_deployment_builds SET status = 'failed', error = ?, "
        "completed_at = ? WHERE id = ?",
        (error, now, build_id),
    )


async def supersede_deployment_builds(link_id: int, *, keep_build_id: int) -> list[int]:
    """Mark older ready builds as superseded and return their ids."""

    rows = await db.fetch_all(
        "SELECT id FROM tray_deployment_builds WHERE deployment_link_id = ? "
        "AND status = 'ready' AND id <> ?",
        (link_id, keep_build_id),
    )
    ids = [int(r["id"]) for r in rows]
    for build_id in ids:
        await db.execute(
            "UPDATE tray_deployment_builds SET status = 'superseded' WHERE id = ?",
            (build_id,),
        )
    return ids


async def mark_deployment_link_downloaded(link_id: int) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.execute(
        "UPDATE tray_deployment_links SET last_downloaded_at = ?, "
        "download_count = download_count + 1 WHERE id = ?",
        (now, link_id),
    )


# ---------------------------------------------------------------------------
# Devices
# ---------------------------------------------------------------------------


async def mark_setup_ticket_processed(device_id: int) -> None:
    await db.execute(
        "UPDATE tray_devices SET setup_ticket_processed = 1 WHERE id = ?",
        (device_id,),
    )


async def create_device(
    *,
    company_id: int | None,
    asset_id: int | None,
    device_uid: str,
    enrolment_token_id: int | None,
    auth_token_hash: str,
    auth_token_prefix: str,
    os: str,
    os_version: str | None,
    hostname: str | None,
    serial_number: str | None,
    agent_version: str | None,
    console_user: str | None,
    status: str = "active",
) -> dict[str, Any]:
    placeholder = "?" if db.is_sqlite() else "%s"
    columns = (
        "company_id, asset_id, device_uid, enrolment_token_id, auth_token_hash, "
        "auth_token_prefix, os, os_version, hostname, serial_number, "
        "agent_version, console_user, status"
    )
    values = ", ".join([placeholder] * 13)
    # The column list is hardcoded and the VALUES placeholders come only from the fixed value count.
    await db.execute(
        f"INSERT INTO tray_devices ({columns}) VALUES ({values})",  # nosec B608
        (
            company_id,
            asset_id,
            device_uid,
            enrolment_token_id,
            auth_token_hash,
            auth_token_prefix,
            os,
            os_version,
            hostname,
            serial_number,
            agent_version,
            console_user,
            status,
        ),
    )
    return await get_device_by_uid(device_uid) or {}


async def update_device_auth(
    device_id: int,
    *,
    auth_token_hash: str,
    auth_token_prefix: str,
) -> None:
    placeholder = "?" if db.is_sqlite() else "%s"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"UPDATE tray_devices SET auth_token_hash = {placeholder}, "  # nosec B608
        f"auth_token_prefix = {placeholder}, status = 'active', "
        "ui_token_hash = NULL, ui_token_prefix = NULL, "
        f"updated_at = {placeholder} WHERE id = {placeholder}",
        (auth_token_hash, auth_token_prefix, now, device_id),
    )


async def get_device_by_uid(device_uid: str) -> dict[str, Any] | None:
    placeholder = "?" if db.is_sqlite() else "%s"
    row = await db.fetch_one(
        f"SELECT * FROM tray_devices WHERE device_uid = {placeholder}",  # nosec B608
        (device_uid,),
    )
    return dict(row) if row else None


async def get_device_by_id(device_id: int) -> dict[str, Any] | None:
    placeholder = "?" if db.is_sqlite() else "%s"
    row = await db.fetch_one(
        f"SELECT * FROM tray_devices WHERE id = {placeholder}",  # nosec B608
        (device_id,),
    )
    return dict(row) if row else None


async def get_device_by_auth_hash(auth_token_hash: str) -> dict[str, Any] | None:
    placeholder = "?" if db.is_sqlite() else "%s"
    row = await db.fetch_one(
        f"SELECT * FROM tray_devices WHERE auth_token_hash = {placeholder} "  # nosec B608
        "AND status = 'active'",
        (auth_token_hash,),
    )
    return dict(row) if row else None


async def set_device_ui_token(
    device_id: int,
    *,
    ui_token_hash: str,
    ui_token_prefix: str,
) -> None:
    placeholder = "?" if db.is_sqlite() else "%s"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"UPDATE tray_devices SET ui_token_hash = {placeholder}, "  # nosec B608
        f"ui_token_prefix = {placeholder}, updated_at = {placeholder} "
        f"WHERE id = {placeholder}",
        (ui_token_hash, ui_token_prefix, now, device_id),
    )


async def register_device_public_key(device_id: int, public_key: str) -> bool:
    """Store a device's public key unless it already has one. Returns whether
    this call stored it."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # A static statement: the MySQL adapter turns the ``?`` placeholders into ``%s``.
    changed = await db.execute_rowcount(
        "UPDATE tray_devices SET public_key = ?, public_key_registered_at = ?, updated_at = ? "
        "WHERE id = ? AND public_key IS NULL",
        (public_key, now, now, device_id),
    )
    return changed > 0


async def set_device_public_key(device_id: int, public_key: str | None) -> None:
    """Replace (or with ``None`` clear) a device's public key."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    registered = now if public_key else None
    # A static statement: the MySQL adapter turns the ``?`` placeholders into ``%s``.
    await db.execute(
        "UPDATE tray_devices SET public_key = ?, public_key_registered_at = ?, updated_at = ? "
        "WHERE id = ?",
        (public_key, registered, now, device_id),
    )


async def get_device_by_ui_token_hash(ui_token_hash: str) -> dict[str, Any] | None:
    placeholder = "?" if db.is_sqlite() else "%s"
    row = await db.fetch_one(
        f"SELECT * FROM tray_devices WHERE ui_token_hash = {placeholder} "  # nosec B608
        "AND status = 'active'",
        (ui_token_hash,),
    )
    return dict(row) if row else None


async def list_devices(
    *,
    company_id: int | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    placeholder = "?" if db.is_sqlite() else "%s"
    clauses: list[str] = ["1=1"]
    params: list[Any] = []
    if company_id is not None:
        clauses.append(f"company_id = {placeholder}")
        params.append(company_id)
    if status:
        clauses.append(f"status = {placeholder}")
        params.append(status)
    rows = await db.fetch_all(
        f"SELECT * FROM tray_devices WHERE {' AND '.join(clauses)} "  # nosec B608
        "ORDER BY last_seen_utc DESC, created_at DESC",
        tuple(params),
    )
    return [dict(r) for r in rows]


async def list_devices_with_company(*, status: str | None = None) -> list[dict[str, Any]]:
    """Return tray devices with ``company_name`` for the admin device list.

    The company is the one that owns the device's linked asset. Devices with
    no linked asset yet fall back to the company they enrolled under.
    """
    placeholder = "?" if db.is_sqlite() else "%s"
    clauses: list[str] = ["1=1"]
    params: list[Any] = []
    if status:
        clauses.append(f"td.status = {placeholder}")
        params.append(status)
    rows = await db.fetch_all(
        "SELECT td.*, COALESCE(ac.name, dc.name) AS company_name "
        "FROM tray_devices AS td "
        "LEFT JOIN assets AS a ON a.id = td.asset_id "
        "LEFT JOIN companies AS ac ON ac.id = a.company_id "
        "LEFT JOIN companies AS dc ON dc.id = td.company_id "
        f"WHERE {' AND '.join(clauses)} "  # nosec B608
        "ORDER BY td.last_seen_utc DESC, td.created_at DESC",
        tuple(params),
    )
    return [dict(r) for r in rows]


async def list_active_devices_by_asset_ids(asset_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Return one active tray device per asset ID keyed by asset ID.

    Query each asset with a bound parameter instead of interpolating a
    dynamically-sized ``IN`` clause. This keeps user-controlled asset IDs out
    of SQL strings and satisfies static security scanners.
    """
    unique_ids = list(dict.fromkeys(int(asset_id) for asset_id in asset_ids if asset_id))
    if not unique_ids:
        return {}

    query = (
        "SELECT * FROM tray_devices "
        "WHERE status = 'active' AND asset_id = ? "
        "ORDER BY last_seen_utc DESC, updated_at DESC, id DESC LIMIT 1"
        if db.is_sqlite()
        else "SELECT * FROM tray_devices "
        "WHERE status = 'active' AND asset_id = %s "
        "ORDER BY last_seen_utc DESC, updated_at DESC, id DESC LIMIT 1"
    )
    devices_by_asset: dict[int, dict[str, Any]] = {}
    for asset_id in unique_ids:
        row = await db.fetch_one(query, (asset_id,))
        if row:
            devices_by_asset[asset_id] = dict(row)
    return devices_by_asset


async def update_device_heartbeat(
    device_id: int,
    *,
    console_user: str | None,
    last_ip: str | None,
    agent_version: str | None,
    console_user_active: bool | None = None,
) -> None:
    placeholder = "?" if db.is_sqlite() else "%s"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    active = None if console_user_active is None else int(bool(console_user_active))
    if active == 0:
        # Nobody is signed in: keep the last user but mark it as no longer current.
        console_user = None
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"UPDATE tray_devices SET last_seen_utc = {placeholder}, "  # nosec B608
        f"console_user = COALESCE({placeholder}, console_user), "
        f"console_user_active = COALESCE({placeholder}, console_user_active), "
        f"last_ip = COALESCE({placeholder}, last_ip), "
        f"agent_version = COALESCE({placeholder}, agent_version), "
        f"updated_at = {placeholder} WHERE id = {placeholder}",
        (now, console_user, active, last_ip, agent_version, now, device_id),
    )
    from app.repositories import assets as assets_repo

    await assets_repo.record_tray_device_sync(device_id, now)
    from app.repositories import asset_power as asset_power_repo

    await asset_power_repo.record_tray_check_in(device_id, now)


async def touch_device_websocket(device_id: int) -> None:
    """Record that the device's live WebSocket is connected and active."""
    placeholder = "?" if db.is_sqlite() else "%s"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.execute(
        f"UPDATE tray_devices SET ws_last_seen_utc = {placeholder} "  # nosec B608
        f"WHERE id = {placeholder}",
        (now, device_id),
    )
    from app.repositories import assets as assets_repo

    await assets_repo.record_tray_device_sync(device_id, now)
    from app.repositories import asset_power as asset_power_repo

    await asset_power_repo.record_tray_check_in(device_id, now)


async def record_overseer_report(device_id: int, *, overseer_version: str | None) -> None:
    """Record that the device's overseer reported, and which version it runs."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # A static statement: the MySQL adapter turns the ``?`` placeholders into ``%s``.
    await db.execute(
        "UPDATE tray_devices SET overseer_last_seen_utc = ?, "
        "overseer_version = COALESCE(?, overseer_version) WHERE id = ?",
        (now, overseer_version, device_id),
    )


async def link_device_to_asset(device_id: int, asset_id: int | None) -> None:
    placeholder = "?" if db.is_sqlite() else "%s"
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"UPDATE tray_devices SET asset_id = {placeholder} WHERE id = {placeholder}",  # nosec B608
        (asset_id, device_id),
    )


async def get_device_rmm_asset(device_id: int, company_id: int) -> int | None:
    row = await db.fetch_one(
        "SELECT a.id FROM rmm_agents g JOIN assets a ON a.id = g.asset_id "
        "WHERE g.tray_device_id = %s AND g.company_id = %s AND a.company_id = %s "
        "AND g.status = 'active' AND a.archived_at IS NULL ORDER BY g.id DESC LIMIT 1",
        (device_id, company_id, company_id),
    )
    return int(row["id"]) if row else None


async def link_device_rmm_assets(device_id: int, company_id: int, asset_id: int) -> None:
    """Use the tray device's canonical asset for its same-company RMM agents."""
    await db.execute(
        "UPDATE rmm_agents SET asset_id = %s WHERE tray_device_id = %s "
        "AND company_id = %s AND status = 'active' "
        "AND (asset_id IS NULL OR asset_id <> %s)",
        (asset_id, device_id, company_id, asset_id),
    )


async def revoke_device(device_id: int) -> None:
    placeholder = "?" if db.is_sqlite() else "%s"
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"UPDATE tray_devices SET status = 'revoked' WHERE id = {placeholder}",  # nosec B608
        (device_id,),
    )


async def revoke_device_rmm_agents(device_id: int) -> int:
    """Revoke the active RMM agents enrolled with a tray device."""
    rows = await db.fetch_all(
        "SELECT id FROM rmm_agents WHERE tray_device_id = ? AND status = 'active'",
        (device_id,),
    )
    if not rows:
        return 0
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # A static statement: the MySQL adapter turns the ``?`` placeholders into ``%s``.
    await db.execute(
        "UPDATE rmm_agents SET status = 'revoked', updated_at = ? "
        "WHERE tray_device_id = ? AND status = 'active'",
        (now, device_id),
    )
    return len(rows)


async def reactivate_device(device_id: int) -> None:
    placeholder = "?" if db.is_sqlite() else "%s"
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"UPDATE tray_devices SET status = 'active' "  # nosec B608
        f"WHERE id = {placeholder} AND status = 'revoked'",
        (device_id,),
    )


async def delete_device(device_id: int) -> None:
    placeholder = "?" if db.is_sqlite() else "%s"
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"DELETE FROM tray_devices WHERE id = {placeholder}",  # nosec B608
        (device_id,),
    )


async def delete_revoked_devices() -> int:
    rows = await db.fetch_all("SELECT id FROM tray_devices WHERE status = 'revoked'")
    if not rows:
        return 0
    await db.execute("DELETE FROM tray_devices WHERE status = 'revoked'")
    return len(rows)


# ---------------------------------------------------------------------------
# Menu configs
# ---------------------------------------------------------------------------


async def create_menu_config(
    *,
    name: str,
    scope: str,
    scope_ref_id: int | None,
    payload_json: str,
    display_text: str | None,
    env_allowlist: str | None,
    branding_icon_url: str | None,
    enabled: bool,
    created_by_user_id: int | None,
) -> dict[str, Any]:
    placeholder = "?" if db.is_sqlite() else "%s"
    columns = (
        "name, scope, scope_ref_id, payload_json, display_text, env_allowlist, "
        "branding_icon_url, enabled, created_by_user_id, updated_by_user_id"
    )
    values = ", ".join([placeholder] * 10)
    # The column list is hardcoded and the VALUES placeholders come only from the fixed value count.
    await db.execute(
        f"INSERT INTO tray_menu_configs ({columns}) VALUES ({values})",  # nosec B608
        (
            name,
            scope,
            scope_ref_id,
            payload_json,
            display_text,
            env_allowlist,
            branding_icon_url,
            1 if enabled else 0,
            created_by_user_id,
            created_by_user_id,
        ),
    )
    rows = await db.fetch_all(
        "SELECT * FROM tray_menu_configs ORDER BY id DESC LIMIT 1"
    )
    return dict(rows[0]) if rows else {}


async def list_menu_configs() -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT * FROM tray_menu_configs ORDER BY scope, name"
    )
    return [dict(r) for r in rows]


async def get_menu_config(config_id: int) -> dict[str, Any] | None:
    placeholder = "?" if db.is_sqlite() else "%s"
    row = await db.fetch_one(
        f"SELECT * FROM tray_menu_configs WHERE id = {placeholder}",  # nosec B608
        (config_id,),
    )
    return dict(row) if row else None


async def update_menu_config(
    config_id: int,
    *,
    name: str | None = None,
    payload_json: str | None = None,
    display_text: str | None = None,
    env_allowlist: str | None = None,
    branding_icon_url: str | None = None,
    enabled: bool | None = None,
    updated_by_user_id: int | None = None,
    scope: str | None = None,
    scope_ref_id: int | None = None,
    clear_legacy_rules: bool = False,
) -> None:
    """Update the given fields; ``scope`` also sets ``scope_ref_id``.

    ``clear_legacy_rules`` drops the menu-level ``target_rules`` left from
    before device rules moved onto menu items.
    """
    placeholder = "?" if db.is_sqlite() else "%s"
    sets: list[str] = []
    params: list[Any] = []
    if scope is not None:
        sets.append(f"scope = {placeholder}")
        params.append(scope)
        sets.append(f"scope_ref_id = {placeholder}")
        params.append(scope_ref_id)
    if clear_legacy_rules:
        sets.append("target_rules = NULL")
    if name is not None:
        sets.append(f"name = {placeholder}")
        params.append(name)
    if payload_json is not None:
        sets.append(f"payload_json = {placeholder}")
        params.append(payload_json)
        sets.append("version = version + 1")
    if display_text is not None:
        sets.append(f"display_text = {placeholder}")
        params.append(display_text)
    if env_allowlist is not None:
        sets.append(f"env_allowlist = {placeholder}")
        params.append(env_allowlist)
    if branding_icon_url is not None:
        sets.append(f"branding_icon_url = {placeholder}")
        params.append(branding_icon_url)
    if enabled is not None:
        sets.append(f"enabled = {placeholder}")
        params.append(1 if enabled else 0)
    if updated_by_user_id is not None:
        sets.append(f"updated_by_user_id = {placeholder}")
        params.append(updated_by_user_id)
    if not sets:
        return
    sets.append(f"updated_at = {placeholder}")
    params.append(datetime.now(timezone.utc).replace(tzinfo=None))
    params.append(config_id)
    # Updated columns are selected only from the fixed function arguments above; values remain bound.
    await db.execute(
        f"UPDATE tray_menu_configs SET {', '.join(sets)} WHERE id = {placeholder}",  # nosec B608
        tuple(params),
    )


async def delete_menu_config(config_id: int) -> None:
    placeholder = "?" if db.is_sqlite() else "%s"
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"DELETE FROM tray_menu_configs WHERE id = {placeholder}",  # nosec B608
        (config_id,),
    )


# ---------------------------------------------------------------------------
# Command log
# ---------------------------------------------------------------------------


async def log_command(
    *,
    device_id: int,
    command: str,
    payload_json: str | None,
    initiated_by_user_id: int | None,
    status: str = "queued",
) -> int:
    placeholder = "?" if db.is_sqlite() else "%s"
    last_id = await db.execute_returning_lastrowid(
        f"INSERT INTO tray_command_log (device_id, command, payload_json, "  # nosec B608
        f"initiated_by_user_id, status) VALUES ({placeholder}, {placeholder}, "
        f"{placeholder}, {placeholder}, {placeholder})",
        (device_id, command, payload_json, initiated_by_user_id, status),
    )
    return int(last_id) if last_id else 0


async def get_queued_commands_for_device(device_id: int, *, limit: int = 50) -> list[dict[str, Any]]:
    """Return queued commands for a device in creation order.

    Commands may be queued when an admin action targets a device whose
    websocket is connected to a different app process or is offline.  The
    websocket handler drains this queue when the device reconnects so admin
    actions are not silently lost.
    """

    placeholder = "?" if db.is_sqlite() else "%s"
    limit_value = int(limit)
    rows = await db.fetch_all(
        f"SELECT * FROM tray_command_log "  # nosec B608
        f"WHERE device_id = {placeholder} AND status = 'queued' "
        f"ORDER BY created_at ASC, id ASC LIMIT {placeholder}",
        (device_id, limit_value),
    )
    return [dict(row) for row in rows]


async def get_recent_delivered_command(
    device_id: int, command: str, *, since: datetime
) -> dict[str, Any] | None:
    """Return the newest ``command`` delivered to a device at or after ``since``.

    ``since`` is a naive UTC datetime, matching how ``delivered_at`` is stored.
    """
    placeholder = "?" if db.is_sqlite() else "%s"
    row = await db.fetch_one(
        f"SELECT * FROM tray_command_log "  # nosec B608
        f"WHERE device_id = {placeholder} AND command = {placeholder} "
        f"AND status = 'delivered' AND delivered_at >= {placeholder} "
        f"ORDER BY id DESC LIMIT 1",
        (device_id, command, since),
    )
    return dict(row) if row else None


async def mark_command_delivered(command_id: int, *, error: str | None = None) -> None:
    placeholder = "?" if db.is_sqlite() else "%s"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    new_status = "error" if error else "delivered"
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"UPDATE tray_command_log SET status = {placeholder}, error = {placeholder}, "  # nosec B608
        f"delivered_at = {placeholder} WHERE id = {placeholder}",
        (new_status, error, now, command_id),
    )


async def mark_command_completed(command_id: int, *, error: str | None = None) -> None:
    """Mark a command as executed by the device (delivered + outcome known).

    Used by device-initiated callbacks (e.g. the AI troubleshooting agent)
    to record that the command ran. A non-empty ``error`` records the failure
    reason while keeping the row in a terminal ``error`` state.
    """
    placeholder = "?" if db.is_sqlite() else "%s"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    new_status = "error" if error else "completed"
    await db.execute(
        f"UPDATE tray_command_log SET status = {placeholder}, error = {placeholder}, "  # nosec B608
        f"delivered_at = {placeholder} WHERE id = {placeholder}",
        (new_status, error, now, command_id),
    )


async def get_command(command_id: int) -> dict[str, Any] | None:
    """Return a single command-log row by id (or ``None``).

    The row carries ``device_id``, ``command`` and ``payload_json`` so
    device-initiated callbacks can be correlated to the exact command the
    server issued to that device.
    """
    placeholder = "?" if db.is_sqlite() else "%s"
    row = await db.fetch_one(
        f"SELECT * FROM tray_command_log WHERE id = {placeholder}",  # nosec B608
        (command_id,),
    )
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Diagnostics (Phase 5)
# ---------------------------------------------------------------------------


async def save_diagnostic(
    *,
    device_id: int,
    filename: str,
    content_type: str,
    size_bytes: int,
    stored_path: str,
) -> int:
    placeholder = "?" if db.is_sqlite() else "%s"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    last_id = await db.execute_returning_lastrowid(
        f"INSERT INTO tray_diagnostics "  # nosec B608
        f"(device_id, filename, content_type, size_bytes, stored_path, uploaded_at) "
        f"VALUES ({placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder})",
        (device_id, filename, content_type, size_bytes, stored_path, now),
    )
    return int(last_id) if last_id else 0


async def list_diagnostics(
    device_id: int | None = None,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    p = "?" if db.is_sqlite() else "%s"
    if device_id is not None:
        rows = await db.fetch_all(
            f"SELECT d.*, dev.hostname, dev.device_uid FROM tray_diagnostics d "  # nosec B608
            f"JOIN tray_devices dev ON dev.id = d.device_id "
            f"WHERE d.device_id = {p} ORDER BY d.uploaded_at DESC LIMIT {p}",
            (device_id, limit),
        )
    else:
        rows = await db.fetch_all(
            f"SELECT d.*, dev.hostname, dev.device_uid FROM tray_diagnostics d "  # nosec B608
            f"JOIN tray_devices dev ON dev.id = d.device_id "
            f"ORDER BY d.uploaded_at DESC LIMIT {p}",
            (limit,),
        )
    return [dict(r) for r in rows] if rows else []


async def get_diagnostic(diagnostic_id: int) -> dict[str, Any] | None:
    p = "?" if db.is_sqlite() else "%s"
    row = await db.fetch_one(
        f"SELECT d.*, dev.hostname, dev.device_uid FROM tray_diagnostics d "  # nosec B608
        f"JOIN tray_devices dev ON dev.id = d.device_id "
        f"WHERE d.id = {p}",
        (diagnostic_id,),
    )
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Versions (Phase 5 auto-update)
# ---------------------------------------------------------------------------


# "All platforms" versions carry one installer URL (an MSI or pkg); a Linux
# tray can only install the Linux package, so it is offered Linux versions only.
_OWN_PLATFORM_ONLY = ("linux",)


async def get_latest_tray_version(platform: str = "all") -> dict[str, Any] | None:
    p = "?" if db.is_sqlite() else "%s"
    any_platform = "" if platform in _OWN_PLATFORM_ONLY else " OR platform = 'all'"
    row = await db.fetch_one(
        f"SELECT * FROM tray_versions WHERE enabled = 1 AND (platform = {p}{any_platform}) "  # nosec B608
        f"ORDER BY published_at DESC LIMIT 1",
        (platform,),
    )
    return dict(row) if row else None


async def get_stable_tray_version(platform: str = "all") -> dict[str, Any] | None:
    """Return the most recent fully-rolled-out (rollout_percent = 100) version.

    Used as the fallback when a device's rollout bucket exceeds the
    ``rollout_percent`` of the newest version record.
    """
    p = "?" if db.is_sqlite() else "%s"
    any_platform = "" if platform in _OWN_PLATFORM_ONLY else " OR platform = 'all'"
    row = await db.fetch_one(
        f"SELECT * FROM tray_versions "  # nosec B608
        f"WHERE enabled = 1 AND rollout_percent = 100 "
        f"AND (platform = {p}{any_platform}) "
        f"ORDER BY published_at DESC LIMIT 1",
        (platform,),
    )
    return dict(row) if row else None


async def count_devices_on_version(version: str, platform: str) -> int:
    """Count enrolled (active) devices currently reporting *version*.

    Used in the admin UI to show rollout progress.  When *platform* is
    ``'all'`` every active device is included; otherwise only devices
    whose ``os`` column matches *platform* are counted.
    """
    p = "?" if db.is_sqlite() else "%s"
    if platform == "all":
        row = await db.fetch_one(
            f"SELECT COUNT(*) AS n FROM tray_devices "  # nosec B608
            f"WHERE status = 'active' AND agent_version = {p}",
            (version,),
        )
    else:
        row = await db.fetch_one(
            f"SELECT COUNT(*) AS n FROM tray_devices "  # nosec B608
            f"WHERE status = 'active' AND agent_version = {p} AND os = {p}",
            (version, platform),
        )
    return int(row["n"]) if row else 0


async def count_active_devices(platform: str = "all") -> int:
    """Count all active enrolled devices, optionally filtered by platform."""
    p = "?" if db.is_sqlite() else "%s"
    if platform == "all":
        row = await db.fetch_one(
            "SELECT COUNT(*) AS n FROM tray_devices WHERE status = 'active'"
        )
    else:
        row = await db.fetch_one(
            f"SELECT COUNT(*) AS n FROM tray_devices WHERE status = 'active' AND os = {p}",  # nosec B608
            (platform,),
        )
    return int(row["n"]) if row else 0


async def publish_tray_version(
    *,
    version: str,
    platform: str,
    download_url: str,
    required: bool,
    release_notes: str | None,
    published_by_user_id: int | None,
    rollout_percent: int = 100,
    rollout_start_at: datetime | None = None,
    sha256: str | None = None,
) -> int:
    p = "?" if db.is_sqlite() else "%s"
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    rollout_start = rollout_start_at or (now if rollout_percent < 100 else None)
    last_id = await db.execute_returning_lastrowid(
        f"INSERT INTO tray_versions "  # nosec B608
        f"(version, platform, download_url, required, release_notes, published_by_user_id, "
        f"published_at, rollout_percent, rollout_start_at, sha256) "
        f"VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})",
        (version, platform, download_url, int(required), release_notes, published_by_user_id,
         now, rollout_percent, rollout_start, sha256),
    )
    return int(last_id) if last_id else 0


async def list_tray_versions(limit: int = 20) -> list[dict[str, Any]]:
    p = "?" if db.is_sqlite() else "%s"
    rows = await db.fetch_all(
        f"SELECT * FROM tray_versions ORDER BY published_at DESC LIMIT {p}",  # nosec B608
        (limit,),
    )
    return [dict(r) for r in rows] if rows else []


async def update_tray_version_rollout(
    version_id: int,
    *,
    rollout_percent: int,
) -> None:
    """Update the rollout percentage for an existing version record.

    Used by the admin UI to gradually widen a staged rollout
    (e.g. 10 % → 25 % → 50 % → 100 %).
    """
    p = "?" if db.is_sqlite() else "%s"
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"UPDATE tray_versions SET rollout_percent = {p} WHERE id = {p}",  # nosec B608
        (rollout_percent, version_id),
    )


# ---------------------------------------------------------------------------
# Chat popup tokens — single-use short-lived tokens for tray chat popup auth
# ---------------------------------------------------------------------------


async def create_chat_token(
    *,
    device_id: int,
    token_hash: str,
    room_id: int | None,
    expires_at: datetime,
) -> dict[str, Any]:
    p = "?" if db.is_sqlite() else "%s"
    # Backend placeholder token is selected from the active DB adapter; values remain bound.
    await db.execute(
        f"INSERT INTO tray_chat_tokens (device_id, token_hash, room_id, expires_at) "  # nosec B608
        f"VALUES ({p}, {p}, {p}, {p})",
        (device_id, token_hash, room_id, expires_at),
    )
    row = await db.fetch_one(
        f"SELECT * FROM tray_chat_tokens WHERE token_hash = {p}",  # nosec B608
        (token_hash,),
    )
    return dict(row) if row else {}


async def get_chat_token_by_hash(token_hash: str) -> dict[str, Any] | None:
    p = "?" if db.is_sqlite() else "%s"
    row = await db.fetch_one(
        f"SELECT * FROM tray_chat_tokens WHERE token_hash = {p}",  # nosec B608
        (token_hash,),
    )
    return dict(row) if row else None


async def mark_chat_token_used(token_id: int) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    query = (
        "UPDATE tray_chat_tokens SET used_at = ? WHERE id = ?"
        if db.is_sqlite()
        else "UPDATE tray_chat_tokens SET used_at = %s WHERE id = %s"
    )
    await db.execute(
        query,
        (now, token_id),
    )

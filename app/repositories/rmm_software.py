"""RMM software catalog and deployments (:mod:`app.services.rmm_software`)."""

from __future__ import annotations

from typing import Any, Iterable

from app.core.database import db

_PACKAGE_SELECT = (
    "SELECT p.id, p.company_id, p.name, p.description, p.winget_id, p.apt_package, p.dnf_package, "
    "p.brew_package, p.brew_cask, p.created_by_user_id, p.created_at, p.updated_at "
    "FROM rmm_software_packages p"
)
PACKAGE_COLUMNS = ("company_id", "name", "description", "winget_id", "apt_package", "dnf_package", "brew_package",
                   "brew_cask")


def _package(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    record = dict(row)
    for key in ("id", "company_id", "created_by_user_id"):
        if record.get(key) is not None:
            record[key] = int(record[key])
    record["brew_cask"] = bool(record.get("brew_cask"))
    return record


async def list_packages(company_id: int) -> list[dict[str, Any]]:
    """The company's own entries and those shared by every company."""

    rows = await db.fetch_all(
        _PACKAGE_SELECT + " WHERE p.company_id IS NULL OR p.company_id = %s ORDER BY p.name, p.id",
        (company_id,),
    )
    return [record for record in (_package(row) for row in rows or []) if record]


async def get_package(package_id: int) -> dict[str, Any] | None:
    return _package(await db.fetch_one(_PACKAGE_SELECT + " WHERE p.id = %s", (package_id,)))


async def create_package(values: dict[str, Any], *, user_id: int | None) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO rmm_software_packages (company_id, name, description, winget_id, apt_package, dnf_package, "
        "brew_package, brew_cask, created_by_user_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (*(values.get(column) for column in PACKAGE_COLUMNS), user_id),
    )


async def update_package(package_id: int, values: dict[str, Any]) -> None:
    await db.execute(
        "UPDATE rmm_software_packages SET company_id = %s, name = %s, description = %s, winget_id = %s, "
        "apt_package = %s, dnf_package = %s, brew_package = %s, brew_cask = %s WHERE id = %s",
        (*(values.get(column) for column in PACKAGE_COLUMNS), package_id),
    )


async def delete_package(package_id: int) -> None:
    await db.execute("DELETE FROM rmm_software_packages WHERE id = %s", (package_id,))


async def create_deployment(*, package: dict[str, Any], company_id: int, action: str,
                            user_id: int | None) -> int:
    return await db.execute_returning_lastrowid(
        "INSERT INTO rmm_software_deployments (package_id, package_name, company_id, action, requested_by_user_id) "
        "VALUES (%s, %s, %s, %s, %s)",
        (package["id"], package["name"], company_id, action, user_id),
    )


async def move_target_run(old_run_id: int, new_run_id: int) -> None:
    """Point a deployment target at the run that retried its failed run."""

    await db.execute(
        "UPDATE rmm_software_deployment_targets SET run_id = %s WHERE run_id = %s", (new_run_id, old_run_id)
    )


async def add_target(deployment_id: int, *, agent_id: int | None, asset_id: int | None, device_name: str,
                     manager: str | None, run_id: int | None, skipped_reason: str | None) -> None:
    await db.execute(
        "INSERT INTO rmm_software_deployment_targets (deployment_id, agent_id, asset_id, device_name, manager, "
        "run_id, skipped_reason) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (deployment_id, agent_id, asset_id, device_name[:255], manager, run_id,
         skipped_reason[:255] if skipped_reason else None),
    )


async def list_deployments(company_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        "SELECT d.id, d.package_id, d.package_name, d.company_id, d.action, d.requested_by_user_id, d.created_at, "
        "u.email AS requested_by_email FROM rmm_software_deployments d "
        "LEFT JOIN users u ON u.id = d.requested_by_user_id "
        "WHERE d.company_id = %s ORDER BY d.created_at DESC, d.id DESC LIMIT %s",
        (company_id, max(1, min(int(limit), 200))),
    )
    return [dict(row) for row in rows or []]


async def list_targets(deployment_ids: Iterable[int]) -> dict[int, list[dict[str, Any]]]:
    ids = sorted({int(value) for value in deployment_ids})
    found: dict[int, list[dict[str, Any]]] = {value: [] for value in ids}
    if not ids:
        return found
    placeholders = ", ".join(["%s"] * len(ids))
    rows = await db.fetch_all(
        "SELECT t.id, t.deployment_id, t.agent_id, t.asset_id, t.device_name, t.manager, t.run_id, "
        "t.skipped_reason, r.status AS run_status, r.exit_code, r.completed_at "
        "FROM rmm_software_deployment_targets t LEFT JOIN rmm_script_runs r ON r.id = t.run_id "
        "WHERE t.deployment_id IN (" + placeholders + ") ORDER BY t.device_name, t.id",  # nosec B608 - placeholders only
        tuple(ids),
    )
    for row in rows or []:
        found.setdefault(int(row["deployment_id"]), []).append(dict(row))
    return found

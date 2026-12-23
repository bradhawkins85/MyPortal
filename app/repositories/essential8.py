from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Optional

from app.core.database import db
from app.schemas.essential8 import ApprovalStatus, ComplianceStatus, MaturityLevel


def _format_datetime(value: Any) -> Optional[str]:
    """Convert datetime values to ISO formatted strings."""

    if value is None:
        return None

    if isinstance(value, datetime):
        # Ensure timezone aware values are normalised to UTC
        if value.tzinfo is None:
            return value.isoformat()
        return value.astimezone(timezone.utc).isoformat()

    return value  # type: ignore[return-value]


def _normalise_optional_date(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _normalise_optional_datetime(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.isoformat()
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _normalise_requirement_compliance_record(item: dict[str, Any]) -> dict[str, Any]:
    item["created_at"] = _format_datetime(item.get("created_at"))
    item["updated_at"] = _format_datetime(item.get("updated_at"))
    item["approved_at"] = _format_datetime(item.get("approved_at"))
    item["last_reminder_sent_at"] = _format_datetime(item.get("last_reminder_sent_at"))
    item["last_overdue_alert_at"] = _format_datetime(item.get("last_overdue_alert_at"))
    item["last_reviewed_date"] = _normalise_optional_date(item.get("last_reviewed_date"))
    item["target_compliance_date"] = _normalise_optional_date(item.get("target_compliance_date"))
    item["overdue_alert_enabled"] = bool(item.get("overdue_alert_enabled", True))
    return item


def _build_compliance_record(row: Any) -> dict[str, Any]:
    """Normalise a compliance record row returned from the database."""

    item = dict(row)

    item["control"] = {
        "id": row["control_id"],
        "name": row["control_name"],
        "description": row["control_description"] or "",
        "control_order": row["control_order"],
    }

    for key in ["control_name", "control_description"]:
        item.pop(key, None)

    for key in ("created_at", "updated_at"):
        item[key] = _format_datetime(item.get(key))

    return item


async def list_essential8_controls() -> list[dict[str, Any]]:
    """List all Essential 8 controls"""
    query = """
        SELECT id, name, description, control_order, created_at, updated_at
        FROM essential8_controls
        ORDER BY control_order
    """
    return await db.fetch_all(query)


async def get_essential8_control(control_id: int) -> Optional[dict[str, Any]]:
    """Get a specific Essential 8 control"""
    query = """
        SELECT id, name, description, control_order, created_at, updated_at
        FROM essential8_controls
        WHERE id = %(control_id)s
    """
    return await db.fetch_one(query, {"control_id": control_id})


async def list_company_compliance(
    company_id: int,
    status: Optional[ComplianceStatus] = None,
) -> list[dict[str, Any]]:
    """List compliance records for a company"""
    params: dict[str, Any] = {"company_id": company_id}

    where_clauses = ["cec.company_id = %(company_id)s"]
    if status:
        where_clauses.append("cec.status = %(status)s")
        params["status"] = status.value
    
    where_clause = " AND ".join(where_clauses)
    
    query = f"""
        SELECT 
            cec.id, cec.company_id, cec.control_id, cec.status, 
            cec.maturity_level, cec.evidence, cec.notes,
            cec.last_reviewed_date, cec.target_compliance_date,
            cec.created_at, cec.updated_at,
            ec.id as control_id, ec.name as control_name, 
            ec.description as control_description, ec.control_order
        FROM company_essential8_compliance cec
        INNER JOIN essential8_controls ec ON cec.control_id = ec.id
        WHERE {where_clause}
        ORDER BY ec.control_order
    """  # nosec B608
    rows = await db.fetch_all(query, params)
    
    # Transform the flat rows into nested structure
    return [_build_compliance_record(row) for row in rows]


async def company_has_recorded_progress(company_id: int) -> bool:
    """Return True when a company has Essential 8 work worth keeping.

    Untouched ``not_started`` rows created when a company first opened the
    Essential 8 page do not count as records.
    """
    row = await db.fetch_one(
        """
        SELECT
            (SELECT COUNT(*) FROM company_essential8_compliance
              WHERE company_id = %(company_id)s
                AND (status <> 'not_started' OR COALESCE(evidence, '') <> '' OR COALESCE(notes, '') <> ''))
          + (SELECT COUNT(*) FROM company_essential8_requirement_compliance
              WHERE company_id = %(company_id)s
                AND (status <> 'not_started' OR COALESCE(evidence, '') <> '' OR COALESCE(notes, '') <> ''))
          + (SELECT COUNT(*) FROM company_essential8_requirement_evidence
              WHERE company_id = %(company_id)s) AS total
        """,
        {"company_id": company_id},
    )
    return bool(row and int(row.get("total") or 0) > 0)


async def get_company_compliance(
    company_id: int,
    control_id: int,
) -> Optional[dict[str, Any]]:
    """Get a specific compliance record for a company and control"""
    query = """
        SELECT
            cec.id, cec.company_id, cec.control_id, cec.status,
            cec.maturity_level, cec.evidence, cec.notes,
            cec.last_reviewed_date, cec.target_compliance_date,
            cec.created_at, cec.updated_at,
            ec.id as control_id, ec.name as control_name,
            ec.description as control_description, ec.control_order
        FROM company_essential8_compliance cec
        INNER JOIN essential8_controls ec ON cec.control_id = ec.id
        WHERE cec.company_id = %(company_id)s AND cec.control_id = %(control_id)s
    """
    row = await db.fetch_one(query, {"company_id": company_id, "control_id": control_id})
    
    if not row:
        return None
    
    return _build_compliance_record(row)


async def create_company_compliance(
    company_id: int,
    control_id: int,
    status: ComplianceStatus = ComplianceStatus.NOT_STARTED,
    maturity_level: MaturityLevel = MaturityLevel.ML0,
    evidence: Optional[str] = None,
    notes: Optional[str] = None,
    last_reviewed_date: Optional[str] = None,
    target_compliance_date: Optional[str] = None,
) -> dict[str, Any]:
    """Create a compliance record for a company"""
    query = """
        INSERT INTO company_essential8_compliance
        (company_id, control_id, status, maturity_level, evidence, notes,
         last_reviewed_date, target_compliance_date)
        VALUES (%(company_id)s, %(control_id)s, %(status)s, %(maturity_level)s, %(evidence)s,
                %(notes)s, %(last_reviewed_date)s, %(target_compliance_date)s)
    """
    params = {
        "company_id": company_id,
        "control_id": control_id,
        "status": status.value if isinstance(status, ComplianceStatus) else status,
        "maturity_level": maturity_level.value if isinstance(maturity_level, MaturityLevel) else maturity_level,
        "evidence": evidence,
        "notes": notes,
        "last_reviewed_date": last_reviewed_date,
        "target_compliance_date": target_compliance_date,
    }
    
    record_id = await db.execute_returning_lastrowid(query, params)
    
    # Return the created record
    result = await get_company_compliance(company_id, control_id)
    if result:
        return result
    
    return {"id": record_id, **params}


async def update_company_compliance(
    company_id: int,
    control_id: int,
    user_id: Optional[int] = None,
    **updates: Any,
) -> Optional[dict[str, Any]]:
    """Update a compliance record for a company"""
    # First get the current record for audit trail
    current = await get_company_compliance(company_id, control_id)
    if not current:
        return None
    
    # Build the update query
    set_clauses = []
    params: dict[str, Any] = {"company_id": company_id, "control_id": control_id}
    
    for key, value in updates.items():
        if value is not None:
            set_clauses.append(f"{key} = %({key})s")
            # Handle enum values
            if isinstance(value, (ComplianceStatus, MaturityLevel)):
                params[key] = value.value
            else:
                params[key] = value
    
    if not set_clauses:
        return current
    
    set_clause = ", ".join(set_clauses)
    query = f"""
        UPDATE company_essential8_compliance
        SET {set_clause}
        WHERE company_id = %(company_id)s AND control_id = %(control_id)s
    """  # nosec B608
    
    await db.execute(query, params)
    
    # Create audit trail
    await create_compliance_audit(
        compliance_id=current["id"],
        company_id=company_id,
        control_id=control_id,
        user_id=user_id,
        action="update",
        old_status=current.get("status"),
        new_status=updates.get("status"),
        old_maturity_level=current.get("maturity_level"),
        new_maturity_level=updates.get("maturity_level"),
        notes=updates.get("notes"),
    )
    
    # Return the updated record
    return await get_company_compliance(company_id, control_id)


async def initialize_company_compliance(company_id: int) -> int:
    """Initialize compliance records for all Essential 8 controls for a company"""
    controls = await list_essential8_controls()
    created_count = 0
    
    for control in controls:
        # Check if record already exists
        existing = await get_company_compliance(company_id, control["id"])
        if not existing:
            await create_company_compliance(
                company_id=company_id,
                control_id=control["id"],
            )
            created_count += 1
    
    return created_count


async def get_company_compliance_summary(company_id: int) -> dict[str, Any]:
    """Get a summary of compliance status for a company"""
    query = """
        SELECT
            COUNT(*) as total_controls,
            SUM(CASE WHEN status = 'not_started' THEN 1 ELSE 0 END) as not_started,
            SUM(CASE WHEN status = 'in_progress' THEN 1 ELSE 0 END) as in_progress,
            SUM(CASE WHEN status = 'compliant' THEN 1 ELSE 0 END) as compliant,
            SUM(CASE WHEN status = 'non_compliant' THEN 1 ELSE 0 END) as non_compliant,
            AVG(
                CASE maturity_level
                    WHEN 'ml0' THEN 0
                    WHEN 'ml1' THEN 1
                    WHEN 'ml2' THEN 2
                    WHEN 'ml3' THEN 3
                    ELSE 0
                END
            ) as avg_maturity
        FROM company_essential8_compliance
        WHERE company_id = %(company_id)s
    """
    row = await db.fetch_one(query, {"company_id": company_id})
    
    if not row or row["total_controls"] == 0:
        return {
            "company_id": company_id,
            "total_controls": 8,
            "not_started": 0,
            "in_progress": 0,
            "compliant": 0,
            "non_compliant": 0,
            "compliance_percentage": 0.0,
            "average_maturity_level": 0.0,
        }
    
    total = row["total_controls"] or 0
    compliant = row["compliant"] or 0
    compliance_percentage = (compliant / total * 100) if total > 0 else 0.0
    
    return {
        "company_id": company_id,
        "total_controls": total,
        "not_started": row["not_started"] or 0,
        "in_progress": row["in_progress"] or 0,
        "compliant": compliant,
        "non_compliant": row["non_compliant"] or 0,
        "compliance_percentage": round(compliance_percentage, 2),
        "average_maturity_level": round(row["avg_maturity"] or 0, 2),
    }


async def create_compliance_audit(
    compliance_id: int,
    company_id: int,
    control_id: int,
    user_id: Optional[int],
    action: str,
    old_status: Optional[str] = None,
    new_status: Optional[ComplianceStatus] = None,
    old_maturity_level: Optional[str] = None,
    new_maturity_level: Optional[MaturityLevel] = None,
    notes: Optional[str] = None,
) -> int:
    """Create an audit trail entry for compliance changes"""
    query = """
        INSERT INTO company_essential8_audit
        (compliance_id, company_id, control_id, user_id, action,
         old_status, new_status, old_maturity_level, new_maturity_level, notes)
        VALUES (%(compliance_id)s, %(company_id)s, %(control_id)s, %(user_id)s, %(action)s,
                %(old_status)s, %(new_status)s, %(old_maturity_level)s, %(new_maturity_level)s, %(notes)s)
    """
    params = {
        "compliance_id": compliance_id,
        "company_id": company_id,
        "control_id": control_id,
        "user_id": user_id,
        "action": action,
        "old_status": old_status,
        "new_status": new_status.value if isinstance(new_status, ComplianceStatus) else new_status,
        "old_maturity_level": old_maturity_level,
        "new_maturity_level": new_maturity_level.value if isinstance(new_maturity_level, MaturityLevel) else new_maturity_level,
        "notes": notes,
    }
    
    return await db.execute_returning_lastrowid(query, params)


async def list_compliance_audit(
    company_id: int,
    control_id: Optional[int] = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List audit trail for compliance changes"""
    params: dict[str, Any] = {"company_id": company_id, "limit": limit}

    where_clauses = ["company_id = %(company_id)s"]
    if control_id:
        where_clauses.append("control_id = %(control_id)s")
        params["control_id"] = control_id
    
    where_clause = " AND ".join(where_clauses)
    
    query = f"""
        SELECT 
            id, compliance_id, company_id, control_id, user_id, action,
            old_status, new_status, old_maturity_level, new_maturity_level,
            notes, created_at
        FROM company_essential8_audit
        WHERE {where_clause}
        ORDER BY created_at DESC
        LIMIT %(limit)s
    """  # nosec B608
    
    rows = await db.fetch_all(query, params)

    result = []
    for row in rows:
        item = dict(row)
        item["created_at"] = _format_datetime(item.get("created_at"))
        result.append(item)

    return result


# =============================================================================
# Essential 8 Requirements Repository Functions
# =============================================================================


async def list_essential8_requirements(
    control_id: Optional[int] = None,
    maturity_level: Optional[str] = None,
) -> list[dict[str, Any]]:
    """List Essential 8 requirements, optionally filtered by control and maturity level"""
    params: dict[str, Any] = {}
    where_clauses = []
    
    if control_id:
        where_clauses.append("control_id = %(control_id)s")
        params["control_id"] = control_id
    
    if maturity_level:
        where_clauses.append("maturity_level = %(maturity_level)s")
        params["maturity_level"] = maturity_level
    
    where_clause = " AND ".join(where_clauses) if where_clauses else "1=1"
    
    query = f"""
        SELECT id, control_id, maturity_level, requirement_order, description,
               created_at, updated_at
        FROM essential8_requirements
        WHERE {where_clause}
        ORDER BY control_id, maturity_level, requirement_order
    """  # nosec B608
    
    rows = await db.fetch_all(query, params)
    
    result = []
    for row in rows:
        item = dict(row)
        item["created_at"] = _format_datetime(item.get("created_at"))
        item["updated_at"] = _format_datetime(item.get("updated_at"))
        result.append(item)
    
    return result


async def get_essential8_requirement(requirement_id: int) -> Optional[dict[str, Any]]:
    """Get a specific Essential 8 requirement"""
    query = """
        SELECT id, control_id, maturity_level, requirement_order, description,
               created_at, updated_at
        FROM essential8_requirements
        WHERE id = %(requirement_id)s
    """
    row = await db.fetch_one(query, {"requirement_id": requirement_id})
    
    if not row:
        return None
    
    item = dict(row)
    item["created_at"] = _format_datetime(item.get("created_at"))
    item["updated_at"] = _format_datetime(item.get("updated_at"))
    
    return item


async def list_requirement_marketing_page_links() -> list[dict[str, Any]]:
    """List Essential 8 requirement help-page mappings."""
    rows = await db.fetch_all(
        """
        SELECT
            link.requirement_id,
            link.marketing_page_id,
            link.recommendation_name,
            link.external_url,
            page.slug AS marketing_page_slug,
            page.title AS marketing_page_title,
            page.is_published AS marketing_page_is_published
        FROM essential8_requirement_marketing_pages AS link
        LEFT JOIN marketing_pages AS page ON page.id = link.marketing_page_id
        ORDER BY link.requirement_id
        """
    )
    return [
        {
            "requirement_id": int(row["requirement_id"]),
            "marketing_page_id": int(row["marketing_page_id"]) if row.get("marketing_page_id") else None,
            "recommendation_name": str(row.get("recommendation_name") or "").strip(),
            "external_url": str(row.get("external_url") or "").strip(),
            "marketing_page_slug": str(row.get("marketing_page_slug") or "").strip(),
            "marketing_page_title": str(row.get("marketing_page_title") or "").strip(),
            "marketing_page_is_published": bool(int(row.get("marketing_page_is_published") or 0)),
        }
        for row in rows
    ]


async def replace_requirement_marketing_page_links(
    requirement_to_page: dict[int, int | None],
) -> None:
    """Replace Essential 8 requirement help-page mappings for the provided requirements."""
    for requirement_id, marketing_page_id in requirement_to_page.items():
        requirement_id = int(requirement_id)
        await db.execute(
            "DELETE FROM essential8_requirement_marketing_pages WHERE requirement_id = %(requirement_id)s",
            {"requirement_id": requirement_id},
        )
        if marketing_page_id:
            await db.execute(
                """
                INSERT INTO essential8_requirement_marketing_pages
                (requirement_id, marketing_page_id)
                VALUES (%(requirement_id)s, %(marketing_page_id)s)
                """,
                {
                    "requirement_id": requirement_id,
                    "marketing_page_id": int(marketing_page_id),
                },
            )


async def replace_requirement_recommendations(
    recommendations: dict[int, dict[str, Any]],
) -> None:
    """Replace the global recommendation configured for each requirement."""
    for requirement_id, recommendation in recommendations.items():
        params = {
            "requirement_id": int(requirement_id),
            "marketing_page_id": recommendation.get("marketing_page_id"),
            "recommendation_name": str(recommendation.get("recommendation_name") or "").strip() or None,
            "external_url": str(recommendation.get("external_url") or "").strip() or None,
        }
        await db.execute(
            "DELETE FROM essential8_requirement_marketing_pages WHERE requirement_id = %(requirement_id)s",
            {"requirement_id": params["requirement_id"]},
        )
        if params["marketing_page_id"] or params["recommendation_name"] or params["external_url"]:
            await db.execute(
                """
                INSERT INTO essential8_requirement_marketing_pages
                    (requirement_id, marketing_page_id, recommendation_name, external_url)
                VALUES
                    (%(requirement_id)s, %(marketing_page_id)s, %(recommendation_name)s, %(external_url)s)
                """,
                params,
            )


async def get_control_with_requirements(
    control_id: int,
    company_id: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Get a control with all its requirements grouped by maturity level"""
    # Get the control
    control = await get_essential8_control(control_id)
    if not control:
        return None
    
    # Get all requirements for this control
    all_requirements = await list_essential8_requirements(control_id=control_id)
    
    # Group requirements by maturity level
    requirements_ml1 = [r for r in all_requirements if r["maturity_level"] == "ml1"]
    requirements_ml2 = [r for r in all_requirements if r["maturity_level"] == "ml2"]
    requirements_ml3 = [r for r in all_requirements if r["maturity_level"] == "ml3"]
    
    result = {
        "control": control,
        "requirements_ml1": requirements_ml1,
        "requirements_ml2": requirements_ml2,
        "requirements_ml3": requirements_ml3,
    }
    
    # If company_id is provided, get company compliance and requirement compliance
    if company_id:
        company_compliance = await get_company_compliance(company_id, control_id)
        result["company_compliance"] = company_compliance
        
        # Get requirement compliance
        requirement_compliance = await list_company_requirement_compliance(
            company_id=company_id,
            control_id=control_id,
        )
        result["requirement_compliance"] = requirement_compliance
    else:
        result["company_compliance"] = None
        result["requirement_compliance"] = []
    
    return result


async def initialize_company_requirement_compliance(
    company_id: int,
    control_id: Optional[int] = None,
) -> int:
    """Initialize requirement compliance records for a company
    
    If control_id is provided, only initialize for that control.
    Otherwise, initialize for all controls.
    """
    # Get all requirements, optionally filtered by control
    requirements = await list_essential8_requirements(control_id=control_id)
    created_count = 0
    
    for requirement in requirements:
        # Check if record already exists
        existing = await get_company_requirement_compliance(
            company_id=company_id,
            requirement_id=requirement["id"],
        )
        if not existing:
            await create_company_requirement_compliance(
                company_id=company_id,
                requirement_id=requirement["id"],
            )
            created_count += 1
    
    return created_count


async def create_company_requirement_compliance(
    company_id: int,
    requirement_id: int,
    status: ComplianceStatus = ComplianceStatus.NOT_STARTED,
    evidence: Optional[str] = None,
    notes: Optional[str] = None,
    last_reviewed_date: Optional[str] = None,
    target_compliance_date: Optional[str] = None,
    owner_user_id: Optional[int] = None,
    approval_status: ApprovalStatus = ApprovalStatus.DRAFT,
    approval_notes: Optional[str] = None,
    approved_by: Optional[int] = None,
    approved_at: Optional[str] = None,
    reminder_days_before: Optional[int] = 14,
    overdue_alert_enabled: bool = True,
    last_reminder_sent_at: Optional[str] = None,
    last_overdue_alert_at: Optional[str] = None,
) -> dict[str, Any]:
    """Create a requirement compliance record for a company"""
    query = """
        INSERT INTO company_essential8_requirement_compliance
        (
            company_id, requirement_id, status, evidence, notes, last_reviewed_date,
            target_compliance_date, owner_user_id, approval_status, approval_notes,
            approved_by, approved_at, reminder_days_before, overdue_alert_enabled,
            last_reminder_sent_at, last_overdue_alert_at
        )
        VALUES (%(company_id)s, %(requirement_id)s, %(status)s, %(evidence)s, %(notes)s,
                %(last_reviewed_date)s, %(target_compliance_date)s, %(owner_user_id)s,
                %(approval_status)s, %(approval_notes)s, %(approved_by)s, %(approved_at)s,
                %(reminder_days_before)s, %(overdue_alert_enabled)s,
                %(last_reminder_sent_at)s, %(last_overdue_alert_at)s)
    """
    params = {
        "company_id": company_id,
        "requirement_id": requirement_id,
        "status": status.value if isinstance(status, ComplianceStatus) else status,
        "evidence": evidence,
        "notes": notes,
        "last_reviewed_date": _normalise_optional_date(last_reviewed_date),
        "target_compliance_date": _normalise_optional_date(target_compliance_date),
        "owner_user_id": owner_user_id,
        "approval_status": (
            approval_status.value if isinstance(approval_status, ApprovalStatus) else approval_status
        ),
        "approval_notes": approval_notes,
        "approved_by": approved_by,
        "approved_at": _normalise_optional_datetime(approved_at),
        "reminder_days_before": reminder_days_before,
        "overdue_alert_enabled": int(bool(overdue_alert_enabled)),
        "last_reminder_sent_at": _normalise_optional_datetime(last_reminder_sent_at),
        "last_overdue_alert_at": _normalise_optional_datetime(last_overdue_alert_at),
    }
    
    record_id = await db.execute_returning_lastrowid(query, params)
    
    # Return the created record
    result = await get_company_requirement_compliance(company_id, requirement_id)
    if result:
        return result
    
    return {"id": record_id, **params}


async def get_company_requirement_compliance(
    company_id: int,
    requirement_id: int,
) -> Optional[dict[str, Any]]:
    """Get a specific requirement compliance record"""
    query = """
        SELECT
            cerc.id, cerc.company_id, cerc.requirement_id, cerc.status,
            cerc.evidence, cerc.notes, cerc.last_reviewed_date, cerc.target_compliance_date,
            cerc.owner_user_id, cerc.approval_status, cerc.approval_notes,
            cerc.approved_by, cerc.approved_at, cerc.reminder_days_before,
            cerc.overdue_alert_enabled, cerc.last_reminder_sent_at, cerc.last_overdue_alert_at,
            cerc.created_at, cerc.updated_at,
            er.id as req_id, er.control_id, er.maturity_level,
            er.requirement_order, er.description
        FROM company_essential8_requirement_compliance cerc
        INNER JOIN essential8_requirements er ON cerc.requirement_id = er.id
        WHERE cerc.company_id = %(company_id)s AND cerc.requirement_id = %(requirement_id)s
    """
    row = await db.fetch_one(query, {
        "company_id": company_id,
        "requirement_id": requirement_id,
    })
    
    if not row:
        return None
    
    item = dict(row)
    
    # Build nested requirement object
    item["requirement"] = {
        "id": row["requirement_id"],
        "control_id": row["control_id"],
        "maturity_level": row["maturity_level"],
        "requirement_order": row["requirement_order"],
        "description": row["description"],
    }
    
    # Clean up duplicate fields
    for key in ["req_id", "control_id", "maturity_level", "requirement_order", "description"]:
        item.pop(key, None)
    return _normalise_requirement_compliance_record(item)


async def list_company_requirement_compliance(
    company_id: int,
    control_id: Optional[int] = None,
    maturity_level: Optional[str] = None,
    status: Optional[ComplianceStatus] = None,
) -> list[dict[str, Any]]:
    """List requirement compliance records for a company"""
    params: dict[str, Any] = {"company_id": company_id}
    where_clauses = ["cerc.company_id = %(company_id)s"]
    
    if control_id:
        where_clauses.append("er.control_id = %(control_id)s")
        params["control_id"] = control_id
    
    if maturity_level:
        where_clauses.append("er.maturity_level = %(maturity_level)s")
        params["maturity_level"] = maturity_level
    
    if status:
        where_clauses.append("cerc.status = %(status)s")
        params["status"] = status.value
    
    where_clause = " AND ".join(where_clauses)
    
    query = f"""
        SELECT
            cerc.id, cerc.company_id, cerc.requirement_id, cerc.status,
            cerc.evidence, cerc.notes, cerc.last_reviewed_date, cerc.target_compliance_date,
            cerc.owner_user_id, cerc.approval_status, cerc.approval_notes,
            cerc.approved_by, cerc.approved_at, cerc.reminder_days_before,
            cerc.overdue_alert_enabled, cerc.last_reminder_sent_at, cerc.last_overdue_alert_at,
            cerc.created_at, cerc.updated_at,
            er.id as req_id, er.control_id, er.maturity_level,
            er.requirement_order, er.description
        FROM company_essential8_requirement_compliance cerc
        INNER JOIN essential8_requirements er ON cerc.requirement_id = er.id
        WHERE {where_clause}
        ORDER BY er.control_id, er.maturity_level, er.requirement_order
    """  # nosec B608
    
    rows = await db.fetch_all(query, params)
    
    result = []
    for row in rows:
        item = dict(row)
        
        # Build nested requirement object
        item["requirement"] = {
            "id": row["requirement_id"],
            "control_id": row["control_id"],
            "maturity_level": row["maturity_level"],
            "requirement_order": row["requirement_order"],
            "description": row["description"],
        }
        
        # Clean up duplicate fields
        for key in ["req_id", "control_id", "maturity_level", "requirement_order", "description"]:
            item.pop(key, None)
        result.append(_normalise_requirement_compliance_record(item))
    
    return result


async def update_company_requirement_compliance(
    company_id: int,
    requirement_id: int,
    **updates: Any,
) -> Optional[dict[str, Any]]:
    """Update a requirement compliance record"""
    # Get current record
    current = await get_company_requirement_compliance(company_id, requirement_id)
    if not current:
        return None
    
    # Build update query
    set_clauses = []
    params: dict[str, Any] = {
        "company_id": company_id,
        "requirement_id": requirement_id,
    }
    
    for key, value in updates.items():
        if value is not None:
            set_clauses.append(f"{key} = %({key})s")
            # Handle enum values
            if isinstance(value, ComplianceStatus):
                params[key] = value.value
            elif isinstance(value, ApprovalStatus):
                params[key] = value.value
            elif key in {"last_reviewed_date", "target_compliance_date"}:
                params[key] = _normalise_optional_date(value)
            elif key in {"approved_at", "last_reminder_sent_at", "last_overdue_alert_at"}:
                params[key] = _normalise_optional_datetime(value)
            elif key == "overdue_alert_enabled":
                params[key] = int(bool(value))
            else:
                params[key] = value
    
    if not set_clauses:
        return current
    
    set_clause = ", ".join(set_clauses)
    query = f"""
        UPDATE company_essential8_requirement_compliance
        SET {set_clause}
        WHERE company_id = %(company_id)s AND requirement_id = %(requirement_id)s
    """  # nosec B608
    
    await db.execute(query, params)
    
    # Return updated record
    return await get_company_requirement_compliance(company_id, requirement_id)


async def append_requirement_audit(
    *,
    company_id: int,
    requirement_id: int,
    user_id: Optional[int],
    action: str,
    from_status: Optional[str] = None,
    to_status: Optional[str] = None,
    approval_status: Optional[str] = None,
    change_summary: Optional[str] = None,
) -> None:
    await db.execute(
        """
        INSERT INTO company_essential8_requirement_audit
        (
            company_id, requirement_id, user_id, action,
            from_status, to_status, approval_status, change_summary
        )
        VALUES
        (
            %(company_id)s, %(requirement_id)s, %(user_id)s, %(action)s,
            %(from_status)s, %(to_status)s, %(approval_status)s, %(change_summary)s
        )
        """,
        {
            "company_id": company_id,
            "requirement_id": requirement_id,
            "user_id": user_id,
            "action": action,
            "from_status": from_status,
            "to_status": to_status,
            "approval_status": approval_status,
            "change_summary": change_summary,
        },
    )


async def bulk_update_company_requirement_compliance(
    *,
    company_ids: list[int],
    requirement_ids: list[int],
    user_id: Optional[int] = None,
    **updates: Any,
) -> dict[str, Any]:
    if not company_ids:
        raise ValueError("Select at least one company for a bulk update.")
    if not requirement_ids:
        raise ValueError("Select at least one requirement for a bulk update.")
    if updates.get("reminder_days_before") is not None and int(updates["reminder_days_before"]) < 0:
        raise ValueError("Reminder lead time cannot be negative.")

    updated_count = 0
    audit_count = 0
    touched_controls: set[tuple[int, int]] = set()
    for company_id in company_ids:
        for requirement_id in requirement_ids:
            requirement = await get_essential8_requirement(requirement_id)
            if not requirement:
                continue
            existing = await get_company_requirement_compliance(company_id, requirement_id)
            if existing:
                previous_status = existing.get("status")
                updated = await update_company_requirement_compliance(
                    company_id=company_id,
                    requirement_id=requirement_id,
                    **updates,
                )
            else:
                updated = await create_company_requirement_compliance(
                    company_id=company_id,
                    requirement_id=requirement_id,
                    **updates,
                )
                previous_status = None
            if not updated:
                continue
            updated_count += 1
            touched_controls.add((company_id, int(requirement["control_id"])))
            summary_bits = []
            if updates.get("status") is not None:
                summary_bits.append(f"status → {updated.get('status')}")
            if updates.get("approval_status") is not None:
                summary_bits.append(f"approval → {updated.get('approval_status')}")
            if updates.get("owner_user_id") is not None:
                summary_bits.append(f"owner → {updated.get('owner_user_id')}")
            await append_requirement_audit(
                company_id=company_id,
                requirement_id=requirement_id,
                user_id=user_id,
                action="bulk_update",
                from_status=previous_status,
                to_status=updated.get("status"),
                approval_status=updated.get("approval_status"),
                change_summary=", ".join(summary_bits) or "Requirement updated in bulk.",
            )
            audit_count += 1

    for company_id, control_id in touched_controls:
        await auto_update_control_compliance_from_requirements(company_id=company_id, control_id=control_id)

    return {
        "updated_count": updated_count,
        "audit_count": audit_count,
        "company_count": len(company_ids),
        "requirement_count": len(requirement_ids),
    }


async def add_requirement_evidence(
    *,
    company_id: int,
    requirement_id: int,
    title: str,
    file_name: str,
    file_path: str,
    uploaded_by: Optional[int] = None,
    description: Optional[str] = None,
    content_type: Optional[str] = None,
    file_size_bytes: Optional[int] = None,
) -> dict[str, Any]:
    version_row = await db.fetch_one(
        """
        SELECT COALESCE(MAX(version_number), 0) AS latest_version
        FROM company_essential8_requirement_evidence
        WHERE company_id = %(company_id)s AND requirement_id = %(requirement_id)s
        """,
        {"company_id": company_id, "requirement_id": requirement_id},
    )
    next_version = int((version_row or {}).get("latest_version") or 0) + 1
    params = {
        "company_id": company_id,
        "requirement_id": requirement_id,
        "version_number": next_version,
        "title": title,
        "description": description,
        "file_name": file_name,
        "content_type": content_type,
        "file_path": file_path,
        "file_size_bytes": file_size_bytes,
        "uploaded_by": uploaded_by,
    }
    update_sql = """
        UPDATE company_essential8_requirement_evidence
        SET is_current = 0
        WHERE company_id = :company_id AND requirement_id = :requirement_id
    """
    insert_sql = """
        INSERT INTO company_essential8_requirement_evidence
        (
            company_id, requirement_id, version_number, title, description,
            file_name, content_type, file_path, file_size_bytes, uploaded_by, is_current
        )
        VALUES
        (
            :company_id, :requirement_id, :version_number, :title, :description,
            :file_name, :content_type, :file_path, :file_size_bytes, :uploaded_by, 1
        )
    """
    async with db.acquire() as conn:
        try:
            if db.is_sqlite():
                await conn.execute("BEGIN")
                await conn.execute(update_sql, params)
                cursor = await conn.execute(insert_sql, params)
                evidence_id = int(cursor.lastrowid or 0)
                await conn.commit()
            else:
                await conn.begin()
                async with conn.cursor() as cursor:
                    adapted_update_sql, update_params = db._adapt_params_for_mysql(update_sql, params)
                    await cursor.execute(adapted_update_sql, update_params)
                    adapted_insert_sql, insert_params = db._adapt_params_for_mysql(insert_sql, params)
                    await cursor.execute(adapted_insert_sql, insert_params)
                    evidence_id = int(cursor.lastrowid or 0)
                await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    row = await db.fetch_one(
        """
        SELECT
            id, company_id, requirement_id, version_number, title, description,
            file_name, content_type, file_path, file_size_bytes, uploaded_by,
            uploaded_at, is_current
        FROM company_essential8_requirement_evidence
        WHERE id = %(id)s
        """,
        {"id": evidence_id},
    )
    if not row:
        return {}
    item = dict(row)
    item["uploaded_at"] = _format_datetime(item.get("uploaded_at"))
    item["is_current"] = bool(item.get("is_current"))
    await append_requirement_audit(
        company_id=company_id,
        requirement_id=requirement_id,
        user_id=uploaded_by,
        action="evidence_upload",
        change_summary=f"Uploaded evidence version {next_version}: {title}",
    )
    return item


async def list_requirement_evidence(
    company_id: int,
    requirement_id: int,
) -> list[dict[str, Any]]:
    return (
        await list_requirement_evidence_map(
            company_id,
            requirement_ids=[requirement_id],
        )
    ).get(requirement_id, [])


async def get_requirement_evidence(company_id: int, evidence_id: int) -> dict[str, Any] | None:
    """Return one evidence record scoped to ``company_id``, or ``None``."""

    row = await db.fetch_one(
        """
        SELECT
            id, company_id, requirement_id, version_number, title,
            file_name, content_type, file_path, file_size_bytes
        FROM company_essential8_requirement_evidence
        WHERE id = %(id)s AND company_id = %(company_id)s
        """,
        {"id": evidence_id, "company_id": company_id},
    )
    return dict(row) if row else None


async def list_requirement_evidence_map(
    company_id: int,
    *,
    control_id: Optional[int] = None,
    requirement_ids: Optional[list[int]] = None,
) -> dict[int, list[dict[str, Any]]]:
    params: dict[str, Any] = {"company_id": company_id}
    joins = ""
    filters: list[str] = ["e.company_id = %(company_id)s"]
    if control_id is not None:
        joins = " INNER JOIN essential8_requirements er ON er.id = e.requirement_id"
        filters.append("er.control_id = %(control_id)s")
        params["control_id"] = control_id
    if requirement_ids:
        placeholders: list[str] = []
        for index, requirement_id in enumerate(requirement_ids):
            key = f"requirement_id_{index}"
            params[key] = requirement_id
            placeholders.append(f"%({key})s")
        filters.append(f"e.requirement_id IN ({', '.join(placeholders)})")
    rows = await db.fetch_all(
        f"""
        SELECT
            e.id, e.company_id, e.requirement_id, e.version_number, e.title, e.description,
            e.file_name, e.content_type, e.file_path, e.file_size_bytes, e.uploaded_by,
            e.uploaded_at, e.is_current
        FROM company_essential8_requirement_evidence e
        {joins}
        WHERE {' AND '.join(filters)}
        ORDER BY version_number DESC, uploaded_at DESC
        """,  # nosec B608
        params,
    )
    result: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        requirement_id = int(item["requirement_id"])
        item["uploaded_at"] = _format_datetime(item.get("uploaded_at"))
        item["is_current"] = bool(item.get("is_current"))
        result.setdefault(requirement_id, []).append(item)
    return result


async def list_requirement_audit(
    company_id: int,
    requirement_id: int,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    rows = await db.fetch_all(
        """
        SELECT
            id, company_id, requirement_id, user_id, action, from_status, to_status,
            approval_status, change_summary, created_at
        FROM company_essential8_requirement_audit
        WHERE company_id = %(company_id)s AND requirement_id = %(requirement_id)s
        ORDER BY created_at DESC
        LIMIT %(limit)s
        """,
        {"company_id": company_id, "requirement_id": requirement_id, "limit": limit},
    )
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["created_at"] = _format_datetime(item.get("created_at"))
        result.append(item)
    return result


async def get_requirement_reminder_summary(
    company_id: int,
    *,
    as_of: Optional[date] = None,
) -> dict[str, Any]:
    anchor = as_of or datetime.now(timezone.utc).date()
    records = await list_company_requirement_compliance(company_id)
    reminder_due = 0
    overdue = 0
    pending_approval = 0
    for record in records:
        target_raw = record.get("target_compliance_date")
        if record.get("approval_status") == ApprovalStatus.PENDING.value:
            pending_approval += 1
        if not target_raw:
            continue
        target = date.fromisoformat(str(target_raw))
        if target < anchor and record.get("overdue_alert_enabled", True):
            overdue += 1
            continue
        reminder_days_before = record.get("reminder_days_before")
        if reminder_days_before is None:
            continue
        if target >= anchor and (target - anchor).days <= int(reminder_days_before):
            reminder_due += 1
    return {
        "company_id": company_id,
        "as_of": anchor.isoformat(),
        "reminder_due_count": reminder_due,
        "overdue_count": overdue,
        "pending_approval_count": pending_approval,
    }


async def get_requirement_trend(
    company_id: int,
    *,
    control_id: Optional[int] = None,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"company_id": company_id}
    control_clause = ""
    if control_id is not None:
        control_clause = " AND er.control_id = %(control_id)s"
        params["control_id"] = control_id
    rows = await db.fetch_all(
        f"""
        SELECT
            DATE(COALESCE(cerc.updated_at, cerc.created_at)) AS trend_date,
            er.control_id,
            er.maturity_level,
            COALESCE(cerc.status, 'not_started') AS status,
            COUNT(*) AS total
        FROM company_essential8_requirement_compliance cerc
        INNER JOIN essential8_requirements er ON er.id = cerc.requirement_id
        WHERE cerc.company_id = %(company_id)s{control_clause}
        GROUP BY trend_date, er.control_id, er.maturity_level, status
        ORDER BY trend_date, er.control_id, er.maturity_level, status
        """,  # nosec B608
        params,
    )
    return [dict(row) for row in rows]


async def build_requirement_export_bundle(
    company_id: int,
    *,
    control_id: Optional[int] = None,
) -> dict[str, Any]:
    requirements = await list_essential8_requirements(control_id=control_id)
    compliance_rows = await list_company_requirement_compliance(company_id, control_id=control_id)
    compliance_map = {int(row["requirement_id"]): row for row in compliance_rows}
    evidence_map = await list_requirement_evidence_map(company_id, control_id=control_id)
    bundle_rows: list[dict[str, Any]] = []
    for requirement in requirements:
        req_id = int(requirement["id"])
        record = compliance_map.get(req_id, {})
        evidence_items = evidence_map.get(req_id, [])
        bundle_rows.append(
            {
                "requirement_id": req_id,
                "control_id": requirement.get("control_id"),
                "maturity_level": requirement.get("maturity_level"),
                "requirement_order": requirement.get("requirement_order"),
                "description": requirement.get("description"),
                "status": record.get("status") or ComplianceStatus.NOT_STARTED.value,
                "owner_user_id": record.get("owner_user_id"),
                "approval_status": record.get("approval_status") or ApprovalStatus.DRAFT.value,
                "target_compliance_date": record.get("target_compliance_date"),
                "notes": record.get("notes"),
                "evidence_reference_count": len(evidence_items),
                "evidence_references": [
                    {
                        "version_number": item.get("version_number"),
                        "title": item.get("title"),
                        "file_name": item.get("file_name"),
                        "file_path": item.get("file_path"),
                    }
                    for item in evidence_items
                ],
            }
        )
    return {
        "company_id": company_id,
        "control_id": control_id,
        "requirements": bundle_rows,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


async def calculate_control_compliance_from_requirements(
    company_id: int,
    control_id: int,
) -> dict[str, Any]:
    """
    Calculate if a control is compliant based on its requirements.
    A control is considered compliant if ALL its requirements are either
    'compliant' or 'not_applicable'.
    
    Returns a dict with:
    - is_compliant: bool
    - total_requirements: int
    - compliant_count: int
    - not_applicable_count: int
    - in_progress_count: int
    - non_compliant_count: int
    - not_started_count: int
    """
    # Get all requirements for this control
    all_requirements = await list_essential8_requirements(control_id=control_id)
    total_requirements = len(all_requirements)
    
    if total_requirements == 0:
        return {
            "is_compliant": False,
            "total_requirements": 0,
            "compliant_count": 0,
            "not_applicable_count": 0,
            "in_progress_count": 0,
            "non_compliant_count": 0,
            "not_started_count": 0,
        }
    
    # Get all requirement compliance records for this control
    requirement_compliance = await list_company_requirement_compliance(
        company_id=company_id,
        control_id=control_id,
    )
    
    # Count statuses
    status_counts = {
        "compliant": 0,
        "not_applicable": 0,
        "in_progress": 0,
        "non_compliant": 0,
        "not_started": 0,
    }
    
    # Build a map of requirement compliance
    compliance_map = {rc["requirement_id"]: rc for rc in requirement_compliance}
    
    for requirement in all_requirements:
        req_id = requirement["id"]
        if req_id in compliance_map:
            status = compliance_map[req_id]["status"]
        else:
            status = "not_started"
        
        if status in status_counts:
            status_counts[status] += 1
    
    # A control is compliant if all requirements are either compliant or not_applicable
    is_compliant = (
        status_counts["compliant"] + status_counts["not_applicable"]
    ) == total_requirements
    
    return {
        "is_compliant": is_compliant,
        "total_requirements": total_requirements,
        "compliant_count": status_counts["compliant"],
        "not_applicable_count": status_counts["not_applicable"],
        "in_progress_count": status_counts["in_progress"],
        "non_compliant_count": status_counts["non_compliant"],
        "not_started_count": status_counts["not_started"],
    }


async def auto_update_control_compliance_from_requirements(
    company_id: int,
    control_id: int,
) -> Optional[dict[str, Any]]:
    """
    Automatically update a control's compliance status based on its requirements.
    
    This should be called after updating requirement compliance to keep the
    control status in sync.
    """
    # Calculate compliance from requirements
    compliance_calc = await calculate_control_compliance_from_requirements(
        company_id=company_id,
        control_id=control_id,
    )
    
    # Determine the appropriate status.
    # Note: is_compliant is True only when ALL requirements are compliant/not_applicable,
    # so the elif checks below are only reached when the control is not fully done.
    if compliance_calc["is_compliant"]:
        new_status = ComplianceStatus.COMPLIANT
    elif compliance_calc["non_compliant_count"] > 0:
        new_status = ComplianceStatus.NON_COMPLIANT
    elif compliance_calc["compliant_count"] > 0 or compliance_calc["in_progress_count"] > 0:
        # Some requirements have been started/completed — mark as in progress
        new_status = ComplianceStatus.IN_PROGRESS
    elif compliance_calc["not_started_count"] > 0:
        new_status = ComplianceStatus.NOT_STARTED
    else:
        # All requirements are not_applicable
        new_status = ComplianceStatus.NOT_APPLICABLE
    
    # Update the control compliance
    return await update_company_compliance(
        company_id=company_id,
        control_id=control_id,
        status=new_status,
    )


async def get_per_maturity_statuses_for_company(
    company_id: int,
) -> dict[int, dict[str, str]]:
    """
    Compute per-maturity-level compliance status for every control for a company.

    The status for each maturity level is derived from the requirement compliance
    records:
      - "compliant"    – all requirements at that level are compliant/not_applicable
      - "in_progress"  – at least one requirement has been actioned (not_started is
                         absent for at least one) but not all are done
      - "not_started"  – no requirements have been actioned

    Returns a mapping of ``control_id → {"ml1": status, "ml2": status, "ml3": status}``.
    """
    query = """
        SELECT
            er.control_id,
            er.maturity_level,
            COUNT(*) AS total_reqs,
            SUM(CASE WHEN cerc.status IN ('compliant', 'not_applicable') THEN 1 ELSE 0 END) AS done_reqs,
            SUM(CASE WHEN cerc.status IS NOT NULL AND cerc.status != 'not_started' THEN 1 ELSE 0 END) AS active_reqs
        FROM essential8_requirements er
        LEFT JOIN company_essential8_requirement_compliance cerc
            ON er.id = cerc.requirement_id AND cerc.company_id = %(company_id)s
        GROUP BY er.control_id, er.maturity_level
    """
    rows = await db.fetch_all(query, {"company_id": company_id})

    result: dict[int, dict[str, str]] = {}
    for row in rows:
        control_id = row["control_id"]
        ml = row["maturity_level"]  # "ml1", "ml2", or "ml3"
        total = int(row["total_reqs"] or 0)
        done = int(row["done_reqs"] or 0)
        active = int(row["active_reqs"] or 0)

        if total == 0:
            # No requirements exist for this maturity level — not applicable
            ml_status = "not_started"
        elif active == 0:
            ml_status = "not_started"
        elif done == total:
            ml_status = "compliant"
        else:
            ml_status = "in_progress"

        if control_id not in result:
            result[control_id] = {"ml1": "not_started", "ml2": "not_started", "ml3": "not_started"}

        if ml in result[control_id]:
            result[control_id][ml] = ml_status

    return result

"""Regression coverage for retiring immediate staff workflows."""

from pathlib import Path


MIGRATION = (
    Path(__file__).parent.parent
    / "migrations"
    / "645_staff_workflow_policies_all_scheduled.sql"
)


def test_migration_converts_immediate_workflows_to_scheduled():
    sql = MIGRATION.read_text(encoding="utf-8")

    assert "-- phase: data" in sql
    assert "UPDATE company_onboarding_workflow_policies" in sql
    assert "SET delay_type = 'scheduled'" in sql
    assert "WHERE delay_type = 'immediate'" in sql

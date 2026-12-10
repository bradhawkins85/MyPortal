"""Migration 635 lets an onboarding Chocolatey step pin a package version."""

from pathlib import Path

MIGRATION = Path(__file__).parent.parent / "migrations" / "635_rmm_onboarding_package_version.sql"


def test_onboarding_steps_gain_an_optional_package_version():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.startswith("-- phase: expand")
    assert "ALTER TABLE rmm_onboarding_steps ADD COLUMN IF NOT EXISTS package_version VARCHAR(64) NULL;" in sql

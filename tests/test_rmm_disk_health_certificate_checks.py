"""RMM disk health (SMART) and certificate expiry checks."""

from __future__ import annotations

from datetime import datetime

from app.features.rmm import check_routes
from app.services import rmm_checks as checks

NOW = datetime(2026, 11, 30, 12, 0)


def _check(kind: str, form: dict) -> dict:
    target, settings, duration, errors = checks.parse_settings(kind, form)
    assert not errors, errors
    return {"id": 1, "check_type": kind, "target": target, "settings": settings, "duration_minutes": duration}


def _report(**fields) -> dict:
    return check_routes.AgentCheckReport(**fields).model_dump()


def test_disk_health_settings_round_trip_and_config():
    form = {"disk_health_disk": "Samsung", "disk_health_wear": "90", "disk_health_temperature": "60",
            "disk_health_bad_sectors": "1"}
    check = _check("disk_health", form)
    assert check["settings"] == {"wear_percent": 90, "max_temperature_c": 60.0, "bad_sectors": True}
    restored = check_routes.form_values(check)
    assert restored["disk_health_disk"] == "Samsung" and restored["disk_health_wear"] == "90"
    assert restored["disk_health_temperature"] == "60" and restored["disk_health_bad_sectors"] is True
    config = checks.agent_config_for([check])
    assert config["enabled"] and config["disk_health"] and config["certificates"] == []
    assert not checks.agent_config_for([{"check_type": "cpu", "target": "", "settings": {}}])["disk_health"]
    off = _check("disk_health", {"disk_health_bad_sectors": "0"})
    assert off["settings"] == {"wear_percent": 80, "max_temperature_c": None, "bad_sectors": False}
    assert checks.describe(off) == "Any disk reports a SMART failure or is 80% worn"
    assert checks.parse_settings("disk_health", {"disk_health_disk": "a\nb"})[3]


def test_disk_health_judges_failure_wear_heat_and_sectors():
    check = _check("disk_health", {"disk_health_wear": "80", "disk_health_temperature": "55",
                                   "disk_health_bad_sectors": "1"})
    assert checks.evaluate(check, _report()) is None  # an older agent sends nothing
    healthy = {"name": "/dev/sda", "model": "Samsung SSD", "healthy": True, "wear_percent": 12, "temperature_c": 40,
               "reallocated_sectors": 0, "pending_sectors": 0}
    assert checks.evaluate(check, _report(disk_health=[healthy])) == (False, "1 disk healthy, highest wear 12%")
    failing = {**healthy, "healthy": False, "status": "SMART predicts failure"}
    assert checks.evaluate(check, _report(disk_health=[failing])) == (True, "Samsung SSD: SMART predicts failure")
    worn = {**healthy, "wear_percent": 85, "temperature_c": 61, "reallocated_sectors": 3}
    problem, text = checks.evaluate(check, _report(disk_health=[worn, {**healthy, "model": "Other"}]))
    assert problem and text == "Samsung SSD: 85% wear, 61 °C, 3 reallocated and 0 pending sectors"
    missing = {"name": "smartctl", "error": "smartctl is not installed; install smartmontools"}
    assert checks.evaluate(check, _report(disk_health=[missing])) == (
        True, "Unknown: smartctl is not installed; install smartmontools")
    named = _check("disk_health", {"disk_health_disk": "WD"})
    assert checks.evaluate(named, _report(disk_health=[healthy])) == (True, "WD was not found on the device")
    assert checks.evaluate(named, _report(disk_health=[{**healthy, "serial": "WD-123"}]))[0] is False


def test_certificate_settings_validation_and_config():
    endpoint = _check("certificate", {"certificate_source": "endpoint", "certificate_target": "intranet.local:443",
                                      "certificate_days": "14"})
    assert endpoint["settings"] == {"source": "endpoint", "warn_days": 14}
    store = _check("certificate", {"certificate_source": "store", "certificate_target": ""})
    assert store["target"] == "*" and check_routes.form_values(store)["certificate_target"] == ""
    config = checks.agent_config_for([endpoint, dict(endpoint), store])
    assert config["enabled"]
    assert config["certificates"] == [{"source": "endpoint", "target": "intranet.local:443"},
                                      {"source": "store", "target": "*"}]
    for bad in ({"certificate_source": "endpoint", "certificate_target": "intranet"},
                {"certificate_source": "endpoint", "certificate_target": "-x:443"},
                {"certificate_source": "endpoint", "certificate_target": "host:99999"},
                {"certificate_source": "file", "certificate_target": "relative.pem"},
                {"certificate_source": "nowhere", "certificate_target": "x"}):
        assert checks.parse_settings("certificate", bad)[3], bad
    assert "expires within 14 days" in checks.describe(endpoint)


def test_certificate_judges_soonest_expiry():
    check = _check("certificate", {"certificate_source": "store", "certificate_target": "contoso",
                                   "certificate_days": "30"})

    def judge(entry):
        reports = _report(certificates=[entry])["certificates"]
        return checks._certificate_result(check, reports, now=NOW)

    assert checks._certificate_result(check, [], now=NOW) is None
    soon = {"subject": "CN=rdp.contoso.local, O=Contoso", "not_after_utc": "2026-12-10T12:00:00Z"}
    later = {"subject": "CN=www.contoso.com", "not_after_utc": "2027-06-01T00:00:00Z"}
    assert judge({"source": "store", "target": "contoso", "certificates": [later]}) == (
        False, "www.contoso.com expires in 182 days (2027-06-01)")
    assert judge({"source": "store", "target": "contoso", "certificates": [later, soon]}) == (
        True, "Soonest: rdp.contoso.local expires in 10 days (2026-12-10)")
    expired = {"subject": "CN=old", "not_after_utc": "2026-11-28T12:00:00Z"}
    assert judge({"source": "store", "target": "contoso", "certificates": [expired]}) == (
        True, "old expired 2 days ago (2026-11-28)")
    assert judge({"source": "store", "target": "contoso", "certificates": []}) == (True, "No matching certificate found")
    assert judge({"source": "store", "target": "contoso", "error": "Access is denied"}) == (
        True, "Could not check it: Access is denied")
    assert judge({"source": "file", "target": "contoso", "certificates": [soon]}) is None
    # evaluate() reaches the same result through the report.
    report = _report(certificates=[{"source": "store", "target": "contoso", "certificates": [later]}])
    assert checks.evaluate(check, report)[0] is False


def test_report_schema_accepts_null_lists():
    report = check_routes.AgentCheckReport.model_validate({"certificates": None, "disk_health": None})
    assert report.certificates == [] and report.disk_health is None
    entry = check_routes.AgentCertificate.model_validate({"source": "endpoint", "certificates": None})
    assert entry.certificates == []

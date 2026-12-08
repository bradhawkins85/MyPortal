import subprocess
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_env_example_sets_auto_refresh_false() -> None:
    env_template = PROJECT_ROOT / ".env.example"
    contents = env_template.read_text(encoding="utf-8")
    assert "ENABLE_AUTO_REFRESH=false" in contents


def test_env_example_does_not_expose_feature_pack_toggle() -> None:
    env_template = PROJECT_ROOT / ".env.example"
    lines = env_template.read_text(encoding="utf-8").splitlines()
    assert not any(line.startswith("FEATURE_PACKS=") for line in lines)


def test_env_example_has_empty_component_exclusion_defaults() -> None:
    contents = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "DISABLED_FEATURE_PACKS=\n" in contents
    assert "DISABLED_MODULES=\n" in contents


def test_restart_script_seeds_auto_refresh() -> None:
    script_path = PROJECT_ROOT / "scripts" / "restart.sh"
    contents = script_path.read_text(encoding="utf-8")
    assert 'ensure_env_default "$PYTHON_BIN" "ENABLE_AUTO_REFRESH" "false"' in contents
    assert 'ensure_env_default "$PYTHON_BIN" "DISABLED_FEATURE_PACKS" ""' in contents
    assert 'ensure_env_default "$PYTHON_BIN" "DISABLED_MODULES" ""' in contents


def test_upgrade_script_preserves_persistent_environment() -> None:
    script_path = PROJECT_ROOT / "scripts" / "upgrade.sh"
    contents = script_path.read_text(encoding="utf-8")
    assert 'ln -s "$ENV_FILE" "$staging/.env"' in contents
    assert 'ln -sfn "$ENV_FILE" "$release/.env"' in contents


def test_install_environment_seeds_auto_refresh() -> None:
    script_path = PROJECT_ROOT / "scripts" / "install_environment.sh"
    contents = script_path.read_text(encoding="utf-8")
    assert 'ensure_env_default "ENABLE_AUTO_REFRESH" "false"' in contents
    assert 'ensure_env_default "DISABLED_FEATURE_PACKS" ""' in contents
    assert 'ensure_env_default "DISABLED_MODULES" ""' in contents


def test_install_environment_development_disables_sms_gate_provisioning() -> None:
    contents = (PROJECT_ROOT / "scripts" / "install_environment.sh").read_text(encoding="utf-8")
    development = contents[contents.index("ensure_virtualenv\n  install_dependencies") :]
    disable = development.index('ensure_env_default "SMS_GATE_PROVISION" "false"')
    assert disable < development.index("provision_sms_gate.sh")


def test_env_example_documents_sms_gate_provisioning() -> None:
    contents = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    lines = contents.splitlines()
    for prefix in (
        "SMS_GATE_PROVISION=", "SMS_GATE_PUBLIC_URL=", "SMS_GATE_PRIVATE_TOKEN=",
        "SMS_GATE_DATABASE_HOST=", "SMS_GATE_DATABASE_PORT=", "SMS_GATE_DATABASE_NAME=",
        "SMS_GATE_DATABASE_USER=", "SMS_GATE_DATABASE_PASSWORD=",
        "# MYPORTAL_SMS_GATE_VERSION=", "# MYPORTAL_SMS_GATE_IMAGE=",
    ):
        assert any(line.startswith(prefix) for line in lines), prefix
    assert "from stage 2" not in contents


def _run_ensure_env_file(tmp_path: Path, environment: str, existing: str | None) -> str:
    script = (PROJECT_ROOT / "scripts" / "install_environment.sh").read_text(encoding="utf-8")
    start = script.index("ensure_env_file() {")
    end = script.index("ensure_env_default() {")
    env_file = tmp_path / "app.env"
    if existing is not None:
        env_file.write_text(existing, encoding="utf-8")
    program = (
        f'ENVIRONMENT={environment}\nENV_FILE="{env_file}"\nPROJECT_ROOT="{tmp_path}"\n'
        f'ENV_TEMPLATE="{PROJECT_ROOT / ".env.example"}"\nSYSTEM_PYTHON=python3\n'
        + script[start:end] + "\nensure_env_file\n"
    )
    subprocess.run(["bash", "-c", program], check=True, capture_output=True, text=True)
    return env_file.read_text(encoding="utf-8")


def test_fresh_development_env_file_disables_sms_gate_provisioning(tmp_path) -> None:
    lines = _run_ensure_env_file(tmp_path, "development", None).splitlines()
    assert "SMS_GATE_PROVISION=false" in lines
    assert "SMS_GATE_PROVISION=true" not in lines


def test_fresh_production_env_file_keeps_sms_gate_provisioning_on(tmp_path) -> None:
    assert "SMS_GATE_PROVISION=true" in _run_ensure_env_file(tmp_path, "production", None).splitlines()


def test_existing_development_env_file_keeps_an_explicit_sms_gate_opt_in(tmp_path) -> None:
    text = _run_ensure_env_file(tmp_path, "development", "SMS_GATE_PROVISION=true\n")
    assert text == "SMS_GATE_PROVISION=true\n"

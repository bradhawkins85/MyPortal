"""Merging a tray change publishes, builds and queues signing of a release."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(".github/workflows")
WORKFLOW = WORKFLOWS / "tray-release.yml"
SIGNED_BUILDS = {
    "build-msi.yml",
    "build-macos-installer.yml",
    "build-linux-tray.yml",
    "build-rmm-agent.yml",
}


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _called(jobs: dict) -> dict[str, str]:
    """Map each workflow file the release calls to the job calling it."""
    return {
        Path(job["uses"]).name: name for name, job in jobs.items() if "uses" in job
    }


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit(repo: Path, path: str, content: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", path)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _commit(path, "tray/service/main.go", "one")
    _git(path, "tag", "v0.12.9")
    return path


def _plan(repo: Path, latest: str = "v0.12.9", sha: str = "") -> subprocess.CompletedProcess:
    """Run the workflow's own planning step, with `gh` answering the latest tag."""
    step = next(s for s in _load(WORKFLOW)["jobs"]["plan"]["steps"] if s.get("id") == "plan")
    bin_dir = repo.parent / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/sh\necho "$FAKE_LATEST"\n')
    gh.chmod(0o755)
    output = repo.parent / "output"
    output.write_text("")
    result = subprocess.run(
        ["bash", "-c", step["run"]], cwd=repo, capture_output=True, text=True,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_LATEST": latest,
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_SHA": sha or _git(repo, "rev-parse", "HEAD"),
            "GITHUB_OUTPUT": str(output),
        },
    )
    result.stdout = output.read_text().strip()
    return result


def test_tray_change_gets_the_next_patch_version(repo):
    _commit(repo, "tray/service/main.go", "two")
    assert _plan(repo).stdout == "tag=v0.12.10"


def test_skips_a_tag_that_already_exists(repo):
    _commit(repo, "tray/ui/main.go", "two")
    _git(repo, "tag", "v0.12.10")
    assert _plan(repo).stdout == "tag=v0.12.11"


@pytest.mark.parametrize(
    "path", ["app/main.py", "tray/README.md", "tray/installer/macos/notes.md", "tray/ui/main_test.go"]
)
def test_changes_devices_would_not_see_are_not_released(repo, path):
    _commit(repo, path, "changed")
    result = _plan(repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "tag="


def test_a_reverted_tray_change_is_not_released(repo):
    _commit(repo, "tray/service/main.go", "two")
    _commit(repo, "tray/service/main.go", "one")
    assert _plan(repo).stdout == "tag="


def test_a_commit_already_in_the_latest_release_is_not_released_again(repo):
    older = _commit(repo, "tray/service/main.go", "two")
    _commit(repo, "tray/service/main.go", "three")
    _git(repo, "tag", "v0.12.10")
    assert _plan(repo, latest="v0.12.10", sha=older).stdout == "tag="


def test_stops_on_a_latest_release_it_cannot_count_from(repo):
    _commit(repo, "tray/service/main.go", "two")
    _git(repo, "tag", "nightly")
    result = _plan(repo, latest="nightly")
    assert result.returncode != 0
    assert result.stdout == ""


def test_runs_only_for_main():
    workflow = _load(WORKFLOW)
    triggers = workflow[True]  # PyYAML reads the `on:` key as True.
    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"]["branches"] == ["main"]
    assert triggers["push"]["paths"][0] == "tray/**"
    assert workflow["jobs"]["plan"]["if"] == "github.ref == 'refs/heads/main'"
    assert workflow["concurrency"]["cancel-in-progress"] is False


def test_tests_pass_before_anything_is_published():
    jobs = _load(WORKFLOW)["jobs"]
    assert set(jobs["release"]["needs"]) == {"plan", "test"}
    writers = {n for n, j in jobs.items() if j.get("permissions", {}).get("contents") == "write"}
    assert "plan" not in writers and "test" not in writers


def test_calls_every_workflow_a_published_release_starts():
    # A release made with GITHUB_TOKEN does not start `on: release` workflows,
    # so one missing here would silently never run for an automatic release.
    jobs = _load(WORKFLOW)["jobs"]
    on_release = {p.name for p in WORKFLOWS.glob("*.yml") if "release" in _load(p)[True]}
    called = _called(jobs)
    assert set(called) == on_release
    for file, job in called.items():
        assert "release" in jobs[job]["needs"]
        assert jobs[job]["with"]["tag_name"] == "${{ needs.release.outputs.tag }}"
        inputs = _load(WORKFLOWS / file)[True]["workflow_call"]["inputs"]
        assert inputs["tag_name"]["required"] is True


def test_called_builds_upload_to_the_release():
    upload = _load(WORKFLOWS / "build-rmm-agent.yml")["jobs"]["release"]["if"]
    assert upload == "github.event_name == 'release' || inputs.tag_name != ''"


def test_automatic_releases_move_the_latest_docker_image():
    jobs = _load(WORKFLOW)["jobs"]
    assert jobs[_called(jobs)["docker-release.yml"]]["with"]["latest"] is True


def test_signing_is_requested_after_the_builds_but_still_needs_approval():
    jobs = _load(WORKFLOW)["jobs"]
    called = _called(jobs)
    assert set(jobs["sign"]["needs"]) == {"release"} | {called[f] for f in SIGNED_BUILDS}
    assert "gh workflow run sign-release.yml" in str(jobs["sign"]["steps"])
    # The key stays behind the release-signing environment in sign-release.yml.
    assert "RELEASE_SIGNING_KEY" not in str(jobs)
    assert "environment" not in str(jobs)
    assert "secrets: inherit" not in WORKFLOW.read_text(encoding="utf-8")

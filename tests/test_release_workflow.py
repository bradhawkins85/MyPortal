"""A release builds only what changed: the portal, or the tray app and RMM agent."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import plan_release

WORKFLOWS = Path(".github/workflows")
WORKFLOW = WORKFLOWS / "release.yml"
SCRIPT = Path("scripts/plan_release.py").resolve()
AGENT_BUILDS = {
    "build-msi.yml",
    "build-macos-installer.yml",
    "build-linux-tray.yml",
    "build-rmm-agent.yml",
}
APP = plan_release.APP_ASSETS
AGENTS = plan_release.AGENT_ASSETS


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _called(jobs: dict) -> dict[str, str]:
    """Map each workflow file the release calls to the job calling it."""
    return {Path(job["uses"]).name: name for name, job in jobs.items() if "uses" in job}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit(repo: Path, path: str, content: str = "changed") -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", path)
    return _git(repo, "rev-parse", "HEAD")


def _release(tag: str, assets: set[str], **extra) -> dict:
    return {"tag_name": tag, "assets": [{"name": name} for name in assets], **extra}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _commit(path, "tray/service/main.go", "one")
    _commit(path, "app/main.py", "one")
    _git(path, "tag", "v0.12.9")
    return path


FIRST = _release("v0.12.9", APP | AGENTS)


def _run(repo: Path, releases: list[dict], *, event: str = "workflow_dispatch", sha: str = "", **env: str):
    """Run the planning script, with `gh` answering the release list."""
    bin_dir = repo.parent / "bin"
    bin_dir.mkdir(exist_ok=True)
    (repo.parent / "releases.json").write_text(json.dumps(releases))
    gh = bin_dir / "gh"
    gh.write_text(f'#!/bin/sh\ncat "{repo.parent}/releases.json"\n')
    gh.chmod(0o755)
    output = repo.parent / "output"
    output.write_text("")
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=repo, capture_output=True, text=True,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_EVENT_NAME": event,
            "GITHUB_SHA": sha or _git(repo, "rev-parse", "HEAD"),
            "GITHUB_OUTPUT": str(output),
            **env,
        },
    )
    return result, dict(line.split("=", 1) for line in output.read_text().splitlines())


def _plan(repo: Path, releases: list[dict] | None = None, **kwargs) -> tuple[str, bool, bool]:
    """Return the planned (tag, portal, agents)."""
    result, out = _run(repo, [FIRST] if releases is None else releases, **kwargs)
    assert result.returncode == 0, result.stderr
    return out["tag"], out["app"] == "true", out["agents"] == "true"


def test_portal_change_leaves_the_agents_alone(repo):
    _commit(repo, "app/main.py", "two")
    assert _plan(repo) == ("v0.12.10", True, False)


@pytest.mark.parametrize("path", ["tray/service/main.go", "rmm/cmd/main.go"])
def test_agent_change_leaves_the_portal_alone(repo, path):
    # Both agents go together: the tray app installs the RMM agent published
    # under its own version.
    _commit(repo, path, "two")
    assert _plan(repo) == ("v0.12.10", False, True)


def test_changes_to_both_release_both(repo):
    _commit(repo, "app/main.py", "two")
    _commit(repo, "tray/service/main.go", "two")
    assert _plan(repo, event="push") == ("v0.12.10", True, True)


def test_each_part_is_compared_with_the_release_that_last_carried_it(repo):
    _commit(repo, "tray/service/main.go", "two")
    _git(repo, "tag", "v0.12.10")
    _commit(repo, "app/main.py", "two")
    _git(repo, "tag", "v0.12.11")
    releases = [_release("v0.12.11", APP), _release("v0.12.10", AGENTS), FIRST]
    assert _plan(repo, releases) == ("", False, False)
    _commit(repo, "app/main.py", "three")
    assert _plan(repo, releases) == ("v0.12.12", True, False)


def test_a_release_whose_agent_builds_failed_is_made_good_by_the_next(repo):
    _commit(repo, "tray/service/main.go", "two")
    _git(repo, "tag", "v0.12.10")
    _commit(repo, "app/main.py", "two")
    releases = [_release("v0.12.10", APP | AGENTS - {"myportal-tray.msi"}), FIRST]
    assert _plan(repo, releases) == ("v0.12.11", True, True)


def test_drafts_and_prereleases_do_not_count(repo):
    _commit(repo, "tray/service/main.go", "two")
    _git(repo, "tag", "v0.13.0")
    releases = [
        _release("v0.14.0", APP | AGENTS, draft=True),
        _release("v0.13.0", APP | AGENTS, prerelease=True),
        FIRST,
    ]
    assert _plan(repo, releases) == ("v0.12.10", False, True)


def test_skips_a_tag_that_already_exists(repo):
    _commit(repo, "app/main.py", "two")
    _git(repo, "tag", "v0.12.10")
    assert _plan(repo)[0] == "v0.12.11"


@pytest.mark.parametrize("path", [
    "tray/README.md", "tray/installer/macos/notes.md", "tray/ui/main_test.go",
    "tray/build-agent/MyPortalBuildAgent.ps1", "changes/1.json", "docs/wiki/Tray App.md",
    "tests/test_x.py", ".github/workflows/x.yml", "README.md",
])
def test_changes_nobody_needs_to_update_for_are_not_released(repo, path):
    _commit(repo, path)
    assert _plan(repo) == ("", False, False)


def test_a_reverted_tray_change_is_not_released(repo):
    _commit(repo, "tray/service/main.go", "two")
    _commit(repo, "tray/service/main.go", "one")
    assert _plan(repo) == ("", False, False)


def test_a_merge_does_not_release_only_the_portal(repo):
    _commit(repo, "app/main.py", "two")
    assert _plan(repo, event="push")[0] == ""


def test_a_commit_already_released_is_not_released_again(repo):
    older = _commit(repo, "tray/service/main.go", "two")
    _commit(repo, "tray/service/main.go", "three")
    _git(repo, "tag", "v0.12.10")
    assert _plan(repo, [_release("v0.12.10", APP | AGENTS), FIRST], sha=older)[0] == ""


def test_the_agents_can_be_rebuilt_unchanged(repo):
    assert _plan(repo, REBUILD_AGENTS="true") == ("v0.12.10", False, True)


def test_a_release_published_by_hand_always_gets_a_docker_image(repo):
    # It becomes the latest release, which Docker hosts upgrade to.
    _git(repo, "tag", "v1.0.0")
    releases = [_release("v1.0.0", set()), FIRST]
    assert _plan(repo, releases, event="release", PUBLISHED_TAG="v1.0.0") == ("v1.0.0", True, False)


def test_stops_without_a_version_to_count_from(repo):
    result, out = _run(repo, [_release("nightly", APP | AGENTS)])
    assert result.returncode != 0
    assert out == {}


def test_stops_when_git_cannot_compare(repo):
    result, out = _run(repo, [_release("v0.12.99", APP | AGENTS)])
    assert result.returncode != 0
    assert out == {}


def test_agent_files_match_what_is_signed():
    signed = _load(WORKFLOWS / "sign-release.yml")["env"]["ASSETS"].split()
    assert set(signed) == AGENTS


def test_triggers():
    workflow = _load(WORKFLOW)
    triggers = workflow[True]  # PyYAML reads the `on:` key as True.
    assert set(triggers) == {"push", "release", "workflow_dispatch"}
    assert triggers["push"]["branches"] == ["main"]
    assert triggers["push"]["paths"][0] == "tray/**"
    plan = workflow["jobs"]["plan"]
    assert plan["if"] == "github.event_name == 'release' || github.ref == 'refs/heads/main'"
    assert workflow["concurrency"]["cancel-in-progress"] is False


def test_no_build_runs_for_every_release():
    # This is what made each portal release a new tray version.
    on_release = {p.name for p in WORKFLOWS.glob("*.yml") if "release" in _load(p)[True]}
    assert on_release == {WORKFLOW.name}


def test_each_build_runs_only_for_its_part():
    jobs = _load(WORKFLOW)["jobs"]
    called = _called(jobs)
    assert set(called) == AGENT_BUILDS | {"docker-release.yml"}
    for file, name in called.items():
        part = "app" if file == "docker-release.yml" else "agents"
        assert jobs[name]["if"] == f"needs.plan.outputs.{part} == 'true'"
        assert jobs[name]["needs"] == ["plan", "release"]
        assert jobs[name]["with"]["tag_name"] == "${{ needs.release.outputs.tag }}"
        assert _load(WORKFLOWS / file)[True]["workflow_call"]["inputs"]["tag_name"]["required"] is True
    # A skipped job skips everything after it, so these two always run.
    assert jobs["test"]["if"] == "needs.plan.outputs.tag != ''"
    assert "if" not in jobs["release"]


def test_tests_pass_before_anything_is_published():
    jobs = _load(WORKFLOW)["jobs"]
    assert set(jobs["release"]["needs"]) == {"plan", "test"}
    writers = {n for n, j in jobs.items() if j.get("permissions", {}).get("contents") == "write"}
    assert "plan" not in writers and "test" not in writers


def test_only_a_release_with_a_docker_image_is_marked_latest():
    # Docker hosts and the install link both follow the latest release.
    jobs = _load(WORKFLOW)["jobs"]
    publish = jobs["release"]["steps"][0]
    assert publish["env"]["APP"] == "${{ needs.plan.outputs.app }}"
    assert '-f make_latest="$APP"' in publish["run"]
    # Uploading files must not change which release is the latest.
    for file in AGENT_BUILDS:
        text = (WORKFLOWS / file).read_text(encoding="utf-8")
        for block in re.findall(r"uses: softprops/action-gh-release.*?\n        with:\n((?: {10}.*\n)+)", text):
            assert set(yaml.safe_load(block)) == {"tag_name", "files"}


def test_signing_is_requested_after_the_builds_but_still_needs_approval():
    jobs = _load(WORKFLOW)["jobs"]
    called = _called(jobs)
    assert set(jobs["sign"]["needs"]) == {"plan", "release"} | {called[f] for f in AGENT_BUILDS}
    assert jobs["sign"]["if"] == "needs.plan.outputs.agents == 'true'"
    assert "gh workflow run sign-release.yml" in str(jobs["sign"]["steps"])
    # The key stays behind the release-signing environment in sign-release.yml.
    assert "RELEASE_SIGNING_KEY" not in str(jobs)
    assert "environment" not in str(jobs)
    assert "secrets: inherit" not in WORKFLOW.read_text(encoding="utf-8")

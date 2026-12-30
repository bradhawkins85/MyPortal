"""A release builds only what changed: the portal, the tray app or the RMM agent."""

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
PART_OF_BUILD = {
    "build-msi.yml": "tray",
    "build-macos-installer.yml": "tray",
    "build-linux-tray.yml": "tray",
    "build-rmm-agent.yml": "rmm",
    "docker-release.yml": "app",
}
AGENT_BUILDS = {file for file, part in PART_OF_BUILD.items() if part != "app"}
APP = plan_release.APP_ASSETS
TRAY = plan_release.TRAY_ASSETS
RMM = plan_release.RMM_ASSETS
ALL = APP | TRAY | RMM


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
    _commit(path, "rmm/cmd/main.go", "one")
    _git(path, "tag", "v0.12.9")
    return path


FIRST = _release("v0.12.9", ALL)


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


def _plan(repo: Path, releases: list[dict] | None = None, **kwargs) -> tuple[str, set[str]]:
    """Return the planned tag and the parts it builds."""
    result, out = _run(repo, [FIRST] if releases is None else releases, **kwargs)
    assert result.returncode == 0, result.stderr
    return out["tag"], {part for part in ("app", "tray", "rmm") if out[part] == "true"}


@pytest.mark.parametrize("path, part", [
    ("app/main.py", "app"), ("tray/service/main.go", "tray"), ("rmm/cmd/main.go", "rmm"),
])
def test_a_change_releases_only_its_own_part(repo, path, part):
    _commit(repo, path, "two")
    assert _plan(repo) == ("v0.12.10", {part})


def test_a_tray_release_takes_the_waiting_changes_along(repo):
    _commit(repo, "app/main.py", "two")
    _commit(repo, "rmm/cmd/main.go", "two")
    _commit(repo, "tray/service/main.go", "two")
    assert _plan(repo, event="push") == ("v0.12.10", {"app", "tray", "rmm"})


def test_each_part_is_compared_with_the_release_that_last_carried_it(repo):
    _commit(repo, "tray/service/main.go", "two")
    _git(repo, "tag", "v0.12.10")
    _commit(repo, "app/main.py", "two")
    _git(repo, "tag", "v0.12.11")
    releases = [_release("v0.12.11", APP), _release("v0.12.10", TRAY), FIRST]
    assert _plan(repo, releases) == ("", set())
    _commit(repo, "app/main.py", "three")
    assert _plan(repo, releases) == ("v0.12.12", {"app"})


def test_a_release_whose_agent_builds_failed_is_made_good_by_the_next(repo):
    _commit(repo, "tray/service/main.go", "two")
    _git(repo, "tag", "v0.12.10")
    _commit(repo, "app/main.py", "two")
    releases = [_release("v0.12.10", APP | TRAY - {"myportal-tray.msi"}), FIRST]
    assert _plan(repo, releases) == ("v0.12.11", {"app", "tray"})


def test_drafts_and_prereleases_do_not_count(repo):
    _commit(repo, "tray/service/main.go", "two")
    _git(repo, "tag", "v0.13.0")
    releases = [
        _release("v0.14.0", ALL, draft=True),
        _release("v0.13.0", ALL, prerelease=True),
        FIRST,
    ]
    assert _plan(repo, releases) == ("v0.12.10", {"tray"})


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
    assert _plan(repo) == ("", set())


def test_a_reverted_tray_change_is_not_released(repo):
    _commit(repo, "tray/service/main.go", "two")
    _commit(repo, "tray/service/main.go", "one")
    assert _plan(repo) == ("", set())


@pytest.mark.parametrize("path", ["app/main.py", "rmm/cmd/main.go"])
def test_only_a_tray_change_is_released_by_a_merge(repo, path):
    _commit(repo, path, "two")
    assert _plan(repo, event="push")[0] == ""


def test_a_commit_already_released_is_not_released_again(repo):
    older = _commit(repo, "tray/service/main.go", "two")
    _commit(repo, "tray/service/main.go", "three")
    _git(repo, "tag", "v0.12.10")
    assert _plan(repo, [_release("v0.12.10", ALL), FIRST], sha=older)[0] == ""


def test_each_agent_can_be_rebuilt_unchanged(repo):
    assert _plan(repo, REBUILD_TRAY="true") == ("v0.12.10", {"tray"})
    assert _plan(repo, REBUILD_RMM="true") == ("v0.12.10", {"rmm"})


def test_a_release_published_by_hand_always_gets_a_docker_image(repo):
    # It becomes the latest release, which Docker hosts upgrade to.
    _git(repo, "tag", "v1.0.0")
    releases = [_release("v1.0.0", set()), FIRST]
    assert _plan(repo, releases, event="release", PUBLISHED_TAG="v1.0.0") == ("v1.0.0", {"app"})


def test_stops_without_a_version_to_count_from(repo):
    result, out = _run(repo, [_release("nightly", ALL)])
    assert result.returncode != 0
    assert out == {}


def test_stops_when_git_cannot_compare(repo):
    result, out = _run(repo, [_release("v0.12.99", ALL)])
    assert result.returncode != 0
    assert out == {}


def test_agent_files_match_what_is_signed():
    env = _load(WORKFLOWS / "sign-release.yml")["env"]
    assert set(env["TRAY_ASSETS"].split()) == TRAY
    assert set(env["RMM_ASSETS"].split()) == RMM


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
    assert set(called) == set(PART_OF_BUILD)
    for file, name in called.items():
        assert jobs[name]["if"] == f"needs.plan.outputs.{PART_OF_BUILD[file]} == 'true'"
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
    # Runs when only one agent was built and the other's jobs were skipped, but
    # not when a build failed or never got a runner (which counts as cancelled).
    assert jobs["sign"]["if"].split() == (
        "!cancelled() && !failure() && !contains(needs.*.result, 'cancelled')"
        " && needs.release.result == 'success'"
        " && (needs.plan.outputs.tray == 'true' || needs.plan.outputs.rmm == 'true')"
    ).split()
    assert "gh workflow run sign-release.yml" in str(jobs["sign"]["steps"])
    # The key stays behind the release-signing environment in sign-release.yml.
    assert "RELEASE_SIGNING_KEY" not in str(jobs)
    assert "environment" not in str(jobs)
    assert "secrets: inherit" not in WORKFLOW.read_text(encoding="utf-8")

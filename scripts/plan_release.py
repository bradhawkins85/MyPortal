#!/usr/bin/env python3
"""Decide what a MyPortal release has to build (.github/workflows/release.yml).

A release only carries the parts that changed since the last release that
carried them:

* ``app``  - the Docker image and ``myportal-docker.sh``
* ``tray`` - the tray app's installers and chat apps
* ``rmm``  - the RMM agent

What a release carries is read from its uploaded files, so a release whose
builds failed does not count and the next one builds that part again.

Writes ``tag`` (empty when there is nothing to release), ``app``, ``tray`` and
``rmm`` to ``$GITHUB_OUTPUT``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Any

APP_ASSETS = {"myportal-docker.sh"}
TRAY_ASSETS = {
    "myportal-tray.msi",
    "myportal-tray.pkg",
    "myportal-tray.dmg",
    "myportal-tray-linux.tar.gz",
    "myportal-tray-chat-windows.zip",
    "myportal-tray-chat-darwin-amd64.zip",
    "myportal-tray-chat-darwin-arm64.zip",
}
RMM_ASSETS = {
    "myportal-rmm-windows-amd64.exe",
    "myportal-rmm-windows-arm64.exe",
    "myportal-rmm-darwin-amd64",
    "myportal-rmm-darwin-arm64",
    "myportal-rmm-linux-amd64",
    "myportal-rmm-linux-arm64",
}

# Git pathspecs. Documentation, Go tests and the Windows build server's scripts
# are not part of what devices install.
TRAY_PATHS = ("tray", ":(exclude)tray/build-agent", ":(exclude)*.md", ":(exclude)*_test.go")
RMM_PATHS = ("rmm", ":(exclude)*.md", ":(exclude)*_test.go")
# Everything else is the portal, apart from files that alone are no reason to
# upgrade one. They still ship with the next image.
APP_PATHS = (
    ".",
    ":(exclude)tray",
    ":(exclude)rmm",
    ":(exclude).github",
    ":(exclude).claude",
    ":(exclude)changes",
    ":(exclude)docs",
    ":(exclude)wiki",
    ":(exclude)tests",
    ":(exclude)evals",
    ":(exclude,glob)*.md",
)

_VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")


def _version(tag: str) -> tuple[int, ...] | None:
    match = _VERSION.fullmatch(tag)
    return tuple(int(part) for part in match.groups()) if match else None


def _git(*args: str) -> int:
    """Run a git command that answers yes (0) or no (1)."""
    code = subprocess.run(["git", *args], stdout=subprocess.DEVNULL, check=False).returncode
    if code not in (0, 1):
        raise SystemExit(f"::error::git {args[0]} failed with exit code {code}.")
    return code


def published_releases(repo: str) -> list[dict[str, Any]]:
    """Full vMAJOR.MINOR.PATCH releases, newest version first."""
    releases: list[dict[str, Any]] = []
    for page in range(1, 11):
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/releases?per_page=100&page={page}"],
            check=True, capture_output=True, text=True,
        )
        batch = json.loads(result.stdout)
        releases.extend(batch)
        if len(batch) < 100:
            break
    full = [
        r for r in releases
        if not r.get("draft") and not r.get("prerelease") and _version(r["tag_name"])
    ]
    return sorted(full, key=lambda r: _version(r["tag_name"]) or (), reverse=True)


def last_carrying(releases: list[dict[str, Any]], assets: set[str]) -> str | None:
    """The newest release with every one of ``assets`` uploaded."""
    for release in releases:
        if assets <= {asset["name"] for asset in release.get("assets") or []}:
            return release["tag_name"]
    return None


def changed_since(tag: str | None, sha: str, paths: tuple[str, ...]) -> bool:
    if tag is None:
        return True
    if _git("merge-base", "--is-ancestor", sha, tag) == 0:
        return False
    return _git("diff", "--quiet", tag, sha, "--", *paths) == 1


def next_tag(latest: str) -> str:
    major, minor, patch = _version(latest) or (0, 0, 0)
    while True:
        patch += 1
        tag = f"v{major}.{minor}.{patch}"
        if _git("show-ref", "--verify", "--quiet", f"refs/tags/{tag}") == 1:
            return tag


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    sha = os.environ["GITHUB_SHA"]
    published_tag = os.environ.get("PUBLISHED_TAG", "")
    if published_tag and not _TAG.fullmatch(published_tag):
        raise SystemExit("::error::The release's tag has characters the builds do not accept.")

    releases = [r for r in published_releases(repo) if r["tag_name"] != published_tag]
    if not releases and not published_tag:
        raise SystemExit("::error::No vMAJOR.MINOR.PATCH release to count from. Publish the first one by hand.")

    carried = {
        "app": last_carrying(releases, APP_ASSETS),
        "tray": last_carrying(releases, TRAY_ASSETS),
        "rmm": last_carrying(releases, RMM_ASSETS),
    }
    build = {
        # A release published by hand becomes the one Docker hosts upgrade to,
        # so it always needs an image.
        "app": bool(published_tag) or changed_since(carried["app"], sha, APP_PATHS),
        "tray": os.environ.get("REBUILD_TRAY") == "true" or changed_since(carried["tray"], sha, TRAY_PATHS),
        "rmm": os.environ.get("REBUILD_RMM") == "true" or changed_since(carried["rmm"], sha, RMM_PATHS),
    }
    # A merge only releases by itself for the tray app. The rest waits for
    # that, or for someone to run the workflow.
    wanted = build["tray"] if os.environ.get("GITHUB_EVENT_NAME") == "push" else any(build.values())
    tag = published_tag
    if not tag and wanted:
        tag = next_tag(releases[0]["tag_name"])
    if not tag:
        build = dict.fromkeys(build, False)

    names = {"app": "Docker image", "tray": "Tray app", "rmm": "RMM agent"}
    plan = " ".join(
        f"{names[part]}: {'build' if build[part] else f'last built for {carried[part]}'}." for part in build
    )
    print(f"::notice::{tag or 'Nothing to release'}. {plan}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"tag={tag}\n")
        output.writelines(f"{part}={str(wanted).lower()}\n" for part, wanted in build.items())
    return 0


if __name__ == "__main__":
    sys.exit(main())

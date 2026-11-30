"""Regression checks for restoring cached ticket reply drafts and their options."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = REPO_ROOT / "app" / "templates" / "admin" / "ticket_detail.html"
SCRIPT = REPO_ROOT / "app" / "static" / "js" / "ticket_reply_cache.js"
HARNESS = REPO_ROOT / "tests" / "js" / "ticket_reply_cache_harness.js"

CACHED_OPTIONS = (
    "emailRequester",
    "emailWatchers",
    "isInternal",
    "isResolutionStep",
    "isNotResolutionStep",
    "minutesSpent",
    "labourTypeId",
    "isBillable",
)


def test_admin_reply_options_are_marked_for_caching():
    template = TEMPLATE.read_text(encoding="utf-8")
    form = template[template.index('id="ticket-reply-form"'):]
    form = form[: form.index("</form>")]
    tags = re.findall(r"<(?:input|select)\b[^>]*>", form, re.DOTALL)
    for name in CACHED_OPTIONS:
        matching = [tag for tag in tags if f'name="{name}"' in tag]
        assert matching, name
        assert all("data-ticket-reply-cache-field" in tag for tag in matching), name


def test_ticket_reply_cache_script_parses():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    result = subprocess.run([node, "--check", str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_load_previous_reply_restores_reply_options():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    probe = subprocess.run([node, "-e", "require('playwright')"], capture_output=True, text=True)
    if probe.returncode != 0:
        pytest.skip("playwright is not available to node")
    result = subprocess.run([node, str(HARNESS)], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    outcome = json.loads(result.stdout)
    assert outcome["buttonVisibleAfterReload"] is True
    # Toggling an option before loading must not discard the cached draft.
    assert outcome["buttonVisibleAfterToggle"] is True
    assert outcome["restoredBody"] == "Draft reply text"
    assert outcome["restoredFields"] == {
        "emailRequester": True,
        "emailWatchers": False,
        "isInternal": True,
        "isResolutionStep": False,
        "isNotResolutionStep": True,
        "minutesSpent": "25",
        "labourTypeId": "2",
        "isBillable": False,
    }

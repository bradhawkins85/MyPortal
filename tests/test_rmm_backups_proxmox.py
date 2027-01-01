"""The built-in Proxmox VE backup check, run against a stand-in pvesh and task logs as Proxmox writes them."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "app/services/rmm_builtin/backups_proxmox.sh"
pytestmark = pytest.mark.skipif(not (shutil.which("perl") and shutil.which("bash")), reason="needs Perl and Bash")
NODE = socket.gethostname().split(".")[0]
NIGHTLY = "--mode snapshot --storage nas --quiet 1 --all 1"
HOUR = 3600
DAY = 24 * HOUR


def stamp(moment):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(moment))


def iso(moment):
    return datetime.fromtimestamp(int(moment), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def backup(vmid, ended, *, error=None, warning=None, kind="qemu"):
    """One guest's part of a task log."""
    lines = [f"INFO: Starting Backup of VM {vmid} ({kind})", f"INFO: Backup started at {stamp(ended - 60)}", "INFO: status = running"]
    lines += [f"WARN: {warning}"] if warning else []
    lines += ([f"ERROR: Backup of VM {vmid} failed - {error}", f"INFO: Failed at {stamp(ended)}"] if error else
              [f"INFO: Finished Backup of VM {vmid} (00:01:00)", f"INFO: Backup finished at {stamp(ended)}"])
    return lines


class Host:
    """A Proxmox VE node in a folder."""

    def __init__(self, folder):
        self.folder, self.now = folder, int(time.time())
        self.guests = [self.guest(100, "DC01"), self.guest(101, "SQL01"), self.guest(200, "web", type="lxc")]
        self.jobs = [{"id": "backup-1", "enabled": 1, "storage": "nas", "all": 1, "schedule": "21:00"}]
        self.covers = {"backup-1": [100, 101, 200]}
        self.tasks, self.failing = [], {}

    def guest(self, vmid, name, node=NODE, type="qemu", **extra):
        return {"vmid": vmid, "name": name, "node": node, "type": type, "template": 0, **extra}

    def task(self, ago, *lines, command=NIGHTLY, status="OK", id="", running=False):
        start = self.now - ago
        upid = f"UPID:{NODE}:0000{len(self.tasks):04X}:00000000:{start:08X}:vzdump:{id}:root@pam:"
        folder = self.folder / "tasks" / upid.split(":")[4][-1]
        folder.mkdir(parents=True, exist_ok=True)
        head = [f"INFO: starting new backup job: vzdump {command}"] if command is not None else []
        end = [] if running else ["TASK OK" if status == "OK" else f"TASK ERROR: {status}"]
        (folder / upid).write_text("\n".join([*head, *lines, *end]) + "\n", encoding="utf-8")
        self.tasks.append({"upid": upid, "starttime": start, "id": id, "type": "vzdump", "node": NODE, "user": "root@pam",
                           **({} if running else {"endtime": start + 600, "status": status})})
        return start + 600

    def check(self):
        pve = self.folder / "pve"
        pve.mkdir(exist_ok=True)
        (pve / "pve-root-ca.pem").write_text("the cluster's certificate")
        answers = {"/cluster/resources": self.guests, "/cluster/backup": self.jobs, f"/nodes/{NODE}/tasks": self.tasks}
        known = {guest["vmid"]: guest for guest in self.guests}
        for job, vmids in self.covers.items():
            answers[f"/cluster/backup/{job}/included_volumes"] = {"children": [
                {"id": vmid, "name": known.get(vmid, {}).get("name"), "type": known.get(vmid, {"type": "unknown"})["type"]} for vmid in vmids]}
        for path, answer in answers.items():
            file = self.folder / "api" / path.strip("/").replace("/", "_")
            file.parent.mkdir(exist_ok=True)
            file.write_text(json.dumps(answer))
        for path in self.failing:
            (self.folder / "api" / path.strip("/").replace("/", "_")).unlink()
        tools = self.folder / "bin"
        tools.mkdir(exist_ok=True)
        (tools / "pvesh").write_text(f"""#!/usr/bin/env bash
[ "$1" = get ] && [ "$3 $4" = "--output-format json" ] || exit 2
path="${{2#/}}"
cat "{self.folder}/api/${{path//\\//_}}" 2>/dev/null || {{ echo "storage 'nas' does not exist" >&2; exit 255; }}
""")
        (tools / "pvesh").chmod(0o755)
        script = SCRIPT.read_text(encoding="utf-8").replace("/etc/pve", str(pve)).replace("/var/log/pve/tasks", str(self.folder / "tasks"))
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                                env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"})
        assert result.stderr == ""
        [line] = re.findall(r"^##myportal-backups=(.+)$", result.stdout, re.M) or pytest.fail(result.stdout)
        self.report = json.loads(gzip.decompress(base64.b64decode(line)))
        [self.product] = self.report["products"]
        return {job["name"]: job for job in self.report["jobs"]}


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_each_guest_has_its_own_result(host):
    host.task(30 * HOUR, *backup(101, host.now - 30 * HOUR))
    host.task(5 * HOUR, *backup(100, host.now - 5 * HOUR + 60), *backup(101, host.now - 4 * HOUR, error="VM 101 qmp command 'backup' failed - got timeout"),
              *backup(200, host.now - 3 * HOUR, kind="lxc", warning="unable to add notes - exit code 255"), status="job errors")
    found = host.check()
    assert host.product == {"key": "proxmox", "lists_all": True, "problem": None}
    assert found["DC01"] == {
        "product": "proxmox", "id": hashlib.sha256(b"the cluster's certificate").hexdigest() + "/100", "name": "DC01",
        "type": "Virtual machine 100", "enabled": True, "running": False, "moved": False,
        "run": {"ended": iso(host.now - 5 * HOUR + 60), "result": "success", "detail": ""}}
    assert found["SQL01"]["run"] == {"ended": iso(host.now - 4 * HOUR), "result": "failed", "detail": "VM 101 qmp command 'backup' failed - got timeout"}
    assert found["web"]["type"] == "Container 200"
    assert found["web"]["run"]["result"] == "warning" and "unable to add notes" in found["web"]["run"]["detail"]


def test_guests_no_job_covers(host):
    host.guests += [host.guest(300 + number, f"lab{number}") for number in range(12)]
    host.guests += [host.guest(400, "golden image", template=1), host.guest(401, "elsewhere", node="other")]
    host.covers["backup-1"] = [100, 101, 200, 999]
    found = host.check()
    assert set(found) == {"DC01", "SQL01", "web"} and found["DC01"]["run"] is None
    assert "Not in any backup job: lab0 (300)" in host.product["problem"] and "lab9 (309) and 2 more." in host.product["problem"]
    assert "golden" not in host.product["problem"] and "elsewhere" not in host.product["problem"]
    assert "no longer exist: 999." in host.product["problem"]


def test_no_jobs_at_all(host):
    host.jobs, host.covers = [], {}
    assert host.check() == {} and host.product == {"key": "proxmox", "lists_all": True, "problem": "No backup jobs are set up."}


def test_disabled_jobs_and_shared_names(host):
    host.guests[1]["name"] = "dc01"
    host.jobs.append({"id": "backup-2", "enabled": 0, "storage": "usb"})
    host.covers = {"backup-1": [100], "backup-2": [100, 101, 200]}
    found = host.check()
    assert {name: job["enabled"] for name, job in found.items()} == {"DC01 (100)": True, "dc01 (101)": False, "web": False}


@pytest.mark.parametrize("command, counts", [
    ("100 --storage nas --mode stop", True),  # Run now, or a backup to the same place
    ("100 --storage usb --mode stop", False),
    ("100 --storage usb --quiet 1", True),  # scheduled, by a job that has since changed
], ids=["same storage", "other storage", "scheduled"])
def test_backups_started_by_hand(host, command, counts):
    host.task(5 * HOUR, *backup(100, host.now - 5 * HOUR, error="no space left"), status="job errors")
    host.task(HOUR, *backup(100, host.now - HOUR), command=command, id="100")
    assert host.check()["DC01"]["run"]["result"] == ("success" if counts else "failed")


def test_a_backup_that_is_running(host):
    host.task(DAY, *backup(100, host.now - DAY), *backup(101, host.now - DAY + 60))
    host.task(600, *backup(100, host.now - 300), *backup(101, host.now)[:3], running=True)
    found = host.check()
    assert found["DC01"]["run"]["ended"] == iso(host.now - 300) and not found["DC01"]["running"]
    assert found["SQL01"]["run"]["ended"] == iso(host.now - DAY + 60) and found["SQL01"]["running"]


def test_a_job_that_stops_early_fails_the_guests_it_didnt_reach(host):
    host.task(DAY, *backup(100, host.now - DAY), *backup(101, host.now - DAY), *backup(200, host.now - DAY))
    ended = host.task(2 * HOUR, *backup(100, host.now - 2 * HOUR), *backup(101, host.now)[:3], status="unexpected status")
    found = host.check()
    assert found["DC01"]["run"]["result"] == "success"
    assert found["SQL01"]["run"] == {"ended": iso(ended), "result": "failed", "detail": "The backup stopped before it finished: unexpected status"}
    assert found["web"]["run"] == {"ended": iso(ended), "result": "failed", "detail": "The backup job stopped before this backup: unexpected status"}


STORAGE = "could not get storage information for 'nas': storage 'nas' is not online"


def test_a_job_that_fails_before_any_guest(host):
    """Proxmox stops before its first log line when the storage is offline."""
    host.jobs.append({"id": "backup-2", "enabled": 1, "storage": "usb"})
    host.covers = {"backup-1": [100, 101], "backup-2": [200]}
    host.task(DAY, *backup(100, host.now - DAY), *backup(101, host.now - DAY), *backup(200, host.now - DAY))
    host.task(2 * HOUR, command=None, status=STORAGE)
    found = host.check()
    assert found["DC01"]["run"]["result"] == found["SQL01"]["run"]["result"] == "failed"
    assert "is not online" in found["DC01"]["run"]["detail"] and found["web"]["run"]["result"] == "success"

    host.jobs[1]["storage"] = "nas"  # either job could be the one that failed
    found = host.check()
    assert {job["run"]["result"] for job in found.values()} == {"success"}
    assert "A backup task stopped early at" in host.product["problem"] and "is not online" in host.product["problem"]


def test_a_guest_that_moved_after_its_backup(host):
    host.guests[0]["node"] = host.guests[1]["node"] = "other"
    host.task(5 * DAY, *backup(101, host.now - 5 * DAY))
    host.task(HOUR, *backup(100, host.now - HOUR))
    found = host.check()
    assert set(found) == {"DC01", "web"}
    assert found["DC01"]["moved"] and found["DC01"]["run"]["result"] == "success" and not found["web"]["moved"]


@pytest.mark.parametrize("path, text", [
    ("/cluster/resources", "The backups couldn't be read: storage 'nas' does not exist"),
    ("/cluster/backup/backup-1/included_volumes", "Couldn't read which virtual machines the backup job backup-1 covers"),
], ids=["guests", "one job"])
def test_a_host_that_cant_be_read(host, path, text):
    host.failing = [path]
    assert host.check() == {} and host.product["lists_all"] is False and text in host.product["problem"]


def test_another_linux_device(host):
    script = SCRIPT.read_text(encoding="utf-8").replace("/etc/pve", str(host.folder / "missing"))
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and "isn't a Proxmox VE host" in result.stdout

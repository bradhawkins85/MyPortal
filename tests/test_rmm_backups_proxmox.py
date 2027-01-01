"""The built-in Proxmox backup check, run against stand-in tools and task logs as Proxmox writes them."""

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


def backup(vmid, ended, *, error=None, warning=None, kind="qemu", archive=None):
    """One guest's part of a task log."""
    lines = [f"INFO: Starting Backup of VM {vmid} ({kind})", f"INFO: Backup started at {stamp(ended - 60)}", "INFO: status = running"]
    lines += [f"INFO: creating Proxmox Backup Server archive '{archive}'"] if archive else []
    lines += [f"WARN: {warning}"] if warning else []
    lines += ([f"ERROR: Backup of VM {vmid} failed - {error}", f"INFO: Failed at {stamp(ended)}"] if error else
              [f"INFO: Finished Backup of VM {vmid} (00:01:00)", f"INFO: Backup finished at {stamp(ended)}"])
    return lines


class BackupServer:
    """What Proxmox Backup Server's API answers, as in version 3.2 and later."""

    def __init__(self, host):
        self.host, self.now, self.directions = host, host.now, True
        self.sync, self.verify, self.gc, self.tasks = [], [], [self.job(store="main", schedule="daily")], []
        self.datastores = [{"store": "main"}]

    def job(self, *, ago=HOUR, state="OK", **extra):
        return {**({"last-run-endtime": self.now - ago, "last-run-state": state} if state else {}), **extra}

    def received(self, group, ago, *, ns="", store="main", status="OK", type="backup", running=False):
        """A backup a client sent, and its snapshot's name."""
        start = self.now - ago
        pstart = 4000 + len(self.tasks)
        upid = f"UPID:pbs:00000A1B:{pstart:08X}:0000000C:{start:08X}:{type}:{store}\\x3a{group.replace('/', '-')}:backup@pbs:"
        folder = self.host.folder / "pbs-tasks" / f"{pstart % 256:02X}"
        folder.mkdir(parents=True, exist_ok=True)
        path = "".join(f"ns/{part}/" for part in ns.split("/") if part) + f"{group}/{iso(start)}"
        (folder / upid).write_text(f"2027-01-01T00:00:00+00:00: starting new {type} on datastore '{store}' from ::ffff:10.0.0.5: \"{path}\"\n"
                                   "2027-01-01T00:00:00+00:00: GET /previous: 400 Bad Request: no valid previous backup\n")
        self.tasks.append({"upid": upid, "starttime": start, "pstart": pstart, "worker_type": type, "worker_id": f"{store}:{group}",
                           "node": "pbs", "user": "backup@pbs", **({} if running else {"endtime": start + 60, "status": status})})
        return f"{store}|{ns}|{group}/{iso(start)}"

    def answers(self):
        return {"/admin/sync": self.sync, "/admin/verify": self.verify, "/admin/gc": self.gc, "/admin/datastore": self.datastores,
                "/nodes/localhost/tasks": self.tasks}


class Host:
    """A Proxmox VE node in a folder."""

    def __init__(self, folder):
        self.folder, self.now = folder, int(time.time())
        self.guests = [self.guest(100, "DC01"), self.guest(101, "SQL01"), self.guest(200, "web", type="lxc")]
        self.jobs = [{"id": "backup-1", "enabled": 1, "storage": "nas", "all": 1, "schedule": "21:00"}]
        self.covers = {"backup-1": [100, 101, 200]}
        self.tasks, self.failing, self.storages, self.pve, self.pbs = [], {}, [], True, None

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

    def tool(self, name, text):
        file = self.folder / "bin" / name
        file.write_text("#!/usr/bin/env bash\n" + text)
        file.chmod(0o755)

    def check(self):
        pve = self.folder / "pve"
        if self.pve:
            pve.mkdir(exist_ok=True)
            (pve / "pve-root-ca.pem").write_text("the cluster's certificate")
        answers = {"/storage": self.storages, "/cluster/resources": self.guests, "/cluster/backup": self.jobs, f"/nodes/{NODE}/tasks": self.tasks}
        known = {guest["vmid"]: guest for guest in self.guests}
        for job, vmids in self.covers.items():
            answers[f"/cluster/backup/{job}/included_volumes"] = {"children": [
                {"id": vmid, "name": known.get(vmid, {}).get("name"), "type": known.get(vmid, {"type": "unknown"})["type"]} for vmid in vmids]}
        answers.update(self.pbs.answers() if self.pbs else {})
        for path, answer in answers.items():
            file = self.folder / "api" / path.strip("/").replace("/", "_")
            file.parent.mkdir(exist_ok=True)
            file.write_text(json.dumps(answer))
        for path in self.failing:
            (self.folder / "api" / path.strip("/").replace("/", "_")).unlink()
        tools = self.folder / "bin"
        tools.mkdir(exist_ok=True)
        answer = f"""path="${{path#/}}"
cat "{self.folder}/api/${{path//\\//_}}" 2>/dev/null || {{ echo "storage 'nas' does not exist" >&2; exit 255; }}
"""
        self.tool("pvesh", '[ "$1" = get ] && [ "$3 $4" = "--output-format json" ] || exit 2\npath="$2"\n' + answer)
        if self.pbs:
            self.tool("proxmox-backup-debug", '[ "$1 $2 $4 $5" = "api get --output-format json" ] || exit 2\npath="$3"\n'
                      + ("" if self.pbs.directions else '[[ "$*" = *--sync-direction* ]] && { echo "parameter verification failed" >&2; exit 255; }\n')
                      + answer)
        script = SCRIPT.read_text(encoding="utf-8").replace("/etc/pve", str(pve)).replace("/var/log/pve/tasks", str(self.folder / "tasks"))
        script = script.replace("/usr/sbin/", f"{tools}/").replace("/var/log/proxmox-backup/tasks", str(self.folder / "pbs-tasks"))
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                                env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"})
        assert result.stderr == ""
        [line] = re.findall(r"^##myportal-backups=(.+)$", result.stdout, re.M) or pytest.fail(result.stdout)
        self.report = json.loads(gzip.decompress(base64.b64decode(line)))
        self.products = {product["key"]: product for product in self.report["products"]}
        self.product = self.products.get("proxmox")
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
        "run": {"ended": iso(host.now - 5 * HOUR + 60), "result": "success", "detail": ""}, "snapshots": []}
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
    assert result.returncode == 0 and "isn't a Proxmox host" in result.stdout


# --------------------------------------------------------------------------- #
# Proxmox Backup Server
# --------------------------------------------------------------------------- #


@pytest.fixture
def server(host):
    host.pve, host.pbs = False, BackupServer(host)
    return host.pbs


def test_a_backup_names_its_snapshot_on_the_backup_server(host):
    host.storages = [{"storage": "nas", "type": "pbs", "datastore": "main", "namespace": "branch/sydney"}, {"storage": "usb", "type": "dir"}]
    host.task(HOUR, *backup(100, host.now - HOUR, archive="vm/100/2026-12-31T21:00:03Z"), *backup(101, host.now - HOUR),
              *backup(200, host.now - HOUR, kind="lxc", archive="ct/200/2026-12-31T21:04:09Z", warning="minor"))
    found = host.check()
    assert {name: job["snapshots"] for name, job in found.items()} == {
        "DC01": ["main|branch/sydney|vm/100/2026-12-31T21:00:03Z"], "SQL01": [], "web": ["main|branch/sydney|ct/200/2026-12-31T21:04:09Z"]}

    # A later backup to other storage doesn't hide it, and a failed one made no snapshot.
    host.task(1200, *backup(100, host.now - 1200), *backup(101, host.now - 1200, archive="vm/101/2026-12-31T22:00:00Z", error="timeout"),
              command="--storage usb --quiet 1 --all 1", status="job errors")
    found = host.check()
    assert found["DC01"]["snapshots"] == ["main|branch/sydney|vm/100/2026-12-31T21:00:03Z"] and found["SQL01"]["snapshots"] == []
    host.failing = ["/storage"]
    assert host.check()["DC01"] == {**found["DC01"], "snapshots": []}


def test_server_jobs(host, server):
    server.sync = [server.job(id="offsite", store="main", remote="dr", **{"remote-store": "copy", "sync-direction": "push"}, schedule="hourly",
                              state="sync failed with some errors."),
                   server.job(id="s-0a1b2c3d-4e5f", store="main", ns="branch", remote="hq", **{"remote-store": "big"}, schedule="sat 18:15", state="WARNINGS: 2"),
                   server.job(id="running", store="main", schedule="daily", state=None, **{"remote-store": "b", "last-run-upid": "UPID:pbs:1"})]
    server.verify = [server.job(id="v-0a1b2c3d-4e5f", store="main", schedule="weekly", state="unknown"), server.job(id="by hand", store="main", state=None)]
    found = host.check()
    assert found["Sync offsite"] == {
        "product": "pbs", "id": "sync/offsite", "name": "Sync offsite", "type": "Sends main to dr:copy", "schedule": "hourly", "enabled": True,
        "running": False, "run": {"ended": iso(host.now - HOUR), "result": "failed", "detail": "sync failed with some errors."}}
    weekly = found["Sync hq:big to main/branch"]
    assert (weekly["type"], weekly["run"]["result"], weekly["run"]["detail"]) == ("Copies hq:big to main/branch", "warning", "Finished with 2 warnings.")
    assert found["Sync running"]["running"] and found["Sync running"]["run"] is None
    assert found["Verify main"]["run"]["detail"] == "It stopped without a result." and found["Verify main"]["run"]["result"] == "failed"
    assert found["Verify by hand"]["enabled"] is False
    assert found["Garbage collection main"]["id"] == "gc/main" and found["Garbage collection main"]["run"]["detail"] == "Finished successfully."
    assert host.products == {"pbs": {"key": "pbs", "lists_all": True, "problem": "No schedule is set for Verify by hand."},
                             "pbs_backup": {"key": "pbs_backup", "lists_all": False, "problem": None}}


def test_an_older_server_without_push_jobs(host, server):
    server.directions, server.sync = False, [server.job(id="offsite", store="main", remote="dr", **{"remote-store": "copy"}, schedule="daily")]
    assert host.check()["Sync offsite"]["type"] == "Copies dr:copy to main" and host.products["pbs"]["lists_all"]


def test_an_offline_datastore_or_unreadable_jobs(host, server):
    server.datastores.append({"store": "usb"})
    assert set(host.check()) == {"Garbage collection main"}
    assert host.products["pbs"]["lists_all"] is False and "Datastore usb can't be read" in host.products["pbs"]["problem"]
    host.failing = ["/admin/verify", "/nodes/localhost/tasks"]
    assert set(host.check()) == {"Garbage collection main"}
    assert "Couldn't read the verify jobs: storage" in host.products["pbs"]["problem"]
    assert "received backups couldn't be read" in host.products["pbs_backup"]["problem"]


def test_received_backups(host, server):
    newest = server.received("vm/100", 2 * HOUR)
    older = server.received("vm/100", DAY)
    server.received("vm/100", HOUR, status="backup ended but finish failed")
    other = server.received("vm/100", 3 * HOUR, ns="a/ns/b")
    server.received("host/web01", 4 * HOUR)
    server.received("host/web01", 60, running=True)
    server.received("ct/200", 60, running=True)
    server.received("host/benchmark", HOUR, type="benchmark")
    found = host.check()
    assert set(found) == {"Garbage collection main", "VM 100 (main)", "VM 100 (main/a/ns/b)", "web01"}
    assert found["VM 100 (main)"] == {
        "product": "pbs_backup", "id": "main//vm/100", "name": "VM 100 (main)", "type": "Virtual machine in main", "running": False, "place": "main",
        "run": {"ended": iso(host.now - HOUR + 60), "result": "failed", "detail": "backup ended but finish failed"},
        "since": iso(host.now - DAY + 60), "snapshots": [newest, older]}
    assert found["VM 100 (main/a/ns/b)"]["snapshots"] == [other]
    assert found["web01"]["running"] and found["web01"]["type"] == "Host in main"


def test_one_device_that_is_both(host):
    host.pbs = BackupServer(host)
    host.failing = ["/cluster/resources"]
    assert set(host.check()) == {"Garbage collection main"}
    assert host.product["lists_all"] is False and host.products["pbs"]["lists_all"] is True
    host.failing = []
    assert {"DC01", "Garbage collection main"} <= set(host.check())

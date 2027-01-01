"""Proxmox Backup Server: its jobs, and received backups linked to the virtual machines that made them."""

from __future__ import annotations

from datetime import timedelta

import pytest
from jinja2 import Environment, FileSystemLoader

from app.repositories import backup_jobs as jobs_repo
from app.repositories import rmm as rmm_repo
from app.repositories import rmm_backups as repo
from app.services import backup_jobs
from app.services import rmm_backup_servers as servers
from app.services import rmm_backups as service
from tests.test_rmm_backups import ROOT, ago, backup_routes, day, guest, handlers, job, names, nodes, pages, portal, request  # noqa: F401 - fixtures
from tests.test_rmm_scripts import anyio_backend, sqlite_db  # noqa: F401 - fixtures

pytestmark = pytest.mark.anyio


@pytest.fixture
async def hosts(portal, nodes):  # noqa: F811
    """A Proxmox VE host and a Proxmox Backup Server in one company."""
    await portal.db.execute("UPDATE rmm_agents SET hostname = 'PBS01' WHERE id = %s", (nodes[1]["id"],))
    return nodes[0], await rmm_repo.get_agent(int(nodes[1]["id"]))


def snapshot(vmid=100, when="2026-12-31T21:00:03Z", place="main|"):
    return f"{place}|vm/{vmid}/{when}"


def received(portal, vmid=100, *snapshots, hours=3, since=None, place="main", **extra):  # noqa: F811
    return job(f"VM {vmid}", "pbs_backup", id=f"{place}//vm/{vmid}", ended=ago(portal, hours=hours), place=place,
               since=since or ago(portal, hours=hours), snapshots=list(snapshots), **extra)


async def on_server(portal, server, *jobs):  # noqa: F811
    return await portal.report(*jobs, products={"pbs_backup": False}, on=server)


async def test_a_vm_is_listed_once(portal, hosts):  # noqa: F811
    host, server = hosts
    await portal.report(guest(ended=ago(portal, hours=3), snapshots=[snapshot()]), on=host)
    await on_server(portal, server, received(portal, 100, snapshot(when="2027-01-01T00:00:00Z"), snapshot()), received(portal, 101, snapshot(101)))
    assert await names() == ["PBS01: VM 101", "PVE01: DC01"]
    found = (await jobs_repo.list_jobs())[1]
    assert service.describe(found)["stored_on"] == "PBS01, datastore main"

    # Still the same backup when its host has stopped reporting, and when the server says it failed.
    await portal.db.execute("DELETE FROM backup_job_snapshots", ())
    await on_server(portal, server, received(portal, 100, snapshot(when="2027-01-05T21:00:00Z"), result="failed"))
    assert await names() == ["PBS01: VM 101", "PVE01: DC01"]
    assert (await jobs_repo.get_job(found["id"]))["source"]["last_result"] == "pass"

    # Without the virtual machine's job, the server's word is all there is.
    await jobs_repo.delete_job(found["id"])
    await on_server(portal, server, received(portal, 100, snapshot()))
    assert await names() == ["PBS01: VM 100", "PBS01: VM 101"]


async def test_the_host_has_time_to_report_first(portal, hosts):  # noqa: F811
    await on_server(portal, hosts[1], received(portal, 100, snapshot(), hours=1))
    assert await names() == []
    await on_server(portal, hosts[1], received(portal, 100, snapshot(), hours=0, since=ago(portal, hours=2)))
    assert await names() == ["PBS01: VM 100"]


async def test_two_servers_hold_the_same_vm(portal, hosts):  # noqa: F811
    offsite = snapshot(when="2026-12-31T23:00:00Z", place="offsite|branch")
    await portal.report(guest(ended=ago(portal, hours=3), snapshots=[snapshot(), offsite]), on=hosts[0])
    await on_server(portal, hosts[1], received(portal, 100, snapshot()), received(portal, 100, offsite, place="offsite/branch"))
    [found] = await jobs_repo.list_jobs()
    assert found["source"]["stored_on"] == "PBS01, datastore main; PBS01, datastore offsite/branch"


async def test_pages_say_where_a_backup_is_stored(portal, hosts, pages):  # noqa: F811
    await portal.report(guest(ended=ago(portal, hours=3), snapshots=[snapshot()]), on=hosts[0])
    await on_server(portal, hosts[1], received(portal, 100, snapshot()))
    assert "Stored on PBS01, datastore main" in (await handlers.admin_backup_jobs_page(request())).body.decode()
    section = await backup_routes.asset_backups_context(1, 10, can_run=True)
    environment = Environment(loader=FileSystemLoader(ROOT / "app" / "templates"), autoescape=True)
    assert "Stored on PBS01, datastore main" in environment.get_template("rmm/_asset_backups.html").render(
        rmm={"backups": section}, asset={"id": 10}, csrf_token="t")


@pytest.mark.parametrize("older", ["server", "host"])
async def test_an_entry_that_turns_out_to_be_a_vm(portal, hosts, older):  # noqa: F811
    """The older one stays, with both histories."""
    host, server = hosts
    steps = [lambda: on_server(portal, server, received(portal, 100, snapshot(when="2026-12-25T21:00:00Z"), hours=30)),
             lambda: portal.report(guest(ended=ago(portal, hours=3)), on=host)]
    for step in steps if older == "server" else reversed(steps):
        await step()
    first, second = sorted(await jobs_repo.list_jobs(), key=lambda item: item["id"])
    await backup_jobs.update_job(first["id"], alert_no_success_days=12)
    await portal.report(guest(ended=ago(portal, hours=2), snapshots=[snapshot()]), on=host)
    await on_server(portal, server, received(portal, 100, snapshot()))
    [kept] = await jobs_repo.list_jobs()
    assert (kept["id"], kept["name"], kept["alert_no_success_days"]) == (first["id"], "PVE01: DC01", 12)
    assert (kept["source"]["product"], kept["source"]["stored_on"]) == ("proxmox", "PBS01, datastore main")
    assert {day(ago(portal, hours=30)), day(ago(portal, hours=2))} <= set(await portal.events(kept["id"]))
    assert portal.audit.await_args.kwargs["action"] == "backup_job.combine"

    await portal.report(guest(ended=ago(portal, hours=1), result="failed", snapshots=[snapshot()]), on=host)
    await on_server(portal, server, received(portal, 100, snapshot()))
    [kept] = await jobs_repo.list_jobs()
    assert kept["id"] == first["id"] and kept["source"]["last_result"] == "fail"


async def test_a_server_shared_by_companies(portal, hosts):  # noqa: F811
    host, server = hosts
    await portal.db.execute("UPDATE rmm_agents SET company_id = 2 WHERE id = %s", (server["id"],))
    server = await rmm_repo.get_agent(int(server["id"]))
    await on_server(portal, server, received(portal, 100, snapshot(when="2026-12-25T21:00:00Z")))
    await portal.report(guest(ended=ago(portal, hours=3), snapshots=[snapshot()]), on=host)
    await on_server(portal, server, received(portal, 100, snapshot()))
    ours, theirs = sorted(await jobs_repo.list_jobs(), key=lambda item: item["company_id"])
    assert (ours["name"], ours["is_active"], ours["source"]["stored_on"]) == ("PVE01: DC01", True, "Proxmox Backup Server")
    # Nothing is deleted or moved in the server's company.
    assert (theirs["name"], theirs["company_id"], theirs["is_active"]) == ("PBS01: VM 100", 2, False)
    assert "now reports this backup" in theirs["description"] and "DC01" not in str(theirs)
    await backup_jobs.update_job(theirs["id"], is_active=True)
    await on_server(portal, server, received(portal, 100, snapshot(), hours=1, result="failed"))
    theirs = await jobs_repo.get_job(theirs["id"])
    assert theirs["is_active"] and theirs["source"]["last_result"] == "fail"  # an admin can have both


async def test_an_unclear_match_is_left_alone(portal, hosts, sqlite_db):  # noqa: F811
    """Two clusters backed up their VM 100 in the same second, to datastores with the same name."""
    host, server = hosts
    await portal.report(guest(ended=ago(portal, hours=3), snapshots=[snapshot()]),
                        {**guest(name="OTHER", ended=ago(portal, hours=3), snapshots=[snapshot()]), "id": "branch/100"}, on=host)
    await on_server(portal, server, received(portal, 100, snapshot()))
    jobs = await jobs_repo.list_jobs()
    assert [item["source"]["stored_on"] for item in jobs] == [None, None]
    # In another company, the one that shares the server's company is meant.
    await portal.db.execute("UPDATE backup_jobs SET company_id = 2 WHERE id = %s", (jobs[1]["id"],))
    await on_server(portal, server, received(portal, 100, snapshot()))
    assert [item["source"]["stored_on"] for item in await jobs_repo.list_jobs(company_id=1)] == ["PBS01, datastore main"]


@pytest.mark.parametrize("schedule, gap", [
    ("daily", 1), ("hourly", 1), ("*:0/30", 1), ("21:00", 1), ("02,14:30", 1), ("*-*-* 03:00", 1), ("weekly", 7), ("sat 18:15", 7),
    ("mon..fri 01:00", 3), ("mon,thu 01:00", 4), ("sun,mon,tue,wed,thu,fri,sat 01:00", 1), ("fri..mon", 4), ("saturday", 7),
    ("monthly", 31), ("*-*-1 02:00", 31), ("*-1,15", 31), ("*-01-01", 366), ("quarterly", 92), ("yearly", 366), ("nonsense", 1),
])
def test_days_between_runs(schedule, gap):
    assert servers.longest_gap(schedule) == gap


async def test_server_jobs_and_their_tickets(portal, hosts):  # noqa: F811
    server = hosts[1]
    found = [job("Sync offsite", "pbs", id="sync/offsite", ended=ago(portal, hours=2), schedule="daily"),
             job("Garbage collection main", "pbs", id="gc/main", ended=ago(portal, days=4), schedule="sat 18:15"),
             job("Verify main", "pbs", id="verify/main", enabled=False, schedule=None)]
    await portal.report(*found, products={"pbs": True}, on=server)
    jobs = {item["source"]["job_name"]: item for item in await jobs_repo.list_jobs()}
    assert {name: (item["is_active"], item["alert_no_success_days"]) for name, item in jobs.items()} == {
        "Garbage collection main": (True, 9), "Sync offsite": (True, 3), "Verify main": (False, 3)}
    assert service.describe(jobs["Sync offsite"])["product"] == "Proxmox Backup Server"
    await service.save_settings(enabled=True, alert_no_success_days=None, user_id=None)
    await portal.report(*found, job("Sync new", "pbs", id="sync/new", schedule="weekly"), products={"pbs": True}, on=server)
    assert {item["source"]["job_name"]: item["alert_no_success_days"] for item in await jobs_repo.list_jobs()}["Sync new"] is None
    await portal.report(*found[:1], products={"pbs": True}, on=server)
    gone = {item["source"]["job_name"] for item in await jobs_repo.list_jobs() if item["source"]["missing_since"]}
    assert gone == {"Garbage collection main", "Verify main", "Sync new"}


async def test_which_devices_are_backup_servers(portal, nodes):  # noqa: F811
    await portal.db.execute("UPDATE rmm_device_inventory SET details_json = '{}'", ())
    assert await repo.list_devices() == []
    for agent, package in zip(nodes, ("proxmox-backup-client", "proxmox-backup-server")):
        await portal.db.execute("INSERT INTO rmm_device_software (agent_id, name) VALUES (%s, %s)", (agent["id"], package))
    assert [item["id"] for item in await repo.list_devices()] == [nodes[1]["id"]]
    assert (await service.for_device(nodes[1]))["jobs"] == [] and await service.for_device(nodes[0]) is None
    assert await service.queue_scan(nodes[1])


def test_grace_is_longer_than_a_check():
    assert servers.GRACE >= service.SCAN_INTERVAL + timedelta(minutes=30)

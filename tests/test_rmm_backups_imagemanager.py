"""The built-in backup check's ImageManager reader, run on a stand-in database laid out like version 7.9's."""

from __future__ import annotations

import base64
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_rmm_backups_script import POWERSHELL, SCRIPT, by_name, needs_powershell, run

UTC = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
# The checks run ten hours ahead of UTC, where CreateTime (UTC) and the other times (local) differ.
LOCAL = UTC + timedelta(hours=10)

QUERY = """
import json, sqlite3, sys
cursor = sqlite3.connect(sys.argv[1]).execute(sys.argv[2])
print(json.dumps({"columns": [column[0] for column in cursor.description], "rows": cursor.fetchall()}))
"""
# Stands in for the 32-bit Access driver, running the same SQL.
DRIVER = r"""
class FakeCommand {
    [string]$CommandText
    [object] ExecuteReader() {
        $answer = & '%(python)s' '%(query)s' '%(database)s' $this.CommandText 2>&1
        if ($LASTEXITCODE) { throw "$($answer | Select-Object -Last 1)" }
        $answer = $answer | ConvertFrom-Json
        $table = [Data.DataTable]::new()
        foreach ($column in $answer.columns) { $null = $table.Columns.Add($column, [object]) }
        foreach ($row in $answer.rows) { $null = $table.Rows.Add([object[]]@($row | ForEach-Object { if ($null -eq $_) { [DBNull]::Value } else { $_ } })) }
        return $table.CreateDataReader()
    }
}
class FakeDatabase {
    Open() { if ('%(locked)s') { throw '%(locked)s' } }
    Close() { }
    [object] CreateCommand() { return [FakeCommand]::new() }
    [object] GetSchema([string]$Collection) {
        $reader = $this.Query("SELECT name AS TABLE_NAME FROM sqlite_master WHERE type = 'table'")
        return @(while ($reader.Read()) { [pscustomobject]@{ TABLE_NAME = $reader.GetValue(0) } })
    }
    [object] Query([string]$Sql) { $command = [FakeCommand]::new(); $command.CommandText = $Sql; return $command.ExecuteReader() }
}
function New-Object {
    param([string]$TypeName, [object[]]$ArgumentList)
    if ($TypeName -like '*OleDbConnection') { return [FakeDatabase]::new() }
    return , (Microsoft.PowerShell.Utility\New-Object $TypeName -ArgumentList $ArgumentList)
}
function Get-ItemProperty { param($LiteralPath, $Name, $ErrorAction) }
function Get-Service { param($ErrorAction) [pscustomobject]@{ Name = 'StorageCraft ImageManager'; DisplayName = 'StorageCraft ImageManager'; Status = '%(status)s' } }
"""


class ImageManager:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.folder = tmp_path / "StorageCraft" / "ImageManager"
        self.folder.mkdir(parents=True)
        self.path = self.folder / "ImageManager.mdb"
        self.db = sqlite3.connect(self.path)
        self.db.execute("CREATE TABLE WatchPaths ([Path] TEXT, [Index] INTEGER)")
        self.db.execute("CREATE TABLE TargetPaths ([Path] TEXT, [Index] INTEGER)")

    def watch(self, index, path, *, machines=("SQL01",), sets=("s1",)):
        self.db.execute("INSERT INTO WatchPaths VALUES (?, ?)", (path, index))
        self.db.execute(f"CREATE TABLE w{index}Files (Name TEXT, CreateTime TEXT, SyncTime TEXT, LastVerified TEXT, "
                        "VerifyStatus INTEGER, VerifyFailed TEXT)")
        self.db.execute(f"CREATE TABLE w{index}Sets (Machine TEXT, SetGuid TEXT)")
        for number, set_guid in enumerate(sets):
            self.db.execute(f"INSERT INTO w{index}Sets VALUES (?, ?)", (machines[number % len(machines)], set_guid))
        for machine in machines[len(sets):]:
            self.db.execute(f"INSERT INTO w{index}Sets VALUES (?, 'other')", (machine,))

    def image(self, index, name="C_VOL-b001-i001.spi", *, age=1, status=1, checked=None):
        """An image created ``age`` hours ago, last verified ``checked`` hours ago."""
        created = timedelta(hours=age)
        verified = None if status == 0 else (LOCAL - timedelta(hours=age if checked is None else checked)).isoformat()
        self.db.execute(f"INSERT INTO w{index}Files VALUES (?, ?, ?, ?, ?, ?)", (
            name, (UTC - created).isoformat(), (LOCAL - created).isoformat(), verified, status, verified if status == -1 else None))

    def target(self, index, path, kind="ftp"):
        self.db.execute("INSERT INTO TargetPaths VALUES (?, ?)", (path, index))
        self.db.execute(f"CREATE TABLE {kind}{index}Queue (Name TEXT, CreateTime TEXT, SetGuid TEXT)")
        self.db.execute(f"CREATE TABLE {kind}{index}Sent (Name TEXT, CreateTime TEXT, SetGuid TEXT, Sent TEXT)")

    def sent(self, table, *, age=1, sent=None, set_guid="s1"):
        self.db.execute(f"INSERT INTO {table}Sent VALUES ('sent.spi', ?, ?, ?)", (
            (UTC - timedelta(hours=age)).isoformat(), set_guid, (LOCAL - timedelta(hours=age if sent is None else sent)).isoformat()))

    def queued(self, table, name="queued.spi", *, age=1, set_guid="s1"):
        self.db.execute(f"INSERT INTO {table}Queue VALUES (?, ?, ?)", (name, (UTC - timedelta(hours=age)).isoformat(), set_guid))

    def driver(self, *, status="Running", locked=""):
        query = self.tmp_path / "query.py"
        query.write_text(QUERY)
        return DRIVER % {"python": sys.executable, "query": query, "database": self.path, "status": status, "locked": locked}

    def check(self, monkeypatch, **driver):
        self.db.commit()
        monkeypatch.setenv("ProgramFiles(x86)", str(self.tmp_path))
        monkeypatch.setenv("TZ", "Etc/GMT-10")
        payload, _result = run(self.tmp_path, extra=self.driver(**driver))
        return payload


@pytest.fixture
def manager(tmp_path):
    return ImageManager(tmp_path)


def outcome(job):
    return job["run"] and job["run"]["result"]


@needs_powershell
def test_a_healthy_server(manager, monkeypatch):
    manager.watch(43, r"\\nas\backup\servers\sql01")
    manager.image(43, age=1)
    manager.image(43, "older.spi", age=300, checked=10)
    manager.target(41, "203.0.113.10/servers/sql01")
    manager.sent("ftp41")
    payload = manager.check(monkeypatch)
    assert payload["products"] == [{"key": "imagemanager", "lists_all": True, "problem": None}]
    jobs = by_name(payload)
    assert {name: (job["type"], outcome(job)) for name, job in jobs.items()} == {
        "Verify SQL01": ("Verification", "success"), "Replicate SQL01 to 203.0.113.10": ("FTP replication", "success")}
    verify = jobs["Verify SQL01"]
    assert verify["run"]["detail"].startswith("Every image is verified (2).") and verify["enabled"] and not verify["running"]
    # A state counts for the time of the check, not for the time of the newest image.
    assert abs(datetime.fromisoformat(verify["run"]["ended"].rstrip("Z")) - datetime.now(timezone.utc).replace(tzinfo=None)) < timedelta(minutes=5)
    assert len({job["id"] for job in payload["jobs"]}) == 2


@needs_powershell
@pytest.mark.parametrize("images,result,detail", [
    ([{"age": 1}, {"name": "bad.spi", "age": 50, "status": -1}], "failed", "1 image failed verification: bad.spi."),
    ([{"age": 1}, {"name": "slow.spi", "age": 25, "status": 0}], "warning", "1 image has waited over 24 hours to be verified: slow.spi."),
    # Status 2's meaning isn't known, so it isn't taken as verified.
    ([{"age": 1}, {"name": "odd.spi", "age": 25, "status": 2}], "warning", "odd.spi"),
    ([{"age": 2}, {"name": "new.spi", "age": 23, "status": 0}], "success", "1 verified, 1 waiting to be verified."),
    ([{"age": 8 * 24 + 1, "checked": 5}], "warning", "No new image has arrived since"),
    ([{"age": 7 * 24 + 5}], "success", "Every image is verified (1)."),
    ([{"age": 1}] + [{"name": f"bad{n}.spi", "age": 2, "status": -1} for n in range(5)], "failed",
     "5 images failed verification: bad0.spi, bad1.spi, bad2.spi and 2 more."),
])
def test_verification(manager, monkeypatch, images, result, detail):
    manager.watch(43, r"\\nas\backup\sql01")
    for image in images:
        manager.image(43, **image)
    [job] = manager.check(monkeypatch)["jobs"]
    assert outcome(job) == result and detail in job["run"]["detail"]


@needs_powershell
def test_a_server_that_stopped_sending_images_is_still_shown(manager, monkeypatch):
    """60 days without an image, but ImageManager still verifies the old ones and its replication is up to date."""

    manager.watch(44, r"\\nas\backup\ts01", machines=("TS01",))
    manager.image(44, age=60 * 24, checked=30)
    manager.target(40, "203.0.113.10/servers/ts01")
    manager.sent("ftp40", age=60 * 24)
    jobs = by_name(manager.check(monkeypatch))
    assert {name: outcome(job) for name, job in jobs.items()} == {
        "Verify TS01": "warning", "Replicate TS01 to 203.0.113.10": "success"}


@needs_powershell
def test_leftovers_are_ignored(manager, monkeypatch):
    manager.watch(43, r"\\nas\backup\sql01")
    manager.image(43, age=1)
    # An old folder, an empty one, one whose tables were never made, and tables whose folder isn't listed.
    manager.watch(9, r"\\oldnas\backup\sql01")
    manager.image(9, age=400 * 24, status=-1)
    manager.watch(10, r"\\nas\backup\temp", sets=())
    manager.db.execute("INSERT INTO WatchPaths VALUES ('\\\\nas\\backup\\none', 11)")
    manager.watch(12, "x")
    manager.image(12)
    manager.db.execute("DELETE FROM WatchPaths WHERE [Index] = 12")
    # A target replaced months ago with files still queued, one never used, a HeadStart Restore, and one of an old folder.
    manager.target(39, "192.0.2.5/servers/sql01")
    manager.sent("ftp39", age=140 * 24)
    manager.queued("ftp39", age=139 * 24)
    manager.target(38, r"\\nas2\servers\sql01", kind="lan")
    manager.target(19, r"f:\vhds\sql01.vhdx", kind="hsr")
    manager.sent("hsr19")
    manager.target(5, r"\\nas3\old", kind="lan")
    manager.queued("lan5", set_guid="unknown")
    payload = manager.check(monkeypatch)
    assert list(by_name(payload)) == ["Verify SQL01"] and payload["errors"] == []


@needs_powershell
@pytest.mark.parametrize("sent,queued,result,running,detail", [
    (30, [40, 30, 2], "failed", False, "2 images have waited over 24 hours to be copied: queued40.spi, queued30.spi. Nothing was sent since"),
    (None, [30], "failed", False, "Nothing was sent yet."),
    (2, [40, 2], None, True, None),  # behind, but still sending
    (30, [20, 2], "success", False, "2 images are waiting, none for over 24 hours."),
])
def test_replication(manager, monkeypatch, sent, queued, result, running, detail):
    manager.watch(43, r"\\nas\backup\sql01")
    manager.image(43, age=1)
    manager.target(41, r"\\offsite\backup\sql01", kind="lan")
    if sent:
        manager.sent("lan41", age=sent)
    for age in queued:
        manager.queued("lan41", f"queued{age}.spi", age=age)
    job = by_name(manager.check(monkeypatch))["Replicate SQL01 to offsite"]
    assert (outcome(job), job["running"], job["type"]) == (result, running, "Network replication")
    if detail:
        assert detail in job["run"]["detail"]


@needs_powershell
def test_names(manager, monkeypatch):
    """A watched copy holds the same image sets, two targets can be on one host, and sign-in details are never shown."""

    manager.watch(1, r"\\nas\backup\sql01")
    manager.watch(2, r"\\nas2\copies\sql01-copy")
    manager.watch(3, r"\\nas\backup\workstations", machines=("PC1", "PC2"), sets=("s3",))
    for index in (1, 2, 3):
        manager.image(index, age=1)
    manager.target(1, r"\\NAS2\copies\sql01-copy", kind="lan")
    manager.target(2, "ftp://bob:secret@203.0.113.10/a", kind="ftp")
    manager.target(3, "203.0.113.10/b", kind="ftp")
    manager.target(4, r"e:\copies", kind="loc")
    manager.sent("lan1")
    manager.sent("ftp2")
    manager.sent("ftp3")
    manager.sent("loc4", set_guid="s3")
    payload = manager.check(monkeypatch)
    assert set(by_name(payload)) == {
        "Verify sql01", "Verify sql01-copy", "Verify workstations", "Replicate sql01 to NAS2",
        "Replicate sql01 to 203.0.113.10/a", "Replicate sql01 to 203.0.113.10/b", "Replicate workstations to e:"}
    assert "secret" not in str(payload)


@needs_powershell
def test_a_stopped_service_doesnt_pass(manager, monkeypatch):
    manager.watch(43, r"\\nas\backup\sql01")
    manager.image(43)
    payload = manager.check(monkeypatch, status="Stopped")
    [product] = payload["products"]
    assert payload["jobs"] == [] and not product["lists_all"] and "service is stopped" in product["problem"]


@needs_powershell
def test_a_database_that_cant_be_read(manager, monkeypatch):
    payload = manager.check(monkeypatch, locked="The database is in use")
    assert payload["jobs"] == [] and "The database is in use" in payload["products"][0]["problem"]


@needs_powershell
def test_a_missing_database(manager, monkeypatch):
    manager.path.rename(manager.folder / "elsewhere.mdb")
    assert "database wasn't found" in manager.check(monkeypatch)["products"][0]["problem"]


@needs_powershell
def test_one_unreadable_folder_doesnt_hide_the_others(manager, monkeypatch):
    manager.watch(43, r"\\nas\backup\sql01")
    manager.image(43)
    manager.watch(44, r"\\nas\backup\ts01")
    manager.image(44)
    manager.db.execute("ALTER TABLE w44Files DROP COLUMN VerifyStatus")
    payload = manager.check(monkeypatch)
    [product] = payload["products"]
    assert list(by_name(payload)) == ["Verify SQL01"]
    assert not product["lists_all"] and r"nas\backup\ts01 couldn't be read" in product["problem"]


@needs_powershell
@pytest.mark.skipif(sys.platform == "win32", reason="Uses a script in place of 32-bit PowerShell")
def test_reading_through_32_bit_powershell(manager, monkeypatch):
    """Windows only has the driver for 32-bit programs, so the reader runs there and its answer comes back as text."""

    manager.watch(43, r"\\nas\backup\sql01")
    manager.image(43)
    folder = manager.tmp_path / "windows/SysWOW64/WindowsPowerShell/v1.0"
    folder.mkdir(parents=True)
    stand_in = folder / "powershell.exe"
    driver = manager.driver()
    (folder / "driver.ps1").write_text(driver)
    stand_in.write_text(f"""#!{sys.executable}
import base64, pathlib, subprocess, sys
command = base64.b64decode(sys.argv[sys.argv.index("-EncodedCommand") + 1]).decode("utf-16-le")
here = pathlib.Path(__file__).parent
(here / "used").touch()
(here / "child.ps1").write_text((here / "driver.ps1").read_text() + command)
sys.exit(subprocess.run([{POWERSHELL!r}, "-NoProfile", "-File", str(here / "child.ps1")]).returncode)
""")
    stand_in.chmod(0o755)
    monkeypatch.setenv("windir", str(manager.tmp_path / "windows"))
    payload = manager.check(monkeypatch)
    assert {name: outcome(job) for name, job in by_name(payload).items()} == {"Verify SQL01": "success"}
    assert payload["errors"] == [] and (folder / "used").exists()


def test_the_reader_fits_on_a_command_line():
    """64-bit PowerShell passes it to 32-bit PowerShell encoded, where Windows allows 32,767 characters."""

    text = SCRIPT.read_text(encoding="utf-8")
    reader = text.split("$imageManagerReader = {", 1)[1].split("\n}\n", 1)[0]
    assert len(base64.b64encode(reader.encode("utf-16-le"))) < 31000

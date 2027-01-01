"""Machine stats filters against stored performance and temperature samples."""
from datetime import datetime
from html import unescape
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.requests import Request

from app.repositories import rmm_stats as repo
from app.services import rmm_stats
from tests.test_rmm_checks import stats_db  # noqa: F401 - fixture
from tests.test_rmm_scripts import _environment, anyio_backend  # noqa: F401 - fixture


@pytest.fixture
async def samples(stats_db, monkeypatch):
    now = datetime(2026, 10, 13, 12)
    monkeypatch.setattr(rmm_stats, "_utcnow", lambda: now)
    agent = {"id": 1, "asset_id": 10, "company_id": 1}
    rows = rmm_stats.thermal_samples(agent, {"sensors": [
        {"id": f"cpu/{i}", "hardware": "Intel CPU", "name": f"Core #{i}", "celsius": 50 + i}
        for i in range(8)
    ] + [{"id": "ssd/1", "hardware": "Samsung SSD", "name": "Composite", "celsius": 40},
         {"id": "board/1", "hardware": '<Board & "sensor">', "name": "Board", "celsius": 30}]}, now)
    for metric, instance in [("cpu_percent", ""), ("memory_used_percent", ""),
                             ("disk_free_percent", "C:"), ("net_in_bps", "Ethernet"),
                             ("net_out_bps", "Ethernet"), ("ping_ms", "gateway")]:
        rows.append({"company_id": 1, "asset_id": 10, "agent_id": 1, "metric": metric,
                     "instance": instance, "value": 20, "sampled_at": now})
    await stats_db.ensure_connected()
    await repo.insert_samples(rows)


@pytest.mark.anyio
@pytest.mark.parametrize("kind, titles", [
    ("cpu", ["CPU"]), ("memory", ["Memory used"]), ("disk", ["Disk free"]),
    ("network", ["Network"]), ("ping", ["Ping"]),
])
async def test_stat_type_isolates_matching_charts(samples, kind, titles):
    context = await rmm_stats.asset_stats_context(10, "7d", kind)
    assert [item["title"] for item in context["charts"]] == titles
    assert context["range"] == "7d" and context["filtered"]


@pytest.mark.anyio
async def test_temperature_device_filters_preserve_every_matching_sensor(samples):
    context = await rmm_stats.asset_stats_context(10, "24h", "temperature", "Intel CPU")
    assert len(context["charts"]) == 8  # No six-series truncation.
    assert all("Intel CPU" in chart["title"] and chart["unit"] == "°C" for chart in context["charts"])
    assert context["hardware_choices"] == ['<Board & "sensor">', "Intel CPU", "Samsung SSD"]
    mixed = await rmm_stats.asset_stats_context(10, "24h", "all", "Samsung SSD")
    assert len(mixed["charts"]) == 6  # Five performance charts plus one SSD sensor.
    assert len(await repo.list_samples(asset_id=10, since=datetime(2026, 10, 12))) == 16
    # Other endpoints' data is excluded, including choices.
    other = await rmm_stats.asset_stats_context(11)
    assert other["charts"] == [] and other["hardware_choices"] == []


@pytest.mark.anyio
async def test_temperatures_left_out_when_hidden(samples):
    context = await rmm_stats.asset_stats_context(10, "24h", "temperature", "Intel CPU", temperatures=False)
    assert context["type"] == "all" and context["hardware"] == "" and context["hardware_choices"] == []
    assert "temperature" not in [item["key"] for item in context["types"]]
    assert [item["title"] for item in context["charts"]] == ["CPU", "Memory used", "Disk free", "Network", "Ping"]
    source = (Path(__file__).resolve().parents[1] / "app/templates/assets/detail.html").read_text()
    section = source.split('{% set stats = chk.stats %}', 1)[1].split('</section>', 1)[0]
    request = Request({"type": "http", "scheme": "https", "server": ("portal.test", 443),
                       "path": "/assets/10", "query_string": b"", "headers": []})
    html = _environment().from_string(section).render(stats=context, asset={"id": 10}, request=request)
    assert "Temperature" not in html


@pytest.mark.anyio
async def test_invalid_filters_and_missing_device(samples):
    default = await rmm_stats.asset_stats_context(10, "invalid", "invalid")
    assert default["range"] == "24h" and default["type"] == "all" and not default["filtered"]
    assert len(default["charts"]) == 15
    missing = await rmm_stats.asset_stats_context(10, "30d", "temperature", "Missing SSD")
    assert missing["charts"] == [] and missing["filtered"]
    assert missing["hardware"] == "Missing SSD" and "Missing SSD" in missing["hardware_choices"]


@pytest.mark.anyio
async def test_filter_form_links_escaping_and_empty_state(samples):
    source = (Path(__file__).resolve().parents[1] / "app/templates/assets/detail.html").read_text()
    section = source.split('{% set stats = chk.stats %}', 1)[1].split('</section>', 1)[0]
    template = _environment().from_string(section)
    request = Request({"type": "http", "scheme": "https", "server": ("portal.test", 443),
                       "path": "/assets/10", "query_string":
                       b"stats=7d&stats_type=temperature&stats_hardware=Samsung+SSD&el_level=Error",
                       "headers": []})
    stats = await rmm_stats.asset_stats_context(10, "7d", "temperature", "Samsung SSD")
    html = template.render(stats=stats, asset={"id": 10}, request=request)
    assert 'for="asset-stats-type"' in html and 'for="asset-stats-hardware"' in html
    assert 'value="temperature" selected' in html and 'value="Samsung SSD" selected' in html
    assert '&lt;Board &amp; &#34;sensor&#34;&gt;' in html
    decoded = unescape(html)
    links = [urlsplit(url) for url in re.findall(r'href="([^"]+)"', decoded)]
    queries = [parse_qs(link.query, keep_blank_values=True) for link in links]
    assert all(link.fragment == "machine-stats" for link in links)
    assert {"stats": ["30d"], "stats_type": ["temperature"], "stats_hardware": ["Samsung SSD"],
            "el_level": ["Error"]} in queries
    assert {"stats": ["7d"], "stats_type": ["all"], "stats_hardware": [""],
            "el_level": ["Error"]} in queries
    assert 'name="el_level" value="Error"' in html and 'name="stats" value="7d"' in html
    assert "Temperature · Samsung SSD" in html and "Temperature · Intel CPU" not in html
    empty = await rmm_stats.asset_stats_context(10, "7d", "temperature", "Missing SSD")
    html = template.render(stats=empty, asset={"id": 10}, request=request)
    assert "No stats match these filters" in html and ">Clear</a>" in html


@pytest.mark.anyio
async def test_last_hour_range_and_hover_points(samples):
    context = await rmm_stats.asset_stats_context(10, "1h", "cpu")
    assert context["range"] == "1h" and context["ranges"][0] == {"key": "1h", "label": "Last 1 hour"}
    (cpu,) = context["charts"]
    # The sample sits at "now", the right edge, with its UTC time and value for the hover readout.
    assert cpu["series"][0]["points"] == [[600.0, 128.0, "2026-10-13T12:00:00", "20 %"]]
    source = (Path(__file__).resolve().parents[1] / "app/templates/assets/detail.html").read_text()
    section = source.split('{% set stats = chk.stats %}', 1)[1].split('</section>', 1)[0]
    request = Request({"type": "http", "scheme": "https", "server": ("portal.test", 443),
                       "path": "/assets/10", "query_string": b"stats=1h", "headers": []})
    html = _environment().from_string(section).render(stats=context, asset={"id": 10}, request=request)
    assert '>Last 1 hour</a>' in html
    payload = re.search(r"data-rmm-stats-chart='([^']+)'", html).group(1)
    assert json.loads(unescape(payload)) == {"width": 600, "series": [cpu["series"][0]["points"]]}
    assert 'data-name="CPU"' in html


GUEST_VOLUMES = {"/": 76.5, "/NVME": 100, "/NVME/subvol-1005-disk-0": 50, "/NVME/subvol-101-disk-0": 91.1,
                 "/NVME/subvol-101-disk-1": 35.8, "/rpool/data/basevol-900-disk-0": 69.6}


async def _store_disks(stats_db, monkeypatch, volumes):
    now = datetime(2027, 1, 1, 12)
    monkeypatch.setattr(rmm_stats, "_utcnow", lambda: now)
    await stats_db.ensure_connected()
    await repo.insert_samples([
        {"company_id": 1, "asset_id": 10, "agent_id": 1, "metric": "disk_free_percent", "instance": name,
         "value": value, "sampled_at": now} for name, value in volumes.items()])


@pytest.mark.anyio
async def test_proxmox_guest_disks_get_their_own_charts(stats_db, monkeypatch):
    await _store_disks(stats_db, monkeypatch, GUEST_VOLUMES)

    async def inventory(agent_id):
        assert agent_id == 1
        return {"details": {"proxmox": {"guests": [
            {"vmid": 101, "name": "web", "type": "lxc"}, {"vmid": 1005, "name": "", "type": "lxc"}]}}}

    monkeypatch.setattr(rmm_stats.inventory_repo, "get_for_agent", inventory)
    context = await rmm_stats.asset_stats_context(10, "24h", "disk", agent_id=1)
    # The volumes stay together; guest disks follow one by one, in VMID order.
    assert [(item["title"], [(line["name"], line["latest"]) for line in item["series"]])
            for item in context["charts"]] == [
        ("Disk free", [("/", "76.5 %"), ("/NVME", "100 %")]),
        ("Disk free · CT 101 (web) · disk-0", [("/NVME/subvol-101-disk-0", "91.1 %")]),
        ("Disk free · CT 101 (web) · disk-1", [("/NVME/subvol-101-disk-1", "35.8 %")]),
        ("Disk free · CT 900 · disk-0", [("/rpool/data/basevol-900-disk-0", "69.6 %")]),
        ("Disk free · CT 1005 · disk-0", [("/NVME/subvol-1005-disk-0", "50 %")]),
    ]


@pytest.mark.anyio
async def test_guest_disk_charts_without_inventory_and_past_the_series_limit(stats_db, monkeypatch):
    await _store_disks(stats_db, monkeypatch,
                       {"/": 50, **{f"/NVME/subvol-{vmid}-disk-0": 60 for vmid in range(100, 110)}})

    async def inventory(_agent_id):
        return None

    monkeypatch.setattr(rmm_stats.inventory_repo, "get_for_agent", inventory)
    for agent_id in (None, 1):
        charts = (await rmm_stats.asset_stats_context(10, "24h", "disk", agent_id=agent_id))["charts"]
        assert [line["name"] for line in charts[0]["series"]] == ["/"]
        assert [item["title"] for item in charts[1:]] == [f"Disk free · CT {vmid} · disk-0" for vmid in range(100, 110)]


@pytest.mark.parametrize("path, vmid, disk", [
    ("/NVME/subvol-101-disk-0", 101, "disk-0"), ("/rpool/data/basevol-900-disk-2", 900, "disk-2"),
    ("/mnt/pve/images/vm-120-disk-1", 120, "disk-1"), ("/tank/base-9000-disk-0", 9000, "disk-0"),
])
def test_guest_disk_paths(path, vmid, disk):
    found = rmm_stats.guest_disk(path)
    assert found and (found["vmid"], found["disk"]) == (vmid, disk)


@pytest.mark.parametrize("path", ["/", "/NVME", "C:", "/rpool/data", "/srv/subvol-backups", "/srv/vm-101",
                                  "/NVME/subvol-101-disk-0/nested"])
def test_ordinary_volumes_are_not_guest_disks(path):
    assert rmm_stats.guest_disk(path) is None


@pytest.mark.anyio
async def test_charts_are_grouped_by_stat_type(samples):
    context = await rmm_stats.asset_stats_context(10)
    assert [(group["key"], group["label"], len(group["charts"])) for group in context["groups"]] == [
        ("cpu", "CPU", 1), ("memory", "Memory", 1), ("disk", "Disk", 1), ("network", "Network", 1),
        ("ping", "Ping", 1), ("temperature", "Temperature", 10)]
    assert [item for group in context["groups"] for item in group["charts"]] == context["charts"]
    # Types without readings have no empty group.
    only = await rmm_stats.asset_stats_context(10, "24h", "disk")
    assert [group["key"] for group in only["groups"]] == ["disk"]
    assert (await rmm_stats.asset_stats_context(11))["groups"] == []

    source = (Path(__file__).resolve().parents[1] / "app/templates/assets/detail.html").read_text()
    section = source.split('{% set stats = chk.stats %}', 1)[1].split('</section>', 1)[0]
    request = Request({"type": "http", "scheme": "https", "server": ("portal.test", 443),
                       "path": "/assets/10", "query_string": b"", "headers": []})
    html = _environment().from_string(section).render(stats=context, asset={"id": 10}, request=request)
    assert re.findall(r'<h3[^>]*id="asset-stats-group-(\w+)"[^>]*>([^<]+)</h3>', html) == [
        ("cpu", "CPU"), ("memory", "Memory"), ("disk", "Disk"), ("network", "Network"), ("ping", "Ping"),
        ("temperature", "Temperature")]
    assert html.count("<figure") == 15
    # Groups are native disclosures, open until the viewer collapses them.
    assert re.findall(r'<details[^>]*data-rmm-stats-group="(\w+)" open>', html) == [
        group["key"] for group in context["groups"]]
    assert ">10 graphs<" in html and ">1 graph<" in html


@pytest.mark.anyio
async def test_temperatures_are_ordered_by_device_then_sensor(stats_db, monkeypatch):
    now = datetime(2026, 10, 13, 12)
    monkeypatch.setattr(rmm_stats, "_utcnow", lambda: now)
    # Stored identities start with a hash, so their own order mixes the devices.
    await stats_db.ensure_connected()
    await repo.insert_samples(rmm_stats.thermal_samples({"id": 1, "asset_id": 10, "company_id": 1}, {"sensors": [
        {"id": f"{hardware}/{number}", "hardware": hardware, "name": f"Core {number}", "celsius": 50}
        for number in (10, 2, 1) for hardware in ("coretemp", "acpitz")]}, now))
    context = await rmm_stats.asset_stats_context(10, "24h", "temperature")
    assert [item["title"] for item in context["charts"]] == [
        f"Temperature · {hardware} · Core {number}" for hardware in ("acpitz", "coretemp") for number in (1, 2, 10)]

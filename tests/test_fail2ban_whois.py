"""Tests for WHOIS details on the Fail2ban page (app.features.fail2ban.whois)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.features.fail2ban import whois

FIXTURES = Path(__file__).parent / "fixtures" / "whois"
APNIC = (FIXTURES / "apnic_origin.txt").read_text()
ARIN = (FIXTURES / "arin_sample.txt").read_text()
IANA = (FIXTURES / "iana_apnic.txt").read_text()
NOW = datetime(2026, 12, 16, 12, 0, 0)


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def test_apnic_answer_names_the_isp_its_upstream_and_country():
    summary = whois.parse_whois(APNIC, server="whois.apnic.net", ip="115.186.230.40")

    assert summary["found"] is True
    assert summary["registry"] == "APNIC"
    assert summary["isp"] == "Origin Internet"
    assert summary["upstream"] == "SUPERLOOP (AUSTRALIA) PTY LTD"
    assert summary["asn"] == "AS38195"
    assert summary["network_label"] == "SUPERLOOP (AUSTRALIA) PTY LTD (AS38195)"
    assert summary["country"] == "AU"
    assert summary["country_name"] == "Australia"
    assert summary["netname"] == "Origin"
    assert summary["abuse_email"] == "abuse@origininternet.com.au"
    assert summary["route"] == "115.186.230.0/24"
    assert summary["range"] == "115.186.230.0 - 115.186.230.255"
    assert summary["range_start"] == whois.range_key(int.from_bytes(bytes([115, 186, 230, 0]), "big"))
    assert summary["range_end"] == whois.range_key(int.from_bytes(bytes([115, 186, 230, 255]), "big"))


def test_route_narrows_a_wider_allocation():
    text = APNIC.replace("115.186.230.0 - 115.186.230.255", "115.186.0.0 - 115.186.255.255")
    summary = whois.parse_whois(text, server="whois.apnic.net", ip="115.186.230.40")

    assert summary["range"] == "115.186.230.0 - 115.186.230.255"


def test_route_that_does_not_cover_the_address_is_ignored():
    summary = whois.parse_whois(APNIC, server="whois.apnic.net", ip="115.186.231.9")

    assert summary["asn"] is None
    assert summary["upstream"] is None
    assert summary["range"] is None  # the inetnum does not cover it either, so it is never reused


def test_arin_answer_uses_the_most_specific_network_and_org():
    summary = whois.parse_whois(ARIN, server="whois.arin.net", ip="198.51.100.7")

    assert summary["registry"] == "ARIN"
    assert summary["isp"] == "Example Hosting LLC"
    assert summary["country"] == "US"
    assert summary["country_name"] == "United States"
    assert summary["abuse_email"] == "abuse@example-hosting.test"
    assert summary["range"] == "198.51.100.0 - 198.51.100.255"


def test_placeholder_answer_is_not_found():
    text = "inetnum: 0.0.0.0 - 255.255.255.255\nnetname: IANA-BLOCK\ncountry: EU\n"
    summary = whois.parse_whois(text, server="whois.ripe.net", ip="203.0.113.9")

    assert summary["found"] is False
    assert summary["isp"] is None
    assert summary["range_start"] is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("SUPERLOOP (AUSTRALIA) PTY LTD L1, 545 Queen St", "SUPERLOOP (AUSTRALIA) PTY LTD"),
        ("Foo Co., Ltd. Room 5", "Foo Co., Ltd"),
        ("Origin Internet", "Origin Internet"),
        ("", None),
    ],
)
def test_company_name_drops_the_street_address(value, expected):
    assert whois.company_name(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("115.186.230.0 - 115.186.230.255", (4, 1941628416, 1941628671)),
        ("200.160/20", (4, 3365928960, 3365933055)),
        ("2001:db8::/32", (6, int.from_bytes(bytes.fromhex("20010db8") + bytes(12), "big"),
                            int.from_bytes(bytes.fromhex("20010db8") + b"\xff" * 12, "big"))),
        ("not a range", None),
    ],
)
def test_parse_range(value, expected):
    assert whois.parse_range(value) == expected


def test_referrals_and_queries():
    assert whois.referral_from_iana(IANA) == "whois.apnic.net"
    assert whois.arin_referral("ReferralServer:  whois://whois.ripe.net\n") == "whois.ripe.net"
    assert whois.arin_referral("ReferralServer:  rwhois://rwhois.example.net:4321\n") is None
    assert whois.query_for("whois.apnic.net", "1.2.3.4") == "-r 1.2.3.4"
    assert whois.query_for("whois.arin.net", "1.2.3.4") == "n 1.2.3.4"
    assert whois.query_for("whois.lacnic.net", "1.2.3.4") == "1.2.3.4"


@pytest.mark.parametrize(
    "text",
    [
        "%ERROR:201: access denied for 203.0.113.1\n",
        "% Query rate limit exceeded\n",
        "Too many queries from your IP\n",
    ],
)
def test_refusals_are_recognised(text):
    assert whois.is_refusal(text)
    assert not whois.is_refusal(APNIC)


# --------------------------------------------------------------------------- #
# Lookups, reuse and limits (in-memory repository)
# --------------------------------------------------------------------------- #


class FakeRepo:
    def __init__(self):
        self.results: dict[str, dict] = {}
        self.queries: list[dict] = []

    async def get_results(self, addresses):
        return {ip: row for ip in addresses if (row := self.results.get(ip))}

    async def get_result(self, ip):
        return self.results.get(ip)

    async def find_covering(self, version, key, since):
        matches = [
            row for row in self.results.values()
            if row["ip_version"] == version and row["status"] == "found" and row["range_start"]
            and row["range_start"] <= key <= row["range_end"] and row["looked_up_at"] >= since
        ]
        matches.sort(key=lambda row: (row["range_start"], [-ord(c) for c in row["range_end"]]), reverse=True)
        return matches[0] if matches else None

    async def save_result(self, *, ip, ip_version, status, range_start, range_end, registry, server, summary,
                          raw_text, source_ip, error, now):
        self.results[ip] = {
            "ip": ip, "ip_version": ip_version, "status": status, "range_start": range_start,
            "range_end": range_end, "registry": registry, "server": server, "summary": summary,
            "raw_text": raw_text, "source_ip": source_ip, "error": error, "looked_up_at": now,
        }

    async def record_query(self, *, server, ip, purpose, outcome, now):
        self.queries.append({"server": server, "ip": ip, "purpose": purpose, "outcome": outcome, "at": now})

    async def server_usage(self, server, since):
        rows = [q for q in self.queries if q["server"] == server and q["at"] >= since]
        refused = [q["at"] for q in rows if q["outcome"] == "refused"]
        return {"used": len(rows), "last_at": max((q["at"] for q in rows), default=None),
                "refused_at": max(refused, default=None)}

    async def prune_queries(self, before):
        self.queries = [q for q in self.queries if q["at"] >= before]


@pytest.fixture
def env(monkeypatch):
    repo = FakeRepo()
    sent: list[tuple[str, str]] = []
    answers = {"whois.iana.org": IANA, "whois.apnic.net": APNIC}
    clock = {"now": NOW}

    async def query_server(server, query):
        sent.append((server, query))
        return answers[server]

    async def no_sleep(seconds):
        clock["now"] += timedelta(seconds=seconds)

    monkeypatch.setattr(whois, "repo", repo)
    monkeypatch.setattr(whois, "query_server", query_server)
    monkeypatch.setattr(whois, "_sleep", no_sleep)
    monkeypatch.setattr(whois, "utcnow", lambda: clock["now"])
    monkeypatch.setattr(whois, "_referrals", {})
    monkeypatch.setattr(whois, "_lock", None)
    limits = {"value": whois.Limits(enabled=True, daily_limit=500, cache_days=30)}
    monkeypatch.setattr(whois, "current_limits", lambda: limits["value"])
    return SimpleNamespace(repo=repo, sent=sent, answers=answers, clock=clock, limits=limits)


@pytest.mark.asyncio
async def test_lookup_queries_the_registry_once_and_saves_the_answer(env):
    result = await whois.lookup("115.186.230.40")

    assert env.sent == [("whois.iana.org", "115.186.230.40"), ("whois.apnic.net", "-r 115.186.230.40")]
    assert result["from_cache"] is False
    assert result["summary"]["isp"] == "Origin Internet"
    assert result["raw_text"] == APNIC
    assert env.repo.results["115.186.230.40"]["status"] == "found"

    again = await whois.lookup("115.186.230.40")
    assert again["from_cache"] is True
    assert len(env.sent) == 2


@pytest.mark.asyncio
async def test_an_address_in_a_saved_range_reuses_it_without_a_query(env):
    await whois.lookup("115.186.230.40")
    result = await whois.lookup("115.186.230.99")

    assert len(env.sent) == 2
    assert result["from_cache"] is True
    assert result["source_ip"] == "115.186.230.40"
    assert result["summary"]["isp"] == "Origin Internet"
    assert env.repo.results["115.186.230.99"]["source_ip"] == "115.186.230.40"


@pytest.mark.asyncio
async def test_refresh_always_queries_but_reuses_the_cached_referral(env):
    await whois.lookup("115.186.230.40")
    result = await whois.lookup("115.186.230.40", refresh=True)

    assert result["from_cache"] is False
    assert env.sent[-1] == ("whois.apnic.net", "-r 115.186.230.40")
    assert [server for server, _query in env.sent].count("whois.iana.org") == 1


@pytest.mark.asyncio
async def test_private_and_disabled_lookups_are_refused(env):
    with pytest.raises(whois.WhoisError) as private:
        await whois.lookup("10.1.2.3")
    assert private.value.reason == "private"
    with pytest.raises(ValueError):
        await whois.lookup("not-an-ip")
    env.limits["value"] = whois.Limits(enabled=False, daily_limit=500, cache_days=30)
    with pytest.raises(whois.WhoisError) as disabled:
        await whois.lookup("115.186.230.40")
    assert disabled.value.reason == "disabled"
    assert env.sent == []


@pytest.mark.asyncio
async def test_daily_limit_stops_queries(env):
    env.limits["value"] = whois.Limits(enabled=True, daily_limit=2, cache_days=30)
    await whois.lookup("115.186.230.40")  # IANA 1, APNIC 1
    await whois.lookup("115.186.230.40", refresh=True)  # APNIC 2
    with pytest.raises(whois.LimitReached) as exc:
        await whois.lookup("115.186.230.40", refresh=True)
    assert exc.value.reason == "limit"
    assert len(env.sent) == 3


@pytest.mark.asyncio
async def test_queries_to_one_server_are_spaced_out(env):
    await whois.lookup("115.186.230.40")
    start = env.clock["now"]
    await whois.lookup("115.186.230.40", refresh=True)

    assert (env.clock["now"] - start).total_seconds() >= whois.MIN_GAP_SECONDS


@pytest.mark.asyncio
async def test_a_refusal_pauses_that_server_for_a_day(env):
    env.answers["whois.apnic.net"] = "%ERROR:201: access denied for 203.0.113.1\n"
    with pytest.raises(whois.LimitReached) as refused:
        await whois.lookup("115.186.230.40")
    assert refused.value.reason == "refused"
    assert "115.186.230.40" not in env.repo.results

    env.answers["whois.apnic.net"] = APNIC
    with pytest.raises(whois.LimitReached) as paused:
        await whois.lookup("115.186.230.40")
    assert paused.value.reason == "backoff"
    assert [server for server, _query in env.sent].count("whois.apnic.net") == 1

    env.clock["now"] += whois.BACKOFF + timedelta(minutes=1)
    assert (await whois.lookup("115.186.230.40"))["summary"]["isp"] == "Origin Internet"


@pytest.mark.asyncio
async def test_backfill_skips_fresh_private_and_covered_addresses_and_keeps_a_share_for_manual(env):
    env.limits["value"] = whois.Limits(enabled=True, daily_limit=5, cache_days=30)
    addresses = ["115.186.230.40", "115.186.230.41", "10.0.0.1", "115.186.230.40", "115.186.231.7"]

    result = await whois.run_backfill(addresses)

    # 115.186.230.41 reuses the first answer; 115.186.231.7 needs its own query.
    assert result["queried"] == 2
    assert result["reused"] == 1
    assert set(env.repo.results) == {"115.186.230.40", "115.186.230.41", "115.186.231.7"}

    # Backfill only uses 80% of the daily limit (4 of 5 here): APNIC is now at 2,
    # so two more backfill lookups fit but a manual refresh still has room after.
    more = await whois.run_backfill(["115.186.232.1", "115.186.233.1", "115.186.234.1"])
    assert more["queried"] == 2
    assert more["paused"] == ["whois.apnic.net"]
    assert (await whois.lookup("115.186.234.1"))["from_cache"] is False


def test_backfill_candidates_order_and_freshness():
    saved = {
        "8.8.4.1": {"status": "found", "looked_up_at": NOW - timedelta(days=1)},
        "8.8.4.2": {"status": "found", "looked_up_at": NOW - timedelta(days=90)},
    }
    chosen = whois.backfill_candidates(
        ["8.8.4.3", "8.8.4.1", "192.168.1.1", "8.8.4.2", "::ffff:8.8.4.3"],
        saved, now=NOW, cache_days=30,
    )
    assert chosen == ["8.8.4.3", "8.8.4.2"]


def test_row_fields():
    assert whois.row_fields(None)["isp_label"] == "—"
    assert whois.row_fields({"status": "not_found", "summary": {}})["isp_label"] == "No record"
    summary = whois.parse_whois(APNIC, server="whois.apnic.net", ip="115.186.230.40")
    fields = whois.row_fields({"status": "found", "summary": summary})
    assert fields["isp_label"] == "Origin Internet"
    assert fields["country_label"] == "Australia"
    assert fields["country_code"] == "AU"
    assert fields["network_label"] == "SUPERLOOP (AUSTRALIA) PTY LTD (AS38195)"


@pytest.mark.asyncio
async def test_annotate_survives_a_storage_failure(monkeypatch):
    class Broken:
        async def get_results(self, addresses):
            raise RuntimeError("database down")

    monkeypatch.setattr(whois, "repo", Broken())
    rows = [{"ip": "115.186.230.40"}]
    assert await whois.annotate(rows) is False
    assert rows[0]["isp_label"] == "—"


def test_migration_creates_the_tables():
    sql = (Path(__file__).parent.parent / "migrations" / "653_fail2ban_whois.sql").read_text()
    assert "-- phase: expand" in sql
    assert "CREATE TABLE IF NOT EXISTS fail2ban_whois (" in sql
    assert "CREATE TABLE IF NOT EXISTS fail2ban_whois_queries (" in sql

"""Tests for the multi-stage AI troubleshooter (app.services.ai_troubleshooter)."""
from __future__ import annotations

import asyncio
import gzip
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api.routes import tickets as tickets_routes
from app.services import ai_troubleshooter as ts
from app.services import tray as tray_service


TICKET = {"id": 77, "company_id": 3, "subject": "Wi-Fi keeps dropping", "ticket_number": "T-77"}
ASSET = {"asset_id": 1, "name": "LAPTOP-01", "os_name": "Windows 11 Pro"}
DEVICE = {
    "id": 5,
    "device_uid": "dev-uid",
    "hostname": "laptop-01",
    "company_id": 3,
    "status": "active",
    "os": "windows",
}
LLM = {"base_url": "http://llm", "model": "test-model", "api_key": ""}


class _Recorder:
    def __init__(self) -> None:
        self.notes: list[str] = []
        self.dispatched: list[dict] = []
        self.chats: list[list[dict]] = []
        self.chat_responses: list[str] = []


@pytest.fixture
def rec(monkeypatch):
    r = _Recorder()

    async def fake_note(ticket_id, body_html):
        r.notes.append(body_html)
        return {"id": len(r.notes)}

    async def fake_chat(llm, messages, *, json_mode=False):
        r.chats.append(messages)
        return r.chat_responses.pop(0)

    async def fake_dispatch(**kwargs):
        r.dispatched.append(kwargs)
        return 42, True

    async def fake_search(query, context, *, limit=8, use_ollama=True, include_access_metadata=False, semantic=None):
        assert use_ollama is False
        assert semantic is True
        assert context.is_super_admin is False
        assert set(context.memberships) == {3}
        return {
            "results": [
                {
                    "id": 9,
                    "slug": "wifi-drops",
                    "title": "Wi-Fi drops on laptops",
                    "summary": "Update the WLAN driver",
                    "content": "<p>Update the <b>WLAN</b> driver.</p>",
                }
            ]
        }

    async def allowed(ticket_id):
        return True

    monkeypatch.setattr(tray_service, "add_troubleshoot_note", fake_note)
    monkeypatch.setattr(tray_service, "dispatch_troubleshoot_command", fake_dispatch)
    monkeypatch.setattr(ts, "_chat", fake_chat)
    monkeypatch.setattr(ts.knowledge_base_service, "search_articles", fake_search)
    monkeypatch.setattr(ts.ai_consent, "is_ai_allowed_for_ticket_id", allowed)
    return r


def _research_response():
    return json.dumps(
        {
            "articles": [
                {
                    "title": "Fix Wi-Fi connection issues in Windows",
                    "publisher": "Microsoft Support",
                    "url": "https://support.microsoft.com/wifi",
                    "summary": "Driver and power settings",
                    "steps": ["Update the driver", "Disable power saving"],
                },
                {"title": "Bad link", "url": "javascript:alert(1)"},
            ],
            "search_terms": ["wifi drops"],
        }
    )


def _plan_response(log_requests):
    return "```json\n" + json.dumps(
        {
            "summary": "Driver or power management",
            "steps": [
                {"action": "Update the WLAN driver", "detail": "From the vendor", "article": "Fix Wi-Fi"},
                {"action": "Review the WLAN event log", "detail": "", "article": ""},
            ],
            "log_requests": log_requests,
        }
    ) + "\n```"


def _run(**overrides):
    params = {
        "ticket": TICKET,
        "asset": ASSET,
        "device": DEVICE,
        "problem": "Ticket T-77 | Subject: Wi-Fi keeps dropping",
        "llm": LLM,
        "initiated_by_user_id": 1,
    }
    params.update(overrides)
    return asyncio.run(ts.run_research_and_plan(**params))


def test_stages_research_plan_and_request_logs(rec):
    rec.chat_responses = [
        _research_response(),
        _plan_response(
            [
                {"source": "Microsoft-Windows-WLAN-AutoConfig/Operational", "reason": "Look for disconnect reasons", "hours": 500},
                {"source": "C:\\Windows\\secrets.txt", "reason": "not allowed"},
                {"source": "macos:wifi", "reason": "wrong platform"},
            ]
        ),
    ]
    plan = _run()

    assert len(rec.notes) == 3
    research, steps, collect = rec.notes
    assert "Stage 1 of 4" in research
    assert '/knowledge-base/articles/wifi-drops' in research
    assert 'href="https://support.microsoft.com/wifi"' in research
    assert "javascript:" not in research
    assert "Stage 2 of 4" in steps
    assert "Update the WLAN driver" in steps
    assert "Look for disconnect reasons" in steps
    assert "Stage 3 of 4" in collect and "command #42" in collect

    # Only allowlisted sources for the endpoint's platform reach the device.
    assert plan["log_requests"] == [
        {
            "source": "Microsoft-Windows-WLAN-AutoConfig/Operational",
            "reason": "Look for disconnect reasons",
            "hours": ts.MAX_LOG_HOURS,
        }
    ]
    (dispatch,) = rec.dispatched
    payload = dispatch["payload"]
    assert payload["mode"] == ts.MODE_COLLECT_LOGS
    assert payload["log_requests"] == plan["log_requests"]
    # No LLM credentials go to the endpoint in the multi-stage flow.
    assert not any(key.startswith("llm_") for key in payload)
    context = payload[tray_service.SERVER_CONTEXT_KEY]
    assert context["model"] == "test-model"
    assert context["steps"] == ["Update the WLAN driver", "Review the WLAN event log"]

    # The plan prompt offers the model only the Windows allowlist.
    plan_system = rec.chats[1][0]["content"]
    assert "Microsoft-Windows-WLAN-AutoConfig/Operational" in plan_system
    assert "macos:wifi" not in plan_system
    # The KB article content is passed to the plan stage as plain text.
    assert "Update the WLAN driver." in rec.chats[1][1]["content"]


def test_no_log_requests_finishes_after_steps(rec):
    rec.chat_responses = [_research_response(), _plan_response([])]
    plan = _run()
    assert plan["log_requests"] == []
    assert rec.dispatched == []
    assert len(rec.notes) == 2
    assert "troubleshooter is finished" in rec.notes[1]


def test_inactive_device_lists_logs_without_dispatching(rec):
    rec.chat_responses = [
        _research_response(),
        _plan_response([{"source": "System", "reason": "Kernel-Power events", "hours": 6}]),
    ]
    _run(device={**DEVICE, "status": "disabled"})
    assert rec.dispatched == []
    assert "no active tray agent" in rec.notes[1]


def test_unparseable_plan_keeps_model_text(rec):
    rec.chat_responses = ["not json", "Restart the router <script>x</script>"]
    plan = _run()
    assert plan["steps"][0]["action"].startswith("Restart the router")
    assert "<script>" not in rec.notes[1]
    assert rec.dispatched == []


def test_research_failure_is_reported(rec, monkeypatch):
    async def boom(llm, messages, *, json_mode=False):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(ts, "_chat", boom)
    assert _run() is None
    assert "Stage 1 of 4 failed" in rec.notes[0]
    assert "connection refused" in rec.notes[0]


def test_consent_withdrawn_stops_before_plan(rec, monkeypatch):
    async def denied(ticket_id):
        return False

    monkeypatch.setattr(ts.ai_consent, "is_ai_allowed_for_ticket_id", denied)
    rec.chat_responses = [_research_response()]
    assert _run() is None
    assert len(rec.chats) == 1
    assert "opted out" in rec.notes[-1]


def test_endpoint_platform():
    assert ts.endpoint_platform({"os": "windows"}, None) == "windows"
    assert ts.endpoint_platform({"os": "darwin"}, None) == "macos"
    assert ts.endpoint_platform(None, {"os_name": "macOS Sonoma"}) == "macos"
    assert ts.endpoint_platform(None, {"os_name": "Ubuntu"}) == "unknown"
    assert set(ts.allowed_log_sources("unknown")) == set(ts.WINDOWS_LOG_SOURCES) | set(ts.MACOS_LOG_SOURCES)


def test_log_source_allowlists_match_tray_agent():
    go_source = (
        Path(__file__).resolve().parents[1] / "tray" / "internal" / "agent" / "logsources.go"
    ).read_text(encoding="utf-8")
    windows_block = go_source.split("var WindowsLogSources = []string{", 1)[1].split("}", 1)[0]
    mac_block = go_source.split("var MacOSLogPredicates = map[string]string{", 1)[1].split("\n}", 1)[0]
    assert re.findall(r'"([^"]+)",', windows_block) == list(ts.WINDOWS_LOG_SOURCES)
    assert re.findall(r'^\s*"(macos:[^"]+)":', mac_block, re.MULTILINE) == list(ts.MACOS_LOG_SOURCES)


# ---------------------------------------------------------------------------
# Log bundle handling
# ---------------------------------------------------------------------------


BUNDLE_TEXT = (
    "### System Log\n2024-05-01 10:00:00 [Information] id=1: boot\n\n"
    "### Microsoft-Windows-WLAN-AutoConfig/Operational Log\n"
    "2024-05-01 10:05:00 [Error] id=8002: WLAN AutoConfig service failed to connect\n\n"
)


def test_decompress_tolerates_truncated_bundle():
    data = gzip.compress(BUNDLE_TEXT.encode() * 50)
    assert ts.decompress_log_bundle(data) == BUNDLE_TEXT * 50
    partial = ts.decompress_log_bundle(data[: len(data) // 2])
    assert partial and (BUNDLE_TEXT * 50).startswith(partial)
    assert ts.decompress_log_bundle(b"not gzip") == ""


def test_decompress_is_bounded():
    data = gzip.compress(b"A" * (ts._MAX_DECOMPRESSED_LOG_BYTES * 4))
    assert len(ts.decompress_log_bundle(data)) == ts._MAX_DECOMPRESSED_LOG_BYTES


def test_split_sections_and_sample_prefers_errors():
    sections = ts.split_log_sections(BUNDLE_TEXT)
    assert list(sections) == ["System", "Microsoft-Windows-WLAN-AutoConfig/Operational"]
    text = "\n".join(["info line %d" % i for i in range(200)] + ["[Error] disk failure"])
    sample, truncated = ts._sample_log(text, 200)
    assert truncated
    assert "[Error] disk failure" in sample
    assert len(sample) <= 200


def _collect_command(status="delivered"):
    return {
        "id": 11,
        "command": "troubleshoot",
        "device_id": 5,
        "status": status,
        "payload_json": json.dumps(
            {
                "ticket_id": 77,
                "mode": ts.MODE_COLLECT_LOGS,
                "log_requests": [
                    {
                        "source": "Microsoft-Windows-WLAN-AutoConfig/Operational",
                        "reason": "Look for disconnect reasons",
                        "hours": 24,
                    }
                ],
                tray_service.SERVER_CONTEXT_KEY: {
                    "problem": "Wi-Fi keeps dropping",
                    "model": "test-model",
                    "summary": "Driver issue",
                    "steps": ["Update the WLAN driver"],
                },
            }
        ),
    }


def test_analysis_sends_logs_with_reasons(rec):
    rec.chat_responses = [
        json.dumps(
            {
                "summary": "The adapter fails to reconnect.",
                "findings": [
                    {
                        "finding": "WLAN AutoConfig failures",
                        "evidence": "2024-05-01 10:05:00 [Error] id=8002",
                        "source": "Microsoft-Windows-WLAN-AutoConfig/Operational",
                    }
                ],
                "likely_causes": ["Outdated driver"],
                "solutions": ["Update the WLAN driver"],
                "next_steps": ["Re-test after the update"],
            }
        )
    ]
    asyncio.run(
        ts.analyse_collected_logs(
            ticket_id=77,
            command=_collect_command(),
            log_text=BUNDLE_TEXT,
            endpoint_label="laptop-01",
            llm=LLM,
        )
    )
    user_prompt = rec.chats[0][1]["content"]
    assert "Look for disconnect reasons" in user_prompt
    assert "failed to connect" in user_prompt
    assert "Update the WLAN driver" in user_prompt
    # An unrequested section is still analysed, labelled as a default source.
    assert "default log set" in user_prompt
    (note,) = rec.notes
    assert "Stage 4 of 4" in note
    assert "Possible solutions" in note and "Outdated driver" in note


def test_analysis_skips_empty_logs(rec):
    asyncio.run(
        ts.analyse_collected_logs(
            ticket_id=77, command=_collect_command(), log_text="  ", endpoint_label="x", llm=LLM
        )
    )
    assert rec.chats == []
    assert "skipped" in rec.notes[0]


# ---------------------------------------------------------------------------
# Device delivery and the completion callback
# ---------------------------------------------------------------------------


def test_server_context_never_sent_to_device(monkeypatch):
    sent: list[dict] = []

    async def fake_log_command(**kwargs):
        return 42

    async def fake_send(device_uid, payload):
        sent.append(payload)
        return True

    async def noop(*args, **kwargs):
        return None

    async def fake_queued(device_id):
        return [_collect_command(status="queued")]

    async def allowed(ticket_id):
        return True

    monkeypatch.setattr(tray_service.tray_repo, "log_command", fake_log_command)
    monkeypatch.setattr(tray_service.tray_repo, "mark_command_delivered", noop)
    monkeypatch.setattr(tray_service.tray_repo, "get_queued_commands_for_device", fake_queued)
    monkeypatch.setattr(tray_service, "send_to_device", fake_send)
    monkeypatch.setattr(tray_service.ai_consent, "is_ai_allowed_for_ticket_id", allowed)

    payload = json.loads(_collect_command()["payload_json"])
    asyncio.run(
        tray_service.dispatch_troubleshoot_command(
            device_id=5, device_uid="dev-uid", payload=payload, initiated_by_user_id=1
        )
    )
    asyncio.run(tray_service.deliver_queued_commands(DEVICE))
    assert len(sent) == 2
    for message in sent:
        assert tray_service.SERVER_CONTEXT_KEY not in message
        assert message["mode"] == ts.MODE_COLLECT_LOGS
        assert message["log_requests"]


class _Upload:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def read(self) -> bytes:
        return self._data


class _Request:
    base_url = "https://portal.example/"


@pytest.fixture
def completion(monkeypatch, rec):
    state = {"command": _collect_command(), "completed": [], "scheduled": [], "attached": []}

    async def fake_get_command(command_id):
        return dict(state["command"])

    async def fake_get_ticket(ticket_id):
        return {"id": ticket_id, "company_id": 3}

    async def fake_mark_completed(command_id, *, error=None):
        state["completed"].append((command_id, error))

    async def fake_save(ticket_id, **kwargs):
        state["attached"].append(kwargs)
        return {"id": 500}

    def fake_schedule(**kwargs):
        state["scheduled"].append(kwargs)
        return bool(ts.decompress_log_bundle(kwargs["log_bytes"]).strip())

    from app.repositories import tickets as tickets_repo
    from app.repositories import tray as tray_repo

    monkeypatch.setattr(tray_repo, "get_command", fake_get_command)
    monkeypatch.setattr(tray_repo, "mark_command_completed", fake_mark_completed)
    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(tickets_routes.attachments_service, "save_file_bytes", fake_save)
    monkeypatch.setattr(ts, "schedule_log_analysis", fake_schedule)
    return state


def _complete(**kwargs):
    params = {
        "ticket_id": 77,
        "request": _Request(),
        "command_id": 11,
        "guidance": "",
        "endpoint": "laptop-01",
        "error": "",
        "log_bundle": _Upload(gzip.compress(BUNDLE_TEXT.encode())),
        "device": DEVICE,
    }
    params.update(kwargs)
    return asyncio.run(tickets_routes.receive_troubleshoot_result(**params))


def test_collect_mode_completion_queues_analysis(rec, completion):
    response = _complete()
    assert response.status_code == 200
    (scheduled,) = completion["scheduled"]
    assert scheduled["ticket_id"] == 77
    assert scheduled["endpoint_label"] == "laptop-01"
    assert completion["attached"] and completion["attached"][0]["access_level"] == "closed"
    assert "logs received from laptop-01" in rec.notes[0]
    assert "analysis will be posted" in rec.notes[0]
    assert completion["completed"] == [(11, None)]


def test_collect_mode_completion_with_only_error(rec, completion):
    _complete(log_bundle=None, error="log collection: unsupported")
    # Asked (stored event logs may still need analysing) but nothing to analyse.
    assert [s["log_bytes"] for s in completion["scheduled"]] == [b""]
    assert "nothing to analyse" in rec.notes[0]
    assert completion["completed"] == [(11, "log collection: unsupported")]


def test_collect_mode_completion_rejected_once_finished(rec, completion):
    completion["command"] = _collect_command(status="completed")
    with pytest.raises(HTTPException) as exc:
        _complete()
    assert exc.value.status_code == 409
    assert completion["scheduled"] == []


# ---------------------------------------------------------------------------
# Route: starting the troubleshooter from a ticket asset
# ---------------------------------------------------------------------------


def test_asset_route_starts_multi_stage_run(monkeypatch):
    started: list[dict] = []

    async def fake_get_ticket(ticket_id):
        return {**TICKET, "description": "<p>Drops every hour</p>"}

    async def fake_assets(ticket_id):
        return [{**ASSET, "tray_device_uid": "dev-uid"}]

    async def fake_device(uid):
        return dict(DEVICE)

    async def allowed(ticket):
        return True

    async def fake_start(**kwargs):
        started.append(kwargs)

    from app.repositories import tickets as tickets_repo
    from app.repositories import tray as tray_repo

    monkeypatch.setattr(tickets_repo, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(tickets_repo, "list_ticket_assets", fake_assets)
    monkeypatch.setattr(tray_repo, "get_device_by_uid", fake_device)
    monkeypatch.setattr(tickets_routes.ai_consent, "is_ai_allowed_for_ticket", allowed)
    monkeypatch.setattr(ts, "start_asset_troubleshoot", fake_start)
    monkeypatch.setattr(
        tray_service, "build_troubleshoot_llm_config", lambda model=None: dict(LLM)
    )

    response = asyncio.run(
        tickets_routes.troubleshoot_ticket_asset(
            ticket_id=77, asset_id=1, payload=None, current_user={"id": 1}
        )
    )
    assert response.status == "started"
    assert response.command_id is None
    (call,) = started
    assert "Drops every hour" in call["problem"]
    assert call["device"]["device_uid"] == "dev-uid"


def test_troubleshooter_notes_are_the_ai_commenter_type():
    assert tray_service.is_troubleshoot_agent_reply(
        {"author_id": None, "author_email": tray_service.TROUBLESHOOT_AGENT_EMAIL}
    )
    # A real user with the same address is not the AI agent.
    assert not tray_service.is_troubleshoot_agent_reply(
        {"author_id": 3, "author_email": tray_service.TROUBLESHOOT_AGENT_EMAIL}
    )
    assert not tray_service.is_troubleshoot_agent_reply(
        {"author_id": None, "author_email": "someone@example.com"}
    )


def test_ticket_template_renders_ai_commenter_type():
    template = (
        Path(__file__).resolve().parents[1] / "app" / "templates" / "admin" / "ticket_detail.html"
    ).read_text(encoding="utf-8")
    assert "{% set reply_kind = 'ai' if reply.is_ai else" in template
    assert 'data-message-kind="{{ reply_kind }}"' in template
    assert "('ai', 'AI', " in template


# ---------------------------------------------------------------------------
# Optional public web search
# ---------------------------------------------------------------------------


def test_web_search_disabled_by_default(rec, monkeypatch):
    called = []

    async def fake_research(terms):
        called.append(terms)
        return []

    monkeypatch.setattr(ts.troubleshoot_web_search, "research", fake_research)
    monkeypatch.setattr(ts.troubleshoot_web_search, "is_enabled", lambda: False)
    rec.chat_responses = [_research_response(), _plan_response([])]
    _run()
    assert called == []
    assert "Public web" not in rec.notes[0]


def test_web_search_pages_feed_plan_and_kb_note(rec, monkeypatch):
    searched = []

    async def fake_research(terms):
        searched.append(list(terms))
        return [
            {
                "title": "Fix Wi-Fi drops",
                "url": "https://example.com/wifi",
                "snippet": "Reset the adapter",
                "content": "1. Reset the network adapter 2. Update the driver",
            },
            {"title": "Unrelated", "url": "https://example.com/other", "snippet": "", "content": "x"},
        ]

    monkeypatch.setattr(ts.troubleshoot_web_search, "is_enabled", lambda: True)
    monkeypatch.setattr(ts.troubleshoot_web_search, "research", fake_research)
    plan = json.loads(_plan_response([]).strip("`").removeprefix("json\n"))
    plan["web_sources"] = [
        {"id": "web-1", "steps": ["Reset the network adapter", "Update the driver"]},
        {"id": "web-9", "steps": ["unknown page"]},
    ]
    rec.chat_responses = [_research_response(), json.dumps(plan)]
    result = _run()

    # Only the generic search terms leave the server, never the ticket text.
    assert searched == [["wifi drops"]]
    assert 'href="https://example.com/wifi"' in rec.notes[0]
    plan_messages = rec.chats[1]
    assert "web_sources" in plan_messages[0]["content"]
    assert "Reset the network adapter 2." in plan_messages[1]["content"]
    assert result["web_sources"] == [
        {
            "title": "Fix Wi-Fi drops",
            "url": "https://example.com/wifi",
            "steps": ["Reset the network adapter", "Update the driver"],
        }
    ]
    kb_note = rec.notes[2]
    assert "knowledge base article" in kb_note
    assert "<code>https://example.com/wifi</code>" in kb_note
    assert "<ol><li>Reset the network adapter</li><li>Update the driver</li></ol>" in kb_note


def test_web_search_failure_is_noted_and_run_continues(rec, monkeypatch):
    async def boom(terms):
        raise ValueError("TROUBLESHOOT_WEB_SEARCH_URL is not set")

    monkeypatch.setattr(ts.troubleshoot_web_search, "is_enabled", lambda: True)
    monkeypatch.setattr(ts.troubleshoot_web_search, "research", boom)
    rec.chat_responses = [_research_response(), _plan_response([])]
    assert _run() is not None
    assert "Public web search failed" in rec.notes[0]
    assert "TROUBLESHOOT_WEB_SEARCH_URL" in rec.notes[0]


def test_html_to_text_keeps_steps_and_drops_scripts():
    from app.services import troubleshoot_web_search as web

    title, text = web.html_to_text(
        "<html><head><title>Fix &amp; repair</title><script>alert(1)</script></head>"
        "<body><nav>Menu</nav><h1>Steps</h1><ol><li>Restart</li><li>Update</li></ol></body></html>"
    )
    assert title == "Fix & repair"
    assert "alert" not in text and "Menu" not in text
    assert text.splitlines() == ["Steps", "Restart", "Update"]


def test_fetch_page_text_refuses_private_addresses():
    from app.services import troubleshoot_web_search as web

    assert asyncio.run(web.fetch_page_text("http://127.0.0.1/admin")) == ""
    assert asyncio.run(web.fetch_page_text("http://169.254.169.254/latest/meta-data")) == ""


def test_searxng_and_brave_results_are_parsed(monkeypatch):
    import httpx
    from types import SimpleNamespace

    from app.services import troubleshoot_web_search as web

    settings = SimpleNamespace(
        troubleshoot_web_search_url="https://search.example",
        troubleshoot_web_search_api_key="key",
    )
    monkeypatch.setattr(web, "get_settings", lambda: settings)

    async def ok(url, **kwargs):
        return url

    monkeypatch.setattr(web, "validate_outbound_url_async", ok)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "search.example":
            assert request.url.params["format"] == "json"
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"title": "Fix it", "url": "https://a.example/x", "content": "steps"},
                        {"title": "Bad", "url": "file:///etc/passwd"},
                    ]
                },
            )
        assert request.headers["X-Subscription-Token"] == "key"
        return httpx.Response(
            200,
            json={"web": {"results": [{"title": "Brave", "url": "https://b.example", "description": "d"}]}},
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await web._search_searxng(client, "wifi"), await web._search_brave(client, "wifi")

    searx, brave = asyncio.run(run())
    assert searx == [{"title": "Fix it", "url": "https://a.example/x", "snippet": "steps"}]
    assert brave == [{"title": "Brave", "url": "https://b.example", "snippet": "d"}]


def _tar_gz(files):
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, text in files:
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_tar_bundle_with_one_file_per_log_is_read():
    bundle = _tar_gz(
        [
            ("System.log", "### System Log\n2024-05-01 [Information] id=1 boot\n"),
            (
                "Microsoft-Windows-WLAN-AutoConfig_Operational.log",
                "### Microsoft-Windows-WLAN-AutoConfig/Operational Log\n2024-05-01 [Error] id=8002 failed\n",
            ),
        ]
    )
    assert ts.is_tar_bundle(bundle)
    assert not ts.is_tar_bundle(gzip.compress(BUNDLE_TEXT.encode()))
    sections = ts.split_log_sections(ts.decompress_log_bundle(bundle))
    assert sections == {
        "System": "2024-05-01 [Information] id=1 boot",
        "Microsoft-Windows-WLAN-AutoConfig/Operational": "2024-05-01 [Error] id=8002 failed",
    }


def test_tar_bundle_is_attached_as_tar_gz(rec, completion):
    _complete(log_bundle=_Upload(_tar_gz([("System.log", "### System Log\nline\n")])))
    assert completion["attached"][0]["original_filename"].endswith(".tar.gz")


# ---------------------------------------------------------------------------
# Log files named by articles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "platform", "expected"),
    [
        ("file:C:\\Windows\\Logs\\CBS\\CBS.log", "windows", "file:C:\\Windows\\Logs\\CBS\\CBS.log"),
        ("file:c:/windows/inf/setupapi.dev.log", "windows", "file:c:\\windows\\inf\\setupapi.dev.log"),
        ("file:%windir%\\debug\\NetSetup.LOG", "windows", "file:C:\\Windows\\debug\\NetSetup.LOG"),
        (
            "file:%TEMP%\\Outlook Logging\\*.txt",
            "windows",
            "file:C:\\Users\\*\\AppData\\Local\\Temp\\Outlook Logging\\*.txt",
        ),
        ("file:C:\\Windows\\CCM\\Logs\\AppEnforce*.log", "unknown", "file:C:\\Windows\\CCM\\Logs\\AppEnforce*.log"),
        ("file:~/Library/Logs/DiagnosticReports/*.ips", "macos", "file:/Users/*/Library/Logs/DiagnosticReports/*.ips"),
        ("file:/var/log/install.log", "macos", "file:/var/log/install.log"),
        # Common Microsoft application log folders.
        (
            "file:%LOCALAPPDATA%\\Microsoft\\Office\\Logs\\*.log",
            "windows",
            "file:C:\\Users\\*\\AppData\\Local\\Microsoft\\Office\\Logs\\*.log",
        ),
        (
            "file:C:\\Users\\*\\AppData\\Local\\Microsoft\\OneDrive\\setup\\logs\\Install.log",
            "windows",
            "file:C:\\Users\\*\\AppData\\Local\\Microsoft\\OneDrive\\setup\\logs\\Install.log",
        ),
        (
            "file:%APPDATA%\\Microsoft\\Teams\\logs.txt",
            "windows",
            "file:C:\\Users\\*\\AppData\\Roaming\\Microsoft\\Teams\\logs.txt",
        ),
        (
            "file:~/Library/Containers/com.microsoft.Outlook/Data/Library/Logs/*.log",
            "macos",
            "file:/Users/*/Library/Containers/com.microsoft.Outlook/Data/Library/Logs/*.log",
        ),
        (
            "file:/Users/*/Library/Application Support/Microsoft/Teams/logs.txt",
            "macos",
            "file:/Users/*/Library/Application Support/Microsoft/Teams/logs.txt",
        ),
        # Refused: outside the log folders, traversal, wrong type, wrong platform.
        ("file:C:\\Windows\\System32\\config\\SAM", "windows", None),
        ("file:C:\\Windows\\Logs\\..\\System32\\config\\SAM.log", "windows", None),
        ("file:C:\\Windows\\Logs\\CBS\\CBS.log:stream", "windows", None),
        ("file:C:\\*\\Logs\\CBS.log", "windows", None),
        ("file:C:\\Users\\bob\\Documents\\passwords.txt", "windows", None),
        ("file:C:\\Windows\\Temp\\script.ps1", "windows", None),
        ("file:\\\\server\\share\\a.log", "windows", None),
        ("file:/etc/passwd", "macos", None),
        ("file:/var/log/system.log", "windows", None),
        ("System", "windows", None),
    ],
)
def test_normalise_file_source(source, platform, expected):
    assert ts.normalise_file_source(source, platform) == expected


def test_microsoft_app_log_folders_are_offered_to_the_planner():
    windows = ts.allowed_log_file_roots("windows")
    for folder in (
        "C:\\Users\\*\\AppData\\Local\\Microsoft\\Office\\Logs",
        "C:\\Users\\*\\AppData\\Local\\Microsoft\\OneDrive\\logs",
        "C:\\Users\\*\\AppData\\Local\\Microsoft\\Olk",
        "C:\\Users\\*\\AppData\\Local\\Microsoft\\TeamsMeetingAddin",
    ):
        assert windows[folder]
    macos = ts.allowed_log_file_roots("macos")
    assert macos["/Users/*/Library/Containers/*/Data/Library/Logs"]
    assert macos["/Users/*/Library/Application Support/Microsoft/Teams"]


def test_log_file_roots_match_tray_agent():
    go_source = (
        Path(__file__).resolve().parents[1] / "tray" / "internal" / "agent" / "logfiles.go"
    ).read_text(encoding="utf-8")
    windows_block = go_source.split("var WindowsLogFileRoots = []string{", 1)[1].split("\n}", 1)[0]
    mac_block = go_source.split("var MacOSLogFileRoots = []string{", 1)[1].split("\n}", 1)[0]
    assert re.findall(r"`([^`]+)`,", windows_block) == list(ts.WINDOWS_LOG_FILE_ROOTS)
    assert re.findall(r'"([^"]+)",', mac_block) == list(ts.MACOS_LOG_FILE_ROOTS)
    go_extensions = re.search(r"\(\?i\)\\\.\(([^)]+)\)", go_source).group(1).split("|")
    assert ", ".join("." + ext for ext in go_extensions) == ts.LOG_FILE_EXTENSIONS


def test_plan_requests_log_files_named_by_articles(rec):
    rec.chat_responses = [
        _research_response(),
        _plan_response(
            [
                {"source": "System", "reason": "Driver errors", "hours": 24},
                {"source": "file:%SystemRoot%\\INF\\setupapi.dev.log", "reason": "Driver install failures"},
                {"source": "file:C:\\Windows\\System32\\drivers\\etc\\hosts", "reason": "not a log"},
            ]
        ),
    ]
    plan = _run()
    assert [r["source"] for r in plan["log_requests"]] == ["System", "file:C:\\Windows\\INF\\setupapi.dev.log"]
    (dispatch,) = rec.dispatched
    assert dispatch["payload"]["log_requests"] == plan["log_requests"]
    plan_system = rec.chats[1][0]["content"]
    assert "ALLOWED_LOG_FILE_FOLDERS" in plan_system
    assert "C:\\Windows\\CCM\\Logs" in plan_system
    assert "/Library/Logs" not in plan_system


def test_analysis_maps_each_collected_file_to_its_request(rec):
    command = _collect_command()
    payload = json.loads(command["payload_json"])
    payload["log_requests"] = [
        {"source": "file:C:\\Windows\\CCM\\Logs\\AppEnforce*.log", "reason": "App install failures", "hours": 24}
    ]
    command["payload_json"] = json.dumps(payload)
    log_text = (
        "### file:C:\\WINDOWS\\CCM\\Logs\\AppEnforce.log Log\n[file modified]\nUnmatched exit code (1603)\n\n"
        "### file:C:\\WINDOWS\\CCM\\Logs\\AppEnforce-20240501.log Log\n[file modified]\nOlder run\n\n"
    )
    rec.chat_responses = [json.dumps({"summary": "MSI 1603", "solutions": ["Repair the app"]})]
    asyncio.run(
        ts.analyse_collected_logs(
            ticket_id=77, command=command, log_text=log_text, endpoint_label="laptop-01", llm=LLM
        )
    )
    user_prompt = rec.chats[0][1]["content"]
    assert user_prompt.count("App install failures") == 2
    assert "default log set" not in user_prompt
    assert "Unmatched exit code (1603)" in user_prompt


def test_owner_can_allow_extra_log_folders(rec, monkeypatch):
    settings = ts.get_settings()
    monkeypatch.setattr(
        settings,
        "troubleshoot_log_folders_windows",
        "C:\\ProgramData\\Vendor\\Logs; C:/Program Files/Vendor/logs\nC:\;C:\\Users\\*;C:\\ProgramData\\Ven*\\Logs",
    )
    monkeypatch.setattr(settings, "troubleshoot_log_folders_macos", "/opt/vendor/logs;/opt")
    assert ts.extra_log_folders("windows") == ["C:\\ProgramData\\Vendor\\Logs", "C:\\Program Files\\Vendor\\logs"]
    assert ts.extra_log_folders("macos") == ["/opt/vendor/logs"]
    assert ts.normalise_file_source("file:C:\\ProgramData\\Vendor\\Logs\\agent.log", "windows") == (
        "file:C:\\ProgramData\\Vendor\\Logs\\agent.log"
    )
    assert ts.normalise_file_source("file:C:\\ProgramData\\Vendor\\agent.log", "windows") is None

    rec.chat_responses = [
        _research_response(),
        _plan_response([{"source": "file:C:\\Program Files\\Vendor\\logs\\*.log", "reason": "Vendor agent errors"}]),
    ]
    plan = _run()
    assert plan["log_requests"][0]["source"] == "file:C:\\Program Files\\Vendor\\logs\\*.log"
    (dispatch,) = rec.dispatched
    assert dispatch["payload"]["extra_log_folders"] == ts.extra_log_folders("windows")
    assert "C:\\ProgramData\\Vendor\\Logs: Added by this portal's owner" in rec.chats[1][0]["content"]


def test_extra_log_folders_off_by_default():
    assert ts.extra_log_folders("windows") == []
    assert ts.extra_log_folders("macos") == []


# ---------------------------------------------------------------------------
# Stored event logs are used instead of collecting them from the endpoint
# ---------------------------------------------------------------------------


def _stored_entry(message, *, level=2, event_id=8002, minutes_ago=30):
    return {
        "event_id": event_id,
        "level": level,
        "provider": "Microsoft-Windows-WLAN-AutoConfig",
        "message": message,
        "time_created": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes_ago),
    }


@pytest.fixture
def stored(monkeypatch):
    state = {
        "enabled": True,
        "agent": {"id": 9, "company_id": 3, "asset_id": 1, "last_seen_utc": datetime.now(timezone.utc).replace(tzinfo=None)},
        "logs": ["Application", "System", "Microsoft-Windows-WLAN-AutoConfig/Operational"],
        "max_level": 4,
        "entries": [_stored_entry("Wireless connection failed for user@example.com password=hunter2")],
        "queries": [],
    }

    async def enabled():
        return state["enabled"]

    async def get_asset_agent(asset_id):
        return state["agent"]

    async def collection_for(company_id, asset_id):
        assert (company_id, asset_id) == (3, 1)
        return {"logs": list(state["logs"]), "max_level": state["max_level"]}

    async def list_entries(**kwargs):
        state["queries"].append(kwargs)
        return list(state["entries"])

    monkeypatch.setattr(ts.rmm_event_logs, "enabled", enabled)
    monkeypatch.setattr(ts.rmm_event_logs, "collection_for", collection_for)
    monkeypatch.setattr(ts.rmm_repo, "get_asset_agent", get_asset_agent)
    monkeypatch.setattr(ts.rmm_event_logs_repo, "list_entries", list_entries)
    return state


_ANALYSIS_RESPONSE = json.dumps({"summary": "Driver drops the connection.", "solutions": ["Update the driver"]})


def test_stored_event_logs_replace_endpoint_collection(rec, stored):
    rec.chat_responses = [
        _research_response(),
        _plan_response(
            [{"source": "Microsoft-Windows-WLAN-AutoConfig/Operational", "reason": "Disconnect reasons", "hours": 6}]
        ),
        _ANALYSIS_RESPONSE,
    ]
    _run()

    # Nothing is requested from the endpoint; the stored copy is analysed now.
    assert rec.dispatched == []
    (query,) = stored["queries"]
    assert query["company_id"] == 3 and query["asset_id"] == 1
    assert query["log_name"] == "Microsoft-Windows-WLAN-AutoConfig/Operational"
    assert "stored in MyPortal" in rec.notes[1]
    assert "Stage 3 of 4" in rec.notes[2] and "stored copies" in rec.notes[2]
    assert "Stage 4 of 4" in rec.notes[3] and "Update the driver" in rec.notes[3]
    prompt = rec.chats[2][1]["content"]
    assert "Wireless connection failed" in prompt and "Disconnect reasons" in prompt
    assert "stored by MyPortal" in prompt
    # Stored logs are scrubbed like the tray agent's.
    assert "user@example.com" not in prompt and "hunter2" not in prompt
    assert "[REDACTED_EMAIL]" in prompt


def test_only_unstored_logs_are_requested_from_the_endpoint(rec, stored):
    rec.chat_responses = [
        _research_response(),
        _plan_response(
            [
                {"source": "System", "reason": "Kernel-Power events", "hours": 12},
                {"source": "Microsoft-Windows-DNS-Client/Operational", "reason": "DNS failures", "hours": 12},
                {"source": "file:C:\\Windows\\Logs\\CBS\\CBS.log", "reason": "Servicing", "hours": 12},
            ]
        ),
    ]
    _run()

    (dispatch,) = rec.dispatched
    payload = dispatch["payload"]
    assert [r["source"] for r in payload["log_requests"]] == [
        "Microsoft-Windows-DNS-Client/Operational",
        "file:C:\\Windows\\Logs\\CBS\\CBS.log",
    ]
    context = payload[tray_service.SERVER_CONTEXT_KEY]
    assert context[ts.STORED_LOGS_KEY]["requests"][0]["source"] == "System"
    assert "requested 2 log source(s)" in rec.notes[2]

    # Stage 4 combines the device's bundle with the stored copy.
    rec.chat_responses = [_ANALYSIS_RESPONSE]
    command = {"payload_json": payload}
    asyncio.run(
        ts.analyse_collected_logs(
            ticket_id=77,
            command=command,
            log_text="### Microsoft-Windows-DNS-Client/Operational Log\n2024-05-01 [Error] id=1014 timeout\n",
            endpoint_label="laptop-01",
            llm=LLM,
        )
    )
    prompt = rec.chats[-1][1]["content"]
    assert "Kernel-Power events" in prompt and "Wireless connection failed" in prompt
    assert "DNS failures" in prompt and "id=1014 timeout" in prompt


@pytest.mark.parametrize(
    "change",
    [
        {"enabled": False},
        {"agent": None},
        {"agent": {"company_id": 4, "last_seen_utc": datetime.now(timezone.utc).replace(tzinfo=None)}},
        {"agent": {"company_id": 3, "last_seen_utc": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2)}},
        {"logs": ["Application"]},
        {"max_level": 3},  # the endpoint still has the information events
    ],
)
def test_endpoint_is_used_when_stored_logs_cannot_stand_in(stored, change):
    stored.update(change)
    requests = [{"source": "System", "reason": "r", "hours": 6}]
    assert asyncio.run(ts.split_stored_log_requests(requests, company_id=3, asset_id=1)) == ([], requests)


def test_retention_shorter_than_the_window_uses_the_endpoint(stored, monkeypatch):
    monkeypatch.setattr(ts.get_settings(), "event_log_retention_days", 1)
    requests = [{"source": "System", "reason": "r", "hours": 48}, {"source": "Application", "reason": "r", "hours": 6}]
    stored_requests, remote = asyncio.run(ts.split_stored_log_requests(requests, company_id=3, asset_id=1))
    assert [r["source"] for r in stored_requests] == ["Application"]
    assert [r["source"] for r in remote] == ["System"]


def test_stored_only_command_is_analysed_without_a_bundle(stored, monkeypatch):
    scheduled = []
    monkeypatch.setattr(ts, "_schedule", lambda coro, **kw: (scheduled.append(kw), coro.close()))
    command = {
        "payload_json": {
            "log_requests": [],
            tray_service.SERVER_CONTEXT_KEY: {
                ts.STORED_LOGS_KEY: {"company_id": 3, "asset_id": 1, "requests": [{"source": "System", "hours": 6}]}
            },
        }
    }
    assert ts.schedule_log_analysis(ticket_id=77, command=command, log_bytes=b"", endpoint_label="x")
    assert not ts.schedule_log_analysis(
        ticket_id=77, command={"payload_json": {"log_requests": []}}, log_bytes=b"", endpoint_label="x"
    )
    assert len(scheduled) == 1


def test_scrub_log_text_matches_tray_rules():
    text = ts.scrub_log_text("Authorization: Bearer abc\ntoken from 10.0.0.1, api_key=xyz AKIAABCDEFGHIJKLMNOP")
    assert "abc" not in text and "10.0.0.1" not in text and "xyz" not in text
    assert "Authorization: [REDACTED]" in text
    assert "[REDACTED_IP]" in text and "[REDACTED_AWS_KEY]" in text


def test_read_stored_logs_from_the_event_log_database(monkeypatch):
    from app.core.event_log_database import EventLogDatabase

    async def scenario():
        database = EventLogDatabase(sqlite_path=":memory:")
        monkeypatch.setattr(ts.rmm_event_logs_repo, "event_log_db", database)
        await database.ensure_connected()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await ts.rmm_event_logs_repo.insert_entries([
            {
                "company_id": 3, "asset_id": 1, "agent_id": 9, "log_name": "System", "record_id": record_id,
                "event_id": 41, "level": 1, "provider": "Kernel-Power", "computer": "PC-01",
                "message": f"Rebooted   without a clean shutdown ({record_id})",
                "time_created": now - timedelta(hours=hours), "received_at": now,
            }
            for record_id, hours in ((1, 1), (2, 30))
        ])
        try:
            return await ts.read_stored_logs(
                {"company_id": 3, "asset_id": 1, "requests": [{"source": "System", "hours": 24}]}
            )
        finally:
            await database.disconnect()

    text = asyncio.run(scenario())
    sections = ts.split_log_sections(text)
    assert list(sections) == ["System"]
    # Only the window is read, one line per event like the tray agent's.
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC \[Critical\] id=41 Kernel-Power: "
        r"Rebooted without a clean shutdown \(1\)",
        sections["System"],
    )

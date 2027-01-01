import json
from urllib.parse import unquote

import httpx
import pytest

from config.settings import Settings
from config.user_settings import UserConfiguration
from src.integrations import workiq_auth
from src.integrations.graph_collector import GraphCollector, GraphError
from src.integrations.mcp_client import MCPClient

SUBS = {
    "start_datetime": "2026-11-15T00:00:00+01:00",
    "end_datetime": "2026-11-16T00:00:00+01:00",
    "timezone": "Europe/Berlin",
}
NEXT = "https://graph.microsoft.com/v1.0/me/next-page"


def make_collector(handler, **options):
    requests, waits = [], []

    def respond(request):
        requests.append(request)
        return handler(request)

    async def token():
        return "synthetic-token"

    async def sleep(seconds):
        waits.append(seconds)

    collector = GraphCollector(
        token, sleep=sleep, **options,
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    return collector, requests, waits


def email(subject, hour):
    return {"subject": subject, "receivedDateTime": f"2026-11-15T{hour:02}:00:00Z",
            "sentDateTime": f"2026-11-15T{hour:02}:00:00Z", "bodyPreview": "text"}


async def test_emails_follow_pages_and_authenticate_to_graph():
    def handler(request):
        if request.url.path.endswith("/next-page"):
            return httpx.Response(200, json={"value": [email("Second", 9)]})
        if "/inbox/" in request.url.path:
            return httpx.Response(200, json={"value": [email("First", 8)], "@odata.nextLink": NEXT})
        return httpx.Response(200, json={"value": []})

    collector, requests, _ = make_collector(handler)
    records = await collector.collect("emails", SUBS)

    assert [record["subject"] for record in records] == ["First", "Second"]
    assert {request.url.host for request in requests} == {"graph.microsoft.com"}
    assert {request.headers["authorization"] for request in requests} == {"Bearer synthetic-token"}
    assert "receivedDateTime ge 2026-11-14T23:00:00Z" in unquote(str(requests[0].url))


async def test_token_is_not_sent_to_a_page_address_elsewhere():
    def handler(request):
        return httpx.Response(200, json={
            "value": [], "@odata.nextLink": "https://graph.microsoft.com.evil.example/v1.0/x",
        })

    collector, requests, _ = make_collector(handler)
    with pytest.raises(GraphError, match="unexpected page address"):
        await collector.collect("events", SUBS)
    assert len(requests) == 1


async def test_throttling_waits_as_told_and_then_succeeds():
    replies = [
        httpx.Response(429, headers={"Retry-After": "7"}),
        httpx.Response(503),
        httpx.Response(200, json={"value": []}),
    ]
    collector, _, waits = make_collector(lambda request: replies.pop(0))
    assert await collector.collect("events", SUBS) == []
    assert waits == [7, 2]


@pytest.mark.parametrize("status,expected", [
    (401, "sign in again"),
    (403, r"HTTP 403 for calendar events \(ErrorAccessDenied\)\. An administrator"),
    (500, r"HTTP 500 for calendar events \(ErrorAccessDenied\)$"),
])
async def test_errors_are_actionable_without_quoting_content(status, expected):
    body = {"error": {"code": "ErrorAccessDenied", "message": "private mailbox detail"}}
    collector, _, _ = make_collector(lambda request: httpx.Response(status, json=body))
    with pytest.raises(GraphError, match=expected) as caught:
        await collector.collect("events", SUBS)
    assert "private" not in str(caught.value)


async def test_chats_stop_at_the_day_and_read_messages_without_select():
    def handler(request):
        url = unquote(str(request.url))
        if "/me/chats/active/messages" in url:
            assert "$top=50" in url and "createdDateTime lt 2026-11-15T23:00:00Z" in url
            return httpx.Response(200, json={"value": [
                {"id": "m1", "createdDateTime": "2026-11-15T10:00:00Z", "body": {"content": "<b>Hi</b>"},
                 "from": {"user": {"displayName": "Sam"}}},
                {"id": "m0", "createdDateTime": "2026-11-13T10:00:00Z", "body": {"content": "Old"}},
            ]})
        assert "$select" not in url and "$filter" not in url
        return httpx.Response(200, json={"@odata.nextLink": NEXT, "value": [
            {"id": "empty", "lastMessagePreview": None},
            {"id": "active", "topic": "Acme",
             "lastMessagePreview": {"createdDateTime": "2026-11-15T10:00:00Z"}},
            {"id": "quiet", "lastMessagePreview": {"createdDateTime": "2026-11-10T10:00:00Z"}},
        ]})

    collector, requests, _ = make_collector(handler)
    records = await collector.collect("chats", SUBS)

    assert [(r["chat"], r["from"], r["preview"]) for r in records] == [("Acme", "Sam", "Hi")]
    assert len(requests) == 2  # The list stops at the first quiet chat.


def make_client(tmp_path, source):
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({
        "servers": {},
        "operations": {"send_review": {"server": "x", "tool": "send"}},
    }), encoding="utf-8")
    return MCPClient(config, settings=Settings(m365_source=source, _env_file=None))


async def test_source_setting_routes_activity_without_editing_mcp_files(tmp_path, monkeypatch):
    seen = []

    async def collect(self, resource, substitutions):
        seen.append(resource)
        return [{"from": "graph"}]

    monkeypatch.setattr(GraphCollector, "collect", collect)
    graph = make_client(tmp_path, "Graph")
    assert await graph.call("chats", SUBS) == [{"from": "graph"}]
    assert seen == ["chats"] and graph.operation_disabled("send_review")
    none = make_client(tmp_path, "none")
    assert await none.call("emails", SUBS) == [] and seen == ["chats"]
    default = make_client(tmp_path, "")
    assert not default.operation_disabled("send_review")
    with pytest.raises(ValueError, match="not configured"):
        await default.call("emails", SUBS)


def test_graph_sign_in_requests_only_read_scopes(monkeypatch):
    class FakeApp:
        def __init__(self, **kwargs):
            pass

    monkeypatch.setattr(workiq_auth, "PublicClientApplication", FakeApp)
    monkeypatch.setattr(workiq_auth, "_auths", {})
    monkeypatch.setenv("TENANT_ID", "11111111-1111-4111-8111-111111111111")
    monkeypatch.setenv("CLIENT_ID", "22222222-2222-4222-8222-222222222222")

    graph, workiq = workiq_auth.get_graph_auth(), workiq_auth.get_workiq_auth()

    assert graph is workiq_auth.get_graph_auth() and graph is not workiq
    assert [scope.rsplit("/", 1)[-1] for scope in graph.scopes] == [
        "Mail.Read", "Calendars.Read", "Chat.Read",
    ]


def test_saved_settings_need_tenant_ids_only_for_microsoft_365():
    values = {"azure_openai_endpoint": "https://x.openai.azure.com", "azure_openai_deployment_name": "d"}
    assert UserConfiguration(**values, m365_source="none", tenant_id="", client_id="").tenant_id is None
    with pytest.raises(ValueError, match="tenant and client IDs"):
        UserConfiguration(**values, m365_source="graph")

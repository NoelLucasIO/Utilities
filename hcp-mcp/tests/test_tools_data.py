import json

import httpx
import pytest
import respx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from hcp_mcp.config import Settings
from hcp_mcp.runtime import Runtime
from hcp_mcp.tools_data import register_data_tools
from tests.conftest import no_sleep

NS = "https://dev.t1.hcp.example.com/rest"
QURL = "https://t1.hcp.example.com/query"


@pytest.fixture
def server(cluster):
    settings = Settings(profile="data", token="t", bind="127.0.0.1", port=8711, allowed_hosts=(),
                        clusters={"lab": cluster})
    mcp = MCPServer("hcp-data")
    register_data_tools(mcp, Runtime(settings, sleep=no_sleep))
    return mcp


def payload(result):
    assert not result.is_error, result.content[0].text
    text = result.content[0].text
    try:
        return json.loads(text)
    except ValueError:
        return text


async def call_error(server, name, args):
    """Direct call_tool raises ToolError; over the protocol it becomes an is_error result."""
    with pytest.raises(ToolError) as ei:
        await server.call_tool(name, args)
    return str(ei.value).split(": ", 1)[1]


@respx.mock
async def test_delete_without_confirm_is_dry_run(server):
    route = respx.delete(f"{NS}/smoke/a.txt").mock(return_value=httpx.Response(200))
    out = payload(await server.call_tool("delete_object", {"namespace": "dev", "path": "smoke/a.txt"}))
    assert out["dry_run"] is True and out["would_send"]["method"] == "DELETE"
    assert out["would_send"]["url"] == f"{NS}/smoke/a.txt"
    assert not route.called


@respx.mock
async def test_delete_outside_allowlist_refused(server):
    route = respx.delete("https://prod.t1.hcp.example.com/rest/a").mock(return_value=httpx.Response(200))
    msg = await call_error(server, "delete_object", {"namespace": "prod", "path": "a", "confirm": True})
    assert "allowlist" in msg and not route.called


@respx.mock
async def test_put_object_confirm_executes(server):
    route = respx.put(f"{NS}/smoke/a.txt").mock(return_value=httpx.Response(201))
    out = payload(await server.call_tool("put_object", {"namespace": "dev", "path": "smoke/a.txt",
                                                        "content": "hello", "confirm": True}))
    assert out["status"] == 201 and route.calls[0].request.content == b"hello"


@respx.mock
async def test_latched_tool_returns_auth_latched(server):
    route = respx.get(f"{NS}/").mock(return_value=httpx.Response(401))
    assert (await call_error(server, "list_objects", {"namespace": "dev"})).startswith("AUTH_LATCHED")
    assert (await call_error(server, "list_objects", {"namespace": "dev"})).startswith("AUTH_LATCHED")
    assert route.call_count == 1


@respx.mock
async def test_ping_makes_exactly_one_request(server):
    route = respx.post(QURL).mock(return_value=httpx.Response(200, json={"queryResult": {
        "resultSet": [], "status": {"code": "COMPLETE", "totalResults": 4}}}))
    out = payload(await server.call_tool("ping", {}))
    assert route.call_count == 1 and out["ok"] is True and out["objects_visible"] == 4


async def test_unknown_cluster_error(server):
    assert "unknown cluster" in await call_error(server, "ping", {"cluster": "nope"})


@respx.mock
async def test_list_objects_markdown_redacted(server):
    respx.get(f"{NS}/").mock(return_value=httpx.Response(200, text=(
        '<directory path="/rest"><entry urlName="t1-notes.txt" utf8Name="t1-notes.txt" type="object" size="3"/></directory>')))
    out = payload(await server.call_tool("list_objects", {"namespace": "dev", "format": "markdown", "redact": True}))
    assert out.startswith("| name |") and "hcp.example.com" not in out


@respx.mock
async def test_mqe_object_query_builds_namespace_clause(server):
    route = respx.post(QURL).mock(return_value=httpx.Response(200, json={"queryResult": {
        "resultSet": [], "status": {"code": "COMPLETE", "totalResults": 0}}}))
    await server.call_tool("mqe_object_query", {"namespace": "dev", "size_min": 10})
    body = json.loads(route.calls[0].request.content)
    assert body["object"]["query"] == '+namespace:"dev.t1" +size:[10 TO *]'


async def test_no_session_id_argument(server):
    for tool in await server.list_tools():
        assert "session_id" not in json.dumps(tool.input_schema)

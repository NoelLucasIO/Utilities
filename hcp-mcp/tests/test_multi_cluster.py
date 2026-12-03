"""Two clusters behind one server: tools default to the first configured cluster, not a fixed name."""
import json

import httpx
import pytest
import respx
from mcp.server.mcpserver import MCPServer

from hcp_mcp.config import ClusterConfig, Settings
from hcp_mcp.runtime import Runtime
from hcp_mcp.tools_admin import register_admin_tools
from hcp_mcp.tools_data import register_data_tools
from tests.conftest import no_sleep


def _data_cluster(name, domain):
    return ClusterConfig(name=name, domain=domain, user="u", password="pw#Secret1",
                         hash="sha256", tenant="t1", write_allowlist=("dev",))


def _admin_cluster(name, domain):
    return ClusterConfig(name=name, domain=domain, user="admin", password="pw#Secret1",
                         hash="sha256", tenant=None, write_allowlist=())


@pytest.fixture
def data_server(tmp_path):
    settings = Settings(profile="data", token="t", bind="127.0.0.1", port=8711, allowed_hosts=(),
                        clusters={"hcp01": _data_cluster("hcp01", "hcp1.example.com"),
                                  "hcp02": _data_cluster("hcp02", "hcp2.example.com")},
                        default_cluster="hcp01")
    mcp = MCPServer("hcp-data")
    register_data_tools(mcp, Runtime(settings, sleep=no_sleep, state_dir=str(tmp_path)))
    return mcp


@pytest.fixture
def admin_server(tmp_path):
    settings = Settings(profile="admin", token="t", bind="127.0.0.1", port=8712, allowed_hosts=(),
                        clusters={"hcp01": _admin_cluster("hcp01", "hcp1.example.com"),
                                  "hcp02": _admin_cluster("hcp02", "hcp2.example.com")},
                        default_cluster="hcp01")
    mcp = MCPServer("hcp-admin")
    register_admin_tools(mcp, Runtime(settings, sleep=no_sleep, state_dir=str(tmp_path)))
    return mcp


def _result(result):
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


QUERY_OK = {"queryResult": {"resultSet": [], "status": {"code": "COMPLETE", "totalResults": 1}}}


@respx.mock
async def test_data_tools_default_to_first_configured_cluster(data_server):
    one = respx.post("https://t1.hcp1.example.com/query").mock(return_value=httpx.Response(200, json=QUERY_OK))
    out = _result(await data_server.call_tool("ping", {}))
    assert one.call_count == 1 and out["cluster"] == "hcp01"


@respx.mock
async def test_data_tools_reach_second_cluster_by_name(data_server):
    two = respx.post("https://t1.hcp2.example.com/query").mock(return_value=httpx.Response(200, json=QUERY_OK))
    out = _result(await data_server.call_tool("ping", {"cluster": "hcp02"}))
    assert two.call_count == 1 and out["cluster"] == "hcp02"


@respx.mock
async def test_admin_tools_default_to_first_configured_cluster(admin_server):
    one = respx.get("https://admin.hcp1.example.com:9090/mapi/tenants").mock(
        return_value=httpx.Response(200, json={"name": ["a"]}))
    out = _result(await admin_server.call_tool("ping", {}))
    assert one.call_count == 1 and out["cluster"] == "hcp01"


@respx.mock
async def test_admin_tools_reach_second_cluster_by_name(admin_server):
    two = respx.get("https://admin.hcp2.example.com:9090/mapi/tenants").mock(
        return_value=httpx.Response(200, json={"name": ["a", "b"]}))
    out = _result(await admin_server.call_tool("ping", {"cluster": "hcp02"}))
    assert two.call_count == 1 and out == {"ok": True, "cluster": "hcp02", "tenants": 2}


async def test_no_tool_hardcodes_a_cluster_name(data_server, admin_server):
    for server in (data_server, admin_server):
        for tool in await server.list_tools():
            prop = tool.input_schema.get("properties", {}).get("cluster")
            if prop is not None:
                assert prop.get("default") is None, f"{tool.name} defaults cluster to {prop.get('default')!r}"

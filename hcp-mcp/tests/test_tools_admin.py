import json

import httpx
import pytest
import respx
from mcp.server.mcpserver import MCPServer

from hcp_mcp.config import Settings
from hcp_mcp.runtime import Runtime
from hcp_mcp.tools_admin import register_admin_tools
from tests.conftest import no_sleep

BASE = "https://admin.hcp.example.com:9090/mapi"
GiB = 1024**3


@pytest.fixture
def server(admin_cluster):
    settings = Settings(profile="admin", token="t", bind="127.0.0.1", port=8712, allowed_hosts=(),
                        clusters={"lab": admin_cluster})
    mcp = MCPServer("hcp-admin")
    register_admin_tools(mcp, Runtime(settings, sleep=no_sleep))
    return mcp


def payload(result):
    assert not result.is_error
    text = result.content[0].text
    try:
        return json.loads(text)
    except ValueError:
        return text


@respx.mock
async def test_admin_ping_one_request(server):
    route = respx.get(f"{BASE}/tenants").mock(return_value=httpx.Response(200, json={"name": ["a", "b"]}))
    out = payload(await server.call_tool("ping", {}))
    assert route.call_count == 1 and out == {"ok": True, "cluster": "lab", "tenants": 2}


@respx.mock
async def test_capacity_report_markdown_redacted(server):
    respx.get(f"{BASE}/tenants").mock(return_value=httpx.Response(200, json={"name": ["acme"]}))
    respx.get(f"{BASE}/tenants/acme").mock(return_value=httpx.Response(200, json={
        "hardQuota": "100.00 GB", "softQuota": 80, "administrationAllowed": True}))
    respx.get(f"{BASE}/tenants/acme/statistics").mock(return_value=httpx.Response(200, json={
        "storageCapacityUsed": 50 * GiB}))
    respx.get(f"{BASE}/tenants/acme/namespaces").mock(return_value=httpx.Response(200, json={"name": ["finance"]}))
    respx.get(f"{BASE}/tenants/acme/namespaces/finance").mock(return_value=httpx.Response(200, json={
        "hardQuota": "50.00 GB", "softQuota": 85}))
    respx.get(f"{BASE}/tenants/acme/namespaces/finance/statistics").mock(return_value=httpx.Response(200, json={
        "storageCapacityUsed": 25 * GiB}))
    respx.get(f"{BASE}/tenants/acme/chargebackReport").mock(return_value=httpx.Response(200, json={
        "chargebackData": [{"systemName": "hcp.example.com", "tenantName": "acme", "namespaceName": "finance",
                            "startTime": f"2026-12-0{d + 1}T00:00:00-0500", "storageCapacityUsed": (23 + d) * GiB}
                           for d in range(3)]}))
    out = payload(await server.call_tool("capacity_report", {"format": "markdown", "redact": True}))
    assert out.startswith("| scope |")
    assert "acme" not in out and "finance" not in out and "tenant-1/namespace-1" in out
    assert "| 50.0 |" in out  # finance: 25 of 50 GiB

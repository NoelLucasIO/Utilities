import json

import httpx
import pytest
import respx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from hcp_mcp.config import Settings
from hcp_mcp.runtime import Runtime
from hcp_mcp.tools_admin import register_admin_tools
from tests.conftest import no_sleep

BASE = "https://admin.hcp.example.com:9090/mapi"


@pytest.fixture
def rt(admin_cluster):
    return Runtime(Settings(profile="admin", token="t", bind="127.0.0.1", port=8712, allowed_hosts=(),
                            clusters={"lab": admin_cluster}), sleep=no_sleep)


@pytest.fixture
def server(rt):
    mcp = MCPServer("hcp-admin")
    register_admin_tools(mcp, rt)
    return mcp


def payload(result):
    assert not result.is_error
    return json.loads(result.content[0].text)


async def call_error(server, name, args):
    with pytest.raises(ToolError) as ei:
        await server.call_tool(name, args)
    return str(ei.value).split(": ", 1)[1]


TENANT_ARGS = {"name": "acme", "hard_quota_gb": 100, "soft_quota_pct": 85, "admin_user": "acme-admin",
               "admin_password_ref": "HCP_MCP_TENANT_PW_ACME"}


@respx.mock
async def test_create_tenant_dry_run_redacts_password(server, monkeypatch):
    monkeypatch.setenv("HCP_MCP_TENANT_PW_ACME", "Sup3r#Secret")
    route = respx.put(f"{BASE}/tenants").mock(return_value=httpx.Response(200))
    out = payload(await server.call_tool("create_tenant", TENANT_ARGS))
    assert out["dry_run"] is True and not route.called
    assert "Sup3r#Secret" not in json.dumps(out)
    assert out["would_send"]["body"]["hardQuota"] == "100.00 GB"
    assert out["would_send"]["params"]["password"] == "<from HCP_MCP_TENANT_PW_ACME>"


@respx.mock
async def test_create_tenant_confirm_puts(server, monkeypatch):
    monkeypatch.setenv("HCP_MCP_TENANT_PW_ACME", "Sup3r#Secret")
    route = respx.put(f"{BASE}/tenants").mock(return_value=httpx.Response(200))
    out = payload(await server.call_tool("create_tenant", {**TENANT_ARGS, "confirm": True}))
    req = route.calls[0].request
    assert req.url.params["username"] == "acme-admin" and req.url.params["password"] == "Sup3r#Secret"
    assert req.url.params["forcePasswordChange"] == "true"
    assert json.loads(req.content)["name"] == "acme" and out["created"] == "acme"


async def test_create_tenant_missing_password_ref(server, monkeypatch):
    monkeypatch.delenv("HCP_MCP_TENANT_PW_ACME", raising=False)
    assert "HCP_MCP_TENANT_PW_ACME" in await call_error(server, "create_tenant", {**TENANT_ARGS, "confirm": True})


@respx.mock
async def test_create_namespace_tenant_not_managed(server, rt):
    respx.get(f"{BASE}/tenants/acme").mock(return_value=httpx.Response(200, json={"administrationAllowed": True}))
    respx.put(f"{BASE}/tenants/acme/namespaces").mock(return_value=httpx.Response(
        403, headers={"X-HCP-ErrorMessage": "Access denied: tenant is not managed by the system"}))
    msg = await call_error(server, "create_namespace", {"tenant": "acme", "name": "finance",
                                                        "hard_quota_gb": 10, "confirm": True})
    assert "allow system-level users to manage this tenant" in msg
    assert rt.latched() == {"lab": False}


@respx.mock
async def test_create_namespace_precheck_administration_allowed(server):
    respx.get(f"{BASE}/tenants/acme").mock(return_value=httpx.Response(200, json={"administrationAllowed": False}))
    put = respx.put(f"{BASE}/tenants/acme/namespaces").mock(return_value=httpx.Response(200))
    msg = await call_error(server, "create_namespace", {"tenant": "acme", "name": "finance", "hard_quota_gb": 10})
    assert "allow system-level users to manage this tenant" in msg and not put.called


@respx.mock
async def test_create_namespace_confirm_body(server):
    respx.get(f"{BASE}/tenants/acme").mock(return_value=httpx.Response(200, json={"administrationAllowed": True}))
    put = respx.put(f"{BASE}/tenants/acme/namespaces").mock(return_value=httpx.Response(200))
    await server.call_tool("create_namespace", {"tenant": "acme", "name": "finance", "hard_quota_gb": 10,
                                                "search_enabled": True, "confirm": True})
    body = json.loads(put.calls[0].request.content)
    assert body == {"name": "finance", "hardQuota": "10.00 GB", "softQuota": 85, "searchEnabled": True,
                    "indexingEnabled": True, "customMetadataIndexingEnabled": False, "description": ""}


async def test_update_quota_validates_soft_pct_range(server):
    for bad in (5, 96):
        assert "10 and 95" in await call_error(server, "update_quota", {"tenant": "acme", "soft_quota_pct": bad})


@respx.mock
async def test_update_quota_namespace_post(server):
    post = respx.post(f"{BASE}/tenants/acme/namespaces/finance").mock(return_value=httpx.Response(200))
    await server.call_tool("update_quota", {"tenant": "acme", "namespace": "finance", "hard_quota_gb": 20,
                                            "confirm": True})
    assert json.loads(post.calls[0].request.content) == {"hardQuota": "20.00 GB"}


@respx.mock
async def test_reset_auth_latch_requires_confirm(server, rt):
    respx.get(f"{BASE}/tenants").mock(return_value=httpx.Response(401))
    with pytest.raises(ToolError):
        await server.call_tool("ping", {})
    assert rt.latched() == {"lab": True}
    out = payload(await server.call_tool("reset_auth_latch", {}))
    assert out["dry_run"] is True and rt.latched() == {"lab": True}
    payload(await server.call_tool("reset_auth_latch", {"confirm": True}))
    assert rt.latched() == {"lab": False}

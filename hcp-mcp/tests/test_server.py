import httpx
import pytest

from hcp_mcp.server import build_app, build_mcp, metrics_token

DATA_ONLY = {"list_objects", "stat_object", "get_object", "mqe_object_query", "put_object", "delete_object"}
ADMIN_ONLY = {"list_tenants", "capacity_report", "create_tenant", "create_namespace", "update_quota",
              "reset_auth_latch", "chargeback_report", "node_health"}


def env(tmp_path, profile):
    f = tmp_path / "hcp.env"
    f.write_text("HCP_DOMAIN=hcp.example.com\nHCP_USER=u\nHCP_PASSWORD=p#1\nHCP_HASH=sha256\n"
                 + ("HCP_TENANT=t1\n" if profile == "data" else ""))
    return {"HCP_MCP_PROFILE": profile, "HCP_MCP_TOKEN": "tok", "HCP_MCP_LAB_ENV": str(f)}


async def tool_names(environ):
    mcp, _ = build_mcp(environ)
    return {t.name for t in await mcp.list_tools()}


async def test_data_profile_has_no_admin_tools(tmp_path):
    names = await tool_names(env(tmp_path, "data"))
    assert DATA_ONLY <= names and not (ADMIN_ONLY & names)


async def test_admin_profile_has_no_data_tools(tmp_path):
    names = await tool_names(env(tmp_path, "admin"))
    assert ADMIN_ONLY <= names and not (DATA_ONLY & names)


@pytest.fixture
def client(tmp_path):
    app = build_app(env(tmp_path, "data"))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8711")


async def test_missing_token_401(client):
    r = await client.post("/mcp", json={})
    assert r.status_code == 401 and r.headers["WWW-Authenticate"] == "Bearer"
    r = await client.post("/mcp", json={}, headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401


async def test_health_open(client):
    r = await client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["profile"] == "data"
    assert "p#1" not in r.text


async def test_metrics_requires_token(client):
    assert (await client.get("/metrics")).status_code == 401
    r = await client.get("/metrics", headers={"Authorization": f"Bearer {metrics_token('tok')}"})
    assert r.status_code == 200 and 'hcp_mcp_auth_latched{cluster="lab"} 0' in r.text


async def test_instructions_mention_confirm_and_latch(tmp_path):
    mcp, _ = build_mcp(env(tmp_path, "admin"))
    assert "confirm=true" in mcp.instructions and "AUTH_LATCHED" in mcp.instructions

import httpx
import pytest

from vsp1o_mcp.server import build_app, metrics_token

from conftest import TOKEN


@pytest.fixture
def app(lab_env):
    tmp, env = lab_env
    return build_app({"VSP1O_MCP_PROFILE": "ops", "VSP1O_MCP_TOKEN": TOKEN, "VSP1O_MCP_LAB_ENV": env,
                      "VSP1O_MCP_STATE_DIR": str(tmp)})


async def test_front_door(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8723") as c:
        h = await c.get("/health")
        assert h.status_code == 200 and h.json() == {"status": "ok", "profile": "ops", "latched": {"lab": False}}
        assert (await c.post("/mcp", json={})).status_code == 401
        assert (await c.post("/mcp", json={}, headers={"Authorization": "Bearer wrong"})).status_code == 401
        # the MCP token does not open /metrics and the metrics token does not open /mcp
        assert (await c.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}"})).status_code == 401
        m = await c.get("/metrics", headers={"Authorization": f"Bearer {metrics_token(TOKEN)}"})
        assert m.status_code == 200 and 'vsp1o_mcp_auth_latched{cluster="lab"} 0' in m.text
        assert (await c.post("/mcp", json={}, headers={"Authorization": f"Bearer {metrics_token(TOKEN)}"})).status_code == 401

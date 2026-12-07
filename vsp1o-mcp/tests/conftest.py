import os

import pytest

from vsp1o_mcp.server import build_mcp

TOKEN = "test-token-0123456789"


@pytest.fixture
def lab_env(tmp_path):
    key = tmp_path / "platform_key"
    key.write_text("not a real key\n")
    env = tmp_path / "lab.env"
    env.write_text("\n".join([
        "VSP1O_ACCESS_DOMAIN=vsp1o.example.com", "VSP1O_REGION=r1",
        "VSP1O_CLIENT_ID=vsp1o-mcp", "VSP1O_CLIENT_SECRET=client-secret-value",
        "VSP1O_S3_ACCESS_KEY=AKIAEXAMPLE", "VSP1O_S3_SECRET_KEY=s3-secret-value",
        "VSP1O_NODES=10.0.0.11,10.0.0.12,10.0.0.13", f"VSP1O_SSH_KEY={key}", "VSP1O_LAB=true", ""]))
    return tmp_path, str(env)


@pytest.fixture
def make(lab_env):
    tmp, env = lab_env

    def _make(profile, **extra):
        environ = {"VSP1O_MCP_PROFILE": profile, "VSP1O_MCP_TOKEN": TOKEN, "VSP1O_MCP_LAB_ENV": env,
                   "VSP1O_MCP_STATE_DIR": str(tmp / "state"), **extra}
        os.makedirs(tmp / "state", exist_ok=True)
        return build_mcp(environ)
    return _make


async def call(_mcp, _tool, **args):
    """Call a tool's function directly (tool errors come back as (False, message)); the MCP wire
    path is covered separately in test_server.py."""
    from mcp.server.mcpserver.exceptions import ToolError
    fn = _mcp._tool_manager.get_tool(_tool).fn
    try:
        return True, await fn(**args)
    except ToolError as exc:
        return False, str(exc)

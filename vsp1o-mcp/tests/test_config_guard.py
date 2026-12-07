import pytest
from mcp.server.mcpserver.exceptions import ToolError

from vsp1o_mcp.config import load_settings
from vsp1o_mcp.guard import check_allowlist, dry_run, require_ack, scrub
from vsp1o_mcp.latch import AuthLatched, Latch


def settings(env_path, profile, **kw):
    return load_settings({"VSP1O_MCP_PROFILE": profile, "VSP1O_MCP_TOKEN": "x" * 20,
                          "VSP1O_MCP_LAB_ENV": env_path, **kw})


def test_profiles_and_ports(lab_env):
    _, env = lab_env
    for profile, port in (("admin", 8721), ("data", 8722), ("ops", 8723)):
        s = settings(env, profile)
        assert s.port == port and s.bind == "127.0.0.1"
    c = settings(env, "admin").clusters["lab"]
    assert c.mapi_base == "https://admin.r1.vsp1o.example.com/mapi"
    assert c.token_url.startswith("https://admin.gms.vsp1o.example.com/ui/auth/realms/vsp-object/")
    assert c.login_kind == "client_credentials"
    # each profile only carries its own secrets
    assert c.s3_secret_key is None and c.ssh_key is None
    assert settings(env, "data").clusters["lab"].write_allowlist == ("mcp-scratch",)


def test_missing_settings_are_named(tmp_path):
    env = tmp_path / "e.env"
    env.write_text("VSP1O_ACCESS_DOMAIN=Bad Domain\nVSP1O_REGION=r1\nVSP1O_SSH_KEY=/nonexistent\n")
    with pytest.raises(ValueError) as e:
        settings(str(env), "ops")
    for word in ("VSP1O_ACCESS_DOMAIN", "VSP1O_NODES", "VSP1O_SSH_KEY"):
        assert word in str(e.value)
    with pytest.raises(ValueError, match="VSP1O_MCP_TOKEN"):
        load_settings({"VSP1O_MCP_PROFILE": "admin", "VSP1O_MCP_TOKEN": "short"})


def test_scrub_and_gates():
    body = {"storageComponentConfig": {"accessKey": "AK", "secretKey": "SK", "host": "h"},
            "privateKey": "-----BEGIN", "list": [{"password": "p"}]}
    s = scrub(body)
    assert s["storageComponentConfig"] == {"accessKey": "<redacted>", "secretKey": "<redacted>", "host": "h"}
    assert s["privateKey"] == "<redacted>" and s["list"][0]["password"] == "<redacted>"
    assert body["storageComponentConfig"]["secretKey"] == "SK"          # original untouched
    d = dry_run("x", {"a": 1}, one_way=True, acknowledge_with="t")
    assert d["dry_run"] and d["one_way"] and "acknowledge='t'" in d["to_execute"]
    with pytest.raises(ToolError):
        require_ack("bucket/key", "bucket/other")
    require_ack("bucket/key", "bucket/key")
    with pytest.raises(ToolError, match="allowlist"):
        check_allowlist(("mcp-scratch",), "prod")


def test_latch_persists_and_resets_on_new_material(tmp_path):
    a = Latch("t", ("u", "secret1"), str(tmp_path))
    with pytest.raises(AuthLatched):
        raise a.trip("refused")
    b = Latch("t", ("u", "secret1"), str(tmp_path))           # restart, same credential
    with pytest.raises(AuthLatched):
        b.check()
    Latch("t", ("u", "secret2"), str(tmp_path)).check()       # credential changed: clear
    assert "secret1" not in (tmp_path / "latch-t.json").read_text()


def test_render_empty_and_markdown():
    from vsp1o_mcp.output import render
    assert render([], "markdown") == "(no rows)"
    assert render([{"a": "x|y"}], "markdown").splitlines()[2] == "| x\\|y |"

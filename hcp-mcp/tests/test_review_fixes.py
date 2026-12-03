"""Regression tests for the final-review findings (C1-C3, I1-I7)."""
import asyncio
import hashlib
import json
import logging

import httpx
import pytest
import respx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from hcp_mcp import mapi, rest
from hcp_mcp.client import AuthLatched, HcpClient, is_auth_failure
from hcp_mcp.config import ClusterConfig, Settings, parse_env_file
from hcp_mcp.output import Redactor
from hcp_mcp.runtime import Runtime
from hcp_mcp.server import build_app, configure_logging, metrics_token
from hcp_mcp.tools_admin import register_admin_tools
from hcp_mcp.tools_data import register_data_tools
from tests.conftest import no_sleep

BASE = "https://admin.hcp.example.com:9090/mapi"
NS = "https://dev.t1.hcp.example.com/rest"


def server_for(cluster, profile, **kw):
    s = Settings(profile=profile, token="t", bind="127.0.0.1", port=1, allowed_hosts=(),
                 clusters={"lab": cluster})
    mcp = MCPServer("x")
    rt = Runtime(s, sleep=no_sleep, **kw)
    (register_data_tools if profile == "data" else register_admin_tools)(mcp, rt)
    return mcp, rt


# --- C1: no request URLs (or the passwords in them) in the logs -------------------------
@respx.mock
async def test_create_tenant_password_not_logged(admin_cluster, monkeypatch, caplog):
    configure_logging("INFO")
    monkeypatch.setenv("HCP_MCP_TENANT_PW_ACME", "S3cr3t#pw")
    respx.put(f"{BASE}/tenants").mock(return_value=httpx.Response(200))
    mcp, _ = server_for(admin_cluster, "admin")
    with caplog.at_level(logging.DEBUG if False else logging.INFO):
        await mcp.call_tool("create_tenant", {"name": "acme", "hard_quota_gb": 1, "admin_user": "a",
                                              "admin_password_ref": "HCP_MCP_TENANT_PW_ACME", "confirm": True})
    assert "S3cr3t" not in caplog.text and "hcp.example.com" not in caplog.text
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


# --- C2: names can't steer the HCP token to another host -------------------------------
@pytest.mark.parametrize("bad", ["attacker.example.net/x#", "a.b", "../x", "", "x?y", "a b"])
def test_namespace_injection_rejected(cluster, bad):
    with pytest.raises(ValueError):
        rest.object_url(cluster, bad, "a.txt")


def test_mapi_path_parts_validated():
    with pytest.raises(ValueError):
        mapi.tenant_path("../tenants", "x/y")


@respx.mock
async def test_get_object_bad_namespace_sends_nothing(cluster):
    route = respx.route().mock(return_value=httpx.Response(200))
    mcp, _ = server_for(cluster, "data")
    with pytest.raises(ToolError):
        await mcp.call_tool("get_object", {"namespace": "attacker.example.net/x#", "path": "a"})
    assert not route.called


# --- C3: concurrent calls spend at most one failed login -------------------------------
async def test_concurrent_auth_failure_single_request(cluster):
    calls = 0

    async def slow_401(request):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(401)

    c = HcpClient(cluster, sleep=no_sleep, transport=httpx.MockTransport(slow_401))
    results = await asyncio.gather(*(c.request("GET", f"{NS}/") for _ in range(5)), return_exceptions=True)
    assert calls == 1 and all(isinstance(r, AuthLatched) for r in results)


async def test_concurrency_allowed_after_success(cluster):
    inflight = peak = 0

    async def ok(request):
        nonlocal inflight, peak
        inflight += 1
        peak = max(peak, inflight)
        await asyncio.sleep(0.02)
        inflight -= 1
        return httpx.Response(200)

    c = HcpClient(cluster, sleep=no_sleep, transport=httpx.MockTransport(ok))
    await c.request("GET", f"{NS}/")
    await asyncio.gather(*(c.request("GET", f"{NS}/") for _ in range(4)))
    assert peak > 1


# --- I1a: the latch survives a restart unless the credential changed ----------------------
async def test_latch_persists_across_restart(cluster, tmp_path):
    c1 = HcpClient(cluster, sleep=no_sleep, state_dir=str(tmp_path),
                   transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    with pytest.raises(AuthLatched):
        await c1.request("GET", f"{NS}/")
    sent = []
    c2 = HcpClient(cluster, sleep=no_sleep, state_dir=str(tmp_path),
                   transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200)))
    assert c2.latched
    with pytest.raises(AuthLatched):
        await c2.request("GET", f"{NS}/")
    assert not sent
    changed = ClusterConfig(**{**cluster.__dict__, "password": "new-password"})
    assert not HcpClient(changed, sleep=no_sleep, state_dir=str(tmp_path)).latched
    c2.reset_latch()
    assert not HcpClient(cluster, sleep=no_sleep, state_dir=str(tmp_path)).latched


# --- I1b: /metrics has its own derived token ---------------------------------------------
async def test_metrics_token_separate(tmp_path):
    f = tmp_path / "e"
    f.write_text("HCP_DOMAIN=d\nHCP_USER=u\nHCP_PASSWORD=p\nHCP_HASH=sha256\n")
    app = build_app({"HCP_MCP_PROFILE": "admin", "HCP_MCP_TOKEN": "tok", "HCP_MCP_LAB_ENV": str(f)})
    mt = metrics_token("tok")
    assert mt == hashlib.sha256(b"tok:metrics").hexdigest()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as c:
        assert (await c.get("/metrics", headers={"Authorization": "Bearer tok"})).status_code == 401
        assert (await c.get("/metrics", headers={"Authorization": f"Bearer {mt}"})).status_code == 200
        assert (await c.post("/mcp", json={}, headers={"Authorization": f"Bearer {mt}"})).status_code == 401


# --- I2: permission 403s don't latch ---------------------------------------------------
@pytest.mark.parametrize("msg,auth", [
    ("User is not authorized to perform this operation", False),
    ("Search is disabled for this namespace", False),
    ("Namespace is locked by retention", False),
    ("Authentication failed", True),
    ("Invalid password", True),
    ("User account is disabled", True),
])
def test_403_classifier(msg, auth):
    assert is_auth_failure(httpx.Response(403, headers={"X-HCP-ErrorMessage": msg})) is auth


# --- I3: quoted values keep spaces and '#' ---------------------------------------------
def test_quoted_value_with_space_hash(tmp_path):
    f = tmp_path / "e"
    f.write_text('A="abc #1"\nB=\'a b\'   # comment\nC="x"y\n')
    env = parse_env_file(str(f))
    assert env["A"] == "abc #1" and env["B"] == "a b" and env["C"] == '"x"y'


# --- I4: namespace growth from a tenant-level chargeback (real HCP 10.1 shape) ------------
def test_capacity_namespace_growth_from_tenant_chargeback():
    from datetime import datetime, timezone
    from pathlib import Path
    from hcp_mcp.capacity import build_report
    rows = json.loads((Path(__file__).parent / "fixtures" / "mapi_chargeback_day.json").read_text())["chargebackData"]
    out = build_report([{"scope": "t1/dev", "used_bytes": 20 * 1024**2, "hard_quota_bytes": 50 * 1024**3,
                         "soft_quota_pct": 85}], rows, datetime(2026, 12, 5, tzinfo=timezone.utc))
    assert out[0]["growth_bytes_per_day"] and out[0]["growth_bytes_per_day"] > 0


# --- I5: create_tenant only reads HCP_MCP_TENANT_PW_* variables ---------------------------
async def test_create_tenant_password_ref_restricted(admin_cluster):
    mcp, _ = server_for(admin_cluster, "admin")
    with pytest.raises(ToolError, match="HCP_MCP_TENANT_PW_"):
        await mcp.call_tool("create_tenant", {"name": "acme", "hard_quota_gb": 1, "admin_user": "a",
                                              "admin_password_ref": "HCP_MCP_TOKEN"})


# --- I6: list_objects is bounded --------------------------------------------------------
@respx.mock
async def test_list_objects_limit_offset(cluster):
    entries = "".join(f'<entry urlName="f{i}" utf8Name="f{i}" type="object" size="1"/>' for i in range(5))
    respx.get(f"{NS}/").mock(return_value=httpx.Response(200, text=f"<directory>{entries}</directory>"))
    mcp, _ = server_for(cluster, "data")
    out = json.loads((await mcp.call_tool("list_objects", {"namespace": "dev", "limit": 2, "offset": 2})).content[0].text)
    assert [e["name"] for e in out["entries"]] == ["f2", "f3"]
    assert out["total"] == 5 and out["truncated"] is True and out["next_offset"] == 4


# --- I7: redaction --------------------------------------------------------------------
def test_redact_keeps_keys_and_versions_and_maps_foreign_hosts(cluster):
    r = Redactor.for_cluster(cluster, ["name"])
    out = r.redact({"name": "name", "version": "10.1.1.14", "softwareVersion": "10.1.1.14",
                    "remote": "https://hcp02.other.org:9090/mapi", "ip": "203.0.113.9"})
    assert set(out) == {"name", "version", "softwareVersion", "remote", "ip"}
    assert out["name"] == "namespace-1" and out["version"] == "10.1.1.14" and out["softwareVersion"] == "10.1.1.14"
    assert "other.org" not in out["remote"] and "host-1" in out["remote"]
    assert out["ip"] == "10.0.0.1"


async def test_node_and_replication_tools_take_redact(admin_cluster):
    mcp, _ = server_for(admin_cluster, "admin")
    tools = {t.name: t for t in await mcp.list_tools()}
    for name in ("node_health", "replication_status"):
        assert "redact" in json.dumps(tools[name].input_schema)


# --- Task 10: a private CA (the lab's vTM certificate) --------------------------------------
def test_ca_file_setting_builds_ssl_context(tmp_path):
    import ssl
    import certifi
    from hcp_mcp.client import tls_verify
    from hcp_mcp.config import load_settings
    f = tmp_path / "e"
    f.write_text(f"HCP_DOMAIN=d\nHCP_USER=u\nHCP_PASSWORD=p\nHCP_HASH=sha256\nHCP_CA_FILE={certifi.where()}\n")
    c = load_settings({"HCP_MCP_PROFILE": "admin", "HCP_MCP_TOKEN": "t", "HCP_MCP_LAB_ENV": str(f)}).clusters["lab"]
    assert c.ca_file == certifi.where()
    ctx = tls_verify(c)
    assert isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_ca_file_missing_fails_at_startup(tmp_path):
    from hcp_mcp.config import load_settings
    f = tmp_path / "e"
    f.write_text("HCP_DOMAIN=d\nHCP_USER=u\nHCP_PASSWORD=p\nHCP_HASH=sha256\nHCP_CA_FILE=/nonexistent/ca.pem\n")
    with pytest.raises(ValueError, match="HCP_CA_FILE"):
        load_settings({"HCP_MCP_PROFILE": "admin", "HCP_MCP_TOKEN": "t", "HCP_MCP_LAB_ENV": str(f)})


def test_no_ca_file_uses_default_verification(cluster):
    from hcp_mcp.client import tls_verify
    assert tls_verify(cluster) is True


# --- Task 10: HCP 10.1 rejects a query that is just "*" (leading wildcard) -------------------
def test_match_all_query_has_no_leading_wildcard():
    from hcp_mcp import mqe
    q, _ = mqe.build_query(None)
    assert not q.lstrip("+(").startswith("*") and q == mqe.MATCH_ALL


@respx.mock
async def test_ping_query_has_no_leading_wildcard(cluster):
    route = respx.post("https://t1.hcp.example.com/query").mock(return_value=httpx.Response(200, json={
        "queryResult": {"resultSet": [], "status": {"code": "COMPLETE", "totalResults": 0}}}))
    mcp, _ = server_for(cluster, "data")
    await mcp.call_tool("ping", {})
    q = json.loads(route.calls[0].request.content)["object"]["query"]
    assert not q.lstrip("+(").startswith("*")


# --- Task 10: bare 403s after a verified login are permission refusals, bounded ----------------
async def test_bare_403_after_verified_login_is_permission_error(cluster):
    from hcp_mcp.client import HcpError
    responses = iter([httpx.Response(200), httpx.Response(403), httpx.Response(200), httpx.Response(403)])
    c = HcpClient(cluster, sleep=no_sleep, transport=httpx.MockTransport(lambda r: next(responses)))
    await c.request("GET", f"{NS}/")
    with pytest.raises(HcpError) as ei:
        await c.request("GET", "https://t1.hcp.example.com/proc")
    assert ei.value.status == 403 and not c.latched
    await c.request("GET", f"{NS}/")             # a success in between resets the count
    with pytest.raises(HcpError):
        await c.request("GET", "https://t1.hcp.example.com/proc")
    assert not c.latched


async def test_two_bare_403s_in_a_row_latch(cluster):
    from hcp_mcp.client import HcpError
    sent = []
    responses = iter([httpx.Response(200), httpx.Response(403), httpx.Response(403), httpx.Response(200)])
    c = HcpClient(cluster, sleep=no_sleep,
                  transport=httpx.MockTransport(lambda r: sent.append(r) or next(responses)))
    await c.request("GET", f"{NS}/")
    with pytest.raises(HcpError):
        await c.request("GET", f"{NS}/a")
    with pytest.raises(AuthLatched):
        await c.request("GET", f"{NS}/b")
    with pytest.raises(AuthLatched):
        await c.request("GET", f"{NS}/c")
    assert len(sent) == 3 and c.latched


async def test_bare_403_before_any_success_latches_immediately(cluster):
    c = HcpClient(cluster, sleep=no_sleep, transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    with pytest.raises(AuthLatched):
        await c.request("GET", f"{NS}/")
    assert c.latched


@respx.mock
async def test_list_namespaces_403_explains(cluster):
    respx.post("https://t1.hcp.example.com/query").mock(return_value=httpx.Response(200, json={
        "queryResult": {"resultSet": [], "status": {"code": "COMPLETE", "totalResults": 0}}}))
    respx.get("https://t1.hcp.example.com/proc").mock(return_value=httpx.Response(403))
    mcp, rt = server_for(cluster, "data")
    await mcp.call_tool("ping", {})
    with pytest.raises(ToolError, match="admin profile"):
        await mcp.call_tool("list_namespaces", {})
    assert rt.latched() == {"lab": False}


# --- Task 10 live-test findings -------------------------------------------------------------
def test_redact_tenant_named_like_the_user_keeps_user_label(admin_cluster):
    """Operator's choice: a tenant that shares the account's name shows as user-N, so the name
    never appears in redacted output under any label."""
    from hcp_mcp.config import ClusterConfig
    c = ClusterConfig(**{**admin_cluster.__dict__, "user": "acme"})
    out = Redactor.for_cluster(c, ["dev"], tenants=["acme", "other"]).redact("acme/dev other")
    assert out == "user-1/namespace-1 tenant-1" and "acme" not in out


@respx.mock
async def test_replication_link_name_with_space_is_encoded(admin_cluster):
    respx.get(f"{BASE}/services/replication").mock(return_value=httpx.Response(200, json={"network": "x"}))
    respx.get(f"{BASE}/services/replication/links").mock(return_value=httpx.Response(200, json={"name": ["HCP01-HCP02 AA"]}))
    link = respx.get(f"{BASE}/services/replication/links/HCP01-HCP02%20AA").mock(
        return_value=httpx.Response(200, json={"name": "HCP01-HCP02 AA", "type": "ACTIVE_ACTIVE"}))
    content = respx.get(f"{BASE}/services/replication/links/HCP01-HCP02%20AA/content").mock(
        return_value=httpx.Response(200, json={"tenants": {"name": ["t1"]}}))
    out = await mapi.replication(HcpClient(admin_cluster, sleep=no_sleep), admin_cluster)
    assert link.called and content.called and out["links"][0]["type"] == "ACTIVE_ACTIVE"


def test_link_name_cannot_escape_the_path():
    with pytest.raises(ValueError):
        mapi.link_path("../../tenants")


@respx.mock
async def test_mqe_markdown_uses_compact_columns(cluster):
    row = {"urlName": "u", "utf8Name": "a.pdf", "objectPath": "/d/a.pdf", "size": 5, "ingestTimeString": "t",
           "hold": False, "retentionString": "Deletion Allowed", "customMetadata": True, "replicated": True,
           "uid": 0, "gid": 0, "permissions": 555, "acl": False}
    respx.post("https://t1.hcp.example.com/query").mock(return_value=httpx.Response(200, json={
        "queryResult": {"resultSet": [row], "status": {"code": "COMPLETE", "totalResults": 1}}}))
    mcp, _ = server_for(cluster, "data")
    out = (await mcp.call_tool("mqe_object_query", {"namespace": "dev", "format": "markdown"})).content[0].text
    header = out.splitlines()[0]
    assert "objectPath" in header and "size" in header and "uid" not in header and "acl" not in header


def test_redact_bare_hostnames_in_host_fields(admin_cluster):
    """Replication link details carry the peer cluster and transport hosts as bare values."""
    link = {"linkName": "HCP01-HCP02 AA", "masterClusterName": "hcp.example.com",
            "nonMasterClusterName": "hcp02.lab.example.org",
            "transportConfig": {"localHostNames": ["192.0.2.5"], "remoteHostNames": ["hcp02-node.lab.example.org"],
                                "remotePort": "5748"},
            "currentPerformanceLevel": "MEDIUM"}
    out = Redactor.for_cluster(admin_cluster, []).redact(link)
    flat = json.dumps(out)
    assert "example.org" not in flat and "hcp.example.com" not in flat and "192.0.2.5" not in flat
    assert out["nonMasterClusterName"].startswith("host-") and out["masterClusterName"] == "cluster-A"
    assert out["currentPerformanceLevel"] == "MEDIUM" and out["transportConfig"]["remotePort"] == "5748"


def test_redact_local_remote_host_fields(admin_cluster):
    """Live MAPI link detail uses connection.localHost / remoteHost."""
    out = Redactor.for_cluster(admin_cluster, []).redact(
        {"connection": {"localHost": "hcp.example.com", "remoteHost": "hcp02.lab.example.org", "remotePort": 5748}})
    assert out["connection"]["remoteHost"].startswith("host-") and "example" not in json.dumps(out)


# --- HEAD headers as HCP 10.1.1.14 actually sends them (captured live 2026-12-03, sanitized) ----
LIVE_HEAD = {
    "Content-Length": "2097152", "Content-Type": "application/pdf", "X-HCP-ACL": "false",
    "X-HCP-Custom-Metadata": "true", "X-HCP-CustomMetadataAnnotations": "default;64", "X-HCP-DPL": "1",
    "X-HCP-Hash": "SHA-256 2274B2CB", "X-HCP-Index": "true", "X-HCP-IngestProtocol": "HTTP",
    "X-HCP-IngestTime": "1796248581", "X-HCP-LabelRetentionHold": "false", "X-HCP-Owner": "user-a",
    "X-HCP-Replicated": "true", "X-HCP-Retention": "0", "X-HCP-RetentionHold": "false",
    "X-HCP-RetentionString": "Deletion Allowed", "X-HCP-Shred": "false", "X-HCP-Size": "2097152",
    "X-HCP-SoftwareVersion": "10.1.1.14", "X-HCP-Type": "object", "X-HCP-VersionId": "114959909245121",
}


@respx.mock
async def test_stat_object_live_header_shape(cluster):
    respx.head(f"{NS}/docs/q3.pdf").mock(return_value=httpx.Response(200, headers=LIVE_HEAD))
    out = await rest.stat_object(HcpClient(cluster, sleep=no_sleep), cluster, "dev", "docs/q3.pdf")
    assert out["custom_metadata"] is True
    assert out["ingest_time"] == "2026-12-02T21:56:21Z"
    assert out["replicated"] is True and out["owner"] == "user-a" and out["label_hold"] is False
    assert out["ingest_protocol"] == "HTTP" and out["dpl"] == 1


@respx.mock
async def test_node_health_empty_list_explains(admin_cluster):
    respx.get(f"{BASE}/nodes/statistics").mock(return_value=httpx.Response(200, json={"requestTime": 1, "nodes": {"node": []}}))
    mcp, _ = server_for(admin_cluster, "admin")
    out = json.loads((await mcp.call_tool("node_health", {})).content[0].text)
    assert out["nodes"] == {"node": []} and "System Management Console" in out["note"]


# --- retries only where repeating can't change the outcome -----------------------------------
@pytest.mark.parametrize("method", ["PUT", "POST", "DELETE"])
async def test_mutation_not_retried_on_5xx_or_timeout(cluster, method):
    for failure in (httpx.Response(503), httpx.ReadTimeout("t")):
        calls = []

        def handler(request, failure=failure):
            calls.append(request)
            if isinstance(failure, Exception):
                raise failure
            return failure
        c = HcpClient(cluster, sleep=no_sleep, transport=httpx.MockTransport(handler))
        with pytest.raises(Exception):
            await c.request(method, f"{NS}/a")
        assert len(calls) == 1, (method, failure)


async def test_mutation_retried_on_connect_error(cluster):
    seq = iter([httpx.ConnectError("refused"), httpx.Response(201)])

    def handler(request):
        r = next(seq)
        if isinstance(r, Exception):
            raise r
        return r
    c = HcpClient(cluster, sleep=no_sleep, transport=httpx.MockTransport(handler))
    assert (await c.request("PUT", f"{NS}/a", content=b"x")).status_code == 201


# --- indexing-lag note only for paths the query could match; writes list is pruned -------------
@respx.mock
async def test_lag_note_only_for_matching_paths(cluster):
    import time
    from hcp_mcp import mqe
    respx.post("https://t1.hcp.example.com/query").mock(return_value=httpx.Response(200, json={
        "queryResult": {"resultSet": [], "status": {"code": "COMPLETE", "totalResults": 0}}}))
    rest.RECENT_WRITES.clear()
    rest.RECENT_WRITES[("lab", "dev", "/smoke/a.txt")] = time.time()
    rest.RECENT_WRITES[("lab", "dev", "/old.txt")] = time.time() - 3600
    c = HcpClient(cluster, sleep=no_sleep)
    other = await mqe.object_query(c, cluster, query='+namespace:"dev.t1" +objectPath:"/other/*"')
    smoke = await mqe.object_query(c, cluster, query='+namespace:"dev.t1" +objectPath:"/smoke/*"')
    assert "note" not in other and smoke["note"] == "indexing lag possible"
    rest._record(cluster, "dev", "x")
    assert ("lab", "dev", "/old.txt") not in rest.RECENT_WRITES
    rest.RECENT_WRITES.clear()


# --- MQE tool: fields exposed, offset bounded --------------------------------------------------
@respx.mock
async def test_mqe_fields_and_offset(cluster):
    route = respx.post("https://t1.hcp.example.com/query").mock(return_value=httpx.Response(200, json={
        "queryResult": {"resultSet": [], "status": {"code": "COMPLETE", "totalResults": 0}}}))
    mcp, _ = server_for(cluster, "data")
    await mcp.call_tool("mqe_object_query", {"namespace": "dev", "fields": ["objectPath", "size"], "offset": -5})
    body = json.loads(route.calls[0].request.content)["object"]
    assert body["objectProperties"] == "objectPath,size" and body["offset"] == 0


# --- preview cut inside a multi-byte character is still text ---------------------------------
@respx.mock
async def test_get_object_utf8_cut_is_text(cluster):
    data = ("é" * 10).encode("utf-8")          # 20 bytes; a 5-byte cap splits a character
    respx.get(f"{NS}/u.txt").mock(return_value=httpx.Response(
        206, content=data[:5], headers={"Content-Type": "text/plain", "X-HCP-Size": "20"}))
    out = await rest.get_object(HcpClient(cluster, sleep=no_sleep), cluster, "dev", "u.txt", max_bytes=5)
    assert out["binary"] is False and out["text"] == "éé" and out["truncated"] is True


# --- metrics: call count alongside the seconds sum ---------------------------------------------
def test_metrics_has_call_seconds_count(cluster):
    from hcp_mcp.server import metrics_text
    s = Settings(profile="data", token="t", bind="127.0.0.1", port=1, allowed_hosts=(), clusters={"lab": cluster})
    rt = Runtime(s, sleep=no_sleep)
    rt.calls[("ping", "ok")] += 2
    rt.seconds["ping"] += 0.5
    text = metrics_text(rt)
    assert 'hcp_mcp_call_seconds_count{tool="ping"} 2' in text

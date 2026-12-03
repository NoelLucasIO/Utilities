"""Replication link health: live status from MAPI (?verbose=true), the tenants a link carries,
and warnings a person would want surfaced (a broken or stalled link, not just its settings)."""
import json
import time

import httpx
import pytest
import respx
from mcp.server.mcpserver import MCPServer

from hcp_mcp import mapi
from hcp_mcp.client import HcpClient
from hcp_mcp.config import Settings
from hcp_mcp.replication import link_health
from hcp_mcp.runtime import Runtime
from hcp_mcp.tools_admin import register_admin_tools
from tests.conftest import no_sleep

BASE = "https://admin.hcp.example.com:9090/mapi"
LINK_URL = f"{BASE}/services/replication/links/HCP01-HCP02%20AA"
NOW_MS = 1_796_330_000_000


def live_link(**over):
    """A link as HCP 10.1 returns it with ?verbose=true (shape captured from the lab)."""
    stats = {"upToDateAsOfString": "2026-12-03T15:31:20-0500", "upToDateAsOfMillis": NOW_MS - 5 * 60_000,
             "bytesPending": 0, "bytesPendingRemote": 56, "objectsPending": 0, "objectsPendingRemote": 1,
             "errors": 0, "errorsPerSecond": 0.0, "operationsPerSecond": 0.01}
    stats.update(over.pop("statistics", {}))
    link = {"name": "HCP01-HCP02 AA", "type": "ACTIVE_ACTIVE", "status": "GOOD",
            "statusMessage": "Synchronizing data", "suspended": False, "statistics": stats,
            "connection": {"localHost": "192.0.2.5", "remoteHost": "192.0.2.13"}}
    link.update(over)
    return link


# --- link_health: pure -------------------------------------------------------------------

def test_healthy_link_summary_and_no_warnings():
    h = link_health(live_link(), tenants=["alpha", "tenant2"], now_ms=NOW_MS)
    assert h == {"name": "HCP01-HCP02 AA", "type": "ACTIVE_ACTIVE", "status": "GOOD",
                 "status_message": "Synchronizing data", "suspended": False,
                 "up_to_date_as_of": "2026-12-03T15:31:20-0500", "lag_minutes": 5.0,
                 "objects_pending": 0, "bytes_pending": 0, "objects_pending_remote": 1,
                 "bytes_pending_remote": 56, "errors": 0, "tenants": ["alpha", "tenant2"],
                 "warnings": []}


def test_status_other_than_good_warns_with_hcp_message():
    h = link_health(live_link(status="BAD", statusMessage="Communication error"), tenants=[], now_ms=NOW_MS)
    assert h["warnings"] == ["status BAD: Communication error"]


def test_suspended_link_warns():
    h = link_health(live_link(suspended=True), tenants=[], now_ms=NOW_MS)
    assert h["warnings"] == ["link is suspended"]


def test_replication_errors_warn():
    h = link_health(live_link(statistics={"errors": 3}), tenants=[], now_ms=NOW_MS)
    assert h["warnings"] == ["3 replication errors"]


def test_lag_beyond_threshold_warns_and_threshold_is_adjustable():
    stale = live_link(statistics={"upToDateAsOfMillis": NOW_MS - 45 * 60_000})
    assert link_health(stale, tenants=[], now_ms=NOW_MS)["warnings"] == [
        "not up to date for 45.0 minutes (threshold 30)"]
    assert link_health(stale, tenants=[], now_ms=NOW_MS, max_lag_minutes=60)["warnings"] == []


def test_link_without_statistics_reports_unknown_lag_without_inventing_one():
    link = live_link()
    del link["statistics"]
    h = link_health(link, tenants=None, now_ms=NOW_MS)
    assert h["lag_minutes"] is None and h["objects_pending"] is None and h["tenants"] is None
    assert h["warnings"] == ["no live statistics from HCP"]


# --- mapi.replication: what is requested -------------------------------------------------------

def _mock_service(content=None, content_status=200):
    respx.get(f"{BASE}/services/replication").mock(return_value=httpx.Response(200, json={"network": "x"}))
    respx.get(f"{BASE}/services/replication/links").mock(
        return_value=httpx.Response(200, json={"name": ["HCP01-HCP02 AA"]}))
    link = respx.get(LINK_URL, params={"verbose": "true"}).mock(return_value=httpx.Response(200, json=live_link()))
    body = content if content is not None else {"tenants": {"name": ["alpha", "tenant2"]}}
    respx.get(f"{LINK_URL}/content").mock(return_value=httpx.Response(content_status, json=body))
    return link


@respx.mock
async def test_replication_asks_for_live_statistics_and_link_content(admin_cluster):
    link = _mock_service()
    out = await mapi.replication(HcpClient(admin_cluster, sleep=no_sleep), admin_cluster)
    assert link.called
    assert out["links"][0]["statistics"]["objectsPendingRemote"] == 1
    assert out["links"][0]["tenants"] == ["alpha", "tenant2"]


@respx.mock
async def test_link_content_missing_on_older_hcp_is_not_fatal(admin_cluster):
    _mock_service(content={}, content_status=404)
    out = await mapi.replication(HcpClient(admin_cluster, sleep=no_sleep), admin_cluster)
    assert out["links"][0]["tenants"] is None


# --- the tool -------------------------------------------------------------------------------

@pytest.fixture
def admin_server(admin_cluster, tmp_path):
    settings = Settings(profile="admin", token="t", bind="127.0.0.1", port=8712, allowed_hosts=(),
                        clusters={"lab": admin_cluster})
    mcp = MCPServer("hcp-admin")
    register_admin_tools(mcp, Runtime(settings, sleep=no_sleep, state_dir=str(tmp_path)))
    return mcp


def _payload(result):
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


@respx.mock
async def test_tool_reports_health_and_collects_warnings(admin_server):
    respx.get(f"{BASE}/services/replication").mock(return_value=httpx.Response(200, json={"network": "x"}))
    respx.get(f"{BASE}/services/replication/links").mock(
        return_value=httpx.Response(200, json={"name": ["HCP01-HCP02 AA"]}))
    now_ms = int(time.time() * 1000)
    respx.get(LINK_URL, params={"verbose": "true"}).mock(return_value=httpx.Response(200, json=live_link(
        status="BAD", statusMessage="Communication error",
        statistics={"upToDateAsOfMillis": now_ms - 2 * 60_000})))
    respx.get(f"{LINK_URL}/content").mock(
        return_value=httpx.Response(200, json={"tenants": {"name": ["alpha"]}}))
    out = _payload(await admin_server.call_tool("replication_status", {}))
    assert out["health"][0]["status"] == "BAD" and out["health"][0]["tenants"] == ["alpha"]
    assert out["warnings"] == ["HCP01-HCP02 AA: status BAD: Communication error"]
    assert out["ok"] is False


@respx.mock
async def test_tool_redacts_carried_tenant_names(admin_server):
    _mock_service(content={"tenants": {"name": ["acme-secret-tenant"]}})
    out = _payload(await admin_server.call_tool("replication_status", {"redact": True}))
    assert "acme-secret-tenant" not in json.dumps(out)
    assert out["health"][0]["tenants"] == ["tenant-1"]

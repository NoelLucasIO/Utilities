import json
from pathlib import Path

import httpx
import respx

from hcp_mcp import mapi
from hcp_mcp.client import HcpClient
from tests.conftest import no_sleep

FIX = Path(__file__).parent / "fixtures"
BASE = "https://admin.hcp.example.com:9090/mapi"


def test_parse_quota():
    assert mapi.parse_quota("100.00 GB") == 100 * 1024**3
    assert mapi.parse_quota("1.50 TB") == int(1.5 * 1024**4)
    assert mapi.parse_quota("None") is None


@respx.mock
async def test_list_tenants_parses_live_shape(admin_cluster):
    route = respx.get(f"{BASE}/tenants").mock(return_value=httpx.Response(200, json={"name": ["tenant-a", "tenant1"]}))
    out = await mapi.list_tenants(HcpClient(admin_cluster, sleep=no_sleep), admin_cluster)
    assert out == ["tenant-a", "tenant1"]
    assert route.calls[0].request.headers["Accept"] == "application/json"


@respx.mock
async def test_namespace_detail_with_usage(admin_cluster):
    respx.get(f"{BASE}/tenants/t1/namespaces/dev").mock(
        return_value=httpx.Response(200, json=json.loads((FIX / "mapi_namespace.json").read_text())))
    respx.get(f"{BASE}/tenants/t1/namespaces/dev/statistics").mock(
        return_value=httpx.Response(200, json=json.loads((FIX / "mapi_statistics.json").read_text())))
    out = await mapi.get_namespace(HcpClient(admin_cluster, sleep=no_sleep), admin_cluster, "t1", "dev")
    assert out["hard_quota_bytes"] == 50 * 1024**3 and out["used_bytes"] == 18354176
    assert out["object_count"] == 7 and out["settings"]["searchEnabled"] is True


@respx.mock
async def test_chargeback_params(admin_cluster):
    route = respx.get(f"{BASE}/tenants/t1/chargebackReport").mock(
        return_value=httpx.Response(200, json={"chargebackData": [{"tenantName": "t1"}]}))
    out = await mapi.chargeback(HcpClient(admin_cluster, sleep=no_sleep), admin_cluster, "t1", None,
                                start="2026-12-01T00:00:00-0500", end=None, granularity="day")
    q = route.calls[0].request.url.params
    assert q["start"] == "2026-12-01T00:00:00-0500" and q["granularity"] == "day" and "end" not in q
    assert out == [{"tenantName": "t1"}]


@respx.mock
async def test_chargeback_namespace_path(admin_cluster):
    route = respx.get(f"{BASE}/tenants/t1/namespaces/dev/chargebackReport").mock(
        return_value=httpx.Response(200, json={"chargebackData": []}))
    await mapi.chargeback(HcpClient(admin_cluster, sleep=no_sleep), admin_cluster, "t1", "dev",
                          start=None, end=None, granularity="total")
    assert route.called

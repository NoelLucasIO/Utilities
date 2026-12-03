import httpx
import pytest
import respx

from hcp_mcp.client import AuthLatched, HcpClient, HcpError, auth_token, is_auth_failure
from tests.conftest import no_sleep

URL = "https://admin.hcp.example.com:9090/mapi/tenants"


def test_token_sha256():
    assert auth_token("u", "p", "sha256") == \
        "dQ==:148de9c5a7a44d19e56cd9ae1a554bf67847afb0c58f6e12fa29ac7ddfca9940"


def test_token_md5():
    assert auth_token("u", "p", "md5") == "dQ==:83878c91171338902e0fe0fb97a8c47a"


@respx.mock
async def test_401_latches_and_no_second_request(cluster):
    route = respx.get(URL).mock(return_value=httpx.Response(401))
    c = HcpClient(cluster, sleep=no_sleep)
    with pytest.raises(AuthLatched):
        await c.request("GET", URL)
    with pytest.raises(AuthLatched):
        await c.request("GET", URL)
    assert route.call_count == 1
    assert c.latched


@respx.mock
async def test_403_without_hcp_headers_latches(cluster):
    route = respx.get(URL).mock(return_value=httpx.Response(403))
    c = HcpClient(cluster, sleep=no_sleep)
    with pytest.raises(AuthLatched):
        await c.request("GET", URL)
    assert route.call_count == 1 and c.latched


@respx.mock
async def test_403_permission_message_does_not_latch(cluster):
    respx.get(URL).mock(return_value=httpx.Response(
        403, headers={"X-HCP-ErrorMessage": "Tenant does not allow system-level management"}))
    c = HcpClient(cluster, sleep=no_sleep)
    with pytest.raises(HcpError) as ei:
        await c.request("GET", URL)
    assert ei.value.status == 403
    assert "system-level" in ei.value.hcp_message
    assert not c.latched


@respx.mock
async def test_5xx_retried_twice_then_raises(cluster):
    route = respx.get(URL).mock(return_value=httpx.Response(503))
    c = HcpClient(cluster, sleep=no_sleep)
    with pytest.raises(HcpError) as ei:
        await c.request("GET", URL)
    assert route.call_count == 3 and ei.value.status == 503


@respx.mock
async def test_timeout_retried(cluster):
    route = respx.get(URL).mock(side_effect=[httpx.ReadTimeout("t"), httpx.Response(200, json={})])
    c = HcpClient(cluster, sleep=no_sleep)
    r = await c.request("GET", URL)
    assert r.status_code == 200 and route.call_count == 2


@respx.mock
async def test_reset_latch(cluster):
    route = respx.get(URL).mock(side_effect=[httpx.Response(401), httpx.Response(200, json={})])
    c = HcpClient(cluster, sleep=no_sleep)
    with pytest.raises(AuthLatched):
        await c.request("GET", URL)
    c.reset_latch()
    assert (await c.request("GET", URL)).status_code == 200
    assert route.call_count == 2


@respx.mock
async def test_sends_hcp_authorization_header(cluster):
    route = respx.get(URL).mock(return_value=httpx.Response(200, json={}))
    await HcpClient(cluster, sleep=no_sleep).request("GET", URL)
    assert route.calls[0].request.headers["Authorization"] == \
        "HCP " + auth_token(cluster.user, cluster.password, "sha256")


@respx.mock
async def test_error_never_contains_password(cluster):
    respx.get(URL).mock(return_value=httpx.Response(500, text="boom pw#Secret1"))
    c = HcpClient(cluster, sleep=no_sleep)
    with pytest.raises(HcpError) as ei:
        await c.request("GET", URL)
    assert "pw#Secret1" not in str(ei.value) and "pw#Secret1" not in repr(ei.value)
    respx.get(URL).mock(return_value=httpx.Response(401))
    with pytest.raises(AuthLatched) as ai:
        await c.request("GET", URL)
    assert "pw#Secret1" not in str(ai.value)


def test_is_auth_failure_401_and_bare_403():
    assert is_auth_failure(httpx.Response(401))
    assert is_auth_failure(httpx.Response(403))
    assert is_auth_failure(httpx.Response(403, headers={"X-HCP-ErrorMessage": "Invalid password"}))
    assert not is_auth_failure(httpx.Response(403, headers={"X-HCP-ErrorMessage": "Access denied to namespace"}))

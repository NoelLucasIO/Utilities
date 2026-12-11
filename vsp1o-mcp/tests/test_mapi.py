import json
import urllib.parse

import httpx
import pytest

from vsp1o_mcp.config import load_settings
from vsp1o_mcp.latch import AuthLatched
from vsp1o_mcp.mapi import MapiClient, MapiError


def cluster(env):
    return load_settings({"VSP1O_MCP_PROFILE": "admin", "VSP1O_MCP_TOKEN": "x" * 20,
                          "VSP1O_MCP_LAB_ENV": env}).clusters["lab"]


class Fake:
    def __init__(self, list_statuses=(200,), token_status=200, token_error=None, csrf_status=200):
        self.list_statuses = list(list_statuses)
        self.token_status, self.token_error, self.csrf_status = token_status, token_error, csrf_status
        self.logins = 0
        self.grants = []
        self.seen = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.endswith("/protocol/openid-connect/token"):
            self.logins += 1
            self.grants.append(dict(urllib.parse.parse_qsl(req.content.decode())))
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": self.token_error,
                                                               "error_description": "nope"})
            return httpx.Response(200, json={"access_token": f"tok{self.logins}", "expires_in": 300})
        if url.endswith("/mapi/v1/csrf"):
            return httpx.Response(self.csrf_status, headers=[("set-cookie", "XSRF-TOKEN=x1; Path=/"),
                                                             ("set-cookie", "vertx-web.session=s1; Path=/")])
        if url.endswith("/storage_component/list"):
            self.seen.append(dict(req.headers))
            st = self.list_statuses.pop(0) if self.list_statuses else 200
            return httpx.Response(st, json={"storageComponents": []} if st == 200 else
                                  {"errorCode": "X", "errorMessage": "bad"})
        return httpx.Response(404)


async def no_sleep(_):
    return None


@pytest.mark.asyncio
async def test_login_sends_openid_scope_and_session_headers(lab_env, tmp_path):
    _, env = lab_env
    fake = Fake()
    m = MapiClient(cluster(env), state_dir=str(tmp_path), transport=httpx.MockTransport(fake), sleep=no_sleep)
    assert await m.call("POST", "/v1/storage_component/list", {}) == {"storageComponents": []}
    g = fake.grants[0]
    assert g["grant_type"] == "client_credentials" and g["scope"] == "openid"   # userinfo needs openid
    h = fake.seen[0]
    assert h["authorization"] == "Bearer tok1" and h["x-xsrf-token"] == "x1"
    assert "vertx-web.session=s1" in h["cookie"]
    assert m.identity == "service-account-vsp1o-mcp"


@pytest.mark.asyncio
async def test_expired_token_relogs_once(lab_env, tmp_path):
    _, env = lab_env
    fake = Fake(list_statuses=[401, 200])
    m = MapiClient(cluster(env), state_dir=str(tmp_path), transport=httpx.MockTransport(fake), sleep=no_sleep)
    await m.call("POST", "/v1/storage_component/list", {})
    assert fake.logins == 2
    fake.list_statuses = [401, 401]
    with pytest.raises(MapiError) as e:
        await m.call("POST", "/v1/storage_component/list", {})
    assert e.value.status == 401


@pytest.mark.asyncio
async def test_bad_secret_latches(lab_env, tmp_path):
    _, env = lab_env
    fake = Fake(token_status=401, token_error="invalid_client")
    m = MapiClient(cluster(env), state_dir=str(tmp_path), transport=httpx.MockTransport(fake), sleep=no_sleep)
    with pytest.raises(AuthLatched):
        await m.call("POST", "/v1/storage_component/list", {})
    with pytest.raises(AuthLatched):
        await m.call("POST", "/v1/storage_component/list", {})
    assert fake.logins == 1                       # second call never reached Keycloak


@pytest.mark.asyncio
async def test_token_without_roles_explained(lab_env, tmp_path):
    _, env = lab_env
    fake = Fake(csrf_status=403)
    m = MapiClient(cluster(env), state_dir=str(tmp_path), transport=httpx.MockTransport(fake), sleep=no_sleep)
    with pytest.raises(MapiError, match="System Administration"):
        await m.call("POST", "/v1/storage_component/list", {})


class SessionFake:
    """MAPI /v1/csrf as lab-verified on 3.4.1: with a live vertx-web.session cookie it answers 200
    and sets no cookies; with no session cookie it sets XSRF-TOKEN and a new vertx-web.session.
    Not verified: a cookie for a session MAPI no longer has. The fake treats that like no cookie."""

    def __init__(self):
        self.sessions = set()
        self.n = 0
        self.logins = 0
        self.csrf_cookies_seen = []

    @staticmethod
    def _session(req):
        for part in req.headers.get("cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "vertx-web.session":
                return v
        return None

    def __call__(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.endswith("/protocol/openid-connect/token"):
            self.logins += 1
            return httpx.Response(200, json={"access_token": f"tok{self.logins}", "expires_in": 300})
        if url.endswith("/mapi/v1/csrf"):
            sid = self._session(req)
            self.csrf_cookies_seen.append(sid)
            if sid in self.sessions:
                return httpx.Response(200)
            self.n += 1
            sid = f"s{self.n}"
            self.sessions.add(sid)
            return httpx.Response(200, headers=[("set-cookie", f"XSRF-TOKEN=x{self.n}; Path=/"),
                                                ("set-cookie", f"vertx-web.session={sid}; Path=/")])
        if url.endswith("/storage_component/list"):
            if self._session(req) not in self.sessions:
                return httpx.Response(401, json={"errorCode": "UNAUTHORIZED"})
            return httpx.Response(200, json={"storageComponents": []},
                                  headers=[("set-cookie", f"vertx-web.session={self._session(req)}; Path=/")])
        return httpx.Response(404)


@pytest.mark.asyncio
async def test_relogin_after_token_expiry_with_live_session(lab_env, tmp_path):
    # The 0.1.1 failure: the re-login after token expiry (~4.5 min) replayed the still-live
    # session cookie on /v1/csrf, got no XSRF-TOKEN and failed until the process restarted.
    _, env = lab_env
    fake = SessionFake()
    m = MapiClient(cluster(env), state_dir=str(tmp_path), transport=httpx.MockTransport(fake), sleep=no_sleep)
    assert await m.call("POST", "/v1/storage_component/list", {}) == {"storageComponents": []}
    m._expires = 0                              # token expired; MAPI session s1 still alive
    assert await m.call("POST", "/v1/storage_component/list", {}) == {"storageComponents": []}
    assert fake.logins == 2
    assert fake.csrf_cookies_seen == [None, None]   # re-login asked for a fresh session


@pytest.mark.asyncio
async def test_reset_latch_starts_a_clean_session(lab_env, tmp_path):
    _, env = lab_env
    fake = SessionFake()
    m = MapiClient(cluster(env), state_dir=str(tmp_path), transport=httpx.MockTransport(fake), sleep=no_sleep)
    await m.call("POST", "/v1/storage_component/list", {})
    m.reset_latch()
    assert m._cookie is None and m._xsrf is None and not m._http.cookies
    await m.call("POST", "/v1/storage_component/list", {})
    assert fake.csrf_cookies_seen == [None, None]

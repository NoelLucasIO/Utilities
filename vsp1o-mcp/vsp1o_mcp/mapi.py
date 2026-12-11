"""Client for the VSP One Object region management API (MAPI), with Keycloak login.

Login: a Keycloak token from realm vsp-object, either Client Credentials (a confidential client
with service-account roles, preferred: no password to lock out) or the password grant through
vsp-object-client. Then GET /mapi/v1/csrf with the bearer token returns the XSRF-TOKEN and
vertx-web.session cookies; every call sends the bearer token, the cookies and X-XSRF-TOKEN.
Tokens live about 5 minutes: a 401 on a call starts one new login and one retry. Each login asks
for a fresh session (it sends no old session cookie), because MAPI hands out XSRF-TOKEN only then.

A login refused by Keycloak (invalid_grant, invalid_client, unauthorized_client) trips the
latch: Keycloak's brute-force protection locks users, so nothing retries it.
"""
from __future__ import annotations

import asyncio
import json
import ssl
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Union

import httpx

from .config import ClusterConfig
from .latch import AuthLatched, Latch

RETRY_DELAYS = (1.0, 3.0)
_REFUSED = ("invalid_grant", "invalid_client", "unauthorized_client", "unauthorized")


class MapiError(Exception):
    def __init__(self, status: int, path: str, code: Optional[str] = None,
                 message: Optional[str] = None, details: Any = None):
        self.status, self.path, self.code, self.message, self.details = status, path, code, message, details
        text = f"MAPI {path}: HTTP {status}"
        if code:
            text += f" {code}"
        if message:
            text += f": {message}"
        if details not in (None, "", {}):
            text += f" ({details})"
        super().__init__(text)


def tls_verify(cluster: ClusterConfig) -> Union[bool, ssl.SSLContext]:
    if cluster.ca_file:
        return ssl.create_default_context(cafile=cluster.ca_file)
    return cluster.verify_tls


def _error_fields(resp: httpx.Response) -> Dict[str, Any]:
    try:
        body = resp.json()
    except ValueError:
        return {"message": resp.text[:300] or None}
    if not isinstance(body, dict):
        return {"message": str(body)[:300]}
    return {"code": body.get("code") or body.get("errorCode") or body.get("error"),
            "message": body.get("message") or body.get("errorMessage") or body.get("error_description"),
            "details": body.get("details")}


class MapiClient:
    def __init__(self, cluster: ClusterConfig, *, state_dir: Optional[str] = None,
                 transport: Optional[httpx.AsyncBaseTransport] = None,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep):
        self.cluster = cluster
        self.latch = Latch(f"mapi-{cluster.name}",
                           (cluster.name, cluster.access_domain, cluster.client_id, cluster.client_secret,
                            cluster.user, cluster.password), state_dir)
        self._http = httpx.AsyncClient(verify=tls_verify(cluster), timeout=60, transport=transport)
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._token: Optional[str] = None
        self._expires = 0.0
        self._xsrf: Optional[str] = None
        self._cookie: Optional[str] = None
        self.identity: Optional[str] = None

    async def aclose(self) -> None:
        await self._http.aclose()

    # --- login ---------------------------------------------------------------------------
    def _grant(self) -> Dict[str, str]:
        c = self.cluster
        if c.login_kind == "password":
            return {"grant_type": "password", "client_id": c.client_id or "vsp-object-client",
                    "client_secret": c.client_secret or "", "username": c.user or "",
                    "password": c.password or "", "scope": "openid"}
        # scope=openid is required: the management API validates every token against Keycloak's
        # userinfo endpoint, which answers 403 to a token issued without it (lab-verified 3.4.1).
        return {"grant_type": "client_credentials", "client_id": c.client_id or "",
                "client_secret": c.client_secret or "", "scope": "openid"}

    async def _login(self) -> None:
        self.latch.check()
        c = self.cluster
        try:
            resp = await self._http.post(c.token_url, data=self._grant())
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise MapiError(0, "keycloak token", message=f"{type(exc).__name__}: Keycloak unreachable") from None
        if resp.status_code in (400, 401, 403):
            err = _error_fields(resp)
            if (err.get("code") or "") in _REFUSED or resp.status_code == 401:
                raise self.latch.trip(f"Keycloak refused the {c.login_kind} login "
                                      f"({err.get('code')}: {err.get('message')})")
            raise MapiError(resp.status_code, "keycloak token", **err)
        if resp.status_code != 200:
            raise MapiError(resp.status_code, "keycloak token", **_error_fields(resp))
        body = resp.json()
        self._token = body["access_token"]
        self._expires = time.monotonic() + max(30, int(body.get("expires_in", 300)) - 30)
        self.identity = c.user or f"service-account-{c.client_id}"
        # MAPI answers /v1/csrf with XSRF-TOKEN and a new vertx-web.session only when the request
        # carries no session cookie; with a live one it answers 200 and sets nothing (lab-verified
        # 3.4.1). The session cookie is sent by hand (self._cookie), but httpx also keeps its own
        # jar, which replayed the live vertx-web.session here. So the re-login that follows token
        # expiry (about 4.5 minutes after a login, while the MAPI session is still alive) got no
        # XSRF-TOKEN and failed until the process restarted. Clear the jar first.
        self._http.cookies.clear()
        r = await self._http.get(f"{c.mapi_base}/v1/csrf", headers={"Authorization": f"Bearer {self._token}"})
        cookies = {}
        for raw in r.headers.get_list("set-cookie"):
            k, _, v = raw.split(";", 1)[0].partition("=")
            cookies[k.strip()] = v.strip()
        if r.status_code in (401, 403):
            self._token = None
            raise MapiError(r.status_code, "/v1/csrf",
                            message="Keycloak issued a token but the management API refused it; the "
                                    "client or user needs the System Administration roles")
        if "XSRF-TOKEN" not in cookies:
            self._token = None
            raise MapiError(r.status_code, "/v1/csrf", message="no XSRF-TOKEN cookie in the reply")
        self._xsrf = cookies["XSRF-TOKEN"]
        self._cookie = "; ".join(f"{k}={v}" for k, v in cookies.items())

    async def _session(self, force: bool = False) -> None:
        if not force and self._token and time.monotonic() < self._expires:
            return
        async with self._lock:
            if not force and self._token and time.monotonic() < self._expires:
                return
            await self._login()

    # --- calls ---------------------------------------------------------------------------
    async def call(self, method: str, path: str, body: Any = None, *, content: Optional[bytes] = None,
                   content_type: Optional[str] = None, params: Optional[dict] = None,
                   read: bool = False, ok: tuple = (200, 201, 202, 204)) -> Any:
        """One MAPI call. read=True marks it safe to retry on timeouts and 5xx (most reads are
        POSTs here, so the method alone can't tell)."""
        self.latch.check()
        await self._session()
        relogged = False
        attempt = 0
        url = f"{self.cluster.mapi_base}{path}"
        while True:
            headers = {"Authorization": f"Bearer {self._token}", "X-XSRF-TOKEN": self._xsrf or "",
                       "Cookie": self._cookie or ""}
            kwargs: Dict[str, Any] = {"params": params, "headers": headers}
            if content is not None:
                headers["Content-Type"] = content_type or "application/octet-stream"
                kwargs["content"] = content
            elif body is not None or method.upper() in ("POST", "PATCH", "PUT"):
                kwargs["json"] = body if body is not None else {}
            try:
                resp = await self._http.request(method, url, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                not_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                if attempt < len(RETRY_DELAYS) and (not_sent or read):
                    await self._sleep(RETRY_DELAYS[attempt])
                    attempt += 1
                    continue
                raise MapiError(0, path, message=f"{type(exc).__name__}: no answer from the management API") from None
            if resp.status_code == 401 and not relogged:
                relogged = True                          # token expired: one new login, one retry
                await self._session(force=True)
                continue
            if resp.status_code >= 500 and read and attempt < len(RETRY_DELAYS):
                await self._sleep(RETRY_DELAYS[attempt])
                attempt += 1
                continue
            if ok and resp.status_code not in ok:
                raise MapiError(resp.status_code, path, **_error_fields(resp))
            if not resp.content:
                return {}
            try:
                return resp.json()
            except ValueError:
                return {"raw": resp.text}

    async def call_status(self, method: str, path: str, body: Any = None, **kw: Any) -> tuple:
        """Like call() but returns (status, body) for every status: for activate/test, whose 4xx
        bodies carry the useful answer."""
        try:
            return 200, await self.call(method, path, body, **kw)
        except MapiError as exc:
            if exc.status == 0:
                raise
            return exc.status, {"code": exc.code, "message": exc.message, "details": exc.details}

    def reset_latch(self) -> None:
        self.latch.reset()
        self._token = None
        self._xsrf = self._cookie = None        # start the next login from a clean MAPI session
        self._http.cookies.clear()


__all__ = ["MapiClient", "MapiError", "AuthLatched", "tls_verify", "json"]

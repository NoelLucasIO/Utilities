"""HTTP client for one HCP cluster with a lockout guard.

HCP disables an account after a few failed logins (5 by default), so this client never retries
an authentication failure. The first one latches the client: every later request raises
AuthLatched without contacting HCP until reset_latch() is called (operator-confirmed) or the
process restarts with a different credential. With a state directory the latch survives restarts
(keyed by a salted fingerprint of the credential, never the password or its HCP token).
Until one request has authenticated, requests go one at a time, so parallel tool calls can't
each spend a failed login. Other transient failures (5xx, timeouts, connection errors) are
retried twice.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import ssl
from typing import Any, Awaitable, Callable, Optional, Union

import httpx

from .config import ClusterConfig

RETRY_DELAYS = (1.0, 3.0)
# 5xx and timeouts are retried only for reads: a timed-out PUT/POST/DELETE may have been applied,
# and repeating it turns a success into a confusing 409/404. Connection failures (nothing was
# sent) are retried for every method.
SAFE_METHODS = frozenset({"GET", "HEAD"})
_AUTH_WORDS = re.compile(r"authenticat|password|credential|log ?in\b|account (is )?(disabled|locked)", re.I)


def auth_token(user: str, password: str, hash: str) -> str:
    """base64(user):hexdigest(password), as HCP's 'Authorization: HCP <token>' expects."""
    digest = hashlib.new(hash, password.encode("utf-8")).hexdigest()
    return base64.b64encode(user.encode("utf-8")).decode("ascii") + ":" + digest


def tls_verify(cluster: ClusterConfig) -> Union[bool, ssl.SSLContext]:
    """Verification setting for httpx: the cluster's CA bundle when one is configured (a private
    CA such as a lab's), otherwise the default public trust store."""
    if cluster.ca_file:
        return ssl.create_default_context(cafile=cluster.ca_file)
    return cluster.verify_tls


class AuthLatched(Exception):
    """Raised instead of contacting HCP once an authentication failure has been seen."""


class HcpError(Exception):
    def __init__(self, status: int, hcp_message: Optional[str], method: str, url: str):
        self.status = status
        self.hcp_message = hcp_message
        super().__init__(f"HCP returned HTTP {status} for {method} {url}"
                         + (f": {hcp_message}" if hcp_message else ""))


def is_auth_failure(resp: httpx.Response) -> bool:
    if resp.status_code == 401:
        return True
    if resp.status_code != 403:
        return False
    message = resp.headers.get("X-HCP-ErrorMessage")
    # Seen live: a wrong password on MAPI comes back as a bare 403 with no X-HCP-* headers.
    return message is None or bool(_AUTH_WORDS.search(message))


class HcpClient:
    def __init__(self, cluster: ClusterConfig, *,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 transport: Optional[httpx.AsyncBaseTransport] = None,
                 state_dir: Optional[str] = None):
        self.cluster = cluster
        self.latched = False
        self.latch_reason: Optional[str] = None
        self._verified = False
        self._bare_403s = 0
        self._lock = asyncio.Lock()
        self._sleep = sleep
        self._state = os.path.join(state_dir, f"latch-{cluster.name}.json") if state_dir else None
        self._auth = "HCP " + auth_token(cluster.user, cluster.password, cluster.hash)
        self._http = httpx.AsyncClient(verify=tls_verify(cluster), timeout=30, transport=transport)
        self._load_latch()

    # --- persistent latch ---------------------------------------------------------------
    def _fingerprint(self, salt: bytes) -> str:
        c = self.cluster
        material = "\0".join((c.name, c.domain, c.user, c.hash, c.password)).encode("utf-8")
        return hashlib.pbkdf2_hmac("sha256", material, salt, 100_000).hex()

    def _load_latch(self) -> None:
        if not self._state or not os.path.exists(self._state):
            return
        try:
            with open(self._state, encoding="utf-8") as fh:
                saved = json.load(fh)
            if self._fingerprint(bytes.fromhex(saved["salt"])) == saved["fingerprint"]:
                self.latched = True
                self.latch_reason = saved.get("reason", "earlier authentication failure")
        except (OSError, ValueError, KeyError):
            # Unreadable state: fail safe, stay latched rather than risk another failed login.
            self.latched = True
            self.latch_reason = "unreadable latch state file"

    def _save_latch(self) -> None:
        if not self._state:
            return
        salt = secrets.token_bytes(16)
        tmp = self._state + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"salt": salt.hex(), "fingerprint": self._fingerprint(salt),
                       "reason": self.latch_reason}, fh)
        os.replace(tmp, self._state)

    def reset_latch(self) -> None:
        self.latched = False
        self.latch_reason = None
        self._verified = False
        if self._state and os.path.exists(self._state):
            os.remove(self._state)

    async def aclose(self) -> None:
        await self._http.aclose()

    def _latched_error(self) -> AuthLatched:
        return AuthLatched(f"cluster {self.cluster.name!r}: requests stopped after an "
                           f"authentication failure ({self.latch_reason}); fix the credential, "
                           "then restart the service or call reset_auth_latch")

    async def request(self, method: str, url: str, *, params: Optional[dict] = None,
                      json: Any = None, content: Optional[bytes] = None,
                      headers: Optional[dict] = None) -> httpx.Response:
        if self.latched:
            raise self._latched_error()
        if self._verified:
            return await self._send(method, url, params, json, content, headers)
        # Not yet known to authenticate: one request at a time, re-checking the latch.
        async with self._lock:
            if self.latched:
                raise self._latched_error()
            return await self._send(method, url, params, json, content, headers)

    async def _send(self, method, url, params, json, content, headers) -> httpx.Response:
        hdrs = {"Authorization": self._auth, **(headers or {})}
        attempt = 0
        while True:
            try:
                resp = await self._http.request(method, url, params=params, json=json,
                                                content=content, headers=hdrs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                not_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                if attempt >= len(RETRY_DELAYS) or not (not_sent or method.upper() in SAFE_METHODS):
                    raise
                await self._sleep(RETRY_DELAYS[attempt])
                attempt += 1
                continue
            bare_403 = resp.status_code == 403 and not resp.headers.get("X-HCP-ErrorMessage")
            if bare_403 and self._verified and self._bare_403s == 0:
                # HCP answers a permission refusal (e.g. /proc for a tenant user) with the same bare
                # 403 as a wrong password. With a login already proven this run, take the first one
                # as a refusal; a second in a row (no success between) latches. Worst case if the
                # password changed underneath: 2 failed logins.
                self._bare_403s = 1
                raise HcpError(403, None, method, url)
            if is_auth_failure(resp):
                self.latched = True
                self._verified = False
                self.latch_reason = f"HTTP {resp.status_code} on {method}"
                self._save_latch()
                raise AuthLatched(f"cluster {self.cluster.name!r}: HCP rejected the login "
                                  f"(HTTP {resp.status_code}); no further requests will be sent")
            if resp.status_code < 500:
                self._verified = True
                self._bare_403s = 0
            if resp.status_code >= 500 and attempt < len(RETRY_DELAYS) and method.upper() in SAFE_METHODS:
                await self._sleep(RETRY_DELAYS[attempt])
                attempt += 1
                continue
            if resp.status_code >= 400:
                raise HcpError(resp.status_code, resp.headers.get("X-HCP-ErrorMessage"), method, url)
            return resp

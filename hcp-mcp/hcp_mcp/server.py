"""hcp-mcp server: one process serves one profile (data or admin) over streamable HTTP at /mcp.

/health is open (no HCP call, no secrets); /mcp and /metrics need Authorization: Bearer <token>.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
from typing import Mapping, Tuple

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse, PlainTextResponse

from . import __version__
from .config import Settings, load_settings
from .runtime import Runtime
from .tools_admin import register_admin_tools
from .tools_data import register_data_tools

COMMON = """
Safety rules this server enforces:
- Every tool that changes something returns a dry run unless called with confirm=true. Show the
  dry run to the user and get their go-ahead before calling again with confirm=true.
- HCP locks an account after a few failed logins. After the first authentication failure the
  server stops contacting HCP and every tool returns AUTH_LATCHED. Do not retry; tell the user
  the credential needs fixing.
- format=markdown|csv gives tables; redact=true replaces hostnames, IPs, tenant, namespace and
  user names with placeholders, for anything that will be published.
"""

INSTRUCTIONS = {
    "data": "Hitachi Content Platform data access for one tenant: list namespaces and objects, read "
            "system and custom metadata, preview content, search with the Metadata Query API "
            "(mqe_object_query; new objects take minutes to be indexed) and operation history "
            "(mqe_operation_query). Writes and deletes only in allowlisted namespaces.\n" + COMMON,
    "admin": "Hitachi Content Platform system administration via the Management API: tenants, "
             "namespaces, quotas, node statistics, replication, chargeback and capacity_report "
             "(usage vs quota, growth, days to full). Creating tenants/namespaces and changing "
             "quotas are confirm-gated.\n" + COMMON,
}


def build_mcp(environ: Mapping[str, str]) -> Tuple[MCPServer, Runtime]:
    settings = load_settings(environ)
    rt = Runtime(settings, state_dir=environ.get("HCP_MCP_STATE_DIR") or None)
    mcp = MCPServer(name=f"hcp-{settings.profile}", title=f"HCP {settings.profile}",
                    instructions=INSTRUCTIONS[settings.profile], version=__version__)
    (register_data_tools if settings.profile == "data" else register_admin_tools)(mcp, rt)
    return mcp, rt


def metrics_text(rt: Runtime) -> str:
    lines = ["# TYPE hcp_mcp_calls_total counter"]
    lines += [f'hcp_mcp_calls_total{{tool="{t}",outcome="{o}"}} {n}' for (t, o), n in sorted(rt.calls.items())]
    lines.append("# TYPE hcp_mcp_call_seconds_sum counter")
    lines += [f'hcp_mcp_call_seconds_sum{{tool="{t}"}} {s:.3f}' for t, s in sorted(rt.seconds.items())]
    counts: dict = {}
    for (tool, _outcome), n in rt.calls.items():
        counts[tool] = counts.get(tool, 0) + n
    lines += [f'hcp_mcp_call_seconds_count{{tool="{t}"}} {n}' for t, n in sorted(counts.items())]
    lines.append("# TYPE hcp_mcp_auth_latched gauge")
    lines += [f'hcp_mcp_auth_latched{{cluster="{c}"}} {int(v)}' for c, v in sorted(rt.latched().items())]
    return "\n".join(lines) + "\n"


def metrics_token(token: str) -> str:
    """The /metrics token is derived from the MCP token, so the copy Prometheus keeps on disk
    can read metrics but can't call tools."""
    return hashlib.sha256(f"{token}:metrics".encode("utf-8")).hexdigest()


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(level=level, format="%(message)s")
    # httpx/httpcore log every request URL at INFO; URLs carry object paths, tenant names and,
    # for create_tenant, the initial password. Keep them out of the journal.
    for noisy in ("httpx", "httpcore", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class Front:
    """Bearer check on everything but /health; serves /health and /metrics itself."""

    def __init__(self, app, settings: Settings, rt: Runtime):
        self.app, self.settings, self.rt = app, settings, rt
        self.token = settings.token.encode()
        self.metrics = metrics_token(settings.token).encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path")
        if path == "/health":
            await JSONResponse({"status": "ok", "profile": self.settings.profile,
                                "latched": self.rt.latched()})(scope, receive, send)
            return
        auth = dict(scope.get("headers") or []).get(b"authorization", b"")
        scheme, _, given = auth.partition(b" ")
        expected = self.metrics if path == "/metrics" else self.token
        if scheme.lower() != b"bearer" or not hmac.compare_digest(given.strip(), expected):
            await JSONResponse({"error": "unauthorized"}, status_code=401,
                               headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            return
        if path == "/metrics":
            await PlainTextResponse(metrics_text(self.rt), media_type="text/plain; version=0.0.4")(
                scope, receive, send)
            return
        await self.app(scope, receive, send)


def build_app(environ: Mapping[str, str]):
    mcp, rt = build_mcp(environ)
    s = rt.settings
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=bool(s.allowed_hosts),
        allowed_hosts=list(s.allowed_hosts) + [f"127.0.0.1:{s.port}", f"localhost:{s.port}"],
        allowed_origins=[f"https://{h}" for h in s.allowed_hosts],
    )
    app = mcp.streamable_http_app(stateless_http=True, json_response=True,
                                  transport_security=security, host=s.bind)
    return Front(app, s, rt)


def main() -> None:
    configure_logging(os.environ.get("HCP_MCP_LOG_LEVEL", "INFO"))
    settings = load_settings(os.environ)
    uvicorn.run(build_app(os.environ), host=settings.bind, port=settings.port, proxy_headers=True,
                forwarded_allow_ips="127.0.0.1", log_level="warning")

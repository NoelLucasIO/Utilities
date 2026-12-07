"""vsp1o-mcp server: one process serves one profile (admin, data or ops) over streamable HTTP at /mcp.

/health is open (no upstream call, no secrets); /mcp and /metrics need Authorization: Bearer <token>.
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
from .tools_ops import register_ops_tools

COMMON = """
Safety rules this server enforces:
- Every tool that changes something returns a dry run unless called with confirm=true. Show the
  dry run to the user and get their go-ahead before calling again with confirm=true.
- One-way changes (decommission, KMIP, license, serial number, S3 encryption, certificate
  replacement or deletion, compliance retention, deleting buckets or versions) also need
  acknowledge="<the exact target>", which the dry run names. Only pass it when the user typed it.
- After the first authentication failure the server stops contacting the system and every tool
  returns AUTH_LATCHED. Do not retry; tell the user the credential needs fixing.
- format=markdown|csv gives tables; redact=true replaces host names, IPs and user, bucket and
  component names with placeholders, for anything that will be published.
"""

INSTRUCTIONS = {
    "admin": "Hitachi VSP One Object (3.4.x) administration through the region management API: "
             "storage components, classes and fault domains, certificates (trusted CAs and the region "
             "certificate), events, users, jobs, multi-region bucket associations (MRBA), KMIP, license, "
             "serial number, S3 encryption, and capacity reporting.\n" + COMMON,
    "data": "Hitachi VSP One Object (3.4.x) S3 data access for one S3 user: buckets, objects, versions "
            "(every bucket is versioned), tags, Object Lock retention and legal hold (compliance mode "
            "only), presigned URLs, S3 Tables, and an S3 behaviour report. Writes only in allowlisted "
            "buckets.\n" + COMMON,
    "ops": "Hitachi VSP One Object (3.4.x) operations, through the nodes: start with health_report "
           "(verdict, findings, next step). Also nodes, pods, logs, YugabyteDB, RabbitMQ, clocks, "
           "certificate expiry, SDT state, the cluster's Prometheus, and the known-issues catalogue. "
           "Fixes are a short named list (no free-form commands), each confirm-gated.\n" + COMMON,
}


def build_mcp(environ: Mapping[str, str]) -> Tuple[MCPServer, Runtime]:
    settings = load_settings(environ)
    rt = Runtime(settings)
    mcp = MCPServer(name=f"vsp1o-{settings.profile}", title=f"VSP One Object {settings.profile}",
                    instructions=INSTRUCTIONS[settings.profile], version=__version__)
    {"admin": register_admin_tools, "data": register_data_tools,
     "ops": register_ops_tools}[settings.profile](mcp, rt)
    return mcp, rt


def metrics_text(rt: Runtime) -> str:
    lines = ["# TYPE vsp1o_mcp_calls_total counter"]
    lines += [f'vsp1o_mcp_calls_total{{tool="{t}",outcome="{o}"}} {n}' for (t, o), n in sorted(rt.calls.items())]
    lines.append("# TYPE vsp1o_mcp_call_seconds_sum counter")
    lines += [f'vsp1o_mcp_call_seconds_sum{{tool="{t}"}} {s:.3f}' for t, s in sorted(rt.seconds.items())]
    counts: dict = {}
    for (tool, _outcome), n in rt.calls.items():
        counts[tool] = counts.get(tool, 0) + n
    lines += [f'vsp1o_mcp_call_seconds_count{{tool="{t}"}} {n}' for t, n in sorted(counts.items())]
    lines.append("# TYPE vsp1o_mcp_auth_latched gauge")
    lines += [f'vsp1o_mcp_auth_latched{{cluster="{c}"}} {int(v)}' for c, v in sorted(rt.latched().items())]
    return "\n".join(lines) + "\n"


def metrics_token(token: str) -> str:
    """The /metrics token is derived from the MCP token, so the copy Prometheus keeps on disk
    can read metrics but can't call tools."""
    return hashlib.sha256(f"{token}:metrics".encode("utf-8")).hexdigest()


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(level=level, format="%(message)s")
    # httpx/httpcore log every request URL at INFO; botocore and asyncssh log request details.
    # Keep them out of the journal.
    for noisy in ("httpx", "httpcore", "mcp", "botocore", "asyncssh", "urllib3"):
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
    configure_logging(os.environ.get("VSP1O_MCP_LOG_LEVEL", "INFO"))
    settings = load_settings(os.environ)
    uvicorn.run(build_app(os.environ), host=settings.bind, port=settings.port, proxy_headers=True,
                forwarded_allow_ips="127.0.0.1", log_level="warning")

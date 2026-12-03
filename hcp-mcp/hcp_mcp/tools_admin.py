"""Tools for the admin profile (system-level account via MAPI): health, inspection, capacity
reporting, and confirm-gated tenant/namespace/quota changes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, List, Literal, Optional

import os
import time

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import mapi, names
from .capacity import build_report
from .client import HcpError
from .guard import dry_run
from .output import Redactor, render
from .replication import link_health
from .runtime import Runtime

Fmt = Literal["json", "markdown", "csv"]


def _hcp_time(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")


def _out(rt: Runtime, cluster: str, data: Any, fmt: Fmt, redact: bool, tenants: List[str],
         namespaces: List[str]) -> Any:
    if redact:
        data = Redactor.for_cluster(rt.cluster(cluster), namespaces, tenants).redact(data)
    if fmt != "json" and isinstance(data, list):
        return render(data, fmt)
    return data


def register_admin_read_tools(mcp: MCPServer, rt: Runtime) -> None:

    @mcp.tool()
    async def ping(cluster: Optional[str] = None) -> dict:
        """One authenticated MAPI request (list tenants) to check reachability and the login. If it
        fails, all further calls stop until the credential is fixed."""
        c = rt.cluster(cluster)
        names = await rt.run("ping", mapi.list_tenants(rt.client(cluster), c))
        return {"ok": True, "cluster": c.name, "tenants": len(names)}

    @mcp.tool()
    async def list_tenants(cluster: Optional[str] = None, redact: bool = False) -> List[str]:
        """Tenant names (the default tenant is not included by HCP)."""
        names = await rt.run("list_tenants", mapi.list_tenants(rt.client(cluster), rt.cluster(cluster)))
        return _out(rt, cluster, names, "json", redact, names, [])

    @mcp.tool()
    async def get_tenant(tenant: str, cluster: Optional[str] = None, redact: bool = False) -> dict:
        """Tenant settings plus usage: hard quota, soft quota %, used bytes, objects."""
        out = await rt.run("get_tenant", mapi.get_tenant(rt.client(cluster), rt.cluster(cluster), tenant))
        return _out(rt, cluster, out, "json", redact, [tenant], [])

    @mcp.tool()
    async def list_namespaces(tenant: str, cluster: Optional[str] = None, redact: bool = False) -> List[str]:
        """Namespace names in a tenant (needs the tenant to allow system-level administration)."""
        names = await rt.run("list_namespaces", mapi.list_namespace_names(rt.client(cluster),
                                                                           rt.cluster(cluster), tenant))
        return _out(rt, cluster, names, "json", redact, [tenant], names)

    @mcp.tool()
    async def get_namespace(tenant: str, namespace: str, cluster: Optional[str] = None, redact: bool = False) -> dict:
        """Namespace settings plus usage: quota, used bytes, objects, search/indexing, retention."""
        out = await rt.run("get_namespace", mapi.get_namespace(rt.client(cluster), rt.cluster(cluster),
                                                               tenant, namespace))
        return _out(rt, cluster, out, "json", redact, [tenant], [namespace])

    @mcp.tool()
    async def node_health(cluster: Optional[str] = None, redact: bool = False) -> dict:
        """Per-node statistics from MAPI /nodes/statistics (as HCP returns them)."""
        out = await rt.run("node_health", mapi.node_statistics(rt.client(cluster), rt.cluster(cluster)))
        if not (out.get("nodes") or {}).get("node"):
            out["note"] = ("HCP returned no node statistics. HCP 10.1's management API has no other node or "
                           "storage health call (/nodes, /storage, /services are 404); check node status in the "
                           "System Management Console (Hardware).")
        return _out(rt, cluster, out, "json", redact, [], [])

    @mcp.tool()
    async def replication_status(cluster: Optional[str] = None, max_lag_minutes: float = 30,
                                 redact: bool = False) -> dict:
        """Replication links with live health: status and message, suspended, how long since the
        link was last fully up to date (lag_minutes), objects/bytes pending each way, errors, and
        the tenants each link carries. `warnings` lists anything that needs attention (status not
        GOOD, suspended, errors, lag past max_lag_minutes); `ok` is true when there are none.
        Read-only."""
        out = await rt.run("replication_status", mapi.replication(rt.client(cluster), rt.cluster(cluster)))
        now_ms = int(time.time() * 1000)
        out["health"] = [link_health(link, link.get("tenants"), now_ms, max_lag_minutes) for link in out["links"]]
        out["warnings"] = [f"{h['name']}: {w}" for h in out["health"] for w in h["warnings"]]
        out["ok"] = not out["warnings"]
        tenants = sorted({t for h in out["health"] for t in (h["tenants"] or [])})
        return _out(rt, cluster, out, "json", redact, tenants, [])

    @mcp.tool()
    async def cluster_info(cluster: Optional[str] = None, redact: bool = False) -> dict:
        """Summary: tenants with quotas and usage, total allocated quota and used bytes, node
        statistics and replication settings. (HCP 10.1 MAPI has no single cluster-capacity call.)"""
        c, cl = rt.cluster(cluster), rt.client(cluster)

        async def gather() -> dict:
            names = await mapi.list_tenants(cl, c)
            tenants = []
            for t in names:
                d = await mapi.get_tenant(cl, c, t)
                d.pop("settings")
                tenants.append(d)
            return {"tenants": tenants, "tenant_count": len(tenants),
                    "quota_allocated_bytes": sum(t["hard_quota_bytes"] or 0 for t in tenants),
                    "used_bytes": sum(t["used_bytes"] or 0 for t in tenants),
                    "nodes": await mapi.node_statistics(cl, c),
                    "replication": await mapi.replication(cl, c)}
        out = await rt.run("cluster_info", gather())
        return _out(rt, cluster, out, "json", redact, [t["tenant"] for t in out["tenants"]], [])

    @mcp.tool()
    async def chargeback_report(tenant: str, namespace: Optional[str] = None, start: Optional[str] = None,
                                end: Optional[str] = None, granularity: Literal["hour", "day", "total"] = "total",
                                cluster: Optional[str] = None, format: Fmt = "json", redact: bool = False) -> Any:
        """Raw MAPI chargeback rows (bytes in/out, ingested volume, capacity used, reads/writes/
        deletes, object count) for a tenant or one of its namespaces. Times: ISO 8601 with offset,
        e.g. 2026-12-01T00:00:00-0500."""
        rows = await rt.run("chargeback_report", mapi.chargeback(rt.client(cluster), rt.cluster(cluster), tenant,
                                                                 namespace, start=start, end=end,
                                                                 granularity=granularity))
        return _out(rt, cluster, rows, format, redact, [tenant], [namespace] if namespace else
                    sorted({r["namespaceName"] for r in rows if r.get("namespaceName")}))

    @mcp.tool()
    async def capacity_report(tenant: Optional[str] = None, period_days: int = 30, top: Optional[int] = None,
                              cluster: Optional[str] = None, format: Fmt = "json", redact: bool = False) -> Any:
        """Usage against quota for every tenant and namespace (or one tenant): % used, growth per
        day from daily chargeback over period_days, and straight-line days until the soft and hard
        quota. Sorted by % used. Use format=markdown and redact=true for publishable tables."""
        c, cl = rt.cluster(cluster), rt.client(cluster)
        now = datetime.now(timezone.utc)

        async def gather():
            tenants = [tenant] if tenant else await mapi.list_tenants(cl, c)
            scopes, chargeback, all_ns = [], [], []
            for t in tenants:
                td = await mapi.get_tenant(cl, c, t)
                scopes.append({"scope": t, **{k: td[k] for k in ("used_bytes", "hard_quota_bytes", "soft_quota_pct")}})
                if td["settings"].get("administrationAllowed", True):
                    for n in await mapi.list_namespace_names(cl, c, t):
                        nd = await mapi.get_namespace(cl, c, t, n)
                        all_ns.append(n)
                        scopes.append({"scope": f"{t}/{n}",
                                       **{k: nd[k] for k in ("used_bytes", "hard_quota_bytes", "soft_quota_pct")}})
                chargeback += await mapi.chargeback(cl, c, t, None, start=_hcp_time(now - timedelta(days=period_days)),
                                                    end=None, granularity="day")
            return tenants, all_ns, build_report(scopes, chargeback, now, top=top)
        tenants, namespaces, rows = await rt.run("capacity_report", gather())
        return _out(rt, cluster, rows, format, redact, tenants, namespaces)


TENANT_PW_PREFIX = "HCP_MCP_TENANT_PW_"
NOT_MANAGED = ("HCP refused: this tenant does not allow system-level administration. In the tenant's "
               "Management Console, turn on the setting that lets system-level users manage this tenant "
               "(allow system-level users to manage this tenant), then retry.")


def _gb(value: float) -> str:
    if value <= 0:
        raise ToolError("quota must be greater than 0 GB")
    return f"{value:.2f} GB"


def _soft(pct: Optional[int]) -> Optional[int]:
    if pct is not None and not 10 <= pct <= 95:
        raise ToolError("soft_quota_pct must be between 10 and 95")
    return pct


async def _managed(rt: Runtime, cluster: str, tenant: str) -> None:
    t = await rt.run("create_namespace_precheck", mapi.get(rt.client(cluster), rt.cluster(cluster), mapi.tenant_path(tenant)))
    if t.get("administrationAllowed") is False:
        raise ToolError(NOT_MANAGED)


async def _send(rt: Runtime, cluster: str, tool: str, method: str, url: str, body: dict,
                params: Optional[dict] = None, target: str = "") -> None:
    async def go():
        try:
            await rt.client(cluster).request(method, url, params=params, json=body,
                                             headers={"Accept": "application/json"})
        except HcpError as exc:
            if exc.status == 403:
                raise ToolError(f"{NOT_MANAGED} ({exc.hcp_message})") from None
            raise
    await rt.run(tool, go(), mutating=True, cluster=rt.cluster(cluster).name, target=target)


def register_admin_write_tools(mcp: MCPServer, rt: Runtime) -> None:

    @mcp.tool()
    async def create_tenant(name: str, hard_quota_gb: float, admin_user: str, admin_password_ref: str,
                            soft_quota_pct: int = 85, namespace_quota: Optional[int] = None,
                            search_enabled: bool = True, versioning_enabled: bool = True,
                            description: str = "", confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Create a tenant with an initial local administrator. The password is never a tool
        argument: admin_password_ref names a server environment variable starting with
        HCP_MCP_TENANT_PW_ (e.g. a Podman secret) that holds it; the admin must change it at first
        login. Without confirm=true, returns a dry run."""
        if not admin_password_ref.startswith(TENANT_PW_PREFIX) or admin_password_ref == TENANT_PW_PREFIX:
            raise ToolError(f"admin_password_ref must name a variable starting with {TENANT_PW_PREFIX}")
        names.name(name, "tenant")
        body = {"name": name, "systemVisibleDescription": description, "hardQuota": _gb(hard_quota_gb),
                "softQuota": _soft(soft_quota_pct), "authenticationTypes": {"authenticationType": ["LOCAL"]},
                "searchConfigurationEnabled": search_enabled, "versioningConfigurationEnabled": versioning_enabled}
        if namespace_quota is not None:
            body["namespaceQuota"] = str(namespace_quota)
        url = mapi.base(rt.cluster(cluster)) + "/tenants"
        shown = {"username": admin_user, "password": f"<from {admin_password_ref}>", "forcePasswordChange": "true"}
        if not confirm:
            return dry_run("PUT", url, body, params=shown)
        password = os.environ.get(admin_password_ref)
        if not password:
            raise ToolError(f"environment variable {admin_password_ref} is not set in the server; "
                            "provide the initial admin password there (e.g. as a Podman secret)")
        await _send(rt, cluster, "create_tenant", "PUT", url, body,
                    params={**shown, "password": password}, target=name)
        return {"created": name, "admin_user": admin_user, "force_password_change": True}

    @mcp.tool()
    async def create_namespace(tenant: str, name: str, hard_quota_gb: float, soft_quota_pct: int = 85,
                               search_enabled: bool = True, indexing_enabled: bool = True,
                               custom_metadata_indexing: bool = False, description: str = "",
                               confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Create a namespace in a tenant that allows system-level administration. Versioning and
        retention mode are not set here yet (set them in the console). Without confirm=true,
        returns a dry run."""
        body = {"name": name, "hardQuota": _gb(hard_quota_gb), "softQuota": _soft(soft_quota_pct),
                "searchEnabled": search_enabled, "indexingEnabled": indexing_enabled,
                "customMetadataIndexingEnabled": custom_metadata_indexing, "description": description}
        names.name(name, "namespace")
        await _managed(rt, cluster, tenant)
        url = mapi.base(rt.cluster(cluster)) + mapi.tenant_path(tenant) + "/namespaces"
        if not confirm:
            return dry_run("PUT", url, body)
        await _send(rt, cluster, "create_namespace", "PUT", url, body, target=f"{tenant}/{name}")
        return {"created": f"{tenant}/{name}"}

    @mcp.tool()
    async def update_quota(tenant: str, namespace: Optional[str] = None, hard_quota_gb: Optional[float] = None,
                           soft_quota_pct: Optional[int] = None, confirm: bool = False,
                           cluster: Optional[str] = None) -> dict:
        """Change the hard quota (GB) and/or soft quota (% of hard, 10-95) of a tenant or one of its
        namespaces. Without confirm=true, returns a dry run."""
        body: dict = {}
        if hard_quota_gb is not None:
            body["hardQuota"] = _gb(hard_quota_gb)
        if soft_quota_pct is not None:
            body["softQuota"] = _soft(soft_quota_pct)
        if not body:
            raise ToolError("give hard_quota_gb and/or soft_quota_pct")
        url = mapi.base(rt.cluster(cluster)) + mapi.tenant_path(tenant, namespace)
        if not confirm:
            return dry_run("POST", url, body)
        await _send(rt, cluster, "update_quota", "POST", url, body, target=f"{tenant}/{namespace or ''}")
        return {"updated": f"{tenant}/{namespace}" if namespace else tenant, **body}

    @mcp.tool()
    async def reset_auth_latch(confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Allow requests to HCP again after an authentication failure stopped them. Only do this
        after the operator has fixed the credential: each failed login counts toward HCP's
        lockout. Without confirm=true, reports the current state."""
        c = rt.cluster(cluster)
        if not confirm:
            return {"dry_run": True, "latched": rt.latched()[c.name], "to_execute": "call again with confirm=true"}
        rt.client(cluster).reset_latch()
        return {"latched": False, "cluster": c.name}


def register_admin_tools(mcp: MCPServer, rt: Runtime) -> None:
    register_admin_read_tools(mcp, rt)
    register_admin_write_tools(mcp, rt)

"""HCP Management API (MAPI) helpers. Base: https://admin.<domain>:9090/mapi, JSON via Accept.

Endpoints used, each verified with read-only GETs against HCP 10.1.1 (2026-12-03):
  GET /tenants                                    -> {"name": [...]}
  GET /tenants/{t}                                -> settings incl. hardQuota "100.00 GB",
                                                     softQuota (percent), administrationAllowed
  GET /tenants/{t}/statistics                     -> storageCapacityUsed, objectCount, ...
  GET /tenants/{t}/namespaces                     -> {"name": [...]}
  GET /tenants/{t}/namespaces/{n}                 -> settings incl. hardQuota, softQuota,
                                                     searchEnabled, indexingEnabled
  GET /tenants/{t}/namespaces/{n}/statistics      -> as tenant statistics
  GET /tenants/{t}[/namespaces/{n}]/chargebackReport?start=&end=&granularity=hour|day|total
                                                  -> {"chargebackData": [...]}; tenant-level
                                                     rows have no namespaceName
  GET /nodes/statistics                           -> {"requestTime", "nodes": {"node": [...]}}
  GET /services/replication, /services/replication/links -> {"name": [...]}
Not present on 10.1 (404): /nodes, /storage, /system, /services.
Writes (Task 7): PUT /tenants?username=&password=&forcePasswordChange=,
  PUT /tenants/{t}/namespaces, POST /tenants/{t}[/namespaces/{n}] (system-level users can manage a
  tenant's namespaces only when the tenant has administrationAllowed=true).
"""
from __future__ import annotations

import re
from urllib.parse import quote
from typing import Any, List, Optional

from .client import HcpClient, HcpError
from .config import ClusterConfig
from . import names

_UNITS = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4, "PB": 1024**5}
JSON = {"Accept": "application/json"}


def base(cluster: ClusterConfig) -> str:
    return f"https://admin.{cluster.domain}:9090/mapi"


def tenant_path(tenant: str, namespace: Optional[str] = None) -> str:
    path = f"/tenants/{names.name(tenant, 'tenant')}"
    return path + (f"/namespaces/{names.name(namespace, 'namespace')}" if namespace is not None else "")


def link_path(link: str) -> str:
    """Replication link names may contain spaces; they only ever go into the URL path."""
    if not link or "/" in link or link in (".", "..") or any(ord(ch) < 32 for ch in link):
        raise ValueError(f"invalid replication link name {link!r}")
    return "/services/replication/links/" + quote(link, safe="")


def parse_quota(text: Any) -> Optional[int]:
    """'100.00 GB' -> bytes (binary units, as the HCP console uses). 'None'/empty -> None."""
    if text in (None, "", "None"):
        return None
    m = re.fullmatch(r"\s*([\d.]+)\s*([KMGTP]?B)\s*", str(text), re.I)
    if not m:
        raise ValueError(f"unrecognised quota {text!r}")
    return int(float(m.group(1)) * _UNITS[m.group(2).upper()])


async def get(client: HcpClient, cluster: ClusterConfig, path: str, params: Optional[dict] = None) -> Any:
    resp = await client.request("GET", names.check_host(base(cluster) + path, cluster.domain),
                                params=params, headers=JSON)
    return resp.json()


async def list_tenants(client: HcpClient, cluster: ClusterConfig) -> List[str]:
    return list((await get(client, cluster, "/tenants")).get("name", []))


async def list_namespace_names(client: HcpClient, cluster: ClusterConfig, tenant: str) -> List[str]:
    return list((await get(client, cluster, tenant_path(tenant) + "/namespaces")).get("name", []))


def _usage(settings: dict, stats: dict) -> dict:
    return {"hard_quota_bytes": parse_quota(settings.get("hardQuota")),
            "soft_quota_pct": settings.get("softQuota"),
            "used_bytes": stats.get("storageCapacityUsed"), "ingested_bytes": stats.get("ingestedVolume"),
            "object_count": stats.get("objectCount")}


async def get_tenant(client: HcpClient, cluster: ClusterConfig, tenant: str) -> dict:
    settings = await get(client, cluster, tenant_path(tenant))
    stats = await get(client, cluster, tenant_path(tenant) + "/statistics")
    return {"tenant": tenant, **_usage(settings, stats), "settings": settings}


async def get_namespace(client: HcpClient, cluster: ClusterConfig, tenant: str, namespace: str) -> dict:
    settings = await get(client, cluster, tenant_path(tenant, namespace))
    stats = await get(client, cluster, tenant_path(tenant, namespace) + "/statistics")
    return {"tenant": tenant, "namespace": namespace, **_usage(settings, stats), "settings": settings}


async def chargeback(client: HcpClient, cluster: ClusterConfig, tenant: str, namespace: Optional[str], *,
                     start: Optional[str], end: Optional[str], granularity: str) -> List[dict]:
    if granularity not in ("hour", "day", "total"):
        raise ValueError("granularity must be hour, day or total")
    path = tenant_path(tenant, namespace or None) + "/chargebackReport"
    params = {"granularity": granularity}
    if start:
        params["start"] = start
    if end:
        params["end"] = end
    return list((await get(client, cluster, path, params)).get("chargebackData", []))


async def node_statistics(client: HcpClient, cluster: ClusterConfig) -> dict:
    return await get(client, cluster, "/nodes/statistics")


async def replication(client: HcpClient, cluster: ClusterConfig) -> dict:
    service = await get(client, cluster, "/services/replication")
    links = (await get(client, cluster, "/services/replication/links")).get("name", [])
    details = []
    for n in links:
        # verbose=true adds status, statusMessage, suspended and live statistics.
        link = await get(client, cluster, link_path(n), {"verbose": "true"})
        try:
            content = await get(client, cluster, link_path(n) + "/content")
            link["tenants"] = list((content.get("tenants") or {}).get("name", []))
        except HcpError as e:
            if e.status != 404:
                raise
            link["tenants"] = None  # no content resource on this HCP version
        details.append(link)
    return {"service": service, "links": details}

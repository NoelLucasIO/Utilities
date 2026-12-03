"""Namespace REST helpers: https://<namespace>.<tenant>.<domain>/rest/<path>."""
from __future__ import annotations

import hashlib
import time
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

from .client import HcpClient
from .config import ClusterConfig
from . import names

DEFAULT_MAX_BYTES = 256 * 1024
# (cluster, namespace, "/path") -> time written by this process; read by mqe for the lag note.
RECENT_WRITES: Dict[Tuple[str, str, str], float] = {}


def _clean(path: str) -> str:
    parts = [p for p in path.strip("/").split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ValueError("path may not contain '..'")
    return "/".join(parts)


def object_url(cluster: ClusterConfig, namespace: str, path: str) -> str:
    url = (f"https://{names.name(namespace, 'namespace')}.{names.name(cluster.tenant or '', 'tenant')}."
           f"{cluster.domain}/rest/{quote(_clean(path))}")
    return names.check_host(url, cluster.domain)


def _bool(v: Optional[str]) -> Optional[bool]:
    return None if v is None else v.lower() == "true"


def _int(v: Optional[str]) -> Optional[int]:
    return int(v) if v not in (None, "") else None


async def list_dir(client: HcpClient, cluster: ClusterConfig, namespace: str, path: str) -> List[dict]:
    resp = await client.request("GET", object_url(cluster, namespace, path))
    rows = []
    for e in ET.fromstring(resp.content).iter("entry"):
        a = e.attrib
        rows.append({
            "name": a.get("utf8Name") or a.get("urlName"), "type": a.get("type"),
            "size": _int(a.get("size")), "ingest_time": a.get("ingestTimeString"),
            "hash": f"{a['hashScheme']} {a['hash']}" if a.get("hash") else None,
            "retention": a.get("retentionString"), "hold": _bool(a.get("hold")),
            "custom_metadata": _bool(a.get("customMetadata")),
        })
    return rows


async def stat_object(client: HcpClient, cluster: ClusterConfig, namespace: str, path: str) -> dict:
    h = (await client.request("HEAD", object_url(cluster, namespace, path))).headers
    annotations = []
    for item in filter(None, (h.get("X-HCP-CustomMetadataAnnotations") or "").split(",")):
        name, _, size = item.partition(";")
        annotations.append({"name": name, "size": _int(size)})
    return {
        "path": "/" + _clean(path), "type": h.get("X-HCP-Type"), "size": _int(h.get("X-HCP-Size")),
        "hash": h.get("X-HCP-Hash"), "version": h.get("X-HCP-VersionId"),
        "ingest_time": h.get("X-HCP-IngestTimeString") or h.get("X-HCP-IngestTime"),
        "retention": h.get("X-HCP-RetentionString"), "hold": _bool(h.get("X-HCP-RetentionHold")),
        "shred": _bool(h.get("X-HCP-Shred")), "index": _bool(h.get("X-HCP-Index")),
        "custom_metadata": _bool(h.get("X-HCP-CustomMetadata")), "annotations": annotations,
        "content_type": h.get("Content-Type"),
    }


async def get_object(client: HcpClient, cluster: ClusterConfig, namespace: str, path: str,
                     max_bytes: int = DEFAULT_MAX_BYTES) -> dict:
    resp = await client.request("GET", object_url(cluster, namespace, path),
                                headers={"Range": f"bytes=0-{max_bytes - 1}"})
    data = resp.content[:max_bytes]
    size = _int(resp.headers.get("X-HCP-Size"))
    out = {"path": "/" + _clean(path), "size": size, "content_type": resp.headers.get("Content-Type"),
           "preview_bytes": len(data), "truncated": size is not None and size > len(data),
           "sha256_of_preview": hashlib.sha256(data).hexdigest()}
    try:
        text = data.decode("utf-8")
        if "\x00" in text:
            raise UnicodeDecodeError("utf-8", data, 0, 1, "NUL")
        out["text"] = text
        out["binary"] = False
    except UnicodeDecodeError:
        out["binary"] = True
    return out


CM = {"type": "custom-metadata"}


async def list_annotations(client: HcpClient, cluster: ClusterConfig, namespace: str, path: str) -> List[dict]:
    return (await stat_object(client, cluster, namespace, path))["annotations"]


async def get_annotation(client: HcpClient, cluster: ClusterConfig, namespace: str, path: str,
                         name: str = "default") -> dict:
    resp = await client.request("GET", object_url(cluster, namespace, path),
                                params={**CM, "annotation": names.annotation(name)})
    return {"path": "/" + _clean(path), "annotation": name, "content": resp.text}


def _record(cluster: ClusterConfig, namespace: str, path: str) -> None:
    RECENT_WRITES[(cluster.name, namespace, "/" + _clean(path))] = time.time()


async def put_object(client: HcpClient, cluster: ClusterConfig, namespace: str, path: str,
                     content: bytes) -> dict:
    resp = await client.request("PUT", object_url(cluster, namespace, path), content=content)
    _record(cluster, namespace, path)
    return {"path": "/" + _clean(path), "status": resp.status_code, "hash": resp.headers.get("X-HCP-Hash")}


async def put_annotation(client: HcpClient, cluster: ClusterConfig, namespace: str, path: str,
                         name: str, content: str) -> dict:
    resp = await client.request("PUT", object_url(cluster, namespace, path),
                                params={**CM, "annotation": names.annotation(name)}, content=content.encode("utf-8"))
    _record(cluster, namespace, path)
    return {"path": "/" + _clean(path), "annotation": name, "status": resp.status_code}


async def delete_object(client: HcpClient, cluster: ClusterConfig, namespace: str, path: str) -> dict:
    resp = await client.request("DELETE", object_url(cluster, namespace, path))
    return {"path": "/" + _clean(path), "status": resp.status_code}


async def list_namespaces(client: HcpClient, cluster: ClusterConfig) -> List[dict]:
    """Namespaces the account can access: GET https://<tenant>.<domain>/proc."""
    resp = await client.request("GET", names.check_host(
        f"https://{names.name(cluster.tenant or '', 'tenant')}.{cluster.domain}/proc", cluster.domain))
    rows = []
    for e in ET.fromstring(resp.content).iter("namespace"):
        a = e.attrib
        rows.append({"name": a.get("name"), "versioning": _bool(a.get("versioningEnabled")),
                     "search": _bool(a.get("searchEnabled")), "retention_mode": a.get("retentionMode"),
                     "hash_scheme": a.get("hashScheme"), "dpl": _int(a.get("dpl")),
                     "description": a.get("description") or None})
    return rows

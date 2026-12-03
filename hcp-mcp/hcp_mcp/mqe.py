"""Metadata Query API (MQE) helpers, ported from hcp-mqe-search (tested against HCP 10.1).

POST https://<tenant>.<domain>/query with a JSON body. Namespaces are written
"<namespace>.<tenant>" inside the query. Name matching goes through objectPath because utf8Name
rejects a leading wildcard; ingestTime is in epoch seconds.
"""
from __future__ import annotations

import fnmatch
import re
import time
from datetime import datetime, timezone
from typing import Iterable, List, Optional, Tuple

from . import names, rest
from .client import HcpClient
from .config import ClusterConfig

TRANSACTIONS = ("create", "delete", "purge", "prune")  # HCP 10.1 rejects "disposition" (HTTP 400)
# Matches every object. HCP 10.1 rejects "*" alone ("Leading wildcard is not allowed").
MATCH_ALL = "+size:[0 TO *]"


def quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def parse_time(text: str) -> datetime:
    t = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def build_query(namespace_full: Optional[str], *, name: Optional[str] = None,
                path: Optional[str] = None, size_min: Optional[int] = None,
                size_max: Optional[int] = None, ingested_after: Optional[str] = None,
                ingested_before: Optional[str] = None, custom_metadata: Optional[str] = None,
                custom_metadata_element: Optional[str] = None,
                raw: Optional[str] = None) -> Tuple[str, List[str]]:
    """Returns (query, warnings). Every criterion is required (+)."""
    terms: List[str] = []
    warnings: List[str] = []
    if namespace_full:
        terms.append(f"+namespace:{quoted(namespace_full)}")
    if name:
        terms.append(f"+objectPath:{quoted('*/' + name.lstrip('/'))}")
    if path:
        p = path if path.startswith("/") else "/" + path
        terms.append(f"+objectPath:{quoted(p.rstrip('/') + '/*')}")
    if size_min is not None or size_max is not None:
        terms.append(f"+size:[{size_min if size_min is not None else '*'} TO "
                     f"{size_max if size_max is not None else '*'}]")
    if ingested_after or ingested_before:
        lo = int(parse_time(ingested_after).timestamp()) if ingested_after else "*"
        hi = int(parse_time(ingested_before).timestamp()) if ingested_before else "*"
        terms.append(f"+ingestTime:[{lo} TO {hi}]")
    if custom_metadata:
        terms.append(f"+customMetadataContent:{quoted(custom_metadata)}")
    if custom_metadata_element:
        element, sep, value = custom_metadata_element.partition("=")
        if not sep or not element or not value:
            raise ValueError("custom_metadata_element takes ELEMENT=VALUE, e.g. department=finance")
        if re.search(r"[^\w]", value):
            warnings.append("values with spaces or punctuation often don't match by element; "
                            "search with custom_metadata and just the value instead")
        terms.append(f"+customMetadataContent:{quoted(f'{element}.{value}.{element}')}")
    if raw:
        if re.search(r"\s(AND|OR)\s", raw):
            warnings.append("MQE has no AND/OR keywords; mark each required criterion with + "
                            "(e.g. '+hold:true +size:[0 TO 1000]')")
        terms.append(f"+({raw})")
    return (" ".join(terms) if terms else MATCH_ALL), warnings


def _url(cluster: ClusterConfig) -> str:
    return names.check_host(f"https://{names.name(cluster.tenant or '', 'tenant')}.{cluster.domain}/query",
                            cluster.domain)


async def _post(client: HcpClient, cluster: ClusterConfig, body: dict) -> dict:
    resp = await client.request("POST", _url(cluster), json=body,
                                headers={"Accept": "application/json",
                                         "Content-Type": "application/json"})
    return resp.json()["queryResult"]


_PATH_TERM = re.compile(r'objectPath:"((?:[^"\\]|\\.)*)"')
_NS_TERM = re.compile(r'namespace:"([^".]+)\.')


def _recent_write(cluster: ClusterConfig, query: str) -> bool:
    """True if this process wrote, within the indexing window, an object the query could match."""
    now = time.time()
    patterns = [p.replace('\\"', '"') for p in _PATH_TERM.findall(query)]
    namespaces = set(_NS_TERM.findall(query))
    for (cl, ns, path), t in rest.RECENT_WRITES.items():
        if cl != cluster.name or now - t >= rest.RECENT_WRITE_WINDOW:
            continue
        if namespaces and ns not in namespaces:
            continue
        if patterns and not all(fnmatch.fnmatchcase(path, p) for p in patterns):
            continue
        return True
    return False


async def object_query(client: HcpClient, cluster: ClusterConfig, *, query: str,
                       namespace: Optional[str] = None, fields: Optional[List[str]] = None,
                       sort: Optional[str] = None, count: int = 100, offset: int = 0) -> dict:
    """One page of an object query. `namespace` (short name) is added as a required clause."""
    if namespace:
        ns_full = f"{names.name(namespace, 'namespace')}.{cluster.tenant}"
        query = f"+namespace:{quoted(ns_full)} {query}".strip()
    body: dict = {"object": {"query": query, "count": count, "offset": offset, "verbose": "true"}}
    if fields:
        body["object"]["objectProperties"] = ",".join(fields)
    if sort:
        body["object"]["sort"] = sort
    result = await _post(client, cluster, body)
    status = result.get("status", {})
    out = {"query": query, "results": result.get("resultSet", []),
           "total": int(status.get("totalResults", 0)), "status": status.get("code", ""),
           "offset": offset, "warnings": []}
    if out["total"] == 0 and _recent_write(cluster, query):
        out["note"] = "indexing lag possible"
    return out


def validate_transactions(transactions: Iterable[str]) -> List[str]:
    bad = [t for t in transactions if t not in TRANSACTIONS]
    if bad:
        raise ValueError(f"unsupported transaction type(s) {bad}; use {list(TRANSACTIONS)}")
    return list(transactions)


async def operation_query(client: HcpClient, cluster: ClusterConfig, *, namespaces: List[str],
                          start: Optional[str], end: Optional[str], transactions: List[str],
                          count: int = 100, last_result: Optional[dict] = None) -> dict:
    """One page of an operation query (create/delete/purge/prune history)."""
    meta: dict = {}
    if namespaces:
        meta["namespaces"] = {"namespace": [f"{names.name(n, 'namespace')}.{cluster.tenant}" for n in namespaces]}
    if transactions:
        meta["transactions"] = {"transaction": validate_transactions(transactions)}
    if start or end:
        meta["changeTime"] = {}
        if start:
            meta["changeTime"]["start"] = int(parse_time(start).timestamp() * 1000)
        if end:
            meta["changeTime"]["end"] = int(parse_time(end).timestamp() * 1000)
    body: dict = {"operation": {"count": count, "verbose": "true", "systemMetadata": meta}}
    if last_result:
        body["operation"]["lastResult"] = last_result
    result = await _post(client, cluster, body)
    rows = result.get("resultSet", [])
    complete = result.get("status", {}).get("code") == "COMPLETE"
    nxt = None
    if rows and not complete:
        tail = rows[-1]
        nxt = {"urlName": tail.get("urlName"),
               "changeTimeMilliseconds": tail.get("changeTimeMilliseconds"),
               "version": tail.get("version")}
    return {"results": rows, "status": result.get("status", {}).get("code", ""),
            "next_last_result": nxt,
            "note": "HCP leaves out roughly the last two minutes of changes"}

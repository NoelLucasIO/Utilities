"""Tools for the data profile (tenant account): browse, read, search, and guarded writes."""
from __future__ import annotations

from typing import Any, List, Literal, Optional
from urllib.parse import urlencode

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import mqe, rest
from .client import HcpError
from .guard import check_allowlist, dry_run
from .output import Redactor, render
from .runtime import Runtime

Fmt = Literal["json", "markdown", "csv"]
TABLE_COLUMNS = ("objectPath", "size", "ingestTimeString", "retentionString", "hold", "customMetadata", "replicated")


def _shape(rt: Runtime, cluster_name: Optional[str], rows: List[dict], fmt: Fmt, redact: bool,
           names: List[str]) -> Any:
    if redact:
        rows = Redactor.for_cluster(rt.cluster(cluster_name), names).redact(rows)
    return render(rows, fmt)


def register_data_tools(mcp: MCPServer, rt: Runtime) -> None:

    @mcp.tool()
    async def ping(cluster: Optional[str] = None) -> dict:
        """One authenticated request (a count-only metadata query) to check reachability and the
        login. If it fails, all further calls stop until the credential is fixed."""
        c, cl = rt.cluster(cluster), rt.client(cluster)
        res = await rt.run("ping", mqe.object_query(cl, c, query=mqe.MATCH_ALL, count=0))
        return {"ok": True, "cluster": c.name, "tenant": c.tenant, "objects_visible": res["total"]}

    @mcp.tool()
    async def list_namespaces(cluster: Optional[str] = None, format: Fmt = "json", redact: bool = False) -> Any:
        """Namespaces this account can access, with versioning/search/retention settings."""
        c = rt.cluster(cluster)

        async def listing():
            try:
                return await rest.list_namespaces(rt.client(cluster), c)
            except HcpError as exc:
                if exc.status == 403:
                    raise ToolError("HCP refused the namespace listing (/proc) for this account (HTTP 403). "
                                    "Use the admin profile's list_namespaces(tenant), or name the namespace "
                                    f"directly; this cluster's writable namespaces: {', '.join(c.write_allowlist)}") from None
                raise
        rows = await rt.run("list_namespaces", listing())
        return _shape(rt, cluster, rows, format, redact, [r["name"] for r in rows])

    @mcp.tool()
    async def list_objects(namespace: str, path: str = "/", limit: int = 500, offset: int = 0,
                           cluster: Optional[str] = None, format: Fmt = "json", redact: bool = False) -> Any:
        """Directory listing of a namespace path: objects and subdirectories, `limit` entries
        (max 2000) from `offset`. Page with the returned next_offset."""
        c = rt.cluster(cluster)
        rows = await rt.run("list_objects", rest.list_dir(rt.client(cluster), c, namespace, path))
        limit, offset = max(1, min(limit, 2000)), max(0, offset)
        page = rows[offset:offset + limit]
        more = offset + len(page) < len(rows)
        if format != "json":
            table = _shape(rt, cluster, page, format, redact, [namespace])
            return table + (f"\n\n({len(rows)} entries; more from offset {offset + len(page)})" if more else "")
        out = {"entries": page, "total": len(rows), "offset": offset, "truncated": more,
               "next_offset": offset + len(page) if more else None}
        return Redactor.for_cluster(c, [namespace]).redact(out) if redact else out

    @mcp.tool()
    async def stat_object(namespace: str, path: str, cluster: Optional[str] = None, redact: bool = False) -> dict:
        """System metadata of one object: size, hash, version, ingest time, retention, hold,
        shred, index, custom metadata annotations."""
        c = rt.cluster(cluster)
        out = await rt.run("stat_object", rest.stat_object(rt.client(cluster), c, namespace, path))
        return Redactor.for_cluster(c, [namespace]).redact(out) if redact else out

    @mcp.tool()
    async def get_object(namespace: str, path: str, max_bytes: int = rest.DEFAULT_MAX_BYTES,
                         cluster: Optional[str] = None) -> dict:
        """Preview an object's content (first max_bytes, default 256 KiB). Text is returned as
        text; binary content returns size and a hash of the preview only."""
        c = rt.cluster(cluster)
        return await rt.run("get_object", rest.get_object(rt.client(cluster), c, namespace, path,
                                                          max(1, min(max_bytes, 4 * rest.DEFAULT_MAX_BYTES))))

    @mcp.tool()
    async def list_annotations(namespace: str, path: str, cluster: Optional[str] = None) -> List[dict]:
        """Custom metadata annotations on an object (name and size)."""
        c = rt.cluster(cluster)
        return await rt.run("list_annotations", rest.list_annotations(rt.client(cluster), c, namespace, path))

    @mcp.tool()
    async def get_annotation(namespace: str, path: str, annotation: str = "default",
                             cluster: Optional[str] = None) -> dict:
        """Content of one custom metadata annotation."""
        c = rt.cluster(cluster)
        return await rt.run("get_annotation", rest.get_annotation(rt.client(cluster), c, namespace,
                                                                  path, annotation))

    @mcp.tool()
    async def mqe_object_query(namespace: Optional[str] = None, name: Optional[str] = None,
                               path: Optional[str] = None, size_min: Optional[int] = None,
                               size_max: Optional[int] = None, ingested_after: Optional[str] = None,
                               ingested_before: Optional[str] = None,
                               custom_metadata: Optional[str] = None,
                               custom_metadata_element: Optional[str] = None,
                               raw: Optional[str] = None, sort: Optional[str] = None,
                               fields: Optional[List[str]] = None,
                               count: int = 100, offset: int = 0, cluster: Optional[str] = None,
                               format: Fmt = "json", redact: bool = False) -> Any:
        """Search object metadata with the Metadata Query API (index-backed). All criteria are
        required matches. name: wildcard on the object name ('*.pdf'). path: folder prefix.
        Dates: ISO 8601. custom_metadata: words/phrase anywhere in custom metadata.
        custom_metadata_element: ELEMENT=VALUE, single-word values only. raw: extra MQE terms
        (use + for required, no AND/OR). sort e.g. 'size+desc'. fields: object properties to
        return (e.g. ['objectPath','size']). Page with offset."""
        c = rt.cluster(cluster)
        ns_full = f"{namespace}.{c.tenant}" if namespace else None
        try:
            query, warnings = mqe.build_query(
                ns_full, name=name, path=path, size_min=size_min, size_max=size_max,
                ingested_after=ingested_after, ingested_before=ingested_before,
                custom_metadata=custom_metadata, custom_metadata_element=custom_metadata_element, raw=raw)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        res = await rt.run("mqe_object_query", mqe.object_query(
            rt.client(cluster), c, query=query, fields=fields, sort=sort, count=max(0, min(count, 1000)),
            offset=max(0, offset)))
        res["warnings"] = warnings + res["warnings"]
        names = [namespace] if namespace else []
        if format != "json":
            # Tables get the columns a person reads; json keeps everything HCP returned.
            rows = [{k: r.get(k) for k in TABLE_COLUMNS} for r in res["results"]]
            return _shape(rt, cluster, rows, format, redact, names)
        return Redactor.for_cluster(c, names).redact(res) if redact else res

    @mcp.tool()
    async def mqe_operation_query(namespaces: Optional[List[str]] = None, start: Optional[str] = None,
                                  end: Optional[str] = None, transactions: Optional[List[str]] = None,
                                  count: int = 100, last_result: Optional[dict] = None,
                                  cluster: Optional[str] = None) -> dict:
        """History of create/delete/purge/prune operations (does not need the index). Page by
        passing the returned next_last_result as last_result."""
        c = rt.cluster(cluster)
        return await rt.run("mqe_operation_query", mqe.operation_query(
            rt.client(cluster), c, namespaces=namespaces or [], start=start, end=end,
            transactions=transactions or [], count=max(1, min(count, 1000)), last_result=last_result))

    @mcp.tool()
    async def put_object(namespace: str, path: str, content: str, confirm: bool = False,
                         cluster: Optional[str] = None) -> dict:
        """Write a text object into an allowlisted namespace. Without confirm=true, returns a
        dry run of exactly what would be sent."""
        c = rt.cluster(cluster)
        check_allowlist(c, namespace)
        url = rest.object_url(c, namespace, path)
        if not confirm:
            return dry_run("PUT", url, content)
        return await rt.run("put_object", rest.put_object(rt.client(cluster), c, namespace, path,
                                                          content.encode("utf-8")),
                            mutating=True, cluster=c.name, target=f"{namespace}:{path}")

    @mcp.tool()
    async def put_annotation(namespace: str, path: str, annotation: str, content: str,
                             confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Write a custom metadata annotation (XML) on an object in an allowlisted namespace.
        Without confirm=true, returns a dry run."""
        c = rt.cluster(cluster)
        check_allowlist(c, namespace)
        url = rest.object_url(c, namespace, path) + "?" + urlencode({"type": "custom-metadata", "annotation": annotation})
        if not confirm:
            return dry_run("PUT", url, content)
        return await rt.run("put_annotation", rest.put_annotation(rt.client(cluster), c, namespace,
                                                                  path, annotation, content),
                            mutating=True, cluster=c.name, target=f"{namespace}:{path}#{annotation}")

    @mcp.tool()
    async def delete_object(namespace: str, path: str, confirm: bool = False,
                            cluster: Optional[str] = None) -> dict:
        """Delete an object in an allowlisted namespace (with versioning on, HCP keeps prior
        versions). Without confirm=true, returns a dry run."""
        c = rt.cluster(cluster)
        check_allowlist(c, namespace)
        url = rest.object_url(c, namespace, path)
        if not confirm:
            return dry_run("DELETE", url)
        return await rt.run("delete_object", rest.delete_object(rt.client(cluster), c, namespace, path),
                            mutating=True, cluster=c.name, target=f"{namespace}:{path}")

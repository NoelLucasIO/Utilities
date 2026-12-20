"""Tools for the data profile: S3 as one S3 user. Reads anywhere the user can read; writes,
deletes and retention only in the cluster's write allowlist (VSP1O_WRITE_ALLOWLIST, default
mcp-scratch). Every VSP One Object bucket is versioned, so a plain delete only adds a delete
marker (reversible); deleting a version is the one-way operation.

S3 Tables (Iceberg REST catalog, 3.4) tools are read-only and marked experimental: the catalog's
path prefix and signing service were not verified in the lab when this was written.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import time
import uuid
from typing import Any, Dict, List, Literal, Optional

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .guard import check_allowlist, dry_run, require_ack
from .mapi import tls_verify
from .output import Redactor, render
from .runtime import Runtime
from .s3 import S3Error

Fmt = Literal["json", "markdown", "csv"]
PREVIEW_BYTES = 256 * 1024
MAX_PUT = 5 * 1024 * 1024
MAX_PRESIGN = 24 * 3600
HASH_MAX_OBJECTS = 10000          # objects per hash_objects call
HASH_MAX_BYTES = 10 * 1024 ** 3   # bytes read per hash_objects call
HASH_PARALLEL = 16                # objects read at once
HASH_CHUNK = 1024 * 1024
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# compare_file manifests (sha256sum format) are read from here; the deploy mounts a host
# directory read-only.
MANIFEST_DIR = os.environ.get("VSP1O_MCP_MANIFEST_DIR", "/manifests")
_MANIFEST_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_SEGMENT = re.compile(r"^[A-Za-z0-9_.:%-]{1,255}$")


def _iso(v: Any) -> Any:
    return v.isoformat() if hasattr(v, "isoformat") else v


def _obj_row(o: dict) -> dict:
    return {"key": o.get("Key"), "size": o.get("Size"), "modified": _iso(o.get("LastModified")),
            "etag": (o.get("ETag") or "").strip('"'), "storage_class": o.get("StorageClass"),
            **({"version_id": o.get("VersionId"), "latest": o.get("IsLatest")} if "VersionId" in o else {})}


def register_data_tools(mcp: MCPServer, rt: Runtime) -> None:

    def view(cluster, data, fmt: Fmt = "json", redact: bool = False):
        if redact:
            data = Redactor.for_cluster(rt.cluster(cluster)).redact(data)
        if isinstance(data, list) and (fmt != "json" or not data):
            return render(data, fmt) if data else "(no rows)"
        return data

    def writable(cluster: Optional[str], bucket: str) -> None:
        check_allowlist(rt.cluster(cluster).write_allowlist, bucket)

    async def optional(s3, op: str, **kw) -> Any:
        """Bucket sub-resources that are simply absent answer with a 404-style code; report None."""
        try:
            r = await s3.call(op, **kw)
            return {k: _iso(v) for k, v in r.items()} if isinstance(r, dict) else r
        except S3Error as exc:
            return None if exc.status in (404, 501) or "NoSuch" in exc.code or "NotFound" in exc.code \
                else {"error": exc.code}

    # --- reads --------------------------------------------------------------------------------
    @mcp.tool()
    async def ping(cluster: Optional[str] = None) -> dict:
        """One ListBuckets call to check the endpoint and the access key."""
        s3 = rt.s3(cluster)
        r = await rt.run("ping", s3.call("list_buckets"))
        return {"ok": True, "cluster": s3.cluster.name, "endpoint": s3.cluster.s3_endpoint,
                "owner": (r.get("Owner") or {}).get("DisplayName"), "buckets": len(r.get("Buckets") or []),
                "write_allowlist": list(s3.cluster.write_allowlist)}

    @mcp.tool()
    async def list_buckets(cluster: Optional[str] = None, format: Fmt = "json", redact: bool = False) -> Any:
        """Buckets this S3 user can see, with creation time and whether this server may write there."""
        s3 = rt.s3(cluster)
        r = await rt.run("list_buckets", s3.call("list_buckets"))
        rows = [{"bucket": b["Name"], "created": _iso(b.get("CreationDate")),
                 "writable_here": b["Name"] in s3.cluster.write_allowlist} for b in r.get("Buckets") or []]
        return view(cluster, rows, format, redact)

    @mcp.tool()
    async def bucket_info(bucket: str, cluster: Optional[str] = None) -> dict:
        """Everything configured on a bucket: versioning, Object Lock (default retention), tags,
        policy, lifecycle, CORS, encryption, replication, notifications, ownership."""
        s3 = rt.s3(cluster)

        async def go():
            await s3.call("head_bucket", Bucket=bucket)
            keys = {"versioning": "get_bucket_versioning", "object_lock": "get_object_lock_configuration",
                    "tags": "get_bucket_tagging", "policy": "get_bucket_policy",
                    "lifecycle": "get_bucket_lifecycle_configuration", "cors": "get_bucket_cors",
                    "encryption": "get_bucket_encryption", "replication": "get_bucket_replication",
                    "notifications": "get_bucket_notification_configuration",
                    "ownership": "get_bucket_ownership_controls", "location": "get_bucket_location"}
            vals = await asyncio.gather(*(optional(s3, op, Bucket=bucket) for op in keys.values()))
            return {"bucket": bucket, "writable_here": bucket in s3.cluster.write_allowlist, **dict(zip(keys, vals))}
        return await rt.run("bucket_info", go())

    @mcp.tool()
    async def list_objects(bucket: str, prefix: str = "", delimiter: Optional[str] = "/", limit: int = 1000,
                           cluster: Optional[str] = None, format: Fmt = "json", redact: bool = False) -> Any:
        """Objects (latest versions) under a prefix. With delimiter="/" (default) sub-prefixes are
        returned as folders (in csv/markdown: rows with type=folder); delimiter=None lists
        recursively. Up to limit (max 10000)."""
        s3 = rt.s3(cluster)
        limit = max(1, min(limit, 10000))

        async def go():
            rows, folders, token = [], [], None
            while len(rows) < limit:
                kw = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": min(1000, limit - len(rows))}
                if delimiter:
                    kw["Delimiter"] = delimiter
                if token:
                    kw["ContinuationToken"] = token
                r = await s3.call("list_objects_v2", **kw)
                rows += [_obj_row(o) for o in r.get("Contents") or []]
                folders += [p["Prefix"] for p in r.get("CommonPrefixes") or []]
                token = r.get("NextContinuationToken")
                if not r.get("IsTruncated"):
                    break
            return rows[:limit], folders, bool(token)
        rows, folders, more = await rt.run("list_objects", go())
        if format != "json":
            table = rows
            if folders:  # one table: folders as rows beside the objects, in key order
                table = sorted([dict(r, type="object") for r in rows] +
                               [{"key": f, "type": "folder"} for f in folders], key=lambda r: r["key"])
            return view(cluster, table, format, redact)
        return view(cluster, {"objects": rows, "folders": folders, "truncated": more}, redact=redact)

    @mcp.tool()
    async def list_versions(bucket: str, prefix: str = "", limit: int = 1000, cluster: Optional[str] = None,
                            format: Fmt = "json", redact: bool = False) -> Any:
        """Every version and delete marker under a prefix (newest first per key)."""
        s3 = rt.s3(cluster)
        limit = max(1, min(limit, 10000))

        async def go():
            rows, km, vm = [], None, None
            while len(rows) < limit:
                kw = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": min(1000, limit - len(rows))}
                if km:
                    kw.update(KeyMarker=km, **({"VersionIdMarker": vm} if vm else {}))
                r = await s3.call("list_object_versions", **kw)
                rows += [dict(_obj_row(v), delete_marker=False) for v in r.get("Versions") or []]
                rows += [{"key": d["Key"], "version_id": d["VersionId"], "latest": d.get("IsLatest"),
                          "modified": _iso(d.get("LastModified")), "delete_marker": True}
                         for d in r.get("DeleteMarkers") or []]
                km, vm = r.get("NextKeyMarker"), r.get("NextVersionIdMarker")
                if not r.get("IsTruncated"):
                    break
            rows.sort(key=lambda x: (x["key"], x.get("modified") or ""), reverse=False)
            return rows[:limit]
        return view(cluster, await rt.run("list_versions", go()), format, redact)

    @mcp.tool()
    async def stat_object(bucket: str, key: str, version_id: Optional[str] = None,
                          cluster: Optional[str] = None) -> dict:
        """Metadata of one object: size, type, ETag, user metadata, tags, retention and legal hold."""
        s3 = rt.s3(cluster)
        v = {"VersionId": version_id} if version_id else {}

        async def go():
            h = await s3.call("head_object", Bucket=bucket, Key=key, **v)
            tags, ret, hold = await asyncio.gather(
                optional(s3, "get_object_tagging", Bucket=bucket, Key=key, **v),
                optional(s3, "get_object_retention", Bucket=bucket, Key=key, **v),
                optional(s3, "get_object_legal_hold", Bucket=bucket, Key=key, **v))
            return {"bucket": bucket, "key": key, "version_id": h.get("VersionId"),
                    "size": h.get("ContentLength"), "content_type": h.get("ContentType"),
                    "etag": (h.get("ETag") or "").strip('"'), "modified": _iso(h.get("LastModified")),
                    "metadata": h.get("Metadata"), "storage_class": h.get("StorageClass"),
                    "tags": {t["Key"]: t["Value"] for t in (tags or {}).get("TagSet", [])} if tags else None,
                    "retention": (ret or {}).get("Retention"), "legal_hold": (hold or {}).get("LegalHold"),
                    "object_lock": {k: _iso(h.get(k)) for k in ("ObjectLockMode", "ObjectLockRetainUntilDate",
                                                                "ObjectLockLegalHoldStatus") if h.get(k)}}
        return await rt.run("stat_object", go())

    @mcp.tool()
    async def get_object(bucket: str, key: str, version_id: Optional[str] = None, max_bytes: int = 65536,
                         cluster: Optional[str] = None) -> dict:
        """The start of an object's content (up to 256 KiB): text as text, anything else as base64.
        For full downloads use presign_url."""
        s3 = rt.s3(cluster)
        n = max(1, min(max_bytes, PREVIEW_BYTES))
        kw = {"Bucket": bucket, "Key": key, "Range": f"bytes=0-{n - 1}"}
        if version_id:
            kw["VersionId"] = version_id

        async def go():
            r = await s3.call("get_object", **kw)
            body = await asyncio.get_running_loop().run_in_executor(None, r["Body"].read)
            total = int((r.get("ContentRange") or "/0").rsplit("/", 1)[-1] or 0) or len(body)
            try:
                content, enc = body.decode("utf-8"), "text"
            except UnicodeDecodeError:
                content, enc = base64.b64encode(body).decode(), "base64"
            return {"key": key, "version_id": r.get("VersionId"), "content_type": r.get("ContentType"),
                    "size": total, "returned_bytes": len(body), "truncated": len(body) < total,
                    "encoding": enc, "content": content}
        return await rt.run("get_object", go())

    @mcp.tool()
    async def hash_objects(bucket: str, prefix: str = "", versions: bool = False, cursor: Optional[str] = None,
                           limit: int = 1000, compare_to: Optional[Dict[str, str]] = None,
                           compare_file: Optional[str] = None,
                           cluster: Optional[str] = None, format: Fmt = "json", redact: bool = False) -> Any:
        """SHA-256 of objects, read in full on the server; no content is returned. Lists the prefix
        flat (no delimiter: every object below it) after cursor, up to limit objects (max 10000)
        and 10 GiB per call; next_cursor continues. versions=true hashes every version (delete
        markers skipped). compare_to={key: sha256 hex} instead checks those keys (latest version)
        and returns counts plus only the keys that mismatch or are missing. compare_file names a
        manifest in the server's manifest directory, in sha256sum format ("<sha256>  <key>" per
        line), so a large key list never passes through the chat; it is checked from line cursor
        (0-based), limit lines at a time, and next_cursor is the next line. Comparisons also stop
        at 10 GiB read (stopped="bytes")."""
        s3 = rt.s3(cluster)
        limit = max(1, min(limit, HASH_MAX_OBJECTS))
        manifest: Optional[List[tuple]] = None  # (line number, key, sha256)
        if compare_file is not None:
            if compare_to is not None:
                raise ToolError("give compare_to or compare_file, not both")
            if not _MANIFEST_NAME.match(compare_file or ""):
                raise ToolError("compare_file is a file name in the manifest directory (letters, digits, . _ -)")
            path = os.path.join(MANIFEST_DIR, compare_file)
            try:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
            except OSError as exc:
                raise ToolError(f"compare_file {compare_file}: {exc.strerror}") from None
            manifest = []
            for n, line in enumerate(text.splitlines(), 1):
                if not line.strip():
                    continue
                h, rest = line[:64].lower(), line[64:]
                if not _SHA256.match(h) or len(rest) < 3 or rest[0] != " " or rest[1] not in " *":
                    raise ToolError(f"compare_file {compare_file}: line {n} is not '<sha256>  <key>'")
                manifest.append((n, rest[2:], h))
        if compare_to is not None:
            if not compare_to or len(compare_to) > HASH_MAX_OBJECTS:
                raise ToolError(f"compare_to takes 1 to {HASH_MAX_OBJECTS} keys")
            bad = [k for k, v in compare_to.items() if not _SHA256.match(str(v).lower())]
            if bad:
                raise ToolError(f"compare_to values must be sha256 hex (64 characters): {bad[:5]}")

        def digest(body) -> tuple:
            h, n = hashlib.sha256(), 0
            for chunk in iter(lambda: body.read(HASH_CHUNK), b""):
                h.update(chunk)
                n += len(chunk)
            return h.hexdigest(), n

        async def one(key: str, version_id: Optional[str]) -> dict:
            kw = {"Bucket": bucket, "Key": key, **({"VersionId": version_id} if version_id else {})}
            row = {"key": key, **({"version_id": version_id} if versions else {})}
            try:
                r = await s3.call("get_object", **kw)
                sha, n = await asyncio.to_thread(digest, r["Body"])
                return dict(row, size=n, sha256=sha)
            except S3Error as exc:
                return dict(row, error=exc.code)

        async def run_all(items: List[tuple], budget: bool = False) -> List[dict]:
            """With budget, objects not started once HASH_MAX_BYTES have been read come back as
            {"skipped": True} (the caller continues from the first one)."""
            sem = asyncio.Semaphore(HASH_PARALLEL)
            read = [0]

            async def guarded(it):
                async with sem:
                    if budget and read[0] >= HASH_MAX_BYTES:
                        return {"key": it[0], "skipped": True}
                    row = await one(*it)
                    read[0] += row.get("size", 0)
                    return row
            return list(await asyncio.gather(*(guarded(it) for it in items)))

        async def listed() -> tuple:
            """(key, version_id, size) up to limit, and whether more exist."""
            out: List[tuple] = []
            token = km = vm = None
            while len(out) < limit:
                kw = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": min(1000, limit - len(out))}
                if versions:
                    if km:
                        kw.update(KeyMarker=km, **({"VersionIdMarker": vm} if vm else {}))
                    elif cursor:
                        kw["KeyMarker"] = cursor
                    r = await s3.call("list_object_versions", **kw)
                    out += [(v["Key"], v.get("VersionId"), v.get("Size") or 0) for v in r.get("Versions") or []]
                    km, vm = r.get("NextKeyMarker"), r.get("NextVersionIdMarker")
                else:
                    if token:
                        kw["ContinuationToken"] = token
                    elif cursor:
                        kw["StartAfter"] = cursor
                    r = await s3.call("list_objects_v2", **kw)
                    out += [(o["Key"], None, o.get("Size") or 0) for o in r.get("Contents") or []]
                    token = r.get("NextContinuationToken")
                if not r.get("IsTruncated"):
                    return out, False
            return out[:limit], True

        async def go():
            if compare_to is not None or manifest is not None:
                if manifest is not None:
                    try:
                        start = int(cursor or 0)
                    except ValueError:
                        raise ToolError("with compare_file, cursor is a line offset (0, 1000, ...)") from None
                    batch = manifest[start:start + limit]
                    entries = [(n, k, h) for n, k, h in batch]
                else:
                    start, entries = 0, [(None, k, str(compare_to[k]).lower()) for k in sorted(compare_to)]
                rows = await run_all([(k, None) for _, k, _ in entries], budget=True)
                res = {"checked": 0, "match": 0, "mismatch": 0, "missing": 0, "error": 0, "problems": []}
                skipped_at = None
                for i, ((n, _, want), row) in enumerate(zip(entries, rows)):
                    if row.get("skipped"):
                        skipped_at = i if skipped_at is None else skipped_at
                        continue
                    if "sha256" in row:
                        result = "match" if row["sha256"] == want else "mismatch"
                    else:
                        result = "missing" if row["error"] in ("NoSuchKey", "404", "NotFound") else "error"
                    res["checked"] += 1
                    res[result] += 1
                    if result != "match":
                        res["problems"].append(dict(row, result=result, expected=want,
                                                    **({"line": n} if n is not None else {})))
                res["stopped"] = "bytes" if skipped_at is not None else None
                if manifest is not None:
                    nxt = start + (skipped_at if skipped_at is not None else len(entries))
                    res.update(file=compare_file, lines=len(manifest),
                               next_cursor=str(nxt) if nxt < len(manifest) else None)
                elif skipped_at is not None:
                    res["not_checked"] = [k for (_, k, _), r in zip(entries, rows) if r.get("skipped")]
                return res
            items, more = await listed()
            take, total, stopped = [], 0, None
            for key, vid, size in items:
                if take and total + size > HASH_MAX_BYTES:
                    stopped = "bytes"
                    break
                take.append((key, vid))
                total += size
            if stopped is None and more:
                stopped = "limit"
            if versions and stopped and take:
                # never split one key's versions across calls: the cursor is a key marker
                last = take[-1][0]
                if any(k == last for k, _, _ in items[len(take):]):
                    take = [t for t in take if t[0] != last] or take
            rows = await run_all(take)
            return {"bucket": bucket, "prefix": prefix, "objects": len(rows),
                    "bytes": sum(r.get("size", 0) for r in rows),
                    "errors": sum(1 for r in rows if "error" in r), "rows": rows,
                    "next_cursor": take[-1][0] if stopped and take else None, "stopped": stopped}
        res = await rt.run("hash_objects", go())
        if format != "json" and "rows" in res:
            return view(cluster, res["rows"], format, redact)
        return view(cluster, res, redact=redact)

    @mcp.tool()
    async def presign_url(bucket: str, key: str, expires_seconds: int = 3600,
                          cluster: Optional[str] = None) -> dict:
        """A time-limited GET URL for one object (max 24 hours). Anyone with the URL can download
        the object until it expires."""
        s3 = rt.s3(cluster)
        exp = max(60, min(expires_seconds, MAX_PRESIGN))
        url = await rt.run("presign_url", asyncio.to_thread(s3.presign, bucket, key, exp))
        return {"url": url, "expires_seconds": exp}

    @mcp.tool()
    async def bucket_usage(bucket: str, prefix: str = "", include_versions: bool = True, max_keys: int = 200000,
                           cluster: Optional[str] = None) -> dict:
        """Objects and bytes in a bucket (or prefix), current versions vs noncurrent versions vs
        delete markers, by listing (stops at max_keys, so large buckets give a partial count)."""
        s3 = rt.s3(cluster)

        async def go():
            cur = dict(objects=0, bytes=0)
            old = dict(versions=0, bytes=0)
            markers, seen, km, vm, done = 0, 0, None, None, True
            op = "list_object_versions" if include_versions else "list_objects_v2"
            token = None
            while True:
                kw: Dict[str, Any] = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": 1000}
                if include_versions and km:
                    kw.update(KeyMarker=km, **({"VersionIdMarker": vm} if vm else {}))
                if not include_versions and token:
                    kw["ContinuationToken"] = token
                r = await s3.call(op, **kw)
                for v in (r.get("Versions") if include_versions else r.get("Contents")) or []:
                    seen += 1
                    if not include_versions or v.get("IsLatest"):
                        cur["objects"] += 1
                        cur["bytes"] += v.get("Size", 0)
                    else:
                        old["versions"] += 1
                        old["bytes"] += v.get("Size", 0)
                markers += len(r.get("DeleteMarkers") or [])
                km, vm, token = r.get("NextKeyMarker"), r.get("NextVersionIdMarker"), r.get("NextContinuationToken")
                if not r.get("IsTruncated"):
                    break
                if seen >= max_keys:
                    done = False
                    break
            return {"bucket": bucket, "prefix": prefix, "current": cur,
                    "noncurrent": old if include_versions else None,
                    "delete_markers": markers if include_versions else None, "complete": done}
        return await rt.run("bucket_usage", go())

    @mcp.tool()
    async def list_multipart_uploads(bucket: str, cluster: Optional[str] = None, format: Fmt = "json") -> Any:
        """Incomplete multipart uploads (they hold capacity until completed or aborted)."""
        s3 = rt.s3(cluster)
        r = await rt.run("list_multipart_uploads", s3.call("list_multipart_uploads", Bucket=bucket))
        rows = [{"key": u["Key"], "upload_id": u["UploadId"], "initiated": _iso(u.get("Initiated"))}
                for u in r.get("Uploads") or []]
        return view(cluster, rows, format)

    # --- writes (allowlisted buckets only) ------------------------------------------------------
    @mcp.tool()
    async def put_object(bucket: str, key: str, content: str, encoding: Literal["text", "base64"] = "text",
                         content_type: Optional[str] = None, metadata: Optional[Dict[str, str]] = None,
                         confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Write an object (up to 5 MiB) in an allowlisted bucket. Overwriting adds a new version;
        the old one stays."""
        writable(cluster, bucket)
        data = base64.b64decode(content) if encoding == "base64" else content.encode()
        if len(data) > MAX_PUT:
            raise ToolError("content larger than 5 MiB")
        req = {"Bucket": bucket, "Key": key, "Body": data,
               **({"ContentType": content_type} if content_type else {}), **({"Metadata": metadata} if metadata else {})}
        if not confirm:
            return dry_run("put object", {"bucket": bucket, "key": key, "bytes": len(data),
                                          "content_type": content_type, "metadata": metadata})
        s3 = rt.s3(cluster)
        r = await rt.run("put_object", s3.call("put_object", **req), mutating=True, cluster=s3.cluster.name,
                         target=f"{bucket}/{key}")
        return {"bucket": bucket, "key": key, "version_id": r.get("VersionId"), "etag": (r.get("ETag") or "").strip('"')}

    @mcp.tool()
    async def copy_object(source_bucket: str, source_key: str, bucket: str, key: str,
                          source_version_id: Optional[str] = None, confirm: bool = False,
                          cluster: Optional[str] = None) -> dict:
        """Server-side copy into an allowlisted bucket (the source may be anywhere readable)."""
        writable(cluster, bucket)
        src = {"Bucket": source_bucket, "Key": source_key, **({"VersionId": source_version_id} if source_version_id else {})}
        if not confirm:
            return dry_run("copy object", {"from": src, "to": f"{bucket}/{key}"})
        s3 = rt.s3(cluster)
        r = await rt.run("copy_object", s3.call("copy_object", Bucket=bucket, Key=key, CopySource=src),
                         mutating=True, cluster=s3.cluster.name, target=f"{bucket}/{key}")
        return {"bucket": bucket, "key": key, "version_id": r.get("VersionId")}

    @mcp.tool()
    async def restore_version(bucket: str, key: str, version_id: str, confirm: bool = False,
                              cluster: Optional[str] = None) -> dict:
        """Make an older version current again (copies it on top; also undoes a delete marker)."""
        return await copy_object(bucket, key, bucket, key, source_version_id=version_id, confirm=confirm,
                                 cluster=cluster)

    @mcp.tool()
    async def delete_object(bucket: str, key: str, confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Delete an object in an allowlisted bucket. Buckets are versioned, so this adds a delete
        marker: the data stays and restore_version brings it back."""
        writable(cluster, bucket)
        if not confirm:
            return dry_run("delete object (adds a delete marker; reversible)", {"bucket": bucket, "key": key})
        s3 = rt.s3(cluster)
        r = await rt.run("delete_object", s3.call("delete_object", Bucket=bucket, Key=key), mutating=True,
                         cluster=s3.cluster.name, target=f"{bucket}/{key}")
        return {"bucket": bucket, "key": key, "delete_marker": r.get("DeleteMarker"),
                "marker_version_id": r.get("VersionId")}

    @mcp.tool()
    async def delete_version(bucket: str, key: str, version_id: str, confirm: bool = False,
                             acknowledge: Optional[str] = None, cluster: Optional[str] = None) -> dict:
        """ONE-WAY: permanently delete one version (or remove one delete marker) in an allowlisted
        bucket. Refused by the system while the version is under retention or legal hold.
        acknowledge = "<bucket>/<key>@<version_id>"."""
        writable(cluster, bucket)
        target = f"{bucket}/{key}@{version_id}"
        if not confirm:
            return dry_run("permanently delete a version", {"bucket": bucket, "key": key, "version_id": version_id},
                           one_way=True, acknowledge_with=target)
        require_ack(target, acknowledge)
        s3 = rt.s3(cluster)
        await rt.run("delete_version", s3.call("delete_object", Bucket=bucket, Key=key, VersionId=version_id),
                     mutating=True, cluster=s3.cluster.name, target=target)
        return {"deleted": target}

    @mcp.tool()
    async def set_object_tags(bucket: str, key: str, tags: Dict[str, str], version_id: Optional[str] = None,
                              confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Replace an object's tags (up to 10) in an allowlisted bucket. {} removes them all."""
        writable(cluster, bucket)
        if len(tags) > 10:
            raise ToolError("S3 allows at most 10 tags per object")
        v = {"VersionId": version_id} if version_id else {}
        if not confirm:
            return dry_run("set object tags", {"bucket": bucket, "key": key, "tags": tags, **v})
        s3 = rt.s3(cluster)
        if tags:
            op = s3.call("put_object_tagging", Bucket=bucket, Key=key, **v,
                         Tagging={"TagSet": [{"Key": k, "Value": val} for k, val in tags.items()]})
        else:
            op = s3.call("delete_object_tagging", Bucket=bucket, Key=key, **v)
        await rt.run("set_object_tags", op, mutating=True, cluster=s3.cluster.name, target=f"{bucket}/{key}")
        return {"bucket": bucket, "key": key, "tags": tags}

    @mcp.tool()
    async def set_legal_hold(bucket: str, key: str, on: bool, version_id: Optional[str] = None,
                             confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Place or release a legal hold on an object version (bucket needs Object Lock), in an
        allowlisted bucket."""
        writable(cluster, bucket)
        v = {"VersionId": version_id} if version_id else {}
        if not confirm:
            return dry_run(f"legal hold {'ON' if on else 'OFF'}", {"bucket": bucket, "key": key, **v})
        s3 = rt.s3(cluster)
        await rt.run("set_legal_hold", s3.call("put_object_legal_hold", Bucket=bucket, Key=key, **v,
                                               LegalHold={"Status": "ON" if on else "OFF"}),
                     mutating=True, cluster=s3.cluster.name, target=f"{bucket}/{key}")
        return {"bucket": bucket, "key": key, "legal_hold": "ON" if on else "OFF"}

    @mcp.tool()
    async def set_retention(bucket: str, key: str, retain_until: str, version_id: Optional[str] = None,
                            confirm: bool = False, acknowledge: Optional[str] = None,
                            cluster: Optional[str] = None) -> dict:
        """ONE-WAY: COMPLIANCE retention until retain_until (ISO 8601). VSP One Object supports
        compliance mode only: nobody, root included, can delete the version or shorten the date
        until it passes. Allowlisted buckets with Object Lock only. acknowledge = "<bucket>/<key>"."""
        writable(cluster, bucket)
        from datetime import datetime, timezone
        try:
            until = datetime.fromisoformat(retain_until.replace("Z", "+00:00"))
        except ValueError:
            raise ToolError("retain_until must be ISO 8601, e.g. 2027-01-31T00:00:00Z") from None
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        target = f"{bucket}/{key}"
        v = {"VersionId": version_id} if version_id else {}
        if not confirm:
            return dry_run("set COMPLIANCE retention", {"bucket": bucket, "key": key, **v,
                                                        "retain_until": until.isoformat()},
                           one_way=True, acknowledge_with=target,
                           days=round((until - datetime.now(timezone.utc)).total_seconds() / 86400, 1))
        require_ack(target, acknowledge)
        s3 = rt.s3(cluster)
        await rt.run("set_retention", s3.call("put_object_retention", Bucket=bucket, Key=key, **v,
                                              Retention={"Mode": "COMPLIANCE", "RetainUntilDate": until}),
                     mutating=True, cluster=s3.cluster.name, target=target)
        return {"bucket": bucket, "key": key, "mode": "COMPLIANCE", "retain_until": until.isoformat()}

    @mcp.tool()
    async def abort_multipart_upload(bucket: str, key: str, upload_id: str, confirm: bool = False,
                                     cluster: Optional[str] = None) -> dict:
        """Abort an incomplete multipart upload in an allowlisted bucket (frees its parts)."""
        writable(cluster, bucket)
        if not confirm:
            return dry_run("abort multipart upload", {"bucket": bucket, "key": key, "upload_id": upload_id})
        s3 = rt.s3(cluster)
        await rt.run("abort_multipart_upload", s3.call("abort_multipart_upload", Bucket=bucket, Key=key,
                                                       UploadId=upload_id),
                     mutating=True, cluster=s3.cluster.name, target=f"{bucket}/{key}")
        return {"aborted": upload_id}

    @mcp.tool()
    async def create_bucket(bucket: str, object_lock: bool = False, confirm: bool = False,
                            acknowledge: Optional[str] = None, cluster: Optional[str] = None) -> dict:
        """Create a bucket whose name is in the write allowlist. object_lock=true cannot be turned
        off later (one-way; acknowledge = the bucket name)."""
        writable(cluster, bucket)
        req = {"Bucket": bucket, **({"ObjectLockEnabledForBucket": True} if object_lock else {})}
        if not confirm:
            return dry_run("create bucket", req, one_way=object_lock, acknowledge_with=bucket if object_lock else None)
        if object_lock:
            require_ack(bucket, acknowledge)
        s3 = rt.s3(cluster)
        await rt.run("create_bucket", s3.call("create_bucket", **req), mutating=True, cluster=s3.cluster.name,
                     target=bucket)
        return {"created": bucket, "object_lock": object_lock}

    @mcp.tool()
    async def delete_bucket(bucket: str, confirm: bool = False, acknowledge: Optional[str] = None,
                            cluster: Optional[str] = None) -> dict:
        """ONE-WAY: delete an EMPTY allowlisted bucket (no versions, no delete markers left).
        acknowledge = the bucket name."""
        writable(cluster, bucket)
        s3 = rt.s3(cluster)
        if not confirm:
            r = await rt.run("delete_bucket", s3.call("list_object_versions", Bucket=bucket, MaxKeys=1))
            empty = not (r.get("Versions") or r.get("DeleteMarkers"))
            return dry_run("delete bucket", {"bucket": bucket}, one_way=True, acknowledge_with=bucket, empty=empty)
        require_ack(bucket, acknowledge)
        await rt.run("delete_bucket", s3.call("delete_bucket", Bucket=bucket), mutating=True,
                     cluster=s3.cluster.name, target=bucket)
        return {"deleted": bucket}

    # --- S3 behaviour report ----------------------------------------------------------------------
    @mcp.tool()
    async def s3_compat_report(bucket: Optional[str] = None, confirm: bool = False,
                               cluster: Optional[str] = None) -> dict:
        """Run a battery of S3 operations against an allowlisted bucket (default: the first one)
        and report which behave as AWS S3 does: put/get/head, ranged and conditional GET, list v1
        and v2, versions and delete markers, tagging, copy, multipart, presigned GET, checksums,
        Object Lock configuration. Everything it writes goes under a fresh _vsp1o-mcp-compat/
        prefix and is permanently removed (all versions) at the end."""
        c = rt.cluster(cluster)
        bucket = bucket or (c.write_allowlist[0] if c.write_allowlist else "")
        writable(cluster, bucket)
        prefix = f"_vsp1o-mcp-compat/{uuid.uuid4().hex[:8]}/"
        if not confirm:
            return dry_run("S3 compatibility run", {"bucket": bucket, "prefix": prefix,
                                                    "writes": "a few small objects, removed afterwards"})
        s3 = rt.s3(cluster)
        results: List[dict] = []

        async def check(name: str, fn):
            t = time.monotonic()
            try:
                note = await fn()
                results.append({"check": name, "ok": True, "ms": round((time.monotonic() - t) * 1000),
                                **({"note": note} if note else {})})
            except (S3Error, ToolError, AssertionError, httpx.HTTPError) as exc:
                results.append({"check": name, "ok": False, "error": str(exc)[:200]})

        body = b"vsp1o-mcp compat " * 64
        k1 = prefix + "a.txt"
        state: Dict[str, Any] = {}

        async def put():
            r = await s3.call("put_object", Bucket=bucket, Key=k1, Body=body, ContentType="text/plain",
                              Metadata={"probe": "1"})
            state["v1"] = r.get("VersionId")
            assert r.get("ETag", "").strip('"') == hashlib.md5(body).hexdigest(), "ETag is not the MD5 of the body"  # noqa: S324
            return f"version {state['v1']}" if state["v1"] else "no VersionId returned"

        async def head():
            h = await s3.call("head_object", Bucket=bucket, Key=k1)
            assert h["ContentLength"] == len(body) and h.get("Metadata", {}).get("probe") == "1"

        async def ranged():
            r = await s3.call("get_object", Bucket=bucket, Key=k1, Range="bytes=5-9")
            data = await asyncio.to_thread(r["Body"].read)
            assert data == body[5:10], f"got {data!r}"

        async def conditional():
            h = await s3.call("head_object", Bucket=bucket, Key=k1)
            try:
                await s3.call("get_object", Bucket=bucket, Key=k1, IfNoneMatch=h["ETag"])
            except S3Error as exc:
                assert exc.status != 501, "not implemented (HTTP 501); VSP One Object 3.4.1 answers this way"
                assert exc.status == 304, f"HTTP {exc.status}"
                return "304 on If-None-Match"
            raise AssertionError("If-None-Match with the current ETag returned the object")

        async def list_v2():
            r = await s3.call("list_objects_v2", Bucket=bucket, Prefix=prefix)
            assert [o["Key"] for o in r.get("Contents", [])] == [k1]

        async def list_v1():
            r = await s3.call("list_objects", Bucket=bucket, Prefix=prefix)
            assert [o["Key"] for o in r.get("Contents", [])] == [k1]

        async def overwrite_versions():
            await s3.call("put_object", Bucket=bucket, Key=k1, Body=body + b"2")
            r = await s3.call("list_object_versions", Bucket=bucket, Prefix=k1)
            n = len(r.get("Versions") or [])
            assert n == 2, f"{n} versions after one overwrite"

        async def tagging():
            await s3.call("put_object_tagging", Bucket=bucket, Key=k1, Tagging={"TagSet": [{"Key": "t", "Value": "1"}]})
            r = await s3.call("get_object_tagging", Bucket=bucket, Key=k1)
            assert r["TagSet"] == [{"Key": "t", "Value": "1"}]

        async def copy():
            await s3.call("copy_object", Bucket=bucket, Key=prefix + "b.txt", CopySource={"Bucket": bucket, "Key": k1})
            h = await s3.call("head_object", Bucket=bucket, Key=prefix + "b.txt")
            assert h["ContentLength"] == len(body) + 1

        async def multipart():
            k = prefix + "mpu.bin"
            up = await s3.call("create_multipart_upload", Bucket=bucket, Key=k)
            part = b"x" * (5 * 1024 * 1024)
            p1 = await s3.call("upload_part", Bucket=bucket, Key=k, UploadId=up["UploadId"], PartNumber=1, Body=part)
            p2 = await s3.call("upload_part", Bucket=bucket, Key=k, UploadId=up["UploadId"], PartNumber=2, Body=b"end")
            r = await s3.call("complete_multipart_upload", Bucket=bucket, Key=k, UploadId=up["UploadId"],
                              MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": p1["ETag"]},
                                                         {"PartNumber": 2, "ETag": p2["ETag"]}]})
            etag = (r.get("ETag") or "").strip('"')
            return f"ETag {etag}" + (" (AWS-style -2 suffix)" if etag.endswith("-2") else "")

        async def checksum():
            r = await s3.call("put_object", Bucket=bucket, Key=prefix + "c.txt", Body=b"sum", ChecksumAlgorithm="SHA256")
            return "SHA256 checksum returned" if r.get("ChecksumSHA256") else "accepted, no checksum echoed"

        async def presigned():
            url = await asyncio.to_thread(s3.presign, bucket, k1, 300)
            async with httpx.AsyncClient(verify=tls_verify(c), timeout=30) as h:
                r = await h.get(url)
            assert r.status_code == 200 and r.content.startswith(body), f"HTTP {r.status_code}"

        async def delete_marker():
            r = await s3.call("delete_object", Bucket=bucket, Key=k1)
            assert r.get("DeleteMarker") is True, "no delete marker (bucket not versioned?)"
            try:
                await s3.call("head_object", Bucket=bucket, Key=k1)
            except S3Error as exc:
                assert exc.status in (404, 405), f"HTTP {exc.status}"
                return f"HEAD after delete: HTTP {exc.status}"
            raise AssertionError("object still visible after delete")

        async def object_lock_cfg():
            r = await optional(s3, "get_object_lock_configuration", Bucket=bucket)
            return "bucket has Object Lock" if r and "error" not in r else "no Object Lock on this bucket"

        async def go():
            for name, fn in [("PutObject + ETag=MD5", put), ("HeadObject + user metadata", head),
                             ("Ranged GET", ranged), ("Conditional GET (If-None-Match)", conditional),
                             ("ListObjectsV2", list_v2), ("ListObjects (v1)", list_v1),
                             ("Overwrite keeps versions", overwrite_versions), ("Object tagging", tagging),
                             ("CopyObject", copy), ("Multipart upload", multipart),
                             ("Flexible checksums", checksum), ("Presigned GET", presigned),
                             ("Delete marker", delete_marker), ("Object Lock config", object_lock_cfg)]:
                await check(name, fn)
            # clean up every version and marker under the prefix
            removed = 0
            r = await s3.call("list_object_versions", Bucket=bucket, Prefix=prefix)
            for v in (r.get("Versions") or []) + (r.get("DeleteMarkers") or []):
                await s3.call("delete_object", Bucket=bucket, Key=v["Key"], VersionId=v["VersionId"])
                removed += 1
            ups = await s3.call("list_multipart_uploads", Bucket=bucket, Prefix=prefix)
            for u in ups.get("Uploads") or []:
                await s3.call("abort_multipart_upload", Bucket=bucket, Key=u["Key"], UploadId=u["UploadId"])
            return {"bucket": bucket, "passed": sum(r["ok"] for r in results), "failed": sum(not r["ok"] for r in results),
                    "checks": results, "cleanup": f"{removed} versions/markers removed"}
        return await rt.run("s3_compat_report", go(), mutating=True, cluster=c.name, target=bucket)

    # --- S3 Tables / Iceberg REST catalog (experimental, read-only) ---------------------------------
    async def catalog(cluster: Optional[str], path: str, params: Optional[dict] = None) -> Any:
        for part in path.split("/")[2:]:
            if not _SEGMENT.match(part) or set(part) == {"."}:
                raise ToolError(f"invalid catalog path segment {part!r}")
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        from botocore.credentials import Credentials
        s3 = rt.s3(cluster)
        s3.latch.check()
        c = s3.cluster
        base = f"https://lakehouse.s3.{c.region}.{c.access_domain}/catalog"
        url = str(httpx.URL(base + path, params=params or {}))
        req = AWSRequest(method="GET", url=url)
        SigV4Auth(Credentials(c.s3_access_key, c.s3_secret_key), "s3tables", c.region).add_auth(req)
        async with httpx.AsyncClient(verify=tls_verify(c), timeout=30) as h:
            r = await h.get(url, headers=dict(req.headers))
        if r.status_code in (401, 403):
            raise ToolError(f"catalog refused the request (HTTP {r.status_code}): {r.text[:200]}")
        if r.status_code != 200:
            raise ToolError(f"catalog HTTP {r.status_code}: {r.text[:300]}")
        return r.json()

    @mcp.tool()
    async def tables_catalog_config(warehouse: Optional[str] = None, cluster: Optional[str] = None) -> dict:
        """EXPERIMENTAL: the Iceberg REST catalog's /v1/config (tells the prefix to use for the
        other tables_ tools). warehouse is the table bucket."""
        return await rt.run("tables_catalog_config",
                            catalog(cluster, "/v1/config", {"warehouse": warehouse} if warehouse else None))

    @mcp.tool()
    async def tables_namespaces(prefix: str, cluster: Optional[str] = None) -> dict:
        """EXPERIMENTAL: namespaces in a table bucket (prefix from tables_catalog_config)."""
        return await rt.run("tables_namespaces", catalog(cluster, f"/v1/{prefix}/namespaces"))

    @mcp.tool()
    async def tables_list(prefix: str, namespace: str, cluster: Optional[str] = None) -> dict:
        """EXPERIMENTAL: Iceberg tables in a namespace."""
        return await rt.run("tables_list", catalog(cluster, f"/v1/{prefix}/namespaces/{namespace}/tables"))

    @mcp.tool()
    async def tables_describe(prefix: str, namespace: str, table: str, cluster: Optional[str] = None) -> dict:
        """EXPERIMENTAL: an Iceberg table's current schema, partition spec, snapshot summary and
        location (metadata only; no data is read)."""
        async def go():
            r = await catalog(cluster, f"/v1/{prefix}/namespaces/{namespace}/tables/{table}")
            md = r.get("metadata") or {}
            schemas = {s.get("schema-id"): s for s in md.get("schemas") or []}
            snaps = md.get("snapshots") or []
            cur = next((s for s in snaps if s.get("snapshot-id") == md.get("current-snapshot-id")), None)
            return {"location": md.get("location"), "format_version": md.get("format-version"),
                    "schema": schemas.get(md.get("current-schema-id")),
                    "partition_specs": md.get("partition-specs"), "snapshots": len(snaps),
                    "current_snapshot": cur, "properties": md.get("properties")}
        return await rt.run("tables_describe", go())

    @mcp.tool()
    async def reset_auth_latch(confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Clear the S3 authentication latch after the access key was fixed."""
        s3 = rt.s3(cluster)
        if not confirm:
            return dry_run("reset the authentication latch", {"cluster": s3.cluster.name},
                           latched=s3.latch.latched, reason=s3.latch.reason)
        s3.reset_latch()
        return {"reset": True}

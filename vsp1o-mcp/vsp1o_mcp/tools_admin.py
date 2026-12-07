"""Tools for the admin profile: the region management API (MAPI, OpenAPI 1.1.0 as shipped with
3.4.1). Reads are plain; every change is a dry run until confirm=true, and one-way changes also need
acknowledge=<exact target>.

Deliberately left out:
- s3/user/generate_credentials: rotates the CALLER's own S3 keys (the service account's), useless
  and surprising from here.
- client_object/lookup: documented "Reserved for Hitachi support".
- kmip/migrate_server: returns 501 in 3.4.1.
- chargeback, region create/delete, fault-domain delete, token revocation: GMS API, not the region
  MAPI (not verified; see README).
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Literal, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .guard import dry_run, require_ack
from .output import Redactor, render
from .runtime import Runtime

Fmt = Literal["json", "markdown", "csv"]
SCState = Literal["ACTIVE", "PAUSED", "READ_ONLY", "INACCESSIBLE"]
JobType = Literal["BATCH_REPLICATE", "METRIC_RECONCILIATION", "TRIGGER_RECONCILIATION"]
KmipProtocol = Literal["V1_3", "V1_4", "V2_0", "V2_1", "V3_0"]
Severity = Literal["INFO", "WARNING", "ERROR", "CRITICAL"]
MAX_FILE = 1024 * 1024
SECRET_DIRS = ("/run/secrets/", "/etc/vsp1o-mcp/")


def _read_secret_file(path: str) -> bytes:
    """Private keys and licence files are read from a file the server can see (a mounted secret),
    never passed through the conversation."""
    real = os.path.realpath(path)
    if not real.startswith(SECRET_DIRS):
        raise ToolError(f"files must be under {' or '.join(SECRET_DIRS)} on the server")
    if os.path.getsize(real) > MAX_FILE:
        raise ToolError("file larger than 1 MiB")
    with open(real, "rb") as fh:
        return fh.read()


async def _pages(m, path: str, body: Dict[str, Any], key: str, limit: int) -> List[dict]:
    out: List[dict] = []
    token = None
    while len(out) < limit:
        req = dict(body, pageSize=min(100, limit - len(out)))
        if token:
            req["pageToken"] = token
        resp = await m.call("POST", path, req, read=True)
        out += resp.get(key) or []
        token = resp.get("pageToken") or resp.get("nextPageToken")
        if not token:
            break
    return out[:limit]


def _flat_component(sc: dict) -> dict:
    cfg = sc.get("storageComponentConfig") or {}
    return {"id": sc.get("id"), "label": cfg.get("label"), "type": sc.get("storageType"),
            "state": cfg.get("state"), "host": cfg.get("host"), "port": cfg.get("port"),
            "bucket": cfg.get("bucket"), "region": cfg.get("region"),
            "fault_domain": sc.get("storageFaultDomainId"), "storage_class": sc.get("storageClassId")}


def register_admin_tools(mcp: MCPServer, rt: Runtime) -> None:

    def view(cluster, data, fmt: Fmt = "json", redact: bool = False):
        if redact:
            data = Redactor.for_cluster(rt.cluster(cluster)).redact(data)
        if isinstance(data, list) and (fmt != "json" or not data):
            return render(data, fmt) if data else "(no rows)"
        return data

    async def read(tool: str, cluster: Optional[str], path: str, body: Any = None, method: str = "POST",
                   params: Optional[dict] = None):
        return await rt.run(tool, rt.mapi(cluster).call(method, path, body, params=params, read=True))

    async def change(tool: str, cluster: Optional[str], target: str, path: str, body: Any, *,
                     confirm: bool, action: str, one_way: bool = False, acknowledge: Optional[str] = None,
                     method: str = "POST", content: Optional[bytes] = None, preview: Any = None, **extra):
        c = rt.cluster(cluster)
        if not confirm:
            return dry_run(action, preview if preview is not None else {"method": method, "path": path, "body": body},
                           one_way=one_way, acknowledge_with=target if one_way else None, cluster=c.name, **extra)
        if one_way:
            require_ack(target, acknowledge)
        m = rt.mapi(cluster)
        result = await rt.run(tool, m.call(method, path, None if content is not None else body, content=content),
                              mutating=True, cluster=c.name, target=target)
        return {"done": action, "target": target, "result": result}

    # --- identity and overview --------------------------------------------------------------
    @mcp.tool()
    async def ping(cluster: Optional[str] = None) -> dict:
        """Log in (Keycloak, then the management API session) and read the region identity."""
        m = rt.mapi(cluster)
        ident = await rt.run("ping", m.call("POST", "/v2/region/identity", read=True))
        return {"ok": True, "cluster": m.cluster.name, "login": m.cluster.login_kind,
                "identity": m.identity, "region": ident}

    @mcp.tool()
    async def overview(cluster: Optional[str] = None, redact: bool = False) -> dict:
        """One call for "what is this system": region identity, Galaxy (product) info, serial
        number, licence summary, capacity, storage components with state, storage classes and
        the default, fault domains, S3 encryption mode and KMIP servers."""
        m = rt.mapi(cluster)

        async def go():
            async def safe(coro):
                try:
                    return await coro
                except Exception as exc:  # noqa: BLE001
                    return {"error": str(exc)[:200]}
            return {
                "region": await safe(m.call("POST", "/v2/region/identity", read=True)),
                "galaxy": await safe(m.call("GET", "/v1/galaxy/info", read=True)),
                "serial_number": await safe(m.call("POST", "/v1/serial_number/get", read=True)),
                "license": await safe(m.call("GET", "/v1/system/license/summary", read=True)),
                "capacity": await safe(m.call("POST", "/v1/storage_component/get_capacity", read=True)),
                "storage_components": [_flat_component(s) for s in
                                       await _pages(m, "/v1/storage_component/list", {}, "storageComponents", 500)],
                "storage_classes": await safe(_pages(m, "/v1/storage_class/list", {}, "storageClasses", 200)),
                "default_storage_class": await safe(m.call("POST", "/v1/storage_class/default/get", read=True)),
                "fault_domains": await safe(_pages(m, "/v1/storage_fault_domain/list", {}, "storageFaultDomains", 200)),
                "s3_encryption": await safe(m.call("POST", "/v1/s3_encryption/get", read=True)),
                "kmip_servers": await safe(m.call("POST", "/v1/kmip/list_servers", read=True)),
            }
        return view(cluster, await rt.run("overview", go()), redact=redact)

    @mcp.tool()
    async def whoami(cluster: Optional[str] = None) -> dict:
        """The management API's view of the account this server logs in as."""
        return await read("whoami", cluster, "/v1/user/info")

    # --- storage components -------------------------------------------------------------------
    @mcp.tool()
    async def list_storage_components(cluster: Optional[str] = None, format: Fmt = "json",
                                      redact: bool = False) -> Any:
        """Storage components (backend S3 targets) with id, label, type, state, host, bucket,
        fault domain and storage class."""
        m = rt.mapi(cluster)
        rows = await rt.run("list_storage_components",
                            _pages(m, "/v1/storage_component/list", {}, "storageComponents", 1000))
        return view(cluster, [_flat_component(s) for s in rows], format, redact)

    @mcp.tool()
    async def get_storage_component(id: int, cluster: Optional[str] = None) -> dict:
        """Full record of one storage component (secrets masked)."""
        m = rt.mapi(cluster)
        rows = await rt.run("get_storage_component",
                            _pages(m, "/v1/storage_component/list", {}, "storageComponents", 1000))
        for s in rows:
            if s.get("id") == id:
                from .guard import scrub
                return scrub(s)
        raise ToolError(f"no storage component with id {id}")

    @mcp.tool()
    async def storage_capacity(cluster: Optional[str] = None) -> dict:
        """Capacity totals and per-component capacity as the management API reports them."""
        return await read("storage_capacity", cluster, "/v1/storage_component/get_capacity")

    @mcp.tool()
    async def test_storage_component(id: int, cluster: Optional[str] = None) -> dict:
        """Ask the system to verify a storage component's connection and credentials (read-only)."""
        m = rt.mapi(cluster)
        status, body = await rt.run("test_storage_component",
                                    m.call_status("POST", "/v1/storage_component/test", {"id": id}))
        return {"http": status, "result": body}

    @mcp.tool()
    async def create_storage_component(storage_type: str, config: Dict[str, Any], confirm: bool = False,
                                       cluster: Optional[str] = None) -> dict:
        """Add a storage component. storage_type is e.g. HCPS_S3, AMAZON_S3, GENERIC_S3, HCP_S3;
        config is storageComponentConfig (label, host, port, https, bucket, region, accessKey,
        secretKey, usePathStyleAlways, activateNow...). Secrets never appear in the dry run."""
        body = {"storageType": storage_type, "storageComponentConfig": config, "storageCustomMetadata": {}}
        return await change("create_storage_component", cluster, str(config.get("label")),
                            "/v1/storage_component/create", body, confirm=confirm,
                            action="create storage component")

    @mcp.tool()
    async def update_storage_component(id: int, changes: Dict[str, Any], confirm: bool = False,
                                       cluster: Optional[str] = None) -> dict:
        """Change fields of a storage component's config (e.g. new accessKey/secretKey after a
        backend key rotation, host, port). Uses the merge (PATCH) form, so fields not given stay as
        they are."""
        m = rt.mapi(cluster)
        rows = await rt.run("update_storage_component",
                            _pages(m, "/v1/storage_component/list", {}, "storageComponents", 1000))
        cur = next((s for s in rows if s.get("id") == id), None)
        if not cur:
            raise ToolError(f"no storage component with id {id}")
        body = {"id": id, "storageType": cur.get("storageType"), "storageComponentConfig": changes,
                "storageFaultDomainId": cur.get("storageFaultDomainId"),
                "storageClassId": cur.get("storageClassId"),
                "storageCustomMetadata": cur.get("storageCustomMetadata") or {}}
        return await change("update_storage_component", cluster, str(id), "/v1/storage_component/update",
                            body, confirm=confirm, method="PATCH", action="update storage component (merge)")

    @mcp.tool()
    async def activate_storage_component(id: int, confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Activate a storage component (verify and start using it). Already ACTIVE is reported, not
        treated as an error."""
        if not confirm:
            return dry_run("activate storage component", {"id": id})
        m = rt.mapi(cluster)
        status, body = await rt.run("activate_storage_component",
                                    m.call_status("POST", "/v1/storage_component/activate", {"id": id}),
                                    mutating=True, cluster=m.cluster.name, target=str(id))
        if body.get("code") == "StorageComponentInvalidState" and body.get("details") == "ACTIVE":
            return {"id": id, "state": "ACTIVE", "note": "already active"}
        if body.get("code") == "StorageComponentAlreadyOwned":
            raise ToolError("the bucket belongs to another VSP One Object installation (it holds an _hcpcs "
                            "marker); use a new, empty bucket")
        return {"http": status, "result": body}

    @mcp.tool()
    async def set_storage_component_state(id: int, state: SCState, confirm: bool = False,
                                          cluster: Optional[str] = None) -> dict:
        """Set a storage component's state: ACTIVE, PAUSED (no new writes), READ_ONLY or
        INACCESSIBLE (maintenance)."""
        return await change("set_storage_component_state", cluster, str(id), "/v1/storage_component/update_state",
                            {"id": id, "storageComponentState": state}, confirm=confirm,
                            action=f"set storage component state to {state}")

    @mcp.tool()
    async def expand_storage_component(id: int, confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Tell the system a storage component's backend capacity grew."""
        return await change("expand_storage_component", cluster, str(id), "/v1/storage_component/expand",
                            {"id": id}, confirm=confirm, action="expand storage component")

    @mcp.tool()
    async def decommission_storage_component(id: int, confirm: bool = False, acknowledge: Optional[str] = None,
                                             cluster: Optional[str] = None) -> dict:
        """ONE-WAY: decommission a storage component (data is moved off; the component cannot be
        brought back). acknowledge must be the component's label."""
        m = rt.mapi(cluster)
        rows = await rt.run("decommission_storage_component",
                            _pages(m, "/v1/storage_component/list", {}, "storageComponents", 1000))
        cur = next((s for s in rows if s.get("id") == id), None)
        if not cur:
            raise ToolError(f"no storage component with id {id}")
        label = (cur.get("storageComponentConfig") or {}).get("label") or str(id)
        return await change("decommission_storage_component", cluster, label, "/v1/storage_component/decommission",
                            {"id": id}, confirm=confirm, one_way=True, acknowledge=acknowledge,
                            action="decommission storage component", component=_flat_component(cur))

    # --- storage classes and fault domains ------------------------------------------------------
    @mcp.tool()
    async def list_storage_classes(cluster: Optional[str] = None, format: Fmt = "json") -> Any:
        """Storage classes (data + parity counts) and which one is the default."""
        m = rt.mapi(cluster)

        async def go():
            rows = await _pages(m, "/v1/storage_class/list", {}, "storageClasses", 500)
            default = await m.call("POST", "/v1/storage_class/default/get", read=True)
            did = default.get("id") if isinstance(default, dict) else None
            return [dict(r, default=(r.get("id") == did)) for r in rows]
        return view(cluster, await rt.run("list_storage_classes", go()), format)

    @mcp.tool()
    async def create_storage_class(name: str, data_count: int, parity_count: int, confirm: bool = False,
                                   cluster: Optional[str] = None) -> dict:
        """Create a storage class (erasure coding data+parity, e.g. 4+2)."""
        return await change("create_storage_class", cluster, name, "/v1/storage_class/create",
                            {"name": name, "dataCount": data_count, "parityCount": parity_count},
                            confirm=confirm, action="create storage class")

    @mcp.tool()
    async def rename_storage_class(id: int, name: str, confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Rename a storage class."""
        return await change("rename_storage_class", cluster, str(id), "/v1/storage_class/update",
                            {"id": id, "name": name}, confirm=confirm, action="rename storage class")

    @mcp.tool()
    async def set_default_storage_class(id: int, confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Make a storage class the default for new data."""
        return await change("set_default_storage_class", cluster, str(id), "/v1/storage_class/default/update",
                            {"id": id}, confirm=confirm, action="set the default storage class")

    @mcp.tool()
    async def list_fault_domains(cluster: Optional[str] = None, format: Fmt = "json") -> Any:
        """Storage fault domains."""
        m = rt.mapi(cluster)
        return view(cluster, await rt.run("list_fault_domains",
                                          _pages(m, "/v1/storage_fault_domain/list", {}, "storageFaultDomains", 500)),
                    format)

    @mcp.tool()
    async def create_fault_domain(name: str, tags: Optional[str] = None, confirm: bool = False,
                                  cluster: Optional[str] = None) -> dict:
        """Create a storage fault domain."""
        body = {"name": name, **({"tags": tags} if tags else {})}
        return await change("create_fault_domain", cluster, name, "/v1/storage_fault_domain/create", body,
                            confirm=confirm, action="create fault domain")

    @mcp.tool()
    async def update_fault_domain(id: str, name: Optional[str] = None, tags: Optional[str] = None,
                                  confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Rename or retag a storage fault domain."""
        body = {"id": id, **({"name": name} if name else {}), **({"tags": tags} if tags is not None else {})}
        return await change("update_fault_domain", cluster, id, "/v1/storage_fault_domain/update", body,
                            confirm=confirm, action="update fault domain")

    # --- certificates -------------------------------------------------------------------------
    @mcp.tool()
    async def list_certificates(cluster: Optional[str] = None, format: Fmt = "json") -> Any:
        """Trusted certificates (CAs the system trusts for backends, KMIP, identity providers)."""
        r = await read("list_certificates", cluster, "/v1/certificates/list")
        rows = r.get("certificates", r) if isinstance(r, dict) else r
        rows = [{k: v for k, v in c.items() if k != "pemEncoded"} for c in rows or []]   # get_certificate has it
        return view(cluster, rows, format)

    @mcp.tool()
    async def get_certificate(subject_dn: str, cluster: Optional[str] = None) -> dict:
        """One trusted certificate by subject DN."""
        return await read("get_certificate", cluster, "/v1/certificates/get", {"subjectDn": subject_dn})

    @mcp.tool()
    async def add_trusted_certificate(pem: str, confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Add a CA certificate (PEM) to the trust store, e.g. a backend's or the lab CA."""
        if "BEGIN CERTIFICATE" not in pem or "PRIVATE KEY" in pem:
            raise ToolError("pem must be a certificate (and must not contain a private key)")
        return await change("add_trusted_certificate", cluster, "certificate", "/v1/certificates/add", None,
                            confirm=confirm, content=pem.encode(), action="add trusted certificate",
                            preview={"path": "/v1/certificates/add", "pem_chars": len(pem)})

    @mcp.tool()
    async def delete_trusted_certificate(subject_dn: str, confirm: bool = False, acknowledge: Optional[str] = None,
                                         cluster: Optional[str] = None) -> dict:
        """ONE-WAY: remove a trusted certificate. Anything relying on it (a backend, KMIP) stops
        connecting. acknowledge must be the subject DN."""
        return await change("delete_trusted_certificate", cluster, subject_dn, "/v1/certificates/delete",
                            {"subjectDn": subject_dn}, confirm=confirm, one_way=True, acknowledge=acknowledge,
                            action="delete trusted certificate")

    @mcp.tool()
    async def region_certificate(include_pem: bool = False, cluster: Optional[str] = None) -> dict:
        """The region (internal/front-end) certificate in use (subject, issuer, validity, SANs,
        fingerprint), and any pending CSR. include_pem=true adds the PEM."""
        m = rt.mapi(cluster)

        async def go():
            cur = await m.call("POST", "/v1/internal_certificates/get", read=True)
            if not include_pem and isinstance(cur, dict):
                cur = {k: v for k, v in cur.items() if k != "pemEncoded"}
            status, pending = await m.call_status("POST", "/v1/internal_certificates/pending_csr", read=True)
            return {"current": cur, "pending_csr": pending if status == 200 else None}
        return await rt.run("region_certificate", go())

    @mcp.tool()
    async def generate_region_csr(organization: str, country: str, location: Optional[str] = None,
                                  state: Optional[str] = None, confirm: bool = False,
                                  cluster: Optional[str] = None) -> dict:
        """Generate a CSR for the region certificate (the key stays on the system). Sign the CSR
        with your CA, then call replace_region_certificate with the signed certificate."""
        body = {"organization": organization, "country": country,
                **({"location": location} if location else {}), **({"state": state} if state else {})}
        return await change("generate_region_csr", cluster, "region CSR", "/v1/internal_certificates/generate_csr",
                            body, confirm=confirm, action="generate a region certificate CSR",
                            note="replaces any CSR still pending")

    @mcp.tool()
    async def replace_region_certificate(certificate_pem: str, private_key_file: Optional[str] = None,
                                         confirm: bool = False, acknowledge: Optional[str] = None,
                                         cluster: Optional[str] = None) -> dict:
        """ONE-WAY: install a new region certificate (chain PEM). Without private_key_file it
        completes the pending CSR; with it, the key is read from that file on the server
        (/run/secrets/...), never from the conversation. acknowledge must be "region certificate"."""
        if "BEGIN CERTIFICATE" not in certificate_pem or "PRIVATE KEY" in certificate_pem:
            raise ToolError("certificate_pem must hold certificates only; give the key as private_key_file")
        body: Dict[str, Any] = {"certificate": certificate_pem}
        if private_key_file:
            body["privateKey"] = _read_secret_file(private_key_file).decode()
        return await change("replace_region_certificate", cluster, "region certificate",
                            "/v1/internal_certificates/replace", body, confirm=confirm, one_way=True,
                            acknowledge=acknowledge, action="replace the region certificate",
                            note="front-end services restart onto the new certificate")

    # --- events -------------------------------------------------------------------------------
    @mcp.tool()
    async def events(scope: Literal["region", "gms"] = "region", severity: Optional[Severity] = None,
                     category: Optional[str] = None, user: Optional[str] = None,
                     since: Optional[str] = None, until: Optional[str] = None, limit: int = 200,
                     cluster: Optional[str] = None, format: Fmt = "json", redact: bool = False) -> Any:
        """System events (region or GMS), newest first, filtered by severity, category, user and a
        time window (since/until: ISO 8601 or epoch milliseconds). Pages through up to limit."""
        m = rt.mapi(cluster)
        path = "/v2/system/events" if scope == "region" else "/v2/system/gms_events"

        def ms(v):
            if v is None or str(v).isdigit():
                return v
            from datetime import datetime
            return str(int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000))

        async def go():
            out, token = [], None
            while len(out) < limit:
                params = {k: v for k, v in {"severity": severity, "category": category, "user": user,
                                            "startTimestamp": ms(since), "endTimestamp": ms(until),
                                            "pageSize": min(500, limit - len(out)), "pageToken": token}.items()
                          if v is not None}
                r = await m.call("GET", path, params=params, read=True)
                out += r.get("events") or []
                token = r.get("pageToken") or r.get("nextPageToken")
                if not token:
                    break
            return out[:limit]
        return view(cluster, await rt.run("events", go()), format, redact)

    # --- users, buckets, jobs, MRBA -------------------------------------------------------------
    @mcp.tool()
    async def lookup_user(user_id: str, cluster: Optional[str] = None) -> dict:
        """An S3 user's record by user id (the id the Keycloak user maps to)."""
        return await read("lookup_user", cluster, "/v1/user/lookup", {"id": user_id})

    @mcp.tool()
    async def user_buckets(user_id: int, limit: int = 1000, cluster: Optional[str] = None,
                           format: Fmt = "json", redact: bool = False) -> Any:
        """Buckets owned by a user."""
        m = rt.mapi(cluster)

        async def go():
            out, token = [], None
            while len(out) < limit:
                body = {"id": user_id, "count": min(1000, limit - len(out)), **({"pageToken": token} if token else {})}
                r = await m.call("POST", "/v1/user/list_buckets", body, read=True)
                out += r.get("buckets") or []
                token = r.get("pageToken") or r.get("nextPageToken")
                if not token:
                    break
            return out[:limit]
        return view(cluster, await rt.run("user_buckets", go()), format, redact)

    @mcp.tool()
    async def revoke_user_credentials(user_id: int, confirm: bool = False, acknowledge: Optional[str] = None,
                                      cluster: Optional[str] = None) -> dict:
        """ONE-WAY: revoke all S3 access keys of a user (applications using them stop working until
        new keys are generated). acknowledge must be the user id."""
        return await change("revoke_user_credentials", cluster, str(user_id), "/v1/user/revoke_credentials",
                            {"id": user_id}, confirm=confirm, one_way=True, acknowledge=acknowledge,
                            action="revoke the user's S3 credentials")

    @mcp.tool()
    async def list_jobs(bucket: Optional[str] = None, user_id: Optional[str] = None, limit: int = 200,
                        cluster: Optional[str] = None, format: Fmt = "json") -> Any:
        """Jobs (batch replicate, metric or trigger reconciliation), optionally by bucket or user."""
        m = rt.mapi(cluster)
        body = {k: v for k, v in {"bucketName": bucket, "userId": user_id}.items() if v}
        return view(cluster, await rt.run("list_jobs", _pages(m, "/v1/jobs/list", body, "jobs", limit)), format)

    @mcp.tool()
    async def job_status(job_id: str, cluster: Optional[str] = None) -> dict:
        """Status and progress of one job."""
        return await read("job_status", cluster, "/v1/jobs/status", {"jobId": job_id})

    @mcp.tool()
    async def create_job(job_type: JobType, bucket: str, params: Optional[Dict[str, Any]] = None,
                         confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Start a job on a bucket: BATCH_REPLICATE (copy existing objects to the replication
        target), METRIC_RECONCILIATION (recount usage), TRIGGER_RECONCILIATION (re-fire
        notifications)."""
        body = {"jobType": job_type, "bucketName": bucket, "jobParams": params or {}}
        return await change("create_job", cluster, bucket, "/v1/jobs/create", body, confirm=confirm,
                            action=f"start a {job_type} job")

    @mcp.tool()
    async def cancel_job(job_id: str, confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Cancel a running job."""
        return await change("cancel_job", cluster, job_id, "/v1/jobs/cancel", {"jobId": job_id},
                            confirm=confirm, action="cancel job")

    @mcp.tool()
    async def list_mrba(owner_id: Optional[int] = None, limit: int = 200, cluster: Optional[str] = None,
                        format: Fmt = "json") -> Any:
        """Multi-region bucket aliases (feature preview in 3.4), all or by owner."""
        m = rt.mapi(cluster)
        body: Dict[str, Any] = {"listingType": "BY_OWNER", "ownerId": owner_id} if owner_id else {"listingType": "ALL"}
        r = await rt.run("list_mrba", _pages(m, "/v1/mrba/list", body, "mrbas", limit))
        return view(cluster, r, format)

    @mcp.tool()
    async def get_mrba(name: Optional[str] = None, id: Optional[int] = None, cluster: Optional[str] = None) -> dict:
        """One multi-region bucket alias by name or id."""
        if not (name or id):
            raise ToolError("give name or id")
        body = {"selectorType": "BY_NAME", "name": name} if name else {"selectorType": "BY_ID", "id": id}
        return await read("get_mrba", cluster, "/v1/mrba/get", body)

    @mcp.tool()
    async def create_mrba(name: str, buckets: List[str], optimized_for_consistency: bool = False,
                          confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Create a multi-region bucket alias over existing ACTIVE buckets (feature preview)."""
        body = {"name": name, "optimizedForConsistency": optimized_for_consistency,
                "buckets": [{"bucketName": b, "state": "ACTIVE"} for b in buckets]}
        return await change("create_mrba", cluster, name, "/v1/mrba/create", body, confirm=confirm,
                            action="create multi-region bucket alias")

    @mcp.tool()
    async def delete_mrba(name: str, confirm: bool = False, acknowledge: Optional[str] = None,
                          cluster: Optional[str] = None) -> dict:
        """ONE-WAY: delete a multi-region bucket alias (the buckets stay). acknowledge = the name."""
        m = rt.mapi(cluster)
        cur = await rt.run("delete_mrba", m.call("POST", "/v1/mrba/get", {"selectorType": "BY_NAME", "name": name},
                                                 read=True))
        mid = cur.get("id") or (cur.get("mrba") or {}).get("id")
        return await change("delete_mrba", cluster, name, "/v1/mrba/delete",
                            {"selectorType": "BY_NAME", "id": mid or 0, "name": name}, confirm=confirm,
                            one_way=True, acknowledge=acknowledge, action="delete multi-region bucket alias")

    # --- encryption, KMIP, licence, serial number (one-way) --------------------------------------
    @mcp.tool()
    async def encryption_status(cluster: Optional[str] = None) -> dict:
        """S3 encryption mode (DISABLED, INTERNAL, EXTERNAL) and the KMIP servers."""
        m = rt.mapi(cluster)

        async def go():
            return {"mode": await m.call("POST", "/v1/s3_encryption/get", read=True),
                    "kmip_servers": await m.call("POST", "/v1/kmip/list_servers", read=True)}
        return await rt.run("encryption_status", go())

    @mcp.tool()
    async def set_s3_encryption(mode: Literal["DISABLED", "INTERNAL", "EXTERNAL"], confirm: bool = False,
                                acknowledge: Optional[str] = None, cluster: Optional[str] = None) -> dict:
        """ONE-WAY: set the S3 encryption mode (EXTERNAL needs a KMIP server first). Read the Admin
        Guide on mode changes before doing this outside a lab. acknowledge = the mode."""
        return await change("set_s3_encryption", cluster, mode, "/v1/s3_encryption/set", {"encryptionMode": mode},
                            confirm=confirm, one_way=True, acknowledge=acknowledge,
                            action=f"set S3 encryption to {mode}")

    @mcp.tool()
    async def add_kmip_server(name: str, host: str, port: int = 5696, protocol: KmipProtocol = "V1_4",
                              tls12: bool = True, https_ciphers: str = "", confirm: bool = False,
                              acknowledge: Optional[str] = None, cluster: Optional[str] = None) -> dict:
        """ONE-WAY (key management): add a KMIP server. Trust its CA first with
        add_trusted_certificate. acknowledge = the server name."""
        body = {"name": name, "host": host, "port": port, "kmipProtocol": protocol, "isTLS12Enabled": tls12,
                "httpsCiphers": https_ciphers}
        return await change("add_kmip_server", cluster, name, "/v1/kmip/add_server", body, confirm=confirm,
                            one_way=True, acknowledge=acknowledge, action="add KMIP server")

    @mcp.tool()
    async def update_kmip_server(name: str, host: str, port: int, protocol: KmipProtocol, tls12: bool,
                                 https_ciphers: str = "", confirm: bool = False, acknowledge: Optional[str] = None,
                                 cluster: Optional[str] = None) -> dict:
        """ONE-WAY (key management): change a KMIP server's connection. acknowledge = the name."""
        m = rt.mapi(cluster)
        cur = await rt.run("update_kmip_server", m.call("POST", "/v1/kmip/get_server", {"name": name}, read=True))
        body = {"name": name, "host": host, "port": port, "kmipProtocol": protocol, "isTLS12Enabled": tls12,
                "httpsCiphers": https_ciphers, "uuid": cur.get("uuid")}
        return await change("update_kmip_server", cluster, name, "/v1/kmip/update_server", body, confirm=confirm,
                            one_way=True, acknowledge=acknowledge, action="update KMIP server", current=cur)

    @mcp.tool()
    async def promote_kmip_server(name: str, confirm: bool = False, acknowledge: Optional[str] = None,
                                  cluster: Optional[str] = None) -> dict:
        """ONE-WAY (key management): make a KMIP server the primary. acknowledge = the name."""
        return await change("promote_kmip_server", cluster, name, "/v1/kmip/promote_server", {"name": name},
                            confirm=confirm, one_way=True, acknowledge=acknowledge, action="promote KMIP server")

    @mcp.tool()
    async def delete_kmip_server(name: str, confirm: bool = False, acknowledge: Optional[str] = None,
                                 cluster: Optional[str] = None) -> dict:
        """ONE-WAY (key management): remove a KMIP server. acknowledge = the name."""
        return await change("delete_kmip_server", cluster, name, "/v1/kmip/delete_server", {"name": name},
                            confirm=confirm, one_way=True, acknowledge=acknowledge, action="delete KMIP server")

    @mcp.tool()
    async def licenses(cluster: Optional[str] = None) -> dict:
        """Installed licences and the licence summary (capacity licensed vs used)."""
        m = rt.mapi(cluster)

        async def go():
            return {"licenses": await m.call("POST", "/v1/license/list", read=True),
                    "summary": await m.call("GET", "/v1/system/license/summary", read=True)}
        return await rt.run("licenses", go())

    @mcp.tool()
    async def add_license(license_file: str, confirm: bool = False, acknowledge: Optional[str] = None,
                          cluster: Optional[str] = None) -> dict:
        """ONE-WAY: install a licence file, read from the server's secrets directory
        (/run/secrets/...). acknowledge = the file name."""
        data = _read_secret_file(license_file)
        name = os.path.basename(license_file)
        return await change("add_license", cluster, name, "/v1/license/add", None, confirm=confirm, content=data,
                            one_way=True, acknowledge=acknowledge, action="install licence",
                            preview={"path": "/v1/license/add", "file": name, "bytes": len(data)})

    @mcp.tool()
    async def set_serial_number(value: str, confirm: bool = False, acknowledge: Optional[str] = None,
                                cluster: Optional[str] = None) -> dict:
        """ONE-WAY: set the system serial number (used by support and licensing). acknowledge = the
        value."""
        return await change("set_serial_number", cluster, value, "/v1/serial_number/set", {"value": value},
                            confirm=confirm, one_way=True, acknowledge=acknowledge, action="set serial number")

    @mcp.tool()
    async def reset_auth_latch(confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Clear the authentication latch after the client secret (or password) was fixed."""
        m = rt.mapi(cluster)
        if not confirm:
            return dry_run("reset the authentication latch", {"cluster": m.cluster.name},
                           latched=m.latch.latched, reason=m.latch.reason)
        m.reset_latch()
        return {"reset": True}

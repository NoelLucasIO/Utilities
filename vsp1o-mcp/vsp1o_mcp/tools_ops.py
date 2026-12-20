"""Tools for the ops profile: node-level diagnostics over SSH (root with the platform key) and a
short list of named, confirm-gated fixes. Every command is an argument list built here; no tool
takes a command string."""
from __future__ import annotations

import asyncio
import json
import re
import shlex
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import health
from .guard import dry_run
from .mapi import MapiError
from .output import Redactor, render
from .runtime import Runtime
from .ssh import NodeRunner

Fmt = Literal["json", "markdown", "csv"]

# Namespaces the ops profile may read logs from, describe, or restart deployments in.
NAMESPACES = re.compile(r"^(vspo-[a-z0-9-]+|istio-system|trust-man|rabbitmq|kube-system|"
                        r"cattle-monitoring-system|cattle-system|keycloak)$")
KINDS = ("pod", "deployment", "daemonset", "statefulset", "job", "cronjob", "service", "configmap")
_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
RKE2_TLS = "/var/lib/rancher/rke2/server/tls"
_SECRETS = re.compile(r"(?i)((?:password|passwd|secret|token|access_?key|secret_?key)\s*[=:]\s*)(\S+)")
SDT_STATUS = ("/opt/sdt/sdt_layer/platform_deployment_service/status.ini",
              "/opt/sdtLogs/control_planes_node_data/cluster/status.ini")
SDT_VERSIONS = ("/opt/sdt/sdt_version", "/opt/sdt/product/vsp-versions")


def _ns(ns: str) -> str:
    if not NAMESPACES.match(ns or ""):
        raise ToolError(f"namespace {ns!r} is not one the ops profile may touch")
    return ns


def _name(n: str) -> str:
    if not _NAME.match(n or ""):
        raise ToolError(f"invalid name {n!r}")
    return n


def _json(res, what: str) -> dict:
    if res.rc != 0:
        raise ToolError(f"{what} failed on {res.node} (rc {res.rc}): {res.stderr.strip()[:400]}")
    try:
        return json.loads(res.stdout)
    except ValueError:
        raise ToolError(f"{what}: unexpected output from {res.node}") from None


# Range queries: bounded so one call can't flood the caller.
RANGE_MAX_SPAN_S = 31 * 86400
RANGE_MAX_POINTS_PER_SERIES = 1000
RANGE_DEFAULT_POINTS = 250
RANGE_MAX_SERIES = 100
RANGE_MAX_TOTAL_POINTS = 20000


def _instant(value: str, name: str) -> int:
    """ISO 8601 (with a zone, or UTC when it has none) or epoch seconds -> epoch seconds."""
    v = (value or "").strip()
    if re.fullmatch(r"\d{9,11}(\.\d+)?", v):
        return int(float(v))
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise ToolError(f"{name} {value!r}: want ISO 8601 (2026-12-19T20:00:00Z) or epoch seconds") from None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return int(t.timestamp())


def _iso_utc(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cap_matrix(result: list) -> tuple:
    """At most RANGE_MAX_SERIES series and RANGE_MAX_TOTAL_POINTS points, whole series only."""
    out, total = [], 0
    for series in result[:RANGE_MAX_SERIES]:
        n = len(series.get("values") or [])
        if total + n > RANGE_MAX_TOTAL_POINTS:
            break
        out.append(series)
        total += n
    return out, len(out) < len(result)


def _out(rt: Runtime, cluster: Optional[str], data: Any, fmt: Fmt, redact: bool) -> Any:
    if redact:
        data = Redactor.for_cluster(rt.cluster(cluster)).redact(data)
    if isinstance(data, list) and (fmt != "json" or not data):
        return render(data, fmt) if data else "(no rows)"
    return data


# --- collectors (shared by tools and health_report) -----------------------------------------
async def get_nodes(r: NodeRunner) -> List[dict]:
    return health.nodes_summary(_json(await r.kubectl(["get", "nodes", "-o", "json"]), "kubectl get nodes"))


async def get_pods(r: NodeRunner, namespace: Optional[str] = None) -> List[dict]:
    args = ["get", "pods", "-o", "json"] + (["-n", namespace] if namespace else ["-A"])
    return health.pod_rows(_json(await r.kubectl(args, timeout=180), "kubectl get pods"))


async def get_clocks(r: NodeRunner) -> Dict[str, dict]:
    async def one(node):
        res = await r.run(["chronyc", "tracking"], node=node, timeout=30)
        return node, health.parse_chrony(res.stdout)
    return dict(await asyncio.gather(*(one(n) for n in r.cluster.nodes)))


async def yb_namespaces(r: NodeRunner, rows: Optional[List[dict]] = None) -> List[str]:
    rows = rows if rows is not None else await get_pods(r)
    return sorted({p["namespace"] for p in rows if p["pod"] == "yb-master-0"})


async def get_yb(r: NodeRunner, ns: str) -> dict:
    async def api(path):
        res = await r.kubectl(["-n", ns, "exec", "yb-master-0", "-c", "yb-master", "--", "curl", "-s",
                               "-m", "10", f"http://127.0.0.1:7000{path}"], timeout=60)
        return _json(res, f"YugabyteDB {path} in {ns}")
    return health.yb_summary(await api("/api/v1/masters"), await api("/api/v1/tablet-servers"))


async def get_queues(r: NodeRunner, ns: str) -> List[dict]:
    exec_ = ["-n", ns, "exec", "rabbitmq-server-0", "-c", "rabbitmq", "--"]
    res = await r.kubectl(exec_ + ["rabbitmqctl", "list_queues", "-q", "name", "messages", "consumers", "type"],
                          timeout=90)
    if res.rc != 0:
        raise ToolError(f"rabbitmqctl list_queues in {ns} failed (rc {res.rc}): {res.stderr.strip()[:300]}")
    rows = health.parse_queues(res.stdout)
    streams = [q for q in rows if q["type"] == "stream"]
    if streams:
        # A stream's length is retained history; its backlog is the slowest reader's offset lag.
        # If the lag can't be read, lag stays None and queue_findings reports it as unknown.
        lag: Optional[Dict[str, int]] = None
        res = await r.kubectl(exec_ + ["rabbitmq-streams", "list_stream_consumers", "-q", "--formatter", "json",
                                       "stream", "offset_lag"], timeout=90)
        if res.rc == 0:
            try:
                lag = health.parse_stream_lag(json.loads(res.stdout))
            except ValueError:
                pass
        for q in streams:
            q["lag"] = None if lag is None else lag.get(q["queue"])
    return rows


async def get_rke2_certs(r: NodeRunner) -> Dict[str, dict]:
    script = (f"for f in {RKE2_TLS}/*.crt {RKE2_TLS}/etcd/*.crt; do case $f in *-ca.crt) continue;; esac; "
              "printf '%s ' \"$(basename $f)\"; openssl x509 -noout -enddate -in \"$f\"; done")

    async def one(node):
        res = await r.run(["sh", "-c", script], node=node, timeout=60)
        certs = []
        for line in res.stdout.splitlines():
            name, _, rest = line.partition(" ")
            certs.append((name, health.days_left(health.parse_enddate(rest))))
        known = [c for c in certs if c[1] is not None]
        earliest = min(known, key=lambda c: c[1]) if known else (None, None)
        return node, {"earliest": earliest[0], "days_left": earliest[1], "certificates": len(certs)}
    return dict(await asyncio.gather(*(one(n) for n in r.cluster.nodes)))


async def get_region_cert(r: NodeRunner) -> dict:
    c = r.cluster
    name = f"admin.{c.region}.{c.access_domain}"
    script = (f"openssl s_client -connect 127.0.0.1:443 -servername {shlex.quote(name)} </dev/null 2>/dev/null"
              " | openssl x509 -noout -subject -issuer -enddate")
    res = await r.run(["sh", "-c", script], timeout=30)
    end = health.parse_enddate(res.stdout)
    return {"name": name, "days_left": health.days_left(end),
            "subject": (re.search(r"subject=(.*)", res.stdout) or [None, None])[1],
            "issuer": (re.search(r"issuer=(.*)", res.stdout) or [None, None])[1],
            "not_after": end.isoformat() if end else None}


async def get_coredns_forwards(r: NodeRunner) -> Optional[bool]:
    res = await r.kubectl(["-n", "kube-system", "get", "configmap", "-o", "json"], timeout=60)
    if res.rc != 0:
        return None
    for item in json.loads(res.stdout).get("items", []):
        corefile = (item.get("data") or {}).get("Corefile")
        if corefile is not None:
            return bool(re.search(r"^\s*forward\s", corefile, re.M))
    return None


async def nodes_uptime_minutes(r: NodeRunner) -> Optional[float]:
    res = await r.run(["cat", "/proc/uptime"], timeout=15)
    try:
        return float(res.stdout.split()[0]) / 60
    except (IndexError, ValueError):
        return None


def register_ops_tools(mcp: MCPServer, rt: Runtime) -> None:

    @mcp.tool()
    async def ping(cluster: Optional[str] = None) -> dict:
        """One SSH command on node 1 (kubectl version) to check the key and the node."""
        r = rt.ssh(cluster)

        async def go():
            res = await r.kubectl(["version", "-o", "json"], timeout=30)
            v = _json(res, "kubectl version")
            return {"ok": True, "cluster": r.cluster.name, "node": res.node,
                    "kubernetes": v.get("serverVersion", {}).get("gitVersion")}
        return await rt.run("ping", go())

    @mcp.tool()
    async def health_report(cluster: Optional[str] = None, include_management_api: bool = True,
                            redact: bool = False) -> dict:
        """The one-call answer to "is it healthy, and if not, why": nodes, unhealthy pods (with known
        causes), failed job pods, YugabyteDB masters and tablet servers, RabbitMQ queues, node clocks,
        cluster DNS forwarding, region and RKE2 certificate expiry, and (when this server has a
        management API login) storage component states. Returns a verdict (HEALTHY, DEGRADED,
        CRITICAL), the findings ranked, and the suggested next step."""
        r = rt.ssh(cluster)

        async def go():
            findings: List[dict] = []
            errors: List[str] = []

            async def safe(label, coro):
                try:
                    return await coro
                except Exception as exc:  # noqa: BLE001 - one probe failing must not hide the rest
                    errors.append(f"{label}: {str(exc)[:200]}")
                    return None
            nodes, rows, clocks, uptime, forwards, rke2, region = await asyncio.gather(
                safe("nodes", get_nodes(r)), safe("pods", get_pods(r)), safe("clocks", get_clocks(r)),
                safe("uptime", nodes_uptime_minutes(r)), safe("dns", get_coredns_forwards(r)),
                safe("rke2 certificates", get_rke2_certs(r)), safe("region certificate", get_region_cert(r)))
            if nodes:
                findings += health.node_findings(nodes)
            if rows is not None:
                findings += health.pod_findings(rows, nodes_booted_minutes=uptime)
            if clocks:
                findings += health.clock_findings(clocks)
            if forwards is False:
                findings.append(health.finding("warning", "dns", "CoreDNS does not forward outside the "
                                               "cluster", "NO-DNS"))
            if rke2:
                for node, c in rke2.items():
                    findings += health.cert_findings(f"RKE2 on {node} ({c['earliest']})", c["days_left"], rke2=True)
            if region:
                findings += health.cert_findings(f"region certificate {region['name']}", region["days_left"])
            yb: Dict[str, Any] = {}
            queues: Dict[str, Any] = {}
            if rows is not None:
                for ns in await yb_namespaces(r, rows):
                    s = await safe(f"yugabyte {ns}", get_yb(r, ns))
                    if s:
                        yb[ns] = s
                        findings += health.yb_findings(ns, s)
                for ns in sorted({p["namespace"] for p in rows if p["pod"] == "rabbitmq-server-0"}):
                    q = await safe(f"rabbitmq {ns}", get_queues(r, ns))
                    if q is not None:
                        queues[ns] = {"queues": len(q),
                                      "messages": sum(x["messages"] for x in q if x["type"] != "stream"),
                                      "stream_lag": {x["queue"]: x.get("lag") for x in q if x["type"] == "stream"}}
                        findings += health.queue_findings(q)
            components = None
            c = rt.cluster(cluster)
            if include_management_api and c.has_mapi_login:
                resp = await safe("storage components", rt.mapi(cluster).call(
                    "POST", "/v1/storage_component/list", {"pageSize": 100}, read=True))
                if resp:
                    components = []
                    for sc in resp.get("storageComponents") or []:
                        cfg = sc.get("storageComponentConfig") or {}
                        components.append({"label": cfg.get("label"), "type": sc.get("storageType"),
                                           "state": cfg.get("state"), "host": cfg.get("host"),
                                           "bucket": cfg.get("bucket")})
                        if cfg.get("state") not in ("ACTIVE", None):
                            findings.append(health.finding(
                                "critical" if cfg.get("state") == "INACCESSIBLE" else "warning", "storage",
                                f"storage component {cfg.get('label')} is {cfg.get('state')}",
                                "STORAGE-INACCESSIBLE" if cfg.get("state") == "INACCESSIBLE" else None))
            for e in errors:
                findings.append(health.finding("warning", "probe", f"could not check {e}"))
            order = {"critical": 0, "warning": 1, "info": 2}
            findings.sort(key=lambda f: order[f["severity"]])
            report = {
                "cluster": c.name, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "verdict": health.verdict(findings), "next_step": health.next_step(findings),
                "findings": findings,
                "summary": {
                    "nodes": [{k: n[k] for k in ("name", "ip", "ready", "kubelet")} for n in nodes or []],
                    "pods": None if rows is None else {
                        "total": len(rows), "running_ready": sum(1 for p in rows if not health.unhealthy(p)
                                                                 and p["phase"] == "Running"),
                        "completed": sum(1 for p in rows if p["phase"] == "Succeeded"),
                        "unhealthy": sum(1 for p in rows if health.unhealthy(p))},
                    "node_uptime_minutes": round(uptime) if uptime else None,
                    "clocks": clocks, "yugabyte": yb, "rabbitmq": queues,
                    "region_certificate": region, "rke2_certificates": rke2,
                    "storage_components": components,
                },
            }
            return Redactor.for_cluster(c).redact(report) if redact else report
        return await rt.run("health_report", go())

    @mcp.tool()
    async def nodes(cluster: Optional[str] = None, format: Fmt = "json", redact: bool = False) -> Any:
        """Kubernetes nodes: ready, pressure conditions, roles, kubelet version, address."""
        return await rt.run("nodes", _with(get_nodes(rt.ssh(cluster)), lambda d: _out(rt, cluster, d, format, redact)))

    @mcp.tool()
    async def pods(namespace: Optional[str] = None, only_unhealthy: bool = True, cluster: Optional[str] = None,
                   format: Fmt = "json", redact: bool = False) -> Any:
        """Pods with phase, readiness, restarts, waiting reasons and pending reasons. Defaults to the
        unhealthy ones only (not Running+ready, not Completed)."""
        if namespace:
            _ns(namespace)

        def shape(rows):
            rows = [x for x in rows if health.unhealthy(x)] if only_unhealthy else rows
            return _out(rt, cluster, rows, format, redact)
        return await rt.run("pods", _with(get_pods(rt.ssh(cluster), namespace), shape))

    @mcp.tool()
    async def pod_logs(namespace: str, pod: str, container: Optional[str] = None, tail: int = 200,
                       previous: bool = False, cluster: Optional[str] = None) -> dict:
        """Last lines of a pod's log (at most 1000), with password/secret/token values masked.
        previous=true reads the container's previous run (after a crash)."""
        args = ["-n", _ns(namespace), "logs", _name(pod), f"--tail={max(1, min(int(tail), 1000))}"]
        if container:
            args += ["-c", _name(container)]
        if previous:
            args.append("--previous")

        async def go():
            res = await rt.ssh(cluster).kubectl(args, timeout=60)
            if res.rc != 0:
                raise ToolError(res.stderr.strip()[:400] or f"kubectl logs rc {res.rc}")
            return {"pod": f"{namespace}/{pod}", "lines": _SECRETS.sub(r"\1<masked>", res.stdout).splitlines()}
        return await rt.run("pod_logs", go())

    @mcp.tool()
    async def describe(kind: str, namespace: str, name: str, cluster: Optional[str] = None) -> dict:
        """kubectl describe for one pod, deployment, daemonset, statefulset, job, cronjob, service or
        configmap in a namespace the ops profile may read (Secrets are never described)."""
        if kind not in KINDS:
            raise ToolError(f"kind must be one of {', '.join(KINDS)}")

        async def go():
            res = await rt.ssh(cluster).kubectl(["-n", _ns(namespace), "describe", kind, _name(name)], timeout=60)
            if res.rc != 0:
                raise ToolError(res.stderr.strip()[:400])
            return {"object": f"{kind}/{namespace}/{name}", "describe": _SECRETS.sub(r"\1<masked>", res.stdout)}
        return await rt.run("describe", go())

    @mcp.tool()
    async def yugabyte_status(cluster: Optional[str] = None) -> dict:
        """YugabyteDB per namespace that runs it (region, GMS, GMRA): master roles (exactly one
        LEADER expected) and tablet server status, from the master's web API."""
        r = rt.ssh(cluster)

        async def go():
            out = {}
            for ns in await yb_namespaces(r):
                s = await get_yb(r, ns)
                out[ns] = {**s, "findings": health.yb_findings(ns, s)}
            return out
        return await rt.run("yugabyte_status", go())

    @mcp.tool()
    async def rabbitmq_status(cluster: Optional[str] = None, format: Fmt = "json") -> Any:
        """RabbitMQ queues in the region namespace: messages and consumers per queue, plus the SDT's
        rmq_check.py verdict."""
        r = rt.ssh(cluster)
        ns = f"vspo-s3-{r.cluster.region}"

        async def go():
            q = await get_queues(r, ns)
            check = await r.run(["python3", "/opt/sdt/sdt_layer/platform_deployment_service/drive_recovery/"
                                 "rabbitmq-install-fix/rmq_check.py", "-n", ns], timeout=180)
            tail = (check.stdout + check.stderr).strip().splitlines()[-15:]
            return {"namespace": ns, "queues": render(q, format) if format != "json" else q,
                    "findings": health.queue_findings(q), "rmq_check": {"rc": check.rc, "output": tail}}
        return await rt.run("rabbitmq_status", go())

    @mcp.tool()
    async def clock_status(cluster: Optional[str] = None) -> dict:
        """chrony tracking on every node: offset from NTP, reference, stratum, with findings
        (0.25 s YugabyteDB limit, 0.5 s upgrade precheck, local orphan source)."""
        async def go():
            clocks = await get_clocks(rt.ssh(cluster))
            return {"clocks": clocks, "findings": health.clock_findings(clocks)}
        return await rt.run("clock_status", go())

    @mcp.tool()
    async def certificates_expiry(cluster: Optional[str] = None) -> dict:
        """Days left on the region certificate (as served) and on each node's RKE2 leaf
        certificates (earliest per node; RKE2 rotates within 90 days on restart)."""
        r = rt.ssh(cluster)

        async def go():
            region, rke2 = await asyncio.gather(get_region_cert(r), get_rke2_certs(r))
            f = health.cert_findings(f"region certificate {region['name']}", region["days_left"])
            for node, c in rke2.items():
                f += health.cert_findings(f"RKE2 on {node} ({c['earliest']})", c["days_left"], rke2=True)
            return {"region_certificate": region, "rke2": rke2, "findings": f}
        return await rt.run("certificates_expiry", go())

    @mcp.tool()
    async def sdt_status(cluster: Optional[str] = None) -> dict:
        """The System Deployment Tool's state on node 1: status.ini (completion flags, DNS and NTP
        mode) and the SDT version."""
        r = rt.ssh(cluster)

        async def go():
            for path in SDT_STATUS:
                res = await r.run(["cat", path], timeout=20)
                if res.rc == 0:
                    sections: Dict[str, Dict[str, str]] = {}
                    cur = "-"
                    for line in res.stdout.splitlines():
                        line = line.strip()
                        if line.startswith("[") and line.endswith("]"):
                            cur = line[1:-1]
                        elif "=" in line and not line.startswith(("#", ";")):
                            k, _, v = line.partition("=")
                            secret = re.search(r"(?i)pass|secret|token|key", k)
                            sections.setdefault(cur, {})[k.strip()] = "<masked>" if secret else v.strip()
                    versions = {}
                    for vpath in SDT_VERSIONS:
                        ver = await r.run(["cat", vpath], timeout=20)
                        if ver.rc == 0:
                            versions[vpath.rsplit("/", 1)[1]] = ver.stdout.strip()[:2000]
                    return {"path": path, "status": sections, "versions": versions}
            raise ToolError(f"no status.ini at {' or '.join(SDT_STATUS)}")
        return await rt.run("sdt_status", go())

    @mcp.tool()
    async def prometheus_query(query: str, scope: Literal["region", "gms"] = "region",
                               cluster: Optional[str] = None) -> dict:
        """Instant PromQL query against the cluster's own Prometheus (region or GMS), run inside the
        Prometheus pod (it is not exposed outside the cluster). Read-only."""
        if not query or len(query) > 2000:
            raise ToolError("query must be 1-2000 characters")
        r = rt.ssh(cluster)
        ns = f"vspo-s3-{r.cluster.region}" if scope == "region" else "vspo-gms"
        url = "http://127.0.0.1:9090/api/v1/query?query=" + urllib.parse.quote(query, safe="")

        async def go():
            res = await r.kubectl(["-n", ns, "exec", "prometheus-prometheus-0", "-c", "prometheus", "--",
                                   "wget", "-qO-", url], timeout=60)
            body = _json(res, "Prometheus query")
            if body.get("status") != "success":
                raise ToolError(f"Prometheus: {body.get('error') or body}")
            data = body["data"]
            return {"resultType": data.get("resultType"), "result": data.get("result", [])[:500],
                    "truncated": len(data.get("result", [])) > 500}
        return await rt.run("prometheus_query", go())

    @mcp.tool()
    async def prometheus_query_range(query: str, start: str, end: Optional[str] = None,
                                     step: Optional[int] = None, scope: Literal["region", "gms"] = "region",
                                     cluster: Optional[str] = None) -> dict:
        """Range PromQL query against the cluster's own Prometheus (region or GMS), run inside the
        Prometheus pod like prometheus_query. Read-only. start/end: ISO 8601 or epoch seconds (end
        defaults to now); step in seconds (default: about 250 points). Limits: 31 days, 1,000 points
        per series, and the answer keeps at most 100 series and 20,000 points (truncated says so)."""
        if not query or len(query) > 2000:
            raise ToolError("query must be 1-2000 characters")
        t0 = _instant(start, "start")
        t1 = _instant(end, "end") if end else int(datetime.now(timezone.utc).timestamp())
        span = t1 - t0
        if span <= 0:
            raise ToolError(f"end ({_iso_utc(t1)}) must be after start ({_iso_utc(t0)})")
        if span > RANGE_MAX_SPAN_S:
            raise ToolError(f"span {span // 86400} days is more than 31 days; narrow start/end")
        if step is None:
            step = max(1, -(-span // RANGE_DEFAULT_POINTS))
        if step < 1:
            raise ToolError("step must be at least 1 second")
        if span // step > RANGE_MAX_POINTS_PER_SERIES:
            raise ToolError(f"{span // step} points per series is more than {RANGE_MAX_POINTS_PER_SERIES}: "
                            f"use a step of at least {-(-span // RANGE_MAX_POINTS_PER_SERIES)} s")
        r = rt.ssh(cluster)
        ns = f"vspo-s3-{r.cluster.region}" if scope == "region" else "vspo-gms"
        url = (f"http://127.0.0.1:9090/api/v1/query_range?query={urllib.parse.quote(query, safe='')}"
               f"&start={t0}&end={t1}&step={step}")

        async def go():
            res = await r.kubectl(["-n", ns, "exec", "prometheus-prometheus-0", "-c", "prometheus", "--",
                                   "wget", "-qO-", url], timeout=90)
            body = _json(res, "Prometheus range query")
            if body.get("status") != "success":
                raise ToolError(f"Prometheus: {body.get('error') or body}")
            data = body["data"]
            result, truncated = _cap_matrix(data.get("result", []))
            return {"resultType": data.get("resultType"), "start": _iso_utc(t0), "end": _iso_utc(t1),
                    "step": step, "result": result, "truncated": truncated}
        return await rt.run("prometheus_query_range", go())

    @mcp.tool()
    async def known_issues() -> dict:
        """The catalogue health_report uses: each known VSP One Object issue (lab-verified on 3.4.x),
        how it is detected, what it means, and what to do."""
        return health.KNOWN_ISSUES

    # --- named fixes ---------------------------------------------------------------------
    @mcp.tool()
    async def clean_failed_job_pods(confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Delete pods in phase Failed that belong to Jobs (ASP-23579, after a power-on). Only Job
        pods are touched; anything else that failed is left for investigation."""
        r = rt.ssh(cluster)

        async def go():
            rows = await get_pods(r)
            targets = [p for p in rows if p["phase"] == "Failed" and p["owner"] == "Job"]
            names = [f"{p['namespace']}/{p['pod']}" for p in targets]
            if not confirm:
                return dry_run("delete failed Job pods", {"pods": names}, count=len(names))
            deleted, failed = [], []
            for p in targets:
                res = await r.kubectl(["-n", p["namespace"], "delete", "pod", p["pod"], "--wait=false"], timeout=60)
                (deleted if res.rc == 0 else failed).append(f"{p['namespace']}/{p['pod']}")
            return {"deleted": deleted, "failed": failed}
        return await rt.run("clean_failed_job_pods", go(), mutating=confirm, cluster=r.cluster.name)

    @mcp.tool()
    async def restart_deployment(namespace: str, name: str, confirm: bool = False,
                                 cluster: Optional[str] = None) -> dict:
        """kubectl rollout restart of one deployment (e.g. the DLS consumers after a YugabyteDB
        outage). Refused unless the deployment exists in an allowed namespace."""
        r = rt.ssh(cluster)
        args = ["-n", _ns(namespace), "rollout", "restart", f"deployment/{_name(name)}"]

        async def go():
            chk = await r.kubectl(["-n", namespace, "get", "deployment", name, "-o", "name"], timeout=30)
            if chk.rc != 0:
                raise ToolError(f"no deployment {namespace}/{name}")
            if not confirm:
                return dry_run("rollout restart", {"kubectl": args})
            res = await r.kubectl(args, timeout=60)
            if res.rc != 0:
                raise ToolError(res.stderr.strip()[:400])
            return {"restarted": f"{namespace}/{name}", "output": res.stdout.strip()}
        return await rt.run("restart_deployment", go(), mutating=confirm, cluster=r.cluster.name,
                            target=f"{namespace}/{name}")

    @mcp.tool()
    async def istio_gateway_cpu_fix(confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """LAB ONLY (VSP1O_LAB=true): lower the Istio ingress gateway CPU requests to 500m, so
        s3-gateway pods fit on nodes below 16 vCPU. A region-cluster-base redeploy reverts it."""
        r = rt.ssh(cluster)
        if not r.cluster.lab:
            raise ToolError("refused: this cluster is not marked as a lab (VSP1O_LAB=true)")
        reg = r.cluster.region
        args = ["-n", "istio-system", "set", "resources", f"ds/vspo-{reg}-external-ingress-gateway-0",
                f"ds/vspo-{reg}-internal-ingress-gateway-0", "-c", "istio-proxy", "--requests=cpu=500m"]
        if not confirm:
            return dry_run("set Istio gateway CPU requests", {"kubectl": args})

        async def go():
            res = await r.kubectl(args, timeout=60)
            if res.rc != 0:
                raise ToolError(res.stderr.strip()[:400])
            return {"output": res.stdout.strip()}
        return await rt.run("istio_gateway_cpu_fix", go(), mutating=True, cluster=r.cluster.name)

    @mcp.tool()
    async def rke2_rotate_node(node: str, confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Restart rke2-server on ONE node so RKE2 rotates certificates with fewer than 90 days left,
        then wait for all nodes Ready and every pod healthy (up to 40 minutes). Refused while any
        node is NotReady: with three converged nodes, two control planes down stops logins and S3."""
        r = rt.ssh(cluster)
        host = r.node(node)

        async def go():
            ns = await get_nodes(r)
            if not all(n["ready"] for n in ns):
                raise ToolError("refused: a node is already NotReady: " +
                                ", ".join(n["name"] for n in ns if not n["ready"]))
            certs = (await get_rke2_certs(r)).get(host, {})
            if not confirm:
                return dry_run("restart rke2-server", {"node": host, "command": ["systemctl", "restart", "rke2-server"]},
                               certificates=certs,
                               note="RKE2 only rotates certificates with fewer than 90 days left")
            res = await r.run(["systemctl", "restart", "rke2-server"], node=host, timeout=900)
            if res.rc != 0:
                raise ToolError(f"restart failed on {host}: {res.stderr.strip()[:300]}")
            for _ in range(160):                         # 40 minutes at 15 s
                await asyncio.sleep(15)
                try:
                    ns = await get_nodes(r)
                    rows = await get_pods(r)
                except Exception:  # noqa: BLE001 - API server still coming back
                    continue
                bad = [p for p in rows if health.unhealthy(p) and not (p["phase"] == "Failed" and p["owner"] == "Job")]
                if all(n["ready"] for n in ns) and not bad:
                    after = (await get_rke2_certs(r)).get(host, {})
                    return {"node": host, "healthy_again": True, "certificates_before": certs,
                            "certificates_after": after}
            return {"node": host, "healthy_again": False,
                    "note": "not healthy after 40 minutes; run health_report"}
        return await rt.run("rke2_rotate_node", go(), mutating=confirm, cluster=r.cluster.name, target=host)

    @mcp.tool()
    async def reset_auth_latch(confirm: bool = False, cluster: Optional[str] = None) -> dict:
        """Clear the SSH (and management API) authentication latch after the credential was fixed."""
        r = rt.ssh(cluster)
        if not confirm:
            return dry_run("reset the authentication latch", {"cluster": r.cluster.name},
                           latched=r.latch.latched, reason=r.latch.reason)
        r.reset_latch()
        if r.cluster.has_mapi_login:
            rt.mapi(cluster).reset_latch()
        return {"reset": True}


async def _with(coro, fn):
    return fn(await coro)

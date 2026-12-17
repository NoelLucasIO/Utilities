"""Pure functions that turn raw cluster state into findings, plus the known-issues catalogue.

No I/O here, so every rule is unit-tested with captured fixtures. Severity: critical (data path
or quorum at risk), warning (degraded or will become a problem), info (expected noise, with
the explanation).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

KNOWN_ISSUES: Dict[str, Dict[str, str]] = {
    "ASP-23579": {
        "title": "Failed job pods left after a cluster power-on",
        "detect": "Pods in phase Failed owned by a Job (CronJobs such as sso-timeout-monitor, "
                  "push-rabbit-metrics-cron), typically right after the nodes booted.",
        "meaning": "Known product issue; the jobs ran while their dependencies were still starting. "
                   "Harmless once the cluster is healthy.",
        "action": "clean_failed_job_pods (ops) once everything else is healthy.",
    },
    "COLD-START": {
        "title": "Crash loops in the first 10-15 minutes after the nodes boot",
        "detect": "YugabyteDB dependants (s3-gateway, GMS/GMRA gateways, Keycloak, Rancher, Jaeger) "
                  "restarting while node load is high and the nodes booted minutes ago.",
        "meaning": "Normal start-up ordering; YugabyteDB must be up before its clients settle. Istio "
                   "answers 404 until routes exist.",
        "action": "Wait 10-15 minutes and run health_report again before acting.",
    },
    "CLOCK-DRIFT": {
        "title": "Node clocks drift from the NTP source",
        "detect": "chrony offset above 0.25 s (YugabyteDB's live-cutover limit) or a node following "
                  "a local orphan source.",
        "meaning": "In 'internal' NTP mode node 1 is an orphan master with no upstream and the cluster "
                   "drifts as a whole. Above 0.5 s, upgrade prechecks fail (ASP-24090).",
        "action": "Switch NTP to external in a maintenance window: ntp_yugabyte_maintenance.py prepare, "
                  "SDT menu 3 > 1 > 3, then restore; restart the DLS consumers afterwards.",
    },
    "NO-DNS": {
        "title": "Cluster DNS doesn't forward outside the cluster",
        "detect": "The CoreDNS Corefile has no 'forward' line.",
        "meaning": "Installs run in no-DNS mode until first-time configuration sets DNS; pods can't "
                   "resolve storage backends or anything external.",
        "action": "SDT first-time configuration: menu 3 > 1 > 2 (Manage DNS settings).",
    },
    "ISTIO-COALESCE-404": {
        "title": "Browser gets 404 on admin.<region> after logging in",
        "detect": "Reported by users, not by the cluster: HTTP/2 connection reuse across admin.gms and "
                  "admin.<region>, which share the region certificate and IPs.",
        "meaning": "Istio answers 404 (should be 421) to a request for one host on a connection opened "
                   "for the other.",
        "action": "Firefox network.http.http2.coalesce-hostnames=false, a private window, or a browser restart.",
    },
    "STORAGE-INACCESSIBLE": {
        "title": "Storage component INACCESSIBLE or failing its test",
        "detect": "Component state INACCESSIBLE, or storage_component/test not verified.",
        "meaning": "Network, credentials or TLS trust to the backend. S Series management needs a "
                   "trust-man ConfigMap per backend host (vsp-object-trust-config.<host>) whose first "
                   "certificate is the issuing CA.",
        "action": "test_storage_component (admin) for the error; check DNS from the pods, the backend "
                  "certificate chain and the trust ConfigMaps.",
    },
    "STORAGE-ALREADY-OWNED": {
        "title": "Activation fails with StorageComponentAlreadyOwned",
        "detect": "Activate or test returns StorageComponentAlreadyOwned.",
        "meaning": "The bucket holds another installation's _hcpcs marker (e.g. from before a rebuild).",
        "action": "Use a new empty bucket, or empty and re-create the old one if nothing else uses it.",
    },
    "RKE2-CERT": {
        "title": "RKE2 node certificates near expiry",
        "detect": "A leaf certificate under /var/lib/rancher/rke2/server/tls within 90 days of expiry.",
        "meaning": "RKE2 issues them for one year and rotates them when rke2-server restarts with fewer "
                   "than 90 days left.",
        "action": "rke2_rotate_node (ops), one node at a time.",
    },
    "DLS-AFTER-YB": {
        "title": "DLS consumers stuck after a YugabyteDB outage",
        "detect": "dls-garbage-shards-producer, dls-stored-segment-producer or "
                  "metadata-cdc-stream-processor crash-looping with UnknownHostException yb-tservers.",
        "meaning": "They lost YugabyteDB while its headless service had no endpoints and don't recover alone.",
        "action": "restart_deployment (ops) for each, once YugabyteDB is healthy.",
    },
    "ISTIO-CPU-LAB": {
        "title": "s3-gateway Pending on Insufficient cpu (lab sizing)",
        "detect": "s3-gateway pods Pending with 'Insufficient cpu' on nodes below 16 vCPU.",
        "meaning": "The lab (fte) values keep the production 2-CPU requests on the Istio ingress gateways.",
        "action": "istio_gateway_cpu_fix (ops, lab clusters only).",
    },
}

YB_DEPENDANTS = ("s3-gateway", "gms-gateway", "gmra-gateway", "keycloak", "rancher", "jaeger",
                 "mapi-gateway", "dls-", "metadata-")
DLS = ("dls-garbage-shards-producer", "dls-stored-segment-producer", "metadata-cdc-stream-processor")


def finding(severity: str, area: str, text: str, issue: Optional[str] = None, **data: Any) -> dict:
    out = {"severity": severity, "area": area, "finding": text}
    if issue:
        out["known_issue"] = issue
        out["action"] = KNOWN_ISSUES[issue]["action"]
    out.update({k: v for k, v in data.items() if v is not None})
    return out


# --- nodes -------------------------------------------------------------------------------
def nodes_summary(nodes: dict) -> List[dict]:
    out = []
    for n in nodes.get("items", []):
        conds = {c["type"]: c["status"] for c in n.get("status", {}).get("conditions", [])}
        addrs = {a["type"]: a["address"] for a in n.get("status", {}).get("addresses", [])}
        labels = n.get("metadata", {}).get("labels", {})
        out.append({
            "name": n["metadata"]["name"], "ip": addrs.get("InternalIP"),
            "ready": conds.get("Ready") == "True",
            "pressure": [k for k in ("MemoryPressure", "DiskPressure", "PIDPressure") if conds.get(k) == "True"],
            "roles": sorted(k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/")),
            "kubelet": n.get("status", {}).get("nodeInfo", {}).get("kubeletVersion"),
            "created": n["metadata"].get("creationTimestamp"),
        })
    return out


def node_findings(summary: List[dict]) -> List[dict]:
    out = []
    for n in summary:
        if not n["ready"]:
            out.append(finding("critical", "nodes", f"node {n['name']} is NotReady", node=n["name"]))
        for p in n["pressure"]:
            out.append(finding("warning", "nodes", f"node {n['name']} reports {p}", node=n["name"]))
    if len(summary) and sum(1 for n in summary if not n["ready"]) >= 2:
        out.append(finding("critical", "nodes", "two or more nodes down: logins and S3 reads stop "
                                                "on a 3-node converged cluster (ASP-23070/21778)"))
    return out


# --- pods --------------------------------------------------------------------------------
def _owner(pod: dict) -> Optional[str]:
    refs = pod.get("metadata", {}).get("ownerReferences") or []
    return refs[0]["kind"] if refs else None


def pod_rows(pods: dict) -> List[dict]:
    rows = []
    for p in pods.get("items", []):
        st = p.get("status", {})
        cs = st.get("containerStatuses") or []
        waiting = [c["state"]["waiting"].get("reason") for c in cs if "waiting" in c.get("state", {})]
        terminated = [c["state"]["terminated"].get("reason") for c in cs if "terminated" in c.get("state", {})]
        pending_reason = None
        for c in st.get("conditions") or []:
            if c.get("type") == "PodScheduled" and c.get("status") == "False":
                pending_reason = c.get("message") or c.get("reason")
        rows.append({
            "namespace": p["metadata"]["namespace"], "pod": p["metadata"]["name"],
            "phase": st.get("phase"), "node": p.get("spec", {}).get("nodeName"),
            "ready": f"{sum(1 for c in cs if c.get('ready'))}/{len(cs)}",
            "restarts": sum(c.get("restartCount", 0) for c in cs),
            "waiting": [w for w in waiting if w], "terminated": [t for t in terminated if t],
            "owner": _owner(p), "pending_reason": pending_reason,
            "started": st.get("startTime"),
        })
    return rows


def unhealthy(row: dict) -> bool:
    if row["phase"] == "Succeeded":
        return False
    if row["phase"] != "Running":
        return True
    a, _, b = row["ready"].partition("/")
    return a != b or bool(row["waiting"])


def pod_findings(rows: List[dict], *, nodes_booted_minutes: Optional[float] = None) -> List[dict]:
    out: List[dict] = []
    failed_jobs = [r for r in rows if r["phase"] == "Failed" and r["owner"] == "Job"]
    if failed_jobs:
        out.append(finding("info", "pods", f"{len(failed_jobs)} failed job pod(s) (CronJob leftovers)",
                           "ASP-23579", pods=[f"{r['namespace']}/{r['pod']}" for r in failed_jobs][:20]))
    bad = [r for r in rows if unhealthy(r) and not (r["phase"] == "Failed" and r["owner"] == "Job")]
    cold = nodes_booted_minutes is not None and nodes_booted_minutes < 20
    crash = [r for r in bad if "CrashLoopBackOff" in r["waiting"] or "Error" in r["waiting"]]
    pending = [r for r in bad if r["phase"] == "Pending"]
    unready = [r for r in bad if r not in crash and r not in pending]
    dls = [r for r in crash if r["pod"].startswith(DLS)]
    if crash:
        dep = [r for r in crash if any(r["pod"].startswith(x) or x in r["pod"] for x in YB_DEPENDANTS)]
        if cold and dep:
            out.append(finding("info", "pods", f"{len(crash)} pod(s) crash-looping {nodes_booted_minutes:.0f} "
                               "minutes after the nodes booted", "COLD-START",
                               pods=[f"{r['namespace']}/{r['pod']}" for r in crash][:20]))
        else:
            out.append(finding("warning", "pods", f"{len(crash)} pod(s) crash-looping",
                               "DLS-AFTER-YB" if dls and len(dls) == len(crash) else None,
                               pods=[f"{r['namespace']}/{r['pod']} ({r['restarts']} restarts)" for r in crash][:20]))
    cpu = [r for r in pending if r["pending_reason"] and "Insufficient cpu" in r["pending_reason"]]
    if cpu:
        out.append(finding("warning", "pods", f"{len(cpu)} pod(s) Pending on Insufficient cpu",
                           "ISTIO-CPU-LAB" if any(r["pod"].startswith("s3-gateway") for r in cpu) else None,
                           pods=[f"{r['namespace']}/{r['pod']}" for r in cpu][:20]))
    other_pending = [r for r in pending if r not in cpu]
    if other_pending:
        out.append(finding("warning", "pods", f"{len(other_pending)} pod(s) Pending",
                           pods=[f"{r['namespace']}/{r['pod']}: {r['pending_reason'] or '-'}" for r in other_pending][:20]))
    if unready:
        out.append(finding("info" if cold else "warning", "pods", f"{len(unready)} pod(s) running but not ready",
                           "COLD-START" if cold else None,
                           pods=[f"{r['namespace']}/{r['pod']} {r['ready']}" for r in unready][:20]))
    return out


# --- clocks -------------------------------------------------------------------------------
_OFFSET = re.compile(r"System time\s*:\s*([0-9.]+) seconds (slow|fast)")
_REF = re.compile(r"Reference ID\s*:\s*\S+\s*\(([^)]*)\)")
_STRATUM = re.compile(r"Stratum\s*:\s*(\d+)")


def parse_chrony(text: str) -> dict:
    m = _OFFSET.search(text)
    offset = float(m.group(1)) * (-1 if m and m.group(2) == "slow" else 1) if m else None
    ref = _REF.search(text)
    st = _STRATUM.search(text)
    return {"offset_s": offset, "reference": ref.group(1) if ref else None,
            "stratum": int(st.group(1)) if st else None}


def clock_findings(clocks: Dict[str, dict]) -> List[dict]:
    out = []
    for node, c in clocks.items():
        off = c.get("offset_s")
        if off is None:
            out.append(finding("warning", "clocks", f"{node}: chrony tracking unreadable", node=node))
        elif abs(off) > 0.5:
            out.append(finding("critical", "clocks", f"{node}: {off:+.3f} s from NTP (upgrade prechecks fail "
                               "above 0.5 s)", "CLOCK-DRIFT", node=node))
        elif abs(off) > 0.25:
            out.append(finding("warning", "clocks", f"{node}: {off:+.3f} s from NTP (above YugabyteDB's "
                               "0.25 s live-cutover limit)", "CLOCK-DRIFT", node=node))
        if c.get("stratum") == 10 or (c.get("reference") or "").lower() in ("local", ""):
            out.append(finding("warning", "clocks", f"{node}: following a local orphan source, no upstream "
                               "NTP", "CLOCK-DRIFT", node=node))
    return out


# --- YugabyteDB ---------------------------------------------------------------------------
def yb_summary(masters: dict, tservers: dict) -> dict:
    ms = masters.get("masters", [])
    roles = [m.get("role") for m in ms]
    hosts = [((m.get("registration", {}).get("private_rpc_addresses") or [{}])[0].get("host") or "?").split(".")[0]
             for m in ms]
    errors = [m.get("error") for m in ms if m.get("error")]
    ts = {}
    for _, group in (tservers or {}).items():
        for host, info in (group or {}).items():
            ts[host.split(".")[0]] = {"status": info.get("status"), "uptime_s": info.get("uptime_seconds"),
                                      "time_since_hb_s": info.get("time_since_hb_sec")}
    return {"masters": dict(zip(hosts, roles)), "leaders": roles.count("LEADER"),
            "master_errors": errors, "tservers": ts}


def yb_findings(ns: str, s: dict) -> List[dict]:
    out = []
    if s["leaders"] != 1:
        out.append(finding("critical", "yugabyte", f"{ns}: {s['leaders']} YugabyteDB master leader(s), expected 1",
                           masters=s["masters"]))
    if s["master_errors"]:
        out.append(finding("warning", "yugabyte", f"{ns}: master errors", errors=s["master_errors"][:5]))
    dead = {h: t for h, t in s["tservers"].items() if t["status"] != "ALIVE"}
    if dead:
        out.append(finding("critical", "yugabyte", f"{ns}: tablet server(s) not ALIVE", tservers=dead))
    return out


# --- RabbitMQ -----------------------------------------------------------------------------
def parse_queues(text: str) -> List[dict]:
    """rabbitmqctl list_queues name messages consumers type (tab-separated; header lines skipped)."""
    rows = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[1].isdigit():
            rows.append({"queue": parts[0], "messages": int(parts[1]),
                         "consumers": int(parts[2]) if parts[2].isdigit() else None,
                         "type": parts[3].strip() if len(parts) >= 4 else None})
    return rows


def parse_stream_lag(consumers: List[dict]) -> Dict[str, int]:
    """rabbitmq-streams list_stream_consumers stream offset_lag (JSON): the worst reader per stream."""
    lag: Dict[str, int] = {}
    for c in consumers:
        if isinstance(c.get("offset_lag"), int):
            lag[c["stream"]] = max(lag.get(c["stream"], 0), c["offset_lag"])
    return lag


def queue_findings(rows: List[dict], backlog: int = 10000) -> List[dict]:
    """A stream keeps every message after it is read, so its length is history, not backlog: a stream
    is judged by how far its slowest reader is behind (``lag``), a classic or quorum queue by length."""
    out = []
    for r in rows:
        if r["messages"] > 0 and r["consumers"] == 0:
            out.append(finding("warning", "rabbitmq", f"queue {r['queue']}: {r['messages']} messages and no consumer"))
        elif r.get("type") == "stream":
            if r.get("lag") is None:
                if r["messages"] > backlog:
                    out.append(finding("info", "rabbitmq", f"stream {r['queue']}: {r['messages']} messages kept, "
                                       "reader lag unknown"))
            elif r["lag"] > backlog:
                out.append(finding("warning", "rabbitmq", f"stream {r['queue']}: slowest reader {r['lag']} behind"))
        elif r["messages"] > backlog:
            out.append(finding("warning", "rabbitmq", f"queue {r['queue']}: backlog {r['messages']}"))
    return out


# --- certificates ---------------------------------------------------------------------------
def parse_enddate(text: str) -> Optional[datetime]:
    m = re.search(r"notAfter=(.+)", text)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1).strip(), "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def days_left(when: Optional[datetime], now: Optional[datetime] = None) -> Optional[int]:
    if when is None:
        return None
    return int((when - (now or datetime.now(timezone.utc))).total_seconds() // 86400)


def cert_findings(label: str, days: Optional[int], *, rke2: bool = False) -> List[dict]:
    if days is None:
        return [finding("warning", "certificates", f"{label}: expiry unreadable")]
    if days < 0:
        return [finding("critical", "certificates", f"{label}: EXPIRED {-days} days ago",
                        "RKE2-CERT" if rke2 else None)]
    if days < (90 if rke2 else 30):
        return [finding("warning", "certificates", f"{label}: {days} days left", "RKE2-CERT" if rke2 else None)]
    return []


def verdict(findings: List[dict]) -> str:
    sev = {f["severity"] for f in findings}
    if "critical" in sev:
        return "CRITICAL"
    if "warning" in sev:
        return "DEGRADED"
    return "HEALTHY"


def next_step(findings: List[dict]) -> str:
    order = {"critical": 0, "warning": 1, "info": 2}
    ranked = sorted(findings, key=lambda f: order[f["severity"]])
    for f in ranked:
        if f["severity"] != "info" and f.get("action"):
            return f"{f['finding']}: {f['action']}"
    for f in ranked:
        if f["severity"] != "info":
            return f"Investigate: {f['finding']}"
    for f in ranked:
        if f.get("action"):
            return f"Nothing urgent. Optional: {f['action']}"
    return "Nothing to do."

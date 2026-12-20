import json

import pytest

from conftest import call
from vsp1o_mcp.ssh import Result

NODES = {"items": [{"metadata": {"name": f"vspo-n{i}", "labels": {"node-role.kubernetes.io/control-plane": "true"}},
                    "status": {"conditions": [{"type": "Ready", "status": "True"}],
                               "addresses": [{"type": "InternalIP", "address": f"10.0.0.1{i}"}],
                               "nodeInfo": {"kubeletVersion": "v1.31.4+rke2r1"}}} for i in (1, 2, 3)]}


def pod(name, ns, phase="Running", owner="ReplicaSet", ready=True):
    return {"metadata": {"name": name, "namespace": ns, "ownerReferences": [{"kind": owner}]},
            "spec": {"nodeName": "vspo-n1"},
            "status": {"phase": phase, "containerStatuses": [{"name": "c", "ready": ready, "restartCount": 0,
                                                              "state": {"running": {}}}]}}


PODS = {"items": [pod("yb-master-0", "vspo-gms"), pod("rabbitmq-server-0", "vspo-s3-r1"),
                  pod("s3-gateway-0", "vspo-s3-r1"),
                  pod("push-rabbit-metrics-cron-1", "vspo-s3-r1", phase="Failed", owner="Job", ready=False)]}
MASTERS = {"masters": [{"role": r, "registration": {"private_rpc_addresses": [{"host": f"yb-master-{i}"}]}}
                       for i, r in enumerate(("LEADER", "FOLLOWER", "FOLLOWER"))]}
CHRONY = "Reference ID    : C0A80201 (gw.lan.local)\nStratum         : 3\nSystem time     : 0.000100 seconds fast of NTP time\n"


class FakeRunner:
    def __init__(self, real):
        self.cluster, self.latch, self.node = real.cluster, real.latch, real.node
        self.commands = []

    async def run(self, argv, node=None, timeout=120, stdin=None):
        argv = list(argv)
        self.commands.append(argv)
        host = node or self.cluster.nodes[0]
        s = " ".join(argv)

        def ok(out=""):
            return Result(host, argv, 0, out, "")
        if "get nodes" in s:
            return ok(json.dumps(NODES))
        if "get pods" in s:
            return ok(json.dumps(PODS))
        if "/api/v1/masters" in s:
            return ok(json.dumps(MASTERS))
        if "/api/v1/tablet-servers" in s:
            return ok(json.dumps({"tablet_servers": {}}))
        if "list_queues" in s:
            return ok("q.events\t3\t2\n")
        if argv[:2] == ["chronyc", "tracking"]:
            return ok(CHRONY)
        if argv == ["cat", "/proc/uptime"]:
            return ok("86400.00 100.00")
        if "get configmap" in s:
            return ok(json.dumps({"items": [{"metadata": {"name": "rke2-coredns-rke2-coredns"},
                                             "data": {"Corefile": "forward . /etc/resolv.conf"}}]}))
        if "s_client" in s:
            return ok("subject=CN=admin.r1.vsp1o.example.com\nissuer=CN=Lab CA\nnotAfter=Dec  6 00:00:00 2027 GMT\n")
        if "-enddate" in s:
            return ok("serving-kube-apiserver.crt notAfter=Dec  6 00:00:00 2027 GMT\n")
        if "delete pod" in s or "rollout" in s or "set resources" in s:
            return ok("done")
        if "get deployment" in s:
            return ok("deployment.apps/x")
        return Result(host, argv, 1, "", "not faked")

    async def kubectl(self, args, node=None, timeout=120):
        return await self.run(["kubectl"] + list(args), node=node, timeout=timeout)


@pytest.fixture
def ops(make):
    mcp, rt = make("ops")
    fake = FakeRunner(rt.ssh("lab"))
    rt._ssh["lab"] = fake
    return mcp, fake


async def test_health_report_healthy_with_known_leftovers(ops):
    mcp, _ = ops
    ok, r = await call(mcp, "health_report", include_management_api=False)
    assert ok, r
    assert r["verdict"] == "HEALTHY", r["findings"]
    assert [f.get("known_issue") for f in r["findings"]] == ["ASP-23579"]
    assert r["summary"]["yugabyte"]["vspo-gms"]["leaders"] == 1
    assert r["summary"]["pods"]["unhealthy"] == 1


async def test_fix_is_dry_run_and_only_touches_job_pods(ops):
    mcp, fake = ops
    ok, d = await call(mcp, "clean_failed_job_pods")
    assert d["dry_run"] and d["would_send"]["pods"] == ["vspo-s3-r1/push-rabbit-metrics-cron-1"]
    assert not [c for c in fake.commands if "delete" in c]
    ok, r = await call(mcp, "clean_failed_job_pods", confirm=True)
    assert r["deleted"] == ["vspo-s3-r1/push-rabbit-metrics-cron-1"]


async def test_namespaces_and_names_are_validated(ops):
    mcp, fake = ops
    ok, err = await call(mcp, "pod_logs", namespace="default", pod="x")
    assert not ok and "namespace" in err
    ok, err = await call(mcp, "describe", kind="secret", namespace="vspo-gms", name="keycloak")
    assert not ok
    ok, err = await call(mcp, "restart_deployment", namespace="vspo-gms", name="x; reboot", confirm=True)
    assert not ok and "invalid name" in err


async def test_lab_only_fix_refused_outside_lab(make, tmp_path):
    mcp, rt = make("ops")
    object.__setattr__(rt.cluster("lab"), "lab", False)
    ok, err = await call(mcp, "istio_gateway_cpu_fix", confirm=True)
    assert not ok and "lab" in err


async def test_rke2_rotate_refused_when_a_node_is_down(ops):
    mcp, fake = ops
    NODES["items"][1]["status"]["conditions"][0]["status"] = "False"
    try:
        ok, err = await call(mcp, "rke2_rotate_node", node="1", confirm=True)
        assert not ok and "NotReady" in err
        assert not [c for c in fake.commands if "restart" in c]
    finally:
        NODES["items"][1]["status"]["conditions"][0]["status"] = "True"


async def test_logs_mask_secrets(ops):
    mcp, fake = ops

    async def logs(args, node=None, timeout=120):
        from vsp1o_mcp.ssh import Result
        return Result("n", args, 0, "login ok\npassword=hunter2 token: abc.def\n", "")
    fake.kubectl = logs
    ok, r = await call(mcp, "pod_logs", namespace="vspo-gms", pod="keycloak-0")
    assert "hunter2" not in str(r) and "abc.def" not in str(r)


async def test_ssh_sessions_capped_and_retried(lab_env, tmp_path):
    import asyncio

    import asyncssh

    from vsp1o_mcp import ssh as sshmod
    from vsp1o_mcp.config import load_settings
    _, env = lab_env
    c = load_settings({"VSP1O_MCP_PROFILE": "ops", "VSP1O_MCP_TOKEN": "x" * 20,
                       "VSP1O_MCP_LAB_ENV": env}).clusters["lab"]
    state = {"open": 0, "peak": 0, "refusals": 1}

    class Proc:
        stdout, stderr, exit_status = "ok", "", 0

    class Conn:
        def is_closed(self):
            return False

        async def run(self, cmd, input=None, check=False):
            if state["refusals"]:
                state["refusals"] -= 1
                raise asyncssh.ChannelOpenError(2, "open failed")
            state["open"] += 1
            state["peak"] = max(state["peak"], state["open"])
            await asyncio.sleep(0.01)
            state["open"] -= 1
            return Proc()

    async def connector(*a, **k):
        return Conn()
    r = sshmod.NodeRunner(c, state_dir=str(tmp_path), connector=connector)
    results = await asyncio.gather(*(r.run(["true"]) for _ in range(10)))
    assert all(x.rc == 0 for x in results)
    assert state["peak"] <= sshmod.CHANNELS_PER_HOST == 3


def _matrix(n_series, n_points, t0=1797700000, step=60):
    return {"status": "success", "data": {"resultType": "matrix", "result": [
        {"metric": {"instance": f"n{i}"}, "values": [[t0 + k * step, str(k)] for k in range(n_points)]}
        for i in range(n_series)]}}


@pytest.fixture
def prom(ops):
    """ops with a Prometheus that answers query_range with whatever body the test sets."""
    mcp, fake = ops
    fake.prom_body = _matrix(2, 3)
    real = fake.kubectl

    async def kubectl(args, node=None, timeout=120):
        s = " ".join(args)
        if "/api/v1/query_range" in s:
            fake.commands.append(["kubectl"] + list(args))
            return Result(fake.cluster.nodes[0], args, 0, json.dumps(fake.prom_body), "")
        return await real(args, node=node, timeout=timeout)
    fake.kubectl = kubectl
    return mcp, fake


async def test_range_query_runs_in_the_prometheus_pod(prom):
    mcp, fake = prom
    ok, r = await call(mcp, "prometheus_query_range", query='rate(x_total{a="b"}[5m])',
                       start="2026-12-19T20:00:00Z", end="2026-12-19T21:00:00Z", step=60)
    assert ok, r
    cmd = " ".join(fake.commands[-1])
    assert "-n vspo-s3-r1 exec prometheus-prometheus-0 -c prometheus -- wget -qO-" in cmd
    assert "/api/v1/query_range?query=rate%28x_total%7Ba%3D%22b%22%7D%5B5m%5D%29" in cmd
    assert "&start=1797710400&end=1797714000&step=60" in cmd
    assert r["resultType"] == "matrix" and len(r["result"]) == 2 and not r["truncated"]
    assert (r["start"], r["end"], r["step"]) == ("2026-12-19T20:00:00Z", "2026-12-19T21:00:00Z", 60)


async def test_range_query_gms_scope_and_epoch_times(prom):
    mcp, fake = prom
    ok, r = await call(mcp, "prometheus_query_range", query="up", start="1797710400", end="1797714000",
                       step=30, scope="gms")
    assert ok, r
    assert "-n vspo-gms exec prometheus-prometheus-0" in " ".join(fake.commands[-1])


async def test_range_query_default_step_keeps_about_250_points(prom):
    mcp, fake = prom
    ok, r = await call(mcp, "prometheus_query_range", query="up",
                       start="2026-12-19T00:00:00Z", end="2026-12-20T00:00:00Z")
    assert ok, r
    assert r["step"] == 346 and "&step=346" in " ".join(fake.commands[-1])   # ceil(86400 / 250)


async def test_range_query_limits_are_refused_before_any_call(prom):
    mcp, fake = prom
    n = len(fake.commands)
    for args, want in [
        ({"start": "2026-12-19T21:00:00Z", "end": "2026-12-19T20:00:00Z"}, "after start"),
        ({"start": "yesterday"}, "ISO 8601"),
        ({"start": "2026-12-19T00:00:00Z", "end": "2026-12-20T00:00:00Z", "step": 60}, "step of at least 87"),
        ({"start": "2026-11-01T00:00:00Z", "end": "2026-12-19T00:00:00Z", "step": 86400}, "31 days"),
        ({"start": "2026-12-19T00:00:00Z", "end": "2026-12-19T01:00:00Z", "step": 0}, "step"),
    ]:
        ok, err = await call(mcp, "prometheus_query_range", query="up", **args)
        assert not ok and want in err, (args, err)
    ok, err = await call(mcp, "prometheus_query_range", query="", start="2026-12-19T00:00:00Z")
    assert not ok and "1-2000" in err
    assert len(fake.commands) == n


async def test_range_query_output_is_capped(prom):
    mcp, fake = prom
    fake.prom_body = _matrix(150, 200)   # 150 series x 200 points = 30,000 points
    ok, r = await call(mcp, "prometheus_query_range", query="up",
                       start="2026-12-19T20:00:00Z", end="2026-12-19T23:20:00Z", step=60)
    assert ok, r
    assert r["truncated"] and len(r["result"]) == 100            # series cap
    fake.prom_body = _matrix(90, 1000)   # 90 x 1000 = 90,000 points: the point cap bites first
    ok, r = await call(mcp, "prometheus_query_range", query="up",
                       start="2026-12-19T00:00:00Z", end="2026-12-19T16:40:00Z", step=60)
    assert ok, r
    assert r["truncated"] and len(r["result"]) == 20 and sum(len(s["values"]) for s in r["result"]) == 20000


async def test_range_query_reports_prometheus_errors(prom):
    mcp, fake = prom
    fake.prom_body = {"status": "error", "errorType": "bad_data", "error": "parse error at char 3"}
    ok, err = await call(mcp, "prometheus_query_range", query="up(", start="2026-12-19T20:00:00Z",
                         end="2026-12-19T21:00:00Z", step=60)
    assert not ok and "parse error" in err

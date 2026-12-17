from datetime import datetime, timedelta, timezone

from vsp1o_mcp import health

CHRONY = """Reference ID    : C0A80201 (gw.lan.local)
Stratum         : 4
Ref time (UTC)  : Mon Dec 07 17:59:01 2026
System time     : 0.312000000 seconds slow of NTP time
Last offset     : -0.000012 seconds
"""


def pod(name, ns="vspo-s3-r1", phase="Running", ready=True, restarts=0, owner="ReplicaSet", waiting=None):
    st = {"name": "c", "ready": ready, "restartCount": restarts,
          "state": {"waiting": {"reason": waiting}} if waiting else {"running": {}}}
    return {"metadata": {"name": name, "namespace": ns, "ownerReferences": [{"kind": owner}] if owner else []},
            "spec": {"nodeName": "n1"}, "status": {"phase": phase, "containerStatuses": [st]}}


def test_clock_offset_and_severity():
    c = health.parse_chrony(CHRONY)
    assert abs(c["offset_s"] + 0.312) < 1e-9 and c["stratum"] == 4
    f = health.clock_findings({"10.0.0.11": c})
    assert f and f[0]["known_issue"] == "CLOCK-DRIFT"


def test_failed_job_pods_are_known_issue_not_critical():
    rows = health.pod_rows({"items": [pod("sso-timeout-monitor-1", phase="Failed", ready=False, owner="Job"),
                                      pod("s3-gateway-0")]})
    f = health.pod_findings(rows)
    assert [x.get("known_issue") for x in f] == ["ASP-23579"]
    assert health.verdict(f) != "CRITICAL"


def test_cold_start_crashloops_are_explained():
    rows = health.pod_rows({"items": [pod("keycloak-0", ready=False, restarts=4, waiting="CrashLoopBackOff")]})
    early = health.pod_findings(rows, nodes_booted_minutes=6)
    late = health.pod_findings(rows, nodes_booted_minutes=240)
    assert any(x.get("known_issue") == "COLD-START" for x in early)
    assert not any(x.get("known_issue") == "COLD-START" for x in late)
    assert health.verdict(late) in ("DEGRADED", "CRITICAL")


def test_yugabyte_leader_count():
    masters = {"masters": [{"registration": {"private_rpc_addresses": [{"host": f"yb-{i}"}]},
                            "role": r} for i, r in enumerate(["LEADER", "FOLLOWER", "FOLLOWER"])]}
    ok = health.yb_summary(masters, {"tablet_servers": {}})
    assert ok["leaders"] == 1 and not [f for f in health.yb_findings("vspo-gms", ok) if f["severity"] == "critical"]
    masters["masters"][1]["role"] = "LEADER"
    bad = health.yb_summary(masters, {"tablet_servers": {}})
    assert any(f["severity"] == "critical" for f in health.yb_findings("vspo-gms", bad))


def test_certificates():
    now = datetime(2026, 12, 7, tzinfo=timezone.utc)
    end = health.parse_enddate("notAfter=Feb  1 12:00:00 2027 GMT")
    assert health.days_left(end, now) == 56
    assert health.cert_findings("rke2", 56, rke2=True)[0]["known_issue"] == "RKE2-CERT"
    assert health.cert_findings("region", 300) == []
    assert health.cert_findings("region", -1)[0]["severity"] == "critical"


def test_queues_and_verdict():
    rows = health.parse_queues("q.a\t5\t1\nq.b\t50000\t0\n")
    assert rows[1] == {"queue": "q.b", "messages": 50000, "consumers": 0, "type": None}
    f = health.queue_findings(rows)
    assert f and health.verdict([]) == "HEALTHY"
    assert health.next_step([]) == "Nothing to do."


def test_streams_judged_by_reader_lag():
    rows = health.parse_queues("name\tmessages\tconsumers\ttype\n"
                               "vsp-object.cdc.raw\t1261283\t1\tstream\n"
                               "vsp-object.stream.provenance\t422853\t4\tstream\n"
                               "vsp-object.lifecycle.delete-tombstone-parts\t4\t1\tquorum\n"
                               "q.big\t50000\t2\tclassic\n")
    assert [r["type"] for r in rows] == ["stream", "stream", "quorum", "classic"]
    lag = health.parse_stream_lag([{"stream": "vsp-object.cdc.raw", "offset_lag": 0},
                                   {"stream": "vsp-object.stream.provenance", "offset_lag": 0},
                                   {"stream": "vsp-object.stream.provenance", "offset_lag": 20001}])
    assert lag == {"vsp-object.cdc.raw": 0, "vsp-object.stream.provenance": 20001}

    # Caught-up streams with millions of retained messages are healthy; a classic backlog still is not.
    rows[0]["lag"], rows[1]["lag"] = 0, 0
    f = health.queue_findings(rows)
    assert [x["finding"] for x in f] == ["queue q.big: backlog 50000"]

    # A stream reader that falls behind is a warning.
    rows[1]["lag"] = lag["vsp-object.stream.provenance"]
    assert any(x["severity"] == "warning" and "slowest reader 20001" in x["finding"]
               for x in health.queue_findings(rows))

    # Lag unreadable: informational, does not degrade the verdict.
    rows = health.parse_queues("s\t2000000\t1\tstream\n")
    rows[0]["lag"] = None
    f = health.queue_findings(rows)
    assert f[0]["severity"] == "info" and health.verdict(f) == "HEALTHY"


def test_parse_queues_without_type_column():
    assert health.parse_queues("q.a\t5\t1\n")[0]["type"] is None

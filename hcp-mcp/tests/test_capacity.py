from datetime import datetime, timezone

from hcp_mcp.capacity import build_report

GiB = 1024**3
NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


def series(tenant, ns, start_used, per_day, days):
    return [{"tenantName": tenant, "namespaceName": ns, "valid": True,
             "startTime": f"2026-12-{1 + d:02d}T00:00:00+0000",
             "storageCapacityUsed": start_used + per_day * d} for d in range(days)]


def test_linear_projection():
    rows = build_report([{"scope": "t1/dev", "used_bytes": 50 * GiB, "hard_quota_bytes": 100 * GiB,
                          "soft_quota_pct": 80}], series("t1", "dev", 40 * GiB, GiB, 11), NOW)
    r = rows[0]
    assert r["pct_used"] == 50.0 and r["growth_bytes_per_day"] == GiB
    assert r["days_to_hard"] == 50.0 and r["days_to_soft"] == 30.0


def test_no_growth_is_none():
    rows = build_report([{"scope": "t1/dev", "used_bytes": 10, "hard_quota_bytes": 100, "soft_quota_pct": 85}],
                        series("t1", "dev", 10, 0, 5), NOW)
    assert rows[0]["days_to_hard"] is None and rows[0]["days_to_soft"] is None


def test_unlimited_quota():
    rows = build_report([{"scope": "t1", "used_bytes": 10, "hard_quota_bytes": None, "soft_quota_pct": 85}],
                        [], NOW)
    assert rows[0]["pct_used"] is None and rows[0]["days_to_hard"] is None


def test_top_n_sorted_by_pct_used():
    ns = [{"scope": f"t1/n{i}", "used_bytes": i, "hard_quota_bytes": 10, "soft_quota_pct": 85} for i in (2, 9, 5)]
    rows = build_report(ns, [], NOW, top=2)
    assert [r["scope"] for r in rows] == ["t1/n9", "t1/n5"]


def test_tenant_rows_use_tenant_series():
    cb = [{"tenantName": "t1", "valid": True, "startTime": f"2026-12-0{d + 1}T00:00:00+0000",
           "storageCapacityUsed": 100 + 10 * d} for d in range(3)]
    rows = build_report([{"scope": "t1", "used_bytes": 120, "hard_quota_bytes": 220, "soft_quota_pct": 85}], cb, NOW)
    assert rows[0]["growth_bytes_per_day"] == 10.0 and rows[0]["days_to_hard"] == 10.0

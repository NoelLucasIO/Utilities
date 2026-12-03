"""Capacity analysis: usage against quota, growth from chargeback history, linear days-to-full."""
from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional, Tuple


def _ts(text: str) -> datetime:
    # HCP writes offsets as -0500; fromisoformat on 3.10 needs -05:00.
    if len(text) >= 5 and text[-5] in "+-" and text[-3] != ":":
        text = text[:-2] + ":" + text[-2:]
    return datetime.fromisoformat(text)


def _scope(row: dict) -> str:
    return row["tenantName"] + (f"/{row['namespaceName']}" if row.get("namespaceName") else "")


def growth_per_day(points: List[Tuple[datetime, float]]) -> Optional[float]:
    """Least-squares slope of used bytes over time, in bytes per day."""
    if len(points) < 2:
        return None
    t0 = min(t for t, _ in points)
    xs = [(t - t0).total_seconds() / 86400 for t, _ in points]
    ys = [y for _, y in points]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def _days(target: float, used: float, growth: Optional[float]) -> Optional[float]:
    if growth is None or growth <= 0:
        return None
    return round(max(0.0, (target - used) / growth), 1)


def build_report(scopes: List[dict], chargeback: List[dict], now: datetime, top: Optional[int] = None) -> List[dict]:
    """scopes: {scope, used_bytes, hard_quota_bytes, soft_quota_pct}; chargeback: MAPI rows at day
    granularity. `now` anchors the report (kept for callers that label it)."""
    series: Dict[str, List[Tuple[datetime, float]]] = {}
    for row in chargeback:
        if row.get("storageCapacityUsed") is None or not row.get("startTime"):
            continue
        series.setdefault(_scope(row), []).append((_ts(row["startTime"]), float(row["storageCapacityUsed"])))
    out = []
    for s in scopes:
        used, hard, soft = s.get("used_bytes") or 0, s.get("hard_quota_bytes"), s.get("soft_quota_pct")
        g = growth_per_day(series.get(s["scope"], []))
        out.append({
            "scope": s["scope"], "used_bytes": used, "hard_quota_bytes": hard, "soft_quota_pct": soft,
            "pct_used": round(100.0 * used / hard, 1) if hard else None,
            "growth_bytes_per_day": round(g, 1) if g is not None else None,
            "days_to_soft": _days(hard * soft / 100.0, used, g) if hard and soft else None,
            "days_to_hard": _days(hard, used, g) if hard else None,
            "as_of": now.isoformat(timespec="minutes"),
        })
    out.sort(key=lambda r: (r["pct_used"] is None, -(r["pct_used"] or 0)))
    return out[:top] if top else out

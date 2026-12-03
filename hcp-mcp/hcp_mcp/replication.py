"""Replication link health from a MAPI link resource fetched with ?verbose=true."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

DEFAULT_MAX_LAG_MINUTES = 30


def link_health(link: Dict[str, Any], tenants: Optional[List[str]], now_ms: int,
                max_lag_minutes: float = DEFAULT_MAX_LAG_MINUTES) -> Dict[str, Any]:
    """One link's live state, plus warnings a person would act on.

    `lag_minutes` is how long ago HCP last said the link was fully caught up (upToDateAsOfMillis).
    An idle active-active link can sit a few minutes behind, so only a lag past the threshold warns.
    """
    stats = link.get("statistics")
    stat = (lambda key: stats.get(key)) if isinstance(stats, dict) else (lambda key: None)
    as_of_ms = stat("upToDateAsOfMillis")
    lag = round(max(0, now_ms - as_of_ms) / 60_000, 1) if isinstance(as_of_ms, (int, float)) else None

    warnings: List[str] = []
    status = link.get("status")
    if status != "GOOD":
        warnings.append(f"status {status}: {link.get('statusMessage') or 'no message'}")
    if link.get("suspended"):
        warnings.append("link is suspended")
    errors = stat("errors")
    if errors:
        warnings.append(f"{errors} replication errors")
    if stats is None:
        warnings.append("no live statistics from HCP")
    elif lag is not None and lag > max_lag_minutes:
        warnings.append(f"not up to date for {lag} minutes (threshold {max_lag_minutes:g})")

    return {
        "name": link.get("name"),
        "type": link.get("type"),
        "status": status,
        "status_message": link.get("statusMessage"),
        "suspended": link.get("suspended"),
        "up_to_date_as_of": stat("upToDateAsOfString"),
        "lag_minutes": lag,
        "objects_pending": stat("objectsPending"),
        "bytes_pending": stat("bytesPending"),
        "objects_pending_remote": stat("objectsPendingRemote"),
        "bytes_pending_remote": stat("bytesPendingRemote"),
        "errors": errors,
        "tenants": tenants,
        "warnings": warnings,
    }

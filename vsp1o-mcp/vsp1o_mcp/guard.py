"""Gates for changes: dry run first, confirm=true to act, and for one-way changes the exact
target typed again as acknowledge=. Secrets never appear in a preview."""
from __future__ import annotations

import copy
import re
from typing import Any, Optional

from mcp.server.mcpserver.exceptions import ToolError

PREVIEW_CHARS = 2000
_SECRET_KEY = re.compile(r"(secret|password|passwd|privatekey|private_key|accesskey|access_key|token|"
                         r"unsealkey|credential)", re.I)


def scrub(obj: Any) -> Any:
    """Copy of a request body with secret-looking fields replaced by <redacted>."""
    if isinstance(obj, dict):
        return {k: ("<redacted>" if _SECRET_KEY.search(str(k)) and v not in (None, "") else scrub(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v) for v in obj]
    if isinstance(obj, (bytes, str)) and len(obj) > PREVIEW_CHARS:
        text = obj.decode("utf-8", "replace") if isinstance(obj, bytes) else obj
        return text[:PREVIEW_CHARS] + "…"
    if isinstance(obj, bytes):
        return obj.decode("utf-8", "replace")
    return copy.deepcopy(obj)


def dry_run(action: str, request: Any, *, one_way: bool = False, acknowledge_with: Optional[str] = None,
            **extra: Any) -> dict:
    out = {"dry_run": True, "action": action, "would_send": scrub(request),
           "to_execute": "call again with confirm=true"}
    if one_way:
        out["one_way"] = True
        out["to_execute"] = (f"this cannot be undone; call again with confirm=true and "
                             f"acknowledge={acknowledge_with!r}")
    out.update(extra)
    return out


def require_ack(one_way_target: str, acknowledge: Optional[str]) -> None:
    if acknowledge != one_way_target:
        raise ToolError(f"one-way change refused: pass acknowledge={one_way_target!r} (the exact target) "
                        "together with confirm=true")


def check_allowlist(allowlist, bucket: str) -> None:
    if bucket not in allowlist:
        raise ToolError(f"bucket {bucket!r} is not in this cluster's write allowlist "
                        f"({', '.join(allowlist) or 'empty'}); writes and deletes refused")

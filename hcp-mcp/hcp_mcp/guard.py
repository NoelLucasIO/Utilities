"""Safety helpers for mutating tools: dry-run previews and the namespace write allowlist."""
from __future__ import annotations

from typing import Any, Optional

from mcp.server.mcpserver.exceptions import ToolError

from .config import ClusterConfig

PREVIEW_CHARS = 2000


def dry_run(method: str, url: str, body: Optional[Any] = None, *, params: Optional[dict] = None,
            **extra: Any) -> dict:
    """What a mutating call would send. Credentials never appear: the Authorization header is
    shown redacted and passwords are passed by reference, never as tool arguments."""
    preview: Any = body
    if isinstance(body, (bytes, str)):
        text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
        preview = text[:PREVIEW_CHARS] + ("…" if len(text) > PREVIEW_CHARS else "")
    return {"dry_run": True,
            "would_send": {"method": method, "url": url, "headers": {"Authorization": "HCP <redacted>"},
                           **({"params": params} if params else {}), "body": preview},
            "to_execute": "call again with confirm=true", **extra}


def check_allowlist(cluster: ClusterConfig, namespace: str) -> None:
    if namespace not in cluster.write_allowlist:
        raise ToolError(f"namespace {namespace!r} is not in this cluster's write allowlist "
                        f"({', '.join(cluster.write_allowlist) or 'empty'}); writes and deletes refused")

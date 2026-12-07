"""Per-process state shared by the tools: settings, one client per cluster (MAPI, S3 or SSH,
depending on the profile), error mapping, call metrics and an audit line for every change."""
from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from typing import Any, Awaitable, Dict, Optional, Tuple

from mcp.server.mcpserver.exceptions import ToolError

from .config import ClusterConfig, Settings
from .latch import AuthLatched
from .mapi import MapiClient, MapiError
from .s3 import S3Client, S3Error
from .ssh import NodeRunner, SshError

audit = logging.getLogger("vsp1o_mcp.audit")


class Runtime:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._mapi: Dict[str, MapiClient] = {}
        self._s3: Dict[str, S3Client] = {}
        self._ssh: Dict[str, NodeRunner] = {}
        self.calls: Dict[Tuple[str, str], int] = defaultdict(int)
        self.seconds: Dict[str, float] = defaultdict(float)

    def cluster(self, name: Optional[str]) -> ClusterConfig:
        name = name or self.settings.default_cluster
        try:
            return self.settings.clusters[name]
        except KeyError:
            raise ToolError(f"unknown cluster {name!r}; configured: {', '.join(self.settings.clusters)}") from None

    def mapi(self, name: Optional[str]) -> MapiClient:
        c = self.cluster(name)
        if not c.has_mapi_login:
            raise ToolError(f"cluster {c.name!r} has no management API login configured for this profile")
        if c.name not in self._mapi:
            self._mapi[c.name] = MapiClient(c, state_dir=self.settings.state_dir)
        return self._mapi[c.name]

    def s3(self, name: Optional[str]) -> S3Client:
        c = self.cluster(name)
        if c.name not in self._s3:
            self._s3[c.name] = S3Client(c, state_dir=self.settings.state_dir)
        return self._s3[c.name]

    def ssh(self, name: Optional[str]) -> NodeRunner:
        c = self.cluster(name)
        if c.name not in self._ssh:
            self._ssh[c.name] = NodeRunner(c, state_dir=self.settings.state_dir)
        return self._ssh[c.name]

    def latched(self) -> Dict[str, bool]:
        out = {}
        for n, c in self.settings.clusters.items():
            if self.settings.profile == "data":
                out[n] = self.s3(n).latch.latched
            elif self.settings.profile == "ops":
                out[n] = self.ssh(n).latch.latched or (c.has_mapi_login and self.mapi(n).latch.latched)
            else:
                out[n] = self.mapi(n).latch.latched
        return out

    async def run(self, tool: str, coro: Awaitable[Any], *, mutating: bool = False,
                  cluster: str = "", target: str = "") -> Any:
        start = time.monotonic()
        outcome = "ok"
        try:
            return await coro
        except AuthLatched as exc:
            outcome = "auth_latched"
            raise ToolError(f"AUTH_LATCHED: {exc}") from None
        except (MapiError, S3Error, SshError) as exc:
            outcome = "upstream_error"
            raise ToolError(str(exc)) from None
        except ValueError as exc:
            outcome = "invalid"
            raise ToolError(str(exc)) from None
        except ToolError:
            outcome = "refused"
            raise
        except Exception as exc:  # noqa: BLE001
            outcome = "error"
            raise ToolError(f"{type(exc).__name__}: {str(exc)[:300]}") from None
        finally:
            self.calls[(tool, outcome)] += 1
            self.seconds[tool] += time.monotonic() - start
            if mutating:
                audit.info(json.dumps({"event": "change", "tool": tool, "cluster": cluster,
                                       "target": target, "outcome": outcome}))

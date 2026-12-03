"""Per-process state shared by the tools: settings, one HcpClient per cluster, error mapping,
call metrics and an audit log line for every mutating call."""
from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

import asyncio

from mcp.server.mcpserver.exceptions import ToolError

from .client import AuthLatched, HcpClient, HcpError
from .config import ClusterConfig, Settings

audit = logging.getLogger("hcp_mcp.audit")


class Runtime:
    def __init__(self, settings: Settings, *, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 state_dir: Optional[str] = None):
        self.settings = settings
        self._sleep = sleep
        self._state_dir = state_dir
        self._clients: Dict[str, HcpClient] = {}
        self.calls: Dict[Tuple[str, str], int] = defaultdict(int)
        self.seconds: Dict[str, float] = defaultdict(float)

    def cluster(self, name: Optional[str]) -> ClusterConfig:
        name = name or self.settings.default_cluster
        try:
            return self.settings.clusters[name]
        except KeyError:
            raise ToolError(f"unknown cluster {name!r}; configured: "
                            f"{', '.join(self.settings.clusters)}") from None

    def client(self, name: Optional[str]) -> HcpClient:
        c = self.cluster(name)
        if c.name not in self._clients:
            self._clients[c.name] = HcpClient(c, sleep=self._sleep, state_dir=self._state_dir)
        return self._clients[c.name]

    def latched(self) -> Dict[str, bool]:
        return {n: self.client(n).latched for n in self.settings.clusters}

    async def run(self, tool: str, coro: Awaitable[Any], *, mutating: bool = False,
                  cluster: str = "", target: str = "") -> Any:
        start = time.monotonic()
        outcome = "ok"
        try:
            return await coro
        except AuthLatched as exc:
            outcome = "auth_latched"
            raise ToolError(f"AUTH_LATCHED: {exc}") from None
        except HcpError as exc:
            outcome = "hcp_error"
            raise ToolError(str(exc)) from None
        except ValueError as exc:
            outcome = "invalid"
            raise ToolError(str(exc)) from None
        except ToolError:
            outcome = "refused"
            raise
        except Exception as exc:  # noqa: BLE001 - network failures after retries
            outcome = "error"
            raise ToolError(f"{type(exc).__name__}: could not complete the request to HCP") from None
        finally:
            self.calls[(tool, outcome)] += 1
            self.seconds[tool] += time.monotonic() - start
            if mutating:
                audit.info(json.dumps({"event": "mutation", "tool": tool, "cluster": cluster,
                                       "target": target, "outcome": outcome}))

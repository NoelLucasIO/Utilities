"""SSH runner for the ops profile.

Only argument lists built by this package are ever executed: there is no tool that takes a
command string. Host keys are trusted on first use and pinned in <state dir>/known_hosts-<cluster>
(strict afterwards). An authentication failure trips the latch.
"""
from __future__ import annotations

import asyncio
import os
import shlex
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

import asyncssh

from .config import ClusterConfig
from .latch import Latch

KUBECTL = ["/var/lib/rancher/rke2/bin/kubectl", "--kubeconfig", "/etc/rancher/rke2/rke2.yaml"]
MAX_OUTPUT = 32 * 1024 * 1024        # kubectl get pods -A -o json is ~6.5 MB on a 3.4 lab
CHANNELS_PER_HOST = 3                  # VSP One Object nodes set sshd MaxSessions 4 (3.4.1); a closing
                                       # session still counts for a moment, so stay one below it


@dataclass
class Result:
    node: str
    argv: List[str]
    rc: int
    stdout: str
    stderr: str


class SshError(Exception):
    pass


class NodeRunner:
    def __init__(self, cluster: ClusterConfig, *, state_dir: Optional[str] = None, connector=None):
        self.cluster = cluster
        self.latch = Latch(f"ssh-{cluster.name}", (cluster.name, cluster.ssh_user, cluster.ssh_key,
                                                  ",".join(cluster.nodes)), state_dir)
        self._known = os.path.join(state_dir, f"known_hosts-{cluster.name}") if state_dir else None
        self._conns: Dict[str, asyncssh.SSHClientConnection] = {}
        self._lock = asyncio.Lock()
        self._connector = connector or asyncssh.connect
        self._slots: Dict[str, asyncio.Semaphore] = {}

    def node(self, which: Optional[str] = None) -> str:
        nodes = self.cluster.nodes
        if which is None or which == "":
            return nodes[0]
        if which in nodes:
            return which
        if which.isdigit() and 1 <= int(which) <= len(nodes):
            return nodes[int(which) - 1]
        raise SshError(f"unknown node {which!r}; nodes: {', '.join(nodes)} (or 1..{len(nodes)})")

    async def _pin_host_key(self, host: str) -> Optional[str]:
        """Trust on first use: record the host key once, then insist on it."""
        if not self._known:
            return None
        known = asyncssh.read_known_hosts(self._known) if os.path.exists(self._known) else None
        if known is not None and known.match(host, "", None)[0]:
            return self._known
        key = await asyncssh.get_server_host_key(host, 22)
        if key is None:
            raise SshError(f"{host}: no host key offered")
        with open(self._known, "a", encoding="utf-8") as fh:
            fh.write(f"{host} {key.export_public_key().decode().strip()}\n")
        return self._known

    async def _conn(self, host: str) -> asyncssh.SSHClientConnection:
        if host in self._conns and not self._conns[host].is_closed():
            return self._conns[host]
        async with self._lock:
            if host in self._conns and not self._conns[host].is_closed():
                return self._conns[host]
            self.latch.check()
            known = await self._pin_host_key(host) if self._connector is asyncssh.connect else None
            try:
                conn = await self._connector(host, username=self.cluster.ssh_user,
                                             client_keys=[self.cluster.ssh_key], known_hosts=known,
                                             connect_timeout=15, keepalive_interval=30)
            except asyncssh.PermissionDenied:
                raise self.latch.trip(f"SSH key refused on {host}") from None
            except asyncssh.HostKeyNotVerifiable:
                raise SshError(f"{host}: host key changed since it was pinned in {self._known}; "
                               "if the node was rebuilt, remove its line there") from None
            except (OSError, asyncssh.Error) as exc:
                raise SshError(f"{host}: {type(exc).__name__}: {exc}") from None
            self._conns[host] = conn
            return conn

    async def run(self, argv: Sequence[str], node: Optional[str] = None, timeout: float = 120,
                  stdin: Optional[str] = None) -> Result:
        self.latch.check()
        host = self.node(node)
        conn = await self._conn(host)
        cmd = shlex.join(argv)
        slot = self._slots.setdefault(host, asyncio.Semaphore(CHANNELS_PER_HOST))
        try:
            async with slot:
                try:
                    proc = await asyncio.wait_for(conn.run(cmd, input=stdin, check=False), timeout)
                except asyncssh.ChannelOpenError:
                    await asyncio.sleep(1)          # one retry: a session that just ended may still count
                    proc = await asyncio.wait_for(conn.run(cmd, input=stdin, check=False), timeout)
        except asyncio.TimeoutError:
            raise SshError(f"{host}: timed out after {timeout:.0f}s: {argv[0]} ...") from None
        except asyncssh.ChannelOpenError as exc:
            raise SshError(f"{host}: the node refused another SSH session ({exc.reason})") from None
        except (OSError, asyncssh.Error) as exc:
            self._conns.pop(host, None)
            raise SshError(f"{host}: {type(exc).__name__}: {exc}") from None
        out = (proc.stdout or "")[:MAX_OUTPUT]
        err = (proc.stderr or "")[:20000]
        return Result(host, list(argv), proc.exit_status if proc.exit_status is not None else -1, out, err)

    async def kubectl(self, args: Sequence[str], node: Optional[str] = None, timeout: float = 120) -> Result:
        return await self.run(KUBECTL + list(args), node=node, timeout=timeout)

    async def close(self) -> None:
        for c in self._conns.values():
            c.close()
        self._conns.clear()

    def reset_latch(self) -> None:
        self.latch.reset()

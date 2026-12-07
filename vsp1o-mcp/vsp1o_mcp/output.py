"""Output formats for listings and reports, and redaction for publishable output."""
from __future__ import annotations

import csv
import io
import re
from typing import Any, Dict, Iterable, List, Literal, Union

from .config import ClusterConfig

Format = Literal["json", "markdown", "csv"]


def _columns(rows: List[dict]) -> List[str]:
    cols: List[str] = []
    for row in rows:
        for k in row:
            if k not in cols:
                cols.append(k)
    return cols


def render(rows: List[dict], fmt: Format) -> Union[str, List[dict]]:
    if fmt == "json":
        return rows
    if not rows:
        return "(no rows)"
    cols = _columns(rows)
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
        return buf.getvalue()
    if fmt == "markdown":
        def cell(v: Any) -> str:
            return "" if v is None else str(v).replace("|", "\\|").replace("\n", " ")
        lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
        lines += ["| " + " | ".join(cell(r.get(c)) for c in cols) + " |" for r in rows]
        return "\n".join(lines)
    raise ValueError(f"unknown format {fmt!r}")


_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_URL_HOST = re.compile(r"(?<=://)([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
_VERSION_KEY = re.compile(r"version", re.I)
# Fields whose values are host or cluster names even without a URL around them.
_HOST_KEY = re.compile(r"(cluster_?name|host_?names?|hostname|host|fqdn|system_?name|domain)$", re.I)
_FQDN = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")


class Redactor:
    """Replaces the cluster domain, IPv4 addresses, and bucket/user/component names with stable
    placeholders (first-seen numbering), anywhere inside strings, dicts and lists."""

    def __init__(self, names: Dict[str, str]):
        # names: literal -> kind ("domain", "tenant", "namespace", "user")
        self._kinds = names
        self._map: Dict[str, str] = {}
        self._counters: Dict[str, int] = {}
        literals = sorted((n for n in names if n), key=len, reverse=True)
        self._names = (re.compile(r"(?<![\w-])(" + "|".join(map(re.escape, literals)) + r")(?![\w-])")
                       if literals else None)

    @classmethod
    def for_cluster(cls, cluster: ClusterConfig, buckets: Iterable[str] = (), users: Iterable[str] = (),
                    components: Iterable[str] = ()) -> "Redactor":
        """Cluster access domain -> cluster-A; buckets, users and storage component labels ->
        bucket-N, user-N, component-N; IPs and other host names as in hcp-mcp."""
        names: Dict[str, str] = {cluster.access_domain: "domain"}
        for kind, values in (("bucket", buckets), ("user", users), ("component", components)):
            for v in values:
                if v:
                    names.setdefault(v, kind)
        return cls(names)

    def _placeholder(self, literal: str, kind: str) -> str:
        if literal not in self._map:
            if kind == "domain":
                self._map[literal] = "cluster-A"
            else:
                self._counters[kind] = self._counters.get(kind, 0) + 1
                n = self._counters[kind]
                self._map[literal] = f"10.0.0.{n}" if kind == "ip" else f"{kind}-{n}"
        return self._map[literal]

    def _text(self, s: str, ips: bool = True) -> str:
        if self._names is not None:
            s = self._names.sub(lambda m: self._placeholder(m.group(1), self._kinds[m.group(1)]), s)
        # Any other host in a URL (a replication peer, say) becomes host-N.
        s = _URL_HOST.sub(lambda m: m.group(1) if "cluster-A" in m.group(1) or _IPV4.fullmatch(m.group(1))
                          else self._placeholder(m.group(1).lower(), "host"), s)
        return _IPV4.sub(lambda m: self._placeholder(m.group(0), "ip"), s) if ips else s

    def redact(self, obj: Any, _key: str = "") -> Any:
        """Values only: dict keys are field names and stay as they are. Values of *version*
        fields keep dotted numbers (a version like 3.4.1.69 is not an IP)."""
        if isinstance(obj, str):
            out = self._text(obj, ips=not _VERSION_KEY.search(_key))
            if (_HOST_KEY.search(_key) and _FQDN.match(out) and "cluster-A" not in out
                    and not _IPV4.fullmatch(out) and not out.startswith("10.0.0.")):
                out = self._placeholder(out.lower(), "host")
            return out
        if isinstance(obj, dict):
            return {k: self.redact(v, k if isinstance(k, str) else "") for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.redact(v, _key) for v in obj]
        return obj

"""Settings for one hcp-mcp process (one profile: data or admin).

Process environment:
  HCP_MCP_PROFILE        data | admin
  HCP_MCP_TOKEN          bearer token clients must send
  HCP_MCP_BIND           default 127.0.0.1
  HCP_MCP_PORT           default 8711 (data) / 8712 (admin)
  HCP_MCP_ALLOWED_HOSTS  comma list of Host headers to accept (the published FQDN)
  HCP_MCP_CLUSTERS       comma list of cluster names, default "lab"
  HCP_MCP_<NAME>_ENV     path to that cluster's credential file for this profile

Credential file (see hcp.env.example): HCP_DOMAIN, HCP_USER, HCP_PASSWORD, HCP_HASH,
optional HCP_CA_FILE (PEM bundle to trust, e.g. a private CA), and for the data profile HCP_TENANT plus optional HCP_WRITE_ALLOWLIST (default "dev").
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Dict, Literal, Mapping, Optional, Tuple

DEFAULT_PORTS = {"data": 8711, "admin": 8712}
_COMMENT = re.compile(r"\s+#")


def parse_env_file(path: str) -> Dict[str, str]:
    """NAME=value lines. '#' starts a comment only at line start or after whitespace,
    so passwords may contain '#'. A value wrapped in matching quotes is taken verbatim (spaces and
' #' included); anything after the closing quote must be empty or a comment."""
    out: Dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.lstrip()
            q = value[:1]
            end = value.find(q, 1) if q in ("'", '"') else -1
            rest = value[end + 1:] if end > 0 else ""
            if end > 0 and (not rest.strip() or _COMMENT.match(rest)):
                value = value[1:end]          # quoted: kept verbatim, spaces and '#' included
            else:
                value = _COMMENT.split(value, maxsplit=1)[0].strip()
            out[key.strip()] = value
    return out


@dataclass(frozen=True)
class ClusterConfig:
    name: str
    domain: str
    user: str
    password: str = field(repr=False)
    hash: Literal["sha256", "md5"]
    tenant: Optional[str]
    write_allowlist: Tuple[str, ...]
    verify_tls: bool = True
    ca_file: Optional[str] = None


@dataclass(frozen=True)
class Settings:
    profile: Literal["data", "admin"]
    token: str = field(repr=False)
    bind: str
    port: int
    allowed_hosts: Tuple[str, ...]
    clusters: Dict[str, ClusterConfig]
    default_cluster: str = "lab"


def _csv(value: Optional[str]) -> Tuple[str, ...]:
    return tuple(v.strip() for v in (value or "").split(",") if v.strip())


def _cluster(name: str, path: str, profile: str) -> ClusterConfig:
    env = parse_env_file(path)
    missing = [k for k in ("HCP_DOMAIN", "HCP_USER", "HCP_PASSWORD", "HCP_HASH") if not env.get(k)]
    if profile == "data" and not env.get("HCP_TENANT"):
        missing.append("HCP_TENANT")
    if missing:
        raise ValueError(f"cluster {name!r}: missing {', '.join(missing)} in its env file")
    ca_file = env.get("HCP_CA_FILE") or None
    if ca_file and not os.path.isfile(ca_file):
        raise ValueError(f"cluster {name!r}: HCP_CA_FILE {ca_file!r} does not exist")
    hash_ = env["HCP_HASH"].lower()
    if hash_ not in ("sha256", "md5"):
        raise ValueError(f"cluster {name!r}: HCP_HASH must be sha256 or md5")
    return ClusterConfig(
        name=name, domain=env["HCP_DOMAIN"], user=env["HCP_USER"], password=env["HCP_PASSWORD"],
        hash=hash_,  # type: ignore[arg-type]
        tenant=env.get("HCP_TENANT") if profile == "data" else None,
        write_allowlist=_csv(env.get("HCP_WRITE_ALLOWLIST", "dev")) if profile == "data" else (),
        verify_tls=env.get("HCP_VERIFY_TLS", "true").lower() not in ("0", "false", "no"),
        ca_file=ca_file,
    )


def load_settings(environ: Mapping[str, str]) -> Settings:
    profile = environ.get("HCP_MCP_PROFILE", "")
    if profile not in DEFAULT_PORTS:
        raise ValueError("HCP_MCP_PROFILE must be data or admin")
    token = environ.get("HCP_MCP_TOKEN", "")
    if not token:
        raise ValueError("HCP_MCP_TOKEN is required")
    names = _csv(environ.get("HCP_MCP_CLUSTERS", "lab")) or ("lab",)
    clusters = {}
    for name in names:
        path = environ.get(f"HCP_MCP_{name.upper()}_ENV")
        if not path:
            raise ValueError(f"HCP_MCP_{name.upper()}_ENV is not set")
        clusters[name] = _cluster(name, path, profile)
    return Settings(
        profile=profile,  # type: ignore[arg-type]
        token=token,
        bind=environ.get("HCP_MCP_BIND", "127.0.0.1"),
        port=int(environ.get("HCP_MCP_PORT", DEFAULT_PORTS[profile])),
        allowed_hosts=_csv(environ.get("HCP_MCP_ALLOWED_HOSTS")),
        clusters=clusters,
        default_cluster=names[0],
    )

"""Settings for one vsp1o-mcp process (one profile: admin, data or ops).

Process environment:
  VSP1O_MCP_PROFILE        admin | data | ops
  VSP1O_MCP_TOKEN          bearer token clients must send
  VSP1O_MCP_BIND           default 127.0.0.1
  VSP1O_MCP_PORT           default 8721 (admin) / 8722 (data) / 8723 (ops)
  VSP1O_MCP_ALLOWED_HOSTS  comma list of Host headers to accept (the published FQDN)
  VSP1O_MCP_CLUSTERS       comma list of cluster names, default "lab"
  VSP1O_MCP_<NAME>_ENV     path to that cluster's credential file for this profile
  VSP1O_MCP_STATE_DIR      writable directory: auth latches, SSH known_hosts

Credential file (see vsp1o.env.example). Every profile:
  VSP1O_ACCESS_DOMAIN      e.g. vsp1o.example.com (admin.<region>.<domain>, s3.<region>.<domain>)
  VSP1O_REGION             e.g. r1
  VSP1O_CA_FILE            optional PEM bundle to trust (a private CA)
  VSP1O_VERIFY_TLS         default true
admin (and ops, optionally, for component states in the health report):
  VSP1O_CLIENT_ID + VSP1O_CLIENT_SECRET      Keycloak confidential client, Client Credentials (preferred)
  or VSP1O_USER + VSP1O_PASSWORD (+ VSP1O_CLIENT_SECRET of vsp-object-client)   password grant
data:
  VSP1O_S3_ACCESS_KEY, VSP1O_S3_SECRET_KEY, VSP1O_WRITE_ALLOWLIST (default mcp-scratch)
ops:
  VSP1O_NODES              comma list of node addresses (node 1 first)
  VSP1O_SSH_KEY            path of the private key for root on the nodes (never in the repo)
  VSP1O_SSH_USER           default root
  VSP1O_LAB                true allows lab-only fixes (Istio CPU patch)
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Dict, Literal, Mapping, Optional, Tuple

PROFILES = ("admin", "data", "ops")
DEFAULT_PORTS = {"admin": 8721, "data": 8722, "ops": 8723}
_COMMENT = re.compile(r"\s+#")
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
_FQDN = re.compile(r"^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$")
_REGION = re.compile(r"^(?!-)[A-Za-z0-9-]{1,30}(?<!-)$")


def parse_env_file(path: str) -> Dict[str, str]:
    """NAME=value lines. '#' starts a comment only at line start or after whitespace, so secrets
    may contain '#'. A value wrapped in matching quotes is taken verbatim."""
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
                value = value[1:end]
            else:
                value = _COMMENT.split(value, maxsplit=1)[0].strip()
            out[key.strip()] = value
    return out


def _csv(value: Optional[str]) -> Tuple[str, ...]:
    return tuple(v.strip() for v in (value or "").split(",") if v.strip())


def _bool(value: Optional[str], default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


@dataclass(frozen=True)
class ClusterConfig:
    name: str
    access_domain: str
    region: str
    verify_tls: bool = True
    ca_file: Optional[str] = None
    # admin login (either client credentials or password grant)
    client_id: Optional[str] = None
    client_secret: Optional[str] = field(default=None, repr=False)
    user: Optional[str] = None
    password: Optional[str] = field(default=None, repr=False)
    # data
    s3_access_key: Optional[str] = field(default=None, repr=False)
    s3_secret_key: Optional[str] = field(default=None, repr=False)
    write_allowlist: Tuple[str, ...] = ()
    # ops
    nodes: Tuple[str, ...] = ()
    ssh_key: Optional[str] = None
    ssh_user: str = "root"
    lab: bool = False

    @property
    def mapi_base(self) -> str:
        return f"https://admin.{self.region}.{self.access_domain}/mapi"

    @property
    def token_url(self) -> str:
        return (f"https://admin.gms.{self.access_domain}/ui/auth/realms/vsp-object"
                "/protocol/openid-connect/token")

    @property
    def s3_endpoint(self) -> str:
        return f"https://s3.{self.region}.{self.access_domain}"

    @property
    def has_mapi_login(self) -> bool:
        return bool(self.client_secret and (self.client_id or (self.user and self.password)))

    @property
    def login_kind(self) -> str:
        return "password" if (self.user and self.password) else "client_credentials"


@dataclass(frozen=True)
class Settings:
    profile: Literal["admin", "data", "ops"]
    token: str = field(repr=False)
    bind: str
    port: int
    allowed_hosts: Tuple[str, ...]
    clusters: Dict[str, ClusterConfig]
    default_cluster: str = "lab"
    state_dir: Optional[str] = None


def _cluster(name: str, path: str, profile: str) -> ClusterConfig:
    env = parse_env_file(path)
    domain = env.get("VSP1O_ACCESS_DOMAIN", "").lower()
    region = env.get("VSP1O_REGION", "")
    problems = []
    if not _FQDN.match(domain):
        problems.append("VSP1O_ACCESS_DOMAIN (a lowercase DNS name)")
    if not _REGION.match(region):
        problems.append("VSP1O_REGION (1-30 letters, digits, dashes)")
    ca_file = env.get("VSP1O_CA_FILE") or None
    if ca_file and not os.path.isfile(ca_file):
        problems.append(f"VSP1O_CA_FILE {ca_file!r} (no such file)")
    user, password = env.get("VSP1O_USER") or None, env.get("VSP1O_PASSWORD") or None
    client_id = env.get("VSP1O_CLIENT_ID") or None
    client_secret = env.get("VSP1O_CLIENT_SECRET") or None
    if bool(user) != bool(password):
        problems.append("both VSP1O_USER and VSP1O_PASSWORD (or neither)")
    if user and not client_id:
        client_id = "vsp-object-client"          # the product's own client, for the password grant
    if profile == "admin" and not (client_secret and client_id):
        problems.append("VSP1O_CLIENT_ID + VSP1O_CLIENT_SECRET (or VSP1O_USER + VSP1O_PASSWORD + "
                        "VSP1O_CLIENT_SECRET)")
    ak, sk = env.get("VSP1O_S3_ACCESS_KEY") or None, env.get("VSP1O_S3_SECRET_KEY") or None
    if profile == "data" and not (ak and sk):
        problems.append("VSP1O_S3_ACCESS_KEY and VSP1O_S3_SECRET_KEY")
    nodes = _csv(env.get("VSP1O_NODES"))
    ssh_key = env.get("VSP1O_SSH_KEY") or None
    if profile == "ops":
        if not nodes:
            problems.append("VSP1O_NODES")
        if not ssh_key or not os.path.isfile(ssh_key):
            problems.append("VSP1O_SSH_KEY (path of an existing private key file)")
    if problems:
        raise ValueError(f"cluster {name!r} ({path}): set " + "; ".join(problems))
    return ClusterConfig(
        name=name, access_domain=domain, region=region,
        verify_tls=_bool(env.get("VSP1O_VERIFY_TLS"), True), ca_file=ca_file,
        client_id=client_id, client_secret=client_secret, user=user, password=password,
        s3_access_key=ak if profile == "data" else None,
        s3_secret_key=sk if profile == "data" else None,
        write_allowlist=_csv(env.get("VSP1O_WRITE_ALLOWLIST", "mcp-scratch")) if profile == "data" else (),
        nodes=nodes if profile == "ops" else (),
        ssh_key=ssh_key if profile == "ops" else None,
        ssh_user=env.get("VSP1O_SSH_USER", "root") or "root",
        lab=_bool(env.get("VSP1O_LAB"), False),
    )


def load_settings(environ: Mapping[str, str]) -> Settings:
    profile = environ.get("VSP1O_MCP_PROFILE", "")
    if profile not in PROFILES:
        raise ValueError("VSP1O_MCP_PROFILE must be admin, data or ops")
    token = environ.get("VSP1O_MCP_TOKEN", "")
    if len(token) < 16:
        raise ValueError("VSP1O_MCP_TOKEN is required (16+ characters)")
    names = _csv(environ.get("VSP1O_MCP_CLUSTERS", "lab")) or ("lab",)
    clusters = {}
    for name in names:
        if not _NAME.match(name):
            raise ValueError(f"cluster name {name!r}: lowercase letters, digits, dashes")
        path = environ.get(f"VSP1O_MCP_{name.upper().replace('-', '_')}_ENV")
        if not path:
            raise ValueError(f"VSP1O_MCP_{name.upper().replace('-', '_')}_ENV is not set")
        clusters[name] = _cluster(name, path, profile)
    state_dir = environ.get("VSP1O_MCP_STATE_DIR") or None
    if state_dir:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
    return Settings(
        profile=profile,  # type: ignore[arg-type]
        token=token,
        bind=environ.get("VSP1O_MCP_BIND", "127.0.0.1"),
        port=int(environ.get("VSP1O_MCP_PORT", DEFAULT_PORTS[profile])),
        allowed_hosts=_csv(environ.get("VSP1O_MCP_ALLOWED_HOSTS")),
        clusters=clusters,
        default_cluster=names[0],
        state_dir=state_dir,
    )

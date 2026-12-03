# hcp-mcp

An [MCP](https://modelcontextprotocol.io) server that gives Claude (or any MCP client) safe
access to Hitachi Content Platform (HCP). One codebase runs as two separate servers, each with
its own HCP account, so a data session can never use admin rights:

| Profile | HCP account | Tools |
|---|---|---|
| **data** | tenant user | `ping`, `list_namespaces`, `list_objects`, `stat_object`, `get_object`, `list_annotations`, `get_annotation`, `mqe_object_query`, `mqe_operation_query`, `put_object`, `put_annotation`, `delete_object` |
| **admin** | system user | `ping`, `cluster_info`, `node_health`, `list_tenants`, `get_tenant`, `list_namespaces`, `get_namespace`, `replication_status`, `chargeback_report`, `capacity_report`, `create_tenant`, `create_namespace`, `update_quota`, `reset_auth_latch` |

## Safety

- **Dry run first.** Every tool that changes something returns exactly what it would send
  (method, URL, body, with credentials redacted) unless called with `confirm=true`.
- **Lockout-safe login.** HCP disables an account after a few failed logins (5 by default). The
  server never retries an authentication failure: the first one stops all requests from that
  profile (`AUTH_LATCHED`). Until a login has succeeded, requests go one at a time, so parallel
  tool calls can't each spend an attempt. With `HCP_MCP_STATE_DIR` set, the latch survives
  restarts: only a changed credential (or a confirmed `reset_auth_latch` on the admin profile)
  clears it. It doesn't log in at startup or on `/health`.
- **Write allowlist.** The data profile writes and deletes only in namespaces listed in
  `HCP_WRITE_ALLOWLIST`.
- **Passwords never in tool arguments or logs.** `create_tenant` takes the initial admin password
  from a server environment variable whose name starts with `HCP_MCP_TENANT_PW_`, and forces a
  change at first login. Request URLs are not logged.
- **Names are checked.** Tenant and namespace names become part of host names, so anything but
  letters, digits and hyphens is refused, and no request leaves the cluster's domain.
- **Redaction for publishing.** Listing and report tools take `redact=true`, which replaces the
  cluster domain, IP addresses, and tenant, namespace and user names with stable placeholders
  (`cluster-A`, `10.0.0.1`, `tenant-1`, ...). `format=markdown|csv` gives tables.

## Requirements

- HCP with the namespaces' REST interface and, for searches, the Metadata Query API enabled
  (tenant and namespace search on, indexing on). Tested against HCP 10.1.
- A tenant user (data) and/or a system user with Monitor, Administrator and Security roles
  (admin). System users can see and manage a tenant's namespaces only if the tenant allows
  system-level administration.
- Python 3.10+ or Podman.

## Run it

Make a credential file per profile (mode 600) from [hcp.env.example](hcp.env.example).
`HCP_HASH` must match the account's password hash scheme (`sha256` is available from HCP 10.1;
older accounts use `md5`). A `#` starts a comment only at the start of a line or after a space,
so passwords may contain `#`.

```bash
podman build -t hcp-mcp .
podman run -d --name hcp-mcp-data --network host -v hcp-mcp-data-state:/var/lib/hcp-mcp:U \
  -e HCP_MCP_STATE_DIR=/var/lib/hcp-mcp \
  -e HCP_MCP_PROFILE=data -e HCP_MCP_TOKEN="$(cat data.token)" \
  -e HCP_MCP_LAB_ENV=/run/hcp.env -v ./data.env:/run/hcp.env:ro,Z hcp-mcp
```

Or without a container: `pip install -r requirements.txt` then
`HCP_MCP_PROFILE=data HCP_MCP_TOKEN=... HCP_MCP_LAB_ENV=./data.env python3 -m hcp_mcp`.

| Variable | Default | Meaning |
|---|---|---|
| `HCP_MCP_PROFILE` | (required) | `data` or `admin` |
| `HCP_MCP_TOKEN` | (required) | Bearer token clients send |
| `HCP_MCP_BIND` / `HCP_MCP_PORT` | `127.0.0.1` / `8711` data, `8712` admin | Listen address |
| `HCP_MCP_ALLOWED_HOSTS` | (none) | Published host name(s), for DNS-rebinding protection behind a proxy |
| `HCP_MCP_CLUSTERS` | `lab` | Comma list of cluster names; each needs `HCP_MCP_<NAME>_ENV`, the path to its credential file. The first is the default; every tool takes `cluster=` to pick another (e.g. `HCP_MCP_CLUSTERS=hcp01,hcp02`). Each cluster has its own login latch |
| `HCP_MCP_STATE_DIR` | (none) | Writable directory where the auth latch is kept across restarts (recommended) |
| `HCP_MCP_TENANT_PW_*` | (none) | Initial tenant-admin passwords that `create_tenant` may reference (admin profile) |

Endpoints: `/mcp` (streamable HTTP, bearer token), `/metrics` (Prometheus; its bearer token is
`sha256("<token>:metrics")` in hex, so a scraper's copy can't call tools), `/health` (open; no
HCP call). Put it behind a TLS reverse proxy; it speaks plain HTTP.

Connect a client, e.g. Claude Code:
`claude mcp add --transport http hcp-data https://hcp-mcp.example.com/mcp --header "Authorization: Bearer <token>"`.

My lab deployment (Ansible/AAP, rootless Quadlets behind Nginx Proxy Manager) is in
[ansible-homelab/hcp-mcp](https://github.com/NoelLucasIO/ansible-homelab/tree/main/hcp-mcp).

## Notes from testing against HCP 10.1

- Metadata queries: name matching goes through `objectPath` (`utf8Name` rejects a leading
  wildcard); custom-metadata element search only matches single-word values; new objects take
  minutes to be indexed; operation queries leave out roughly the last two minutes; the
  `disposition` transaction type is rejected.
- MAPI: a wrong password comes back as a bare HTTP 403 with no `X-HCP-*` headers, so the server
  treats any 403 without an error message as a failed login. There is no cluster-capacity call
  (`/storage`, `/system` and `/nodes` are 404), so `cluster_info` sums the tenants, and
  `/nodes/statistics` returns an empty node list (`node_health` says so; use the SMC for node health).
- Replication: a link fetched with `?verbose=true` adds `status`, `statusMessage`, `suspended` and
  live `statistics` (up to date as of, objects/bytes pending each way, errors);
  `/services/replication/links/<name>/content` lists the tenants it carries. `replication_status`
  turns these into per-link health and warnings. An idle active-active link normally sits a few
  minutes behind, so lag only warns past `max_lag_minutes` (default 30). Active-active replicates
  metadata first and pulls object data lazily (or on a read at the other side), so data shows up
  as "pending remote" for a while. Replacing either cluster's SSL certificate breaks link
  discovery until the new certificate is re-exchanged with the partner.
- Object HEAD: `X-HCP-Custom-Metadata` (hyphenated) and an epoch `X-HCP-IngestTime`; `stat_object`
  reports the time in ISO 8601 UTC.

## Tested against

HCP 10.1.1.14, two single-node clusters with an active-active replication link (one behind an
Ivanti vTM, one direct; private-CA certificates), 2026-12-03:

| Profile | Verified live |
|---|---|
| data | `ping`, `list_objects`, `mqe_object_query` (namespace, size, sort, table output), `put_object` dry run then confirm, `stat_object`, `delete_object` dry run then confirm |
| admin | `ping`, `list_tenants`, `list_namespaces`, `capacity_report` (markdown, redacted), `create_namespace` dry run (with the system-administration pre-check), `replication_status` (link health) |
| both clusters | the same tools with `cluster=`; a second tenant on one cluster as its own data entry; writes on each side seen on the other |

Found and fixed while testing: HCP rejects a bare `*` query; a tenant user's `/proc` namespace
listing returns a bare 403 (same as a wrong password, so the lockout guard treats bare 403s after a
good login as refusals, latching on two in a row); replication link names can contain spaces; a
private CA needs `HCP_CA_FILE`. HCP 10.1 can't use an EC certificate for itself (RSA only).

## Development

```bash
pip install -r requirements-dev.txt
pytest
```

The image is reproducible: the base image is pinned by digest in the `Containerfile`, and
`constraints.txt` locks every installed package (direct and transitive). After changing
`requirements.txt`, build once, run `pip freeze` inside the image, and refresh `constraints.txt`;
bump the base digest deliberately (and the same pin in the lab deployment).

Design and implementation plan: [docs/](docs/).

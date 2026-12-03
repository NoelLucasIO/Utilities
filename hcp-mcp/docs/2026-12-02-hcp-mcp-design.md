# HCP MCP Server — Design

Date: 2026-12-02 · Status: FOR APPROVAL · Working name: `hcp-mcp`

## 1. Intent

Give Claude first-class, safe access to Hitachi Content Platform so the operator can:

1. **Explore and search data** — browse namespaces/objects, read system + custom metadata, run MQE object and operation queries.
2. **Do admin and health work** — cluster/node health, tenant and namespace inspection, **tenant/namespace creation**, quota changes, and **quota/capacity analysis reporting** (usage vs quota, growth, days-to-full).
3. **Produce content for <site>** — structured, publication-ready outputs (tables, CSV, Markdown) from the above, safe to publish.

Why: eliminate the copy-paste loop of curl/MAPI output into chat, and make HCP a tool Claude can reason over directly — the same pattern as Cairn.

## 2. Goals / Non-goals / Anti-goals

**Goals**
- Two privilege-separated MCP endpoints from one codebase: `hcp-data` (tenant credential) and `hcp-admin` (system credential).
- Read tools work freely; every mutating tool requires `confirm=true` and returns a dry-run preview when `confirm` is absent/false.
- Never trip HCP's 5-failed-login lockout.
- Server code is standalone and usable without the lab automation: it lives in `Utilities/hcp-mcp/`. The lab deploys it the same way as the rest of the lab: rootless quadlet on the host, Ansible role in `ansible-homelab/hcp-mcp/`, launched from AAP.
- Output Claude can turn directly into reports/articles.

**Non-goals (v1)**
- No GUI. No replacement for HCP System/Tenant Management Console.
- No bulk data migration / large-object transfer (preview and metadata only; size-capped reads).
- No replication link *creation* or failover actions (read-only replication status only).
- No HCP for Cloud Scale / VSP One Object support in v1 (design keeps a client layer so they can be added).

**Anti-goals (failure even if it "works")**
- Admin credential reachable from the data endpoint, or vice versa.
- Any retry loop on authentication failure (account lockout).
- Credentials appearing in tool output, logs, Loki, or the repo.
- Internal hostnames/IPs leaking into content intended for <site>.
- A destructive call executing without an explicit confirm.

## 3. Constraints (known facts)

- Lab HCP **v10.1.1.14**, cluster domain `<hcp-domain>`, `hcp01` and `*.<hcp-domain>` resolve to the vTM VIP (NIOS authoritative zone).
- MQE enabled (metadata query API + indexing + custom metadata indexing).
- Data account: a dedicated tenant, user the data user, full permissions on namespace `dev`; password stored in `~/.config/hcp-mqe/lab.env`. Account uses **SHA-256** password hash scheme (not MD5 default).
- Accounts lock after **5 failed logins**.
- Lab conventions: Fedora Server 45 host, rootless podman quadlets, `Network=host`, NPM in front with LAN-only access list, secrets via AAP credentials, server code in `Utilities`, deployment in `ansible-homelab`, the operator commits/signs everything himself.
- Existing observability: Prometheus/Grafana/Loki on the host; Project Pulse (HCP CVS Prometheus monitor) as prior art for HCP health metrics.

## 4. Approaches considered

| | Approach | Trade-off | Decision |
|---|---|---|---|
| **A** | One package, two endpoints (`hcp-data`, `hcp-admin`), separate credentials, confirm-gated writes | Slightly more config than one endpoint | **Chosen** — privilege separation; a lockout on one account doesn't take out the other |
| B | One server, one combined credential | Simplest; but one account holds data + system admin; single lockout blast radius | Rejected |
| C | Generic S3 MCP + thin MAPI wrapper | Fastest; loses MQE, HCP auth/lockout handling, chargeback | Rejected |

## 5. Architecture

```
Claude (Desktop/claude.ai) ──MCP streamable HTTP──► NPM (LAN-only, TLS *.<domain>)
                                                     ├─► hcp-mcp-data  :8711  (tenant cred)
                                                     └─► hcp-mcp-admin :8712  (system cred)
hcp-mcp-data  ──HTTPS──► <tenant>.<hcp-domain>  (REST /rest, HS3, MQE /query)
hcp-mcp-admin ──HTTPS──► admin.<hcp-domain>:9090 (MAPI /mapi), tenant MAPI as needed
```

- **Language/runtime:** Python 3 (Fedora 45 system Python in a UBI/Fedora-minimal image), official `mcp` Python SDK (FastMCP), `httpx` for REST/MAPI/MQE, `boto3` only if HS3-specific operations are needed (REST covers v1).
- **One image, two quadlets:** same container image; `HCP_MCP_PROFILE=data|admin` selects which tool set registers. A profile physically cannot load the other profile's tools or credential file.
- **Transport:** streamable HTTP. Hostnames `hcp-mcp.<domain>` (data) and `hcp-mcp-admin.<domain>` (admin) via NPM, LAN-only access list, plus a per-endpoint bearer token (AAP credential) checked by the server.
- **Config:** env file per profile, mode 0600, rendered by Ansible from AAP credential ("HCP MCP secrets"). Multi-cluster-ready config shape (`clusters: {lab: {...}}`) but v1 ships with `lab` only.

### 5.1 Auth & lockout guard
- HCP auth header: `Authorization: HCP base64(user):hexdigest(password)`, digest per account hash scheme (`hash: sha256|md5` in config). **Verified 2026-12-02** against the lab: SHA-256 form (lowercase hex) returned HTTP 200 on an MQE POST through the vTM 443 VIP, which passes the header through unchanged. MD5 (the only form in the public API reference) fails for SHA-256 accounts — that mistake is what locked the data user the first time. SHA-256 hashing is available from HCP 10.1.
- Admin account: same header against MAPI (`:9090`). **Verified 2026-12-02**: the system user (SHA-256) → `GET /mapi/tenants` HTTP 200 through `admin.<hcp-domain>:9090`.
- **Config parsing rule (learned the hard way):** a `#` starts a comment only at line start or after whitespace; passwords may contain `#`. The first admin attempt failed because a naive parser truncated a password at `#`. Unit test required.
- **Lockout latch:** first 401/403 that HCP reports as an authentication failure sets a per-profile latch. All subsequent tool calls return `AUTH_LATCHED` without contacting HCP until the service restarts or `reset_auth_latch` (admin-confirmed) is called. Zero automatic retries on auth errors.
- Startup does **not** probe credentials automatically (avoids restart loops burning attempts); a `whoami`/`ping` tool does a single explicit check.
- Non-auth transient errors (5xx, timeouts): bounded retry (max 2, backoff) — never for 401/403.

### 5.2 Safety for writes
- Every mutating tool: `confirm: bool = False`. With `confirm=false` → returns the exact MAPI/REST request that *would* be sent (method, path, body, credential profile redacted) plus validation results. With `confirm=true` → executes and returns result.
- Data-profile deletes restricted to namespaces in an allowlist (`dev` in v1).
- All mutating calls logged (JSON to journald → Alloy → Loki) with tool name, target, outcome; never credentials.

## 5.3 Prior art reused

`hcp-mqe-search` (NoelLucasIO/Utilities, tested against HCP 10.1 on 2026-12-02) already proved the MQE details the data endpoint relies on:
- Object query: `POST https://<tenant>.<domain>/query`, JSON body; namespace goes in the query as `namespace:"<ns>.<tenant>"`; ranges `size:[a TO b]`, dates `ingestTimeString:[.. TO ..]`, name/path fields `utf8Name` / `objectPath`, `+`/`-` required/excluded.
- Custom metadata: plain-text search is reliable; element form (`el.value.el`) only matches single-word values — `mqe_object_query` warns the same way.
- Indexing lag: new objects take minutes to appear; tool output notes this when a query returns 0 on a recently written path.
The MQE query builder and response parsing are ported from that script rather than rewritten.

## 6. Tool surface

### 6.1 `hcp-data` (a dedicated tenant)
| Tool | Purpose |
|---|---|
| `ping` | Single authenticated call; reports reachability, tenant, account |
| `list_namespaces` | Namespaces visible to the account |
| `list_objects(namespace, path, prefix, limit, cursor)` | Directory listing via REST |
| `stat_object(namespace, path)` | System metadata: size, hash, retention, hold, shred, index, versions, ingest time |
| `get_object(namespace, path, max_bytes=256KiB)` | Text preview; binary returns metadata + hash only |
| `list_annotations` / `get_annotation(namespace, path, name)` | Custom metadata |
| `mqe_object_query(query, fields, sort, count, cursor)` | MQE object query (index-backed) |
| `mqe_operation_query(namespaces, start, end, transactions, count, cursor)` | MQE operation query (create/delete/dispose/prune history) |
| `put_object` / `put_annotation` *(confirm)* | Write test data / annotations into allowlisted namespaces |
| `delete_object` *(confirm)* | Allowlisted namespaces only |

### 6.2 `hcp-admin` (system account)
**Read**
| Tool | Purpose |
|---|---|
| `ping` | As above, MAPI |
| `cluster_info` | Version, capacity totals, node count |
| `node_health` | Per-node status from MAPI; optionally enrich from Prometheus (Pulse metrics) if configured |
| `list_tenants` / `get_tenant` | Settings, quota, MQE/search enablement |
| `list_namespaces(tenant)` / `get_namespace` | Quota, usage, retention, versioning, replication flag, search/index settings |
| `replication_status` | Links and backlog (read-only) |
| `chargeback_report(tenant, namespace?, start, end, granularity)` | Raw MAPI chargeback data |
| `capacity_report(scope, period)` | **Computed**: used vs hard quota per tenant/namespace, % used, growth rate from chargeback series, linear days-to-soft/hard-quota projection, top-N consumers; returns table + CSV |

**Write (confirm-gated)**
| Tool | Purpose |
|---|---|
| `create_tenant` | Tenant w/ quota, namespace limit, MQE/search flags, initial admin user |
| `create_namespace` | Namespace w/ quota, retention mode, versioning, indexing/MQE, protocols |
| `update_quota` | Tenant or namespace hard/soft quota |
| `reset_auth_latch` | Clear lockout latch after the operator fixes the credential |

### 6.3 Content support (both profiles)
- Every report/listing tool accepts `format: json|markdown|csv` and `redact: bool`.
- `redact=true` replaces cluster/host FQDNs, IPs, tenant/namespace/user names with stable placeholders (`cluster-A`, `tenant-1`) so output can go straight into a <site> article (the operator doesn't publish internal hostnames).

## 7. Deployment

- `Utilities/hcp-mcp/` (server): `hcp_mcp/` (Python package), `tests/`, `requirements*.txt`, `Containerfile`, `hcp.env.example`, README with standalone run instructions.
- `ansible-homelab/hcp-mcp/` (lab deployment): role checks out `NoelLucasIO/Utilities` at a pinned tag or commit (`hcp_mcp_src_version`) and builds the image on the host; `roles/hcp_mcp/` (image build, quadlets `hcp-mcp-data.container` / `hcp-mcp-admin.container`, env files, NPM proxy hosts, NIOS A records), `playbooks/deploy.yml`, AAP job template "HCP MCP deploy".
- Observability: `/metrics` (call counts, latency, auth-latch state) scraped by Prometheus; logs via journald → Alloy → Loki.
- Claude Desktop and claude.ai connect to both endpoints as separate MCP servers.

## 8. Testing

- Unit: auth header construction (MD5 + SHA-256), lockout latch, confirm/dry-run gating, redaction, capacity math.
- Recorded-fixture tests for MAPI/REST/MQE responses (no live calls in CI).
- Live smoke (manual, operator-triggered): `ping` → read tools against `dev` → one confirm-gated write/delete in `dev` → admin read tools → one `create_namespace` in a scratch tenant.

## 9. Decisions (the operator, 2026-12-02)

1. **Admin account roles:** new system-level account for `hcp-admin` with **Monitor + Administrator + Security**, so `create_tenant` can also create the tenant's initial admin user. The operator creates the account; Claude never creates its own credentials.
2. **Repo:** split (decided 2026-12-03). Server code, tests, Containerfile and these docs in public `Utilities/hcp-mcp/`; Ansible/AAP deployment in public `ansible-homelab/hcp-mcp/`, which builds from a pinned Utilities ref. Both sanitized like Project Pulse (no internal hostnames, IPs, or account names in committed defaults; real values only in AAP credentials / inventory vars). The operator commits and signs.
3. **Scope:** lab only in v1; config is keyed per cluster (`clusters: {lab: ...}`) so other HCP clusters can be added later without rework. Every tool takes an optional `cluster` argument defaulting to `lab`.

## 10. Builder's calls

- Python + FastMCP; REST over HS3 for v1.
- Ports 8711/8712, hostnames `hcp-mcp` / `hcp-mcp-admin`.
- Bearer token per endpoint in addition to NPM LAN-only list.
- No credential probe at startup; explicit `ping` only.
- 256 KiB default object preview cap; data-profile writes/deletes allowlisted to `dev`.
- Linear projection for days-to-full in v1 (no seasonality modeling).

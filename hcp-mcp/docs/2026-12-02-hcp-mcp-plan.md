# hcp-mcp Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Two privilege-separated MCP endpoints (`hcp-data`, `hcp-admin`) from one Python package, giving Claude safe read/search, admin, health and capacity-reporting access to HCP.

**Repos:** Tasks 1–8 (server, tests, Containerfile) are in `NoelLucasIO/Utilities` under `hcp-mcp/`. Task 9's Ansible/AAP deployment is in `NoelLucasIO/ansible-homelab` under `hcp-mcp/`, building from a pinned Utilities tag or commit. Paths in Tasks 1–8 are relative to `Utilities/hcp-mcp/`.

**Architecture:** One package `hcp_mcp` under `Utilities/hcp-mcp/`; `HCP_MCP_PROFILE=data|admin` selects which tool module registers and which credential file is read. Same SDK, transport, bearer-auth and Quadlet/NPM/AAP deployment pattern as `ansible-homelab/cairn/` (copy its structure; do not invent a new one).

**Tech Stack:** Python 3.12 (UBI10 `python-312-minimal`, as cairn), `mcp==2.3.0` (`mcp.server.mcpserver.MCPServer`, streamable HTTP, stateless, JSON responses), `httpx` (already an `mcp` dependency), `uvicorn==0.54.0`; tests: `pytest`, `respx`.

**Spec:** `Utilities/hcp-mcp/docs/2026-12-02-hcp-mcp-design.md`

## Global Constraints

- Auth header exactly `Authorization: HCP <base64(user)>:<lowercase hex digest(password)>`, digest `sha256` or `md5` per config `hash`.
- **Zero retries on 401/403.** First auth failure latches the profile; every later call returns `AUTH_LATCHED` without touching HCP until restart or confirmed `reset_auth_latch`. No credential probe at startup.
- Non-auth transient errors (5xx, connect/read timeout): max 2 retries, backoff 1s then 3s.
- Every mutating tool: `confirm: bool = False`; false → dry-run (method, URL, body; credentials redacted) + validation; true → execute.
- Data-profile writes/deletes only in namespaces listed in `write_allowlist` (lab default `["dev"]`).
- Env-file parsing: `#` starts a comment only at line start or after whitespace; surrounding matching quotes stripped; values otherwise verbatim (passwords may contain `#`).
- Credentials never in tool output, logs, metrics, exceptions, or the repo. Repo is public: no internal hostnames, IPs, or account names in committed files; real values only in git-ignored `site-vars.yml`/AAP (ansible-homelab) and only `*.example` settings files in Utilities.
- Ports: data 8711, admin 8712, bind 127.0.0.1, path `/mcp`, `/health` unauthenticated, `/metrics` bearer-protected. FQDNs `hcp-mcp.<domain>` / `hcp-mcp-admin.<domain>`.
- No tool argument named `session_id` (stripped on the Claude Desktop path — see cairn README).
- Object preview cap default 256 KiB. Capacity projection: linear.
- The operator commits and signs every commit; implementers stage changes only and never add attribution lines.

## Review Focus

1. **Password containing `#`, quotes or `=`** → parsed verbatim (Task 1 test `test_password_with_hash_and_equals`).
2. **HCP returns 403 with no `X-HCP-*` headers** (seen live) → still treated as auth failure and latched (Task 2 `test_403_without_hcp_headers_latches`).
3. **`create_namespace` on a tenant that doesn't allow system-level management** → clear error naming the tenant setting, not a raw 403 that latches (Task 7 `test_create_namespace_tenant_not_managed`). A 403 on a *permission* response must be distinguished from an auth failure by HCP's error header/message; only `X-HCP-ErrorMessage` mentioning authentication/password latches.
4. **MQE returns 0 for a path written minutes ago** → result carries `note: "indexing lag possible"` (Task 4 `test_zero_results_recent_write_note`).
5. **`redact=true` on output that embeds hostnames inside free text (URLs, error messages)** → replaced everywhere, stable per run (Task 3 `test_redact_inside_urls_and_messages`).

---

### Task 1: Config loading

**Files:** Create `hcp_mcp/{__init__.py,config.py}`, `tests/test_config.py`, `requirements.txt`, `requirements-dev.txt`, `pytest.ini`, `hcp.env.example`.

**Interfaces — Produces:**
- `parse_env_file(path: str) -> dict[str, str]`
- `@dataclass(frozen=True) ClusterConfig(name, domain, user, password, hash: Literal["sha256","md5"], tenant: str|None, write_allowlist: tuple[str,...], verify_tls: bool = True)`; `__repr__` must not include password.
- `@dataclass(frozen=True) Settings(profile: Literal["data","admin"], token: str, bind: str, port: int, allowed_hosts: tuple[str,...], clusters: dict[str, ClusterConfig], default_cluster: str = "lab")`
- `load_settings(environ: Mapping[str,str]) -> Settings` — reads `HCP_MCP_PROFILE`, `HCP_MCP_TOKEN`, `HCP_MCP_BIND`, `HCP_MCP_PORT`, `HCP_MCP_ALLOWED_HOSTS`, `HCP_MCP_CLUSTERS` (comma list), and per cluster `HCP_MCP_<CLUSTER>_ENV` (path to that profile's env file with `HCP_DOMAIN, HCP_USER, HCP_PASSWORD, HCP_HASH, [HCP_TENANT], [HCP_WRITE_ALLOWLIST]`).

- [ ] **Step 1: Tests** — `test_password_with_hash_and_equals` (line `HCP_PASSWORD=ab#c=d"e` → `ab#c=d"e`); `test_inline_comment_after_space` (`HCP_HASH=sha256   # or md5` → `sha256`); `test_quoted_value` (`"x y"` → `x y`); `test_full_line_comment_and_blank`; `test_hash_must_be_sha256_or_md5` (raises `ValueError`); `test_admin_profile_requires_no_tenant`, `test_data_profile_requires_tenant`; `test_repr_hides_password`.
- [ ] **Step 2:** `pytest tests/test_config.py` → FAIL (import error).
- [ ] **Step 3:** Implement. Pin `requirements.txt`: `mcp==2.3.0`, `uvicorn==0.54.0`; dev: `pytest`, `respx`.
- [ ] **Step 4:** `pytest tests/test_config.py` → PASS.
- [ ] **Step 5:** Stage for the operator's commit: `feat(hcp-mcp): config loading`.

### Task 2: HCP client, auth token, lockout latch

**Files:** Create `hcp_mcp/client.py`, `tests/test_client.py`.

**Interfaces — Consumes:** `ClusterConfig`. **Produces:**
- `auth_token(user: str, password: str, hash: str) -> str` (no `HCP ` prefix).
- `class AuthLatched(Exception)`, `class HcpError(Exception)` with `status: int`, `hcp_message: str|None`.
- `class HcpClient(cluster: ClusterConfig)` with `async request(method, url, *, params=None, json=None, content=None, headers=None) -> httpx.Response`, `latched: bool`, `reset_latch() -> None`. Module-level latch state is per `HcpClient` instance; one instance per cluster per process.
- `is_auth_failure(resp: httpx.Response) -> bool`: 401 → True; 403 → True unless `X-HCP-ErrorMessage` present and does not mention auth/password/credential (permission errors).

- [ ] **Step 1: Tests** — `test_token_sha256` (user `u`, pw `p` → `dQ==:148de9c5a7a44d19e56cd9ae1a554bf67847afb0c58f6e12fa29ac7ddfca9940`); `test_token_md5` (→ `dQ==:83878c91171338902e0fe0fb97a8c47a`); `test_401_latches_and_no_second_request` (respx route called once; second call raises `AuthLatched`, route still called once); `test_403_without_hcp_headers_latches`; `test_403_permission_message_does_not_latch` (raises `HcpError`); `test_5xx_retried_twice_then_raises` (3 calls total); `test_timeout_retried`; `test_reset_latch`; `test_error_never_contains_password`.
- [ ] **Step 2:** run → FAIL.
- [ ] **Step 3:** Implement with `httpx.AsyncClient(verify=cluster.verify_tls, timeout=30)`.
- [ ] **Step 4:** run → PASS.
- [ ] **Step 5:** Stage: `feat(hcp-mcp): HCP client with lockout latch`.

### Task 3: Output formatting and redaction

**Files:** Create `hcp_mcp/output.py`, `tests/test_output.py`.

**Interfaces — Produces:** `render(rows: list[dict], fmt: Literal["json","markdown","csv"]) -> str|list[dict]` (json returns the rows); `class Redactor` with `redact(obj: Any) -> Any` (recursive over str/dict/list), built from `Redactor.for_cluster(cluster: ClusterConfig, extra_names: Iterable[str])`. Placeholders: domain/hosts → `cluster-A` (`<sub>.cluster-A`), IPv4 → `10.0.0.N` stable, tenant/namespace/user names → `tenant-1`, `namespace-1`, `user-1` in first-seen order.

- [ ] **Step 1: Tests** — `test_markdown_table`, `test_csv_quotes_commas`, `test_redact_inside_urls_and_messages`, `test_redact_is_stable_within_run`, `test_redact_leaves_numbers_alone`.
- [ ] **Steps 2–4:** fail → implement → pass.
- [ ] **Step 5:** Stage: `feat(hcp-mcp): output formats and redaction`.

### Task 4: MQE and namespace REST helpers (data side, no MCP yet)

**Files:** Create `hcp_mcp/mqe.py`, `hcp_mcp/rest.py`, `tests/test_mqe.py`, `tests/test_rest.py`, `tests/fixtures/*.json|xml`.

Port the query builder and response parsing from the operator's tested `hcp-mqe-search` (`../hcp-mqe-search/` in the same Utilities repo). Keep its behavior: POST `https://<tenant>.<domain>/query`, JSON body, namespace as `namespace:"<ns>.<tenant>"`, ranges `[a TO b]`, `ingestTimeString`, `utf8Name`/`objectPath`, element-search single-word warning.

**Interfaces — Produces:**
- `async object_query(client, cluster, *, query: str, namespace: str|None, fields: list[str]|None, sort: str|None, count: int = 100, offset: int = 0) -> dict` → `{"results": [...], "total": int, "status": str, "warnings": [str]}`
- `async operation_query(client, cluster, *, namespaces: list[str], start: str, end: str, transactions: list[Literal["create","delete","dispose","prune","purge"]], count: int = 100, last_result: dict|None = None) -> dict`
- `async list_dir(client, cluster, namespace, path) -> list[dict]`; `async stat_object(...) -> dict` (from HEAD `X-HCP-*` headers: size, hash, retention, hold, shred, index, version, ingest time); `async get_object(..., max_bytes=262144) -> dict` (text if decodable, else metadata + hash only, `truncated: bool`); `async list_annotations`, `get_annotation`, `put_object`, `put_annotation`, `delete_object`.
- Namespace host: `https://<ns>.<tenant>.<domain>/rest/<path>`.

- [ ] **Step 1: Tests** — `test_query_body_namespace_clause`, `test_size_range`, `test_element_search_warns_multiword`, `test_zero_results_recent_write_note` (if `query` targets a path written by this process < 10 min ago), `test_operation_query_paging_uses_last_result`, `test_stat_object_parses_headers` (fixture of real HEAD headers), `test_get_object_binary_returns_hash_only`, `test_get_object_truncates_at_cap`.
- [ ] **Steps 2–4:** fail → implement → pass.
- [ ] **Step 5:** Stage: `feat(hcp-mcp): MQE and REST helpers`.

### Task 5: Data tools (profile `data`)

**Files:** Create `hcp_mcp/tools_data.py`, `hcp_mcp/guard.py`, `tests/test_tools_data.py`.

**Interfaces — Consumes:** Tasks 1–4. **Produces:** `register_data_tools(mcp: MCPServer, settings: Settings) -> None`; `guard.dry_run(method, url, body) -> dict`; `guard.check_allowlist(cluster, namespace) -> None` (raises `ToolError`).
Tools (names exactly as spec §6.1): `ping`, `list_namespaces`, `list_objects`, `stat_object`, `get_object`, `list_annotations`, `get_annotation`, `mqe_object_query`, `mqe_operation_query`, `put_object`, `put_annotation`, `delete_object`. Every tool takes `cluster: str = "lab"`; listing/report tools take `format` and `redact`. `AuthLatched` → `ToolError("AUTH_LATCHED: ...restart or reset")`.

- [ ] **Step 1: Tests** — `test_delete_without_confirm_is_dry_run` (no HTTP call), `test_delete_outside_allowlist_refused`, `test_put_object_confirm_executes`, `test_latched_tool_returns_auth_latched`, `test_ping_makes_exactly_one_request`, `test_unknown_cluster_error`.
- [ ] **Steps 2–4:** fail → implement → pass.
- [ ] **Step 5:** Stage: `feat(hcp-mcp): data tools`.

### Task 6: Admin read tools and capacity report (profile `admin`)

**Files:** Create `hcp_mcp/mapi.py`, `hcp_mcp/capacity.py`, `hcp_mcp/tools_admin.py`, `tests/test_mapi.py`, `tests/test_capacity.py`, fixtures.

- [ ] **Step 1: Pin endpoints** — read the HCP 10.1 MAPI reference and record in `mapi.py` docstring the exact paths/params used (base `https://admin.<domain>:9090/mapi`; known: `GET /tenants` → `{"name":[...]}` verified live). Confirm paths for tenant/namespace detail, `chargebackReport` (start/end/granularity), node/cluster status, replication links. Anything not in the reference is left out, not guessed.
- **Interfaces — Produces:** `mapi.get(client, cluster, path, params=None) -> dict` (always `Accept: application/json`); `capacity.build_report(namespaces: list[dict], chargeback: list[dict], now: datetime) -> list[dict]` with per row `scope, used_bytes, hard_quota_bytes, soft_quota_pct, pct_used, growth_bytes_per_day, days_to_soft, days_to_hard` (`None` when growth ≤ 0); `register_admin_read_tools(mcp, settings)`: `ping`, `cluster_info`, `node_health`, `list_tenants`, `get_tenant`, `list_namespaces`, `get_namespace`, `replication_status`, `chargeback_report`, `capacity_report`.
- [ ] **Step 2: Tests** — `test_linear_projection` (used 50 GiB, quota 100 GiB, +1 GiB/day → days_to_hard 50.0; soft 80% → 30.0); `test_no_growth_is_none`; `test_unlimited_quota`; `test_top_n_sorted_by_pct_used`; `test_list_tenants_parses_live_shape` (`{"name":["tenant-a","tenant1"]}` → 2 tenants).
- [ ] **Steps 3–5:** fail → implement → pass.
- [ ] **Step 6:** Stage: `feat(hcp-mcp): admin read tools and capacity report`.

### Task 7: Admin write tools

**Files:** Modify `hcp_mcp/tools_admin.py`; create `tests/test_tools_admin_write.py`.

**Produces:** `create_tenant(name, hard_quota, soft_quota_pct, namespace_quota, search_enabled, admin_user, admin_password_ref, ..., confirm=False)`, `create_namespace(tenant, name, hard_quota, versioning, retention_mode, search_enabled, indexing, ..., confirm=False)`, `update_quota(tenant, namespace|None, hard_quota, soft_quota_pct, confirm=False)`, `reset_auth_latch(confirm=False)`. `admin_password_ref` names an env var / Podman secret, never a literal password in a tool argument.

- [ ] **Step 1: Tests** — `test_create_tenant_dry_run_redacts_password`, `test_create_tenant_confirm_puts`, `test_create_namespace_tenant_not_managed` (HCP permission 403 → `ToolError` naming "allow system-level users to manage this tenant", latch stays clear), `test_update_quota_validates_soft_pct_range` (10–95), `test_reset_auth_latch_requires_confirm`.
- [ ] **Steps 2–4:** fail → implement → pass.
- [ ] **Step 5:** Stage: `feat(hcp-mcp): confirm-gated admin writes`.

### Task 8: Server entrypoint, profile isolation, bearer auth, health, metrics

**Files:** Create `hcp_mcp/server.py`, `hcp_mcp/__main__.py`, `tests/test_server.py`.

Mirror `cairn_server.py`: `MCPServer(name=f"hcp-{profile}", instructions=...)`, `streamable_http_app(stateless_http=True, json_response=True, transport_security=..., host=bind)`, a `BearerAuth` ASGI wrapper (`hmac.compare_digest`; `/health` open). Add `/metrics` (Prometheus text: `hcp_mcp_calls_total{tool,outcome}`, `hcp_mcp_call_seconds`, `hcp_mcp_auth_latched{cluster}`) behind the bearer. Structured JSON logs to stdout for mutating calls: tool, cluster, target, outcome.

- [ ] **Step 1: Tests** — `test_data_profile_has_no_admin_tools` and inverse (tool name sets), `test_missing_token_401`, `test_health_open`, `test_metrics_requires_token`, `test_instructions_mention_confirm_and_latch`.
- [ ] **Steps 2–4:** fail → implement → pass; full `pytest` green.
- [ ] **Step 5:** Stage: `feat(hcp-mcp): server entrypoint`.

### Task 9: Container, Ansible deploy, AAP

**Files:** In Utilities: create `hcp-mcp/Containerfile` and `hcp-mcp/README.md` (standalone run), and add a row to the top-level README table. In ansible-homelab: create `hcp-mcp/{README.md,ansible.cfg,inventory.example.yml}`, `templates/hcp-mcp.container.j2`, `playbooks/{deploy.yml,remove.yml,aap-setup.yml}`, `playbooks/roles/hcp_mcp_defaults/defaults/main.yml`, `tasks/{preflight,image,quadlet,start,proxy_dns,verify,aap_job_template}.yml`, `templates/aap/*`, `files/observability/hcp-mcp.json` (Grafana). Copy each from `ansible-homelab/cairn/` and adapt; drop database/schema tasks. `tasks/image.yml` checks out `https://github.com/NoelLucasIO/Utilities` at `hcp_mcp_src_version` (a tag or commit, never a branch) and builds from `hcp-mcp/`.

- Two Quadlets from one template looped over `hcp_mcp_profiles: [data, admin]`: `ReadOnly`, `NoNewPrivileges`, `DropCapability=ALL`, `Network=host`. Secrets as Podman secrets: `hcp-mcp-<profile>-token`, `hcp-mcp-<profile>-env` mounted as file at `/run/secrets/hcp.env`; a profile's container gets only its own secrets.
- NPM proxy hosts with the `LAN-only` list; NIOS A records; Prometheus scrape job for both `/metrics`.
- AAP job template "HCP MCP deploy" with credential "HCP MCP secrets".
- [ ] **Step 1:** `ansible-lint hcp-mcp/` and `ansible-playbook playbooks/deploy.yml --syntax-check` → clean.
- [ ] **Step 2:** Leak check, in both repos: `gitleaks dir hcp-mcp` → no findings; `grep -rEi '<real domain>|192\.168\.' hcp-mcp` → nothing.
- [ ] **Step 3:** Stage: `feat(hcp-mcp): container and AAP deployment`.

### Task 10: Live smoke (operator present; one call at a time)

Stop and report after any failure; never repeat a failed authenticated call.
- [ ] Deploy from AAP; `verify` tag passes (initialize + tools/list via NPM, both endpoints).
- [ ] data: `ping` → `list_objects dev /` → `mqe_object_query` → `put_object` dry-run, then confirm into `dev/hcp-mcp-smoke/` → `delete_object` confirm.
- [ ] admin: `ping` → `list_tenants` → `capacity_report` (markdown, `redact=true`) → `create_namespace` dry-run, then confirm in a scratch tenant the operator names.
- [ ] Connect both endpoints in Claude Desktop and claude.ai; record results in README "Tested against".

# VSP One Object MCP Server — Design

Date: 2026-12-07 · Status: FOR APPROVAL · Working name: `vsp1o-mcp`

## 1. Intent

Give Claude (or any MCP client) safe, first-class access to a VSP One Object (VSP1O) 3.4.x system, so the
operator can:

1. **Diagnose and explain**: one call answers "is it healthy, and if not, why", across the management
   API, Kubernetes, YugabyteDB, RabbitMQ, Prometheus and the system events, with a known-issues layer
   that separates expected noise (power-on leftovers) from new problems.
2. **Administer**: storage classes, fault domains and components, certificates and trust, users,
   jobs; one-way operations (decommission, KMIP, license, serial number, S3 encryption) behind a second,
   typed confirmation.
3. **Work with data**: buckets and objects over S3, versions, Object Lock and retention, tags, and
   tracing where an object physically lives (bucket → storage class → component → backend).
4. **Report**: capacity per component and bucket, growth and days-to-full, events, certificate and
   RKE2 expiry, in json, markdown or csv, redactable for publishing.

Why: the same reasons as hcp-mcp, plus one more. VSP1O is spread across seven interfaces, and nobody holds
all of them in their head during an incident. An MCP server that hides that spread is worth more here than
for HCP.

## 2. Goals / Non-goals / Anti-goals

**Goals**
- One codebase, three privilege-separated servers: `vsp1o-admin`, `vsp1o-data`, `vsp1o-ops`, each with
  its own credential. Any of them can be left undeployed.
- Read tools work freely. Every change returns a dry run unless called with `confirm=true`. One-way
  changes also need `acknowledge="<exact target name>"`.
- Never lock out an account; never put a secret in a tool argument, a log line or tool output.
- Standalone and publishable: server code in public `Utilities/vsp1o-mcp/`, lab deployment in public
  `ansible-homelab/vsp1o-mcp/`, sanitized like hcp-mcp.
- Multi-cluster from the start: every tool takes `cluster=`.

**Non-goals (v1)**
- No GUI; no replacement for Storage Manager.
- No bulk data transfer (size-capped reads and small writes only).
- No free-form shell or kubectl. The ops profile runs a fixed list of read commands and named fixes.
- No install, upgrade or node add/remove (that is vsp1o-kvm-build / vsp1o-vm / the SDT).
- No multi-region galaxy changes (read-only galaxy and region info).

**Anti-goals (failure even if it "works")**
- A credential reachable from a profile that shouldn't have it.
- A retry loop on authentication failure.
- A one-way change executed without the typed acknowledgement.
- The ops profile running anything not on its fixed list.
- Internal host names or IPs in output marked `redact=true`.

## 3. Facts this design relies on (verified on the 3.4.1.69 lab, 2026-12-04..07)

- **Management API (MAPI):** `https://admin.<region>.<access domain>/mapi/v1/<group>/<op>`, almost
  every call a POST with a JSON body. Login = Keycloak password grant on realm `vsp-object` through
  client `vsp-object-client` (with its client secret), then `GET /mapi/v1/csrf` for the `XSRF-TOKEN`
  cookie, sent back as `X-XSRF-TOKEN` plus the cookies. Tokens last about **5 minutes**; re-login on 401
  (once).
- The built-in `mapiUser` gets **403** on certificate and storage endpoints. The admin profile needs the
  System Administration roles: either a user in that group, or (preferred, see 5.1) a confidential Keycloak
  client with **service-account roles** and the Client Credentials grant, which the 3.4 guide documents for
  Iceberg clients.
- The `vsp-object-client` secret lives in Kubernetes (`vspo-gms/keycloak-client-secret`). A server without
  node access needs it supplied in its credential file. (Lab: read it once, store it in the AAP credential.)
- **The 3.4 operation set** is the `mapi:*` role list in the 3.4 Administration Guide (Keycloak groups
  "Storage Administration" and "System Administration"): certificates add/delete/get/list/refresh;
  chargeback user/system get_report; client_object lookup; kmip add/delete/get/list/migrate/promote/update
  server; license add/list; region create/delete/list; s3_encryption get/set; serial_number get/set;
  storage_class create/update/list/info/default get+update; storage_component activate/create/decommission/
  get_capacity/list/test/update/update_state; storage_fault_domain create/update/delete/list/info;
  system events; user list_buckets/revoke_credentials/revoke_tokens. The request and response schemas are
  in Storage Manager → profile icon → **Rest API** (Swagger, behind the browser login); the build works from
  an export of that spec.
- **3.4.1 route groups** (from the mapi-gateway route table on the live cluster): `user`,
  `storage_component`, `certificates`, `internal_certificates`, `client_object`, `kmip`, `system`
  (+ v2), `serial_number` (+ v2), `license`, `storage_fault_domain`, `storage_class`, `health`, `region`
  (+ v2), `galaxy`, `jobs`, `mrba`, `bucket`, S3 encryption, stored segments. The 3.2 Management API
  Reference documents ~45 of the operations; the rest are confirmed live during the build, and anything
  not confirmed stays out of v1.
- Field quirks: the storage component list reports `state` inside `storageComponentConfig`; activate on an
  ACTIVE component answers 400 `StorageComponentInvalidState`, `details: ACTIVE`; a bucket another
  installation used fails activation with `StorageComponentAlreadyOwned` (`_hcpcs` marker); a fault domain
  must exist before a component references it; an S Series management host must be the `admin.` name.
- **S3:** `https://s3.<region>.<access domain>`, Signature V4, **signing region = the region name** (`r1`),
  path-style. Buckets are always versioned (`PutBucketVersioning` → NotImplemented); Object Lock is
  compliance-only; ETags are quoted MD5 for single-part PUTs; CRC64NVME checksums by default.
- **Nodes:** root SSH with the platform key; `kubectl` is `/var/lib/rancher/rke2/bin/kubectl --kubeconfig
  /etc/rancher/rke2/rke2.yaml`. Namespaces: `vspo-gms`, `vspo-s3-r1` (per region), `istio-system`,
  `trust-man`, `vspo-gmra-r1`. Known power-on noise: failed CronJob pods (ASP-23579). RKE2 node
  certificates last one year.
- Keycloak refuses a password equal to any of a user's last 10.
- **S3 Tables / Iceberg (3.4):** AWS-style Table Bucket, Namespace, Table and Maintenance operations
  (CreateTableBucket etc.; table buckets addressed by ARN; compaction binpack only; snapshot management
  defaults 10 snapshots / 2500 h), and the full Apache Iceberg REST catalog at
  `https://lakehouse.s3.<region>.<access domain>/catalog`, authenticated with an OIDC token from the same
  Keycloak realm.

## 4. Approaches considered

| | Approach | Trade-off | Decision |
|---|---|---|---|
| **A** | One package, three servers (admin, data, ops), separate credentials | Three things to deploy; each optional | **Chosen**: the platform key (root on every node) is far more powerful than a MAPI user and must never sit in the same process as the S3 keys |
| B | Two servers, node access folded into admin | One fewer process | Rejected: puts root SSH next to the API credential |
| C | One server | Simplest | Rejected, as for hcp-mcp |

## 5. Architecture

```
MCP client ──streamable HTTP + bearer──► reverse proxy (TLS, LAN-only)
                                         ├─► vsp1o-mcp-admin :8721  ── HTTPS ──► Keycloak (admin.gms.<access>) + MAPI (admin.<region>.<access>/mapi)
                                         ├─► vsp1o-mcp-data  :8722  ── HTTPS ──► S3 (s3.<region>.<access>), SigV4
                                         └─► vsp1o-mcp-ops   :8723  ── SSH ────► node 1..n (platform key): kubectl, yb, rabbit, chrony, openssl
                                                                    ── HTTPS ──► Prometheus (optional) / MAPI read-only (optional)
```

- Python 3.12, official `mcp` SDK (same version pin as hcp-mcp), `httpx` (MAPI, Keycloak, Prometheus),
  `botocore` for S3 signing (SigV4 done right, no hand-rolled signer), `asyncssh` for the ops profile
  (no shelling out to `ssh`, so commands are argument lists, never strings).
- Shared modules copied from hcp-mcp and adapted: front door (bearer token, `/health`, `/metrics` with a
  derived token), runtime (metrics, audit log of every change), output (json/markdown/csv, redaction),
  config parsing (`#` rules, quoted values).
- `VSP1O_MCP_PROFILE=admin|data|ops` decides which tools register and which credential keys are read.

### 5.1 Authentication and lockout

- **Admin, preferred: Client Credentials.** A confidential client `vsp1o-mcp` with service-account roles
  (the System Administration `mapi:*` roles). No password, no lockout, no password history; the secret is
  rotated in Keycloak. To confirm on the lab before relying on it: that MAPI accepts a service-account token
  (the CSRF step and role checks).
- **Admin, fallback: password grant** as a System Administration user. Keycloak's brute-force protection
  can lock a user, so the hcp-mcp rule applies: the first `invalid_grant` latches the profile (`AUTH_LATCHED`), nothing retries, the latch
  survives restarts in `VSP1O_MCP_STATE_DIR`, and only a changed credential or a confirmed
  `reset_auth_latch` clears it. Token refresh on 401 is a new password grant, at most once per call;
  until the first login succeeds, calls are serialized.
- **Data:** S3 keys don't lock out, but repeated `InvalidAccessKeyId` / `SignatureDoesNotMatch` latch the
  same way (a revoked key won't come back by retrying).
- **Ops:** SSH host keys pinned in a known_hosts file in the state directory (trust on first use, then
  strict). Auth failure latches.

### 5.2 Safety for changes

| Kind | Gate |
|---|---|
| Reversible change (create/update class, fault domain, component; add a trusted CA; region CSR; jobs; revoke a user's S3 credentials) | dry run → `confirm=true` |
| One-way (decommission component, `update_state` to READ_ONLY/PAUSED on a component holding data, KMIP add/delete/promote, license add, serial number set, S3 encryption set, certificate delete, region certificate replace) | dry run → `confirm=true` **and** `acknowledge="<exact target>"` |
| Data writes / deletes | dry run → `confirm=true`, only in buckets on `VSP1O_WRITE_ALLOWLIST`; deletes of a specific version also need `acknowledge` |
| Ops fixes | named fixes only (below), dry run → `confirm=true`; every fix re-checks its precondition right before acting |

Every change is logged as one JSON audit line (tool, cluster, target, outcome); never request bodies
with secrets.

## 6. Tool surface

All tools take `cluster=`; listing and report tools take `format=json|markdown|csv` and `redact=`.

### 6.1 `vsp1o-admin` (Keycloak System Administration user)

**Read**

| Tool | What |
|---|---|
| `ping` | one login + `GET /csrf`; reports user, region, version |
| `system_info` | galaxy/region identity, version, serial number, license summary, health endpoint |
| `list_storage_components` / `get_storage_component` | with state (from the config), type, host, bucket, class, fault domain, certificate days left |
| `storage_component_capacity` | `get_capacity` per component |
| `test_storage_component` | MAPI `test` (connectivity, certificate expiry) |
| `list_storage_classes` / `get_storage_class` / `default_storage_class` | |
| `list_fault_domains` / `get_fault_domain` | |
| `list_certificates` / `region_certificate` | trusted CAs; the region certificate, its SANs, days left, pending CSR |
| `events` | system and GMS events, filterable by severity, time, category; with a plain-language explanation for known event IDs |
| `lookup_user` / `user_buckets` | S3 users and their buckets |
| `trace_object` | `client_object/lookup` → bucket → class → component → backend host/bucket, in one answer |
| `list_jobs` / `job_status` | |
| `list_kmip_servers`, `list_mrba` | |
| `chargeback_report` | MAPI chargeback, per user or system, for a period |
| `capacity_report` | computed: per component and per bucket usage, growth (chargeback series, or Prometheus when configured), days to full |
| `list_regions` | regions in the galaxy |

**Changes** (gates per 5.2)

`create_storage_class`, `update_storage_class`, `set_default_storage_class`, `create_fault_domain`,
`update_fault_domain`, `delete_fault_domain`, `create_storage_component` (handles the fault-domain-first rule and the trust
ConfigMaps, as the builder does), `update_storage_component`, `activate_storage_component`,
`set_storage_component_state`, `decommission_storage_component`, `add_trusted_certificate`,
`delete_trusted_certificate`, `refresh_certificates`, `generate_region_csr`, `replace_region_certificate`,
`revoke_user_credentials`, `revoke_user_tokens`,
`create_job`, `cancel_job`, `create_mrba` / `delete_mrba`, `add_kmip_server` / `update_kmip_server` /
`delete_kmip_server` / `promote_kmip_server` / `migrate_kmip_server`, `create_region` / `delete_region`, `add_license`, `set_serial_number`, `set_s3_encryption`,
`reset_auth_latch`.

### 6.2 `vsp1o-data` (one S3 user's keys)

| Tool | What |
|---|---|
| `ping`, `list_buckets`, `bucket_info` | versioning, Object Lock default, policy, lifecycle, tags, CORS, encryption |
| `list_objects`, `list_versions` | prefix, delimiter, paging |
| `stat_object`, `get_object` | head incl. retention, legal hold, checksum; size-capped text preview |
| `hash_objects` | server-side SHA-256 of a prefix (flat), its versions, or a `{key: sha256}` map; no content returned; 10,000 objects / 10 GiB per call |
| `get_object_tags`, `get_retention`, `get_legal_hold` | |
| `presign` | time-limited GET URL (max 1 h) |
| `put_object`, `copy_object`, `put_object_tags`, `set_legal_hold`, `set_retention` (compliance mode: one-way), `delete_object`, `create_bucket`, `delete_bucket` | gated per 5.2, allowlisted buckets only |
| `list_table_buckets`, `list_table_namespaces`, `list_tables`, `get_table`, `table_maintenance` | S3 Tables (by ARN) |
| `iceberg_catalog` | read-only Iceberg REST catalog: namespaces, tables, schema, snapshots, partition spec |
| `create_table_bucket`, `create_table_namespace`, `create_table`, `put_table_maintenance`, `delete_table` / `delete_table_bucket` | gated per 5.2; deletes one-way |
| `s3_compat_report` | runs a fixed, self-cleaning probe in a scratch bucket (versioning, Object Lock, ETag, checksums, multipart, tagging) and reports what this cluster does, the probe from the architecture reference made repeatable |

### 6.3 `vsp1o-ops` (platform key; optional Prometheus URL)

**Read**

| Tool | What |
|---|---|
| `health_report` | the headline tool: nodes, unhealthy pods (with reasons), failed jobs (classified: ASP-23579 leftovers vs new), YugabyteDB masters/tservers, RabbitMQ queues, clock offsets, Istio gateways, region and RKE2 certificate expiry, storage component states (MAPI optional). Verdict + findings + suggested next step |
| `nodes`, `pods` (filter by namespace/state), `pod_logs` (tail, size-capped, secrets filtered), `describe` (pod/deployment/daemonset, allowlisted namespaces) | |
| `yugabyte_status` | `yb-admin list_all_masters` / `list_all_tablet_servers` via the YB pods |
| `rabbitmq_status` | the SDT's `rmq_check.py` |
| `clock_status` | chrony tracking per node, offset vs NTP |
| `certificates_expiry` | region certificate, RKE2 leaf certs per node, storage component certs |
| `sdt_status` | `status.ini` flags, DNS/NTP mode, SDT version |
| `prometheus_query` | read-only instant PromQL against the cluster's own Prometheus, run inside the Prometheus pod (any metric, no allowlist) |
| `prometheus_query_range` | the same as a range query: ISO 8601 or epoch start/end, step (default about 250 points); refused beyond 31 days or 1,000 points per series; the answer keeps at most 100 series and 20,000 points |
| `known_issues` | the catalogue the health report uses (ASP-23579, Istio 404-vs-421 coalescing, clock drift > 0.25 s, no-DNS mode, …), each with how it's detected and what to do |

**Named fixes** (dry run → confirm; each re-checks its precondition)

| Fix | Does |
|---|---|
| `clean_failed_job_pods` | delete pods in phase Failed that belong to Jobs (ASP-23579) |
| `restart_deployment` | `rollout restart` of one deployment in an allowlisted namespace (e.g. the DLS consumers after a YugabyteDB outage) |
| `istio_gateway_cpu_fix` | the lab 500m CPU request patch on the ingress gateway DaemonSets (lab clusters only, refused unless `VSP1O_LAB=true`) |
| `rke2_rotate_node` | restart `rke2-server` on ONE node when its certificates are within 90 days, then wait for all nodes Ready and pods healthy; refuses if any node is already NotReady |

## 7. Deployment

- `Utilities/vsp1o-mcp/`: `vsp1o_mcp/` package, `tests/`, `requirements*.txt`, `constraints.txt`,
  `Containerfile` (UBI 10 Python 3.12 minimal, pinned by digest), `vsp1o.env.example`, README.
- `ansible-homelab/vsp1o-mcp/`: builds the image from a pinned Utilities commit on fedora; three rootless
  quadlets (`vsp1o-mcp-admin|data|ops`), env files from an AAP credential type "VSP1O MCP secrets", NPM
  proxy hosts `vsp1o-mcp(-admin|-ops).<domain>` (LAN-only), NIOS A records, Prometheus scrape, AAP job
  template "VSP1O MCP deploy". Same shape as `ansible-homelab/hcp-mcp`.
- Ports 8721/8722/8723 (hcp-mcp uses 8711/8712).

## 8. Testing

- Unit: config parsing; Keycloak login + CSRF + 401 refresh + latch; dry-run/confirm/acknowledge gating;
  allowlists; redaction; health classification (fixtures captured from the lab: pods, events, chrony, yb,
  rabbit); capacity math; ops command builder never produces anything off the fixed list.
- Recorded fixtures from the 3.4.1 lab for every MAPI call used.
- Live smoke (operator-triggered): admin read tools; data `ping` → put/get/delete in a scratch bucket;
  ops `health_report`; one confirm-gated change of each kind against throwaway objects (a scratch storage
  class, a test CA certificate add/delete, `clean_failed_job_pods` after a power-on).

## 9. Decisions (operator, 2026-12-07)

1. Three profiles: admin, data, ops.
2. Admin writes: storage, certificates and trust, users and jobs, and the one-way group (decommission,
   KMIP, license, serial number, S3 encryption), the last behind a typed acknowledgement.
3. Ops: read plus named, confirm-gated fixes; no free-form kubectl or shell.
4. Deployment like hcp-mcp: code in Utilities, quadlets on fedora from ansible-homelab + AAP.
5. Published in NoelLucasIO/Utilities; the first user is the operator's lab.

## 10. Open questions for the operator

1. **Accounts.** Claude doesn't create its own credentials. For the lab: a confidential Keycloak client
   `vsp1o-mcp` with service-account roles = the System Administration `mapi:*` roles (or, if MAPI refuses
   service-account tokens, a user `vsp1o-mcp` in System Administration) for the admin profile, an S3 user's keys for the data profile (ideally a dedicated user
   whose buckets can be allowlisted), and whether the ops profile may use the platform key the build
   records already hold.
2. **Write allowlist** for the data profile: a scratch bucket (e.g. `mcp-scratch`) only?
3. **API spec:** an export of the OpenAPI JSON from Storage Manager → profile icon → Rest API (Swagger UI
   links the JSON at its top), so the request schemas come from the product, not guesses.
4. **Prometheus:** the cluster's own Prometheus isn't exposed outside; the ops profile can query it
   through the node (kubectl port-forward over SSH) or skip it. Recommendation: through the node.

## 11. Builder's calls

- `asyncssh` and `botocore` added to the hcp-mcp dependency set; everything else the same.
- Tool names are verbs on VSP1O nouns, not raw MAPI paths, so they read well to a model.
- Every MAPI operation not confirmed on 3.4.1 during the build is left out of v1 and listed in the README.
- One-way list as above; the operator can move items between "reversible" and "one-way" before build.

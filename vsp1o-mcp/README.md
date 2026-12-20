# vsp1o-mcp

An MCP server that lets Claude (or any MCP client) work with **Hitachi VSP One Object 3.4.x**:
administration through the region management API, S3 data access, and node-level operations, with
every change previewed first and authentication that stops after the first refusal.

One process serves one **profile**, so each runs with only the credential it needs:

| Profile | Talks to | Credential | Default port |
|---|---|---|---|
| `admin` | Region management API (MAPI) | Keycloak client (Client Credentials) | 8721 |
| `data` | S3 endpoint (`s3.<region>.<domain>`) | One S3 user's access key | 8722 |
| `ops` | The nodes, over SSH | The platform key (root) | 8723 |

Tested against a 3-node 3.4.1 lab. **Not a Hitachi product and not supported by Hitachi.** Use it on
production systems only after you have read what each tool does.

## What it can do

**admin (49 tools).** `overview` answers "what is this system" in one call: region identity, product
info, serial number, licence summary, capacity, storage components and their state, storage classes,
fault domains, encryption and KMIP. Also:

- Storage components: list, get, capacity, test, create, update (merge/PATCH, so a backend key
  rotation changes only the keys), activate, set state, expand, decommission.
- Storage classes and fault domains: list, create, rename/update, set the default class.
- Certificates: trusted CAs (list, get, add, delete), the region certificate (show, generate a CSR,
  replace).
- Events (region and GMS, filtered, paged), users and their buckets, revoking a user's S3 keys, jobs
  (batch replicate, metric and trigger reconciliation), multi-region bucket aliases.
- S3 encryption mode, KMIP servers, licences, serial number.

**data (28 tools).** Buckets (`bucket_info` shows versioning, Object Lock, tags, policy, lifecycle,
CORS, encryption, replication and notifications together), objects, versions and delete markers,
object preview, presigned URLs, usage by listing, multipart uploads, tags, legal hold, compliance
retention, restoring an old version, and **`s3_compat_report`**: a battery of 14 S3 behaviours
(ETag, ranged and conditional GET, list v1/v2, versions, tagging, copy, multipart, checksums,
presigned GET, delete markers, Object Lock) run in a scratch bucket and cleaned up afterwards.
On the 3.4.1 lab it passes 13 of 14: a GET with `If-None-Match` answers HTTP 501 instead of 304.
S3 Tables (Iceberg REST catalog) reads are included and marked experimental.
**`hash_objects`** reads objects in full on the server and returns only their SHA-256 (a prefix,
flat, or every version; at most 10,000 objects and 10 GiB a call, with a cursor), or checks a
`{key: sha256}` map and returns counts plus the keys that mismatch or are missing: an independent
check of a migration tool's evidence. It is a read, so a read-only identity can use it. For large
checks, `compare_file` reads a `sha256sum`-format manifest from the server's manifest directory
(`VSP1O_MCP_MANIFEST_DIR`, default `/manifests`, mounted read-only by the deploy), a page of lines
at a time, so the key list never passes through the chat.

**ops (19 tools).** **`health_report`** is the one call for "is it healthy, and if not, why": nodes,
pods, failed job pods, YugabyteDB masters and tablet servers, RabbitMQ queues, node clocks, cluster
DNS forwarding, region and RKE2 certificate expiry, and storage component state, turned into a
verdict (HEALTHY, DEGRADED, CRITICAL), ranked findings matched to known issues, and the next step.
Also nodes, pods, logs (secrets masked), describe, YugabyteDB, RabbitMQ, clocks, certificates, SDT
state, PromQL (instant and range, bounded) against the cluster's own Prometheus, and the
known-issues catalogue. Fixes are a
short named list, never free-form commands: clean up failed job pods, restart a deployment, rotate a
node's RKE2 certificates (refused while any node is NotReady), and a lab-only Istio CPU fix.

## Safety

- **Dry run first.** Every change returns what it would send (secrets replaced by `<redacted>`)
  unless called with `confirm=true`.
- **One-way changes need the target typed again.** Decommission, deleting a trusted certificate,
  replacing the region certificate, KMIP, encryption mode, licence, serial number, revoking S3 keys,
  deleting a version, compliance retention, Object Lock buckets, deleting a bucket: the dry run names
  the exact `acknowledge=` value, and the call is refused without it.
- **Authentication latch.** After the first refused login (Keycloak, S3 or SSH) the server stops
  contacting the system and every tool answers `AUTH_LATCHED`, so a wrong secret never locks out an
  account or floods the audit log. The latch survives restarts and clears itself when the credential
  changes (or with `reset_auth_latch`).
- **Writes only in allowlisted buckets** (data profile, `VSP1O_WRITE_ALLOWLIST`, default
  `mcp-scratch`). Every bucket is versioned, so `delete_object` only adds a delete marker.
- **Private keys and licence files never pass through the conversation.** Tools that need one read it
  from a file under `/run/secrets/` or `/etc/vsp1o-mcp/` on the server.
- **ops runs fixed argument lists** over SSH, never a command string; namespaces and names are
  validated; Secrets are never described or printed; host keys are pinned on first use.
- Every change is written to the audit log (tool, cluster, target, outcome).
- `redact=true` on list tools replaces host names, IPs and user, bucket and component names with
  placeholders, for output you will publish.

## Set up the credentials

### admin: a Keycloak client

In the Keycloak admin console, realm **vsp-object** (`https://admin.gms.<domain>/ui/auth/admin`):

1. **Clients → Create client**: client ID `vsp1o-mcp`, OpenID Connect. Turn on **Client
   authentication** and **Service accounts roles**; turn off Standard flow and Direct access grants.
2. **Clients → vsp1o-mcp → Client scopes → Add client scope**: add `vsp-object-client-internal-roles`
   and `aud-vsp-object-client` as **Default**.
3. **Groups → Create group** `VSP1O MCP`, then **Role mapping → Assign role**: the realm roles whose
   names start with `mapi:` that you want the server to have. Leaving out `mapi:client_object:lookup`
   (Hitachi support), `mapi:kmip:migrate_server` (not implemented in 3.4.1) and the GMS-only roles is a
   good start. Do **not** use the System Administration group: it also grants Keycloak's
   `realm-admin`, which would turn the client secret into a Keycloak administrator credential.
4. Open the client's **Service accounts roles** tab, click the `service-account-vsp1o-mcp` link,
   then **Groups → Join group → VSP1O MCP**.
5. **Credentials**: copy the client secret into the cluster's env file.

The server asks for `scope=openid`: the management API checks every token against Keycloak's
userinfo endpoint, which refuses a token issued without it (the symptom is HTTP 401 on every call
even though the token holds the right roles).

### data: an S3 user

Create a user in the **S3 Bucket Management** group, generate its S3 keys, and create the scratch
bucket (`mcp-scratch`) it may write to. Give the user read access to anything else you want it to
see.

On 3.4.1 one S3 user can't read another user's bucket (bucket policies answer NotImplemented, ACL
grants InvalidArgument). To read such a bucket, add a second cluster entry with that bucket owner's
keys and an **empty** `VSP1O_WRITE_ALLOWLIST=`: every write tool then refuses before any S3 call
(`tests/test_data_tools.py` checks each one), and tools pick it with `cluster="<name>"`:

```bash
VSP1O_MCP_CLUSTERS=lab,cmt4
VSP1O_MCP_CMT4_ENV=/run/secrets/vsp1o-cmt4.env    # same access domain and region, the owner's keys
```

### ops: the platform key

The ops profile logs in as root with the key the System Deployment Tool installs. Point
`VSP1O_SSH_KEY` at a copy of it that only the server can read. **The key is never part of this
repository**; `.gitignore` and a test (`tests/test_repo.py`) keep it, env files and the vendor's
OpenAPI document out.

## Run it

```bash
cp vsp1o.env.example ~/vsp1o-lab.env && chmod 600 ~/vsp1o-lab.env   # fill it in
podman build -t vsp1o-mcp .
podman run -d --name vsp1o-mcp-admin -p 127.0.0.1:8721:8721 \
  -e VSP1O_MCP_PROFILE=admin -e VSP1O_MCP_BIND=0.0.0.0 \
  -e VSP1O_MCP_TOKEN="$(openssl rand -hex 32)" \
  -e VSP1O_MCP_LAB_ENV=/etc/vsp1o-mcp/lab.env \
  -v ~/vsp1o-lab.env:/etc/vsp1o-mcp/lab.env:ro,Z \
  -v ~/lab-ca-chain.pem:/etc/vsp1o-mcp/ca-chain.pem:ro,Z \
  -v vsp1o-mcp-admin-state:/var/lib/vsp1o-mcp \
  vsp1o-mcp
```

For ops, also mount the key: `-v /path/platform_key:/run/secrets/vsp1o-platform-key:ro,Z`.

| Variable | Meaning |
|---|---|
| `VSP1O_MCP_PROFILE` | `admin`, `data` or `ops` |
| `VSP1O_MCP_TOKEN` | Bearer token clients must send (16+ characters) |
| `VSP1O_MCP_CLUSTERS` | Comma-separated cluster names (default `lab`); the first is the default |
| `VSP1O_MCP_<NAME>_ENV` | Env file for each cluster (see `vsp1o.env.example`) |
| `VSP1O_MCP_BIND`, `VSP1O_MCP_PORT` | Listen address (default `127.0.0.1`) and port |
| `VSP1O_MCP_ALLOWED_HOSTS` | Host names a reverse proxy uses (enables DNS-rebinding protection) |
| `VSP1O_MCP_STATE_DIR` | Latch and SSH known-hosts files |
| `VSP1O_MCP_LOG_LEVEL` | Default `INFO` |

Endpoints: `/mcp` (streamable HTTP, bearer token), `/health` (open; no upstream call),
`/metrics` (Prometheus; its bearer token is `sha256("<token>:metrics")`, so the copy Prometheus
keeps can read metrics but can't call tools).

Claude Code: `claude mcp add --transport http vsp1o-admin https://<host>/mcp --header "Authorization: Bearer <token>"`.

## Not covered

- Chargeback reports, region create/delete, fault-domain delete and token revocation are in the GMS
  API, not the region management API this server uses.
- `s3/user/generate_credentials` rotates the caller's own keys and is left out on purpose.

## Tests

```bash
pip install -r requirements-dev.txt -c constraints.txt
python -m pytest -q
```

The tests use hand-written fixtures; none need a cluster.

## Licence

MIT, like the rest of this repository. VSP One Object is a trademark of Hitachi Vantara.

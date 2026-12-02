# ad-ldaps-cert-check

Finds every Active Directory domain controller through DNS and checks the certificate each one serves
for LDAPS: whether it has expired or is about to, whether it's trusted, and whether it covers the DC's
name. Saves each DC's certificate and chain, and exits non-zero when something needs attention, so it
can run from cron, a CI job or Ansible Automation Platform.

![Bash](https://img.shields.io/badge/Bash-4.3%2B-4EAA25?logo=gnubash&logoColor=white)
![OpenSSL 3 and 4](https://img.shields.io/badge/OpenSSL-3.x_%7C_4.x-721412?logo=openssl&logoColor=white)
![Active Directory](https://img.shields.io/badge/Active_Directory-LDAPS-0078D4?logo=microsoft&logoColor=white)
![shellcheck](https://img.shields.io/badge/shellcheck-clean-brightgreen)

## How it works

1. Looks up `_ldap._tcp.dc._msdcs.<domain>` (SRV), which every DC registers automatically, or
   `_ldap._tcp.<site>._sites.dc._msdcs.<domain>` with `--site`.
2. Connects to each DC on port 636 (and optionally 3269 and StartTLS on 389), several at a time.
3. Saves `<dc-fqdn>.pem` (the certificate) and `<dc-fqdn>-chain.pem` (everything the DC sent).
4. Checks each certificate and reports one status:

| Status | Meaning |
|---|---|
| `OK` | Valid, trusted, covers the DC's name, and not expiring within the warning window |
| `WARNING` | Expires within `--warn-days` (default 30) |
| `EXPIRED` | Past its expiry date |
| `UNTRUSTED` | The chain doesn't verify against the system trust store or `--ca-file` (the reason is shown) |
| `NAME-MISMATCH` | The certificate's names don't include the DC's FQDN, the most common reason LDAPS clients fail |
| `FAIL` | No certificate: connection refused, timed out, or the handshake failed (the reason is shown) |

Trust is checked separately from time, so an expired certificate from a trusted CA shows as `EXPIRED`,
not `UNTRUSTED`. Expiry uses `openssl x509 -checkend`, so a certificate with 12 hours left is a
`WARNING`, not `EXPIRED`.

Exit status: `0` all OK, `1` any WARNING, `2` any EXPIRED, UNTRUSTED, NAME-MISMATCH or FAIL (or a usage error).

## Usage

```bash
ad-ldaps-cert-check.sh corp.example.com partner.example.com
```

With no domains it checks the `DOMAINS` list at the top of the script, so you can set your domains once.

| Option | Meaning |
|---|---|
| `-s`, `--site SITE` | Only DCs in this AD site |
| `-H`, `--host FQDN` | Check this host instead of discovering DCs (repeatable) |
| `--gc` | Also check the Global Catalog over LDAPS (3269) |
| `--starttls` | Also check StartTLS on LDAP (389) |
| `-w`, `--warn-days N` | Warning window in days (default 30) |
| `-c`, `--ca-file FILE` | Trust these CA certificates (e.g. your AD CS root) instead of the system store |
| `-d`, `--dns-server IP` | Query this DNS server, for machines that don't use AD DNS |
| `-o`, `--outdir DIR` | Where to save certificates (default: current directory) |
| `-j`, `--jobs N` | DCs checked at once (default 10) |
| `-t`, `--timeout N` | Seconds per connection (default 5) |
| `--csv`, `--json` | Machine-readable output, e.g. for Splunk or a Grafana panel |

Example report:

```
=== corp.example.com ===
[OK           ] dc01.corp.example.com:636 (LDAPS)  expires 2027-12-01 (363 days)  trusted, name match
                  CN=dc01.corp.example.com  SANs: dc01.corp.example.com,corp.example.com
                  issuer: Corp Issuing CA  key: RSA 2048  sig: sha256WithRSAEncryption  serial: 1A2B…
[NAME-MISMATCH] dc02.corp.example.com:636 (LDAPS)  expires 2027-03-14 (101 days)  trusted, name no match
                  CN=dc02  SANs: none
                  issuer: Corp Issuing CA  key: RSA 2048  sig: sha256WithRSAEncryption  serial: 3C4D…
```

The subject, SANs, issuer, key, signature algorithm and serial are what you need to request a
replacement certificate.

## Requirements

Linux with Bash 4.3 or later, OpenSSL 1.1.1 or later, coreutils `timeout` and GNU `date`, and `dig`
(bind-utils on Fedora/RHEL, bind on Arch). `dig` isn't needed with `--host` unless `--dns-server` is set.

## Testing

`tests/run-fixtures.sh` (run as root) starts local TLS servers on 127.0.0.x that act as DCs in every state
above: valid, expired, wrong name, self-signed, 12 hours left, 20 days left, nothing listening, and two
DCs named `dc01` in different domains. It adds their names to `/etc/hosts`; `run-fixtures.sh stop` removes
them.

```bash
sudo tests/run-fixtures.sh
./ad-ldaps-cert-check.sh --ca-file /tmp/ldaps-fixtures/ca.crt --gc \
  -H dc01.corp.test -H dc01.partner.test -H dc02.corp.test -H dc03.corp.test \
  -H dc04.corp.test -H dc05.corp.test -H dc06.corp.test -H dc07.corp.test
sudo tests/run-fixtures.sh stop
```

Tested against those fixtures on OpenSSL 3.0, and against a Windows Server 2025 DC (LDAPS, Global Catalog
and StartTLS) on OpenSSL 4.1.

## Changes in 1.2

- Fixed: DCs with the same short name in different domains overwrote each other's file. Files are now
  named by FQDN (`dc01.corp.example.com.pem`), with the port added for 3269 and 389.
- Fixed: results printed under the wrong domain heading when checking more than one domain.
- Fixed: a certificate with less than a day left showed as EXPIRED.
- Fixed: the exit status was always 0.
- Fixed: dig error lines (`;; communications error …`) could be taken as DC names.
- Fixed: the final list showed every `.pem` in the folder, including stale ones.
- Added: trust and name checks, SNI, the saved chain, certificate details, `--gc`, `--starttls`,
  `--site`, `--host`, `--ca-file`, `--dns-server`, `--warn-days`, `--jobs`, `--csv` and `--json`,
  domains as arguments, and checks for the tools it needs.

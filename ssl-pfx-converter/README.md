# ssl-pfx-converter

Breaks a PFX/P12 certificate bundle, such as one downloaded from Venafi, into the individual files that
web servers, load balancers and appliances ask for: the private key in several formats, the
certificate, the CA chain split into root and intermediates, and a full chain.

![Bash](https://img.shields.io/badge/Bash-4%2B-4EAA25?logo=gnubash&logoColor=white)
![OpenSSL 3 and 4](https://img.shields.io/badge/OpenSSL-3.x_%7C_4.x-721412?logo=openssl&logoColor=white)
![shellcheck](https://img.shields.io/badge/shellcheck-clean-brightgreen)

## Usage

Put the PFX files in a folder and run the script there. It prompts once for the password:

```bash
cd ~/certs
ssl-pfx-converter.sh
```

Or name the files, or pass the password through the environment for unattended runs:

```bash
ssl-pfx-converter.sh web01.pfx api.p12
PFX_PASSWORD='…' ssl-pfx-converter.sh
```

| Option | Meaning |
|---|---|
| `-f`, `--force` | Overwrite outputs that already exist (by default that file is skipped) |
| `-h`, `--help` | Show help |
| `-V`, `--version` | Show the version |

If a file doesn't take the password you entered, the script asks for that file's password once,
then goes back to the first password for the next file. It exits with status 1 if any file failed
or was skipped, and lists them.

## Outputs

For `web01.pfx`:

| File | Contents |
|---|---|
| `web01-priv.key` | Private key, **unencrypted**, PKCS#8 (`BEGIN PRIVATE KEY`) |
| `web01.key` | Private key, encrypted with AES-256 using the PFX password |
| `web01-traditional-private.key` | Private key, **unencrypted**, traditional format (`BEGIN RSA PRIVATE KEY` or `BEGIN EC PRIVATE KEY`), for older software |
| `web01.pem` | The certificate |
| `web01-cachain.pem` | The CA certificates from the PFX |
| `web01-root-ca.crt` | The self-signed root CA, if the PFX includes it |
| `web01-intermediate-ca.crt`, `-intermediate-ca-2.crt`, … | Each intermediate CA |
| `web01-fullchain.pem` | The certificate followed by its intermediates in issuing order, as nginx, Nginx Proxy Manager and HAProxy expect |
| `web01.p12` | The keystore re-encrypted by `keytool` with current algorithms (only if Java's `keytool` is installed) |

Every output is created readable by your user only (mode 600), since three of them hold the private key.

## What it checks

- **The key matches the certificate**, by comparing their public keys. A mismatch fails that file.
- **The chain order.** Venafi can order the chain root-first or end-entity-first; the full chain is
  built by following each certificate's issuer, so either works. A missing root is reported as a warning.
- **Legacy encryption.** PFX files exported with RC2 or 3DES (older Windows and some Venafi policies)
  are refused by OpenSSL 3 and later unless read with `-legacy`. The script detects this and retries
  automatically, and the re-encrypted `.p12` opens without it.

RSA, EC and Ed25519 keys are supported. Ed25519 has no traditional format, so that one file is skipped
with a warning.

## Security

- The password is passed to `openssl` and `keytool` through an environment variable, never on a command
  line, where any user on the machine could read it with `ps`. No temporary file holds it.
- The unencrypted keys are only as safe as the folder they're in. Move them where they're needed and
  delete the rest.

## Requirements

- Bash 4 or later, OpenSSL 3.x or 4.x (1.1.1 works except for legacy-encrypted files)
- Optional: Java's `keytool` for the re-encrypted `.p12`

## Testing

`tests/make-fixtures.sh <dir>` builds test PFX files: an RSA leaf with a three-level chain stored out of
order, an EC leaf without its root, a self-signed certificate with an uppercase `.PFX` extension and a
space in its name, an Ed25519 `.p12`, a legacy-encrypted PFX, and one with a different password. Their
password is `Test123` (`other.pfx`: `Other456`).

```bash
bash tests/make-fixtures.sh /tmp/pfx-test && cd /tmp/pfx-test
PFX_PASSWORD=Test123 ~/Utilities/ssl-pfx-converter/ssl-pfx-converter.sh
```

Expected: 5 files processed and `other.pfx` failing on its password. Tested with OpenSSL 3.0.13 and 4.1.1.

## Changes in 1.3

- Fixed: a PFX with no CA chain stopped the whole run, so later files were never processed.
- Fixed: EC keys failed (`openssl rsa` only reads RSA keys); now uses `openssl pkey`.
- Fixed: the password was visible in the process list, and a world-readable temporary file held it.
- Fixed: the traditional-format private key was created world-readable.
- Fixed: "All PFX files processed successfully" printed even when files failed.
- Added: automatic `-legacy` for old encryption, key/certificate match check, `-fullchain.pem`,
  `.p12` and uppercase extensions, file arguments, `PFX_PASSWORD`, `--force`, re-prompt per file.
- The output file names from 1.2 are unchanged.

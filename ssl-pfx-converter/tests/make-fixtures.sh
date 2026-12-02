#!/usr/bin/env bash
# Builds test PFX files in the directory given as $1. Password: Test123 (other.pfx: Other456).
set -euo pipefail
out=$1
mkdir -p "$out"
tmp=$(mktemp -d)
cd "$tmp"
q() { "$@" >/dev/null 2>&1; }

ca_ext="basicConstraints=critical,CA:TRUE"
# Root -> Intermediate 1 -> Intermediate 2 -> leaf (RSA)
q openssl req -x509 -newkey rsa:2048 -nodes -keyout root.key -out root.crt -subj "/CN=Test Root CA" -days 30 -addext "$ca_ext"
q openssl req -newkey rsa:2048 -nodes -keyout i1.key -out i1.csr -subj "/CN=Test Intermediate 1"
q openssl x509 -req -in i1.csr -CA root.crt -CAkey root.key -CAcreateserial -out i1.crt -days 30 -extfile <(echo "$ca_ext")
q openssl req -newkey rsa:2048 -nodes -keyout i2.key -out i2.csr -subj "/CN=Test Intermediate 2"
q openssl x509 -req -in i2.csr -CA i1.crt -CAkey i1.key -CAcreateserial -out i2.crt -days 30 -extfile <(echo "$ca_ext")
q openssl req -newkey rsa:2048 -nodes -keyout leaf.key -out leaf.csr -subj "/CN=rsa.example.test"
q openssl x509 -req -in leaf.csr -CA i2.crt -CAkey i2.key -CAcreateserial -out leaf.crt -days 30
# Chain stored out of order (root first) to test the full-chain walk.
cat root.crt i1.crt i2.crt > chain-shuffled.pem
openssl pkcs12 -export -inkey leaf.key -in leaf.crt -certfile chain-shuffled.pem -out "$out/rsa-chain.pfx" -passout pass:Test123

# EC leaf issued by Intermediate 2, chain without the root
q openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ec.key -out ec.csr -subj "/CN=ec.example.test"
q openssl x509 -req -in ec.csr -CA i2.crt -CAkey i2.key -CAcreateserial -out ec.crt -days 30
cat i2.crt i1.crt > chain-noroot.pem
openssl pkcs12 -export -inkey ec.key -in ec.crt -certfile chain-noroot.pem -out "$out/ec-noroot.pfx" -passout pass:Test123

# Self-signed, no chain, uppercase extension
q openssl req -x509 -newkey rsa:2048 -nodes -keyout ss.key -out ss.crt -subj "/CN=selfsigned.test" -days 30
openssl pkcs12 -export -inkey ss.key -in ss.crt -out "$out/Self Signed.PFX" -passout pass:Test123

# Ed25519 as .p12
q openssl req -x509 -newkey ed25519 -nodes -keyout ed.key -out ed.crt -subj "/CN=ed25519.test" -days 30
openssl pkcs12 -export -inkey ed.key -in ed.crt -out "$out/ed25519.p12" -passout pass:Test123

# Legacy encryption (RC2-40 / 3DES), as older Windows exports
if openssl pkcs12 -export -legacy -inkey leaf.key -in leaf.crt -certfile chain-shuffled.pem \
    -out "$out/legacy.pfx" -passout pass:Test123 2>/dev/null; then
    echo "legacy fixture: built"
else
    echo "legacy fixture: SKIPPED (no legacy provider here)"
fi

# Different password
openssl pkcs12 -export -inkey leaf.key -in leaf.crt -out "$out/other.pfx" -passout pass:Other456

rm -rf "$tmp"
ls -1 "$out"

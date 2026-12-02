#!/usr/bin/env bash
# Starts local TLS servers that act as domain controllers in every state the checker reports.
# Needs root (binds port 636 on 127.0.0.x and adds names to /etc/hosts). Stop with: run-fixtures.sh stop
# Then: ad-ldaps-cert-check.sh --ca-file "$DIR/ca.crt" -H dc01.corp.test -H dc01.partner.test ...
set -euo pipefail
DIR=${FIXTURE_DIR:-/tmp/ldaps-fixtures}
MARK="# ad-ldaps-cert-check fixtures"

if [[ "${1:-}" == stop ]]; then
  pkill -f "s_server.*${DIR}" || true
  sed -i "/${MARK}/d" /etc/hosts
  exit 0
fi

rm -rf "$DIR"; mkdir -p "$DIR/db"; cd "$DIR"
q() { "$@" >/dev/null 2>&1; }
touch db/index; echo 1000 > db/serial
cat > ca.cnf <<'EOF'
[ca]
default_ca = test
[test]
dir = .
database = db/index
serial = db/serial
new_certs_dir = db
default_md = sha256
policy = any
copy_extensions = copy
unique_subject = no
[any]
commonName = supplied
[srv]
basicConstraints = CA:FALSE
extendedKeyUsage = serverAuth
EOF
q openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -subj "/CN=Fixture Test CA" -days 30 \
  -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign"

# name  ip  san  start  end   (dates as YYYYMMDDHHMMSSZ; "" = now / +1 year)
issue() {
  local name=$1 san=$2 start=$3 end=$4
  q openssl req -newkey rsa:2048 -nodes -keyout "$name.key" -out "$name.csr" -subj "/CN=$san" -addext "subjectAltName=DNS:$san"
  q openssl ca -batch -config ca.cnf -extensions srv -cert ca.crt -keyfile ca.key -in "$name.csr" -out "$name.crt" \
    -startdate "${start:-$(date -u -d '-1 day' +%Y%m%d%H%M%SZ)}" -enddate "${end:-$(date -u -d '+1 year' +%Y%m%d%H%M%SZ)}"
}

issue dc01.corp.test    dc01.corp.test    "" ""
issue dc01.partner.test dc01.partner.test "" ""
issue dc02.corp.test    dc02.corp.test    20240101000000Z 20240201000000Z
issue dc03.corp.test    dc99.corp.test    "" ""
issue dc05.corp.test    dc05.corp.test    "" "$(date -u -d '+12 hours' +%Y%m%d%H%M%SZ)"
issue dc07.corp.test    dc07.corp.test    "" "$(date -u -d '+20 days' +%Y%m%d%H%M%SZ)"
q openssl req -x509 -newkey rsa:2048 -nodes -keyout dc04.corp.test.key -out dc04.corp.test.crt \
  -subj "/CN=dc04.corp.test" -addext "subjectAltName=DNS:dc04.corp.test" -days 365

sed -i "/${MARK}/d" /etc/hosts
i=2
for h in dc01.corp.test dc01.partner.test dc02.corp.test dc03.corp.test dc04.corp.test dc05.corp.test dc06.corp.test dc07.corp.test; do
  ip=127.0.0.$i
  echo "$ip $h ${MARK}" >> /etc/hosts
  if [[ -f "$h.crt" ]]; then
    nohup openssl s_server -quiet -accept "$ip:636" -cert "$DIR/$h.crt" -key "$DIR/$h.key" -cert_chain "$DIR/ca.crt" -naccept 1000 >/dev/null 2>&1 &
  fi
  i=$((i + 1))
done
# Global Catalog port on dc01.corp.test
nohup openssl s_server -quiet -accept "127.0.0.2:3269" -cert "$DIR/dc01.corp.test.crt" -key "$DIR/dc01.corp.test.key" -naccept 1000 >/dev/null 2>&1 &
sleep 1
echo "fixtures up in $DIR (dc06.corp.test has nothing listening)"

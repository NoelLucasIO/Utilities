#!/usr/bin/env bash
# Finds every Active Directory domain controller through the DNS SRV records each DC registers
# (_ldap._tcp.dc._msdcs.<domain>), connects to each one over LDAPS in parallel, saves its certificate
# and chain, and checks:
#   - expiry: EXPIRED, or WARNING within --warn-days (default 30)
#   - trust: the chain verifies against the system trust store or --ca-file
#   - name: the certificate covers the DC's FQDN (the most common reason LDAPS clients fail)
# Optionally also checks the Global Catalog over LDAPS (3269) and StartTLS on 389.
# Output: a report on screen (or CSV/JSON), plus <dc-fqdn>.pem and <dc-fqdn>-chain.pem per DC.
# Exit status: 0 all OK, 1 any WARNING, 2 any EXPIRED, UNTRUSTED, NAME-MISMATCH or FAIL.
#
# MIT License
# Copyright (c) 2026 Noel Lucas noel@noellucas.io
SCRIPT_VERSION="1.2 2026-12-02"

set -euo pipefail

# --- Defaults (override with options) ---
DOMAINS=(
  "corp.example.com"
  "partner.example.com"
)
SITE=""
WARN_DAYS=30
TIMEOUT=5
JOBS=10
CA_FILE=""
DNS_SERVER=""
OUTDIR="$(pwd)"
FORMAT="text"
CHECK_GC=false
CHECK_STARTTLS=false
HOSTS=()
SEP=$'\x1f'

usage() {
  cat <<EOF
ad-ldaps-cert-check ${SCRIPT_VERSION}

Usage: $(basename "$0") [options] [domain ...]

Finds the domain controllers of each domain through DNS and checks their LDAPS certificates.
With no domains, checks the DOMAINS list at the top of the script.

Options:
  -s, --site SITE        Only DCs in this AD site
  -H, --host FQDN        Check this host instead of discovering DCs (repeatable)
      --gc               Also check the Global Catalog over LDAPS (port 3269)
      --starttls         Also check StartTLS on LDAP (port 389)
  -w, --warn-days N      Warn when a certificate expires within N days (default ${WARN_DAYS})
  -c, --ca-file FILE     Trust these CA certificates instead of the system trust store
  -d, --dns-server IP    Query this DNS server (for machines that don't use AD DNS)
  -o, --outdir DIR       Where to save certificates (default: current directory)
  -j, --jobs N           DCs checked at once (default ${JOBS})
  -t, --timeout N        Seconds per connection (default ${TIMEOUT})
      --csv | --json     Machine-readable output instead of the report
  -h, --help             Show this help
  -V, --version          Show the version

Exit status: 0 all OK, 1 any WARNING, 2 any EXPIRED, UNTRUSTED, NAME-MISMATCH or FAIL.
EOF
}

# --- DC discovery ---
dig_cmd() {
  local server=()
  [[ -n "${DNS_SERVER}" ]] && server=("@${DNS_SERVER}")
  dig ${server[@]+"${server[@]}"} +short +time="${TIMEOUT}" +tries=2 "$@" 2>/dev/null || true
}

# Keeps only well-formed SRV answers ("priority weight port target"): newer dig prints errors such as
# ";; communications error ... timed out" on stdout even with +short.
parse_srv() {
  awk 'NF == 4 && $1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/ && $3 ~ /^[0-9]+$/ { print $4 }' \
    | sed 's/\.$//' | sort -u
}

discover_dcs() {
  local domain="$1" query
  if [[ -n "${SITE}" ]]; then
    query="_ldap._tcp.${SITE}._sites.dc._msdcs.${domain}"
  else
    query="_ldap._tcp.dc._msdcs.${domain}"
  fi
  dig_cmd "${query}" SRV | parse_srv
}

# --- Checking one DC on one port ---
# Writes one result line, fields separated by US (0x1F): tab can't be used, because bash's read
# treats it as whitespace and collapses empty fields.
# Fields:
# domain host port service status expires days trust name subject sans issuer key sigalg serial file
field() { sed -n "s/^ *$1 *= *//p" | head -1; }

check_one() {
  # Runs in the background: a failed lookup (grep with no match, say) must not end it early.
  set +e +o pipefail
  local domain="$1" host="$2" port="$3" service="$4" result="$5"
  local base="${OUTDIR}/${host}" connect="${host}" work
  [[ "${port}" != 636 ]] && base="${OUTDIR}/${host}-${port}"
  work=$(mktemp -d "${WORKDIR}/check.XXXXXX")

  local status expires="" days="" trust="" name="" subject="" sans="" issuer="" key="" sigalg="" serial="" file=""

  emit() {
    printf "%s${SEP}" "${domain}" "${host}" "${port}" "${service}" "${status}" "${expires}" "${days}" \
      "${trust}" "${name}" "${subject}" "${sans}" "${issuer}" "${key}" "${sigalg}" "${serial}" >"${result}"
    printf '%s\n' "${file}" >>"${result}"
  }

  # With a separate DNS server, the system resolver may not know the DC: connect to its address.
  if [[ -n "${DNS_SERVER}" ]]; then
    connect=$(dig_cmd "${host}" A | grep -E '^[0-9.]+$' | head -1)
    if [[ -z "${connect}" ]]; then
      status="FAIL"; trust="could not resolve ${host}"; emit; return 0
    fi
  fi

  local starttls=()
  [[ "${service}" == "StartTLS" ]] && starttls=(-starttls ldap)
  timeout "${TIMEOUT}" openssl s_client -connect "${connect}:${port}" -servername "${host}" \
    -showcerts ${starttls[@]+"${starttls[@]}"} </dev/null >"${work}/s_client.out" 2>"${work}/s_client.err" || true

  sed -n '/-----BEGIN CERTIFICATE-----/,/-----END CERTIFICATE-----/p' "${work}/s_client.out" >"${work}/chain.pem"
  if ! openssl x509 -in "${work}/chain.pem" -out "${work}/leaf.pem" 2>/dev/null; then
    status="FAIL"
    trust=$(grep -m1 -iE 'refused|timed out|no route|unknown|errno|alert|handshake' "${work}/s_client.err" \
      | sed 's/^[0-9A-F]*:error:[^:]*:[^:]*:[^:]*://; s/:.*//' | cut -c1-80)
    [[ -z "${trust}" ]] && trust="no certificate (connection failed or timed out)"
    emit; return 0
  fi
  cp "${work}/leaf.pem" "${base}.pem"
  cp "${work}/chain.pem" "${base}-chain.pem"
  file="${base}.pem"

  local leaf="${work}/leaf.pem" text
  text=$(openssl x509 -in "${leaf}" -noout -text -nameopt multiline)
  subject=$(openssl x509 -in "${leaf}" -noout -subject -nameopt multiline | field commonName)
  issuer=$(openssl x509 -in "${leaf}" -noout -issuer -nameopt multiline | field commonName)
  sans=$(grep -A1 'Subject Alternative Name' <<<"${text}" | tail -1 | sed 's/^ *//; s/DNS://g; s/IP Address://g; s/, /,/g')
  sigalg=$(grep -m1 'Signature Algorithm' <<<"${text}" | sed 's/.*: //')
  key=$(grep -m1 'Public Key Algorithm' <<<"${text}" | sed 's/.*: //; s/rsaEncryption/RSA/; s/id-ecPublicKey/EC/')
  key="${key} $(grep -m1 -oE '\(([0-9]+) bit\)' <<<"${text}" | tr -dc '0-9')"
  serial=$(openssl x509 -in "${leaf}" -noout -serial | cut -d= -f2)

  local enddate
  enddate=$(openssl x509 -in "${leaf}" -noout -enddate | cut -d= -f2)
  expires=$(date -u -d "${enddate}" +%Y-%m-%d)
  days=$(( ($(date -d "${enddate}" +%s) - $(date +%s)) / 86400 ))

  # Trust is judged apart from time, so an expired certificate is reported as EXPIRED, not UNTRUSTED.
  local ca=()
  [[ -n "${CA_FILE}" ]] && ca=(-CAfile "${CA_FILE}")
  if trust=$(openssl verify ${ca[@]+"${ca[@]}"} -no_check_time -purpose sslserver \
      -untrusted "${work}/chain.pem" "${leaf}" 2>&1); then
    trust="trusted"
  else
    trust=$(grep -m1 -E '^error [0-9]+' <<<"${trust}" | sed 's/^error [0-9]* at [0-9]* depth lookup: //')
    [[ -z "${trust}" ]] && trust="not trusted"
  fi

  if openssl x509 -in "${leaf}" -noout -checkhost "${host}" | grep -q 'does match'; then
    name="match"
  else
    name="no match"
  fi

  if ! openssl x509 -in "${leaf}" -noout -checkend 0 >/dev/null; then
    status="EXPIRED"
  elif [[ "${trust}" != "trusted" ]]; then
    status="UNTRUSTED"
  elif [[ "${name}" != "match" ]]; then
    status="NAME-MISMATCH"
  elif ! openssl x509 -in "${leaf}" -noout -checkend $(( WARN_DAYS * 86400 )) >/dev/null; then
    status="WARNING"
  else
    status="OK"
  fi
  emit
}

# --- Output ---
json_escape() { local s=${1//\\/\\\\}; s=${s//\"/\\\"}; printf '%s' "${s//$'\t'/ }"; }

report_text() {
  local last="" domain host port service status expires days trust name subject sans issuer key sigalg serial file
  while IFS="${SEP}" read -r domain host port service status expires days trust name subject sans issuer key sigalg serial file; do
    if [[ "${domain}" != "${last}" ]]; then
      echo ""
      echo "=== ${domain} ==="
      last="${domain}"
    fi
    local color="" nc=""
    if [[ -t 1 ]]; then
      nc=$'\033[0m'
      case "${status}" in
        OK) color=$'\033[0;32m' ;;
        WARNING) color=$'\033[1;33m' ;;
        *) color=$'\033[0;31m' ;;
      esac
    fi
    if [[ "${status}" == "FAIL" ]]; then
      printf '%s[%-13s]%s %s:%s (%s)  %s\n' "${color}" "${status}" "${nc}" "${host}" "${port}" "${service}" "${trust}"
      continue
    fi
    printf '%s[%-13s]%s %s:%s (%s)  expires %s (%s days)  %s, name %s\n' \
      "${color}" "${status}" "${nc}" "${host}" "${port}" "${service}" "${expires}" "${days}" "${trust}" "${name}"
    printf '                  CN=%s  SANs: %s\n' "${subject:--}" "${sans:-none}"
    printf '                  issuer: %s  key: %s  sig: %s  serial: %s\n' "${issuer:--}" "${key}" "${sigalg}" "${serial}"
  done
}

report_csv() {
  echo "domain,host,port,service,status,expires,days_left,trust,name,subject_cn,sans,issuer_cn,key,signature,serial,file"
  local f out i
  while IFS="${SEP}" read -r -a f; do
    out=""
    for ((i = 0; i < 16; i++)); do
      local v="${f[i]:-}"
      out+="\"${v//\"/\"\"}\","
    done
    echo "${out%,}"
  done
}

report_json() {
  local keys=(domain host port service status expires days_left trust name subject_cn sans issuer_cn key signature serial file)
  local f first=true i
  echo "["
  while IFS="${SEP}" read -r -a f; do
    ${first} || echo ","
    first=false
    printf '  {'
    for ((i = 0; i < 16; i++)); do
      ((i > 0)) && printf ', '
      if [[ ${keys[i]} == port || ( ${keys[i]} == days_left && -n "${f[i]:-}" ) ]]; then
        printf '"%s": %s' "${keys[i]}" "${f[i]}"
      else
        printf '"%s": "%s"' "${keys[i]}" "$(json_escape "${f[i]:-}")"
      fi
    done
    printf '}'
  done
  echo ""
  echo "]"
}

# --- Main ---
main() {
  local args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -s|--site) SITE="$2"; shift ;;
      -H|--host) HOSTS+=("$2"); shift ;;
      --gc) CHECK_GC=true ;;
      --starttls) CHECK_STARTTLS=true ;;
      -w|--warn-days) WARN_DAYS="$2"; shift ;;
      -c|--ca-file) CA_FILE="$2"; shift ;;
      -d|--dns-server) DNS_SERVER="$2"; shift ;;
      -o|--outdir) OUTDIR="$2"; shift ;;
      -j|--jobs) JOBS="$2"; shift ;;
      -t|--timeout) TIMEOUT="$2"; shift ;;
      --csv) FORMAT="csv" ;;
      --json) FORMAT="json" ;;
      -h|--help) usage; exit 0 ;;
      -V|--version) echo "${SCRIPT_VERSION}"; exit 0 ;;
      -*) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
      *) args+=("$1") ;;
    esac
    shift
  done
  [[ ${#args[@]} -gt 0 ]] && DOMAINS=("${args[@]}")
  [[ "${WARN_DAYS}" =~ ^[0-9]+$ && "${JOBS}" =~ ^[1-9][0-9]*$ && "${TIMEOUT}" =~ ^[1-9][0-9]*$ ]] \
    || { echo "--warn-days, --jobs and --timeout take whole numbers" >&2; exit 2; }
  [[ -z "${CA_FILE}" || -r "${CA_FILE}" ]] || { echo "Can't read CA file: ${CA_FILE}" >&2; exit 2; }

  local tool tools=(openssl timeout)
  # dig is only needed to discover DCs or to resolve through --dns-server.
  [[ ${#HOSTS[@]} -eq 0 || -n "${DNS_SERVER}" ]] && tools+=(dig)
  for tool in "${tools[@]}"; do
    command -v "${tool}" >/dev/null || { echo "Error: ${tool} is not installed" >&2; exit 2; }
  done
  mkdir -p "${OUTDIR}"

  WORKDIR=$(mktemp -d)
  trap 'rm -rf "${WORKDIR}"' EXIT

  # Targets: "domain<TAB>host" lines.
  local targets=() domain dc dcs
  if [[ ${#HOSTS[@]} -gt 0 ]]; then
    for dc in "${HOSTS[@]}"; do targets+=("${dc#*.}"$'\t'"${dc}"); done
  else
    for domain in "${DOMAINS[@]}"; do
      mapfile -t dcs < <(discover_dcs "${domain}")
      if [[ ${#dcs[@]} -eq 0 ]]; then
        echo "[WARN] No DCs found for ${domain} (or the DNS query failed)" >&2
        continue
      fi
      [[ "${FORMAT}" == "text" ]] && echo "Found ${#dcs[@]} DC(s) in ${domain}${SITE:+ (site ${SITE})}" >&2
      for dc in "${dcs[@]}"; do targets+=("${domain}"$'\t'"${dc}"); done
    done
  fi
  if [[ ${#targets[@]} -eq 0 ]]; then
    echo "Nothing to check." >&2
    exit 2
  fi

  local checks=() t
  for t in "${targets[@]}"; do
    checks+=("${t}"$'\t'"636"$'\t'"LDAPS")
    ${CHECK_GC} && checks+=("${t}"$'\t'"3269"$'\t'"GC")
    ${CHECK_STARTTLS} && checks+=("${t}"$'\t'"389"$'\t'"StartTLS")
  done

  [[ "${FORMAT}" == "text" ]] && echo "ad-ldaps-cert-check v${SCRIPT_VERSION}: ${#checks[@]} check(s), ${JOBS} at a time" >&2
  local n=0 running=0 host port service
  for t in "${checks[@]}"; do
    IFS=$'\t' read -r domain host port service <<<"${t}"
    n=$((n + 1))
    # Placeholder, replaced when the check finishes, so a check that dies still shows up as FAIL.
    printf "%s${SEP}%s${SEP}%s${SEP}%s${SEP}FAIL${SEP}${SEP}${SEP}check did not finish${SEP}${SEP}${SEP}${SEP}${SEP}${SEP}${SEP}${SEP}\n" \
      "${domain}" "${host}" "${port}" "${service}" >"${WORKDIR}/result.$(printf '%05d' "${n}")"
    check_one "${domain}" "${host}" "${port}" "${service}" "${WORKDIR}/result.$(printf '%05d' "${n}")" &
    running=$((running + 1))
    if [[ ${running} -ge ${JOBS} ]]; then
      wait -n || true
      running=$((running - 1))
    fi
  done
  wait || true

  local results
  results=$(cat "${WORKDIR}"/result.* 2>/dev/null | sort -t"${SEP}" -k1,1 -k2,2 -k3,3n)
  case "${FORMAT}" in
    csv) report_csv <<<"${results}" ;;
    json) report_json <<<"${results}" ;;
    *)
      report_text <<<"${results}"
      echo ""
      echo "Certificates saved to ${OUTDIR}:"
      cut -d"${SEP}" -f16 <<<"${results}" | grep -v '^$' | sed 's/^/  /' || echo "  (none)"
      ;;
  esac

  local statuses
  statuses=$(cut -d"${SEP}" -f5 <<<"${results}")
  if grep -qvE '^(OK|WARNING)$' <<<"${statuses}"; then
    exit 2
  elif grep -q '^WARNING$' <<<"${statuses}"; then
    exit 1
  fi
  exit 0
}

# Run unless sourced (the tests source it to reach the functions).
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi

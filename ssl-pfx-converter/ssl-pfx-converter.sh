#!/usr/bin/env bash
# MIT License
# Copyright (c) 2026 Noel Lucas, noel@noellucas.io
#
# Description
# Converts PFX/P12 certificate bundles into their individual parts: private key (encrypted,
# unencrypted and traditional format), certificate, CA chain split into root and intermediates,
# a full chain for web servers, and a re-encrypted PKCS12 keystore.
# Processes every .pfx and .p12 file in the current directory, or the files given as arguments.
# Prompts once for the password and re-prompts only for a file that doesn't accept it.
# Contact Noel Lucas at noel@noellucas.io for questions.
SCRIPT_VERSION="1.3 2026-12-02"

set -euo pipefail
# Outputs include unencrypted private keys: create every file readable by the owner only.
umask 077

usage() {
    cat <<EOF
ssl-pfx-converter ${SCRIPT_VERSION}

Usage: $(basename "$0") [-f|--force] [file.pfx ...]

With no files, processes every .pfx and .p12 file in the current directory.

Options:
  -f, --force    Overwrite outputs that already exist (default: skip that file)
  -h, --help     Show this help
  -V, --version  Show the version

Environment:
  PFX_PASSWORD   Password for the files, for unattended runs (otherwise you're prompted once)
EOF
}

if [ -t 1 ]; then
    RED='\033[0;31m' GREEN='\033[0;32m' YELLOW='\033[1;33m' CYAN='\033[0;36m' NC='\033[0m'
else
    RED='' GREEN='' YELLOW='' CYAN='' NC=''
fi
ok()   { echo -e "${GREEN}  ✓ $*${NC}"; }
warn() { echo -e "${YELLOW}  ⚠ $*${NC}"; }
err()  { echo -e "${RED}  ✗ $*${NC}"; }

FORCE=false
files=()
while [ $# -gt 0 ]; do
    case $1 in
        -f|--force) FORCE=true ;;
        -h|--help) usage; exit 0 ;;
        -V|--version) echo "$SCRIPT_VERSION"; exit 0 ;;
        --) shift; files+=("$@"); break ;;
        -*) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
        *) files+=("$1") ;;
    esac
    shift
done

if ! command -v openssl >/dev/null; then
    echo -e "${RED}Error: openssl is not installed${NC}" >&2
    exit 1
fi
if command -v keytool >/dev/null; then
    HAVE_KEYTOOL=true
else
    echo -e "${YELLOW}Warning: keytool is not installed. Skipping the PKCS12 keystore.${NC}"
    HAVE_KEYTOOL=false
fi

if [ ${#files[@]} -eq 0 ]; then
    shopt -s nullglob nocaseglob
    files=(*.pfx)
    # A .p12 next to a .pfx of the same name is this script's own keystore output: leave it out.
    for f in *.p12; do
        twins=("${f%.*}".[pP][fF][xX])
        [ ${#twins[@]} -eq 0 ] && files+=("$f")
    done
    shopt -u nullglob nocaseglob
fi
if [ ${#files[@]} -eq 0 ]; then
    echo -e "${YELLOW}No .pfx or .p12 files found in the current directory${NC}"
    exit 0
fi

echo -e "${GREEN}Found ${#files[@]} file(s) to process${NC}"
echo ""

# The password reaches openssl and keytool through the environment, never on a command line,
# where any user could read it with ps.
WORKDIR=$(mktemp -d)
trap 'unset PFX_PASS DEFAULT_PASS; rm -rf "$WORKDIR"' EXIT

if [ -n "${PFX_PASSWORD:-}" ]; then
    export PFX_PASS="$PFX_PASSWORD"
    unset PFX_PASSWORD
else
    read -rsp "Enter the PFX password: " PFX_PASS
    echo ""
    export PFX_PASS
fi
DEFAULT_PASS=$PFX_PASS

# Sets LEGACY to (-legacy) for files that use old ciphers (RC2, 3DES, as exported by older Windows),
# which OpenSSL 3 refuses without it. Returns 1 if the password is wrong.
LEGACY=()
check_password() {
    LEGACY=()
    if openssl pkcs12 -in "$1" -noout -passin env:PFX_PASS 2>/dev/null; then
        return 0
    fi
    if openssl pkcs12 -legacy -in "$1" -noout -passin env:PFX_PASS 2>/dev/null; then
        LEGACY=(-legacy)
        return 0
    fi
    return 1
}

p12() { openssl pkcs12 ${LEGACY[@]+"${LEGACY[@]}"} "$@"; }

# Splits the CA chain into root and intermediate files and writes <base>-fullchain.pem: the leaf
# followed by its intermediates in issuing order, as nginx, NPM and HAProxy expect.
split_ca_chain() {
    local chain_file=$1 base=$2 leaf=$3
    local dir="$WORKDIR/chain" count i
    rm -rf "$dir"
    mkdir "$dir"

    count=$(awk -v dir="$dir" '
        /-----BEGIN CERTIFICATE-----/ { n++; f = dir "/cert_" n ".pem" }
        n > 0 && f { print > f }
        /-----END CERTIFICATE-----/ { close(f); f = "" }
        END { print n + 0 }
    ' <(sed 's/\r$//' "$chain_file"))
    echo -e "${CYAN}  Found ${count} certificate(s) in the CA chain${NC}"

    local -a subjects issuers
    local roots=0 intermediates=0 subject issuer cn name
    for ((i = 1; i <= count; i++)); do
        subject=$(openssl x509 -in "$dir/cert_$i.pem" -noout -subject -nameopt RFC2253 | sed 's/^subject= *//')
        issuer=$(openssl x509 -in "$dir/cert_$i.pem" -noout -issuer -nameopt RFC2253 | sed 's/^issuer= *//')
        subjects[i]=$subject
        issuers[i]=$issuer
        cn=$(openssl x509 -in "$dir/cert_$i.pem" -noout -subject -nameopt multiline | sed -n 's/^ *commonName *= *//p')
        if [ "$subject" = "$issuer" ]; then
            roots=$((roots + 1))
            name="${base}-root-ca.crt"
            [ "$roots" -gt 1 ] && name="${base}-root-ca-${roots}.crt"
        else
            intermediates=$((intermediates + 1))
            name="${base}-intermediate-ca.crt"
            [ "$intermediates" -gt 1 ] && name="${base}-intermediate-ca-${intermediates}.crt"
        fi
        openssl x509 -in "$dir/cert_$i.pem" -out "$name" || return 1
        ok "Created ${name} ${CYAN}(${cn:-no CN})"
    done
    [ "$roots" -eq 0 ] && warn "No self-signed root CA in the chain (the chain may be incomplete)"

    # Walk from the leaf's issuer up to, but not including, the root.
    cat "$leaf" > "${base}-fullchain.pem"
    local next used=" " steps=0
    next=$(openssl x509 -in "$leaf" -noout -issuer -nameopt RFC2253 | sed 's/^issuer= *//')
    while [ "$steps" -lt "$count" ]; do
        steps=$((steps + 1))
        local found=""
        for ((i = 1; i <= count; i++)); do
            if [ "${subjects[i]}" = "$next" ] && [[ $used != *" $i "* ]]; then
                found=$i
                break
            fi
        done
        [ -z "$found" ] && break
        [ "${subjects[found]}" = "${issuers[found]}" ] && break
        openssl x509 -in "$dir/cert_$found.pem" >> "${base}-fullchain.pem" || return 1
        used+="$found "
        next=${issuers[found]}
    done
    ok "Created ${base}-fullchain.pem (leaf + intermediates)"
}

outputs_for() {
    local b=$1
    printf '%s\n' "${b}.key" "${b}-priv.key" "${b}-traditional-private.key" "${b}.pem" \
        "${b}-cachain.pem" "${b}-fullchain.pem" "${b}-root-ca.crt" "${b}-intermediate-ca.crt"
    [ "$HAVE_KEYTOOL" = true ] && [ "${2,,}" != "p12" ] && echo "${b}.p12"
    return 0
}

process() {
    local pfx=$1 base ext existing=() names=() f
    base="${pfx%.*}"
    ext="${pfx##*.}"
    # Each file starts from the password entered at the start.
    PFX_PASS=$DEFAULT_PASS

    if [ "$FORCE" = false ]; then
        mapfile -t names < <(outputs_for "$base" "$ext")
        for f in "${names[@]}"; do
            [ -e "$f" ] && existing+=("$f")
        done
        if [ ${#existing[@]} -gt 0 ]; then
            warn "Outputs already exist (${existing[*]}); skipping. Use --force to overwrite."
            return 1
        fi
    fi

    if ! check_password "$pfx"; then
        if [ -t 0 ]; then
            read -rsp "  Password didn't work for ${pfx}. Enter its password: " PFX_PASS
            echo ""
        fi
        if ! check_password "$pfx"; then
            err "Wrong password, or not a PKCS12 file"
            return 1
        fi
    fi
    [ ${#LEGACY[@]} -gt 0 ] && warn "Uses legacy encryption (RC2/3DES); read with -legacy"

    # Unencrypted private key, PKCS#8 (BEGIN PRIVATE KEY). openssl pkey handles RSA, EC and Ed25519.
    if ! p12 -in "$pfx" -nocerts -nodes -passin env:PFX_PASS | openssl pkey -out "${base}-priv.key"; then
        err "No private key in ${pfx}"
        return 1
    fi
    ok "Created ${base}-priv.key (unencrypted, PKCS#8)"

    openssl pkey -in "${base}-priv.key" -aes256 -passout env:PFX_PASS -out "${base}.key" \
        || { err "Failed to create ${base}.key"; return 1; }
    ok "Created ${base}.key (AES-256 encrypted with the PFX password)"

    # Traditional format exists for RSA (PKCS#1) and EC (SEC1) keys, not for Ed25519 or Ed448.
    if openssl pkey -in "${base}-priv.key" -traditional -out "${base}-traditional-private.key" 2>/dev/null; then
        ok "Created ${base}-traditional-private.key (unencrypted, traditional format: PKCS#1 for RSA, SEC1 for EC)"
    else
        rm -f "${base}-traditional-private.key"
        warn "This key type has no traditional format; skipped ${base}-traditional-private.key"
    fi

    if ! p12 -in "$pfx" -clcerts -nokeys -passin env:PFX_PASS | openssl x509 -out "${base}.pem"; then
        err "No certificate in ${pfx}"
        return 1
    fi
    ok "Created ${base}.pem ${CYAN}($(openssl x509 -in "${base}.pem" -noout -subject -nameopt multiline | sed -n 's/^ *commonName *= *//p'))"

    if [ "$(openssl pkey -in "${base}-priv.key" -pubout)" = "$(openssl x509 -in "${base}.pem" -noout -pubkey)" ]; then
        ok "Private key matches the certificate"
    else
        err "Private key does NOT match the certificate"
        return 1
    fi

    if ! p12 -in "$pfx" -cacerts -nokeys -passin env:PFX_PASS \
        | sed -n '/-BEGIN CERTIFICATE-/,/-END CERTIFICATE-/p' > "${base}-cachain.pem"; then
        err "Failed to read the CA chain"
        return 1
    fi
    if [ -s "${base}-cachain.pem" ]; then
        ok "Created ${base}-cachain.pem"
        split_ca_chain "${base}-cachain.pem" "$base" "${base}.pem" || { err "Failed to split the CA chain"; return 1; }
    else
        rm -f "${base}-cachain.pem"
        warn "No CA chain in ${pfx} (self-signed, or exported without the chain)"
        cp "${base}.pem" "${base}-fullchain.pem"
        ok "Created ${base}-fullchain.pem (leaf only)"
    fi

    # keytool re-encrypts the keystore with the JDK's current defaults (AES-256 and PBKDF2 on a
    # modern JDK), which turns a legacy-encrypted PFX into one that OpenSSL 3 and Java read as is.
    # Skipped for .p12 inputs, where the output name would be the input itself.
    if [ "$HAVE_KEYTOOL" = true ] && [ "${ext,,}" != "p12" ]; then
        local log="$WORKDIR/keytool.log"
        rm -f "${base}.p12"
        if keytool -importkeystore -noprompt -srckeystore "$pfx" -srcstoretype PKCS12 \
            -destkeystore "${base}.p12" -deststoretype PKCS12 \
            -srcstorepass:env PFX_PASS -deststorepass:env PFX_PASS >"$log" 2>&1; then
            ok "Created ${base}.p12 (re-encrypted PKCS12 keystore)"
        else
            err "keytool failed to create ${base}.p12:"
            sed 's/^/      /' "$log"
        fi
    fi
    return 0
}

done_count=0
failed=()
for pfx in "${files[@]}"; do
    echo -e "${GREEN}Processing: ${pfx}${NC}"
    if [ ! -f "$pfx" ]; then
        err "No such file"
        failed+=("$pfx")
    elif process "$pfx"; then
        done_count=$((done_count + 1))
    else
        failed+=("$pfx")
    fi
    echo "========================================"
done

echo ""
if [ ${#failed[@]} -eq 0 ]; then
    echo -e "${GREEN}All ${done_count} file(s) processed successfully${NC}"
else
    echo -e "${YELLOW}Processed ${done_count} file(s); ${#failed[@]} failed or skipped: ${failed[*]}${NC}"
    exit 1
fi

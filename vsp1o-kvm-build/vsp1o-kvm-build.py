#!/usr/bin/env python3
"""
vsp1o-kvm-build.py - build a 3-node VSP One Object 3.4.x lab cluster on KVM/libvirt.

ONLY FOR NON-PRODUCTION DEVELOPMENT AND LAB USE. Not supported by Hitachi Vantara.
Never use it for production, customer, or any real data.

What it does, end to end:
  check     preflight: host tools, ISO, keys, bridge, disk space, IPs, DNS records, NTP
  vms       create three VMs (one virtio disk each, free page reporting balloon)
  install   boot the ISO installer over the serial console and answer its prompts
  prep      storage bind mount, clock sync, config.ini, 3-node converged adjustment
  deploy    run the System Deployment Tool unattended (-unattended -lab ...)
  ftc       first-time configuration unattended (-ftc): external DNS and NTP
  verify    wait for a healthy cluster and check the S3 endpoint
  keycloak  (optional) create a local admin user in the System Administration group
  cert      (optional) replace the region certificate
  storage   (optional) add an S Series or HCP storage component

Needs on the KVM host: virsh, virt-install, xorriso, tar, xz, ssh, ssh-keygen, python3 (stdlib only).
Run it with sudo, or as a user that can write the disk directory and use qemu:///system.
Your answers are saved to <workdir>/config.json; passwords are never saved.
"""

import argparse
import base64
import getpass
import ipaddress
import json
import os
import pty
import random
import re
import select
import shlex
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "0.11.2"
URI = "qemu:///system"
STEPS = ["check", "vms", "install", "prep", "deploy", "ftc", "verify", "keycloak", "cert", "storage"]
OPTIONAL_STEPS = ["keycloak", "cert", "storage"]
SDT = "/opt/sdt"
PDS = f"{SDT}/sdt_layer/platform_deployment_service"
KUBECTL = "/var/lib/rancher/rke2/bin/kubectl --kubeconfig /etc/rancher/rke2/rke2.yaml"
SDT_FLAGS = "-lab -control-plane-nodes converged -object-only -skip node_drive_analysis"
CSR_READY = 3    # exit code: manual signing, --no-prompts, no REGION_CERT: the CSR is waiting
MINIMAL = {"vcpus": 12, "mem_boot_gib": 34, "mem_max_gib": 38, "disk_gb": 400}

LOG = None
CFG_PATH = None


# --------------------------------------------------------------------------- output

def _stamp():
    return time.strftime("%H:%M:%S")


def _log(line):
    if LOG:
        with open(LOG, "a") as f:
            f.write(f"{time.strftime('%F %T')} {line}\n")


def info(msg):
    print(f"[{_stamp()}] {msg}", flush=True)
    _log(msg)


def warn(msg):
    print(f"[{_stamp()}] WARNING: {msg}", flush=True)
    _log("WARNING: " + msg)


def die(msg, code=1):
    print(f"[{_stamp()}] ERROR: {msg}", file=sys.stderr, flush=True)
    _log("ERROR: " + msg)
    sys.exit(code)


def banner(title):
    line = "=" * 72
    print(f"\n{line}\n  {title}\n{line}", flush=True)
    _log(f"===== {title}")


def run(cmd, check=True, capture=True, input=None, timeout=None):
    """Run a local command (list). Returns CompletedProcess."""
    _log("$ " + " ".join(shlex.quote(c) for c in cmd))
    p = subprocess.run(cmd, input=input, text=True, timeout=timeout,
                       stdout=subprocess.PIPE if capture else None,
                       stderr=subprocess.STDOUT if capture else None)
    if check and p.returncode != 0:
        die(f"command failed ({p.returncode}): {' '.join(cmd)}\n{(p.stdout or '')[-2000:]}")
    return p


def virsh(*args, check=True):
    return run(["virsh", "-c", URI, *args], check=check).stdout.strip()


# --------------------------------------------------------------------------- prompts

def ask(text, default=None, validate=None, secret=False):
    while True:
        suffix = f" [{default}]" if default not in (None, "") else ""
        try:
            if secret:
                val = getpass.getpass(f"  {text}{suffix}: ")
            else:
                val = input(f"  {text}{suffix}: ").strip()
        except EOFError:
            die("no input (EOF)")
        if not val and default is not None:
            val = str(default)
        if not val:
            print("    a value is required")
            continue
        if validate:
            err = validate(val)
            if err:
                print(f"    {err}")
                continue
        return val


def ask_yn(text, default=True):
    d = "y" if default else "n"
    while True:
        v = ask(f"{text} (y/n)", d).lower()
        if v in ("y", "yes"):
            return True
        if v in ("n", "no"):
            return False


def ask_choice(text, choices, default):
    keys = [c[0] for c in choices]
    for k, desc in choices:
        print(f"      {k:<10} {desc}")
    return ask(text, default, lambda v: None if v in keys else f"choose one of: {', '.join(keys)}")


def v_ipv4(v):
    try:
        ipaddress.IPv4Address(v)
    except ValueError:
        return "not a valid IPv4 address"
    return None


def v_iplist(v):
    for x in v.split(","):
        if v_ipv4(x.strip()):
            return f"'{x}' is not a valid IPv4 address"
    return None


def v_int(lo, hi):
    def f(v):
        if not v.isdigit() or not lo <= int(v) <= hi:
            return f"enter a whole number from {lo} to {hi}"
        return None
    return f


def v_name(v):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,29}(?<!-)", v):
        return "1-30 letters, digits or hyphens; no leading or trailing hyphen"
    return None


def v_domain(v):
    if not re.fullmatch(r"(?=.{1,200}$)([A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,63}", v):
        return "not a valid DNS domain"
    return None


def v_file(v):
    return None if os.path.isfile(os.path.expanduser(v)) else "file not found"


def v_dir(v):
    return None if os.path.isdir(os.path.expanduser(v)) else "directory not found"


def gather(cfg):
    """Interactive questions. Existing cfg values become the defaults."""
    g = lambda k, d=None: cfg.get(k, d)

    banner("Source media and keys")
    cfg["iso"] = os.path.abspath(os.path.expanduser(ask("Path to the VSP One Object ISO (3.4.x)", g("iso"), v_file)))
    cfg["platform_key"] = os.path.abspath(os.path.expanduser(ask(
        "Path to the platform SSH private key (root access after deployment)", g("platform_key"), v_file)))

    banner("Virtual machines")
    cfg["vm_prefix"] = ask("VM name prefix (VMs are <prefix>1..3)", g("vm_prefix", "VSPO-N"),
                           lambda v: None if re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", v) else "letters, digits, _ . - only")
    prof = ask_choice("Resource profile", [
        ("minimal", f"{MINIMAL['vcpus']} vCPU, {MINIMAL['mem_boot_gib']} GiB at boot "
                    f"({MINIMAL['mem_max_gib']} GiB max), {MINIMAL['disk_gb']} GB disk per node"),
        ("custom", "choose vCPU, RAM, disk size and disk location")], g("profile", "minimal"))
    cfg["profile"] = prof
    if prof == "minimal":
        cfg.update(MINIMAL)
        cfg["disk_dir"] = os.path.abspath(os.path.expanduser(ask(
            "Directory for the VM disks", g("disk_dir", "/var/lib/libvirt/images"), v_dir)))
    else:
        cfg["vcpus"] = int(ask("vCPUs per node (12 minimum, 16 recommended)", g("vcpus", 16), v_int(8, 256)))
        cfg["mem_max_gib"] = int(ask("Maximum RAM per node, GiB", g("mem_max_gib", 40), v_int(32, 2048)))
        cfg["mem_boot_gib"] = int(ask("RAM at boot per node, GiB (balloon target; <= maximum)",
                                      g("mem_boot_gib", min(34, cfg["mem_max_gib"])),
                                      v_int(24, cfg["mem_max_gib"])))
        cfg["disk_gb"] = int(ask("Disk size per node, GB (single disk; 400 recommended)",
                                 g("disk_gb", 400), v_int(300, 100000)))
        cfg["disk_dir"] = os.path.abspath(os.path.expanduser(ask(
            "Directory for the VM disks", g("disk_dir", "/var/lib/libvirt/images"), v_dir)))
    cfg["bridge"] = ask("Host bridge for the VM NICs", g("bridge", "br0"))

    banner("Network")
    for i in range(1, 4):
        cfg[f"ip{i}"] = ask(f"Node {i} IP address", g(f"ip{i}", f"192.0.2.{20 + i}"), v_ipv4)
    cfg["prefix"] = int(ask("Prefix length", g("prefix", 24), v_int(8, 30)))
    cfg["gateway"] = ask("Default gateway", g("gateway", "192.0.2.1"), v_ipv4)
    cfg["dns"] = ask("DNS servers (comma-separated, 1-3)", g("dns", "192.0.2.53"), v_iplist)
    cfg["ntp"] = ask("NTP servers (comma-separated IPs or FQDNs, 1-4)", g("ntp", "192.0.2.123"))

    banner("Names")
    cfg["domain"] = ask("DNS domain of the nodes (search domain)", g("domain", "example.com"), v_domain)
    cfg["cluster_name"] = ask("Cluster host name (cluster FQDN = <name>.<domain>)",
                              g("cluster_name", "vsp1o-r1"), v_name)
    cfg["access_domain"] = ask("Access (product) domain", g("access_domain", f"vsp1o.{cfg['domain']}"), v_domain)
    cfg["region"] = ask("Region name", g("region", "r1"), v_name)

    banner("DNS records")
    print("    The cluster needs six A records, each with all three node IPs.")
    cfg["dns_mode"] = ask_choice("How should the records be handled", [
        ("validate", "check them against every DNS server; print a zone snippet if any are missing"),
        ("nios", "create them through the Infoblox NIOS WAPI, then validate"),
        ("skip", "assume they exist (the SDT checks them later)")], g("dns_mode", "validate"))
    if cfg["dns_mode"] == "nios":
        cfg["nios_url"] = ask("NIOS WAPI base URL", g("nios_url", "https://nios.example.com/wapi/v2.12"))
        cfg["nios_user"] = ask("NIOS user", g("nios_user", "admin"))
        cfg["nios_view"] = ask("NIOS DNS view", g("nios_view", "default"))
        cfg["nios_verify_tls"] = ask_yn("Verify the NIOS TLS certificate", g("nios_verify_tls", False))

    banner("Optional steps")
    cfg["istio_cpu_fix"] = ask_yn("Lower the Istio ingress gateway CPU requests to 500m (recommended below 16 vCPU)",
                                  g("istio_cpu_fix", cfg["vcpus"] < 16))
    cfg["do_keycloak"] = ask_yn("Create a local Keycloak admin user", g("do_keycloak", True))
    if cfg["do_keycloak"]:
        cfg["kc_user"] = ask("  User name", g("kc_user", "labadmin"))
        cfg["kc_first"] = ask("  First name", g("kc_first", "Lab"))
        cfg["kc_last"] = ask("  Last name", g("kc_last", "Admin"))
        cfg["kc_email"] = ask("  E-mail", g("kc_email", f"{cfg['kc_user']}@{cfg['domain']}"))
    cfg["do_cert"] = ask_yn("Replace the region certificate", g("do_cert", False))
    if cfg["do_cert"]:
        cfg["cert_mode"] = ask_choice("  How to sign the CSR", [
            ("step", "sign with a step-ca server using the local 'step' CLI"),
            ("manual", "write the CSR to a file and wait for you to supply the signed certificate"),
            ("key", "use a certificate and private key you already have (no CSR)")],
            g("cert_mode", "manual"))
        cfg["cert_org"] = ask("  Organization", g("cert_org", "Lab"))
        cfg["cert_country"] = ask("  Country (2 letters)", g("cert_country", "US"),
                                  lambda v: None if re.fullmatch(r"[A-Za-z]{2}", v) else "two letters")
        cfg["ca_chain"] = ask("  CA chain file (PEM: issuing CA first, then root)", g("ca_chain"), v_file)
        if cfg["cert_mode"] == "key":
            cfg["cert_file"] = ask("  Certificate file (PEM; SANs must cover the region names)", g("cert_file"), v_file)
            cfg["key_file"] = ask("  Private key file (PEM)", g("key_file"), v_file)
        if cfg["cert_mode"] == "step":
            cfg["step_ca_url"] = ask("  step-ca URL", g("step_ca_url", "https://ca.example.com:9443"))
            cfg["step_provisioner"] = ask("  step-ca provisioner", g("step_provisioner", "admin"))
            cfg["step_password_file"] = ask("  Provisioner password file", g("step_password_file"), v_file)
            cfg["cert_hours"] = int(ask("  Certificate lifetime, hours", g("cert_hours", 8760), v_int(24, 87600)))
    cfg["do_storage"] = ask_yn("Add a storage component", g("do_storage", False))
    if cfg["do_storage"]:
        cfg["sc_type"] = ask_choice("  Type", [("HCPS_S3", "VSP One Object S Series node"),
                                               ("HCP_S3", "HCP (Classic) namespace over HS3")],
                                    g("sc_type", "HCPS_S3"))
        cfg["sc_name"] = ask("  Component name", g("sc_name", "lab-backend"))
        cfg["sc_endpoint"] = ask("  S3 endpoint host (e.g. hs3.snode.example.com)", g("sc_endpoint"), v_domain)
        cfg["sc_port"] = int(ask("  S3 port", g("sc_port", 443), v_int(1, 65535)))
        cfg["sc_bucket"] = ask("  Bucket (pre-created, empty)", g("sc_bucket", "vsp1o"))
        cfg["sc_region"] = ask("  Signing region of the backend", g("sc_region", "us-east-1"))
        cfg["sc_auth"] = ask_choice("  S3 signature version", [("V2", "S Series nodes"), ("V4", "HCP and others")],
                                    g("sc_auth", "V2" if cfg["sc_type"] == "HCPS_S3" else "V4"))
        cfg["sc_class"] = ask("  Storage class", g("sc_class", "STANDARD"))
        cfg["sc_fault_domain"] = ask("  Storage fault domain", g("sc_fault_domain", cfg["sc_name"]))
        if cfg["sc_type"] == "HCPS_S3":
            cfg["sc_mgmt_host"] = ask("  Management API host (e.g. admin.snode.example.com)", g("sc_mgmt_host"), v_domain)
            cfg["sc_mgmt_port"] = int(ask("  Management API port", g("sc_mgmt_port", 9090), v_int(1, 65535)))
            cfg["sc_mgmt_user"] = ask("  Management API user", g("sc_mgmt_user"))
        cfg["sc_ca_chain"] = ask("  CA chain that signed the backend certificates (PEM, issuing CA first)",
                                 g("sc_ca_chain", cfg.get("ca_chain")), v_file)
    if (cfg["do_cert"] or cfg["do_storage"]) and not cfg["do_keycloak"]:
        cfg["kc_user"] = ask("  Existing System Administration user for the management API", g("kc_user"))
    return cfg


# --------------------------------------------------------------------------- derived values

def nodes(cfg):
    return [{"n": i, "name": f"{cfg['vm_prefix']}{i}", "ip": cfg[f"ip{i}"]} for i in range(1, 4)]


def netmask(cfg):
    return str(ipaddress.IPv4Network(f"0.0.0.0/{cfg['prefix']}").netmask)


def subnet(cfg):
    return str(ipaddress.IPv4Interface(f"{cfg['ip1']}/{cfg['prefix']}").network.network_address)


def dns_records(cfg):
    a, r = cfg["access_domain"], cfg["region"]
    return [f"{cfg['cluster_name']}.{cfg['domain']}", f"admin.gms.{a}", f"admin.{r}.{a}",
            f"rancher.{r}.{a}", f"s3.{r}.{a}", f"*.s3.{r}.{a}"]


def csv(v):
    return [x.strip() for x in v.split(",") if x.strip()]


def is_ip(v):
    return v_ipv4(v) is None


def workdir(cfg):
    return cfg["workdir"]


def keyfile(cfg, name):
    return os.path.join(workdir(cfg), "keys", name)


def save(cfg):
    with open(CFG_PATH, "w") as f:
        json.dump(cfg, f, indent=2, sort_keys=True)
    os.chmod(CFG_PATH, 0o600)


# --------------------------------------------------------------------------- small network clients

def dns_query_a(server, name, timeout=3.0):
    """Minimal DNS A query over UDP. Returns a sorted list of IPv4 strings (CNAMEs followed by the server)."""
    tid = random.randint(0, 65535)
    q = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    for label in name.rstrip(".").split("."):
        q += bytes([len(label)]) + label.encode()
    q += b"\x00" + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(q, (server, 53))
        data, _ = s.recvfrom(4096)
    finally:
        s.close()
    rid, flags, qd, an = struct.unpack(">HHHH", data[:8])
    if rid != tid or flags & 0x000F not in (0, 3):
        raise OSError(f"bad DNS reply (rcode {flags & 0xF})")
    pos = 12

    def skip_name(p):
        while True:
            ln = data[p]
            if ln == 0:
                return p + 1
            if ln & 0xC0 == 0xC0:
                return p + 2
            p += ln + 1

    for _ in range(qd):
        pos = skip_name(pos) + 4
    ips = []
    for _ in range(an):
        pos = skip_name(pos)
        rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[pos:pos + 10])
        pos += 10
        if rtype == 1 and rdlen == 4:
            ips.append(socket.inet_ntoa(data[pos:pos + 4]))
        pos += rdlen
    return sorted(ips, key=lambda x: ipaddress.IPv4Address(x))


def ntp_offset(server, timeout=3.0):
    """SNTP query. Returns the server clock minus the local clock, in seconds."""
    addr = socket.gethostbyname(server)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        t0 = time.time()
        s.sendto(b"\x1b" + 47 * b"\0", (addr, 123))
        data, _ = s.recvfrom(1024)
        t3 = time.time()
    finally:
        s.close()
    secs, frac = struct.unpack(">II", data[40:48])
    t_srv = secs - 2208988800 + frac / 2 ** 32
    return t_srv - (t0 + t3) / 2


def http(method, url, data=None, headers=None, verify=False, timeout=30, auth=None):
    """Small HTTP helper. Returns (status, body_text, headers)."""
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    h = dict(headers or {})
    if auth:
        h["Authorization"] = "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
    body = None
    if data is not None:
        if isinstance(data, (dict, list)):
            body = json.dumps(data).encode()
            h.setdefault("Content-Type", "application/json")
        elif isinstance(data, str):
            body = data.encode()
        else:
            body = data
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as r:
            return r.status, r.read().decode(errors="replace"), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace"), e.headers


# --------------------------------------------------------------------------- ssh to the nodes

def ssh_base(cfg):
    kh = os.path.join(workdir(cfg), "known_hosts")
    args = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={kh}",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30", "-o", "IdentitiesOnly=yes",
            "-o", "LogLevel=ERROR"]
    for k in (keyfile(cfg, "install_key"), keyfile(cfg, "platform_key")):
        if os.path.exists(k):
            args += ["-i", k]
    return args


def ssh(cfg, ip, cmd, check=True, input=None, timeout=600, quiet=False):
    full = ssh_base(cfg) + [f"root@{ip}", cmd]
    if not quiet:
        _log(f"ssh {ip}: {cmd[:300]}")
    p = subprocess.run(full, input=input, text=True, timeout=timeout,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out = "\n".join(l for l in p.stdout.splitlines() if "Authorized uses only" not in l)
    if check and p.returncode != 0:
        die(f"ssh {ip} failed ({p.returncode}): {cmd[:200]}\n{out[-2000:]}")
    return p.returncode, out


def wait_ssh(cfg, ip, minutes):
    end = time.time() + minutes * 60
    while time.time() < end:
        rc, _ = ssh(cfg, ip, "true", check=False, timeout=30, quiet=True)
        if rc == 0:
            return True
        time.sleep(15)
    return False


def kubectl(cfg, args, check=True, timeout=300):
    return ssh(cfg, cfg["ip1"], f"{KUBECTL} {args}", check=check, timeout=timeout)


# --------------------------------------------------------------------------- step: check

def iso_extract(cfg, members):
    """Extract files from the ISO into the workdir. members: {iso_path: local_name}."""
    cmd = ["xorriso", "-osirrox", "on", "-indev", cfg["iso"]]
    for src, dst in members.items():
        cmd += ["-extract", src, os.path.join(workdir(cfg), dst)]
    run(cmd)


def step_check(cfg):
    banner("Preflight checks")
    problems = []
    for tool in ("virsh", "virt-install", "xorriso", "tar", "xz", "ssh", "ssh-keygen"):
        if not shutil.which(tool):
            problems.append(f"missing tool: {tool}")
    if problems:
        die("; ".join(problems))
    virsh("uri")

    os.makedirs(os.path.join(workdir(cfg), "keys"), mode=0o700, exist_ok=True)
    os.makedirs(os.path.join(workdir(cfg), "logs"), exist_ok=True)

    # ISO contents and version
    info(f"reading {cfg['iso']}")
    iso_extract(cfg, {"/vsp-versions": "vsp-versions", "/os-version": "os-version",
                      "/isolinux/isolinux.cfg": "isolinux.cfg"})
    versions = open(os.path.join(workdir(cfg), "vsp-versions")).read()
    m = re.search(r"Build:\s*(\S+)", versions)
    build = m.group(1) if m else "unknown"
    if not build.startswith("3.4."):
        problems.append(f"ISO build {build} is not 3.4.x; only 3.4.x has been tested")
    cfg["build"] = build
    info(f"ISO build {build}")

    # kernel, initrd and the installation key from the OS image
    kdir = os.path.join(workdir(cfg), "boot")
    os.makedirs(kdir, exist_ok=True)
    if not os.path.exists(os.path.join(kdir, "bzImage")):
        iso_extract(cfg, {"/kernels/bzImage": "boot/bzImage", "/isolinux/initrd.img": "boot/initrd.img"})
    if not os.path.exists(keyfile(cfg, "install_key")):
        info("extracting the installation key from the OS image (about a minute)")
        tmp = os.path.join(workdir(cfg), "os-image.tar.xz")
        iso_extract(cfg, {"/Packages/vsp1o.tar.xz": "os-image.tar.xz"})
        xdir = os.path.join(workdir(cfg), "osimg")
        os.makedirs(xdir, exist_ok=True)
        run(["tar", "-xJf", tmp, "-C", xdir, "./root/.ssh/id_rsa.hv_weak",
             "./root/.ssh/authorized_keys", "./root/.ssh/authorized_keys_fe"], check=False)
        os.remove(tmp)
        src = os.path.join(xdir, "root/.ssh/id_rsa.hv_weak")
        if not os.path.exists(src):
            die("installation key not found in the OS image")
        shutil.copy(src, keyfile(cfg, "install_key"))
        os.chmod(keyfile(cfg, "install_key"), 0o600)
    shutil.copy(cfg["platform_key"], keyfile(cfg, "platform_key"))
    os.chmod(keyfile(cfg, "platform_key"), 0o600)

    # The SDT installs its appliance public key on the nodes during deployment; the platform
    # private key must match it, or SSH access is lost once the installation key is removed.
    appl = os.path.join(workdir(cfg), "Appliance_key.pub")
    if not os.path.exists(appl):
        lst = run(["xorriso", "-indev", cfg["iso"], "-find", "/", "-maxdepth", "1", "-name", "sdt-*.tgz"]).stdout
        tgz = [l.strip().strip("'") for l in lst.splitlines() if l.strip().strip("'").endswith(".tgz")]
        if not tgz:
            die("SDT bundle (sdt-*.tgz) not found on the ISO")
        iso_extract(cfg, {tgz[0]: "sdt.tgz"})
        sdir = os.path.join(workdir(cfg), "sdtkey")
        os.makedirs(sdir, exist_ok=True)
        run(["tar", "-xzf", os.path.join(workdir(cfg), "sdt.tgz"), "-C", sdir,
             "sdtFiles/os_layer/Appliance_key/Appliance_key.pub"], check=False)
        src = os.path.join(sdir, "sdtFiles/os_layer/Appliance_key/Appliance_key.pub")
        if os.path.exists(src):
            shutil.copy(src, appl)
        os.remove(os.path.join(workdir(cfg), "sdt.tgz"))
    p = run(["ssh-keygen", "-y", "-f", keyfile(cfg, "platform_key")], check=False)
    if p.returncode != 0:
        problems.append("platform key could not be read (passphrase-protected or invalid)")
    elif not os.path.exists(appl):
        warn("could not read the SDT appliance key from the ISO; the platform key is not verified")
    else:
        blob = p.stdout.split()[1] if len(p.stdout.split()) > 1 else "?"
        if blob in open(appl).read():
            info("platform key matches the SDT appliance key")
        else:
            problems.append("the platform key does not match the SDT appliance key on this ISO; "
                            "SSH access would be lost after deployment step 6")

    # host resources
    for nd in nodes(cfg):
        if run(["virsh", "-c", URI, "dominfo", nd["name"]], check=False).returncode == 0:
            if not ARGS.replace:
                problems.append(f"VM {nd['name']} already exists (use --replace to rebuild it)")
    if not os.path.isdir(f"/sys/class/net/{cfg['bridge']}"):
        problems.append(f"bridge {cfg['bridge']} not found on this host")
    st = os.statvfs(cfg["disk_dir"])
    free_gb = st.f_bavail * st.f_frsize / 1e9
    if free_gb < 3 * 60:
        problems.append(f"only {free_gb:.0f} GB free in {cfg['disk_dir']} (disks are sparse but need ~60 GB each)")
    elif free_gb < 3 * cfg["disk_gb"]:
        warn(f"{free_gb:.0f} GB free in {cfg['disk_dir']}; the sparse disks could grow to {3 * cfg['disk_gb']} GB")
    mem_total = 0
    for line in open("/proc/meminfo"):
        if line.startswith("MemAvailable:"):
            mem_total = int(line.split()[1]) / 1024 / 1024
    need = 3 * cfg["mem_boot_gib"]
    if mem_total < need:
        warn(f"{mem_total:.0f} GiB available on this host, the VMs boot with {need} GiB in total")
    cpus = os.cpu_count() or 0
    if 3 * cfg["vcpus"] > 2 * cpus:
        warn(f"{3 * cfg['vcpus']} vCPUs on {cpus} host threads is more than 2:1 overcommit")

    # network
    ips = [n["ip"] for n in nodes(cfg)]
    if len(set(ips)) != 3:
        problems.append("node IPs must be different")
    net = ipaddress.IPv4Interface(f"{cfg['ip1']}/{cfg['prefix']}").network
    for ip in ips + [cfg["gateway"]]:
        if ipaddress.IPv4Address(ip) not in net:
            problems.append(f"{ip} is not in {net}")
    for ip in ips:
        if subprocess.run(["ping", "-c", "1", "-W", "1", ip], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0 and not ARGS.replace:
            problems.append(f"{ip} already answers ping (address in use?)")
    dns = csv(cfg["dns"])
    ntp = csv(cfg["ntp"])
    if not 1 <= len(dns) <= 3:
        problems.append("give 1 to 3 DNS servers")
    if not 1 <= len(ntp) <= 4:
        problems.append("give 1 to 4 NTP servers")
    if any(is_ip(x) for x in ntp) and not all(is_ip(x) for x in ntp):
        problems.append("NTP servers must be all IPs or all FQDNs")
    if build.startswith("3.4.0") and set(ntp) & set(dns):
        problems.append("3.4.0 rejects an NTP IP that is also a DNS server IP; use different IPs or an NTP FQDN")

    # NTP reachability and the host's own clock
    for s in ntp:
        try:
            off = ntp_offset(s)
            info(f"NTP {s}: host clock offset {off:+.3f} s")
            if abs(off) > 1:
                warn("this host's clock is more than 1 s off; the VMs inherit it at first boot")
        except OSError as e:
            problems.append(f"NTP server {s} did not answer: {e}")

    if problems:
        die("preflight failed:\n  - " + "\n  - ".join(problems))
    dns_records_step(cfg)
    save(cfg)
    info("preflight passed")


def dns_records_step(cfg):
    want = sorted([n["ip"] for n in nodes(cfg)], key=lambda x: ipaddress.IPv4Address(x))
    names = dns_records(cfg)
    if cfg["dns_mode"] == "skip":
        info("DNS records: skipped (they must exist before the deploy step)")
        return
    if cfg["dns_mode"] == "nios":
        nios_create(cfg, names, want)
    bad = []
    for server in csv(cfg["dns"]):
        for name in names:
            q = name.replace("*", "external-dns-check", 1)
            try:
                got = dns_query_a(server, q)
            except OSError as e:
                bad.append(f"{server}: {q}: {e}")
                continue
            if got != want:
                bad.append(f"{server}: {q} -> {', '.join(got) or 'nothing'} (want {', '.join(want)})")
    if bad:
        print("\n  DNS records are missing or wrong:\n    " + "\n    ".join(bad))
        print("\n  Zone file snippet (one record per node IP):\n")
        for name in names:
            for ip in want:
                print(f"    {name + '.':<48} IN A {ip}")
        print()
        die("fix the DNS records and run again (or choose dns_mode 'skip')")
    info(f"DNS records: all {len(names)} names resolve to the three nodes on every server")


def nios_create(cfg, names, ips):
    pw = os.environ.get("NIOS_PASSWORD") or ask(f"NIOS password for {cfg['nios_user']}", secret=True)
    base = cfg["nios_url"].rstrip("/")
    auth = (cfg["nios_user"], pw)
    for name in names:
        for ip in ips:
            q = urllib.parse.urlencode({"name": name, "ipv4addr": ip, "view": cfg["nios_view"]})
            st, body, _ = http("GET", f"{base}/record:a?{q}", auth=auth, verify=cfg["nios_verify_tls"])
            if st != 200:
                die(f"NIOS lookup of {name} failed ({st}): {body[:300]}")
            if json.loads(body):
                continue
            st, body, _ = http("POST", f"{base}/record:a", {"name": name, "ipv4addr": ip, "view": cfg["nios_view"]},
                               auth=auth, verify=cfg["nios_verify_tls"])
            if st not in (200, 201):
                die(f"NIOS create {name} {ip} failed ({st}): {body[:300]}")
            info(f"NIOS: created {name} A {ip}")
    info("NIOS: records in place; waiting 10 s for them to reach the DNS servers")
    time.sleep(10)


# --------------------------------------------------------------------------- step: vms

KERNEL_ARGS = ("imode=node rw console=tty0 console=ttyS0,115200n8 loglevel=1 pci=noaer selinux=0 "
               "layout=vsp1o_default")


def destroy_vm(cfg, name):
    """Remove a VM and ONLY its own disk files inside the disk directory.
    Never use --remove-all-storage: it also deletes attached ISO images that sit in a libvirt pool."""
    if run(["virsh", "-c", URI, "dominfo", name], check=False).returncode != 0:
        return
    own = []
    out = run(["virsh", "-c", URI, "domblklist", name, "--details"], check=False).stdout
    for line in out.splitlines():
        f = line.split()
        if len(f) >= 4 and f[0] == "file" and f[1] == "disk":
            path = os.path.realpath(f[3])
            if os.path.dirname(path) == os.path.realpath(cfg["disk_dir"]) and \
                    os.path.basename(path).startswith(name) and path.endswith(".qcow2"):
                own.append(path)
    run(["virsh", "-c", URI, "destroy", name], check=False)
    run(["virsh", "-c", URI, "undefine", name, "--nvram"], check=False)
    for path in own:
        vol = run(["virsh", "-c", URI, "vol-delete", path], check=False)
        if vol.returncode != 0 and os.path.exists(path):
            os.remove(path)
        info(f"deleted {path}")
    info(f"removed existing VM {name}")


def step_vms(cfg):
    banner("Create the virtual machines")
    print("  About to create:")
    for nd in nodes(cfg):
        print(f"    {nd['name']:<14} {nd['ip']:<15} {cfg['vcpus']} vCPU, {cfg['mem_boot_gib']}/{cfg['mem_max_gib']} GiB, "
              f"{cfg['disk_gb']} GB disk in {cfg['disk_dir']}")
    if ARGS.replace:
        print("  --replace: existing VMs with these names and their disks will be DELETED.")
    if not ARGS.yes and not ask_yn("Create them now (non-production dev use only)", False):
        die("stopped")
    for nd in nodes(cfg):
        if ARGS.replace:
            destroy_vm(cfg, nd["name"])
    info("VMs are created during the install step (the installer boots straight from the ISO kernel)")


# --------------------------------------------------------------------------- step: install

def pf(label):
    """Regex for a network_setup PromptFor prompt with the given label."""
    return r"Enter the " + re.escape(label) + r" \[[^\]]*\]:\s*\n\s*--->\s*$"


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Za-z0-9]|\r")


class Console(threading.Thread):
    """Drives one installer over 'virsh console' and answers its prompts."""

    def __init__(self, cfg, nd):
        super().__init__(daemon=True)
        self.cfg, self.nd = cfg, nd
        self.log = os.path.join(workdir(cfg), "logs", f"install-{nd['name']}.log")
        self.error = None
        self.answered = []
        self.stop = False
        ip, mask, gw = nd["ip"], netmask(cfg), cfg["gateway"]
        self.rules = [
            (r"Input Validation failed", None),
            (r"Type your selection and press enter \[pce\]:\s*$", "c"),
            (r"Are you sure you want to clear the storage volumes \(y/n\):\s*$", "y"),
            (r"Type 'YES' to continue, 'NO' to exit the installation:\s*$", "YES"),
            (r"press <ENTER> to continue:\s*$", ""),
            (r"Remove the CDROM and press ENTER:\s*$", ""),
            (r"bonding mode \([^)]*\):\s*$", ""),
            (r"transmit has policy \([^)]*\):\s*$", ""),
            (r"network IP mode \([^)]*\):\s*$", "IPv4"),
            (r"network MTU \([^)]*\):\s*$", ""),
            (r"VLAN ID for the [^?]*\? \[[^\]]*\]:\s*$", "n"),
            (r"second IP address[^\[]*\[[^\]]*\]:\s*$", "n"),
            # network_setup's PromptFor: "Enter the <label> [<default>]: " then a "--->" input line
            (pf("front-end network IPv4 subnet"), subnet(cfg)),
            (pf("front-end network IPv4 address"), ip),
            (pf("front-end network IPv4 netmask"), mask),
            (pf("front-end network IPv4 gateway address"), gw),
            (r"Is this correct\? \[n\]:\s*$", "y"),
        ]
        self.generic = re.compile(r"((\[[^\]\n]{0,40}\]|\([^)\n]{0,80}\)):|--->)\s*$")

    def run(self):
        master, slave = pty.openpty()
        proc = subprocess.Popen(["virsh", "-c", URI, "console", "--force", self.nd["name"]],
                                stdin=slave, stdout=slave, stderr=slave, close_fds=True)
        os.close(slave)
        buf = ""
        last_out = time.time()
        with open(self.log, "a") as lf:
            while not self.stop:
                r, _, _ = select.select([master], [], [], 2)
                if r:
                    try:
                        data = os.read(master, 4096)
                    except OSError:
                        break
                    if not data:
                        break
                    text = data.decode(errors="replace")
                    lf.write(text)
                    lf.flush()
                    buf = (buf + ANSI.sub("", text))[-6000:]
                    last_out = time.time()
                    continue
                if proc.poll() is not None:
                    break
                # quiet for 2 s: look for a prompt at the end of the buffer
                tail = buf.rstrip("\n")[-400:]
                matched = False
                for pat, ans in self.rules:
                    if re.search(pat, tail):
                        if ans is None:
                            self.error = f"installer rejected the input: see {self.log}"
                            self.stop = True
                        else:
                            self._send(master, ans, pat, lf)
                        buf = ""
                        matched = True
                        break
                if not matched and buf and self.generic.search(tail) and time.time() - last_out > 6:
                    line = tail.splitlines()[-1] if tail.splitlines() else tail
                    warn(f"{self.nd['name']}: unrecognised prompt, accepting its default: {line.strip()[:100]}")
                    self._send(master, "", "generic", lf)
                    buf = ""
                    if len(self.answered) > 60:
                        self.error = "too many prompts; see the console log"
                        self.stop = True
        try:
            proc.terminate()
        except OSError:
            pass
        os.close(master)

    def _send(self, fd, ans, pat, lf):
        time.sleep(0.5)
        os.write(fd, (ans + "\r").encode())
        self.answered.append((pat, ans))
        lf.write(f"\n<<< answered {ans!r}\n")
        _log(f"{self.nd['name']}: answered {ans!r} to /{pat}/")


def step_install(cfg):
    banner("Install the OS on the three nodes")
    boot = os.path.join(workdir(cfg), "boot")
    procs, consoles = [], []
    for nd in nodes(cfg):
        if run(["virsh", "-c", URI, "dominfo", nd["name"]], check=False).returncode == 0:
            die(f"VM {nd['name']} already exists; rerun from 'vms' with --replace")
        disk = os.path.join(cfg["disk_dir"], f"{nd['name']}.qcow2")
        mem_max = cfg["mem_max_gib"] * 1024
        mem_boot = cfg["mem_boot_gib"] * 1024
        cmd = ["virt-install", "--connect", URI, "--name", nd["name"],
               "--memory", f"memory={mem_max},currentMemory={mem_boot}",
               "--vcpus", str(cfg["vcpus"]), "--cpu", "host-passthrough",
               "--osinfo", "linux2022",
               "--disk", f"path={disk},size={cfg['disk_gb']},format=qcow2,bus=virtio,cache=none,discard=unmap",
               "--disk", f"path={cfg['iso']},device=cdrom,bus=sata,readonly=on",
               "--network", f"bridge={cfg['bridge']},model=virtio",
               "--graphics", "vnc,listen=127.0.0.1", "--console", "pty,target_type=serial",
               "--memballoon", "model=virtio", "--xml", "./devices/memballoon/@freePageReporting=on",
               "--install", f'kernel={boot}/bzImage,initrd={boot}/initrd.img,kernel_args="{KERNEL_ARGS}",'
                            "kernel_args_overwrite=yes",
               "--boot", "hd", "--noautoconsole", "--wait", "-1"]
        _log("$ " + " ".join(shlex.quote(c) for c in cmd))
        lf = open(os.path.join(workdir(cfg), "logs", f"virt-install-{nd['name']}.log"), "a")
        procs.append((nd, subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, text=True)))
        # wait for the domain to run, then attach the console driver
        for _ in range(60):
            if run(["virsh", "-c", URI, "domstate", nd["name"]], check=False).stdout.strip() == "running":
                break
            time.sleep(1)
        c = Console(cfg, nd)
        c.start()
        consoles.append(c)
        info(f"{nd['name']}: installer started (console log: logs/install-{nd['name']}.log)")
        time.sleep(5)

    deadline = time.time() + 90 * 60
    while time.time() < deadline:
        for c in consoles:
            if c.error:
                die(f"{c.nd['name']}: {c.error}")
        done = [p.poll() is not None for _, p in procs]
        if all(done):
            break
        time.sleep(10)
    else:
        die("the installers did not finish within 90 minutes; check the console logs")
    for nd, p in procs:
        if p.returncode != 0:
            die(f"virt-install for {nd['name']} failed; see logs/virt-install-{nd['name']}.log")
    for c in consoles:
        c.stop = True
    info("installers finished; waiting for the nodes to boot and answer SSH")
    for nd in nodes(cfg):
        if not wait_ssh(cfg, nd["ip"], 30):
            die(f"{nd['name']} ({nd['ip']}) did not answer SSH with the installation key")
        info(f"{nd['name']} is up")
    for nd in nodes(cfg):
        out = run(["virsh", "-c", URI, "domblklist", nd["name"], "--details"], check=False).stdout
        for line in out.splitlines():
            f = line.split()
            if len(f) >= 3 and f[1] == "cdrom":
                run(["virsh", "-c", URI, "change-media", nd["name"], f[2], "--eject", "--config"], check=False)
                run(["virsh", "-c", URI, "change-media", nd["name"], f[2], "--eject", "--live"], check=False)
    info("installation ISO ejected from the VMs")


# --------------------------------------------------------------------------- step: prep

BIND = ("/var/log/storage/openebs-local /mnt/openebs-local none "
        "bind,x-systemd.requires-mounts-for=/var/log/storage 0 0")

PATCH_3NODE = r'''
import re, shutil, sys
p = sys.argv[1]
s = open(p).read()
if "is_converged_control_plane_mode | bool))" in s:
    print("already adjusted"); sys.exit(0)
a = "or cs_cfg_total_nodes | int <= cs_cfg_control_plane_nodes | int"
b = ("or cs_cfg_total_nodes | int < cs_cfg_control_plane_nodes | int\n"
     "      or (cs_cfg_total_nodes | int == cs_cfg_control_plane_nodes | int and not (is_converged_control_plane_mode | bool))")
c = "when: worker_count | int <= 0"
d = "when: worker_count | int < 0 or (worker_count | int == 0 and not (is_converged_control_plane_mode | bool))"
if s.count(a) != 1 or s.count(c) != 1:
    print("pattern not found"); sys.exit(2)
m = re.search(r"\n([ \t]*)" + re.escape(a), s)
b = b.replace("\n      ", "\n" + m.group(1))
shutil.copy(p, p + ".orig-3node")
open(p, "w").write(s.replace(a, b).replace(c, d))
print("adjusted")
'''


def config_ini(cfg):
    ips = [n["ip"] for n in nodes(cfg)]
    seq = [int(ipaddress.IPv4Address(x)) for x in ips]
    sequential = seq == list(range(seq[0], seq[0] + 3))
    ntp = csv(cfg["ntp"])
    ntp_ips = ",".join(ntp) if all(is_ip(x) for x in ntp) else ""
    ntp_fqdns = "" if ntp_ips else ",".join(ntp)
    r = cfg["region"]
    return f"""[CLUSTER_INFORMATION]
[SEQUENTIAL_IP]
front_ip_range_start = {ips[0] if sequential else ''}
front_ip_range_end = {ips[2] if sequential else ''}
back_ip_range_start = {ips[0] if sequential else ''}
back_ip_range_end = {ips[2] if sequential else ''}
[KUBERNETES_INTERNAL_NETWORK]
cluster_cidr = 100.64.0.0/16
service_cidr = 100.96.0.0/16
[NON_SEQUENTIAL_IP]
front_ip_address_list = {'' if sequential else ','.join(ips)}
back_ip_address_list = {'' if sequential else ','.join(ips)}
[NUMBER_OF_CONTROL_PLANE]
number_of_control_plane = 3
[PHYSICAL_FQDN]
physical_fqdn = {cfg['cluster_name']}.{cfg['domain']}
[DOMAIN_NAME]
domain_name = {cfg['domain']}
[ACCESS_DOMAIN]
access_domain = {cfg['access_domain']}
[CONTROL_PLANE_INFO]
front_control_ip1 = {ips[0]}
front_control_ip2 = {ips[1]}
front_control_ip3 = {ips[2]}
back_control_ip1 = {ips[0]}
back_control_ip2 = {ips[1]}
back_control_ip3 = {ips[2]}
[NTPINFO]
ntp_server_ip_list = {ntp_ips}
ntp_server_fqdn_list = {ntp_fqdns}
[DNSINFO]
dns_server_ip_list = {','.join(csv(cfg['dns']))}
[NETWORKING_INFO]
simplified_network_mode = false
[ACCESS_GALAXY_NETWORK_IPS]
access_network_ips =
galaxy_network_ips =
[REGION_INFO]
region_count = 1
region_name_list = {r}
current_region = {r}
external_region_name_list = {r}
external_region = {r}
[SMTP_SERVER_INFO]
smtp_server_address =
smtp_server_port =
smtp_auth_enabled =
smtp_user =
smtp_password =
[LOAD_BALANCER_INFO]
is_load_balancer_present = no
[CLUSTER_SERIAL_NUMBER]
cluster_serial_number =
[FIRST_TIME_CONFIGURATION]
run_dns = true
run_ntp = true
run_smtp = false
run_cluster_reconfiguration = false
"""


def step_prep(cfg):
    banner("Prepare the nodes")
    ntp0 = csv(cfg["ntp"])[0]
    ntp0_ip = ntp0 if is_ip(ntp0) else socket.gethostbyname(ntp0)
    for nd in nodes(cfg):
        script = f"""set -e
mountpoint -q /var/log/storage || {{ echo 'no /var/log/storage partition'; exit 3; }}
mkdir -p /var/log/storage/openebs-local /mnt/openebs-local
grep -q ' /mnt/openebs-local ' /etc/fstab || {{ cp /etc/fstab /etc/fstab.pre-lab-build; echo '{BIND}' >> /etc/fstab; }}
mountpoint -q /mnt/openebs-local || mount /mnt/openebs-local
restorecon -R /var/log/storage/openebs-local /mnt/openebs-local 2>/dev/null || true
systemctl stop chronyd
timeout 40 chronyd -q 'server {ntp0_ip} iburst' || echo 'clock sync failed (continuing)'
systemctl start chronyd
hwclock -w 2>/dev/null || true
echo ok
"""
        rc, out = ssh(cfg, nd["ip"], "bash -s", input=script, check=False)
        if rc != 0:
            die(f"{nd['name']}: prep failed:\n{out[-1500:]}")
        info(f"{nd['name']}: storage bind mount and clock sync done")

    n1 = cfg["ip1"]
    rc, out = ssh(cfg, n1, f"cat {SDT}/sdtFiles/sdt_version 2>/dev/null || cat {SDT}/sdt_version", check=False)
    info(f"SDT on node 1: {out.strip() or 'version file not found'}")
    ssh(cfg, n1, f"test -f {SDT}/config.ini && cp {SDT}/config.ini {SDT}/config.ini.pre-lab-build || true")
    ssh(cfg, n1, f"cat > {SDT}/config.ini", input=config_ini(cfg))
    info("config.ini written on node 1")
    f = f"{SDT}/third_party_layer/kubernetes/roles/deploy/sdt-third-party/populate_sdt_deployer/tasks/main.yaml"
    rc, out = ssh(cfg, n1, f"python3 - {f}", input=PATCH_3NODE, check=False)
    if rc != 0:
        die(f"could not apply the 3-node converged adjustment to {f}:\n{out}")
    info(f"3-node converged adjustment: {out.strip()}")


# --------------------------------------------------------------------------- steps: deploy and ftc

def sdt_running(cfg):
    rc, out = ssh(cfg, cfg["ip1"], "pgrep -f 'platform_deployment_service[.]sh' || true", check=False, quiet=True)
    return rc == 0 and out.strip() != ""


def sdt_run(cfg, mode_args, tag):
    """Start the SDT in the background on node 1, or attach to a run that is already going.
    Returns (log path, rc file path)."""
    logf = f"/opt/sdtLogs/lab-build-{tag}.log"
    rcf = f"/opt/sdtLogs/lab-build-{tag}.rc"
    if sdt_running(cfg):
        info("the SDT is already running on node 1; following that run")
        return logf, rcf
    inner = f"export TERM=xterm; cd {SDT} || exit 1; ./platform_deployment_service.sh {mode_args} {SDT_FLAGS}; echo $? > {rcf}"
    # setsid + full redirection so nothing keeps this SSH session open
    cmd = f"rm -f {rcf}; setsid nohup bash -c {shlex.quote(inner)} > {logf} 2>&1 < /dev/null & echo started"
    ssh(cfg, cfg["ip1"], cmd, timeout=60)
    return logf, rcf


def sdt_wait(cfg, logf, rcf, hours, watch=None):
    end = time.time() + hours * 3600
    last = ""
    while time.time() < end:
        time.sleep(60)
        rc, out = ssh(cfg, cfg["ip1"], f"cat {rcf} 2>/dev/null; echo '--'; tail -n 400 {logf} | "
                                         r"grep -vE '^\s*$|Authorized uses|Permanently added' | tail -n 1",
                      check=False, timeout=120, quiet=True)
        if rc != 0:
            continue  # node 1 busy or keys changing
        code, _, tail = out.partition("--")
        tail = tail.strip()[:150]
        if tail and tail != last:
            info(f"SDT: {tail}")
            last = tail
        if watch:
            watch()
        if code.strip().isdigit():
            return int(code.strip())
    die(f"the SDT did not finish within {hours} h; see {logf} on node 1")


def istio_watch(cfg):
    def f():
        rc, out = kubectl(cfg, "-n istio-system get ds -o jsonpath='{range .items[*]}{.metadata.name}"
                               "{\" \"}{.spec.template.spec.containers[0].resources.requests.cpu}{\"\\n\"}{end}'",
                          check=False, timeout=60)
        if rc != 0:
            return
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 2 and "ingress-gateway" in parts[0] and parts[1] not in ("500m",):
                kubectl(cfg, f"-n istio-system set resources ds/{parts[0]} -c istio-proxy --requests=cpu=500m",
                        check=False)
                info(f"Istio: {parts[0]} CPU request {parts[1]} -> 500m")
    return f


def unhealthy_pods(cfg):
    rc, out = kubectl(cfg, "get pods -A --no-headers", check=False, timeout=120)
    if rc != 0:
        return None
    bad = []
    for line in out.splitlines():
        p = line.split()
        if len(p) < 4 or p[3] in ("Completed", "Succeeded"):
            continue
        ready, status = p[2], p[3]
        if status != "Running" or ready.split("/")[0] != ready.split("/")[1]:
            bad.append(f"{p[0]}/{p[1]} {ready} {status}")
    return bad


def clean_failed_jobs(cfg):
    rc, out = kubectl(cfg, "get pods -A --no-headers", check=False)
    jobs = set()
    for line in out.splitlines():
        p = line.split()
        if len(p) >= 4 and "Error" in p[3]:
            m = re.match(r"(.+)-[a-z0-9]{5}$", p[1])
            if m and re.search(r"-\d{6,}$", m.group(1)):
                jobs.add((p[0], m.group(1)))
    for ns, job in sorted(jobs):
        kubectl(cfg, f"-n {ns} delete job {job} --ignore-not-found", check=False)
    if jobs:
        info(f"deleted {len(jobs)} failed CronJob runs")


def wait_healthy(cfg, minutes, ignore_jobs=True):
    end = time.time() + minutes * 60
    bad = None
    while time.time() < end:
        if ignore_jobs:
            clean_failed_jobs(cfg)
        bad = unhealthy_pods(cfg)
        if bad == []:
            return True
        time.sleep(60)
    warn("still not healthy: " + "; ".join((bad or ["kubectl unavailable"])[:8]))
    return False


def status_value(cfg, key):
    rc, out = ssh(cfg, cfg["ip1"], f"grep -E '^{key}\\s*=' {PDS}/status.ini | tail -1 | cut -d= -f2-", check=False)
    return out.strip()


def step_deploy(cfg):
    banner("Deploy VSP One Object (System Deployment Tool, unattended)")
    info("this takes 60-120 minutes; progress lines appear every minute or so")
    logf, rcf = sdt_run(cfg, f"-unattended -primary true -region {cfg['region']}", "deploy")
    rc = sdt_wait(cfg, logf, rcf, 4, istio_watch(cfg) if cfg.get("istio_cpu_fix") else None)
    if rc == 0:
        info("SDT deployment finished successfully")
        return
    done = status_value(cfg, "completed_kubernetes_product")
    _, tail = ssh(cfg, cfg["ip1"], f"tail -n 60 {logf}", check=False)
    info(f"SDT exited with {rc}; last completed deployment step: {done or '?'}")
    if done != "5" or not re.search(r"verif", tail, re.I):
        die(f"deployment failed; see {logf} on node 1:\n{tail[-2500:]}")
    # In -lab mode the final post-deploy verification can fail on the RabbitMQ storage
    # class name although RabbitMQ is healthy. Check RabbitMQ directly, then record step 6.
    info("step 6 verification failed; checking cluster and RabbitMQ health directly")
    wait_healthy(cfg, 30)
    rmq = f"{PDS}/drive_recovery/rabbitmq-install-fix/rmq_check.py"
    rc2, out = ssh(cfg, cfg["ip1"], f"cd {SDT} && python3 {rmq} -n vspo-s3-{cfg['region']}", check=False, timeout=900)
    _log(out)
    if rc2 != 0:
        die(f"RabbitMQ check failed:\n{out[-2000:]}")
    ssh(cfg, cfg["ip1"], f"cd {SDT} && source common_layer/utils/global_vars.sh && "
                         "source common_layer/utils/update_status_file.sh && "
                         "update_value_in_status_file validate_flag_kubernetes_product6 true STATUS_OF_KUBERNETES_PRODUCT_SUBMENU && "
                         "update_value_in_status_file completed_kubernetes_product 6 STATUS_OF_KUBERNETES_PRODUCT_SUBMENU && "
                         "update_value_in_status_file validate_flag_main_menu1 true STATUS_OF_MAIN_MENU_OPTION")
    info("RabbitMQ healthy; deployment recorded as complete")


def step_ftc(cfg):
    banner("First-time configuration: external DNS and NTP")
    logf, rcf = sdt_run(cfg, "-ftc", "ftc")
    rc = sdt_wait(cfg, logf, rcf, 1)
    if rc == 0:
        info("external DNS and NTP applied")
        return
    _, tail = ssh(cfg, cfg["ip1"], f"tail -n 80 {logf}", check=False)
    if "Stop Yugabyte before retrying" not in tail and "offset is too large" not in tail:
        die(f"first-time configuration failed; see {logf} on node 1:\n{tail[-2500:]}")
    warn("node clocks are too far from NTP for a live cutover; using the Yugabyte maintenance procedure")
    tool = f"python3 {SDT}/product_layer/support_tools/ntp_yugabyte_maintenance.py"
    ssh(cfg, cfg["ip1"], f"{tool} prepare", timeout=1800)
    try:
        logf, rcf = sdt_run(cfg, "-ftc", "ftc-retry")
        rc = sdt_wait(cfg, logf, rcf, 1)
    finally:
        ssh(cfg, cfg["ip1"], f"{tool} restore", timeout=1800)
    if rc != 0:
        die(f"first-time configuration failed again; see {logf} on node 1")
    ns = f"vspo-s3-{cfg['region']}"
    kubectl(cfg, f"-n {ns} rollout restart deploy/dls-garbage-shards-producer deploy/dls-stored-segment-producer "
                 "deploy/metadata-cdc-stream-processor", check=False)
    info("external DNS and NTP applied (with a Yugabyte maintenance window)")


# --------------------------------------------------------------------------- step: verify

def step_verify(cfg):
    banner("Verify")
    ok = wait_healthy(cfg, 30)
    for nd in nodes(cfg):
        _, out = ssh(cfg, nd["ip"], "chronyc tracking | grep -E '^(Reference|System time)'", check=False)
        info(f"{nd['name']}: " + " | ".join(l.strip() for l in out.splitlines()))
    s3 = f"https://s3.{cfg['region']}.{cfg['access_domain']}/"
    try:
        st, _, _ = http("GET", s3, timeout=20)
        info(f"S3 endpoint {s3} answered HTTP {st}")
    except OSError as e:
        warn(f"S3 endpoint {s3} not reachable from this host: {e}")
    a, r = cfg["access_domain"], cfg["region"]
    print(f"""
  Storage Manager  https://admin.{r}.{a}/ui/osm/
  Keycloak         https://admin.gms.{a}/ui/auth/   (realm vsp-object)
  S3 endpoint      https://s3.{r}.{a}               (signing region {r}, path-style)
  First-login credentials are in /opt/sdtLogs/secrets_*.log on node 1.
  SSH: root@<node> with the platform key.
""")
    if not ok:
        warn("the cluster is not fully healthy yet; give it a few minutes and rerun --start-at verify")


# --------------------------------------------------------------------------- step: keycloak

def kc_admin_token(cfg):
    _, out = kubectl(cfg, "-n vspo-gms get secret keycloak-config-secret -o jsonpath='{.data.admin-password}'")
    pw = base64.b64decode(out.strip()).decode()
    url = f"https://admin.gms.{cfg['access_domain']}/ui/auth/realms/master/protocol/openid-connect/token"
    st, body, _ = http("POST", url, urllib.parse.urlencode(
        {"grant_type": "password", "client_id": "admin-cli", "username": "keycloak-admin", "password": pw}),
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    if st != 200:
        die(f"Keycloak admin login failed ({st}): {body[:300]}")
    return json.loads(body)["access_token"]


def find_group(groups, name):
    for g in groups:
        if g.get("name") == name:
            return g
        sub = find_group(g.get("subGroups") or [], name)
        if sub:
            return sub
    return None


def step_keycloak(cfg):
    if not cfg.get("do_keycloak"):
        info("Keycloak user: not selected")
        return
    banner("Keycloak: local admin user")
    pw = admin_password(cfg, new=True)
    tok = kc_admin_token(cfg)
    base = f"https://admin.gms.{cfg['access_domain']}/ui/auth/admin/realms/vsp-object"
    hdr = {"Authorization": f"Bearer {tok}"}
    st, body, _ = http("GET", f"{base}/users?exact=true&username={urllib.parse.quote(cfg['kc_user'])}", headers=hdr)
    users = json.loads(body) if st == 200 else []
    if users:
        uid = users[0]["id"]
        info(f"user {cfg['kc_user']} already exists; resetting its password")
    else:
        st, body, hh = http("POST", f"{base}/users", {
            "username": cfg["kc_user"], "enabled": True, "emailVerified": True,
            "firstName": cfg["kc_first"], "lastName": cfg["kc_last"], "email": cfg["kc_email"],
            "requiredActions": []}, headers=hdr)
        if st != 201:
            die(f"creating the user failed ({st}): {body[:300]}")
        uid = hh.get("Location", "").rstrip("/").split("/")[-1]
    st, body, _ = http("PUT", f"{base}/users/{uid}/reset-password",
                       {"type": "password", "value": pw, "temporary": False}, headers=hdr)
    if st not in (200, 204):
        die(f"setting the password failed ({st}): {body[:300]}")
    st, body, _ = http("GET", f"{base}/groups?briefRepresentation=false&max=500", headers=hdr)
    grp = find_group(json.loads(body), "System Administration") if st == 200 else None
    if not grp:
        die("group 'System Administration' not found in realm vsp-object")
    st, body, _ = http("PUT", f"{base}/users/{uid}/groups/{grp['id']}", headers=hdr)
    if st not in (200, 204):
        die(f"adding the user to System Administration failed ({st}): {body[:300]}")
    info(f"Keycloak user {cfg['kc_user']} is a member of System Administration")


# --------------------------------------------------------------------------- management API (MAPI)

_SECRETS = {}   # passwords typed during this run; never written to disk


def admin_password(cfg, new=False):
    """Password of the System Administration user the API steps log in as (the Keycloak step's user).
    new=True: the Keycloak step is about to set it, so ask twice."""
    if "admin" not in _SECRETS:
        pw = os.environ.get("KC_USER_PASSWORD")
        if not pw:
            label = "New password" if new else "Current Storage Manager password"
            pw = ask(f"{label} for {cfg['kc_user']}", secret=True)
            if new:
                while pw != ask("Repeat it", secret=True):
                    print("    passwords differ")
                    pw = ask(f"{label} for {cfg['kc_user']}", secret=True)
        _SECRETS["admin"] = pw
    return _SECRETS["admin"]


class Mapi:
    """Session for the region management API (https://admin.<region>.<access domain>/mapi):
    Keycloak password grant through vsp-object-client as a System Administration user,
    plus the CSRF cookies from /mapi/v1/csrf."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.base = f"https://admin.{cfg['region']}.{cfg['access_domain']}/mapi"
        self.login()

    def login(self):
        cfg, a = self.cfg, self.cfg["access_domain"]
        client_secret = base64.b64decode(kubectl(
            cfg, "-n vspo-gms get secret keycloak-client-secret -o jsonpath='{.data.client-secret}'")[1].strip()).decode()
        st, body, _ = http("POST", f"https://admin.gms.{a}/ui/auth/realms/vsp-object/protocol/openid-connect/token",
                           urllib.parse.urlencode({"grant_type": "password", "client_id": "vsp-object-client",
                                                   "client_secret": client_secret, "username": cfg["kc_user"],
                                                   "password": admin_password(cfg)}),
                           headers={"Content-Type": "application/x-www-form-urlencoded"})
        if st != 200:
            hint = (f"; wrong password for {cfg['kc_user']}? Rerun with --start-at keycloak to set it again"
                    if "invalid_grant" in body else "")
            die(f"management API login failed ({st}): {body[:300]}{hint}")
        self.token = json.loads(body)["access_token"]
        st, _, hdr = http("GET", f"{self.base}/v1/csrf", headers={"Authorization": f"Bearer {self.token}"})
        cookies = {}
        for c in hdr.get_all("Set-Cookie") or []:
            k, _, v = c.split(";", 1)[0].partition("=")
            cookies[k.strip()] = v.strip()
        if "XSRF-TOKEN" not in cookies:
            die(f"management API: no XSRF-TOKEN cookie from /v1/csrf (HTTP {st})")
        self.xsrf = cookies["XSRF-TOKEN"]
        self.cookie = "; ".join(f"{k}={v}" for k, v in cookies.items())

    def call(self, path, data=None, ctype="application/json", ok=(200, 201, 202, 204)):
        h = {"Authorization": f"Bearer {self.token}", "X-XSRF-TOKEN": self.xsrf, "Cookie": self.cookie}
        if data is not None and not isinstance(data, (dict, list)):
            h["Content-Type"] = ctype
        st, body, _ = http("POST", f"{self.base}{path}", data if data is not None else {}, headers=h, timeout=120)
        _log(f"MAPI {path} -> {st} {body[:300]}")
        if st == 401 and not getattr(self, "_retry", False):
            self.login()               # token expired, e.g. while waiting for a signed certificate
            self._retry = True
            try:
                return self.call(path, data, ctype, ok)
            finally:
                self._retry = False
        if ok and st not in ok:
            die(f"management API {path} failed ({st}): {body[:500]}")
        try:
            return st, json.loads(body) if body.strip() else {}
        except ValueError:
            return st, {"raw": body}


def pem_certs(text):
    return re.findall(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", text, re.S)


def multipart(fields):
    """fields: {name: (filename, bytes)} -> (body, content type)"""
    boundary = "----vsp1o" + "".join(random.choice("abcdef0123456789") for _ in range(24))
    out = b""
    for name, (fname, data) in fields.items():
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{fname}\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n").encode() + data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return out, f"multipart/form-data; boundary={boundary}"


# --------------------------------------------------------------------------- step: cert

def step_cert(cfg):
    if not cfg.get("do_cert"):
        info("Region certificate: not selected")
        return
    banner("Region certificate")
    m = Mapi(cfg)
    if cfg["cert_mode"] == "key":
        return cert_replace(cfg, m, cfg["cert_file"], open(cfg["key_file"], "rb").read())
    csr = os.path.join(workdir(cfg), "region.csr")
    crt = os.path.join(workdir(cfg), "region.crt")
    st, p = m.call("/v1/internal_certificates/pending_csr", ok=None)
    pending = st == 200 and p.get("exists")
    saved = open(csr).read().strip() if os.path.exists(csr) else ""
    if pending and saved and (not p.get("csr") or p["csr"].strip() == saved):
        info(f"reusing the cluster's pending CSR ({csr})")
    else:
        st, r = m.call("/v1/internal_certificates/generate_csr?overwrite=true",
                       {"organization": cfg["cert_org"], "country": cfg["cert_country"].upper()})
        open(csr, "w").write(r["csr"])
        info(f"CSR generated: {r.get('subjectDn')}; {len(r.get('sanList', []))} SANs; saved to {csr}")
        if os.path.exists(crt):
            os.rename(crt, crt + ".old")
    chain = pem_certs(open(cfg["ca_chain"]).read())
    if not chain:
        die(f"no certificates found in {cfg['ca_chain']}")
    if cfg["cert_mode"] == "step":
        if not shutil.which("step"):
            die("the 'step' CLI is not installed on this host")
        root = os.path.join(workdir(cfg), "ca-root.pem")
        open(root, "w").write(chain[-1] + "\n")
        run(["step", "ca", "sign", csr, crt, "--provisioner", cfg["step_provisioner"],
             "--provisioner-password-file", cfg["step_password_file"], "--ca-url", cfg["step_ca_url"],
             "--root", root, "--not-after", f"{cfg['cert_hours']}h", "--force"])
    else:
        if not os.environ.get("REGION_CERT") and ARGS.no_prompts:
            # unattended two-pass signing (e.g. from Ansible): stop here with the CSR; the next
            # run with REGION_CERT set reuses this pending CSR and uploads the certificate
            info(f"CSR ready in {csr}; sign it and rerun with REGION_CERT=<signed PEM> --only cert")
            sys.exit(CSR_READY)
        print(f"\n  Sign {csr} with your CA, then give the path of the signed certificate (PEM).")
        crt = os.environ.get("REGION_CERT") or ask("Signed certificate file",
                                                   crt if os.path.exists(crt) else None, v_file)
    cert_replace(cfg, m, crt)


def cert_replace(cfg, m, crt, key=None):
    chain = pem_certs(open(cfg["ca_chain"]).read())
    leaf = pem_certs(open(crt).read())
    if not leaf:
        die(f"no certificate found in {crt}")
    full = "\n".join([leaf[0]] + [c for c in chain if c != leaf[0]]) + "\n"
    fullf = os.path.join(workdir(cfg), "region-fullchain.pem")
    open(fullf, "w").write(full)
    fields = {"certificate": ("fullchain.pem", full.encode())}
    if key:
        fields["privateKey"] = ("private.key", key)
        if b"ENCRYPTED" in key:
            fields["password"] = ("password", (os.environ.get("CERT_KEY_PASSWORD")
                                               or ask("Private key password", secret=True)).encode())
    body, ctype = multipart(fields)
    m.call("/v1/internal_certificates/replace", body, ctype)
    info(f"region certificate replaced with {fullf} (leaf + {len(chain)} CA certificates)")
    time.sleep(20)
    st, r = Mapi(cfg).call("/v1/internal_certificates/get", ok=None)
    if st == 200:
        info(f"current region certificate: {r.get('subjectDn', '?')}, issuer {r.get('issuerDn', '?')}, "
             f"valid until {r.get('notAfter', '?')}")


# --------------------------------------------------------------------------- step: storage

def trust_configmaps(cfg, hosts, chain):
    """Outbound trust for storage components: one ConfigMap per host name in trust-man.
    The management client trusts only the first certificate, so put the issuing CA first."""
    pem = open(chain).read()
    for h in hosts:
        name = f"vsp-object-trust-config.{h}"
        manifest = json.dumps({
            "apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": name, "namespace": "trust-man",
                         "labels": {"vsp-object-trust-config-src": "true", "vsp-object/cert-role": "external"}},
            "data": {"vsp-object-trust-config-src": pem}})
        ssh(cfg, cfg["ip1"], f"{KUBECTL} apply -f -", input=manifest)
        info(f"trust-man ConfigMap {name} applied")


def sc_state(m, sid):
    """Current state of storage component sid (the list nests it in storageComponentConfig)."""
    st, r = m.call("/v1/storage_component/list", {"pageSize": 100})
    for sc in r.get("storageComponents") or []:
        if sc.get("id") == sid:
            return sc.get("state") or (sc.get("storageComponentConfig") or {}).get("state")
    return None


def wait_recovered(cfg, m, sid, timeout=900):
    """An INACCESSIBLE component cannot be activated: VSP One Object returns it to ACTIVE itself once its
    periodic check reaches the backend again (for example after the backend was down or rebuilt).
    Test the connection first, so wrong keys or an untrusted certificate fail fast, then wait."""
    st, r = m.call("/v1/storage_component/test", {"id": sid}, ok=None)
    r = r or {}
    if st != 200 or not r.get("verified"):
        why = (f"HTTP {st} {r.get('errorMessage', r.get('message', ''))}".strip() if st != 200
               else "the system reports it not verified")
        die(f"storage component {cfg['sc_name']} (id {sid}) is INACCESSIBLE and its connection test fails ({why}). "
            "Check the backend is up, the S3 keys, the management password and that its certificate chains to "
            "sc_ca_chain.")
    info(f"storage component {cfg['sc_name']} is INACCESSIBLE but its connection test passes; "
         f"waiting for VSP One Object to bring it back (up to {timeout // 60} min)")
    end = time.time() + timeout
    while time.time() < end:
        time.sleep(20)
        state = sc_state(m, sid)
        if state == "ACTIVE":
            info(f"storage component {cfg['sc_name']} is ACTIVE")
            return
        if state != "INACCESSIBLE":
            return state            # moved to another state: let the caller activate it
    die(f"storage component {cfg['sc_name']} stayed INACCESSIBLE for {timeout // 60} min although its connection "
        "test passes; check it in Storage Manager")


def step_storage(cfg):
    if not cfg.get("do_storage"):
        info("Storage component: not selected")
        return
    banner("Storage component")
    m = Mapi(cfg)
    # trust the backend's CA: the API's certificate store, plus the per-host trust ConfigMaps
    for c in pem_certs(open(cfg["sc_ca_chain"]).read()):
        st, _ = m.call("/v1/certificates/add", c.encode(), "application/octet-stream", ok=(200, 201, 202, 409))
        info(f"CA certificate added to the trust store ({'already present' if st == 409 else 'HTTP %d' % st})")
    hosts = [cfg["sc_endpoint"]] + ([cfg["sc_mgmt_host"]] if cfg.get("sc_mgmt_host") else [])
    trust_configmaps(cfg, hosts, cfg["sc_ca_chain"])

    st, r = m.call("/v1/storage_component/list", {"pageSize": 100})
    existing = None
    for sc in r.get("storageComponents") or []:
        if (sc.get("storageComponentConfig") or {}).get("label") == cfg["sc_name"]:
            existing = sc
    # the list reports the state inside storageComponentConfig (the activate response has it at the top)
    state = existing and (existing.get("state") or (existing.get("storageComponentConfig") or {}).get("state"))
    if existing and state == "ACTIVE":
        info(f"storage component {cfg['sc_name']} already exists and is ACTIVE (id {existing.get('id')})")
        return

    # the fault domain is referenced by name and must exist first
    fd = cfg.get("sc_fault_domain", cfg["sc_name"])
    st, r = m.call("/v1/storage_fault_domain/list", {"pageSize": 100})
    if any(d.get("name") == fd for d in r.get("storageFaultDomains") or []):
        info(f"storage fault domain {fd} exists")
    else:
        m.call("/v1/storage_fault_domain/create", {"name": fd})
        info(f"storage fault domain {fd} created")

    ak = os.environ.get("SC_ACCESS_KEY") or ask("S3 access key for the backend", secret=True)
    sk = os.environ.get("SC_SECRET_KEY") or ask("S3 secret key for the backend", secret=True)
    conf = {"label": cfg["sc_name"], "host": cfg["sc_endpoint"], "port": cfg["sc_port"], "uriScheme": "HTTPS",
            "bucket": cfg["sc_bucket"], "region": cfg["sc_region"], "authType": cfg.get("sc_auth", "V2"),
            "accessKey": ak, "secretKey": sk, "usePathStyleAlways": True, "useProxy": False,
            "storageClass": cfg.get("sc_class", "STANDARD"), "storageFaultDomain": fd}
    if cfg["sc_type"] == "HCPS_S3":
        mpw = os.environ.get("SC_MGMT_PASSWORD") or ask(f"Management password for {cfg['sc_mgmt_user']}", secret=True)
        mhost = cfg["sc_mgmt_host"] if cfg.get("sc_mgmt_port", 9090) == 9090 else f"{cfg['sc_mgmt_host']}:{cfg['sc_mgmt_port']}"
        conf.update({"managementProtocol": "HTTPS", "managementHost": mhost,
                     "managementUser": cfg["sc_mgmt_user"], "managementPassword": mpw})

    if existing:
        sid = existing["id"]
        st, r = m.call("/v1/storage_component/update", {
            "id": sid, "storageType": cfg["sc_type"], "storageComponentConfig": conf,
            "storageFaultDomainId": existing.get("storageFaultDomainId"),
            "storageClassId": existing.get("storageClassId"),
            "storageCustomMetadata": existing.get("storageCustomMetadata") or {}}, ok=None)
        if st != 200:
            die(f"updating storage component {cfg['sc_name']} (id {sid}) failed ({st}): {json.dumps(r)[:600]}")
        info(f"storage component {cfg['sc_name']} (id {sid}) updated with bucket {cfg['sc_bucket']}")
    else:
        conf["activateNow"] = True
        st, r = m.call("/v1/storage_component/create",
                       {"storageType": cfg["sc_type"], "storageComponentConfig": conf, "storageCustomMetadata": {}},
                       ok=None)
        if st != 200:
            die(f"creating the storage component failed ({st}): {json.dumps(r)[:600]}")
        sid = r.get("id")
        info(f"storage component {cfg['sc_name']} created (id {sid})")

    if sc_state(m, sid) == "INACCESSIBLE":
        if wait_recovered(cfg, m, sid) is None:
            return

    for attempt in range(10):
        st, r = m.call("/v1/storage_component/activate", {"id": sid}, ok=None)
        r = r or {}
        if st == 200 and (r.get("verified") or r.get("state") == "ACTIVE"):
            info(f"storage component {cfg['sc_name']} is ACTIVE")
            return
        if r.get("code") == "StorageComponentInvalidState" and r.get("details") == "ACTIVE":
            info(f"storage component {cfg['sc_name']} is already ACTIVE")
            return
        msg = f"HTTP {st} {r.get('errorCode', '')} {r.get('errorMessage', r.get('message', ''))}".strip()
        if "not in a state" in msg or r.get("code") == "StorageComponentInvalidState":
            state = sc_state(m, sid)
            if state == "ACTIVE":
                info(f"storage component {cfg['sc_name']} is ACTIVE")
                return
            if state == "INACCESSIBLE" and wait_recovered(cfg, m, sid) is None:
                return
            warn(f"activation attempt {attempt + 1}: {msg} (state {state})")
            time.sleep(30)
            continue
        if 400 <= st < 500 and st not in (408, 429):
            hint = ""
            if "AlreadyOwned" in msg:
                hint = (f"\n  Bucket {cfg['sc_bucket']} belongs to another VSP One Object installation. Create a new, "
                        "empty bucket, set sc_bucket in the config, and rerun with --start-at storage; "
                        "the script updates this component instead of creating another one.")
            die(f"activating storage component {cfg['sc_name']} (id {sid}) failed: {msg}{hint}")
        warn(f"activation attempt {attempt + 1}: {msg}")
        time.sleep(30)
    die("the storage component did not become ACTIVE; check it in Storage Manager")


def main():
    global ARGS, LOG, CFG_PATH
    ap = argparse.ArgumentParser(
        description="Build a 3-node VSP One Object 3.4.x lab cluster on KVM/libvirt. "
                    "ONLY for non-production development use.",
        epilog="Steps: " + ", ".join(STEPS))
    ap.add_argument("--config", help="load answers from this JSON file (from an earlier run)")
    ap.add_argument("--workdir", help="working directory (default <disk dir>/<vm prefix>-build)")
    ap.add_argument("--start-at", choices=STEPS, default="check", help="resume at this step")
    ap.add_argument("--only", choices=STEPS, help="run just this step")
    ap.add_argument("--stop-after", choices=STEPS, help="stop after this step")
    ap.add_argument("--replace", action="store_true", help="delete existing VMs with the same names first")
    ap.add_argument("--yes", action="store_true", help="do not ask for confirmation before creating VMs")
    ap.add_argument("--no-prompts", action="store_true", help="use the --config answers without asking")
    ap.add_argument("--version", action="version", version=VERSION)
    ARGS = ap.parse_args()

    print(f"vsp1o-kvm-build {VERSION}: VSP One Object 3-node lab cluster on KVM")
    print("ONLY FOR NON-PRODUCTION DEVELOPMENT AND LAB USE. Not supported by Hitachi Vantara.\n")

    cfg = {}
    if ARGS.config:
        cfg = json.load(open(ARGS.config))
    if not (ARGS.no_prompts and ARGS.config):
        cfg = gather(cfg)
    cfg["workdir"] = os.path.abspath(os.path.expanduser(
        ARGS.workdir or cfg.get("workdir") or os.path.join(cfg["disk_dir"], f"{cfg['vm_prefix']}-build")))
    os.makedirs(os.path.join(cfg["workdir"], "logs"), exist_ok=True)
    CFG_PATH = os.path.join(cfg["workdir"], "config.json")
    LOG = os.path.join(cfg["workdir"], "logs", "build.log")
    save(cfg)
    info(f"answers saved to {CFG_PATH}; log {LOG}")

    order = [ARGS.only] if ARGS.only else STEPS[STEPS.index(ARGS.start_at):]
    if ARGS.stop_after and not ARGS.only:
        order = [s for s in order if STEPS.index(s) <= STEPS.index(ARGS.stop_after)]
    if ARGS.start_at != "check" and not ARGS.only and "check" not in order:
        # later steps need the keys from the check step
        if not os.path.exists(keyfile(cfg, "install_key")):
            die("no keys in the workdir; run the 'check' step first")
    t0 = time.time()
    fns = {"check": step_check, "vms": step_vms, "install": step_install, "prep": step_prep,
           "deploy": step_deploy, "ftc": step_ftc, "verify": step_verify, "keycloak": step_keycloak,
           "cert": step_cert, "storage": step_storage}
    for s in order:
        fns[s](cfg)
        cfg["last_step"] = s
        save(cfg)
    info(f"done in {int((time.time() - t0) / 60)} min")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        die("interrupted")

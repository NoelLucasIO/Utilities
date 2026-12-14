#!/usr/bin/env python3
"""
rhino-kvm-build.py - build a single-node VSP One Object S Series ("Rhino") 4.4.x VM on libvirt/KVM.

ONLY FOR NON-PRODUCTION DEVELOPMENT USE. Never use it for production or real data.
Not a supported Hitachi Vantara configuration.

Run on the KVM host as root (sudo). Python 3 standard library only.
Needs: virsh, virt-install, virt-xml, virt-customize (guestfs-tools), qemu-img, xorriso.
Needs overlay-4.4.1/ (vm-3.2.0.32.jar, rhino.override) next to this script. Those are Hitachi Vantara
files from the 3.2 demo OVF (/vm-3.2.0.32.tgz); they are not distributed with this script.

What it automates (everything worked out by hand on 2026-12-05):
  1. Asks for ISO, VM sizing, networks, DNS/NTP, FQDN, serial (or loads a saved answers file).
  2. Preflight: tools, bridges, ISO checksum, free IPs, subnet rules the installer enforces, DNS.
  3. Boots the ISO's kernel in imode=node.lab with only the 60 GiB OS disk attached and answers the
     installer's serial-console prompts itself.
  4. Offline (virt-customize): VM overlay (vm-*.jar, server.xml -> VmNodeObjectFactory, rhino.override),
     ahci blacklist, single-node cluster.cfg, genesis-vm.service + wrapper, three genesis VM patches,
     bios.service disabled, install-user password age fix, ext4 write barriers on (no nobarrier).
  5. Detaches the ISO, adds the DB disk (SCSI host 1 -> slot 16) and data disks (host 2) with fixed WWNs.
  6. Boots, follows genesis on the serial console until it exits, waits for the UI on :8000.
  7. Prints the values for the UI first-time setup wizard; optional snapshot.

Answers are saved to <workdir>/<name>.json; re-run with --config to repeat a build, and
--start-at to resume a build that stopped partway.
"""
import argparse
import ipaddress
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import termios
import textwrap
import time
import tty
from pathlib import Path

LIBVIRT = "qemu:///system"
OS_DISK_GB = 60                      # installer layout rhino_one needs >= 59149 MiB on disk 0
MIN_VCPU, MIN_RAM_GB, MIN_DATA_DISKS = 4, 8, 3   # VM protection class is RS 2+1 -> >= 3 data disks
SERIAL_RE = re.compile(r"^[A-Z]{4}\d{9}$")       # UI (imapi SystemIdentityValidator) format
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Z0-9]|\r")
STEPS = ["install", "customize", "genesis", "finish"]
ROOT = Path(__file__).resolve().parent


# ----------------------------------------------------------------------------- helpers
def die(msg):
    print(f"\n*** ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def info(msg):
    print(f"--> {msg}", flush=True)


def run(cmd, check=True, capture=False, quiet=False):
    if not quiet:
        info(" ".join(str(c) for c in cmd) if len(" ".join(map(str, cmd))) < 200 else f"{cmd[0]} ...")
    r = subprocess.run([str(c) for c in cmd], text=True,
                       stdout=subprocess.PIPE if capture else None,
                       stderr=subprocess.STDOUT if capture else None)
    if check and r.returncode != 0:
        die(f"command failed ({r.returncode}): {' '.join(map(str, cmd))}\n{r.stdout or ''}")
    return r.stdout.strip() if capture else r.returncode


def virsh(*args, check=True):
    return run(["virsh", "-c", LIBVIRT, *args], check=check, capture=True, quiet=True)


def ask(prompt, default=None, validate=None):
    while True:
        d = f" [{default}]" if default not in (None, "") else ""
        v = input(f"{prompt}{d}: ").strip()
        if not v and default is not None:
            v = str(default)
        if not v:
            print("   a value is required")
            continue
        if validate:
            err = validate(v)
            if err:
                print(f"   {err}")
                continue
        return v


def ask_yn(prompt, default=True):
    v = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not v else v.startswith("y")


def v_int(lo, hi=None):
    def f(v):
        if not v.isdigit() or int(v) < lo or (hi and int(v) > hi):
            return f"enter a whole number >= {lo}" + (f" and <= {hi}" if hi else "")
    return f


def v_ip(v):
    try:
        ipaddress.IPv4Address(v)
    except ValueError:
        return "not a valid IPv4 address"


def v_iface(v):
    try:
        i = ipaddress.IPv4Interface(v)
        if "/" not in v or i.network.prefixlen > 30:
            return "use address/prefix, e.g. 192.0.2.31/24"
    except ValueError:
        return "not a valid address/prefix, e.g. 192.0.2.31/24"


def v_iplist(v):
    for p in v.split(","):
        if v_ip(p.strip()):
            return f"'{p}' is not an IPv4 address (comma-separated list)"


def v_ntplist(v):
    for p in v.split(","):
        p = p.strip()
        if v_ip(p) and not re.match(r"^[A-Za-z0-9.-]+$", p):
            return f"'{p}' is not an IP address or hostname"


def v_fqdn(v):
    if not re.match(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$", v.lower()):
        return "not a valid FQDN"


def v_serial(v):
    if not SERIAL_RE.match(v):
        return "must be 4 capital letters + 9 digits (the UI rejects anything else), e.g. LABV000000001"


def mask(iface):
    return str(ipaddress.IPv4Interface(iface).netmask)


def addr(iface):
    return str(ipaddress.IPv4Interface(iface).ip)


def net(iface):
    return ipaddress.IPv4Interface(iface).network


def nth(iface, n):
    return str(net(iface).network_address + n)


def pingable(ip):
    return subprocess.run(["ping", "-c1", "-W1", ip], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


# ----------------------------------------------------------------------------- config
def gather(cfg_path):
    if cfg_path:
        c = json.loads(Path(cfg_path).read_text())
        info(f"loaded answers from {cfg_path}")
        return c
    print(textwrap.dedent("""
        === VSP One Object S Series 4.4.x lab VM builder ===
        *** ONLY FOR NON-PRODUCTION DEVELOPMENT USE - never for production or real data ***
        Press Enter to accept a [default]. Addresses use address/prefix form.
        NIC layout the installer creates: eth0+eth2 = bond0 (access), eth1 = management, eth3 = interconnect.
        """))
    c = {}
    c["iso"] = ask("1. Installer ISO path", None,
                   lambda v: None if Path(v).is_file() else "file not found")
    c["name"] = ask("   VM name", "rhino-lab", lambda v: None if re.match(r"^[\w.-]+$", v) else "letters, digits, . _ - only")
    c["pool"] = ask("   Directory for OS + DB disks", f"/var/lib/libvirt/images/{c['name']}")

    print("\n2. Hardware above minimum (minimums: 4 vCPU, 8 GiB RAM, 3 data disks; OS disk fixed 60 GiB)")
    c["vcpus"] = int(ask("   vCPUs", 4, v_int(MIN_VCPU, 64)))
    c["ram_gb"] = int(ask("   RAM (GiB)", 16, v_int(MIN_RAM_GB, 512)))
    c["db_gb"] = int(ask("   DB disk size (GiB)", 100, v_int(20)))
    c["data_count"] = int(ask("   Number of data disks", 3, v_int(MIN_DATA_DISKS, 16)))
    c["data_gb"] = int(ask("   Data disk size each (GiB, thin)", 100, v_int(20)))
    c["data_dir"] = ask("   Directory for data disks", c["pool"])

    print("\n3. Networks (libvirt bridges must already exist; all may be the same bridge)")
    c["br_access"] = ask("   Bridge for access NICs (eth0/eth2)", "br0")
    c["br_mgmt"] = ask("   Bridge for management NIC (eth1)", c["br_access"])
    c["br_ic"] = ask("   Bridge for interconnect NIC (eth3)", c["br_access"])
    c["access"] = ask("   Access IP/prefix (S3 + UI)", "192.0.2.31/24", v_iface)
    c["access_gw"] = ask("   Access gateway", nth(c["access"], 1), v_ip)
    c["access_vip"] = ask("   Access virtual IP (S3 endpoint; module-1 VIP in the UI)", "", v_ip)
    c["mgmt"] = ask("   Management IP/prefix (must be a different subnet)", "10.2.2.1/24", v_iface)
    c["mgmt_gw"] = ask("   Management gateway", nth(c["mgmt"], 254), v_ip)
    c["ic"] = ask("   Interconnect IP/prefix (different subnet; must not collide with anything else on that bridge)",
                  "10.10.1.1/24", v_iface)
    c["ic_gw"] = ask("   Interconnect gateway (unused, must be in subnet)", nth(c["ic"], 254), v_ip)
    c["db_master"] = ask("   Database VIP on the interconnect (pacemaker MasterIP)", nth(c["ic"], 6), v_ip)
    c["bmc"] = ask("   BMC IP/prefix (unused on a VM, own subnet)", "10.10.9.1/24", v_iface)
    print("   UI wizard needs 'server module 2' addresses; a VM has no module 2 and 0.0.0.0 is rejected.")
    c["access_m2"] = ask("   Access: module-2 placeholder IP (reserve it)", str(ipaddress.IPv4Address(addr(c["access"])) + 1), v_ip)
    c["access_m2_vip"] = ask("   Access: module-2 placeholder VIP (reserve it)", str(ipaddress.IPv4Address(c["access_vip"]) + 1), v_ip)
    c["mgmt_m2"] = ask("   Management: module-2 placeholder IP", str(ipaddress.IPv4Address(addr(c["mgmt"])) + 1), v_ip)
    c["ic_m2"] = ask("   Interconnect: module-2 placeholder IP", str(ipaddress.IPv4Address(addr(c["ic"])) + 1), v_ip)

    print("\n4. DNS and time")
    c["dns"] = ask("   DNS servers (comma-separated IPs)", "192.0.2.53", v_iplist)
    c["ntp"] = ask("   NTP servers (comma-separated)", "192.0.2.123", v_ntplist)
    c["timezone"] = ask("   Timezone", "UTC", lambda v: None if Path("/usr/share/zoneinfo", v).is_file() else "unknown zone")

    print("\n5. Identity")
    print("   The node domain is the S3 base name: the self-signed cert is *.<domain>, so create a DNS zone for it")
    print("   with a wildcard A record *.<domain> -> access VIP (e.g. zone rhino.example.com).")
    c["fqdn"] = ask("   Node domain (FQDN)", "rhino.example.com", v_fqdn).lower()
    c["hostname"] = ask("   Short hostname", c["name"].replace("-", ""), lambda v: None if re.match(r"^[a-z0-9-]{1,63}$", v) else "lowercase letters, digits, -")
    c["serial"] = ask("   Serial number", "LABV000000001", v_serial)
    c["snapshot"] = ask_yn("   Take a 'clean' snapshot at the end?", True)
    return c


def validate(c):
    errs = []
    nets = {"access": net(c["access"]), "management": net(c["mgmt"]),
            "interconnect": net(c["ic"]), "BMC": net(c["bmc"])}
    names = list(nets)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if nets[a].overlaps(nets[b]):
                errs.append(f"{a} and {b} subnets overlap (installer requires separate subnets)")
    for key, iface in (("access_gw", "access"), ("access_vip", "access"), ("access_m2", "access"),
                       ("access_m2_vip", "access"), ("mgmt_gw", "mgmt"), ("mgmt_m2", "mgmt"),
                       ("ic_gw", "ic"), ("db_master", "ic"), ("ic_m2", "ic")):
        if ipaddress.IPv4Address(c[key]) not in net(c[iface]):
            errs.append(f"{key} {c[key]} is not in {net(c[iface])}")
    used = [addr(c["access"]), c["access_vip"], c["access_m2"], c["access_m2_vip"], addr(c["mgmt"]),
            c["mgmt_m2"], addr(c["ic"]), c["db_master"], c["ic_m2"]]
    dup = {x for x in used if used.count(x) > 1}
    if dup:
        errs.append(f"addresses used twice: {', '.join(sorted(dup))}")
    if not SERIAL_RE.match(c["serial"]):
        errs.append("serial format")
    if errs:
        die("config problems:\n  - " + "\n  - ".join(errs))


# ----------------------------------------------------------------------------- preflight
def preflight(c, start_at):
    if os.geteuid() != 0:
        die("run as root (sudo): virt-customize and the console pty need it")
    missing = [t for t in ("virsh", "virt-install", "virt-xml", "virt-customize", "qemu-img", "xorriso", "ping")
               if not shutil.which(t)]
    if missing:
        die(f"missing tools: {' '.join(missing)}  (dnf install libvirt-client virt-install guestfs-tools qemu-img xorriso)")
    for br in {c["br_access"], c["br_mgmt"], c["br_ic"]}:
        if not Path(f"/sys/class/net/{br}/bridge").exists():
            die(f"bridge {br} not found on this host")
    ov = ROOT / "overlay-4.4.1"
    if not list(ov.glob("vm-*.jar")) or not (ov / "rhino.override").is_file():
        die(f"overlay files missing in {ov} (vm-*.jar and rhino.override, from the 3.2 demo's /vm-3.2.0.32.tgz)")
    exists = virsh("dominfo", c["name"], check=False)
    if start_at == "install":
        if not exists.startswith("error"):
            die(f"domain {c['name']} already exists (virsh destroy/undefine it, or use --start-at)")
        sha = Path(c["iso"] + ".sha256")
        if sha.is_file():
            info("verifying ISO checksum")
            r = subprocess.run(["sha256sum", "-c", sha.name], cwd=sha.parent, text=True, capture_output=True)
            if r.returncode != 0:
                die(f"ISO checksum mismatch:\n{r.stdout}{r.stderr}")
        else:
            info("no .sha256 next to the ISO; skipping checksum")
        for ip in (addr(c["access"]), c["access_vip"], c["access_m2"], c["access_m2_vip"]):
            if pingable(ip):
                die(f"{ip} answers ping - it is already in use")
        need = OS_DISK_GB + c["db_gb"] + 2
        for d in {c["pool"], c["data_dir"]}:
            Path(d).mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(c["pool"]).free / 2**30
        if free < need:
            print(f"   warning: {free:.0f} GiB free in {c['pool']} for up to {need} GiB of thin disks")
    for h in (c["fqdn"], f"s3.{c['fqdn']}"):
        try:
            got = socket.gethostbyname(h)
            note = "" if got == c["access_vip"] else f"  (expected {c['access_vip']})"
            info(f"DNS {h} -> {got}{note}")
        except OSError:
            info(f"DNS {h} does not resolve yet - add a wildcard A *.{c['fqdn']} -> {c['access_vip']}")


# ----------------------------------------------------------------------------- serial console
class Serial:
    """Talks to the guest's serial port through the libvirt pty (no virsh console, no pexpect)."""

    def __init__(self, name):
        path = ""
        for _ in range(30):
            path = virsh("ttyconsole", name, check=False)
            if path.startswith("/dev/"):
                break
            time.sleep(1)
        if not path.startswith("/dev/"):
            die("could not find the VM's serial pty")
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        tty.setraw(self.fd)
        attrs = termios.tcgetattr(self.fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        self.buf = ""
        self.log = open(Path(tempfile.gettempdir()) / f"{name}-serial.log", "a")
        info(f"serial console {path} (raw log: {self.log.name})")

    def read(self, timeout=1.0):
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return ""
        try:
            data = os.read(self.fd, 65536).decode("utf-8", "replace")
        except (BlockingIOError, OSError):
            return ""
        self.log.write(data)
        self.log.flush()
        clean = ANSI.sub("", data)
        self.buf = (self.buf + clean)[-20000:]
        return clean

    def send(self, s):
        os.write(self.fd, (s + "\r").encode())

    def close(self):
        os.close(self.fd)
        self.log.close()


def drive_installer(c):
    """Answer the 4.4.1 lab-mode installer prompts on ttyS0 (sequence captured 2026-12-05)."""
    nets = {"access": (addr(c["access"]), mask(c["access"]), c["access_gw"]),
            "management": (addr(c["mgmt"]), mask(c["mgmt"]), c["mgmt_gw"]),
            "server interconnect": (addr(c["ic"]), mask(c["ic"]), c["ic_gw"]),
            "BMC": (addr(c["bmc"]), mask(c["bmc"]), nth(c["bmc"], 254))}
    rules = [
        (r"Type your selection and press enter \[(\w+)\]:\s*$",
         lambda m: "i" if m.group(1) == "ibe" else None),
        (r"\(YES/NO\):\s*$", lambda m: None),                                   # existing install: stop
        (r"distributor SSH key \(yN\):\s*$", lambda m: "n"),
        (r"Enter the ([\w ]+?) network bonding mode .*:\s*$", lambda m: ""),
        (r"Enter the ([\w ]+?) network IP mode .*:\s*$", lambda m: ""),
        (r"VLAN ID for the ([\w ]+?) network\? \[n\]:\s*$", lambda m: "n"),
        (r"Enter the ([\w ]+?) network IPv4 address \[[^\]]*\]:\s*(?:--->)?\s*$", lambda m: nets[m.group(1)][0]),
        (r"Enter the ([\w ]+?) network IPv4 netmask \[[^\]]*\]:\s*(?:--->)?\s*$", lambda m: nets[m.group(1)][1]),
        (r"Enter the ([\w ]+?) network IPv4 gateway address \[[^\]]*\]:\s*(?:--->)?\s*$", lambda m: nets[m.group(1)][2]),
        (r"Is this correct\? \[n\]:\s*$", lambda m: "y"),
    ]
    con = Serial(c["name"])
    answered, last_out, nudged, start = {}, time.time(), 0, time.time()
    stages = ("Preparing System Disks", "Installing base OS", "Post Install Processing",
              "Installing Boot Loader", "mkinitrd")
    try:
        while True:
            out = con.read(1.0)
            if out:
                last_out = time.time()
                for line in out.splitlines():
                    if any(s in line for s in stages) or "Error" in line or "ERROR" in line:
                        print(f"   [installer] {line.strip()}", flush=True)
            tail = con.buf[-600:]
            for pat, fn in rules:
                m = re.search(pat, tail, re.S)
                if not m:
                    continue
                key = m.group(0)[-80:]
                try:
                    ans = fn(m)
                except KeyError:
                    ans = None
                if ans is None:
                    die(f"installer asked something this script does not handle:\n{tail[-400:]}\n"
                        "Finish it by hand on the serial console (virsh console), then re-run with --start-at customize")
                answered[key] = answered.get(key, 0) + 1
                if answered[key] > 3:
                    die(f"installer keeps re-asking (value rejected?):\n{tail[-400:]}")
                print(f"   [installer] {m.group(0).strip()[-90:]!r} -> {ans or '<Enter>'}", flush=True)
                time.sleep(0.3)
                con.send(ans)
                con.buf = ""
                break
            state = virsh("domstate", c["name"], check=False)
            if state.startswith("shut off"):
                info("installer finished; VM powered off")
                return
            if not answered and time.time() - last_out > 45 and nudged < 3:
                con.send("")            # redraw a prompt printed before we attached
                nudged += 1
                last_out = time.time()
            if time.time() - start > 3600:
                die("installer took over an hour; check the serial console")
    finally:
        con.close()


def follow_genesis(c):
    """Genesis output is tee'd to ttyS0 by install_wrapper_vm. Wait for its rc line."""
    con = Serial(c["name"])
    start = time.time()
    shown = set()
    try:
        while time.time() - start < 5400:
            out = con.read(2.0)
            for line in out.splitlines():
                s = line.strip()
                if not s or s in shown:
                    continue
                if re.search(r"genesis-vm|Verifying|Complete|Precheck|ERROR|Failed|Running \w+|status:", s):
                    shown.add(s)
                    print(f"   [genesis] {s}", flush=True)
            m = re.search(r"genesis exited rc=(\d+)", con.buf)
            if m:
                rc = int(m.group(1))
                if rc != 0:
                    die("genesis failed. In the guest: /var/log/genesis-vm.log (journal: install_wrapper_vm). "
                        "Fix, then re-run with --start-at genesis (it re-enables the service).")
                info("genesis completed (rc=0); node is rebooting")
                return
        die("no genesis result after 90 minutes; check the console / journal")
    finally:
        con.close()


# ----------------------------------------------------------------------------- guest setup (offline)
GUEST_SETUP = r'''#!/bin/bash
# Runs inside the guest image via virt-customize. Idempotent.
set -e
G=/home/install/genesis
P=$G/package/opt/rhino
[ -d "$P" ] || { echo "genesis package not found at $P"; exit 1; }

# 1. VM overlay from the 3.2 demo build (linkage-checked against 4.4.1)
install -m 644 /tmp/rkb/vm.jar "$P/tomcat/lib/$(cat /tmp/rkb/vm.jar.name)"
install -m 644 /tmp/rkb/rhino.override "$P/config/java-shared/rhino.override"
[ -f "$P/tomcat/conf/server.xml.ga" ] || cp -p "$P/tomcat/conf/server.xml" "$P/tomcat/conf/server.xml.ga"
sed -i 's/com\.hds\.rhino\.app\.shared\.conf\.ProductionObjectFactory/com.hds.rhino.vm.conf.VmNodeObjectFactory/g' "$P/tomcat/conf/server.xml"
echo "server.xml VmNodeObjectFactory entries: $(grep -c VmNodeObjectFactory $P/tomcat/conf/server.xml)"

# 2. single-node cluster.cfg from the package's own template
python3 /tmp/rkb/make_cfg.py "$G/config/config.template" "$G/cluster.cfg" /tmp/rkb/answers.json

# 3. genesis VM patches (4.4.1 GA lacks vm.isVM() guards here)
python3 /tmp/rkb/patch_genesis.py "$G/genesis"

# 4. single-node install path (install_wrapper only installs from node 2)
install -m 755 /tmp/rkb/install_wrapper_vm "$G/install_wrapper_vm"
install -m 644 /tmp/rkb/genesis-vm.service /etc/systemd/system/genesis-vm.service
chown -R install:install "$G"
systemctl enable genesis-vm.service

# 5. boot fixes: stable SCSI host numbering (DB disk must be host 1 -> slot 16), no 6.5 min BMC/IPMI wait
grubby --update-kernel=ALL --args='rd.driver.blacklist=ahci modprobe.blacklist=ahci'
systemctl disable bios.service || true

# 6. installer sets install's password today; PASS_MIN_DAYS would block the forced change
chage -m 0 install

# 7. ext4 write barriers on. S Series mounts /, /var, /bkp and the DB disk with nobarrier, which is
#    safe behind a battery-backed RAID cache. On a VM the guest then never flushes, and a host power
#    cut loses hours of qcow2 writes (files read back as zeros; md_stable then fails at boot).
for f in /etc/fstab /etc/fstab.pri /etc/fstab.alt; do [ -f "$f" ] && sed -i 's/,nobarrier / /' "$f"; done
for f in "$P/sil/python/hds/os/storage/storagefuncs.py" /opt/rhino/sil/python/hds/os/storage/storagefuncs.py; do
    [ -f "$f" ] && sed -i "s/'commit=15', 'barrier=0'\]/'commit=15', 'barrier=1']/" "$f"
done
rm -rf /tmp/rkb
echo GUEST-SETUP-OK
'''

MAKE_CFG = r'''import configparser, json, sys
tmpl, out, ans = sys.argv[1:4]
a = json.load(open(ans))
cp = configparser.RawConfigParser()
cp.optionxform = str
cp.read(tmpl)
s = cp["settings"]
s["clname"] = a["fqdn"]
s["dns_servers"] = a["dns"].replace(" ", "")
s["timeserver"] = a["ntp"].replace(" ", "")
s["timezone"] = a["timezone"]
s["lockdown"] = "False"
s["serial_number"] = a["serial"]
s["db_master"] = a["db_master"]
s["db_slave"] = "None"
be = a["ic"].split("/")[0]
for sec in ("node_features", "hostname", "ip_map"):
    if not cp.has_section(sec):
        cp.add_section(sec)
cp["node_features"][be] = "app,db"
cp["hostname"][be] = a["hostname"]
with open(out, "w") as f:
    f.write("#Written by Genesis wizard - do not hand edit\n")
    cp.write(f)
print("cluster.cfg written for", be, a["fqdn"])
'''

PATCH_GENESIS = r'''import glob, os, sys
g = sys.argv[1]
IMP = "from hds.os.node import vm  # LAB PATCH: VM support\n"
def patch(rel, anchor_imp, edits):
    p = os.path.join(g, rel)
    s = open(p).read()
    if "LAB PATCH" in s:
        print("already patched:", rel); return
    if anchor_imp not in s:
        print("WARN import anchor missing, skipped:", rel); return
    s = s.replace(anchor_imp, anchor_imp + IMP, 1)
    for old, new in edits:
        if old not in s:
            print("WARN code anchor missing, skipped:", rel); return
        s = s.replace(old, new, 1)
    open(p, "w").write(s)
    for c in glob.glob(os.path.join(os.path.dirname(p), "__pycache__", os.path.basename(p)[:-3] + ".*.pyc")):
        os.remove(c)
    print("patched:", rel)
patch("checks/prechecks/disk_type_precheck.py",
      "from genesis.checks.prechecks.precheck_interface import Precheck\n",
      [("                else:\n                    raise Exception(\"Unhandled platform",
        "                elif vm.isVM():\n                    continue  # LAB PATCH: no SAS/SSD type on virtual disks\n"
        "                else:\n                    raise Exception(\"Unhandled platform")])
patch("actions/set_up_extra_partitions.py",
      "from hds.os.storage import md_util\n",
      [("        return not self.deployInfo.isCheckpointed(self)\n\n    def run(self):\n        self._createExtraMountPoints()",
        "        return not self.deployInfo.isCheckpointed(self) and not vm.isVM()  # LAB PATCH: no /dev/md1 on VMs\n\n"
        "    def run(self):\n        self._createExtraMountPoints()")])
patch("actions/post_patch.py",
      "from hds.os.node.dmidecode import isSeagate\n",
      [("    def _ensureLabelEfi(self):\n",
        "    def _ensureLabelEfi(self):\n        if vm.isVM():\n            return  # LAB PATCH: no /dev/md2 on VMs\n")])
'''

WRAPPER = r'''#!/bin/bash
# Single-node VM variant of install_wrapper (which only installs from node 2). Output -> tty1, ttyS0, log.
source /sbin/os-utils.sh
export node_number=1 home_dir=/home/install genesis_dir=/home/install/genesis
(
    echo "=== genesis-vm: single-node VM install starting $(date) ==="
    eval $(ssh-agent)
    ssh-add $home_dir/.ssh/id_?sa
    $genesis_dir/genesis.py --wait install
) 2>&1 | tee -a /var/log/genesis-vm.log /dev/tty1 /dev/ttyS0
rc=${PIPESTATUS[0]}
echo "=== genesis-vm: genesis exited rc=$rc $(date) ===" | tee -a /var/log/genesis-vm.log /dev/tty1 /dev/ttyS0
if [ $rc -eq 0 ]; then
    systemctl --no-ask-password disable bios.service 2>&1 | tee -a /var/log/genesis-vm.log
    # ext4 write barriers on (see GUEST_SETUP step 7), in case genesis rewrote either file
    for f in /etc/fstab /etc/fstab.pri /etc/fstab.alt; do [ -f "$f" ] && sed -i 's/,nobarrier / /' "$f"; done
    f=/opt/rhino/sil/python/hds/os/storage/storagefuncs.py
    [ -f "$f" ] && sed -i "s/'commit=15', 'barrier=0'\]/'commit=15', 'barrier=1']/" "$f"
    systemctl --no-ask-password disable genesis-vm.service
fi
exit $rc
'''

UNIT = """[Unit]
Description=HITACHI : Genesis Install Service (single-node VM, lab)
Requires=multi-user.target network.target
After=network.target multi-user.target systemd-udev-settle.service enclosureready.service

[Install]
WantedBy=multi-user.target

[Service]
# Must stay Type=simple: a oneshot start job stays in 'systemctl list-jobs' and genesis'
# NodeSystemdPrecheck waits for "No jobs running." forever.
ExecStart=/home/install/genesis/install_wrapper_vm
"""


def customize(c):
    if not virsh("domstate", c["name"]).startswith("shut off"):
        die("VM must be shut off for the offline step")
    ov = ROOT / "overlay-4.4.1"
    jar = sorted(ov.glob("vm-*.jar"))[-1]
    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        (t / "rkb").mkdir()
        shutil.copy(jar, t / "rkb" / "vm.jar")
        (t / "rkb" / "vm.jar.name").write_text(jar.name)
        shutil.copy(ov / "rhino.override", t / "rkb" / "rhino.override")
        (t / "rkb" / "answers.json").write_text(json.dumps(c))
        (t / "rkb" / "make_cfg.py").write_text(MAKE_CFG)
        (t / "rkb" / "patch_genesis.py").write_text(PATCH_GENESIS)
        (t / "rkb" / "install_wrapper_vm").write_text(WRAPPER)
        (t / "rkb" / "genesis-vm.service").write_text(UNIT)
        setup = t / "guest-setup.sh"
        setup.write_text(GUEST_SETUP)
        run(["virt-customize", "-d", c["name"], "--no-selinux-relabel", "--copy-in", f"{t / 'rkb'}:/tmp",
             "--run", setup], check=True)

    # detach the ISO (SATA cdrom; nothing must need ahci afterwards)
    for line in virsh("domblklist", c["name"], "--details").splitlines():
        f = line.split()
        if len(f) >= 3 and f[1] == "cdrom":
            virsh("detach-disk", c["name"], f[2], "--config", check=False)
    # DB disk: controller 1 target 0 -> SCSI host 1 -> enclosure slot 16 ("KVM" dbDriveSlots)
    # File names carry the VM name, so several VMs can share one data-disk directory.
    n = c["name"]
    disks = [(f"{n}-db.qcow2", c["pool"], c["db_gb"], 1, 0, "5000c5004d441000", "RHINO-DB")]
    for i in range(c["data_count"]):
        disks.append((f"{n}-data{i}.qcow2", c["data_dir"], c["data_gb"], 2, i, f"5000c5004d442{i:03x}", f"RHINO-D{i}"))
    # Already attached? Match on the WWN, not the path (a resumed build may predate the file names).
    attached = virsh("dumpxml", n)
    todo = [x for x in disks if f"<wwn>{x[5]}</wwn>" not in attached]
    clash = [str(Path(d) / fn) for fn, d, *_ in todo if (Path(d) / fn).exists()]
    if clash:   # never overwrite: checked for every disk before creating any
        die(f"already exist and are not attached to {n} (another VM's?): {', '.join(clash)}. "
            "Remove or rename them, or choose another directory.")
    for fn, d, gb, ctl, tgt, wwn, ser in todo:
        path = Path(d) / fn
        run(["qemu-img", "create", "-f", "qcow2", path, f"{gb}G"], quiet=True)
        run(["chown", "qemu:qemu", path], check=False, quiet=True)
        run(["virt-xml", "-c", LIBVIRT, c["name"], "--add-device", "--disk",
             f"path={path},bus=scsi,cache=none,discard=unmap,wwn={wwn},serial={ser},"
             f"address.type=drive,address.controller={ctl},address.bus=0,address.target={tgt},address.unit=0"])


# ----------------------------------------------------------------------------- steps
def step_install(c):
    pool = Path(c["pool"])
    pool.mkdir(parents=True, exist_ok=True)
    iso = pool / Path(c["iso"]).name
    if not iso.exists():
        info(f"copying ISO into {pool}")
        shutil.copy2(c["iso"], iso)
    for f in ("bzImage", "initrd.img"):
        (pool / f).unlink(missing_ok=True)
    run(["xorriso", "-osirrox", "on", "-indev", iso, "-extract", "/kernels/bzImage", pool / "bzImage",
         "-extract", "/isolinux/initrd.img", pool / "initrd.img"], quiet=True)
    osd = pool / f"{c['name']}-os.qcow2"
    run(["qemu-img", "create", "-f", "qcow2", osd, f"{OS_DISK_GB}G"], quiet=True)
    # serial last = primary console, so the prompts come to the pty we drive
    kargs = ("imode=node.lab rw console=tty0 console=ttyS0,115200n1 loglevel=1 pci=noaer selinux=0 "
             "erst_disable hest_disable reboot=pci,warm")
    run(["virt-install", "--connect", LIBVIRT, "--name", c["name"], "--osinfo", "centos-stream9",
         "--noautoconsole", "--machine", "q35", "--boot", "hd,cdrom",
         "--memory", str(c["ram_gb"] * 1024), "--vcpus", f"{c['vcpus']},sockets=1,cores={c['vcpus']}",
         "--cpu", "host-passthrough",
         "--sysinfo", "type=smbios,system.manufacturer=QEMU,system.product=KVM",   # hcps_platforms.cfg key "KVM"
         "--controller", "type=scsi,model=virtio-scsi,index=0",
         "--controller", "type=scsi,model=virtio-scsi,index=1",
         "--controller", "type=scsi,model=virtio-scsi,index=2",
         "--disk", f"path={osd},bus=scsi,cache=none,discard=unmap,wwn=5000c5004d440000,serial=RHINO-OS,"
                   "address.type=drive,address.controller=0,address.bus=0,address.target=0,address.unit=0",
         "--disk", f"path={iso},device=cdrom,bus=sata,readonly=on",
         "--install", f"kernel={pool / 'bzImage'},initrd={pool / 'initrd.img'},kernel_args={kargs}",
         "--network", f"bridge={c['br_access']},model=e1000",   # eth0  bond0
         "--network", f"bridge={c['br_mgmt']},model=e1000",     # eth1  management
         "--network", f"bridge={c['br_access']},model=e1000",   # eth2  bond0
         "--network", f"bridge={c['br_ic']},model=e1000",       # eth3  interconnect
         "--graphics", "vnc", "--video", "vga", "--serial", "pty"])
    drive_installer(c)


def step_genesis(c):
    if not virsh("domstate", c["name"]).startswith("running"):
        virsh("start", c["name"])
    info("waiting for genesis (it starts after multi-user.target, typically 1-7 minutes after boot)")
    follow_genesis(c)


def wait_port(ip, port, timeout):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection((ip, port), 3):
                return True
        except OSError:
            time.sleep(10)
    return False


def step_finish(c):
    ip = addr(c["access"])
    info(f"waiting for the management UI on {ip}:8000 (Tomcat takes a few minutes)")
    if not wait_port(ip, 8000, 1200):
        die(f"UI did not come up on {ip}:8000 within 20 minutes; check 'pcs status' on the node")
    time.sleep(30)
    if c.get("snapshot"):
        info("shutting down for the snapshot")
        virsh("shutdown", c["name"])
        for _ in range(120):
            if virsh("domstate", c["name"]).startswith("shut off"):
                break
            time.sleep(5)
        virsh("snapshot-create-as", c["name"], "clean-install",
              f"post-genesis {c['fqdn']} before UI setup wizard")
        virsh("start", c["name"])
        info("snapshot 'clean-install' created; VM restarted")
    print(textwrap.dedent(f"""
        ======================================================================
        Done. Open https://{ip}:8000  (user admin, default initial password from the S Series docs)  and complete the setup wizard:

          Identification   domain {c['fqdn']}   serial {c['serial']}
          Access           gw {c['access_gw']}  mask {mask(c['access'])}
                           module 1 {ip}   VIP {c['access_vip']}
                           module 2 {c['access_m2']}   VIP {c['access_m2_vip']}   (placeholders, reserve them)
          Management       gw {c['mgmt_gw']}  mask {mask(c['mgmt'])}  module 1 {addr(c['mgmt'])}  module 2 {c['mgmt_m2']}
          Interconnect     module 1 {addr(c['ic'])}  module 2 {c['ic_m2']}  (leave the DB VIP {c['db_master']} alone)
          DNS              {c['dns']}
          NTP              {c['ntp']}

        After the wizard: the access VIP {c['access_vip']} is the S3 endpoint.
        DNS: wildcard A *.{c['fqdn']} -> {c['access_vip']}

        TLS with a CA-signed cert: install a PKCS12 (key + leaf + chain) in the UI, then as root on the node
        fill /var/rhino/config/tomcat/chain.pem with intermediate + root and run
        'pcs resource restart tomcat-clone' (neither UI path writes chain.pem; redo after any cert change).
        ======================================================================
        """))


def main():
    ap = argparse.ArgumentParser(description="Build a single-node VSP One Object S Series 4.4.x lab VM on KVM. "
                                             "ONLY for non-production development use.")
    ap.add_argument("--config", help="answers JSON from a previous run (skips the questions)")
    ap.add_argument("--start-at", choices=STEPS, default="install",
                    help="resume: customize (VM installed + shut off), genesis, finish")
    ap.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    a = ap.parse_args()

    c = gather(a.config)
    validate(c)
    preflight(c, a.start_at)
    save = Path(c["pool"]) / f"{c['name']}.json"
    save.parent.mkdir(parents=True, exist_ok=True)
    save.write_text(json.dumps(c, indent=2))
    info(f"answers saved to {save}")
    if not a.yes and not ask_yn(f"\nBuild {c['name']} now (starting at '{a.start_at}')? This VM is ONLY for non-production dev use.", True):
        sys.exit(0)

    t0 = time.time()
    order = STEPS[STEPS.index(a.start_at):]
    if "install" in order:
        step_install(c)
    if "customize" in order:
        customize(c)
    if "genesis" in order:
        if a.start_at == "genesis":
            info("re-enable genesis-vm.service offline before resuming (VM must be shut off)")
            if virsh("domstate", c["name"]).startswith("shut off"):
                run(["virt-customize", "-d", c["name"], "--no-selinux-relabel",
                     "--run-command", "systemctl enable genesis-vm.service"])
        step_genesis(c)
    if "finish" in order:
        step_finish(c)
    info(f"total time {int((time.time() - t0) / 60)} min")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        die("interrupted")

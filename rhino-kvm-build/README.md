# rhino-kvm-build

Build a single-node **VSP One Object S Series** (Hitachi Vantara's S-Series node, code name "Rhino")
4.4.x virtual machine on Linux KVM/libvirt, **strictly for non-production development and lab use**. One script asks for the ISO,
sizing, networks, DNS/NTP and identity, then installs the OS, answers the installer's serial-console
prompts, prepares the image offline, runs the application install (genesis), and tells you what to
enter in the first-time setup wizard.

![Python 3.8+](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)
![No dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)
![Tested on S Series 4.4.1.5](https://img.shields.io/badge/built_on-S_Series_4.4.1.5-CC0000)
![Non-production dev use only](https://img.shields.io/badge/use-NON--PRODUCTION_DEV_ONLY-red)

> [!CAUTION]
> **ONLY FOR NON-PRODUCTION DEVELOPMENT USE.** Never use it for production, customer, or any
> real data, and never present it as an S Series system to anyone who depends on one.
>
> **Lab and development use only.** A single-node S Series VM on KVM is not a supported Hitachi Vantara
> configuration. It has no data protection beyond one virtual disk set, it patches parts of the
> installer, and it must never hold data you care about. This is a personal project, not a Hitachi
> Vantara product, and it comes with no support from Hitachi Vantara.

## Contents

- [What you need](#what-you-need)
- [Quick start](#quick-start)
- [What the script asks](#what-the-script-asks)
- [What the script does](#what-the-script-does)
- [After the build](#after-the-build)
- [Using a CA-signed certificate](#using-a-ca-signed-certificate)
- [How it works](#how-it-works)
- [Resuming and troubleshooting](#resuming-and-troubleshooting)
- [Adding data disks later](#adding-data-disks-later)
- [Removing the VM](#removing-the-vm)
- [Limitations](#limitations)

## What you need

**A KVM host** running a current Linux distribution (built on Fedora Server) with:

- libvirt, `virt-install`/`virt-xml`, `virt-customize` (guestfs-tools), `qemu-img`, `xorriso`, Python 3.8+
  ```bash
  sudo dnf install libvirt-client virt-install guestfs-tools qemu-img xorriso
  ```
- An existing Linux bridge for the VM's NICs (for example `br0`). The script does not use libvirt NAT
  networks; the node needs addresses on a network you can reach.
- Room for thin-provisioned disks: a 60 GiB OS disk, a DB disk (default 100 GiB) and at least three
  data disks (default 100 GiB each). Actual use starts at a few GiB.
- **Where the disks go.** If you can, put the small OS and DB disks on SSD or flash. The DB disk holds
  the node's PostgreSQL metadata database and the OS disk takes its logs and status writes, so both
  see small random I/O; on spinning disks every request waits on them. The large data disks can live
  on bulk storage (HDD RAID, a big XFS volume): the script asks for their directory separately. The
  files are named after the VM (`<name>-os.qcow2`, `<name>-db.qcow2`, `<name>-data<N>.qcow2`), so
  several VMs can share one data-disk directory. The script refuses to overwrite a disk file that is
  already there.
- At least 4 vCPUs and 8 GiB of RAM for the VM (16 GiB recommended).

**Software you must supply** (none of it is in this repository):

1. **The S Series installation ISO**, for example `S_Series_Install_4.4.1.5.iso`, from Hitachi Vantara
   support. If the matching `.sha256` file is next to the ISO, the script verifies it.
2. **The VM overlay** from the VMware demo appliance (`HCPS_Demo_OVF_3.2.0.32`). 4.4.x has every VM
   code path but does not ship the small VM jar its installer checks for; the 3.2 demo image does. Put
   these two files in `overlay-4.4.1/` next to the script:

   ```
   rhino-kvm-build.py
   overlay-4.4.1/
       vm-3.2.0.32.jar        # sha256 f8eab9dd876cc424a5ad917fa7a8d2ea1b15c2ac0caa73af660cda53c54b18a5
       rhino.override         # sha256 0bdabe457b45ed885756b8703e491fedda16235578b15dc7604be4e16c3a955d
   ```

   To extract them from the demo OVF's OS disk (disk 5; its root file system is partition 5):

   ```bash
   cd HCPS_Demo_OVF_3.2.0.32
   qemu-img convert -O raw hcp_s_series_node_vm-disk5.vmdk /tmp/demo-disk5.raw
   sudo guestfish --ro -a /tmp/demo-disk5.raw -m /dev/sda5 copy-out /vm-3.2.0.32.tgz /tmp
   mkdir -p /tmp/vmovl && tar -xzf /tmp/vm-3.2.0.32.tgz -C /tmp/vmovl
   mkdir -p overlay-4.4.1
   cp /tmp/vmovl/opt/rhino/tomcat/lib/vm-3.2.0.32.jar \
      /tmp/vmovl/opt/rhino/config/java-shared/rhino.override  overlay-4.4.1/
   sha256sum overlay-4.4.1/*
   rm -f /tmp/demo-disk5.raw
   ```

**Network plan.** The installer requires four separate subnets. On a single VM only the access network
needs to be routed; the others can be private subnets on the same bridge, as long as nothing else on
that bridge uses them.

| Network | NIC in the guest | Needs | Example |
|---|---|---|---|
| Access (S3, UI, API) | `bond0` = eth0 + eth2 | node IP, gateway, a **virtual IP** (the S3 endpoint) | `192.0.2.31/24`, VIP `192.0.2.33` |
| Management | eth1 | IP and gateway on its own subnet | `10.2.2.1/24` |
| Server interconnect | eth3 | IP on its own subnet, plus a spare IP for the database VIP | `10.10.1.1/24`, DB VIP `10.10.1.6` |
| BMC | none on a VM | its own subnet; written to config, never configured | `10.10.9.1/24` |

You also need spare "module 2" addresses for the setup wizard (see [After the build](#after-the-build)),
and a DNS zone for the node domain with a wildcard record pointing at the access VIP:

```
*.rhino.example.com.   A   192.0.2.33
```

## Quick start

```bash
git clone https://github.com/NoelLucasIO/Utilities.git
cd Utilities/rhino-kvm-build
# put the overlay files in overlay-4.4.1/ (see above)
sudo ./rhino-kvm-build.py
```

Answer the questions (Enter accepts a default). The script runs its checks, asks for confirmation before it creates
anything for the VM, and then runs unattended. A full build takes about 15–25 minutes.

Your answers are saved as `<disk directory>/<vm name>.json`. To build the same VM again later:

```bash
sudo ./rhino-kvm-build.py --config /var/lib/libvirt/images/rhino-lab/rhino-lab.json
```

## What the script asks

| Group | Questions | Defaults and rules |
|---|---|---|
| 1. ISO and VM | ISO path, VM name, directory for the OS and DB disks | name `rhino-lab`, `/var/lib/libvirt/images/<name>`; SSD or flash if you have it |
| 2. Hardware | vCPUs, RAM, DB disk size, number and size of data disks, data disk directory | 4 vCPU, 16 GiB, 100 GiB DB, 3 × 100 GiB data; minimum 3 data disks (the VM protection class is Reed-Solomon 2+1). Keep data disks the same size: every stripe needs three different disks, so one larger disk adds little usable space. The directory can be bulk storage, shared by several VMs |
| 3. Networks | bridge per network; access IP/prefix, gateway and VIP; management, interconnect and BMC IP/prefix and gateways; database VIP; module-2 placeholder addresses | the four subnets must not overlap, and every gateway and VIP must be inside its subnet |
| 4. DNS and time | DNS servers, NTP servers, timezone | comma-separated lists; timezone must exist in `/usr/share/zoneinfo` |
| 5. Identity | node domain (FQDN), short hostname, serial number, snapshot at the end | serial must be 4 capital letters and 9 digits (for example `LABV000000001`); the UI rejects anything else |

**Choosing the node domain.** The node's self-signed certificate is `*.<domain>`, and S3 virtual-host
bucket names hang off it, so use a dedicated zone such as `rhino.example.com` with the wildcard record
above, not a single host name.

## What the script does

1. **Preflight.** Checks that it runs as root, the tools and bridges exist, the overlay files are
   present, the ISO checksum matches, the subnets follow the installer's rules, the access addresses
   don't answer ping, and reports whether the node domain resolves.
2. **OS install.** Extracts the ISO's kernel and initrd and boots them directly with `imode=node.lab`
   (a hidden installer mode). Only the 60 GiB OS disk is attached, so it is always `sda`. The VM is a
   q35 machine with BIOS firmware, three virtio-scsi controllers, four e1000 NICs, and SMBIOS set to
   `QEMU` / `KVM`. The script then answers the installer on the serial console:

   | Prompt | Answer |
   |---|---|
   | `Type your selection and press enter [ibe]` | `i` (install, fresh disk) |
   | `Do you want to configure a distributor SSH key (yN)` | `n` |
   | bonding mode, IP mode | default (`active-backup`, IPv4) |
   | VLAN ID for each network | `n` |
   | access, management, server interconnect, BMC: IPv4 address, netmask, gateway | your values |
   | `Is this correct? [n]` | `y` |

   It stops with a clear message if it sees a prompt it doesn't recognize, or if the same prompt keeps
   coming back (a rejected value). The VM powers off when the install finishes.
3. **Offline preparation** with `virt-customize`, inside the installed image:
   - adds the VM overlay to the application package: the `vm-*.jar`, `server.xml` switched from
     `ProductionObjectFactory` to `VmNodeObjectFactory`, and `rhino.override`
   - writes a single-node `cluster.cfg` from the package's own template (domain, DNS, NTP, timezone,
     serial, database VIP, one node with features `app,db`)
   - patches three places in genesis that lack a VM check (see [How it works](#how-it-works))
   - installs `genesis-vm.service` and a wrapper that runs `genesis.py --wait install` for a single
     node and copies its output to the serial console
   - blacklists the `ahci` driver so SCSI host numbers are stable
   - disables `bios.service`, which otherwise holds up every boot for about 6½ minutes on a VM
   - clears the minimum password age of the `install` user
   - turns ext4 write barriers back on (see [Write barriers](#write-barriers))
4. **Disks.** Detaches the ISO, then adds the DB disk on controller 1 (SCSI host 1, enclosure slot 16)
   and the data disks on controller 2 (slots 32 onward), each with a fixed WWN. A disk already attached
   (matched by WWN) is skipped, so resuming is safe; an unattached file of the same name stops the run.
5. **Application install.** Starts the VM and follows genesis on the serial console until it exits
   (about 5 minutes; 65 steps), then waits for the management UI on port 8000.
6. **Snapshot** (optional). Shuts the VM down, takes an internal snapshot `clean-install`, starts it
   again.
7. **Summary.** Prints the values for the setup wizard.

A raw log of everything on the serial console is kept in `/tmp/<vm name>-serial.log`.

## After the build

Open `https://<access IP>:8000`, sign in as `admin` with the default initial password from the S Series
documentation, and complete the **first-time setup wizard** with the values the script prints. Two
things the wizard does not tell you:

- **Module 2 addresses.** The wizard is written for a two-server-module node and insists on a module 2
  IP and virtual IP for the access network, and a module 2 IP on management and interconnect. A VM has
  no module 2, and `0.0.0.0` is rejected when you click Finish. Use spare, reserved addresses; they are
  never configured.
- **Keep the network values you gave the script**, especially the interconnect, which carries the
  database VIP.

When the wizard finishes, the access VIP comes up on `bond0` and is the S3 endpoint. Health checks, as
root on the node:

```bash
admin status isStarted              # true
admin enclosureman addedCount       # 1 (the Virtual Enclosure)
admin driveman addedMirroredCount   # DB disk + data disks
admin alerts verify                 # []
pcs status                          # postgres promoted, MasterIP and tomcat-clone started
```

## Using a CA-signed certificate

Both certificate paths in the management UI (upload a CA-signed certificate for the node's CSR, or
install a PKCS12 file) install the leaf certificate and key but **do not write the chain file** Tomcat
serves, `/var/rhino/config/tomcat/chain.pem`. It stays empty and clients that don't already have your
intermediate CA can't verify the node. After installing a certificate, as root on the node:

```bash
cd /var/rhino/config/tomcat
cp -p chain.pem chain.pem.orig
cat /path/to/intermediate.pem /path/to/root.pem > chain.pem
pcs resource restart tomcat-clone
```

Repeat this after every certificate change. The UI's CSR upload accepts PEM text in a file named
`.cer`.

## How it works

Everything here was found in the 4.4.1.5 installer and application package.

- **The installer supports VMs.** It treats any guest with the CPUID `hypervisor` flag as a VM and uses
  a one-disk layout (`rhino_one`, at least 59149 MiB) with no software RAID, BMC, IPMI or enclosure
  checks. It only looks at SCSI disks (`sd*`), so the disks must be virtio-scsi, not virtio-blk.
- **The application supports KVM.** Its supported-hardware list includes server `QEMU`/`KVM` and drive
  `QEMU HARDDISK`, it builds a synthetic "Virtual Enclosure" of 144 slots, and its platform file has a
  `"KVM"` entry that puts the database disk in slot 16. The platform is looked up by the exact SMBIOS
  product name, hence `system.product=KVM`.
- **Slots come from SCSI addresses:** slot = host × 16 + target + LUN. The DB disk on controller 1
  (host 1, target 0) lands in slot 16. The q35 machine's built-in AHCI controller registers six SCSI
  hosts in an unpredictable order, which is why `ahci` is blacklisted.
- **The missing piece is a 6.8 KB jar.** genesis refuses to install on a VM without
  `tomcat/lib/vm*.jar`, which 4.4.x does not ship. The 3.2.0.32 demo appliance carries it together
  with a `server.xml` that uses `VmNodeObjectFactory` (single-node lock manager, Reed-Solomon 2+1
  protection classes) and reduced memory settings. Every class and method the 3.2 jar references
  exists unchanged in 4.4.1, and the node runs with it.
- **genesis has three places without a VM check,** patched in the image (each patch is marked
  `LAB PATCH`):

  | File | Problem on a VM | Patch |
  |---|---|---|
  | `checks/prechecks/disk_type_precheck.py` | "Unhandled platform" | skip the drive-type check on VMs |
  | `actions/set_up_extra_partitions.py` | reads `/dev/md1`, which doesn't exist | don't run on VMs (the OS installer also skips this) |
  | `actions/post_patch.py` | runs `fatlabel /dev/md2` | skip on VMs (the OS installer also skips this) |

- **Why a separate genesis service.** In 4.4.x the install is started by `genesis.service`, whose
  wrapper only installs from server module 2 of a pair. A VM is always module 1, so the wrapper exits
  without installing. `genesis-vm.service` runs the same command for one node. It must be
  `Type=simple`: a `oneshot` unit keeps a job in `systemctl list-jobs`, and a genesis precheck waits for
  that list to be empty.

- <a id="write-barriers"></a>**Write barriers.** S Series mounts `/`, `/var`, `/bkp` and the DB disk with
  `nobarrier`. That is safe on the appliance, whose RAID cache has battery backup. On a VM it means the guest
  never asks for a flush, and with `cache=none` qcow2 disks QEMU keeps the map of newly written areas in
  memory. A host power cut then loses every write that needed new space since the VM booted, hours of
  it, not seconds. Files read back as zeros (`cluster.cfg`, `rhino-env.cache`, the pacemaker CIB), and the
  next boot loops on `md_stable.service` with `No module named 'hds'`. The script removes `nobarrier` from
  `/etc/fstab`, `fstab.pri` and `fstab.alt`, and sets `barrier=1` in the DB-disk mount options in
  `hds/os/storage/storagefuncs.py`, both before and after genesis. A software upgrade may restore either
  file, so check `grep -E ' (/|/var|/bkp|/rhino/db_local) ' /proc/mounts` afterwards.

## Resuming and troubleshooting

`--start-at` resumes a build with the saved answers:

| Option | Use when |
|---|---|
| `--start-at customize` | the OS install finished (VM shut off) but a later step failed |
| `--start-at genesis` | genesis failed; fix the cause, shut the VM down, and resume (re-enables the service) |
| `--start-at finish` | genesis finished but the script stopped before the summary |

| Symptom | What to check |
|---|---|
| Installer asks something the script doesn't handle | finish it on `virsh console <vm>`, then `--start-at customize` |
| Typing on the serial console prints `^H` | run `stty erase '^H'` in that shell |
| A re-run of the installer loops on "Checking devices try #N" | the ISO is still mounted: `umount -R /mnt/target /mnt/source`, then `exec /init` |
| genesis fails | `/var/log/genesis-vm.log` in the guest, or `journalctl -t install_wrapper_vm` |
| genesis never starts | it waits for `multi-user.target`; `systemctl list-jobs` shows what is still starting |
| "Database drive not found in enclosure … slot 16" | the DB disk is not on SCSI host 1: check `lsscsi` and that `ahci` is blacklisted |
| `admin` commands fail with "Connection refused" | Tomcat is not up yet; check `pcs status` |
| Boot loops: `md_stable.service` fails, `No module named 'hds'` | a host crash zeroed files written since boot (see [Write barriers](#write-barriers)); revert to a snapshot |
| genesis is slow or fails around time settings | check that the NTP servers are reachable from the node's access network |

## Adding data disks later

Tested on 4.4.1.5 by adding three 1 TiB disks to a running node built with 3 × 100 GiB. The node kept
serving throughout.

**Keep disk sizes even.** On a VM every stripe is Reed-Solomon 2+1, three pieces on three different
disks, so one large disk among small ones adds little usable space. Add disks three at a time if they are
larger than the existing ones.

**1. Attach the disks to the running VM** (on the KVM host). Data disks live on SCSI controller 2; target
*N* is enclosure slot 32 + *N*. Give each disk the next target, a WWN ending in that target in hex, and its
own serial:

```bash
VM=rhino-lab; N=/var/lib/libvirt/images/$VM     # or your data-disk directory
for i in 3 4 5; do
  sudo qemu-img create -f qcow2 $N/$VM-data$i.qcow2 1024G && sudo chown qemu:qemu $N/$VM-data$i.qcow2
  sudo virt-xml -c qemu:///system $VM --update --add-device --disk \
    "path=$N/$VM-data$i.qcow2,bus=scsi,cache=none,discard=unmap,wwn=5000c5004d44200$i,serial=RHINO-D$i,address.type=drive,address.controller=2,address.bus=0,address.target=$i,address.unit=0"
done
```

The node sees them at once (`lsscsi` on the node shows `[2:0:3:0]` and so on), and its drive manager
registers each one, but **fails** it with `failCode: MAINT_NOT_ACTIVE`: drives are only accepted during a
maintenance procedure.

**2. Why the maintenance procedure does not work on a VM.** The product's way is `admin maint start
ADD_DRIVE`, select the empty slots, `perform`, insert the drives, `verify`, `complete`. On a VM `verify`
fails every drive with `DRIVE_NO_SAS_ADDR`: the procedure expects a SAS address from a real enclosure,
and a virtual SCSI disk has none.

**3. What worked: add them with the drive manager directly** (on the node, as root). The drives first
have to be out of the failed state. The sequence used:

```bash
# a) detach the new disks again (on the KVM host):  sudo virsh detach-disk <vm> sdf --live --config  (and sdg, sdh)
# b) on the node, clear the failed records with the remove procedure
admin maint start REMOVE_DRIVE
admin maint candidates                   # lists only the failed new drives
admin maint select 1:35,1:36,1:37
admin maint perform
admin maint verify                       # state VERIFIED, drives REMOVED
admin maint complete
# c) attach the disks again (step 1's virt-xml command), then:
admin driveman add true true 35000c5004d442003 35000c5004d442004 35000c5004d442005
admin driveman list                      # logical disks 3-5, state ADDED
admin metrics show                       # totalStorageBytes includes them
```

`add true true` formats each disk and waits until it is added. Running `admin driveman add` straight
after step 1, without the detach and remove, may also work; it has not been tested.

## Removing the VM

```bash
sudo virsh destroy rhino-lab
sudo virsh undefine rhino-lab --snapshots-metadata --remove-all-storage
```

`--remove-all-storage` deletes every disk the VM uses, including data disks in another directory, and
the copy of the ISO in the disk directory.

## Limitations

- **Non-production development use only.** Nothing here is supported, certified, or suitable for
  production workloads or real data.
- Built and tested by hand on **4.4.1.5** (OS 4.4.1.3). Other 4.4.x releases may need different patch
  anchors; the patch step prints a `WARN` line and skips a file instead of failing if its code has
  changed.
- The script automates the steps of a working manual build. Its prompt handling, guest-side helpers and
  configuration checks were tested against the 4.4.1.5 media, but treat the first full run on a new host
  as a test.
- The 3.2 VM jar is reused on 4.4.x. It loads and the node runs, but this combination has not been
  through any formal testing.
- One node, one enclosure, no failover. Anything that assumes two server modules (HA, back-end
  switches, BMC) is absent or a placeholder.
- The installer runs in its lab mode (`imode=node.lab`), which leaves SSH lockdown off.

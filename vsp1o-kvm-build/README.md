# vsp1o-kvm-build

Build a **3-node VSP One Object 3.4.x lab cluster on KVM/libvirt** from the installation ISO, unattended:
three VMs, OS install, System Deployment Tool (SDT) deployment, external DNS and NTP, and optional
post-install steps.

> [!CAUTION]
> **ONLY FOR NON-PRODUCTION DEVELOPMENT USE.** Never use it for production, customer, or any real data.
> A 3-node converged VM cluster is not a supported VSP One Object configuration, and this tool is not
> supported by Hitachi Vantara. It is for lab, learning and development work only.

## What it does

| Step | What happens |
|---|---|
| `check` | Preflight: host tools, ISO build, installation key (read from the ISO's OS image), platform key (checked against the SDT appliance key on the ISO), bridge, disk space, memory, free IPs, DNS records, NTP |
| `vms` | Confirms the plan; with `--replace`, removes earlier VMs of the same names and **only their own disk files** |
| `install` | Creates three VMs and boots the ISO's installer kernel directly, on a serial console. The script answers the installer's prompts (clear storage, IPv4, address, netmask, gateway) for all three nodes in parallel |
| `prep` | Storage bind mount for local persistent volumes, clock sync to your NTP server, `config.ini`, lab 3-node adjustment |
| `deploy` | SDT deployment in unattended mode (`-unattended -lab -control-plane-nodes converged -object-only`) |
| `ftc` | SDT first-time configuration in unattended mode (`-ftc`): switches DNS and NTP to your external servers |
| `verify` | Waits for a healthy cluster, checks the S3 endpoint and node clocks, prints the URLs |
| `keycloak` | *(optional)* Creates a local Keycloak user in the **System Administration** group |
| `cert` | *(optional)* Replaces the region certificate through the management API: the cluster generates a CSR, which you sign with a step-ca server (`step` CLI) or by hand; or you supply a certificate and private key you already have |
| `storage` | *(optional)* Trusts the backend's CA, then creates and activates an S Series or HCP storage component through the management API. A component left INACCESSIBLE (its backend was down or rebuilt) is not activated: the step tests its connection and waits up to 15 minutes for VSP One Object to bring it back |

Every VM gets a virtio memory balloon with **free page reporting**, so memory the guests free goes back
to the host, and boots at a balloon target below its maximum memory.

## Requirements

**Host:** a Linux KVM host with libvirt, a bridge on the network the nodes will use, and
`virsh`, `virt-install` (4.x or later), `xorriso`, `tar`, `xz`, `ssh`, `ssh-keygen` and Python 3
(standard library only). Run the script with `sudo`, or as a user in the `libvirt` group who can write
the disk directory.

**Resources (per node, three nodes):**

| Profile | vCPU | RAM at boot / max | Disk |
|---|---|---|---|
| `minimal` | 12 | 34 / 38 GiB | 400 GB (sparse qcow2) |
| `custom` | you choose (12 minimum, 16 recommended) | you choose | you choose, and where it lives |

Plan for about 110 GiB of host RAM for the three nodes with the minimal profile.

**Software you must supply** (none of it is in this repository):

1. The **VSP One Object 3.4.x installation ISO**, for example `VSP1O-3.4.1.69.iso`.
2. The **platform SSH private key** for root access after deployment. The SDT replaces the installation
   key during deployment, so the script refuses to start unless your key matches the SDT appliance key
   on the ISO.

**Network and DNS.** Three free IPv4 addresses on one subnet, a gateway, 1–3 DNS servers and 1–4 NTP
servers (all IPs or all FQDNs). These six A records must each resolve to **all three node IPs** on every
DNS server you give:

```
<cluster-name>.<domain>          e.g. vsp1o-r1.example.com
admin.gms.<access-domain>        e.g. admin.gms.vsp1o.example.com
admin.<region>.<access-domain>   e.g. admin.r1.vsp1o.example.com
rancher.<region>.<access-domain>
s3.<region>.<access-domain>
*.s3.<region>.<access-domain>
```

The script can check them (`validate`), create them through an Infoblox NIOS WAPI (`nios`), or leave
them to you (`skip`). With `validate` it prints a ready-to-paste zone snippet for anything missing.

## Quick start

```bash
git clone https://github.com/NoelLucasIO/Utilities.git
cd Utilities/vsp1o-kvm-build
sudo ./vsp1o-kvm-build.py
```

Answer the questions (Enter accepts a default). Nothing is created until you confirm. A full build
took about 45 minutes on the test host (12 vCPUs per node), most of it the SDT deployment.

Your answers are saved to `<workdir>/config.json` (default workdir `<disk dir>/<vm prefix>-build`).
Passwords and keys are never saved. They are asked when needed, or read from environment variables:

| Variable | Used for |
|---|---|
| `KC_USER_PASSWORD` | The Keycloak user's password; the `cert` and `storage` steps also log in to the management API as this user |
| `NIOS_PASSWORD` | Infoblox WAPI, when the DNS records step creates records |
| `SC_ACCESS_KEY`, `SC_SECRET_KEY` | S3 credentials for the storage component's bucket |
| `SC_MGMT_PASSWORD` | Management API password of an S Series backend |
| `REGION_CERT` | Path of the signed region certificate, for `manual` signing. With `--no-prompts` and no `REGION_CERT`, the `cert` step writes `<workdir>/region.csr` and exits with code 3; rerun `--only cert` with `REGION_CERT` set and it uploads the certificate for that same CSR |
| `CERT_KEY_PASSWORD` | Password of an encrypted private key, for the `key` certificate mode |

The `cert` and `storage` steps need a **System Administration** user: the one the `keycloak` step
creates, or an existing one you name when the `keycloak` step is not selected.

## Resuming and re-running

```bash
# rerun with the saved answers, no questions
sudo ./vsp1o-kvm-build.py --config <workdir>/config.json --no-prompts

# resume at a step, stop after another, or run one step
sudo ./vsp1o-kvm-build.py --config <workdir>/config.json --no-prompts --start-at deploy
sudo ./vsp1o-kvm-build.py --config <workdir>/config.json --no-prompts --stop-after verify
sudo ./vsp1o-kvm-build.py --config <workdir>/config.json --no-prompts --only keycloak

# rebuild from scratch: deletes the three VMs and only their own disk files
sudo ./vsp1o-kvm-build.py --config <workdir>/config.json --no-prompts --replace --start-at vms
```

## Lab adjustments the script makes

These make a 3-node converged VM cluster possible on modest hardware. They are lab-only and would not
belong on a production system.

- Boots the installer with `layout=vsp1o_default`, the single-disk layout.
- Bind-mounts `/mnt/openebs-local` onto the larger `/var/log/storage` partition, so local persistent
  volumes don't fill the root file system.
- Lets the SDT accept three converged nodes with `-lab -control-plane-nodes converged`.
- Optionally lowers the Istio ingress gateway CPU requests to 500m, for nodes with fewer than 16 vCPUs.
- In `-lab` mode, checks RabbitMQ health directly at the end of the deployment and records the
  deployment as complete if it is healthy.
- Syncs the node clocks to your NTP server before deploying. If the clocks are still too far apart for a
  live NTP cutover, uses the SDT's own Yugabyte maintenance procedure to switch.

## Files and logs

```
<workdir>/
  config.json          your answers (mode 600)
  keys/                installation key (from the ISO) and a copy of your platform key
  logs/build.log       everything the script ran
  logs/install-*.log   each node's installer console
  boot/                installer kernel and initrd taken from the ISO
```

On node 1, the SDT logs are in `/opt/sdtLogs/` (`lab-build-deploy.log`, `lab-build-ftc.log`), and
first-login credentials are in `/opt/sdtLogs/secrets_*.log`.

## Limitations

- **Non-production development use only.**
- Tested with VSP One Object 3.4.1.69 on a CachyOS (Arch-based) KVM host. 3.4.0.500 uses the same
  installer and SDT flow but has not been run end to end with this script.
- The storage component's bucket must already exist on the backend and should be empty.
- One NIC per node (front-end and back-end on the same network); no load balancer.

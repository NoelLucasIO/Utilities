# Utilities

Small, self-contained fixes and tools from my Linux workstation and home lab. Each one lives in its
own folder with a README covering what it fixes, how to install it, and how to remove it.

[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/NoelLucasIO/Utilities/badge)](https://scorecard.dev/viewer/?uri=github.com/NoelLucasIO/Utilities)
![License: MIT](https://img.shields.io/github/license/NoelLucasIO/Utilities)
![Last commit](https://img.shields.io/github/last-commit/NoelLucasIO/Utilities)

| Utility | What it does |
|---|---|
| [g9-wake-fix](g9-wake-fix/) | Clears flickering and corrupted frames on a DisplayPort monitor after it wakes, on NVIDIA + KDE Plasma (Wayland), by forcing a modeset when the monitor reconnects. |
| [ad-ldaps-cert-check](ad-ldaps-cert-check/) | Finds every Active Directory domain controller through DNS and checks its LDAPS certificate for expiry, trust and name match, with CSV/JSON output and exit codes for automation. |
| [ssl-pfx-converter](ssl-pfx-converter/) | Breaks a PFX/P12 bundle (for example a Venafi download) into its private key, certificate, root and intermediate CAs, and a full chain, with legacy-encryption handling and a key/certificate match check. |
| [hcp-mqe-search](hcp-mqe-search/) | Searches Hitachi Content Platform namespaces with the Metadata Query API (name, folder, size, date, custom metadata), lists deleted objects, and summarizes a namespace by size, age and file type. No dependencies. |
| [hcp-mcp](hcp-mcp/) | MCP server giving Claude safe access to Hitachi Content Platform: data browsing, metadata search, admin, capacity and replication health reporting across one or more clusters, with dry-run-first changes and lockout-safe authentication. [Write-up](https://ai.noellucas.io/hcp-mcp.html). |
| [rhino-kvm-build](rhino-kvm-build/) | Builds a single-node VSP One Object S Series 4.4.x ("Rhino") lab VM on KVM/libvirt from the install ISO: answers the installer, prepares the image offline, runs the application install, and prints the setup-wizard values. **Only for non-production dev use.** |
| [vsp1o-kvm-build](vsp1o-kvm-build/) | Builds a 3-node VSP One Object 3.4.x lab cluster on KVM/libvirt from the install ISO: creates the VMs, answers the installer, runs the deployment and first-time DNS/NTP configuration, and can optionally add a Keycloak admin user, replace the region certificate and add a storage component. **Only for non-production dev use.** |
| [vsp1o-mcp](vsp1o-mcp/) | MCP server for Hitachi VSP One Object 3.4.x in three profiles: administration through the management API, S3 data access, and node-level health and operations (a one-call health report with known-issue matching), with dry-run-first changes, typed acknowledgement for one-way changes, and lockout-safe authentication. [Write-up](https://ai.noellucas.io/vsp1o-mcp.html). |
| [sendto-vast](sendto-vast/) | `burst`: rents the cheapest matching vast.ai GPU, hands you SSH, and destroys it when it goes idle or hits a spend/time ceiling, using three independent kill paths and verified teardown. |

Author: Noel Lucas

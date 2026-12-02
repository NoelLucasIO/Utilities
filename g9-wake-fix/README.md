# g9-wake-fix

Clears flickering polygons, lines and stale frames on a monitor after it wakes from sleep, on an
NVIDIA GPU running KDE Plasma on Wayland. Built for a Samsung Odyssey G9 (G95NC), but it works for
any output that shows the same problem.

![KDE Plasma 6](https://img.shields.io/badge/KDE_Plasma-6-1D99F3?logo=kde&logoColor=white)
![Wayland](https://img.shields.io/badge/Wayland-KWin-FFBC00?logo=wayland&logoColor=black)
![NVIDIA](https://img.shields.io/badge/NVIDIA-open_kernel_module-76B900?logo=nvidia&logoColor=white)
![systemd user service](https://img.shields.io/badge/systemd-user_service-30D475?logo=systemd&logoColor=white)

## The problem

Samsung Odyssey monitors drop the DisplayPort hot-plug signal when they power off, so to the driver
every sleep looks like the monitor being unplugged. On reconnect, the NVIDIA driver (seen on 620.73.04,
open kernel module) can fail to finish a page flip, and the kernel logs:

```
[nvidia-drm] [GPU ID 0x...] Flip event timeout on head 0
WARNING: nvidia-drm/nvidia-drm-crtc.h:... at __nv_drm_handle_flip_event
nv_flip == NULL
```

After that the screen shows flickering polygons and lines until the display is set up again. Setting
the same mode again does nothing; switching to a different mode and back clears it.

Check whether you're affected:

```bash
journalctl -k -b | grep -E 'Flip event timeout|nv_flip == NULL'
```

Reports of the same bug:
- [620 release feedback & discussion](https://forums.developer.nvidia.com/t/620-release-feedback-discussion/388030) (NVIDIA forums)
- [Kwin_wayland_drm: Pageflip timed out!](https://forums.developer.nvidia.com/t/kwin-wayland-drm-pageflip-timed-out-this-is-a-bug-in-the-nvidia-drm-kernel-driver/331077) (NVIDIA forums)
- [Bug: 570.124.04 - freeze on monitor wakeup - "Flip event timeout"](https://forums.developer.nvidia.com/t/bug-570-124-04-freeze-on-monitor-wakeup-flip-event-timeout/325659) (NVIDIA forums)

## How it works

A systemd user service runs `udevadm monitor` on the DRM subsystem. When the monitor's connector goes
from disconnected back to connected, it waits for KWin to re-enable the output, then uses
`kscreen-doctor` to switch to another refresh rate at the same resolution (the highest one available)
and back. On a G9 at 5120x1440 that's 120 Hz → 240 Hz → 120 Hz, which takes about 2 seconds.

Nothing runs as root and nothing changes in the driver or kernel.

## Requirements

- KDE Plasma 6 on Wayland (`kscreen-doctor`)
- systemd with a user session, `udevadm`, `python3`
- A monitor with at least two refresh rates at its current resolution

## Install

```bash
install -Dm755 g9-wake-fix ~/.local/bin/g9-wake-fix
install -Dm644 g9-wake-fix.service ~/.config/systemd/user/g9-wake-fix.service
systemctl --user daemon-reload
systemctl --user enable --now g9-wake-fix.service
```

Find your output's name and check what a toggle would do:

```bash
kscreen-doctor -o | grep Output
~/.local/bin/g9-wake-fix --dry-run
```

If your monitor isn't `DP-1`, set the name in a drop-in:

```bash
systemctl --user edit g9-wake-fix.service
```

```ini
[Service]
Environment=G9_OUTPUT=DP-2
```

## Usage

| Command | What it does |
|---|---|
| `g9-wake-fix` | Watch for reconnects (what the service runs) |
| `g9-wake-fix --now` | Toggle once, right now |
| `g9-wake-fix --dry-run` | Print what a toggle would do |

| Variable | Default | Meaning |
|---|---|---|
| `G9_OUTPUT` | `DP-1` | Output to watch and toggle |
| `G9_SETTLE` | `5` | Seconds to wait after reconnect before toggling |

Test it by powering the monitor off for about 10 seconds and back on, then:

```bash
journalctl --user -u g9-wake-fix -n 5
```

You should see `DP-1 reconnected` followed by `switching DP-1: ...`. If there's no `reconnected`
line, your monitor isn't dropping the hot-plug signal when it sleeps, and this tool won't trigger.

## Remove

Once a driver release fixes the bug:

```bash
systemctl --user disable --now g9-wake-fix.service
rm ~/.local/bin/g9-wake-fix ~/.config/systemd/user/g9-wake-fix.service
systemctl --user daemon-reload
```

## Tested on

CachyOS, kernel 7.3.6, NVIDIA 620.73.04 (open), KDE Plasma 6.8.3, RTX 3080, Samsung Odyssey G95NC
at 5120x1440 over DisplayPort, with a second monitor attached.

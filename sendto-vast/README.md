# burst — vast.ai GPU burst wrapper

Spin a rented GPU up, get an endpoint, and have it tear itself down — either when
it goes idle or when it hits a hard spend/time ceiling, whichever comes first.

Keep a local GPU for daily work, burst to [vast.ai](https://vast.ai) for anything
that doesn't fit, and pay only for what you use.

> This spends real money. Start with a low `spend_ceiling` and `max_hours`, and
> check <https://cloud.vast.ai/instances/> yourself after your first few runs.

## Why three independent kill paths

A single idle-killer has one failure mode that costs real money: if the check
itself hangs (SSH stalls, timer wedged, state file mangled), nothing reaps the
instance and it bills all weekend. So there are **three paths that don't depend
on each other**:

1. **Idle path** — `burst-idle.timer` runs `burst _idle-check` every 5 min.
   Reads real GPU utilization over SSH (`nvidia-smi`). Idle past the grace
   window → destroy. Idle only counts once the GPU has been busy, or after
   `boot_grace_min`, so installs and weight downloads aren't mistaken for
   idle. If util becomes *unreadable*, it does **not** assume idle — it skips
   that interval, so a flaky SSH never kills live work. An instance that was
   **never** readable is a dead machine, not live work: after `boot_grace_min`
   that counts as idle. The log gives the SSH error either way.

2. **Deadline path** — immediately after `create` (before waiting for boot), a
   **transient `systemd-run` one-shot** is armed for
   `min(max_hours, spend_ceiling / $per_hr)`. It fires unconditionally at that
   deadline regardless of what the idle timer is doing. `_idle-check` also
   carries an in-band deadline backstop.

3. **Remote watchdog** — paths 1 and 2 both live on the workstation. If it
   reboots, sleeps, or loses its systemd user manager, they're gone. So `burst
   up` prepends a watchdog to the instance's onstart that sleeps until the
   deadline + `remote_grace_min` and then destroys the instance **from inside**,
   using the per-instance `CONTAINER_API_KEY` vast injects. It writes
   `/tmp/burst-watchdog.armed` (`ARMED <epoch>` or `FAIL <reason>`);
   `burst up` and `burst status` read it back so you know it's live.

`spend_ceiling` is expressed as dollars and converted to wall-clock at launch
using the offer's actual `$/hr`, so the cap tracks whichever card you land.
Note `dph_total` excludes bandwidth charges, so large downloads on a host with
high transfer pricing can push real spend past the cap.

### Teardown is verified, not assumed

`burst down` (and both reapers, which call it) retries the destroy and only
treats the instance as gone once it **disappears from `show instances`**. If
that can't be confirmed, it exits non-zero, logs an ERROR, and leaves state and
the remaining kill paths armed so the next one tries again. A failed API call never
disarms the safety net.

Instances are labelled `burst`. If the state file is lost or damaged, the idle
check rebuilds it from the labelled instance, and `burst down` destroys every
instance with that label. Don't put that label on instances you launch by hand.

## Install

```bash
# 1. vast.ai CLI + auth
sudo dnf install pipx          # Fedora; on Arch/CachyOS: sudo pacman -S python-pipx
pipx install vastai
vastai set api-key <YOUR_KEY>  # from https://cloud.vast.ai/manage-keys/

# 2. the wrapper
install -Dm755 burst ~/.local/bin/burst
mkdir -p ~/.config/burst
cp config.example.toml ~/.config/burst/config.toml   # then edit
$EDITOR ~/.config/burst/config.toml

# 3. systemd user units (idle path)
mkdir -p ~/.config/systemd/user
cp burst-idle.service burst-idle.timer ~/.config/systemd/user/
systemctl --user daemon-reload
# do NOT enable the timer at boot — burst up/down start/stop it on demand.

# 4. let user timers run when you're not logged in (optional but recommended)
sudo loginctl enable-linger "$USER"

# 5. make sure ~/.local/bin is on PATH. For fish:
#    fish_add_path ~/.local/bin
```

Requires Python 3.11+ (uses stdlib `tomllib`). Your SSH key must be registered
with your vast.ai account so SSH connections work.

## Usage

```bash
burst up          # search cheapest matching offer, launch, arm the kill paths
burst status      # instance, uptime, live $/hr, accrued cost, GPU util, deadline
burst ssh         # drop into the instance
burst hold 120    # pause idle-kill 120 min for a long batch job
burst down        # destroy now (strays too), disarm timers, log final spend
```

Logs and state:

```
~/.local/state/burst/burst.log      # every action, timestamped
~/.local/state/burst/current.json   # tracked instance + deadline
```

## Workload notes

The wrapper is workload-agnostic — it provisions the GPU and hands you SSH + any
ports you map. What runs there is set in config:

- **Inference serving** — point `[instance].onstart` at `onstart.vllm.example.sh`
  for an OpenAI-compatible endpoint. By default it listens on the instance's
  localhost only; reach it with `ssh -L 8000:localhost:8000`. To expose it, map
  `ports = ["-p","8000:8000"]` and set `env = ["-e","VLLM_API_KEY=..."]`.
- **Batch (fine-tunes / evals)** — `burst up`, `burst ssh`, kick off the job,
  then `burst hold <minutes>` so low-util phases (data loading) don't trip the
  idle-killer. The deadline still backstops you.
- **Weights** — HuggingFace-on-boot (the vLLM example), a pre-baked template
  image, or `rsync` from your workstation once it's up. No code change.

## Tuning the idle-killer

Grace window = `idle_grace_min / check_interval_min` intervals. Keep
`check_interval_min` in the config equal to `OnUnitActiveSec` in the timer. If a
workload has legitimate low-util stretches, raise `idle_grace_min` or use
`burst hold` rather than lowering the utilization threshold.

## Remove

```bash
burst down        # first: destroys any running instance and stops the timers
rm ~/.local/bin/burst ~/.config/systemd/user/burst-idle.{service,timer}
rm -r ~/.config/burst ~/.local/state/burst
systemctl --user daemon-reload
```

If you turned on lingering only for this, undo it with
`sudo loginctl disable-linger "$USER"`. The `vastai` CLI and its API key stay
until you run `pipx uninstall vastai` and delete `~/.config/vastai`.

## Tests

`python3 -m unittest -v test_burst.py` runs the kill paths against fake `vastai`,
`ssh` and systemd commands. It never contacts vast.ai.

## Tested on

CachyOS, `vastai` 1.15.1, on rented RTX 4090s (December 2026):

- **Deadline path:** fired 18 seconds after a 15-minute deadline; the
  instance was confirmed gone 3 seconds later.
- **Remote watchdog:** with both local timers stopped, the instance destroyed
  itself at the deadline plus the 10-minute grace.
- **Idle path:** with `boot_grace_min = 0`, an idle instance was destroyed at the
  third check, about 16 minutes after launch.
- **Dead machine:** one rented host stopped accepting SSH soon after boot while
  vast.ai still listed it as running. Cleanup of that case was added afterwards
  and has only been run against the fake commands in the tests.

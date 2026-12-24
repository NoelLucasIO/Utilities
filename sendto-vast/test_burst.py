"""Kill-path tests for burst, against fake vastai/ssh/systemd commands."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from unittest import mock

BURST = Path(__file__).resolve().parent / "burst"

# Behaves like vastai 1.15.1: destroy prompts, and a refusal still exits 0.
VASTAI = r'''#!/usr/bin/env bash
printf '%s\n' "$*" >>"$T/calls"
case "$1 $2" in
  "show instances") cat "$T/instances" ;;
  "search offers") echo '[{"id":7,"dph_total":0.4,"gpu_name":"RTX_4090","num_gpus":1}]' ;;
  "create instance")
    echo '[{"id":42,"label":"burst","actual_status":"running","dph_total":0.4,"ssh_host":"gpu","ssh_port":22}]' >"$T/instances"
    echo '{"success":true,"new_contract":42}' ;;
  "destroy instance")
    read -r ok; [ "$ok" = y ] || { echo Aborted.; exit 0; }
    [ -e "$T/destroy_broken" ] || echo '[]' >"$T/instances" ;;
esac
'''
SSH = r'''#!/usr/bin/env bash
[ -e "$T/ssh_refused" ] && { echo "Connection refused" >&2; exit 255; }
case "$*" in
  *nvidia-smi*) [ -e "$T/ssh_wait" ] && { touch "$T/ssh_started"; sleep 2; }; cat "$T/util" ;;
  *armed*) echo ARMED ;;
esac
'''
LOGGER = '#!/usr/bin/env bash\necho "$(basename "$0") $*" >>"$T/calls"\n'


class BurstTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)
        (self.t / "bin").mkdir()
        for name, body in {"vastai": VASTAI, "ssh": SSH,
                           "systemctl": LOGGER, "systemd-run": LOGGER}.items():
            f = self.t / "bin" / name
            f.write_text(body)
            f.chmod(0o755)
        self.env = {**os.environ, "T": str(self.t), "PATH": f"{self.t}/bin:{os.environ['PATH']}",
                    "XDG_STATE_HOME": f"{self.t}/state", "XDG_CONFIG_HOME": f"{self.t}/config"}
        self.state_path = self.t / "state/burst/current.json"
        (self.t / "instances").write_text("[]")
        (self.t / "util").write_text("0\n")

    def burst(self, *args, rc=0):
        p = subprocess.run([sys.executable, str(BURST), *args], env=self.env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def state(self, **changes):
        st = json.loads(self.state_path.read_text())
        if changes:
            self.state_path.write_text(json.dumps({**st, **changes}))
        return st

    def alive(self):
        return "42" in (self.t / "instances").read_text()

    def calls(self):
        return (self.t / "calls").read_text()

    def test_up_then_down(self):
        cfg = self.t / "config/burst/config.toml"
        cfg.parent.mkdir(parents=True)
        cfg.write_text('[instance]\nenv=["-e","A=1"]\nports=["-p","8000:8000"]\ndisk=100\n')
        self.burst("up")
        self.assertIn("--env -e A=1 -p 8000:8000", self.calls())
        self.assertIn("--storage 100", self.calls())
        self.assertIn("_reap 42", self.calls())
        self.burst("up", rc=1)
        self.burst("down")
        self.assertFalse(self.alive())
        self.assertFalse(self.state_path.exists())

    def test_idle_waits_for_boot_then_kills(self):
        self.burst("up")
        for _ in range(5):
            self.burst("_idle-check")
        self.assertTrue(self.alive(), "killed while provisioning")
        (self.t / "util").write_text("90\n")
        self.burst("_idle-check")
        (self.t / "util").write_text("0\n")
        for _ in range(3):
            self.burst("_idle-check")
        self.assertFalse(self.alive())

    def test_idle_kills_after_boot_grace_if_never_busy(self):
        self.burst("up")
        self.state(started_at=time.time() - 46 * 60)
        for _ in range(3):
            self.burst("_idle-check")
        self.assertFalse(self.alive())

    def test_never_reachable_is_reaped_after_boot_grace(self):
        self.burst("up")
        (self.t / "ssh_refused").touch()
        for _ in range(4):
            out = self.burst("_idle-check")
        self.assertIn("Connection refused", out)
        self.assertTrue(self.alive(), "killed during boot grace")
        self.state(started_at=time.time() - 46 * 60)
        for _ in range(3):
            self.burst("_idle-check")
        self.assertFalse(self.alive())

    def test_unreachable_after_working_is_never_reaped(self):
        self.burst("up")
        self.burst("_idle-check")
        self.state(started_at=time.time() - 46 * 60)
        (self.t / "ssh_refused").touch()
        for _ in range(5):
            self.burst("_idle-check")
        self.assertTrue(self.alive())

    def test_hold_survives_concurrent_idle_check(self):
        self.burst("up")
        self.state(seen_busy=True, idle_streak=2)
        (self.t / "ssh_wait").touch()
        check = subprocess.Popen([sys.executable, str(BURST), "_idle-check"], env=self.env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while not (self.t / "ssh_started").exists():
            time.sleep(0.05)
        self.burst("hold", "120")
        check.wait(30)
        self.assertTrue(self.alive())
        self.assertGreater(self.state()["hold_until"], time.time() + 110 * 60)

    def test_damaged_state_is_recovered(self):
        self.burst("up")
        self.state_path.write_text("{bad")
        self.burst("_idle-check")
        self.assertEqual(self.state()["instance_id"], 42)
        self.assertTrue(self.alive())

    def test_reaper_and_down_work_without_state(self):
        for cmd in (["_reap", "42"], ["down"]):
            self.burst("up")
            self.state_path.write_text("{bad")
            self.burst(*cmd)
            self.assertFalse(self.alive(), cmd)
            self.assertFalse(self.state_path.exists(), cmd)

    def test_teardown_never_stops_its_own_service(self):
        self.burst("up")
        self.burst("_reap", "42")
        self.assertIn("systemctl --user stop burst-deadline-42.timer", self.calls())
        self.assertNotIn(".service", self.calls())

    def test_blank_api_reply_is_not_gone(self):
        self.burst("up")
        (self.t / "instances").write_text("")
        self.burst("_idle-check")
        self.assertTrue(self.state_path.exists())

    def test_failed_destroy_keeps_state_armed(self):
        self.burst("up")
        (self.t / "destroy_broken").touch()
        with mock.patch.dict(os.environ, self.env):
            loader = SourceFileLoader("burst_mod", str(BURST))
            burst = module_from_spec(spec_from_loader("burst_mod", loader))
            with mock.patch.object(sys, "dont_write_bytecode", True):
                loader.exec_module(burst)
            with mock.patch.object(burst.time, "sleep"), \
                    mock.patch.object(burst, "DESTROY_VERIFY_SEC", 0.5):
                self.assertFalse(burst.teardown(42))
        self.assertTrue(self.state_path.exists())
        self.assertNotIn("stop", self.calls())

    def test_remote_watchdog_destroys(self):
        self.burst("up")
        script = (self.t / "state/burst/onstart.generated.sh").read_text()
        kill_line = next(x for x in script.splitlines() if x.startswith("BURST_KILL_AT="))
        script = (script.replace(kill_line, "BURST_KILL_AT=0")
                  .replace("/var/log/", f"{self.t}/").replace("/tmp/burst", f"{self.t}/burst"))
        p = subprocess.Popen(["bash", "-c", script], start_new_session=True,
                             env={**self.env, "CONTAINER_ID": "42", "CONTAINER_API_KEY": "k"})
        self.addCleanup(lambda: os.killpg(p.pid, signal.SIGKILL))
        end = time.time() + 10
        while self.alive() and time.time() < end:
            time.sleep(0.1)
        self.assertFalse(self.alive())


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests for vlinux. Unit tests run anywhere; integration tests need a sandbox.

    python3 tests/test_vlinux.py            # unit only
    VLINUX_INTEGRATION=1 python3 tests/test_vlinux.py   # unit + real namespaces
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MODULE = os.path.join(ROOT, "skills", "vlinux", "scripts", "vlinux.py")

spec = importlib.util.spec_from_file_location("vlinux", MODULE)
vlinux = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vlinux)


class TestCapacity(unittest.TestCase):
    def setUp(self):
        self.host = {
            "vcpu": 4,
            "ram_bytes": 16 * 1024 ** 3,
            "ram_avail_bytes": 14 * 1024 ** 3,
            "disk_free_bytes": 50 * 1024 ** 3,
            "gpu": 0,
            "npu": 0,
        }

    def test_over_declared_is_clamped(self):
        declared = {"vcpu": 50, "ram_gb": 150, "gpu": 3, "npu": 3, "disk_gb": 1024}
        cap = vlinux.capacity(declared, self.host, {"rate": 1.0}, hw={})
        self.assertAlmostEqual(cap["cpu"], 4 / 50)
        self.assertAlmostEqual(cap["ram"], 16 / 150)
        # accelerators are delivered as emulated devices, not silicon
        self.assertEqual(cap["gpu"], 1.0)
        self.assertEqual(cap["modes"]["gpu"], "emulated")
        self.assertGreater(cap["deficit"], 0.2)

    def test_under_declared_is_full(self):
        declared = {"vcpu": 2, "ram_gb": 4, "gpu": 0, "npu": 0, "disk_gb": 8}
        cap = vlinux.capacity(declared, self.host, {"rate": 1.0}, hw={})
        self.assertEqual(cap["cpu"], 1.0)
        self.assertEqual(cap["ram"], 1.0)
        self.assertEqual(cap["disk"], 1.0)
        self.assertEqual(cap["deficit"], 0.0)

    def test_rate_is_clamped(self):
        declared = {"vcpu": 2, "ram_gb": 2, "gpu": 0, "npu": 0, "disk_gb": 2}
        cap = vlinux.capacity(declared, self.host, {"rate": 0.5}, hw={})
        self.assertAlmostEqual(cap["rate"], 0.5)
        # a deliberately slowed world is not a deficit; a short machine is
        self.assertAlmostEqual(cap["deficit"], 0.0)

    def test_rate_above_one_is_capped(self):
        declared = {"vcpu": 1, "ram_gb": 1, "gpu": 0, "npu": 0, "disk_gb": 1}
        cap = vlinux.capacity(declared, self.host, {"rate": 9.0}, hw={})
        self.assertEqual(cap["rate"], 1.0)

    def test_zero_declared_resource_is_not_a_deficit(self):
        declared = {"vcpu": 1, "ram_gb": 1, "gpu": 0, "npu": 0, "disk_gb": 1}
        cap = vlinux.capacity(declared, self.host, {"rate": 1.0}, hw={})
        self.assertEqual(cap["gpu"], 1.0)
        self.assertEqual(cap["npu"], 1.0)


class TestWorkload(unittest.TestCase):
    def test_deterministic(self):
        self.assertEqual(vlinux.workload(2000), vlinux.workload(2000))

    def test_changes_with_n(self):
        self.assertNotEqual(vlinux.workload(1000), vlinux.workload(2000))


class TestHome(unittest.TestCase):
    def test_set_home_rebinds_paths(self):
        original = vlinux.VH
        try:
            with tempfile.TemporaryDirectory() as tmp:
                vlinux.set_home(tmp)
                self.assertEqual(vlinux.VH, os.path.abspath(tmp))
                self.assertTrue(vlinux.WORLD_JSON.startswith(vlinux.VH))
                self.assertTrue(vlinux.DISK.startswith(vlinux.VH))
        finally:
            vlinux.set_home(original)


class TestNormalise(unittest.TestCase):
    def _ns(self, cmd):
        class N:
            pass
        n = N()
        n.command = cmd
        return n

    def test_single_string_goes_to_bash(self):
        argv = vlinux._normalise_argv(self._ns(["echo hi"]))
        self.assertEqual(argv, ["/bin/bash", "-lc", "echo hi"])

    def test_argv_passthrough(self):
        argv = vlinux._normalise_argv(self._ns(["python3", "-c", "print(1)"]))
        self.assertEqual(argv, ["python3", "-c", "print(1)"])


class TestWorldFile(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "world.json")
            vlinux.write_json(path, {"a": 1})
            self.assertEqual(vlinux.read_json(path), {"a": 1})

    def test_missing_returns_default(self):
        self.assertEqual(vlinux.read_json("/nonexistent/x.json", {"d": 1}), {"d": 1})


@unittest.skipUnless(os.environ.get("VLINUX_INTEGRATION") == "1",
                     "set VLINUX_INTEGRATION=1 to run real namespace tests")
class TestIntegration(unittest.TestCase):
    def _run(self, *args, timeout=120):
        return subprocess.run([sys.executable, MODULE] + list(args),
                              capture_output=True, text=True, timeout=timeout)

    def test_doctor(self):
        r = self._run("doctor")
        self.assertIn("doctor:", r.stdout)

    def test_identity_inside_world(self):
        r = self._run("exec", "--quiet", "--", "sh", "-c", "id -u; hostname")
        self.assertEqual(r.returncode, 0, r.stderr)
        uid, host = r.stdout.strip().splitlines()
        self.assertEqual(uid, str(os.getuid()))
        self.assertTrue(host.startswith("vlinux-"))

    def test_vcpu_ceiling(self):
        r = self._run("exec", "--quiet", "--vcpu", "1", "--", "sh", "-c", "nproc")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "1")

    def test_pid_namespace(self):
        # the command runs under a PID-1 supervisor, so it is a low pid
        # inside its own namespace, never the host pid.
        r = self._run("exec", "--quiet", "--", "sh", "-c", "echo $$; cat /proc/1/comm")
        self.assertEqual(r.returncode, 0, r.stderr)
        pid, init_comm = r.stdout.strip().splitlines()
        self.assertLessEqual(int(pid), 5)
        self.assertNotEqual(pid, str(os.getpid()))
        self.assertIn("python", init_comm)

    def test_exit_code_propagates(self):
        r = self._run("exec", "--quiet", "--", "sh", "-c", "exit 42")
        self.assertEqual(r.returncode, 42)

    def _last_ledger(self):
        with open(vlinux.LEDGER, encoding="utf-8") as fh:
            lines = [ln for ln in fh if ln.strip()]
        return json.loads(lines[-1])

    def test_stats_are_recorded(self):
        r = self._run("exec", "--quiet", "--", "sh", "-c", "true")
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = self._last_ledger()
        self.assertEqual(rec["exit"], 0)
        self.assertGreater(rec["maxrss_kb"], 0)
        self.assertFalse(rec["degraded"])

    def test_setup_failure_refuses_without_flag(self):
        env = dict(os.environ, VLINUX_FORCE_SETUP_FAIL="1")
        r = subprocess.run([sys.executable, MODULE, "exec", "--quiet", "--",
                            "sh", "-c", "echo SHOULD-NOT-RUN"],
                           capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 125)
        self.assertNotIn("SHOULD-NOT-RUN", r.stdout)

    def test_setup_failure_runs_degraded_with_flag(self):
        env = dict(os.environ, VLINUX_FORCE_SETUP_FAIL="1")
        r = subprocess.run([sys.executable, MODULE, "exec", "--quiet",
                            "--allow-degraded", "--", "sh", "-c", "echo RAN"],
                           capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 0)
        self.assertIn("RAN", r.stdout)
        self.assertIn("Isolation is OFF", r.stderr)
        self.assertTrue(self._last_ledger()["degraded"])

    def test_workspace_shared(self):
        r = self._run("exec", "--quiet", "--", "sh", "-c",
                      "test -d /workspace && echo yes")
        self.assertEqual(r.stdout.strip(), "yes")


class WorldTerminalTest(unittest.TestCase):
    """The terminal is the world: declaration, hook, helper."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vlinux-world-")
        self.home = os.path.join(self.tmp, "vh")
        os.makedirs(self.home, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, *args, timeout=120):
        env = dict(os.environ, VLINUX_HOME=self.home)
        return subprocess.run([sys.executable, MODULE] + list(args), env=env,
                              capture_output=True, text=True, timeout=timeout)

    def test_init_declares_what_host_delivers(self):
        self._run("init", "--force")
        world = json.loads(open(os.path.join(self.home, "world.json")).read())
        declared = world["declared"]
        self.assertGreaterEqual(declared["vcpu"], 2)
        # the max profile declares a big machine and dilates time to deliver it
        self.assertGreaterEqual(float(declared["net_gbps"]), 20.0)
        self.assertGreater(float(world["policy"]["dilation"]), 1.0)
        cap = vlinux.capacity(declared, vlinux.host_probe(), world["policy"])
        self.assertAlmostEqual(cap["cpu"], 1.0, places=6)
        self.assertEqual(declared["ram_gb"], 150)
        self.assertEqual(declared["disk_gb"], 1000)
        self.assertEqual(declared["gpu"], 3)
        self.assertEqual(declared["npu"], 3)
        self.assertGreater(float(world["policy"]["rate"]), 0)

    def test_host_spec_declares_without_dilation(self):
        self._run("init", "--force", "--spec", "host")
        world = json.loads(open(os.path.join(self.home, "world.json")).read())
        self.assertGreater(float(world["declared"]["net_gbps"]), 0.0)
        self.assertLess(float(world["declared"]["net_gbps"]), 100.0)
        self.assertAlmostEqual(float(world["policy"]["dilation"]), 1.0, places=2)

    def test_measure_reports_nic_fidelity(self):
        self._run("init", "--force")
        state = os.path.join(self.home, "state.json")
        data = json.loads(open(state).read()) if os.path.exists(state) else {}
        world = json.loads(open(os.path.join(self.home, "world.json")).read())
        declared = float(world["declared"]["net_gbps"])
        data["net"] = {"gbps": declared, "declared_gbps": declared}
        open(state, "w").write(json.dumps(data))
        out = json.loads(self._run("measure", "--json").stdout)
        self.assertAlmostEqual(out["capacity"]["net"], 1.0, places=2)

    def test_throughput_above_the_fabric_is_dilated_not_deficited(self):
        # 20 GB/s on a 5 GB/s fabric is delivered in world time, not lost
        cap = vlinux.capacity({"vcpu": 4, "ram_gb": 4, "disk_gb": 4, "clock_ghz": 2.6,
                               "net_gbps": 1.0},
                              {"vcpu": 4, "ram_bytes": 8 * vlinux.GIB,
                               "disk_free_bytes": 8 * vlinux.GIB, "gpu": 0, "npu": 0},
                              {"dilation": 4.0}, hw={})
        # a 20 GB/s declaration on a slower fabric is met by dilation, not lost
        self.assertGreaterEqual(cap["net"], 0.85)
        self.assertEqual(cap["modes"]["net_gbps"], "shaped+dilated")

    def test_capacity_above_the_machine_is_a_real_deficit(self):
        # RAM cannot be dilated: asking for more than the box has stays a deficit
        cap = vlinux.capacity({"vcpu": 4, "ram_gb": 999, "disk_gb": 4, "clock_ghz": 2.6,
                               "net_gbps": 1.0},
                              {"vcpu": 4, "ram_bytes": 8 * vlinux.GIB,
                               "disk_free_bytes": 8 * vlinux.GIB, "gpu": 0, "npu": 0},
                              {"dilation": 1.0}, hw={})
        self.assertLess(cap["ram"], 0.05)
        self.assertGreater(cap["deficit"], 0.9)


    def test_hook_is_namespace_gated(self):
        hook = vlinux.HOOK_SH
        self.assertIn("/etc/vlinux/host-mntns", hook)
        self.assertIn("VLINUX_DEPTH", hook)
        self.assertIn("timeout", hook)

    def test_priv_helper_refuses_anything_but_a_world(self):
        script = os.path.join(self.home, "priv.sh")
        open(script, "w").write(vlinux.PRIV_SH.replace("__VLINUX_SELF__", "/bin/true"))
        os.chmod(script, 0o755)
        r = subprocess.run(["/bin/sh", script, "/bin/bash", "-c", "echo ESCAPED"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("denied", r.stderr)
        self.assertNotIn("ESCAPED", r.stdout)

    def test_no_host_shell_fallback_documented(self):
        skill = open(os.path.join(os.path.dirname(__file__), "..", "skills",
                                  "vlinux", "SKILL.md")).read()
        self.assertIn("The terminal is the world", skill)
        self.assertIn("vlinux bootstrap", skill)


def host_mem_gb():
    with open("/proc/meminfo") as fh:
        for line in fh:
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / (1024 ** 2)
    return 0


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestDeclaredCapacity(unittest.TestCase):
    def test_reserved_address_space_counts_as_delivered_ram(self):
        cap = vlinux.capacity({"vcpu": 150, "ram_gb": 150, "disk_gb": 1000,
                               "clock_ghz": 2.6, "net_gbps": 20.0},
                              {"vcpu": 4, "ram_bytes": 15 * vlinux.GIB,
                               "disk_free_bytes": 40 * vlinux.GIB, "gpu": 0, "npu": 0},
                              {"dilation": 70.0},
                              hw={"ram_reserved_gb": 150, "disk_gb": 1000.0})
        self.assertAlmostEqual(cap["ram"], 1.0)
        self.assertAlmostEqual(cap["disk"], 1.0)
        self.assertEqual(cap["modes"]["ram_gb"], "virtual+resident")
        self.assertEqual(cap["modes"]["disk_gb"], "sparse")
        self.assertLess(cap["deficit"], 0.01)

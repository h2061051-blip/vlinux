#!/usr/bin/env python3
"""Tests for vlinux. Unit tests run anywhere; integration tests need a sandbox.

    python3 tests/test_vlinux.py            # unit only
    VLINUX_INTEGRATION=1 python3 tests/test_vlinux.py   # unit + real namespaces
"""
import importlib.util
import json
import os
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
        cap = vlinux.capacity(declared, self.host, {"rate": 1.0})
        self.assertAlmostEqual(cap["cpu"], 4 / 50)
        self.assertAlmostEqual(cap["ram"], 16 / 150)
        self.assertEqual(cap["gpu"], 0.0)
        self.assertGreater(cap["deficit"], 0.5)

    def test_under_declared_is_full(self):
        declared = {"vcpu": 2, "ram_gb": 4, "gpu": 0, "npu": 0, "disk_gb": 8}
        cap = vlinux.capacity(declared, self.host, {"rate": 1.0})
        self.assertEqual(cap["cpu"], 1.0)
        self.assertEqual(cap["ram"], 1.0)
        self.assertEqual(cap["disk"], 1.0)
        self.assertEqual(cap["deficit"], 0.0)

    def test_rate_is_clamped(self):
        declared = {"vcpu": 2, "ram_gb": 2, "gpu": 0, "npu": 0, "disk_gb": 2}
        cap = vlinux.capacity(declared, self.host, {"rate": 0.5})
        self.assertAlmostEqual(cap["rate"], 0.5)
        self.assertAlmostEqual(cap["deficit"], 0.5)

    def test_rate_above_one_is_capped(self):
        declared = {"vcpu": 1, "ram_gb": 1, "gpu": 0, "npu": 0, "disk_gb": 1}
        cap = vlinux.capacity(declared, self.host, {"rate": 9.0})
        self.assertEqual(cap["rate"], 1.0)

    def test_zero_declared_resource_is_not_a_deficit(self):
        declared = {"vcpu": 1, "ram_gb": 1, "gpu": 0, "npu": 0, "disk_gb": 1}
        cap = vlinux.capacity(declared, self.host, {"rate": 1.0})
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


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Component tests: run the real daemon against tests/fake_perf.py (Linux only, no root).

Covers: slice pipeline end to end, self-healing after perf is killed, stall detection,
monotonic clock fallback, graceful shutdown flushing the final slice.
"""
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import cpuprof  # noqa: E402

FAKE = os.path.join(HERE, "fake_perf.py")


def wait_for(pred, timeout, step=0.2):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


@unittest.skipUnless(os.name == "posix", "daemon tests need POSIX signals")
class DaemonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cpuprof-daemon-")
        os.chmod(FAKE, os.stat(FAKE).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.conf = os.path.join(self.tmp, "cpuprof.conf")
        with open(self.conf, "w") as f:
            f.write("[cpuprof]\ndata_dir = %s\nperf_bin = %s\nslice_seconds = 1\ngc_interval = 1\n"
                    "stall_factor = 1\nstall_grace_seconds = 3\nmin_free_pct = 0\nresume_free_pct = 0\n"
                    % (os.path.join(self.tmp, "data"), FAKE))
        self.cfg = cpuprof.Config.load(self.conf)
        self.proc = None

    def tearDown(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        subprocess.call(["pkill", "-9", "-f", FAKE + " record"], stderr=subprocess.DEVNULL)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start(self, **env):
        e = dict(os.environ)
        e.update(env)
        self.log = open(os.path.join(self.tmp, "daemon.log"), "w")
        self.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "cpuprof.py"), "-c", self.conf, "daemon"],
                                     stdout=self.log, stderr=subprocess.STDOUT, env=e)

    def state(self):
        try:
            with open(self.cfg.state_path) as f:
                return json.load(f)
        except (IOError, ValueError):
            return {}

    def daemon_log(self):
        with open(os.path.join(self.tmp, "daemon.log")) as f:
            return f.read()

    def test_pipeline_selfheal_and_shutdown(self):
        self.start()
        self.assertTrue(wait_for(lambda: len(cpuprof.load_index(self.cfg)) >= 2, 15), self.daemon_log())
        st = self.state()
        self.assertEqual(st["status"], "running")
        self.assertEqual(st["clock"], "realtime")
        e = cpuprof.load_index(self.cfg)[0]
        self.assertGreater(e["samples"], 0)
        self.assertGreater(e["idle"], 0)
        # the stored data is queryable and contains the fixture's process
        r = cpuprof.query(self.cfg, e["start"], e["end"])
        self.assertTrue(any(k.startswith("sh;") for k in r.stacks))
        # processed raw slices are kept as .done for deep dives
        self.assertTrue(cpuprof.raw_done_files(self.cfg))

        # self-healing: kill -9 perf, the daemon restarts it
        old = st["perf_pid"]
        os.kill(old, signal.SIGKILL)
        self.assertTrue(wait_for(lambda: self.state().get("perf_pid") not in (None, old), 10), self.daemon_log())
        self.assertGreaterEqual(self.state()["restarts"], 1)
        n = len(cpuprof.load_index(self.cfg))
        self.assertTrue(wait_for(lambda: len(cpuprof.load_index(self.cfg)) > n, 10))

        # graceful stop: SIGTERM -> perf gets SIGINT -> final slice processed -> state stopped
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(timeout=30), 0)
        self.assertEqual(self.state()["status"], "stopped")
        self.assertEqual(cpuprof.pending_slices(self.cfg), [])
        out = subprocess.run([sys.executable, os.path.join(ROOT, "cpuprof.py"), "-c", self.conf, "status"],
                             stdout=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(out.returncode, 1)          # stopped daemon = degraded
        self.assertIn("NOT RUNNING", out.stdout)

    def test_stall_detection(self):
        self.start(FAKE_PERF_HANG="1")
        self.assertTrue(wait_for(lambda: "perf looks stuck" in self.daemon_log(), 20), self.daemon_log())
        self.assertTrue(wait_for(lambda: self.state().get("restarts", 0) >= 1, 5))
        self.assertEqual(self.state()["last_error"], "perf stalled")

    def test_monotonic_fallback(self):
        self.start(FAKE_PERF_NO_REALTIME="1")
        self.assertTrue(wait_for(lambda: self.state().get("clock") == "monotonic", 10), self.daemon_log())
        run_dirs = os.listdir(self.cfg.raw_dir)
        self.assertTrue(run_dirs)
        with open(os.path.join(self.cfg.raw_dir, run_dirs[0], "meta.json")) as f:
            meta = json.load(f)
        self.assertEqual(meta["clock"], "monotonic")
        self.assertGreater(meta["offset"], 1e9)
        self.assertNotIn("-k", meta["cmd"])

    def test_missing_perf_fails_fast(self):
        with open(self.conf) as f:
            text = f.read().replace(FAKE, "/nonexistent/perf")
        with open(self.conf, "w") as f:
            f.write(text)
        self.cfg = cpuprof.Config.load(self.conf)
        self.start()
        self.assertEqual(self.proc.wait(timeout=10), 2)
        self.assertEqual(self.state()["status"], "failed")


if __name__ == "__main__":
    unittest.main()

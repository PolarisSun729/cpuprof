"""Unit tests for cpuprof (standard library unittest, no perf/root needed).

Run:  python3 -m unittest discover -s tests -v
"""
import gzip
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import cpuprof  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "perf_script_real.txt")

SYNTH = """\
java 4242/4250 [001] 1700000000.100000:
\t    7f0000001000 hot_loop+0x1a (/opt/app/bin/server)
\t    7f0000002000 handle_request (/opt/app/bin/server)
\t    7f0000003000 main (/opt/app/bin/server)

swapper     0/0     [000] 1700000000.200000:
\tffffffff81000000 default_idle ([kernel.kallsyms])

Web Content 77/78 [002] 1700000001.900000:
\tffffffff81000100 do_syscall_64 ([kernel.kallsyms])
\t    7f0000004000 [unknown] (/usr/lib/libxul.so)

java 4242/4251 [001] 1700000002.000000:
\t    7f0000001000 a;b (/opt/app/bin/server)
"""


class TmpCfgMixin(object):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cpuprof-test-")
        self.cfg = cpuprof.Config.load(os.path.join(self.tmp, "none.conf"), {"data_dir": self.tmp})
        self.cfg.ensure_dirs()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add_segment(self, records, name=None, raw=None):
        """records: list of (sec, pid, comm, stack, count); returns index entry."""
        agg = cpuprof.SliceAggregator()
        for sec, pid, comm, stack, n in records:
            for _ in range(n):
                if pid == 0:
                    agg.add(sec + 0.5, 0, "swapper", 0, [])
                else:
                    agg.add(sec + 0.5, pid, comm, 0, stack.split(";"))
        day_dir = os.path.join(self.cfg.seg_dir, time.strftime("%Y%m%d", time.localtime(agg.min_sec)))
        if not os.path.isdir(day_dir):
            os.makedirs(day_dir)
        path = os.path.join(day_dir, name or "%d.folded.gz" % agg.min_sec)
        agg.write(path)
        entry = {"file": os.path.relpath(path, self.tmp).replace(os.sep, "/"), "start": agg.min_sec,
                 "end": agg.max_sec, "samples": agg.samples, "idle": agg.idle_samples, "lost": 0,
                 "bytes": os.path.getsize(path), "raw": raw, "created": time.time()}
        cpuprof.append_index(self.cfg, entry)
        return entry


class ParseTests(unittest.TestCase):
    def test_real_perf_output(self):
        with open(FIXTURE, encoding="utf-8") as f:
            recs = list(cpuprof.parse_perf_script(f))
        self.assertGreater(len(recs), 10)
        ts, pid, comm, cpu, frames = recs[0]
        self.assertEqual((pid, comm, cpu), (117215, "sh", 0))
        self.assertGreater(ts, 1.7e9)   # CLOCK_REALTIME timestamps are epoch seconds
        idle = [r for r in recs if r[1] == 0]
        busy = [r for r in recs if r[1] != 0]
        self.assertTrue(idle and busy)
        self.assertTrue(all(r[2] == "swapper" for r in idle))
        # unknown user frames are named after their DSO, root first
        self.assertIn("[dash]", busy[0][4])
        self.assertTrue(any(f.endswith("_[k]") for r in idle for f in r[4]))

    def test_synthetic_details(self):
        recs = list(cpuprof.parse_perf_script(io.StringIO(SYNTH)))
        self.assertEqual(len(recs), 4)
        self.assertEqual(recs[0][1:4], (4242, "java", 1))
        self.assertEqual(recs[0][4], ["main", "handle_request", "hot_loop"])     # root -> leaf, offset stripped
        self.assertEqual(recs[2][2], "Web Content")                             # comm with a space
        self.assertEqual(recs[2][4], ["[libxul.so]", "do_syscall_64_[k]"])
        self.assertEqual(recs[3][4], ["a:b"])                                   # ';' cannot break folded format

    def test_aggregator_idle_and_roundtrip(self):
        agg = cpuprof.SliceAggregator()
        for r in cpuprof.parse_perf_script(io.StringIO(SYNTH)):
            agg.add(*r)
        self.assertEqual((agg.samples, agg.idle_samples), (3, 1))
        self.assertEqual((agg.min_sec, agg.max_sec), (1700000000, 1700000002))
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "s.folded.gz")
            agg.write(path)
            recs = list(cpuprof.read_segment(path))
            self.assertIn(("S", 1700000000, 4242, "java", "main;handle_request;hot_loop", 1), recs)
            self.assertIn(("I", 1700000000, 0, 1), recs)
            self.assertFalse(any("swapper" in str(r) for r in recs))
        finally:
            shutil.rmtree(tmp)

    def test_monotonic_offset(self):
        agg = cpuprof.SliceAggregator(offset=1000.0)
        agg.add(5.5, 1, "x", 0, ["f"])
        self.assertEqual(agg.min_sec, 1005)


class TimeTests(unittest.TestCase):
    NOW = time.mktime((2026, 12, 4, 9, 0, 0, 0, 0, -1))

    def test_formats(self):
        n = self.NOW
        self.assertEqual(cpuprof.parse_time("2026-12-04 03:12", n), time.mktime((2026, 12, 4, 3, 12, 0, 0, 0, -1)))
        self.assertEqual(cpuprof.parse_time("2026-12-04T03:12:30", n), time.mktime((2026, 12, 4, 3, 12, 30, 0, 0, -1)))
        self.assertEqual(cpuprof.parse_time("03:12", n), time.mktime((2026, 12, 4, 3, 12, 0, 0, 0, -1)))
        self.assertEqual(cpuprof.parse_time("23:50", n), time.mktime((2026, 12, 3, 23, 50, 0, 0, 0, -1)))  # future -> yesterday
        self.assertEqual(cpuprof.parse_time("-10m", n), n - 600)
        self.assertEqual(cpuprof.parse_time("1700000000", n), 1700000000)
        self.assertEqual(cpuprof.parse_time("now", n), n)
        self.assertRaises(ValueError, cpuprof.parse_time, "yesterday-ish", n)

    def test_durations_and_windows(self):
        self.assertEqual(cpuprof.parse_duration("90"), 90)
        self.assertEqual(cpuprof.parse_duration("2m"), 120)
        self.assertEqual(cpuprof.parse_duration("1.5h"), 5400)
        self.assertRaises(ValueError, cpuprof.parse_duration, "2 minutes")
        n = self.NOW
        T = 1700000000
        self.assertEqual(cpuprof.resolve_window(at=str(T), window="2m", now=n), (T - 60, T + 60))
        self.assertEqual(cpuprof.resolve_window(frm=str(T), to=str(T + 300), now=n), (T, T + 300))
        self.assertEqual(cpuprof.resolve_window(frm=str(T), window="30s", now=n), (T, T + 30))
        self.assertEqual(cpuprof.resolve_window(window="5m", now=n), (int(n - 300), int(n)))


class QueryTests(TmpCfgMixin, unittest.TestCase):
    def setUp(self):
        super(QueryTests, self).setUp()
        T = 1700000000
        self.T = T
        self.add_segment([(T + 0, 10, "api", "main;serve;json_encode", 5),
                          (T + 1, 10, "api", "main;serve;json_encode", 5),
                          (T + 1, 20, "db", "main;query;btree_search", 3),
                          (T + 1, 0, "", "", 7)])
        self.add_segment([(T + 60, 10, "api", "main;serve;regex_match", 9),
                          (T + 61, 0, "", "", 1)])

    def test_second_granularity(self):
        r = cpuprof.query(self.cfg, self.T + 1, self.T + 1)
        self.assertEqual(r.stacks, Counter({"api;main;serve;json_encode": 5, "db;main;query;btree_search": 3}))
        self.assertEqual((r.busy, r.idle, r.segments), (8, 7, 1))

    def test_window_spanning_segments(self):
        r = cpuprof.query(self.cfg, self.T, self.T + 120)
        self.assertEqual(r.segments, 2)
        self.assertEqual(sum(r.stacks.values()), 22)

    def test_filters(self):
        r = cpuprof.query(self.cfg, self.T, self.T + 120, comm="^db$")
        self.assertEqual(list(r.stacks), ["db;main;query;btree_search"])
        self.assertEqual(r.busy, 22)  # utilization ignores filters
        r = cpuprof.query(self.cfg, self.T, self.T + 120, pids={10}, per_pid=True)
        self.assertTrue(all(k.startswith("api-10;") for k in r.stacks))

    def test_summary_and_top(self):
        r = cpuprof.query(self.cfg, self.T, self.T + 1)
        buf = io.StringIO()
        warns = cpuprof.summarize(self.cfg, r, out=buf)
        self.assertIn("coverage 100%", buf.getvalue())
        self.assertIn("utilization", buf.getvalue())
        self.assertEqual(warns, [])
        total, rows = cpuprof.top_functions(r.stacks)
        self.assertEqual(total, 13)
        self.assertEqual(rows[0], ("json_encode", 10, 10))
        self.assertIn("json_encode", cpuprof.format_top(r.stacks))
        self.assertIn("api;main;serve;json_encode 10\n", cpuprof.format_folded(r.stacks))

    def test_gap_warning(self):
        r = cpuprof.query(self.cfg, self.T, self.T + 59)
        buf = io.StringIO()
        warns = cpuprof.summarize(self.cfg, r, out=buf)
        self.assertTrue(any("of the window has data" in w for w in warns))
        r = cpuprof.query(self.cfg, self.T + 1000, self.T + 1100)
        warns = cpuprof.summarize(self.cfg, r, out=io.StringIO())
        self.assertTrue(any("no samples" in w for w in warns))


class StealTests(TmpCfgMixin, unittest.TestCase):
    def write_stat(self, path, steal, total_extra):
        # user nice system idle iowait irq softirq steal
        with open(path, "w") as f:
            f.write("cpu  %d 0 0 %d 0 0 0 %d 0 0\ncpu0 1 0 0 1 0 0 0 0 0 0\n" % (100, 1000 + total_extra, steal))

    def test_steal_pct_and_warning(self):
        stat = os.path.join(self.tmp, "stat")
        rec = cpuprof.StealRecorder(self.cfg, stat_path=stat)
        T = 1700000000
        self.write_stat(stat, 0, 0)
        self.assertIsNone(rec.tick(T))
        self.write_stat(stat, 25, 75)          # +25 steal over +100 total ticks
        self.assertAlmostEqual(rec.tick(T + 1), 25.0)
        self.write_stat(stat, 50, 150)
        rec.tick(T + 3)                         # delayed loop: fills T+2 and T+3
        rec.flush()
        vals = cpuprof.read_steal(self.cfg, T, T + 10)
        self.assertEqual(len(vals), 3)
        self.assertAlmostEqual(vals[0], 25.0)
        self.add_segment([(T + 1, 10, "api", "main;work", 5), (T + 2, 0, "", "", 5)])
        r = cpuprof.query(self.cfg, T + 1, T + 3)
        warns = cpuprof.summarize(self.cfg, r, out=io.StringIO())
        self.assertTrue(any("steal" in w and "hypervisor" in w for w in warns))


class StorageTests(TmpCfgMixin, unittest.TestCase):
    def test_torn_index_line_is_ignored(self):
        e = self.add_segment([(1700000000, 1, "a", "f", 1)])
        with open(self.cfg.index_path, "a") as f:
            f.write('{"file": "data/x", "sta')
        self.assertEqual([x["file"] for x in cpuprof.load_index(self.cfg)], [e["file"]])

    def test_rebuild_index_recovers_orphans(self):
        e = self.add_segment([(1700000000, 1, "a", "f", 2), (1700000005, 0, "", "", 3)])
        os.remove(self.cfg.index_path)
        self.assertEqual(cpuprof.rebuild_index(self.cfg), 1)
        idx = cpuprof.load_index(self.cfg)
        self.assertEqual((idx[0]["file"], idx[0]["start"], idx[0]["end"], idx[0]["samples"], idx[0]["idle"]),
                         (e["file"], 1700000000, 1700000005, 2, 3))
        self.assertEqual(cpuprof.rebuild_index(self.cfg), 0)

    def test_gc_retention_age(self):
        now = 1700000000 + 100 * 3600
        old = self.add_segment([(1700000000, 1, "a", "f", 1)])
        new = self.add_segment([(now - 60, 1, "a", "f", 1)])
        stats = cpuprof.run_gc(self.cfg, now=now)
        self.assertEqual(stats["segments"], 1)
        self.assertFalse(os.path.exists(self.cfg.p(old["file"])))
        self.assertEqual([e["file"] for e in cpuprof.load_index(self.cfg)], [new["file"]])

    def test_gc_total_cap_removes_raw_then_oldest(self):
        now = 1700000000 + 3600
        segs = [self.add_segment([(1700000000 + i * 60 + j, 1, "a", "f%d_%d" % (i, j), 1) for j in range(60)])
                for i in range(5)]
        run = os.path.join(self.cfg.raw_dir, "r1")
        os.makedirs(run)
        raw = os.path.join(run, "perf.data.2023111400000000.done")
        with open(raw, "wb") as f:
            f.write(b"x" * 300000)
        os.utime(raw, (now - 10, now - 10))
        without_raw = cpuprof.du(self.tmp) - 300000
        self.cfg.max_total_mb = (without_raw - segs[0]["bytes"] / 2.0) / 1048576.0
        stats = cpuprof.run_gc(self.cfg, now=now)
        self.assertEqual(stats["raw"], 1)
        self.assertGreaterEqual(stats["segments"], 1)
        left = [e["file"] for e in cpuprof.load_index(self.cfg)]
        self.assertNotIn(segs[0]["file"], left)
        self.assertIn(segs[-1]["file"], left)
        self.assertLessEqual(cpuprof.du(self.tmp), self.cfg.max_total_mb * 1048576)

    def test_gc_raw_window_and_size(self):
        now = 1700000000
        run = os.path.join(self.cfg.raw_dir, "r1")
        os.makedirs(run)
        files = []
        for i, age in enumerate([3600, 600, 300, 60]):
            p = os.path.join(run, "perf.data.%d.done" % i)
            with open(p, "wb") as f:
                f.write(b"x" * 400 * 1024)
            os.utime(p, (now - age, now - age))
            files.append(p)
        self.cfg.raw_keep_minutes = 30
        self.cfg.raw_max_mb = 1.0          # only two 400K files fit
        cpuprof.run_gc(self.cfg, now=now)
        self.assertEqual([os.path.exists(p) for p in files], [False, False, True, True])

    def test_gc_removes_finished_empty_runs_but_not_current(self):
        for name in ("old", "cur"):
            os.makedirs(os.path.join(self.cfg.raw_dir, name))
        cpuprof.run_gc(self.cfg, current_run="cur")
        self.assertEqual(sorted(os.listdir(self.cfg.raw_dir)), ["cur"])


class SvgTests(unittest.TestCase):
    def test_flamegraph_is_valid_and_complete(self):
        stacks = Counter({"api;main;serve;json_encode": 70, "api;main;serve;log<T>&": 20, "db;main;q": 10})
        svg = cpuprof.render_flamegraph(stacks, "t", "sub")
        root = ET.fromstring(svg.encode("utf-8"))
        titles = [t.text for t in root.iter("{http://www.w3.org/2000/svg}title")]
        self.assertIn("json_encode (70 samples, 70.00%)", titles)
        self.assertIn("all (100 samples, 100.00%)", titles)
        self.assertTrue(any("log<T>&" in t for t in titles))   # escaped correctly
        self.assertIn("function zoom", svg)

    def test_diff_colors(self):
        target = Counter({"app;main;hot": 80, "app;main;cold": 20})
        base = Counter({"app;main;hot": 20, "app;main;cold": 80})
        svg = cpuprof.render_flamegraph(target, "d", baseline=base)
        root = ET.fromstring(svg.encode("utf-8"))
        fills = {}
        for g in root.iter("{http://www.w3.org/2000/svg}g"):
            rect = g.find("{http://www.w3.org/2000/svg}rect")
            fills[g.get("data-n")] = rect.get("fill")
        self.assertTrue(fills["hot"].startswith("rgb(250,"))         # red family
        self.assertTrue(fills["cold"].endswith(",250)"))             # blue family
        self.assertIn("+60.00% vs baseline", svg)

    def test_empty(self):
        svg = cpuprof.render_flamegraph(Counter(), "empty")
        ET.fromstring(svg.encode("utf-8"))
        self.assertIn("no samples", svg)


class ConfigTests(unittest.TestCase):
    def test_file_and_overrides(self):
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "c.conf")
            with open(path, "w") as f:
                f.write("[cpuprof]\nslice_seconds = 30\ncall_graph = dwarf\nmin_free_pct = 20\nresume_free_pct = 5\n")
            c = cpuprof.Config.load(path, {"data_dir": tmp})
            self.assertEqual((c.slice_seconds, c.call_graph, c.data_dir, c.frequency), (30, "dwarf", tmp, 99))
            self.assertEqual(c.resume_free_pct, 20)    # hysteresis can't be inverted
            cmd = cpuprof.perf_record_cmd(c, "/x/perf.data", "realtime")
            self.assertIn("--switch-output=30s", cmd)
            self.assertIn("dwarf,16384", cmd)
            self.assertEqual(cmd[cmd.index("-k") + 1], "CLOCK_REALTIME")
            self.assertNotIn("-k", cpuprof.perf_record_cmd(c, "/x/perf.data", "monotonic"))
            with open(path, "w") as f:
                f.write("[cpuprof]\ncall_graph = magic\n")
            self.assertRaises(ValueError, cpuprof.Config.load, path)
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()

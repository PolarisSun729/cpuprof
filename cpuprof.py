#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cpuprof - a 7x24 continuous CPU profiling "black box" built on Linux perf.

perf runs permanently in the background and rotates its output every N seconds.
Every finished slice is symbolized immediately (while the processes and binaries
still exist) and stored as per-second folded stacks. When something goes wrong you
only need a point in time:

    cpuprof query --at "2026-12-04 03:12" --window 2m -o flame.svg
    cpuprof diff  --at 03:12 --baseline-at 02:50 --window 2m -o diff.svg

Pure Python standard library, Python >= 3.6.
"""
from __future__ import print_function

import argparse
import configparser
import glob
import gzip
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from xml.sax.saxutils import escape as xml_escape

VERSION = "1.0.0"
DEFAULT_CONFIG = "/etc/cpuprof.conf"

DEFAULTS = {
    "data_dir": "/var/lib/cpuprof",
    "perf_bin": "perf",
    "event": "cpu-clock",          # software event: works on bare metal, VMs, containers
    "frequency": "99",             # 99 Hz, not 100: avoid lockstep with timer ticks
    "call_graph": "fp",            # fp | dwarf | lbr
    "slice_seconds": "60",
    "retention_hours": "72",
    "max_total_mb": "2048",
    "raw_keep_minutes": "30",
    "raw_max_mb": "500",
    "min_free_pct": "10",
    "resume_free_pct": "15",
    "steal_warn_pct": "10",
    "gc_interval": "60",
    "stall_factor": "2",
    "stall_grace_seconds": "30",
    "low_priority": "yes",
}

SLICE_RE = re.compile(r"^perf\.data\.(\d+)$")


def log(msg, *args):
    if args:
        msg = msg % args
    sys.stderr.write("%s cpuprof[%d]: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), msg))
    sys.stderr.flush()


# --------------------------------------------------------------------------- config

class Config(object):
    def __init__(self, raw):
        self.raw = dict(raw)
        g = raw.get
        self.data_dir = g("data_dir")
        self.perf_bin = g("perf_bin")
        self.event = g("event")
        self.frequency = int(g("frequency"))
        self.call_graph = g("call_graph")
        self.slice_seconds = int(g("slice_seconds"))
        self.retention_hours = float(g("retention_hours"))
        self.max_total_mb = float(g("max_total_mb"))
        self.raw_keep_minutes = float(g("raw_keep_minutes"))
        self.raw_max_mb = float(g("raw_max_mb"))
        self.min_free_pct = float(g("min_free_pct"))
        self.resume_free_pct = float(g("resume_free_pct"))
        self.steal_warn_pct = float(g("steal_warn_pct"))
        self.gc_interval = int(g("gc_interval"))
        self.stall_factor = float(g("stall_factor"))
        self.stall_grace = float(g("stall_grace_seconds"))
        self.low_priority = str(g("low_priority")).lower() in ("1", "yes", "true", "on")
        if self.call_graph not in ("fp", "dwarf", "lbr"):
            raise ValueError("call_graph must be fp, dwarf or lbr")
        if self.resume_free_pct < self.min_free_pct:
            self.resume_free_pct = self.min_free_pct

    @classmethod
    def load(cls, path=None, overrides=None):
        raw = dict(DEFAULTS)
        path = path or os.environ.get("CPUPROF_CONFIG") or DEFAULT_CONFIG
        if path and os.path.exists(path):
            cp = configparser.ConfigParser()
            cp.read(path)
            if cp.has_section("cpuprof"):
                raw.update(dict(cp.items("cpuprof")))
        if os.environ.get("CPUPROF_DATA_DIR"):
            raw["data_dir"] = os.environ["CPUPROF_DATA_DIR"]
        for k, v in (overrides or {}).items():
            if v is not None:
                raw[k] = str(v)
        return cls(raw)

    def p(self, *parts):
        return os.path.join(self.data_dir, *parts)

    @property
    def raw_dir(self):
        return self.p("raw")

    @property
    def seg_dir(self):
        return self.p("data")

    @property
    def failed_dir(self):
        return self.p("failed")

    @property
    def steal_dir(self):
        return self.p("steal")

    @property
    def index_path(self):
        return self.p("index.jsonl")

    @property
    def state_path(self):
        return self.p("state.json")

    def ensure_dirs(self):
        for d in (self.data_dir, self.raw_dir, self.seg_dir, self.failed_dir, self.steal_dir):
            if not os.path.isdir(d):
                os.makedirs(d)


# --------------------------------------------------------------------------- perf script parsing

HEADER_RE = re.compile(r"^(?P<comm>.*?)\s+(?P<pid>-?\d+)/(?P<tid>-?\d+)\s+\[(?P<cpu>\d+)\]\s+(?P<time>\d+\.\d+):")
FRAME_RE = re.compile(r"^\s*([0-9a-fA-F]+)\s+(.*?)\s+\((.*)\)\s*$")
OFFSET_RE = re.compile(r"\+0x[0-9a-fA-F]+$")


def clean_frame(sym, dso):
    """Turn one perf script frame into a flame graph frame name."""
    sym = (sym or "").strip()
    dso = (dso or "").strip()
    if not sym or sym.startswith("[unknown]"):
        base = os.path.basename(dso) if dso and dso != "[unknown]" else "unknown"
        name = "[%s]" % base.strip("[]")
    else:
        name = OFFSET_RE.sub("", sym)
    name = name.replace(";", ":").replace("\t", " ")
    if dso.startswith("[kernel") or dso.startswith("[guest.kernel"):
        name += "_[k]"
    return name


def parse_perf_script(lines):
    """Yield (timestamp, pid, comm, cpu, frames_root_to_leaf) for each sample."""
    cur = None
    frames = []
    for line in lines:
        line = line.rstrip("\n")
        if not line.strip():
            if cur is not None:
                yield cur + (frames[::-1],)
            cur, frames = None, []
            continue
        if line[0] in " \t":
            if cur is not None:
                m = FRAME_RE.match(line)
                if m:
                    frames.append(clean_frame(m.group(2), m.group(3)))
            continue
        if cur is not None:
            yield cur + (frames[::-1],)
            frames = []
        m = HEADER_RE.match(line)
        if m:
            comm = m.group("comm").strip().replace("\t", " ").replace(";", ":") or "?"
            cur = (float(m.group("time")), int(m.group("pid")), comm, int(m.group("cpu")))
        else:
            cur = None
    if cur is not None:
        yield cur + (frames[::-1],)


class SliceAggregator(object):
    """Aggregates samples of one slice into per-second folded stacks.

    Idle samples (pid 0 / swapper) are dropped from the stacks but counted per second
    and per CPU, so CPU utilization can still be computed.
    """

    def __init__(self, offset=0.0):
        self.offset = offset
        self.stacks = Counter()   # (sec, pid, comm, stack) -> count
        self.idle = Counter()     # (sec, cpu) -> count
        self.samples = 0
        self.idle_samples = 0
        self.min_sec = None
        self.max_sec = None

    def add(self, ts, pid, comm, cpu, frames):
        sec = int(ts + self.offset)
        if self.min_sec is None or sec < self.min_sec:
            self.min_sec = sec
        if self.max_sec is None or sec > self.max_sec:
            self.max_sec = sec
        if pid == 0:
            self.idle[(sec, cpu)] += 1
            self.idle_samples += 1
        else:
            stack = ";".join(frames) if frames else "[no-stack]"
            self.stacks[(sec, pid, comm, stack)] += 1
            self.samples += 1

    def write(self, path):
        tmp = path + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            for (sec, pid, comm, stack), n in sorted(self.stacks.items()):
                f.write("S\t%d\t%d\t%s\t%s\t%d\n" % (sec, pid, comm, stack, n))
            for (sec, cpu), n in sorted(self.idle.items()):
                f.write("I\t%d\t%d\t%d\n" % (sec, cpu, n))
        os.replace(tmp, path)


def read_segment(path):
    """Yield ('S', sec, pid, comm, stack, count) and ('I', sec, cpu, count) records."""
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if parts[0] == "S" and len(parts) == 6:
                yield ("S", int(parts[1]), int(parts[2]), parts[3], parts[4], int(parts[5]))
            elif parts[0] == "I" and len(parts) == 4:
                yield ("I", int(parts[1]), int(parts[2]), int(parts[3]))


# --------------------------------------------------------------------------- index

INDEX_LOCK = threading.Lock()


def load_index(cfg):
    out = []
    try:
        with open(cfg.index_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue  # tolerate a torn last line after a crash
    except IOError:
        pass
    out.sort(key=lambda e: (e["start"], e["file"]))
    return out


def append_index(cfg, entry):
    with open(cfg.index_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())


def rewrite_index(cfg, entries):
    tmp = cfg.index_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, cfg.index_path)


def rebuild_index(cfg):
    """Re-add segments that exist on disk but are missing from the index (crash recovery)."""
    with INDEX_LOCK:
        entries = load_index(cfg)
        known = set(e["file"] for e in entries)
        added = 0
        for path in sorted(glob.glob(os.path.join(cfg.seg_dir, "*", "*.folded.gz"))):
            rel = os.path.relpath(path, cfg.data_dir).replace(os.sep, "/")
            if rel in known:
                continue
            try:
                lo, hi, n, idle = None, None, 0, 0
                for rec in read_segment(path):
                    sec = rec[1]
                    lo = sec if lo is None else min(lo, sec)
                    hi = sec if hi is None else max(hi, sec)
                    if rec[0] == "S":
                        n += rec[5]
                    else:
                        idle += rec[3]
            except (IOError, OSError, EOFError, ValueError):
                log("removing unreadable segment %s", path)
                _rm(path)
                continue
            if lo is None:
                _rm(path)
                continue
            entries.append({"file": rel, "start": lo, "end": hi, "samples": n, "idle": idle,
                            "lost": 0, "bytes": os.path.getsize(path), "raw": None,
                            "created": time.time(), "recovered": True})
            added += 1
        if added:
            entries.sort(key=lambda e: (e["start"], e["file"]))
            rewrite_index(cfg, entries)
        return added


# --------------------------------------------------------------------------- steal accounting

def read_proc_stat(path="/proc/stat"):
    """Return (total_ticks, steal_ticks, idle_ticks) from the aggregate cpu line."""
    with open(path) as f:
        for line in f:
            if line.startswith("cpu "):
                v = [int(x) for x in line.split()[1:]]
                v += [0] * (8 - len(v))
                user, nice, system, idle, iowait, irq, softirq, steal = v[:8]
                total = user + nice + system + idle + iowait + irq + softirq + steal
                return total, steal, idle + iowait
    raise ValueError("no cpu line in %s" % path)


class StealRecorder(object):
    """Samples /proc/stat once per second and stores steal%% per second (steal/YYYYMMDD.tsv)."""

    def __init__(self, cfg, stat_path="/proc/stat"):
        self.cfg = cfg
        self.stat_path = stat_path
        self.prev = None
        self.prev_sec = None
        self.buf = []
        self.recent = []

    def tick(self, now=None):
        now = time.time() if now is None else now
        try:
            cur = read_proc_stat(self.stat_path)
        except (IOError, OSError, ValueError):
            return None
        sec = int(now)
        pct = None
        if self.prev is not None and sec > self.prev_sec:
            dt = cur[0] - self.prev[0]
            ds = cur[1] - self.prev[1]
            pct = 100.0 * ds / dt if dt > 0 else 0.0
            for s in range(self.prev_sec + 1, sec + 1):   # fill gaps if the loop was delayed
                self.buf.append((s, pct))
            self.recent = (self.recent + [pct])[-60:]
        if self.prev is None or sec > self.prev_sec:
            self.prev, self.prev_sec = cur, sec
        if len(self.buf) >= 10:
            self.flush()
        return pct

    def flush(self):
        if not self.buf:
            return
        by_day = defaultdict(list)
        for s, pct in self.buf:
            by_day[time.strftime("%Y%m%d", time.localtime(s))].append("%d\t%.2f\n" % (s, pct))
        for day, lines in by_day.items():
            with open(os.path.join(self.cfg.steal_dir, day + ".tsv"), "a") as f:
                f.writelines(lines)
        self.buf = []


def read_steal(cfg, start, end):
    vals = []
    day = int(start) - 86400
    seen = set()
    while day <= end + 86400:
        name = time.strftime("%Y%m%d", time.localtime(day))
        day += 86400
        if name in seen:
            continue
        seen.add(name)
        path = os.path.join(cfg.steal_dir, name + ".tsv")
        if not os.path.exists(path):
            continue
        with open(path) as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2:
                    s = int(parts[0])
                    if start <= s <= end:
                        vals.append(float(parts[1]))
    return vals


# --------------------------------------------------------------------------- disk helpers

def _rm(path):
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def du(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def free_pct(path):
    try:
        u = shutil.disk_usage(path)
        return 100.0 * u.free / u.total if u.total else 100.0
    except OSError:
        return 100.0


def raw_done_files(cfg):
    files = []
    for path in glob.glob(os.path.join(cfg.raw_dir, "*", "perf.data.*.done")):
        try:
            st = os.stat(path)
            files.append([st.st_mtime, st.st_size, path])
        except OSError:
            pass
    files.sort()
    return files


def run_gc(cfg, now=None, current_run=None, verbose=False):
    """Apply the retention limits. Returns a dict describing what was removed."""
    now = time.time() if now is None else now
    stats = {"segments": 0, "raw": 0, "failed": 0, "steal": 0, "runs": 0, "bytes": 0}
    with INDEX_LOCK:
        entries = load_index(cfg)
        changed = False

        def drop_segment(e):
            path = cfg.p(e["file"])
            stats["bytes"] += e.get("bytes", 0)
            _rm(path)
            stats["segments"] += 1

        # 1) age limit for segments
        cutoff = now - cfg.retention_hours * 3600
        keep = []
        for e in entries:
            if e["end"] < cutoff:
                drop_segment(e)
                changed = True
            else:
                keep.append(e)
        entries = keep

        # 2) raw perf.data kept for deep dives: time + size limits
        raws = raw_done_files(cfg)
        raw_cutoff = now - cfg.raw_keep_minutes * 60
        remaining = []
        for item in raws:
            if item[0] < raw_cutoff:
                _rm(item[2])
                stats["raw"] += 1
                stats["bytes"] += item[1]
            else:
                remaining.append(item)
        raws = remaining
        raw_cap = cfg.raw_max_mb * 1024 * 1024
        while raws and sum(r[1] for r in raws) > raw_cap:
            item = raws.pop(0)
            _rm(item[2])
            stats["raw"] += 1
            stats["bytes"] += item[1]

        # 3) failed slices: keep at most a day and 10 files
        failed = sorted(glob.glob(os.path.join(cfg.failed_dir, "*")), key=lambda p: os.path.getmtime(p))
        for i, path in enumerate(failed):
            if i < len(failed) - 10 or os.path.getmtime(path) < now - 86400:
                stats["bytes"] += os.path.getsize(path)
                _rm(path)
                stats["failed"] += 1

        # 4) steal files older than retention
        day_cutoff = time.strftime("%Y%m%d", time.localtime(cutoff - 86400))
        for path in glob.glob(os.path.join(cfg.steal_dir, "*.tsv")):
            if os.path.basename(path)[:8] < day_cutoff:
                _rm(path)
                stats["steal"] += 1

        # 5) total size cap: drop raw first, then the oldest segments
        cap = cfg.max_total_mb * 1024 * 1024
        total = du(cfg.data_dir)
        while total > cap and (raws or entries):
            if raws:
                item = raws.pop(0)
                _rm(item[2])
                stats["raw"] += 1
                total -= item[1]
                stats["bytes"] += item[1]
            else:
                e = entries.pop(0)
                drop_segment(e)
                total -= e.get("bytes", 0)
                changed = True

        if changed:
            rewrite_index(cfg, entries)

    # 6) housekeeping: empty day dirs and finished run dirs
    for d in glob.glob(os.path.join(cfg.seg_dir, "*")):
        if os.path.isdir(d) and not os.listdir(d):
            os.rmdir(d)
    for d in glob.glob(os.path.join(cfg.raw_dir, "*")):
        if not os.path.isdir(d) or os.path.basename(d) == current_run:
            continue
        if not glob.glob(os.path.join(d, "perf.data*")):
            shutil.rmtree(d, ignore_errors=True)
            stats["runs"] += 1
    if verbose:
        log("gc: %s", stats)
    return stats


# --------------------------------------------------------------------------- slice processing

def low_priority_prefix(cfg):
    if not cfg.low_priority or os.name != "posix":
        return []
    prefix = []
    if shutil.which("nice"):
        prefix += ["nice", "-n", "19"]
    if shutil.which("ionice"):
        prefix += ["ionice", "-c", "3"]
    return prefix


def pending_slices(cfg):
    out = []
    for path in glob.glob(os.path.join(cfg.raw_dir, "*", "perf.data.*")):
        if SLICE_RE.match(os.path.basename(path)):
            out.append(path)
    out.sort()
    return out


def load_run_meta(run_dir):
    try:
        with open(os.path.join(run_dir, "meta.json")) as f:
            return json.load(f)
    except (IOError, ValueError):
        return {"clock": "realtime", "offset": 0.0}


def process_slice(cfg, path):
    """Symbolize one raw slice into a per-second folded segment and index it."""
    run_dir = os.path.dirname(path)
    meta = load_run_meta(run_dir)
    offset = float(meta.get("offset", 0.0)) if meta.get("clock") == "monotonic" else 0.0
    slice_ts = SLICE_RE.match(os.path.basename(path)).group(1)
    cmd = low_priority_prefix(cfg) + [cfg.perf_bin, "script", "-F", "comm,pid,tid,cpu,time,ip,sym,dso", "-i", path]
    agg = SliceAggregator(offset)
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, stdin=subprocess.DEVNULL,
                                universal_newlines=True, encoding="utf-8", errors="replace")
        try:
            for rec in parse_perf_script(proc.stdout):
                agg.add(*rec)
        finally:
            proc.stdout.close()
            rc = proc.wait()
        err.seek(0)
        stderr = err.read().decode("utf-8", "replace")
    lost = sum(int(x) for x in re.findall(r"lost (\d+) chunks", stderr))
    if agg.min_sec is None:
        if rc != 0:
            raise RuntimeError("perf script rc=%d: %s" % (rc, stderr.strip()[-300:]))
        os.replace(path, path + ".done")   # empty slice (e.g. perf stopped right after a switch)
        return None
    day = time.strftime("%Y%m%d", time.localtime(agg.min_sec))
    hms = time.strftime("%H%M%S", time.localtime(agg.min_sec))
    out_dir = os.path.join(cfg.seg_dir, day)
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    out = os.path.join(out_dir, "%s_%s.folded.gz" % (hms, slice_ts))
    agg.write(out)
    entry = {"file": os.path.relpath(out, cfg.data_dir).replace(os.sep, "/"),
             "start": agg.min_sec, "end": agg.max_sec, "samples": agg.samples,
             "idle": agg.idle_samples, "lost": lost, "bytes": os.path.getsize(out),
             "raw": os.path.relpath(path, cfg.data_dir).replace(os.sep, "/"),
             "created": time.time()}
    with INDEX_LOCK:
        append_index(cfg, entry)
    os.replace(path, path + ".done")
    return entry


def process_pending(cfg, on_slice=None, settle=1.0):
    """settle: skip slices renamed less than this many seconds ago (0 once perf has exited)."""
    done = []
    for path in pending_slices(cfg):
        try:
            if settle and time.time() - os.path.getmtime(path) < settle:
                continue   # just renamed by perf, give it a moment
        except OSError:
            continue
        try:
            entry = process_slice(cfg, path)
            done.append(entry)
            if on_slice:
                on_slice(path, entry)
        except Exception as e:   # never let one bad slice block the pipeline
            log("failed to process %s: %s", path, e)
            dst = os.path.join(cfg.failed_dir, os.path.basename(os.path.dirname(path)) + "-" + os.path.basename(path))
            try:
                os.replace(path, dst)
            except OSError:
                _rm(path)
    return done


# --------------------------------------------------------------------------- perf probing

def perf_version(cfg):
    try:
        out = subprocess.check_output([cfg.perf_bin, "version"], stderr=subprocess.STDOUT, timeout=10)
        return out.decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        return None


def perf_probe(cfg, realtime):
    """Check that the configured event (optionally with -k CLOCK_REALTIME) can be recorded."""
    fd, tmp = tempfile.mkstemp(prefix="cpuprof-probe-", suffix=".data")
    os.close(fd)
    cmd = [cfg.perf_bin, "record", "-q", "-e", cfg.event, "-F", str(cfg.frequency), "-o", tmp]
    if realtime:
        cmd += ["-k", "CLOCK_REALTIME"]
    cmd += ["--", "sleep", "0.05"]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        _, err = p.communicate(timeout=30)
        return p.returncode == 0, err.decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    finally:
        _rm(tmp)


def _die_with_parent():
    """preexec_fn: perf gets SIGTERM (and flushes) if the daemon dies, so it is never orphaned."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)   # PR_SET_PDEATHSIG
    except Exception:
        pass


def perf_record_cmd(cfg, out_path, clock):
    cmd = [cfg.perf_bin, "record", "-e", cfg.event, "-F", str(cfg.frequency), "-a"]
    cmd += {"fp": ["-g"], "dwarf": ["--call-graph", "dwarf,16384"], "lbr": ["--call-graph", "lbr"]}[cfg.call_graph]
    if clock == "realtime":
        cmd += ["-k", "CLOCK_REALTIME"]
    cmd += ["--switch-output=%ds" % cfg.slice_seconds, "-o", out_path]
    return cmd


# --------------------------------------------------------------------------- daemon

class Daemon(object):
    def __init__(self, cfg):
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.perf = None
        self.run_id = None
        self.clock = None
        self.backoff = 1.0
        self.next_start = 0.0
        self.perf_started = 0.0
        self.last_slice_seen = time.time()
        self.paused = False
        self.restarts = 0
        self.last_error = None
        self.started = time.time()
        self.slices_ok = 0
        self.steal = StealRecorder(cfg)
        self.lock = threading.Lock()

    # -- lifecycle
    def run(self):
        cfg = self.cfg
        cfg.ensure_dirs()
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            log("warning: not running as root; perf may lack permission for system-wide profiling")
        ver = perf_version(cfg)
        if not ver:
            log("FATAL: perf binary %r not found or not runnable", cfg.perf_bin)
            self.last_error = "perf not found"
            self.write_state("failed")
            return 2
        ok, _ = perf_probe(cfg, realtime=True)
        if ok:
            self.clock = "realtime"
        else:
            ok, err = perf_probe(cfg, realtime=False)
            if not ok:
                log("FATAL: cannot record event %s: %s", cfg.event, err[-500:])
                self.last_error = "perf record probe failed: " + err[-200:]
                self.write_state("failed")
                return 3
            self.clock = "monotonic"
        log("starting: %s, event=%s freq=%dHz callgraph=%s slice=%ds clock=%s data=%s",
            ver, cfg.event, cfg.frequency, cfg.call_graph, cfg.slice_seconds, self.clock, cfg.data_dir)
        added = rebuild_index(cfg)
        if added:
            log("recovered %d segment(s) missing from the index", added)

        worker = threading.Thread(target=self._processor_loop, name="processor")
        worker.daemon = True
        worker.start()

        last_gc = 0.0
        while not self.stop_event.is_set():
            now = time.time()
            try:
                self.steal.tick(now)
                if now - last_gc >= cfg.gc_interval:
                    run_gc(cfg, now, current_run=self.run_id)
                    last_gc = now
                self.supervise(now)
            except Exception as e:   # the supervisor itself must never die
                log("supervisor error: %s", e)
                self.last_error = "supervisor: %s" % e
            self.write_state("paused_low_disk" if self.paused else ("running" if self.perf else "backoff"))
            self.stop_event.wait(1.0)

        log("stopping")
        self.stop_perf()
        self.steal.flush()
        worker.join(timeout=120)   # let an in-flight slice finish before the final drain
        process_pending(self.cfg, self._on_slice, settle=0)   # perf is gone: flush its final slice
        self.write_state("stopped")
        return 0

    def _on_signal(self, signum, _frame):
        self.stop_event.set()

    def _processor_loop(self):
        while not self.stop_event.is_set():
            try:
                process_pending(self.cfg, self._on_slice)
            except Exception as e:
                log("processor error: %s", e)
            self.stop_event.wait(2.0)

    def _on_slice(self, path, entry):
        if os.path.basename(os.path.dirname(path)) == self.run_id:
            self.last_slice_seen = time.time()
        if entry:
            self.slices_ok += 1

    # -- supervision
    def supervise(self, now):
        cfg = self.cfg
        free = free_pct(cfg.data_dir)
        if self.paused:
            if free >= cfg.resume_free_pct:
                log("disk free %.1f%% >= %.1f%%, resuming", free, cfg.resume_free_pct)
                self.paused = False
                self.next_start = now
            else:
                return
        if free < cfg.min_free_pct:
            run_gc(cfg, now, current_run=self.run_id)
            free = free_pct(cfg.data_dir)
            if free < cfg.min_free_pct:
                log("disk free %.1f%% < %.1f%%: pausing perf to protect the host", free, cfg.min_free_pct)
                self.last_error = "paused: low disk (%.1f%% free)" % free
                self.stop_perf()
                self.paused = True
                return
        if self.perf is None:
            if now >= self.next_start:
                self.start_perf(now)
            return
        rc = self.perf.poll()
        if rc is not None:
            self.perf = None
            self.schedule_restart(now, "perf exited with code %s" % rc)
            return
        # perf health = perf producing slices, independent of how fast they get processed
        self.last_slice_seen = max(self.last_slice_seen, self.newest_slice_mtime())
        stall_after = cfg.stall_factor * cfg.slice_seconds + cfg.stall_grace
        if now - self.last_slice_seen > stall_after:
            log("no new slice for %.0fs (limit %.0fs): perf looks stuck, restarting", now - self.last_slice_seen, stall_after)
            self.stop_perf()
            self.schedule_restart(now, "perf stalled")
            return
        if now - self.perf_started > 300:
            self.backoff = 1.0

    def newest_slice_mtime(self):
        newest = 0.0
        run_dir = os.path.join(self.cfg.raw_dir, self.run_id or "")
        try:
            names = os.listdir(run_dir)
        except OSError:
            return newest
        for name in names:
            if name.startswith("perf.data."):
                try:
                    newest = max(newest, os.path.getmtime(os.path.join(run_dir, name)))
                except OSError:
                    pass
        return newest

    def schedule_restart(self, now, reason):
        self.restarts += 1
        self.last_error = reason
        self.next_start = now + self.backoff
        log("%s; restart #%d in %.0fs", reason, self.restarts, self.backoff)
        self.backoff = min(self.backoff * 2, 60.0)

    def start_perf(self, now):
        cfg = self.cfg
        self.run_id = time.strftime("%Y%m%d%H%M%S", time.localtime(now))
        run_dir = os.path.join(cfg.raw_dir, self.run_id)
        if not os.path.isdir(run_dir):
            os.makedirs(run_dir)
        cmd = perf_record_cmd(cfg, os.path.join(run_dir, "perf.data"), self.clock)
        meta = {"run_id": self.run_id, "clock": self.clock, "started": now, "cmd": cmd,
                "offset": (time.time() - time.monotonic()) if self.clock == "monotonic" else 0.0}
        with open(os.path.join(run_dir, "meta.json"), "w") as f:
            json.dump(meta, f)
        logf = open(os.path.join(run_dir, "perf.log"), "ab")
        try:
            self.perf = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=run_dir,
                                         preexec_fn=_die_with_parent if sys.platform.startswith("linux") else None)
        except OSError as e:
            self.perf = None
            self.schedule_restart(now, "cannot start perf: %s" % e)
            return
        finally:
            logf.close()
        self.perf_started = now
        self.last_slice_seen = now
        log("perf started pid=%d run=%s: %s", self.perf.pid, self.run_id, " ".join(cmd))

    def stop_perf(self):
        p = self.perf
        if p is None:
            return
        self.perf = None
        if p.poll() is not None:
            return
        try:
            p.send_signal(signal.SIGINT)   # perf writes the final slice on SIGINT
            p.wait(timeout=15)
        except subprocess.TimeoutExpired:
            log("perf did not exit after SIGINT, killing")
            p.kill()
            p.wait()
        except OSError:
            pass

    def write_state(self, status):
        steal = self.steal.recent
        state = {
            "version": VERSION, "pid": os.getpid(), "status": status, "clock": self.clock,
            "perf_pid": self.perf.pid if self.perf else None, "run_id": self.run_id,
            "restarts": self.restarts, "last_error": self.last_error,
            "last_slice": self.last_slice_seen, "slices_ok": self.slices_ok,
            "started": self.started, "heartbeat": time.time(),
            "steal_pct_1m": round(sum(steal) / len(steal), 2) if steal else None,
            "config": {k: self.cfg.raw[k] for k in sorted(DEFAULTS)},
        }
        tmp = self.cfg.state_path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(state, f, indent=1, sort_keys=True)
            os.replace(tmp, self.cfg.state_path)
        except OSError as e:
            log("cannot write state: %s", e)


# --------------------------------------------------------------------------- time parsing

UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(s):
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", str(s))
    if not m:
        raise ValueError("bad duration %r (use e.g. 90s, 2m, 1h)" % s)
    return float(m.group(1)) * UNITS[m.group(2) or "s"]


def parse_time(s, now=None):
    """Accepts 'YYYY-MM-DD HH:MM[:SS]', 'HH:MM[:SS]' (today, or yesterday if in the future),
    '-10m' (relative), 'now' and epoch seconds. Local time zone (set TZ to change)."""
    now = time.time() if now is None else now
    s = str(s).strip()
    if s == "now":
        return now
    m = re.match(r"^-(\d+(?:\.\d+)?)([smhd])$", s)
    if m:
        return now - float(m.group(1)) * UNITS[m.group(2)]
    if re.match(r"^\d{9,}(\.\d+)?$", s):
        return float(s)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
                "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return time.mktime(time.strptime(s, fmt))
        except ValueError:
            pass
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t = time.strptime(s, fmt)
        except ValueError:
            continue
        lt = time.localtime(now)
        ts = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, t.tm_hour, t.tm_min, t.tm_sec, 0, 0, -1))
        if ts > now + 60:
            ts -= 86400
        return ts
    raise ValueError("bad time %r" % s)


def resolve_window(at=None, frm=None, to=None, window="2m", now=None):
    now = time.time() if now is None else now
    w = parse_duration(window)
    if frm and to:
        a, b = parse_time(frm, now), parse_time(to, now)
    elif frm:
        a = parse_time(frm, now)
        b = a + w
    elif at:
        c = parse_time(at, now)
        a, b = c - w / 2.0, c + w / 2.0
    else:
        a, b = now - w, now
    if b < a:
        a, b = b, a
    return int(a), int(b)


def fmt_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


# --------------------------------------------------------------------------- query

class QueryResult(object):
    def __init__(self, start, end):
        self.start, self.end = start, end
        self.stacks = Counter()
        self.busy = 0
        self.idle = 0
        self.seconds = set()
        self.segments = 0
        self.lost = 0


def query(cfg, start, end, pids=None, comm=None, per_pid=False):
    res = QueryResult(start, end)
    comm_re = re.compile(comm) if comm else None
    for e in load_index(cfg):
        if e["end"] < start or e["start"] > end:
            continue
        path = cfg.p(e["file"])
        if not os.path.exists(path):
            continue
        res.segments += 1
        res.lost += e.get("lost", 0)
        for rec in read_segment(path):
            sec = rec[1]
            if sec < start or sec > end:
                continue
            res.seconds.add(sec)
            if rec[0] == "I":
                res.idle += rec[3]
                continue
            _, _, pid, name, stack, n = rec
            res.busy += n   # utilization counts every busy sample, before filters
            if pids and pid not in pids:
                continue
            if comm_re and not comm_re.search(name):
                continue
            root = "%s-%d" % (name, pid) if per_pid else name
            res.stacks[root + ";" + stack] += n
    return res


def summarize(cfg, res, out=sys.stderr):
    span = res.end - res.start + 1
    cover = 100.0 * len(res.seconds) / span if span > 0 else 0
    total = res.busy + res.idle
    util = 100.0 * res.busy / total if total else 0.0
    steal = read_steal(cfg, res.start, res.end)
    lines = ["window : %s ~ %s (%ds), %d segment(s), coverage %.0f%%" % (fmt_ts(res.start), fmt_ts(res.end), span, res.segments, cover),
             "samples: %d busy, %d idle, %d selected for the graph" % (res.busy, res.idle, sum(res.stacks.values())),
             "cpu    : %.1f%% utilization of non-stolen CPU time (busy / (busy + idle))" % util]
    warnings = []
    if steal:
        avg, mx = sum(steal) / len(steal), max(steal)
        lines.append("steal  : avg %.1f%%, max %.1f%%" % (avg, mx))
        if avg > cfg.steal_warn_pct:
            warnings.append("steal %.1f%% > %.0f%% in this window: the slowdown may come from the hypervisor/host "
                            "(CPU stolen from this VM), which a flame graph cannot show" % (avg, cfg.steal_warn_pct))
    if res.lost:
        warnings.append("perf reported %d lost chunk(s) in these slices; numbers may be slightly low" % res.lost)
    if total == 0:
        warnings.append("no samples in this window (daemon not running, or data already expired)")
    elif cover < 90:
        warnings.append("only %.0f%% of the window has data (gap: daemon restart, paused for low disk, or expired)" % cover)
    for line in lines:
        out.write(line + "\n")
    for w in warnings:
        out.write("WARNING: " + w + "\n")
    return warnings


def top_functions(stacks, n=20):
    self_c, incl_c = Counter(), Counter()
    total = 0
    for stack, count in stacks.items():
        frames = stack.split(";")[1:] or stack.split(";")
        total += count
        self_c[frames[-1]] += count
        for f in set(frames):
            incl_c[f] += count
    rows = []
    for name, c in self_c.most_common(n):
        rows.append((name, c, incl_c[name]))
    return total, rows


def format_top(stacks, n=20):
    total, rows = top_functions(stacks, n)
    out = ["%5s %8s %7s %7s  %s" % ("rank", "samples", "self%", "total%", "function")]
    for i, (name, c, inc) in enumerate(rows, 1):
        out.append("%5d %8d %6.2f%% %6.2f%%  %s" % (i, c, 100.0 * c / total, 100.0 * inc / total, name))
    return "\n".join(out) + "\n"


def format_folded(stacks):
    return "".join("%s %d\n" % (s, c) for s, c in sorted(stacks.items()))


# --------------------------------------------------------------------------- flame graph SVG

def build_tree(stacks):
    root = {"n": "all", "v": 0, "c": {}}
    for stack, count in stacks.items():
        node = root
        node["v"] += count
        for f in stack.split(";"):
            ch = node["c"].get(f)
            if ch is None:
                ch = node["c"][f] = {"n": f, "v": 0, "c": {}}
            ch["v"] += count
            node = ch
    return root


def _hash01(s, salt=""):
    return int(hashlib.md5((salt + s).encode("utf-8")).hexdigest()[:8], 16) / float(0xFFFFFFFF)


def frame_color(name):
    a, b = _hash01(name), _hash01(name, "b")
    if name.endswith("_[k]"):
        return "rgb(%d,%d,%d)" % (230 + 25 * a, 120 + 60 * b, 30)          # kernel: orange
    if name.startswith("[") and name.endswith("]"):
        return "rgb(%d,%d,%d)" % (160 + 40 * a, 160 + 40 * a, 160 + 40 * b)  # unknown / dso only: grey
    return "rgb(%d,%d,%d)" % (205 + 50 * a, 230 * b, 55 * _hash01(name, "c"))  # user: warm


def diff_color(delta, maxabs):
    if maxabs <= 0 or abs(delta) < 1e-12:
        return "rgb(250,250,250)"
    r = min(1.0, abs(delta) / maxabs)
    v = int(250 - 200 * r)
    return "rgb(250,%d,%d)" % (v, v) if delta > 0 else "rgb(%d,%d,250)" % (v, v)


SVG_JS = r"""
var frames=[],zx=0,zw=TOTAL,zd=0,details,matchedTxt;
function init(evt){details=document.getElementById('details');matchedTxt=document.getElementById('matched');
var gs=document.getElementsByClassName('f');for(var i=0;i<gs.length;i++){var g=gs[i];var f={g:g,x:+g.getAttribute('data-x'),w:+g.getAttribute('data-w'),d:+g.getAttribute('data-d'),n:g.getAttribute('data-n'),r:g.getElementsByTagName('rect')[0],t:g.getElementsByTagName('text')[0],info:g.getElementsByTagName('title')[0].textContent};f.fill=f.r.getAttribute('fill');frames.push(f);
g.onclick=(function(f){return function(){zoom(f);}})(f);g.onmouseover=(function(f){return function(){details.textContent=f.info;}})(f);g.onmouseout=function(){details.textContent=' ';};}
document.getElementById('unzoom').onclick=function(){zx=0;zw=TOTAL;zd=0;redraw();};
document.getElementById('search').onclick=search;
window.addEventListener('keydown',function(e){if((e.ctrlKey||e.metaKey)&&e.keyCode===70){e.preventDefault();search();}});}
function fit(n,w){var c=Math.floor((w-6)/6.6);if(c<3)return '';return n.length<=c?n:n.substring(0,c-2)+'..';}
function zoom(f){zx=f.x;zw=f.w;zd=f.d;redraw();}
function redraw(){var s=FW/zw;for(var i=0;i<frames.length;i++){var f=frames[i],x,w,vis=true,op=1;
if(f.d<zd){if(f.x<=zx+1e-9&&f.x+f.w>=zx+zw-1e-9){x=PAD;w=FW;op=0.55;}else vis=false;}
else{if(f.x>=zx-1e-9&&f.x+f.w<=zx+zw+1e-9){x=PAD+(f.x-zx)*s;w=f.w*s;if(w<0.3)vis=false;}else vis=false;}
if(!vis){f.g.style.display='none';continue;}f.g.style.display='';f.g.style.opacity=op;f.r.setAttribute('x',x);f.r.setAttribute('width',w);f.t.setAttribute('x',x+3);f.t.textContent=fit(f.n,w);}
document.getElementById('unzoom').style.opacity=(zd>0||zw<TOTAL)?1:0.25;}
function search(){var t=prompt('Search frames (regular expression, empty to clear):','');if(t===null)return;var re=null;if(t!==''){try{re=new RegExp(t);}catch(e){alert('bad regex');return;}}
var iv=[];for(var i=0;i<frames.length;i++){var f=frames[i];if(re&&re.test(f.n)){f.r.setAttribute('fill','rgb(230,0,230)');iv.push([f.x,f.x+f.w]);}else f.r.setAttribute('fill',f.fill);}
if(!re){matchedTxt.textContent=' ';return;}iv.sort(function(a,b){return a[0]-b[0];});var sum=0,cs=-1,ce=-1;for(var j=0;j<iv.length;j++){if(iv[j][0]>ce){if(ce>cs)sum+=ce-cs;cs=iv[j][0];ce=iv[j][1];}else if(iv[j][1]>ce)ce=iv[j][1];}if(ce>cs)sum+=ce-cs;
matchedTxt.textContent='Matched: '+(100*sum/TOTAL).toFixed(2)+'%';}
"""


def render_flamegraph(stacks, title="CPU Flame Graph", subtitle="", baseline=None, width=1200):
    """Render a self-contained interactive SVG. With baseline (another stacks Counter) it
    becomes a differential flame graph: widths come from `stacks`, red = hotter than
    baseline, blue = colder (both sides normalized to their own totals)."""
    root = build_tree(stacks)
    total = root["v"]
    broot = build_tree(baseline) if baseline is not None else None
    btotal = broot["v"] if broot else 0
    pad, fh, top_pad, bottom_pad = 10, 16, 60, 34
    fw = width - 2 * pad
    min_w = 0.3 * total / fw if total else 0

    rects = []   # (x, w, depth, name, delta or None, count)
    maxdepth = [0]

    def walk(node, bnode, x, depth):
        delta = None
        if broot is not None:
            tf = node["v"] / float(total) if total else 0
            bf = (bnode["v"] / float(btotal)) if (bnode and btotal) else 0
            delta = tf - bf
        rects.append((x, node["v"], depth, node["n"], delta, node["v"]))
        maxdepth[0] = max(maxdepth[0], depth)
        cx = x
        for name in sorted(node["c"]):
            ch = node["c"][name]
            if ch["v"] >= min_w:
                walk(ch, bnode["c"].get(name) if bnode else None, cx, depth + 1)
            cx += ch["v"]

    if total:
        walk(root, broot, 0, 0)
    height = top_pad + (maxdepth[0] + 1) * fh + bottom_pad
    maxabs = max([abs(r[4]) for r in rects if r[4] is not None] or [0])

    out = []
    w = out.append
    w('<?xml version="1.0" standalone="no"?>\n')
    w('<svg version="1.1" width="%d" height="%d" onload="init(evt)" viewBox="0 0 %d %d" '
      'xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">\n' % (width, height, width, height))
    w('<style>.f:hover rect{stroke:#000;stroke-width:0.5;cursor:pointer} text{font-family:Verdana,sans-serif;font-size:12px;fill:#000}'
      ' .f text{pointer-events:none} #unzoom,#search{cursor:pointer}</style>\n')
    w('<script type="text/ecmascript"><![CDATA[var TOTAL=%d,PAD=%d,FW=%d;%s]]></script>\n' % (max(total, 1), pad, fw, SVG_JS))
    w('<rect x="0" y="0" width="%d" height="%d" fill="%s"/>\n' % (width, height, "#f8f8f8" if broot is None else "#ffffff"))
    w('<text x="%d" y="22" text-anchor="middle" style="font-size:17px">%s</text>\n' % (width // 2, xml_escape(title)))
    if subtitle:
        w('<text x="%d" y="40" text-anchor="middle" style="fill:#555">%s</text>\n' % (width // 2, xml_escape(subtitle)))
    w('<text id="unzoom" x="%d" y="22" style="opacity:0.25">Reset Zoom</text>\n' % pad)
    w('<text id="search" x="%d" y="22" text-anchor="end">Search (Ctrl+F)</text>\n' % (width - pad))
    w('<text id="matched" x="%d" y="%d" text-anchor="end"> </text>\n' % (width - pad, height - 12))
    w('<text id="details" x="%d" y="%d"> </text>\n' % (pad, height - 12))
    if not total:
        w('<text x="%d" y="%d" text-anchor="middle">no samples in the selected window</text>\n' % (width // 2, top_pad + 20))
    scale = fw / float(total) if total else 0
    for x, v, depth, name, delta, count in rects:
        px, pw = pad + x * scale, v * scale
        py = height - bottom_pad - (depth + 1) * fh
        pct = 100.0 * count / total
        info = "%s (%d samples, %.2f%%)" % (name, count, pct)
        if delta is not None:
            info += ", %+.2f%% vs baseline" % (100 * delta)
            fill = diff_color(delta, maxabs)
        else:
            fill = frame_color(name) if depth else "rgb(200,200,200)"
        label = ""
        c = int((pw - 6) / 6.6)
        if c >= 3:
            label = name if len(name) <= c else name[:c - 2] + ".."
        w('<g class="f" data-x="%s" data-w="%d" data-d="%d" data-n="%s"><title>%s</title>'
          '<rect x="%.2f" y="%d" width="%.2f" height="%d" rx="2" fill="%s"/>'
          '<text x="%.2f" y="%d">%s</text></g>\n'
          % (x, v, depth, xml_escape(name, {'"': "&quot;"}), xml_escape(info), px, py, pw, fh - 1, fill,
             px + 3, py + fh - 4, xml_escape(label)))
    w("</svg>\n")
    return "".join(out)


# --------------------------------------------------------------------------- CLI

def load_cfg(args):
    overrides = {}
    if getattr(args, "data_dir", None):
        overrides["data_dir"] = args.data_dir
    return Config.load(args.config, overrides)


def write_output(path, text):
    if not path or path == "-":
        sys.stdout.write(text)
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    sys.stderr.write("wrote %s\n" % path)


def parse_pids(s):
    if not s:
        return None
    return set(int(x) for x in s.split(",") if x.strip())


def cmd_daemon(args):
    return Daemon(load_cfg(args)).run()


def cmd_query(args):
    cfg = load_cfg(args)
    start, end = resolve_window(args.at, args.frm, args.to, args.window)
    res = query(cfg, start, end, parse_pids(args.pid), args.comm, args.per_pid)
    summarize(cfg, res)
    fmt = args.format or ("svg" if args.output and args.output.endswith(".svg") else ("top" if not args.output else "folded"))
    if fmt == "top":
        write_output(args.output, format_top(res.stacks, args.top))
    elif fmt == "folded":
        write_output(args.output, format_folded(res.stacks))
    else:
        title = args.title or "CPU flame graph %s ~ %s" % (fmt_ts(start), time.strftime("%H:%M:%S", time.localtime(end)))
        sub = "%d samples%s%s" % (sum(res.stacks.values()),
                                   (", pid " + args.pid) if args.pid else "", (", comm =~ " + args.comm) if args.comm else "")
        write_output(args.output or "flame.svg", render_flamegraph(res.stacks, title, sub))
    return 0 if (res.busy + res.idle) else 1


def cmd_diff(args):
    cfg = load_cfg(args)
    start, end = resolve_window(args.at, args.frm, args.to, args.window)
    if not (args.baseline_at or args.baseline_from):
        raise SystemExit("diff needs --baseline-at or --baseline-from")
    bstart, bend = resolve_window(args.baseline_at, args.baseline_from, args.baseline_to,
                                  args.baseline_window or args.window)
    pids = parse_pids(args.pid)
    res = query(cfg, start, end, pids, args.comm, args.per_pid)
    base = query(cfg, bstart, bend, pids, args.comm, args.per_pid)
    sys.stderr.write("== target\n")
    summarize(cfg, res)
    sys.stderr.write("== baseline\n")
    summarize(cfg, base)
    if args.format == "top":
        t_tot, _ = top_functions(res.stacks, 1)
        b_tot, _ = top_functions(base.stacks, 1)
        ts, bs = Counter(), Counter()
        for s, c in res.stacks.items():
            ts[s.split(";")[-1]] += c
        for s, c in base.stacks.items():
            bs[s.split(";")[-1]] += c
        rows = []
        for name in set(ts) | set(bs):
            a = 100.0 * ts[name] / t_tot if t_tot else 0
            b = 100.0 * bs[name] / b_tot if b_tot else 0
            rows.append((a - b, a, b, name))
        rows.sort(reverse=True)
        text = "%8s %8s %8s  %s\n" % ("delta", "target", "base", "function (self time)")
        text += "".join("%+7.2f%% %7.2f%% %7.2f%%  %s\n" % r for r in rows[:args.top])
        write_output(args.output, text)
    else:
        title = args.title or "Differential flame graph: %s vs baseline %s" % (fmt_ts(start), fmt_ts(bstart))
        sub = "width = target samples (%d); red = hotter than baseline, blue = colder (normalized)" % sum(res.stacks.values())
        write_output(args.output or "diff.svg", render_flamegraph(res.stacks, title, sub, baseline=base.stacks))
    return 0


def cmd_status(args):
    cfg = load_cfg(args)
    try:
        with open(cfg.state_path) as f:
            st = json.load(f)
    except (IOError, ValueError):
        st = None
    entries = load_index(cfg)
    healthy = True
    if not st:
        print("daemon : no state file in %s (never started?)" % cfg.data_dir)
        healthy = False
    else:
        age = time.time() - st.get("heartbeat", 0)
        alive = age < 15 and st.get("status") not in ("stopped", "failed")
        healthy = alive and st.get("status") == "running"
        print("daemon : %s (pid %s, heartbeat %.0fs ago)%s" % (st.get("status"), st.get("pid"), age,
                                                               "" if alive else "  <-- NOT RUNNING"))
        print("perf   : pid %s, clock=%s, restarts=%s" % (st.get("perf_pid"), st.get("clock"), st.get("restarts")))
        if st.get("last_slice"):
            lag = time.time() - st["last_slice"]
            print("slices : %s processed since start, last one %.0fs ago" % (st.get("slices_ok"), lag))
            limit = cfg.stall_factor * cfg.slice_seconds + cfg.stall_grace
            if alive and lag > limit:
                healthy = False
        if st.get("last_error"):
            print("error  : %s" % st["last_error"])
        if st.get("steal_pct_1m") is not None:
            print("steal  : %.1f%% (last minute)%s" % (st["steal_pct_1m"], "  <-- HIGH" if st["steal_pct_1m"] > cfg.steal_warn_pct else ""))
    if entries:
        print("data   : %s ~ %s, %d segments, %d busy samples" % (fmt_ts(entries[0]["start"]), fmt_ts(entries[-1]["end"]),
                                                                  len(entries), sum(e["samples"] for e in entries)))
    else:
        print("data   : none yet")
    if os.path.isdir(cfg.data_dir):
        print("disk   : %.1f MB used of %.0f MB cap, %.1f%% free on the filesystem" % (
            du(cfg.data_dir) / 1048576.0, cfg.max_total_mb, free_pct(cfg.data_dir)))
    print("health : %s" % ("OK" if healthy else "DEGRADED"))
    return 0 if healthy else 1


def cmd_list(args):
    cfg = load_cfg(args)
    entries = load_index(cfg)
    if args.json:
        print(json.dumps(entries, indent=1))
        return 0
    print("%-19s  %-8s  %8s  %8s  %5s  %8s" % ("start", "end", "busy", "idle", "lost", "size"))
    prev = None
    for e in entries:
        if prev is not None and e["start"] - prev > cfg.slice_seconds * 1.5:
            print("   ... gap of %ds ..." % (e["start"] - prev))
        print("%-19s  %-8s  %8d  %8d  %5d  %7.1fK" % (fmt_ts(e["start"]), time.strftime("%H:%M:%S", time.localtime(e["end"])),
                                                     e["samples"], e.get("idle", 0), e.get("lost", 0), e.get("bytes", 0) / 1024.0))
        prev = e["end"]
    return 0


def cmd_gc(args):
    cfg = load_cfg(args)
    cfg.ensure_dirs()
    stats = run_gc(cfg)
    print("gc removed: %s" % json.dumps(stats, sort_keys=True))
    return 0


def cmd_check(args):
    cfg = load_cfg(args)
    ok = True

    def line(good, what, detail=""):
        print("[%s] %s%s" % ("OK  " if good else "FAIL", what, (": " + detail) if detail else ""))

    line(sys.version_info >= (3, 6), "python %d.%d" % sys.version_info[:2])
    ver = perf_version(cfg)
    line(bool(ver), "perf binary (%s)" % cfg.perf_bin, ver or "not found: install linux-perf / linux-tools-$(uname -r)")
    ok &= bool(ver)
    if hasattr(os, "geteuid"):
        root = os.geteuid() == 0
        try:
            with open("/proc/sys/kernel/perf_event_paranoid") as f:
                par = f.read().strip()
        except IOError:
            par = "?"
        line(root or par in ("-1", "0"), "privileges", "root" if root else "non-root, perf_event_paranoid=%s" % par)
    if ver:
        good, err = perf_probe(cfg, realtime=False)
        line(good, "record event %s" % cfg.event, "" if good else err[-300:])
        ok &= good
        rt, _ = perf_probe(cfg, realtime=True)
        line(True, "clock", "CLOCK_REALTIME timestamps" if rt else "monotonic + offset fallback (-k CLOCK_REALTIME unsupported)")
    d = cfg.data_dir if os.path.isdir(cfg.data_dir) else os.path.dirname(cfg.data_dir.rstrip("/")) or "/"
    fp = free_pct(d)
    line(fp >= cfg.min_free_pct, "disk free at %s" % d, "%.1f%%" % fp)
    return 0 if ok else 1


def build_parser():
    p = argparse.ArgumentParser(prog="cpuprof", description="7x24 continuous CPU profiling black box built on perf")
    p.add_argument("--version", action="version", version="cpuprof " + VERSION)
    p.add_argument("-c", "--config", help="config file (default %s or $CPUPROF_CONFIG)" % DEFAULT_CONFIG)
    p.add_argument("-d", "--data-dir", help="override data_dir")
    sub = p.add_subparsers(dest="cmd")
    sub.required = True

    sub.add_parser("daemon", help="run the recorder in the foreground (systemd runs this)").set_defaults(func=cmd_daemon)
    sub.add_parser("status", help="health of the daemon and the data (exit 1 if degraded)").set_defaults(func=cmd_status)
    sp = sub.add_parser("list", help="list stored segments and gaps")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_list)
    sub.add_parser("gc", help="apply retention limits now").set_defaults(func=cmd_gc)
    sub.add_parser("check", help="preflight checks: perf, privileges, clock, disk").set_defaults(func=cmd_check)

    def window_args(sp):
        sp.add_argument("--at", help="center time: '2026-12-04 03:12', '03:12', '-15m', epoch")
        sp.add_argument("--from", dest="frm", help="window start")
        sp.add_argument("--to", help="window end")
        sp.add_argument("-w", "--window", default="2m", help="window length (default 2m)")
        sp.add_argument("--pid", help="only these pids (comma separated)")
        sp.add_argument("--comm", help="only processes whose name matches this regex")
        sp.add_argument("--per-pid", action="store_true", help="split the root frame per pid (comm-pid)")
        sp.add_argument("-o", "--output", help="output file (default: stdout for top/folded)")
        sp.add_argument("--top", type=int, default=20, help="rows for --format top")
        sp.add_argument("--title")

    sp = sub.add_parser("query", help="flame graph / top / folded stacks for a time window")
    window_args(sp)
    sp.add_argument("-f", "--format", choices=("svg", "folded", "top"))
    sp.set_defaults(func=cmd_query)

    sp = sub.add_parser("diff", help="differential flame graph: incident window vs baseline window")
    window_args(sp)
    sp.add_argument("--baseline-at")
    sp.add_argument("--baseline-from")
    sp.add_argument("--baseline-to")
    sp.add_argument("--baseline-window")
    sp.add_argument("-f", "--format", choices=("svg", "top"), default="svg")
    sp.set_defaults(func=cmd_diff)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args) or 0
    except ValueError as e:
        sys.stderr.write("error: %s\n" % e)
        return 2


if __name__ == "__main__":
    sys.exit(main())

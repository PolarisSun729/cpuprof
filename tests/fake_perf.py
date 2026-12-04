#!/usr/bin/env python3
"""A stand-in for perf used by the component tests (no root / no perf needed).

  version                      -> prints a version
  record ... -- cmd            -> probe: succeeds (fails with -k if FAKE_PERF_NO_REALTIME=1)
  record ... --switch-output=Ns -o F
                               -> writes F.<timestamp> every N seconds until SIGINT;
                                  FAKE_PERF_HANG=1 never writes a slice (simulates a stuck perf)
  script ... -i F              -> prints the real perf script fixture, shifted to F's time
"""
import os
import re
import signal
import sys
import time

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "perf_script_real.txt")
HDR = re.compile(r"^(\S.*?\[\d+\]\s+)(\d+\.\d+)(:.*)$")


def record(a):
    out = a[a.index("-o") + 1]
    if "-k" in a and os.environ.get("FAKE_PERF_NO_REALTIME"):
        sys.stderr.write("clockid not supported\n")
        return 1
    if "--" in a:                                    # probe run
        with open(out, "w") as f:
            f.write("%f\n" % time.time())
        return 0
    period = float([x for x in a if x.startswith("--switch-output=")][0].split("=")[1].rstrip("s"))
    stop = [False]
    signal.signal(signal.SIGINT, lambda *_: stop.__setitem__(0, True))
    if os.environ.get("FAKE_PERF_HANG"):
        while not stop[0]:
            time.sleep(0.1)
        return 0

    def dump(t0):
        with open(out, "w") as f:
            f.write("%f\n" % t0)
        ts = time.strftime("%Y%m%d%H%M%S") + "%02d" % int((time.time() % 1) * 100)
        os.rename(out, out + "." + ts)

    while not stop[0]:
        t0 = time.time()
        while time.time() - t0 < period and not stop[0]:
            time.sleep(0.05)
        dump(t0)
    return 0


def script(a):
    path = a[a.index("-i") + 1]
    with open(path) as f:
        t = float(f.read().split()[0])
    base = None
    with open(FIX) as f:
        for line in f:
            m = HDR.match(line)
            if m:
                orig = float(m.group(2))
                base = orig if base is None else base
                line = "%s%.6f%s\n" % (m.group(1), t + (orig - base), m.group(3))
            sys.stdout.write(line)
    return 0


def main():
    a = sys.argv[1:]
    if not a:
        return 1
    if a[0] == "version":
        print("perf version 0.0.fake")
        return 0
    if a[0] == "record":
        return record(a)
    if a[0] == "script":
        return script(a)
    return 1


if __name__ == "__main__":
    sys.exit(main())

---
name: cpu-profiling
description: Find the root cause of a past CPU problem on a Linux host by rewinding to that moment, using cpuprof (an always-on perf "black box"). Use when the user reports CPU spikes, high load, latency jitter or slowness at a specific past time ("the API was slow at 3am", "load spiked yesterday 14:20", "what was burning CPU then"), wants flame graphs or a before/after comparison, or wants continuous profiling installed on a Linux server, VM or container host.
---

# CPU profiling with the cpuprof black box

cpuprof keeps `perf` sampling every CPU at 99 Hz around the clock. Each 60 s slice is
symbolized right away and kept as per-second folded stacks (72 h / 2 GB by default). So
you can ask about **any past second**, after the fact, without having reproduced anything.

Bundled here: `scripts/cpuprof.py` (single file, Python >= 3.6 stdlib), `scripts/install.sh`,
`scripts/uninstall.sh`, a systemd unit and a config example. More depth:
`references/reading-flamegraphs.md` (how to read results) and
`references/troubleshooting.md` (setup problems and edge cases).

## Workflow

### 1. Is the black box on that host?

```bash
cpuprof status            # exit 0 = healthy; shows the data range on disk
```

- `command not found` or no data: it was not recording, so **nothing about the past can be
  recovered**. Say so plainly. Offer to install it (step 2) so the next incident is captured.
  For a problem happening right now, install it and query `--at -2m` a few minutes later.
- `DEGRADED`: read the `error` line. Common causes are covered in `references/troubleshooting.md`.
- Check that the incident time falls inside the `data :` range. If it doesn't, the data has expired.

### 2. Install (only if missing; needs root)

Copy the whole `scripts/` directory to the host, then run the installer:

```bash
scp -r scripts/ host:/tmp/cpuprof && ssh host 'sudo /tmp/cpuprof/install.sh'
```

The installer installs perf if missing, runs `cpuprof check`, installs
`/usr/local/bin/cpuprof`, `/etc/cpuprof.conf` and `cpuprof.service`, then starts the service.
`check` must show `[OK  ] record event cpu-clock`. Defaults suit VMs (software `cpu-clock`
event); keep them unless the user has a reason to change them.

### 3. Pin down the time, in the host's time zone

The user's "3:12" might be in their own time zone. Run `date` / `timedatectl` on the host,
convert the time, and state the conversion in your answer. Accepted forms:
`"2026-12-04 03:12:30"`, `03:12` (today, or yesterday if that is still ahead),
`-15m`, epoch seconds. Use `--at T --window 2m` around a moment, or `--from A --to B`.

### 4. Look in the terminal first, then make the flame graph

```bash
cpuprof query --at "2026-12-04 03:12" --window 2m --format top --top 25
```

The summary on stderr comes before anything else. **Read its lines before the table**:

| line | what to do |
|---|---|
| `coverage < 100%` / `WARNING: only N% of the window has data` | parts of the window were not recorded; say how much |
| `cpu : N% utilization` | if low (e.g. < 30%), CPU was not the bottleneck: say so, and point to I/O, locks or the network |
| `WARNING: steal ...` | the VM was starved by its hypervisor; the code may be innocent |
| `lost chunk(s)` | perf dropped some samples; numbers are slightly low |

Then narrow down and render:

```bash
cpuprof query --at "03:12" --window 2m --comm 'java|nginx' --format top      # by process name (regex)
cpuprof query --at "03:12" --window 2m --pid 4242 --per-pid -o /tmp/flame.svg
cpuprof query --at "03:12" --window 2m --format folded > /tmp/x.folded       # for speedscope / flamegraph.pl
```

The SVG is self-contained: click to zoom, Ctrl+F to search, hover for counts. On a remote
host, copy it back (scp / termark download) before opening it, or describe it from the
`--format top` output.

### 5. Compare with normal: the differential view

"Hot" means nothing without a baseline. Pick a quiet window of the same length: 10 to 30
minutes before the incident, or the same time on the previous day.

```bash
cpuprof diff --at 03:12 --baseline-at 02:45 --window 2m --format top     # self-time delta per function
cpuprof diff --at 03:12 --baseline-at 02:45 --window 2m -o /tmp/diff.svg  # red = grew, blue = shrank
```

The function at the top of the `delta` column is your lead. Widths are normalized, so a
diff shows **shares** that changed, not absolute load (compare the two `cpu :` lines for that).

### 6. Report

Give the user:

1. The window you looked at, in host time, and the coverage
2. CPU utilization and steal, and whether the CPU was actually the bottleneck
3. The hot path as a stack: `process; ... ; caller; hot_function`, with self% / total%
4. What changed against the baseline (top deltas)
5. The likely root cause and the next step to confirm it (code to read, config to check, a fix)
6. Caveats: missing symbols, gaps, steal, lost samples

Keep claims tied to numbers from the output. Interpretation patterns (spinning, GC,
syscalls, lock contention, `[unknown]` frames) are in `references/reading-flamegraphs.md`.

## Other commands

| command | use |
|---|---|
| `cpuprof list` | segments on disk and any gaps (daemon restarts, low-disk pauses) |
| `cpuprof check` | preflight: perf, privileges, event, clock, disk |
| `cpuprof gc` | apply retention limits now |
| `cpuprof status` | health check; exit code 1 when degraded, usable from monitoring |
| `scripts/uninstall.sh [--purge]` | remove the service (data is kept unless `--purge` is given) |

## Rules

- Never claim a root cause for a window that has no data or very low coverage.
- Do not leave `perf record` runs of your own on a host where cpuprof is running. Query the black box instead.
- Do not change retention or frequency on a production host without asking. Higher
  frequency or `call_graph = dwarf` multiplies overhead and disk use.

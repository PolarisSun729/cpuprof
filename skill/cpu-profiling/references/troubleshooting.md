# Troubleshooting cpuprof

## Setup

| symptom | cause / fix |
|---|---|
| `perf binary ... not found` | Debian: `apt install linux-perf`. Ubuntu: `apt install linux-tools-$(uname -r) linux-tools-common`. RHEL/Alma: `dnf install perf`. Containers: install perf on the **host** and run cpuprof there. |
| `record event cycles: PMU Hardware doesn't support sampling` | VM without PMU passthrough. Keep the default `event = cpu-clock` (software event). |
| `Permission denied` / `perf_event_paranoid` | Run as root (the systemd unit does), or grant `CAP_PERFMON` + `CAP_SYS_ADMIN`, or set `kernel.perf_event_paranoid=-1`. |
| `clock: monotonic + offset fallback` in `check` | The kernel lacks `-k CLOCK_REALTIME` for this event (very old kernels). Timestamps are converted with an offset taken at perf start. That is accurate to milliseconds, but a big NTP step during a run shifts it until the next perf restart. |
| status `paused_low_disk` | The filesystem is below `min_free_pct` (10%). cpuprof stopped perf to protect the host and resumes above `resume_free_pct` (15%). Free some space, or move `data_dir`. |
| `perf stalled` / many restarts | Check `journalctl -u cpuprof` and `/var/lib/cpuprof/raw/<run>/perf.log`. A kernel bug or seccomp could be blocking perf. |
| Gaps in `cpuprof list` | daemon restarts (upgrades, reboots), low-disk pauses, or the host was down |

## Missing symbols / short stacks

- **Frame pointers.** The default `call_graph = fp` needs binaries built with
  `-fno-omit-frame-pointer`. Many distro libraries omit them, which gives 1-2 frame stacks.
  Options: rebuild your service with frame pointers (cheapest), or set `call_graph = dwarf`
  (complete stacks, but about 10x the data and overhead; use it only temporarily).
- **A caller is missing right under a hot leaf** (`main;hot_leaf` instead of
  `main;caller;hot_leaf`). GCC drops the frame-pointer setup in leaf functions at `-O1`
  and above, so the unwinder skips the leaf's direct caller. The leaf itself and its
  self% are still correct. `-mno-omit-leaf-frame-pointer` fixes it on recent compilers
  (gcc 12 ignored it in our tests); `-O0` always does. Remember this when you name the caller.
- **Stripped binaries** show `[binary-name]`. Install debug symbols (`*-dbgsym`, `debuginfo`).
- **JIT runtimes.** perf reads `/tmp/perf-<pid>.map` automatically:
  - Java: `-XX:+PreserveFramePointer` plus perf-map-agent (or async-profiler for deep work)
  - Node.js: `node --perf-basic-prof`
  - Python 3.12+: `python -X perf`
- **Containers.** Symbols are resolved when each slice is processed, through `/proc/<pid>/root`,
  so they work while the container is alive. That is exactly why cpuprof symbolizes every
  slice right away instead of at query time.

## Interpreting numbers

- `cpu : N% utilization` = busy / (busy + idle) samples. That is the CPU utilization of the
  time the VM actually had a CPU; stolen time produces no samples at all. Steal itself is
  measured separately from `/proc/stat` and shown as `steal :`.
- 99 Hz × N CPUs gives the expected sample rate. `cpu-clock` also samples idle CPUs, but
  those samples are dropped from the stacks and only counted.
- Very short spikes (under 1 s) get only a few dozen samples per CPU, so treat small
  percentages as noise.

## Overhead and footprint

Measured on four idle 2-vCPU KVM guests (e2e run with 20 s slices): perf plus the daemon
used 1.08% to 4.43% of one CPU (0.5% to 2.2% of the machine). Most of it is the per-slice
`perf script`; the default 60 s slices run it a third as often. The full results are in
`test-results/` in the repo. The
systemd unit caps the service at `CPUQuota=20%` and `MemoryMax=512M`. Disk use is a few MB
per hour on small hosts, capped by `max_total_mb`.

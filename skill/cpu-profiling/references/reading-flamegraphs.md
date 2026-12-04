# Reading cpuprof output

## Flame graph basics

- The x axis is **share of samples**, not time. Frames are sorted alphabetically, so
  left-to-right order means nothing.
- The y axis is stack depth: the root `all` is at the bottom, the process name (`comm`) sits
  above it, and callees are stacked on their callers.
- **Width = CPU time.** A wide frame with a flat top (nothing above it) is spending CPU
  *itself* (self time). That is where to look first.
- Frame colors: warm = user space, orange with `_[k]` = kernel, grey `[name]` = no symbol
  (the binary or library name is shown instead).
- Diff graph: widths come from the incident window; red = larger share than the baseline,
  blue = smaller, white = unchanged. Hover shows `+x.xx% vs baseline`.

## `--format top` columns

`self%` = samples where the function was the leaf (it was on CPU itself). `total%` = samples
where it appeared anywhere in the stack (itself plus its callees). A high `total%` with a
low `self%` is a dispatcher; follow it upward in the SVG.

## Patterns

| what you see | likely meaning | next step |
|---|---|---|
| One user function with very high self% | hot loop or algorithmic blow-up (O(n^2), regex backtracking, JSON of a huge object) | read that function; check input sizes at that time |
| `_raw_spin_lock`, `native_queued_spin_lock_slowpath`, `futex_*` `_[k]` wide | lock contention | find the user frames below the lock; check thread counts |
| `entry_SYSCALL_64` / `do_syscall_64` wide, then `read`/`write`/`sendto` | syscall-heavy: tiny I/O, polling, logging | batch I/O; check log level |
| `page_fault` / `clear_page_erms` / `do_anonymous_page` | memory churn, big allocations, THP | allocation profile; check RSS growth |
| `GC`, `G1`, `ParallelGC`, `gc_*`, `runtime.gcBgMarkWorker`, `mallocgc` | garbage collection pressure | heap size, allocation rate |
| `__memmove`, `memcpy_erms`, `copy_user_*` | copying large buffers | look for serialization or copying in the callers |
| `[unknown]` / `[libfoo.so]` stacks that are only 1-2 deep | missing symbols or frame pointers | see the "Missing symbols" section of troubleshooting.md |
| `[python3.11]`, `_PyEval_EvalFrameDefault` everywhere | interpreter frames: perf sees the C stack, not the Python one | use `py-spy`, or Python 3.12+ `-X perf` |
| Process you didn't expect (backup, `logrotate`, `updatedb`, cron) | a noisy neighbour on the box | its schedule vs the incident time |
| Low `cpu :` utilization, nothing stands out | CPU was not the bottleneck | I/O wait, locks while off-CPU, network, downstream services |
| High steal warning | hypervisor took the CPU | host contention; move the VM / resize; not the code |

## Choosing windows

- Spike under a minute: `--window 30s` centred on it. A wider window dilutes it.
- Slow degradation: use `--from`/`--to` over the whole period, then a diff against the day before.
- Diff baselines must be the same length, and ideally under similar traffic (same time yesterday).

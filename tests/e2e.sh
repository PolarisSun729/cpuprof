#!/bin/bash
# End-to-end test on a real Linux host, as root. Installs cpuprof as a systemd service,
# burns CPU in a known function, then asks the black box about that moment afterwards.
#
#   sudo tests/e2e.sh [output-dir]       (default /tmp/cpuprof-e2e)
#
# The service is left running afterwards with the default config (60 s slices).
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-/tmp/cpuprof-e2e}
SLICE=20
rm -rf "$OUT"; mkdir -p "$OUT"
exec > >(tee "$OUT/e2e.log") 2>&1

PASS=0; FAIL=0
ok()   { echo "PASS: $*"; PASS=$((PASS + 1)); }
bad()  { echo "FAIL: $*"; FAIL=$((FAIL + 1)); }
step() { echo; echo "== $(date '+%H:%M:%S') $*"; }
state() { python3 -c "import json;print(json.load(open('/var/lib/cpuprof/state.json')).get('$1'))" 2>/dev/null; }
cputicks() { awk '{print $14+$15+$16+$17}' "/proc/$1/stat" 2>/dev/null || echo 0; }

step "host"
uname -r; . /etc/os-release; echo "$PRETTY_NAME"; echo "cpus: $(nproc)"; perf version; echo "virt: $(systemd-detect-virt 2>/dev/null)"
python3 -V

step "1. unit + component tests"
if (cd "$HERE" && python3 -m unittest discover -s tests -v) > "$OUT/unittest.log" 2>&1; then
    ok "unit/component tests ($(grep -o 'Ran [0-9]* tests' "$OUT/unittest.log"))"
else bad "unit/component tests"; tail -30 "$OUT/unittest.log"; fi

step "2. install as a systemd service (slice ${SLICE}s for the test)"
# the CPU burner needs a working C toolchain (gcc alone may lack libc headers)
echo "#include <stdlib.h>" | gcc -x c -E - >/dev/null 2>&1 || { apt-get update -qq; DEBIAN_FRONTEND=noninteractive apt-get install -y -qq gcc libc6-dev; } >/dev/null 2>&1
systemctl stop cpuprof 2>/dev/null; rm -rf /var/lib/cpuprof
"$HERE/install.sh" --no-start > "$OUT/install.log" 2>&1 && ok "install.sh + preflight" || { bad "install.sh"; cat "$OUT/install.log"; }
cat "$OUT/install.log"
sed -i "s/^slice_seconds.*/slice_seconds = $SLICE/" /etc/cpuprof.conf
grep -q "^slice_seconds = $SLICE" /etc/cpuprof.conf || printf '[cpuprof]\nslice_seconds = %s\n' $SLICE > /etc/cpuprof.conf
systemctl enable --now cpuprof >/dev/null 2>&1
for i in $(seq 1 20); do [ "$(state status)" = running ] && break; sleep 1; done
[ "$(state status)" = running ] && ok "daemon running, clock=$(state clock), perf pid $(state perf_pid)" || bad "daemon not running"

step "3. quiet baseline period (45s)"
T_IDLE=$(date +%s); sleep 45

step "4. incident: burn CPU in hot_spin_loop for 45s"
# -O0 keeps a frame in every function (gcc 12 ignores -mno-omit-leaf-frame-pointer), so the chain main;handle_request;hot_spin_loop is complete
gcc -O0 -g -fno-omit-frame-pointer -o /tmp/hot "$HERE/tests/hot.c" || bad "compile hot.c"
T_HOT_START=$(date +%s); /tmp/hot 45 & HOTPID=$!
sleep 22; T_HOT=$(date +%s); wait $HOTPID; T_HOT_END=$(date +%s)
echo "hot pid $HOTPID ran $(date -d @$T_HOT_START +%T) ~ $(date -d @$T_HOT_END +%T); asking about $(date -d @$T_HOT +%T)"

step "5. wait until the slices covering the incident are symbolized"
for i in $(seq 1 90); do
    last=$(python3 -c "import json;print(max([json.loads(l)['end'] for l in open('/var/lib/cpuprof/index.jsonl')] or [0]))" 2>/dev/null || echo 0)
    [ "$last" -ge "$T_HOT_END" ] && break; sleep 1
done
[ "$last" -ge "$T_HOT_END" ] && ok "incident window indexed (waited ${i}s after it ended)" || bad "incident not indexed (last=$last)"
cpuprof list | tee "$OUT/list.txt"

step "6. query the incident afterwards: top functions"
cpuprof query --at "$T_HOT" --window 30s --format top --top 15 > "$OUT/top.txt" 2> "$OUT/top.summary"
cat "$OUT/top.summary" "$OUT/top.txt"
top1=$(sed -n 2p "$OUT/top.txt" | awk '{print $5}')
[ "$top1" = hot_spin_loop ] && ok "hottest function at $(date -d @$T_HOT +%T) is hot_spin_loop" || bad "top function is '$top1'"

step "7. flame graph SVG, by wall-clock time string"
AT=$(date -d @$T_HOT '+%Y-%m-%d %H:%M:%S')
cpuprof query --at "$AT" --window 30s -o "$OUT/flame.svg" 2>&1
python3 - "$OUT/flame.svg" <<'EOF' && ok "flame.svg valid, hot_spin_loop <- handle_request <- main under 'hot'" || bad "flame.svg content"
import sys, re, xml.etree.ElementTree as ET
svg = open(sys.argv[1]).read(); ET.fromstring(svg)
titles = re.findall(r"<title>([^<]*)</title>", svg)
hot = [t for t in titles if t.startswith("hot_spin_loop ")]
pct = float(re.search(r"([\d.]+)%\)", hot[0]).group(1))
print("hot_spin_loop:", hot[0]); assert pct > 40, pct
assert any(t.startswith("handle_request ") for t in titles) and any(t.startswith("hot (") for t in titles)
EOF

step "8. filters: --comm and --pid"
cpuprof query --at "$T_HOT" --window 30s --comm '^hot$' --format folded 2>/dev/null > "$OUT/hot.folded"
if [ -s "$OUT/hot.folded" ] && ! grep -qv '^hot;' "$OUT/hot.folded"; then ok "--comm keeps only the hot process ($(wc -l < "$OUT/hot.folded") stacks)"; else bad "--comm filter"; fi
cpuprof query --at "$T_HOT" --window 30s --pid "$HOTPID" --format top --top 3 2>/dev/null | grep -q hot_spin_loop && ok "--pid $HOTPID" || bad "--pid filter"

step "9. differential flame graph: incident vs quiet baseline"
cpuprof diff --at "$T_HOT" --baseline-at "$((T_IDLE + 22))" --window 30s -o "$OUT/diff.svg" 2> "$OUT/diff.summary"
cat "$OUT/diff.summary"
python3 - "$OUT/diff.svg" <<'EOF' && ok "diff.svg: hot_spin_loop is red (hotter than baseline)" || bad "diff.svg colors"
import sys, re
svg = open(sys.argv[1]).read()
m = re.search(r'data-n="hot_spin_loop"><title>([^<]*)</title><rect [^>]*fill="rgb\((\d+),(\d+),(\d+)\)"', svg)
print(m.group(1), "fill", m.group(2), m.group(3), m.group(4))
assert int(m.group(2)) == 250 and int(m.group(3)) < 120 and "+" in m.group(1)
EOF
cpuprof diff --at "$T_HOT" --baseline-at "$((T_IDLE + 22))" --window 30s --format top --top 8 2>/dev/null | tee "$OUT/diff_top.txt"

step "10. overhead of the black box while idle (60s)"
P=$(state perf_pid); D=$(state pid); HZ=$(getconf CLK_TCK)
p0=$(cputicks "$P"); d0=$(cputicks "$D"); sleep 60; p1=$(cputicks "$P"); d1=$(cputicks "$D")
python3 - "$p0" "$p1" "$d0" "$d1" "$HZ" "$(nproc)" <<'EOF' | tee "$OUT/overhead.txt"
import sys
p0, p1, d0, d1, hz, n = map(float, sys.argv[1:])
perf = 100 * (p1 - p0) / hz / 60; dmn = 100 * (d1 - d0) / hz / 60
print("perf record : %.2f%% of one CPU" % perf)
print("daemon+perf script (incl. children): %.2f%% of one CPU" % dmn)
print("total       : %.2f%% of one CPU = %.2f%% of the %d-CPU machine" % (perf + dmn, (perf + dmn) / n, n))
EOF
du -sh /var/lib/cpuprof | tee -a "$OUT/overhead.txt"
tot=$(awk '/^total/{print $3}' "$OUT/overhead.txt" | tr -d '%')
python3 -c "import sys; sys.exit(0 if float('$tot') < 5 else 1)" && ok "overhead ${tot}% of one CPU (< 5%)" || bad "overhead ${tot}%"

step "11. self-healing"
P=$(state perf_pid); kill -9 "$P"; echo "killed perf $P"
for i in $(seq 1 15); do NP=$(state perf_pid); [ "$NP" != None ] && [ "$NP" != "$P" ] && kill -0 "$NP" 2>/dev/null && break; sleep 1; done
[ "$NP" != "$P" ] && kill -0 "$NP" 2>/dev/null && ok "perf restarted by watchdog in ~${i}s (new pid $NP, restarts=$(state restarts))" || bad "perf not restarted"
D=$(state pid); kill -9 "$D"; echo "killed daemon $D"
for i in $(seq 1 30); do ND=$(state pid); [ "$ND" != "$D" ] && [ "$(state status)" = running ] && break; sleep 1; done
[ "$ND" != "$D" ] && [ "$(state status)" = running ] && ok "daemon restarted by systemd in ~${i}s (new pid $ND)" || bad "daemon not restarted"
sleep 3; n=$(pgrep -fc '^perf record'); [ "$n" -eq 1 ] && ok "exactly one perf record process after restarts (no orphans)" || { bad "$n perf record processes"; ps -ef | grep '[p]erf record'; }

step "12. retention: total size cap on a copy of the real data"
# symbolized history only (no raw/perf.data), cap at half its size: the oldest must go, the newest must stay
rm -rf /tmp/cpuprof-gc && mkdir -p /tmp/cpuprof-gc && cp -a /var/lib/cpuprof/data /var/lib/cpuprof/index.jsonl /tmp/cpuprof-gc/
# file bytes, like GC counts them (du would add 4K per directory gc creates)
fbytes() { find /tmp/cpuprof-gc -type f -printf '%s\n' | awk '{s+=$1} END {print s+0}'; }
before=$(fbytes); segs0=$(wc -l < /tmp/cpuprof-gc/index.jsonl)
newest0=$(tail -1 /tmp/cpuprof-gc/index.jsonl | python3 -c "import json,sys;print(json.load(sys.stdin)['end'])")
cap=$(python3 -c "print(round($before / 2 / 1048576, 4))")
printf '[cpuprof]\ndata_dir = /tmp/cpuprof-gc\nmax_total_mb = %s\nretention_hours = 1000\n' "$cap" > /tmp/cpuprof-gc.conf
cpuprof -c /tmp/cpuprof-gc.conf gc
after=$(fbytes); segs1=$(wc -l < /tmp/cpuprof-gc/index.jsonl)
newest1=$(tail -1 /tmp/cpuprof-gc/index.jsonl | python3 -c "import json,sys;print(json.load(sys.stdin)['end'])")
limit=$(python3 -c "print(int($cap * 1048576))")
echo "cap ${cap}MB ($limit bytes): before $before bytes / $segs0 segments, after $after bytes / $segs1 segments"
[ "$after" -le "$limit" ] && [ "$segs1" -lt "$segs0" ] && [ "$segs1" -ge 1 ] && [ "$newest1" = "$newest0" ] \
  && ok "gc cap: $before -> $after bytes (cap $limit), $segs0 -> $segs1 segments, newest kept" || bad "gc cap ($after > $limit or newest lost)"

step "13. low-disk protection pauses perf"
printf '[cpuprof]\ndata_dir = /tmp/cpuprof-low\nmin_free_pct = 99.9\nresume_free_pct = 99.9\n' > /tmp/cpuprof-low.conf
rm -rf /tmp/cpuprof-low; timeout 15 cpuprof -c /tmp/cpuprof-low.conf daemon > "$OUT/lowdisk.log" 2>&1 & LOWPID=$!; sleep 10
st=$(python3 -c "import json;print(json.load(open('/tmp/cpuprof-low/state.json'))['status'])" 2>/dev/null)
[ "$st" = paused_low_disk ] && ok "daemon paused itself on low disk (status=$st)" || { bad "low disk status=$st"; cat "$OUT/lowdisk.log"; }
wait $LOWPID; rm -rf /tmp/cpuprof-low /tmp/cpuprof-gc /tmp/cpuprof-*.conf

step "14. status"
cpuprof status | tee "$OUT/status.txt"; [ "${PIPESTATUS[0]}" -eq 0 ] && ok "status healthy" || bad "status degraded"

step "restore the default config (60s slices) and leave the black box running"
cp "$HERE/cpuprof.conf.example" /etc/cpuprof.conf && systemctl restart cpuprof

echo; echo "RESULT: $PASS passed, $FAIL failed  ($(hostname), $(date '+%F %T'))"
[ "$FAIL" -eq 0 ]

#!/bin/sh
# Copy the deployable files into the self-contained skill (skill/cpu-profiling/scripts).
# tests/test_skill.py fails if they drift apart.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
DST="$ROOT/skill/cpu-profiling/scripts"
mkdir -p "$DST/systemd"
cp "$ROOT/cpuprof.py" "$ROOT/install.sh" "$ROOT/uninstall.sh" "$ROOT/cpuprof.conf.example" "$DST/"
cp "$ROOT/systemd/cpuprof.service" "$DST/systemd/"
chmod +x "$DST/cpuprof.py" "$DST/install.sh" "$DST/uninstall.sh"
echo "skill scripts synced into $DST"

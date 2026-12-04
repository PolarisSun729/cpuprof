#!/bin/sh
# Install cpuprof as a systemd service. Usage: sudo ./install.sh [--no-start]
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
if ! command -v perf >/dev/null || ! perf version >/dev/null 2>&1; then
    echo "perf not found; trying to install it" >&2
    if command -v apt-get >/dev/null; then
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq linux-perf >/dev/null 2>&1 || \
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "linux-tools-$(uname -r)" linux-tools-common >/dev/null
    elif command -v dnf >/dev/null; then dnf install -y -q perf
    elif command -v yum >/dev/null; then yum install -y -q perf
    else echo "please install perf manually" >&2; exit 1
    fi
fi

install -m 0755 "$HERE/cpuprof.py" /usr/local/bin/cpuprof
[ -f /etc/cpuprof.conf ] || install -m 0644 "$HERE/cpuprof.conf.example" /etc/cpuprof.conf
install -m 0644 "$HERE/systemd/cpuprof.service" /etc/systemd/system/cpuprof.service
systemctl daemon-reload

/usr/local/bin/cpuprof check || { echo "preflight failed, see above" >&2; exit 1; }

if [ "${1:-}" != "--no-start" ]; then
    systemctl enable --now cpuprof.service
    sleep 2
    systemctl --no-pager --lines=5 status cpuprof.service || true
fi
echo "installed. try: cpuprof status ; cpuprof query --at -5m -o /tmp/flame.svg"

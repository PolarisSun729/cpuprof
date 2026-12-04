#!/bin/sh
# Remove the cpuprof service. Data in the data_dir is kept unless --purge is given.
set -eu
[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
DATA=$(python3 -c "import configparser;c=configparser.ConfigParser();c.read('/etc/cpuprof.conf');print(c.get('cpuprof','data_dir',fallback='/var/lib/cpuprof'))" 2>/dev/null || echo /var/lib/cpuprof)
systemctl disable --now cpuprof.service 2>/dev/null || true
rm -f /etc/systemd/system/cpuprof.service /usr/local/bin/cpuprof
systemctl daemon-reload
if [ "${1:-}" = "--purge" ]; then
    rm -rf "$DATA" /etc/cpuprof.conf
    echo "removed service, config and data ($DATA)"
else
    echo "removed service; kept /etc/cpuprof.conf and data in $DATA (use --purge to delete)"
fi

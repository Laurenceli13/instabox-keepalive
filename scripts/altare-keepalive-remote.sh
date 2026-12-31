#!/bin/sh
set -eu

echo "connected: $(hostname)"
date -u
uptime

# Produce a short, unmistakable CPU burst without third-party packages.
end=$(( $(date +%s) + 5 ))
x=altare
while [ "$(date +%s)" -lt "$end" ]; do
  x=$(printf '%s' "$x" | sha256sum | cut -d' ' -f1)
done
echo "cpu-ok"

# Generate real outbound network activity (512 KB preferred).
if command -v curl >/dev/null 2>&1; then
  curl -fsSL --max-time 20 -o /dev/null "https://speed.cloudflare.com/__down?bytes=524288" \
    || curl -fsSL --max-time 20 -o /dev/null "https://www.cloudflare.com/cdn-cgi/trace" \
    || { echo "network-failed"; exit 1; }
elif command -v wget >/dev/null 2>&1; then
  wget -q -O /dev/null --timeout=20 "https://speed.cloudflare.com/__down?bytes=524288" \
    || wget -q -O /dev/null --timeout=20 "https://www.cloudflare.com/cdn-cgi/trace" \
    || { echo "network-failed"; exit 1; }
else
  echo "no-http-client"
  exit 1
fi
echo "network-ok"

sleep 5
echo "done"

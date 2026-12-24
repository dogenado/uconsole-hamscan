#!/bin/sh
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
exec /usr/bin/python3 /opt/hamscan/hamscan/hamscan.py "$@"

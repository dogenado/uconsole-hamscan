#!/bin/sh
# Ensure PipeWire/Pulse has a real uConsole speaker sink after login.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
sleep 2
if command -v pactl >/dev/null 2>&1; then
    if ! pactl list short sinks 2>/dev/null | grep -vq auto_null; then
        pactl load-module module-alsa-sink device=plughw:0 sink_name=uconsole rate=48000 channels=2 >/dev/null 2>&1 || true
        pactl set-default-sink uconsole >/dev/null 2>&1 || true
    fi
fi

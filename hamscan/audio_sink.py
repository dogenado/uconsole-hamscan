"""Audio output helper for HamScan (PipeWire/PulseAudio raw PCM sink)."""

import os
import shutil
import subprocess
import time


def _audio_env():
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return env


def ensure_audio_sink(log=None):
    """Make sure PipeWire/Pulse has a real output sink, not just auto_null."""
    env = _audio_env()
    pactl = shutil.which("pactl")
    if not pactl:
        return True
    try:
        out = subprocess.run(
            [pactl, "list", "short", "sinks"], env=env, capture_output=True, text=True, timeout=3
        )
        sinks = [ln for ln in out.stdout.splitlines() if ln.strip()]
        real = [ln for ln in sinks if "auto_null" not in ln]
        if real:
            return True
        # Try loading the bcm2835 headphone sink directly (works on the uConsole).
        r = subprocess.run(
            [
                pactl,
                "load-module",
                "module-alsa-sink",
                "device=plughw:0",
                "sink_name=uconsole",
                "rate=48000",
                "channels=2",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=4,
        )
        if r.returncode == 0 and r.stdout.strip():
            mid = r.stdout.strip().splitlines()[-1]
            subprocess.run([pactl, "set-default-sink", "uconsole"], env=env, timeout=3)
            if log:
                log("Audio sink was missing; loaded uConsole speaker sink.")
            return True
        # Fallback: restart WirePlumber so it probes the card again.
        subprocess.run(
            ["systemctl", "--user", "restart", "wireplumber.service"],
            env=env,
            capture_output=True,
            timeout=6,
        )
        time.sleep(1.5)
        out = subprocess.run(
            [pactl, "list", "short", "sinks"], env=env, capture_output=True, text=True, timeout=3
        )
        return any("auto_null" not in ln and ln.strip() for ln in out.stdout.splitlines())
    except Exception as exc:  # pragma: no cover - hardware dependent
        if log:
            log(f"Audio sink check failed: {exc}")
        return False


class AudioSink:
    """Pipes signed 16-bit mono 48 kHz PCM into the default sound output."""

    def __init__(self, log=None):
        self.proc = None
        self.log = log
        self.cmd = None

    def _command(self):
        if shutil.which("pw-play"):
            return ["pw-play", "--format=s16", "--rate=48000", "--channels=1", "-"]
        if shutil.which("pacat"):
            return ["pacat", "--playback", "--raw", "--format=s16le", "--rate=48000", "--channels=1"]
        if shutil.which("paplay"):
            return ["paplay", "--raw", "--format=s16le", "--rate=48000", "--channels=1"]
        if shutil.which("aplay"):
            return ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", "48000", "-c", "1"]
        return None

    def start(self):
        if self.proc and self.proc.poll() is None:
            return True
        ensure_audio_sink(self.log)
        self.cmd = self._command()
        if not self.cmd:
            if self.log:
                self.log("No audio player found (pw-play/pacat/paplay/aplay).")
            return False
        try:
            self.proc = subprocess.Popen(
                self.cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=_audio_env(),
                bufsize=0,
            )
            return True
        except Exception as exc:
            self.proc = None
            if self.log:
                self.log(f"Could not start audio output: {exc}")
            return False

    def write(self, raw_bytes):
        if not self.proc or self.proc.poll() is not None:
            if not self.start():
                return False
        try:
            self.proc.stdin.write(raw_bytes)
            return True
        except (BrokenPipeError, OSError):
            self.stop()
            return False

    def stop(self):
        p = self.proc
        self.proc = None
        if not p:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except Exception:
            pass
        try:
            p.wait(timeout=0.5)
        except Exception:
            try:
                p.terminate()
                p.wait(timeout=0.5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

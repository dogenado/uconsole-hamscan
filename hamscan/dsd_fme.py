"""External DSD-FME synchronization checks and decoded monitoring.

DSD-FME and mbelib are separate, user-installed programs. No decoder, codec or
key-handling code is linked into HamScan. Candidate WAV probes accept only real
frame-sync reports. After a positive probe, DSD-FME owns the tuner and its 8
kHz decoded PCM is converted to HamScan's normal 48 kHz mono stream so monitor
volume, squelch, recording and process shutdown continue to work.
"""

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ACTIVE_SLOT_RE = re.compile(r"\[SLOT\s*([12])\]")
_CALL_RE = re.compile(
    r"\b(MYCALL|URCALL|RPT1|RPT2)[:= ]+([A-Z0-9/_ -]{2,12}?)"
    r"(?=\s+(?:MYCALL|URCALL|RPT1|RPT2)\b|$)",
    re.IGNORECASE,
)
_METADATA_PATTERNS = {
    "color_code": re.compile(r"\bColor Code=(\d{1,2})\b", re.IGNORECASE),
    "talkgroup": re.compile(r"\b(?:TGT|TGID|TG)=(\d+)\b", re.IGNORECASE),
    "source_id": re.compile(r"\b(?:SRC|SRCID)=(\d+)\b", re.IGNORECASE),
    "nac": re.compile(r"\bNAC:\s*([0-9A-F]{3})\b", re.IGNORECASE),
    "ran": re.compile(r"\bRAN\s+(\d{1,2})\b", re.IGNORECASE),
}

# DSD-FME uses +P25p1/+P25p2 rather than the longer display names. NXDN's
# frame printer emits an unsigned positive line, unlike the other sync types.
_SYNC_RE = re.compile(
    r"\bSync:\s*\+(DMR(?:\s+MS[^|]*)?|P25p[12]|P25(?:\s+Phase\s+[12])?|"
    r"D-?STAR|YSF|YAESU|DPMR|M17|X2-TDMA|EDACS)\b",
    re.IGNORECASE,
)
_NXDN_SYNC_RE = re.compile(r"\bSync:\s*(?:\+)?NXDN\s*(48|96)?\b", re.IGNORECASE)

_MODE_FLAGS = {
    "DMR": ["-fs"],
    "P25 Phase 2": ["-f2"],
    "P25 Phase 1": ["-f1"],
    "P25": ["-ft"],
    "NXDN48": ["-fi"],
    "NXDN96": ["-fn"],
    "D-STAR": ["-fd"],
    "YSF": ["-fy"],
    "dPMR": ["-fm"],
    "M17": ["-fz"],
    "X2-TDMA": ["-fx"],
}
# These protocols cannot be found by DSD-FME's auto detector. Only spend time
# on these extra finite probes when the inexpensive audio-shape prefilter sees
# a digital-like signal and the auto probe found no sync.
FORCED_PROBES = (
    ("NXDN48", ["-fi"]),
    ("NXDN96", ["-fn"]),
    ("dPMR", ["-fm"]),
    ("M17", ["-fz"]),
)


def normalize_protocol(token):
    value = re.sub(r"\s+", " ", token.upper().replace("_", " ")).strip()
    if value.startswith("DMR"):
        return "DMR"
    if value.startswith("P25"):
        if value.endswith("P2") or "PHASE 2" in value:
            return "P25 Phase 2"
        return "P25 Phase 1" if ("P1" in value or "PHASE 1" in value) else "P25"
    if value.startswith("NXDN"):
        return "NXDN96" if "96" in value else "NXDN48" if "48" in value else "NXDN"
    if "STAR" in value:
        return "D-STAR"
    if value.startswith(("YSF", "YAESU")):
        return "YSF"
    if "DPMR" in value:
        return "dPMR"
    if "X2" in value:
        return "X2-TDMA"
    return "M17" if value.startswith("M17") else value


def parse_sync_log(text):
    """Return the most recent positive synchronization protocol, if any."""
    found = None
    for line in str(text).splitlines():
        match = _SYNC_RE.search(line)
        if match:
            found = normalize_protocol(match.group(1))
            continue
        match = _NXDN_SYNC_RE.search(line)
        if match:
            found = normalize_protocol("NXDN" + (match.group(1) or ""))
    return found


def sync_is_inactive(line):
    lowered = str(line).lower()
    return "no carrier" in lowered or re.search(r"\bsync:\s*-", lowered) is not None


def parse_metadata_line(line):
    """Extract only identity fields explicitly printed by DSD-FME."""
    text = _ANSI_RE.sub("", str(line))
    result = {}
    for name, pattern in _METADATA_PATTERNS.items():
        match = pattern.search(text)
        if match:
            value = match.group(1)
            result[name] = int(value) if name != "nac" else value.upper()
    active_slot = _ACTIVE_SLOT_RE.search(text) or re.search(
        r"\bSLOT\s*([12])(?=\s+(?:TGT|TGID|TG)=)", text
    )
    if active_slot:
        result["slot"] = int(active_slot.group(1))
    for call in _CALL_RE.finditer(text):
        result[call.group(1).lower()] = call.group(2).strip()
    return result


def digital_metadata_summary(metadata):
    if not metadata:
        return ""
    parts = []
    for key, prefix in (
        ("color_code", "CC"), ("slot", "TS"), ("talkgroup", "TG"),
        ("source_id", "SRC"), ("nac", "NAC"), ("ran", "RAN"),
        ("mycall", "MY"), ("urcall", "UR"), ("rpt1", "RPT1"), ("rpt2", "RPT2"),
    ):
        if metadata.get(key) not in (None, ""):
            parts.append(f"{prefix}{metadata[key]}")
    return " · ".join(parts)


def decoded_to_48k_mono(raw, channels=1):
    """Convert DSD-FME S16LE 8 kHz mono/stereo output to 48 kHz mono S16LE."""
    if not raw:
        return b""
    if channels not in (1, 2):
        raise ValueError("DSD-FME decoded output must be mono or stereo")
    samples = np.frombuffer(raw, dtype="<i2")
    usable = len(samples) - len(samples) % channels
    samples = samples[:usable]
    if not len(samples):
        return b""
    if channels == 2:
        # Average DMR's two slot streams. Only the active slot normally carries
        # audio; a float accumulator prevents the sum from clipping.
        samples = np.rint(samples.reshape(-1, 2).astype(np.float32).mean(axis=1)).astype("<i2")
    return np.repeat(samples, 6).astype("<i2", copy=False).tobytes()


class DsdFme:
    def __init__(self, enabled=True, executable=None, log=None, should_cancel=None):
        self.enabled = bool(enabled)
        self.executable = executable if executable is not None else shutil.which("dsd-fme")
        self.log = log
        self.should_cancel = should_cancel
        self.error = None

    @property
    def available(self):
        return bool(self.executable)

    def info(self):
        return {
            "enabled": self.enabled,
            "available": self.available,
            "path": self.executable,
            "error": self.error,
        }

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)
        self.error = None

    def _append_log(self, label, output):
        try:
            path = Path.home() / ".config" / "hamscan" / "dsd-fme.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} {label} =====\n")
                f.write(str(output)[-500_000:])
                f.write("\n")
            if path.stat().st_size > 1_500_000:
                path.write_text(path.read_text(errors="ignore")[-750_000:])
        except Exception:
            pass

    @staticmethod
    def _write_probe_wav(pcm, sample_rate=48000):
        tmp = tempfile.NamedTemporaryFile(prefix="hamscan-dsd-", suffix=".wav", delete=False)
        tmp.close()
        with wave.open(tmp.name, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(sample_rate)
            out.writeframes(pcm)
        return tmp.name

    def _run_probe(self, cmd, timeout):
        """Run a probe with bounded, cancellable waiting and drained output."""
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="ignore", env=_decoder_env(),
        )
        finished = threading.Event()
        result = {"output": "", "returncode": None, "cancelled": False}

        def communicate():
            try:
                output, _ = proc.communicate()
                result["output"] = output or ""
                result["returncode"] = proc.returncode
            except Exception as exc:
                result["output"] = str(exc)
            finally:
                finished.set()

        reader = threading.Thread(target=communicate, name="hamscan-dsd-probe", daemon=True)
        reader.start()
        deadline = time.monotonic() + max(2.0, float(timeout))
        while not finished.wait(0.1):
            cancelled = bool(self.should_cancel and self.should_cancel())
            timed_out = time.monotonic() >= deadline
            if cancelled or timed_out:
                result["cancelled"] = cancelled
                if proc.poll() is None:
                    proc.terminate()
                if not finished.wait(0.75):
                    proc.kill()
                reader.join(timeout=1.0)
                break
        reader.join(timeout=0.2)
        if proc.poll() is None:
            proc.kill()
            reader.join(timeout=1.0)
        result["returncode"] = proc.returncode
        return result

    def probe(self, pcm, sample_rate=48000, timeout=12.0, decoder_args=None):
        """Probe finite mono receiver PCM for a genuine positive frame sync."""
        if not self.enabled or not self.available or not pcm:
            return None
        path = None
        output = ""
        try:
            path = self._write_probe_wav(pcm, sample_rate)
            cmd = [self.executable] + list(decoder_args or []) + [
                "-i", path, "-s", str(int(sample_rate)), "-o", "null"
            ]
            completed = self._run_probe(cmd, timeout)
            output = completed["output"]
            label = (
                "probe cancelled" if completed["cancelled"] else
                "probe timeout/exit" if completed["returncode"] else "probe"
            )
            self._append_log(
                f"{label} {' '.join(decoder_args or ['auto'])} rc={completed['returncode']}", output
            )
            # A positive Sync line is authoritative even if DSD-FME returns an
            # unrelated nonzero status during file teardown, never after Stop.
            return {
                "protocol": None if completed["cancelled"] else parse_sync_log(output),
                "output_tail": str(output)[-3500:],
                "backend": "dsd-fme",
                "decoder_args": list(decoder_args or []),
                "cancelled": completed["cancelled"],
            }
        except Exception as exc:
            self.error = str(exc)
            self._append_log("probe exception", str(exc))
            return {"protocol": None, "output_tail": str(exc), "backend": "dsd-fme"}
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def probe_forced(self, pcm, timeout=12.0):
        """Try modes excluded from auto-detect, returning the first real sync."""
        for _name, args in FORCED_PROBES:
            if self.should_cancel and self.should_cancel():
                return None
            result = self.probe(pcm, timeout=timeout, decoder_args=args)
            if result and result.get("protocol"):
                if result["protocol"] == "NXDN":
                    result["protocol"] = _name
                return result
            if result and result.get("cancelled"):
                return None
        return None

    def start_monitor(self, freq, gain_db=19.7, ppm=0, protocol=None):
        """Open decoded RTL monitoring; caller must release its tuner first."""
        if not self.enabled or not self.available:
            raise RuntimeError("DSD-FME is unavailable or disabled")
        args = _MODE_FLAGS.get(protocol, [])
        args += [
            "-i",
            f"rtl:0:{int(round(freq))}:{int(round(float(gain_db)))}:{int(ppm)}:12:0:2",
            "-o",
            "-",  # native-endian S16 PCM at 8 kHz, mono or DMR stereo
        ]
        channels = 2 if protocol == "DMR" else 1
        return DsdMonitor(self, args, protocol, channels=channels)


class DsdMonitor:
    """Popen-shaped DSD process whose stdout is converted 48 kHz mono PCM."""

    def __init__(self, owner, args, initial_protocol, channels=1):
        self.owner = owner
        self.protocol = initial_protocol
        self.metadata = {}
        self.last_sync = time.time() if initial_protocol else 0.0
        self.sync_active = bool(initial_protocol)
        self.error = None
        self._closed = False
        self._channels = channels
        self._tail = []
        self._lock = threading.Lock()
        read_fd, self._write_fd = os.pipe()
        self.stdout = os.fdopen(read_fd, "rb", buffering=0)
        try:
            self.proc = subprocess.Popen(
                [owner.executable] + args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                env=_decoder_env(),
            )
        except Exception:
            self.stdout.close()
            os.close(self._write_fd)
            self._write_fd = None
            raise
        self._reader = threading.Thread(target=self._read_log, name="hamscan-dsd-log", daemon=True)
        self._converter = threading.Thread(target=self._convert_audio, name="hamscan-dsd-pcm", daemon=True)
        self._reader.start()
        self._converter.start()

    def _read_log(self):
        try:
            with self.proc.stderr:
                for raw_line in self.proc.stderr:
                    line = raw_line.decode(errors="ignore").rstrip()
                    metadata = parse_metadata_line(line)
                    with self._lock:
                        self.metadata.update(metadata)
                        self._tail = (self._tail + [line])[-200:]
                        match = _SYNC_RE.search(line)
                        nxdn = _NXDN_SYNC_RE.search(line)
                        if match or nxdn:
                            token = match.group(1) if match else "NXDN" + (nxdn.group(1) or "")
                            self.protocol = normalize_protocol(token)
                            self.last_sync = time.time()
                            self.sync_active = True
                        elif sync_is_inactive(line):
                            self.sync_active = False
        except Exception as exc:
            if not self._closed:
                self.error = str(exc)

    def _convert_audio(self):
        pending = b""
        try:
            while True:
                data = os.read(self.proc.stdout.fileno(), 1280)
                if not data:
                    break
                pending += data
                frame_bytes = self._channels * 2
                usable = len(pending) - len(pending) % frame_bytes
                if usable:
                    converted = decoded_to_48k_mono(pending[:usable], self._channels)
                    pending = pending[usable:]
                    if self._write_fd is None:
                        break
                    os.write(self._write_fd, converted)
        except (BrokenPipeError, OSError):
            pass
        except Exception as exc:
            if not self._closed:
                self.error = str(exc)
        finally:
            try:
                self.proc.stdout.close()
            except Exception:
                pass
            fd, self._write_fd = self._write_fd, None
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def snapshot(self):
        with self._lock:
            return {
                "protocol": self.protocol,
                "active": self.sync_active,
                "last_sync": self.last_sync,
                "metadata": dict(self.metadata),
                "tail": list(self._tail[-20:]),
                "running": self.proc.poll() is None,
                "returncode": self.proc.poll(),
            }

    def poll(self):
        return self.proc.poll()

    def terminate(self):
        if self.proc.poll() is None:
            self.proc.terminate()

    def wait(self, timeout=None):
        result = self.proc.wait(timeout=timeout)
        self._reader.join(timeout=0.5)
        self._converter.join(timeout=0.5)
        if self._reader.is_alive() or self._converter.is_alive():
            raise subprocess.TimeoutExpired("dsd-fme-stream", timeout)
        return result

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()

    def close(self):
        if self._closed:
            return
        self._closed = True
        # __stop_proc in ScannerEngine performs terminate/wait/kill and closes
        # stdout. This method is useful for direct test/standalone callers.
        if self.proc.poll() is None:
            self.terminate()
            try:
                self.wait(timeout=1.5)
            except Exception:
                self.kill()
                self.proc.wait(timeout=0.5)
        self.owner._append_log("monitor", "\n".join(self.snapshot()["tail"]))


def _decoder_env():
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    env["LD_LIBRARY_PATH"] = "/usr/local/lib:" + env.get("LD_LIBRARY_PATH", "")
    return env

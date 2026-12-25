"""Persistent favorites, hit history, and bounded candidate recordings.

Storage lives under ~/.config/hamscan. The JSONL history contains small text
records; WAV clips are optional and old clips are removed first when the audio
quota is reached. All methods are best-effort: a disk problem must not stop the
radio scanner.
"""

import json
import threading
import time
import wave
from pathlib import Path

from bands import BAND_BY_ID

AUDIO_SR = 48000
DEFAULT_AUDIO_QUOTA = 64 * 1024 * 1024  # 64 MiB
MAX_CLIP_SECONDS = 120.0

DEFAULT_FAVORITES = [
    {"name": "NOAA WX 1", "freq": 162_400_000, "mode": "fm"},
    {"name": "NOAA WX 2", "freq": 162_425_000, "mode": "fm"},
    {"name": "NOAA WX 3", "freq": 162_450_000, "mode": "fm"},
    {"name": "NOAA WX 4", "freq": 162_475_000, "mode": "fm"},
    {"name": "NOAA WX 5", "freq": 162_500_000, "mode": "fm"},
    {"name": "NOAA WX 6", "freq": 162_525_000, "mode": "fm"},
    {"name": "NOAA WX 7", "freq": 162_550_000, "mode": "fm"},
    {"name": "CB channel 9", "freq": 27_065_000, "mode": "am"},
    {"name": "Aviation guard", "freq": 121_500_000, "mode": "am"},
    {"name": "Marine channel 16", "freq": 156_800_000, "mode": "fm"},
    {"name": "Military aviation guard", "freq": 243_000_000, "mode": "am"},
    {"name": "GMRS channel 20", "freq": 462_675_000, "mode": "fm"},
    {"name": "6m calling (US)", "freq": 52_525_000, "mode": "fm"},
    {"name": "2m calling (US)", "freq": 146_520_000, "mode": "fm"},
    {"name": "70cm calling (US)", "freq": 446_000_000, "mode": "fm"},
]
MODES = ("fm", "wfm", "am", "usb", "lsb")


def default_config_dir():
    return Path.home() / ".config" / "hamscan"


class JsonStore:
    """Small JSON-file store shared by favorites and permanent lockouts."""

    def __init__(self, filename="favorites.json", root=None):
        self.root = Path(root) if root else default_config_dir()
        self.path = self.root / filename
        self._lock = threading.RLock()

    def _read(self, default):
        with self._lock:
            try:
                data = json.loads(self.path.read_text())
                return data if isinstance(data, list) else list(default)
            except Exception:
                return list(default)

    def _write(self, entries):
        with self._lock:
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(self.path.suffix + ".tmp")
                tmp.write_text(json.dumps(entries, indent=2) + "\n")
                tmp.replace(self.path)
            except Exception:
                pass


class FavoritesStore(JsonStore):
    def __init__(self, root=None):
        super().__init__("favorites.json", root)
        if self.path.exists():
            self.entries = self._normalize(self._read([]))
        else:
            self.entries = self._normalize(DEFAULT_FAVORITES)
            self._write(self.entries)
        self.apply_to_band()

    @staticmethod
    def _normalize(entries):
        out = []
        for item in entries:
            try:
                freq = int(round(float(item.get("freq", item.get("freq_hz")))))
                mode = str(item.get("mode", "fm")).lower()
                name = str(item.get("name") or f"{freq / 1e6:.6f} MHz")[:60]
                if not (24_000_000 <= freq <= 1_766_000_000) or mode not in MODES:
                    continue
                out.append(
                    {
                        "name": name,
                        "freq": freq,
                        "mode": mode,
                        "priority": bool(item.get("priority", False)),
                    }
                )
            except Exception:
                continue
        out.sort(key=lambda e: e["freq"])
        return out

    def replace_all(self, entries):
        self.entries = self._normalize(entries)
        self._write(self.entries)
        self.apply_to_band()
        return self.entries

    def restore_defaults(self):
        return self.replace_all(DEFAULT_FAVORITES)

    def add(self, name, freq, mode="fm"):
        freq = int(round(float(freq)))
        mode = str(mode).lower()
        if mode not in MODES:
            raise ValueError("Mode must be FM, WFM, AM, USB, or LSB")
        name = str(name or "").strip() or f"{freq / 1e6:.6f} MHz {mode.upper()}"
        previous = next((e for e in self.entries if abs(e["freq"] - freq) <= 250), None)
        entry = {
            "name": name[:60],
            "freq": freq,
            "mode": mode,
            "priority": bool(previous.get("priority", False)) if previous else False,
        }
        self._normalize([entry])  # validate before changing the list
        entries = [e for e in self.entries if abs(e["freq"] - freq) > 250]
        entries.append(entry)
        self.replace_all(entries)
        return entry

    def delete(self, index):
        if 0 <= index < len(self.entries):
            removed = self.entries.pop(index)
            self._write(self.entries)
            self.apply_to_band()
            return removed
        return None

    def export_to(self, path):
        path = Path(path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.entries, indent=2) + "\n")
        tmp.replace(path)
        return path

    def import_merge(self, path):
        path = Path(path).expanduser()
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            data = data.get("channels", [])
        if not isinstance(data, list):
            raise ValueError("Expected a JSON channel list or {'channels': [...]}")
        incoming = self._normalize(data)
        if not incoming:
            raise ValueError("No valid favorite channels in that file")
        merged = {
            e["freq"]: e for e in self.entries if not any(abs(e["freq"] - n["freq"]) <= 250 for n in incoming)
        }
        merged.update({e["freq"]: e for e in incoming})
        self.replace_all(list(merged.values()))
        return len(incoming), path

    def channel_tuples(self):
        return [(float(e["freq"]), [e["mode"]]) for e in self.entries]

    def apply_to_band(self):
        band = BAND_BY_ID.get("favorites")
        if band is not None:
            band["channels"] = self.channel_tuples()


class LockoutStore(JsonStore):
    """Only explicit/manual permanent lockouts are persisted here."""

    def __init__(self, root=None):
        super().__init__("lockouts.json", root)
        self.entries = self._normalize(self._read([]))

    @staticmethod
    def _normalize(entries):
        out = []
        for item in entries:
            try:
                freq = int(round(float(item["freq"])))
                if 24_000_000 <= freq <= 1_766_000_000:
                    out.append(
                        {
                            "freq": freq,
                            "label": str(item.get("label", "manual lockout"))[:100],
                            "ts": float(item.get("ts", time.time())),
                        }
                    )
            except Exception:
                continue
        return out

    def add(self, freq, label="manual lockout"):
        freq = int(round(float(freq)))
        self.entries = [e for e in self.entries if abs(e["freq"] - freq) > 250]
        entry = {"freq": freq, "label": str(label)[:100], "ts": time.time()}
        self.entries.append(entry)
        self._write(self.entries)
        return entry

    def clear(self):
        self.entries = []
        self._write(self.entries)


class ClipWriter:
    """Append unscaled receiver PCM to a candidate WAV, with a duration cap."""

    def __init__(self, path):
        self.wav = None
        self.frames = 0
        self.path = path
        if not path:
            return
        try:
            previous = b""
            p = Path(path)
            if p.exists():
                with wave.open(str(p), "rb") as r:
                    previous = r.readframes(r.getnframes())
            self.wav = wave.open(str(p), "wb")
            self.wav.setnchannels(1)
            self.wav.setsampwidth(2)
            self.wav.setframerate(AUDIO_SR)
            self.wav.writeframes(previous)
            self.frames = len(previous) // 2
        except Exception:
            self.wav = None

    def write(self, raw):
        if not self.wav:
            return
        try:
            remaining = max(0, int(MAX_CLIP_SECONDS * AUDIO_SR) - self.frames)
            count = min(len(raw) // 2, remaining)
            if count:
                self.wav.writeframesraw(raw[: count * 2])
                self.frames += count
        except Exception:
            self.close()

    def close(self):
        if self.wav:
            try:
                self.wav.close()
            except Exception:
                pass
            self.wav = None


class HistoryStore:
    def __init__(self, root=None, max_audio_bytes=DEFAULT_AUDIO_QUOTA):
        self.root = Path(root) if root else default_config_dir()
        self.path = self.root / "history.jsonl"
        self.audio_dir = self.root / "recordings"
        self.max_audio_bytes = int(max_audio_bytes)
        self._lock = threading.RLock()

    def _append(self, entry):
        with self._lock:
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size > 4 * 1024 * 1024:
                    # Keep roughly the newest half, starting on a complete line.
                    tail = self.path.read_bytes()[-2 * 1024 * 1024 :]
                    first_nl = tail.find(b"\n")
                    tail = tail[first_nl + 1 :] if first_nl >= 0 else tail
                    self.path.write_bytes(tail)
                with self.path.open("a") as f:
                    f.write(json.dumps(entry, separators=(",", ":")) + "\n")
            except Exception:
                pass

    def _new_id(self, prefix):
        return f"{prefix}{time.time_ns()}"

    def _save_audio(self, pcm, freq):
        if not pcm:
            return None
        try:
            self.audio_dir.mkdir(parents=True, exist_ok=True)
            ident = self._new_id("A")
            path = self.audio_dir / (
                time.strftime("%Y%m%d-%H%M%S") + f"-{int(round(freq))}-{ident}.wav"
            )
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(AUDIO_SR)
                w.writeframes(pcm)
            self._prune_audio(protect=path)
            return str(path)
        except Exception:
            return None

    def _prune_audio(self, protect=None):
        with self._lock:
            try:
                # st_mtime as a float can tie for clips written in one burst.
                # Always protect the current save explicitly; its frequency-
                # containing filename is not a chronological tie-breaker.
                protected = Path(protect) if protect is not None else None
                files = sorted(
                    self.audio_dir.glob("*.wav"),
                    key=lambda p: (p.stat().st_mtime_ns, p.name),
                )
                total = sum(p.stat().st_size for p in files)
                while files and total > self.max_audio_bytes:
                    index = next(
                        (i for i, candidate in enumerate(files) if candidate != protected),
                        None,
                    )
                    if index is None:
                        break
                    p = files.pop(index)
                    size = p.stat().st_size
                    p.unlink()
                    total -= size
            except Exception:
                pass

    def add_candidate(self, band, freq, mode, snr, label, pcm=None, metrics=None, **extra):
        path = self._save_audio(pcm, freq) if pcm is not None else None
        entry = {
            "kind": "candidate",
            "id": self._new_id("C"),
            "ts": time.time(),
            "band": band,
            "freq": float(freq),
            "mode": mode,
            "snr": float(snr),
            "label": str(label),
            "wav": path,
            "voice_backend": str((metrics or {}).get("voice_backend", "heuristic")),
            "heuristic_label": str((metrics or {}).get("heuristic_label", label)),
            "vad_probabilities": (metrics or {}).get("vad_probabilities", []),
            "metrics": {
                k: float(v)
                for k, v in (metrics or {}).items()
                if k in (
                    "rms_raw",
                    "rms_voice",
                    "dyn_db",
                    "cv",
                    "active_frac",
                    "flatness",
                    "vad_speech",
                    "vad_voiced_s",
                    "vad_active_s",
                    "vad_mean",
                    "vad_max",
                    "vad_ms",
                )
            },
        }
        entry.update(extra)
        self._append(entry)
        return entry

    def start_hit(
        self, band, freq, mode, snr, label, wav=None, candidate=None,
        voice_backend="heuristic", digital_protocol=None,
    ):
        entry = {
            "kind": "hit",
            "id": self._new_id("H"),
            "ts": time.time(),
            "band": band,
            "freq": float(freq),
            "mode": mode,
            "snr": float(snr),
            "label": str(label),
            "wav": wav,
            "candidate": candidate,
            "voice_backend": str(voice_backend),
            "digital_protocol": digital_protocol,
            "duration": 0.0,
            "ended": False,
        }
        self._append(entry)
        return entry

    def end_hit(self, hit_id, duration):
        if hit_id:
            self._append(
                {
                    "kind": "hit_end",
                    "id": self._new_id("E"),
                    "hit_id": hit_id,
                    "ts": time.time(),
                    "duration": max(0.0, float(duration)),
                }
            )

    def list_history(self, limit=200):
        events = []
        try:
            with self.path.open(errors="ignore") as f:
                for line in f:
                    try:
                        item = json.loads(line)
                        if isinstance(item, dict):
                            events.append(item)
                    except Exception:
                        continue
        except Exception:
            return []
        by_id = {e.get("id"): e for e in events if e.get("kind") == "hit"}
        result = []
        for entry in events:
            if entry.get("kind") == "hit_end":
                hit = by_id.get(entry.get("hit_id"))
                if hit is not None:
                    hit["duration"] = float(entry.get("duration", 0.0))
                    hit["ended"] = True
            else:
                result.append(entry)
        return result[-int(limit) :]

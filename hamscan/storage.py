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
from regions import known_preset_signatures, regional_favorites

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


def import_chirp_csv(path):
    """Read receive frequencies and optional tone metadata from CHIRP CSV."""
    import csv

    rows = []
    with Path(path).expanduser().open(newline="") as f:
        for raw in csv.DictReader(f):
            item = {str(key).strip().lower(): str(value or "").strip() for key, value in raw.items()}
            try:
                freq = float(item.get("frequency", "")) * 1_000_000.0
            except ValueError:
                continue
            name = item.get("name") or f"Channel {item.get('location', '')}".strip()
            source_mode = item.get("mode", "fm").lower()
            mode = {
                "nfm": "fm", "fm": "fm", "wfm": "wfm", "am": "am",
                "usb": "usb", "lsb": "lsb", "dv": "fm", "dn": "fm",
            }.get(source_mode, "fm")
            entry = {"name": name, "freq": freq, "mode": mode}
            tone_mode = item.get("tone", "").lower()
            if tone_mode in ("tone", "tsql") and item.get("rtonefreq"):
                try:
                    frequency = float(item["rtonefreq"])
                    if frequency in (67.0, 69.3) or 67.0 <= frequency <= 254.1:
                        entry["tone"] = {
                            "kind": "ctcss", "frequency": frequency,
                            "summary": f"CTCSS {frequency:.1f} Hz", "source": "chirp",
                        }
                except ValueError:
                    pass
            elif "dtcs" in tone_mode or tone_mode == "dcs":
                code = item.get("dtcscode", "")
                if len(code) == 3 and all(digit in "01234567" for digit in code):
                    polarity = (item.get("dtcspolarity", "N") or "N")[0].upper()
                    if polarity not in ("N", "I"):
                        polarity = "N"
                    entry["tone"] = {
                        "kind": "dcs", "code": code, "polarity": polarity,
                        "summary": f"DCS {code}{polarity}", "source": "chirp",
                    }
            rows.append(entry)
    return rows


class FavoritesStore(JsonStore):
    def __init__(self, root=None):
        super().__init__("favorites.json", root)
        if self.path.exists():
            self.entries = self._normalize(self._read([]))
        else:
            self.entries = self._normalize(regional_favorites())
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
                normalized = {
                    "name": name,
                    "freq": freq,
                    "mode": mode,
                    "priority": bool(item.get("priority", False)),
                    "preset_region": str(item.get("preset_region") or ""),
                }
                if isinstance(item.get("tone"), dict) and item["tone"].get("kind") in ("ctcss", "dcs"):
                    normalized["tone"] = dict(item["tone"])
                out.append(normalized)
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
        return self.replace_all(regional_favorites())

    def install_region_presets(self, region_id):
        """Retire managed regional presets but retain all custom memories.

        Legacy HamScan favorites had no preset marker. Recognize the shipped
        name/frequency/mode triplets once so upgrading does not duplicate them.
        """
        managed = [entry for entry in self.entries if entry.get("preset_region")]
        if managed and all(entry["preset_region"] == region_id for entry in managed):
            return self.entries
        known = known_preset_signatures()
        previous = {}
        for entry in self.entries:
            signature = (entry["name"], int(entry["freq"]), entry["mode"])
            if entry.get("preset_region") or signature in known:
                previous[signature] = bool(entry.get("priority"))
        custom = []
        for entry in self.entries:
            signature = (entry["name"], int(entry["freq"]), entry["mode"])
            if entry.get("preset_region") or signature in known:
                continue
            custom.append(entry)
        presets = regional_favorites(region_id)
        for entry in presets:
            signature = (entry["name"], int(entry["freq"]), entry["mode"])
            if signature in previous:
                entry["priority"] = previous[signature]
        return self.replace_all(custom + presets)

    def add(self, name, freq, mode="fm", tone=None):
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
        if tone is None and previous:
            tone = previous.get("tone")
        if isinstance(tone, dict) and tone.get("kind") in ("ctcss", "dcs"):
            entry["tone"] = dict(tone)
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
        if path.suffix.lower() == ".csv":
            data = import_chirp_csv(path)
        else:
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
        voice_backend="heuristic", digital_protocol=None, tone=None, metadata=None,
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
            "tone": tone,
            "metadata": metadata or {},
            "duration": 0.0,
            "ended": False,
        }
        self._append(entry)
        return entry

    def update_hit_metadata(self, hit_id, metadata):
        if hit_id and metadata:
            self._append({
                "kind": "hit_meta", "id": self._new_id("M"), "hit_id": hit_id,
                "ts": time.time(), "metadata": dict(metadata),
            })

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

    def activity_summary(self, max_events=25000):
        """Aggregate actual monitored hits, not rejected candidate checks."""
        events = []
        try:
            with self.path.open(errors="ignore") as f:
                for line in f:
                    try:
                        item = json.loads(line)
                        if isinstance(item, dict):
                            events.append(item)
                            if len(events) > int(max_events):
                                events.pop(0)
                    except Exception:
                        continue
        except Exception:
            return []
        rows = {}
        hit_keys = {}
        ended = set()
        for event in events:
            kind = event.get("kind")
            if kind == "hit":
                freq = float(event.get("freq", 0.0))
                key = int(round(freq / 500.0)) * 500
                hit_keys[event.get("id")] = key
                row = rows.setdefault(key, {
                    "freq": freq, "band": event.get("band"),
                    "mode": event.get("mode") or "fm", "hit_count": 0,
                    "activity_seconds": 0.0, "last_heard": 0.0,
                })
                row["hit_count"] += 1
                row["last_heard"] = max(row["last_heard"], float(event.get("ts", 0.0)))
                row["band"] = event.get("band") or row["band"]
                row["mode"] = event.get("mode") or row["mode"]
                row["tone"] = event.get("tone") or row.get("tone")
                row["metadata"] = dict(row.get("metadata") or {})
                row["metadata"].update(event.get("metadata") or {})
                row["digital_protocol"] = event.get("digital_protocol") or row.get("digital_protocol")
            elif kind == "hit_meta":
                key = hit_keys.get(event.get("hit_id"))
                if key in rows:
                    metadata = rows[key].setdefault("metadata", {})
                    metadata.update(event.get("metadata") or {})
            elif kind == "hit_end":
                hit_id = event.get("hit_id")
                key = hit_keys.get(hit_id)
                if key in rows and hit_id not in ended:
                    rows[key]["activity_seconds"] += max(0.0, float(event.get("duration", 0.0)))
                    ended.add(hit_id)
        return sorted(rows.values(), key=lambda row: row["last_heard"], reverse=True)

    def export_activity_csv(self, path):
        import csv

        path = Path(path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = self.activity_summary()
        with path.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "frequency_hz", "band", "mode", "hit_count", "activity_seconds",
                "last_heard_unix", "digital_protocol", "tone_or_code", "digital_metadata",
            ])
            for row in rows:
                writer.writerow([
                    int(round(row["freq"])), row.get("band") or "", row.get("mode") or "",
                    row["hit_count"], round(row["activity_seconds"], 3),
                    round(row["last_heard"], 3), row.get("digital_protocol") or "",
                    json.dumps(row.get("tone") or {}, separators=(",", ":")),
                    json.dumps(row.get("metadata") or {}, separators=(",", ":")),
                ])
        return path, len(rows)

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
            elif entry.get("kind") == "hit_meta":
                hit = by_id.get(entry.get("hit_id"))
                merged = hit.setdefault("metadata", {}) if hit is not None else None
                if merged is not None:
                    merged.update(entry.get("metadata") or {})
            else:
                result.append(entry)
        return result[-int(limit) :]

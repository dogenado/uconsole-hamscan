"""Scanner state machine for HamScan (runs in a background thread)."""

import concurrent.futures
import json
import os
import queue
import select
import subprocess
import threading
import time
from collections import OrderedDict
from pathlib import Path

import numpy as np

from audio_sink import AudioSink, ensure_audio_sink
from bands import BAND_BY_ID, BANDS, modes_for_freq
from dsp import classify_audio, float_to_s16_bytes, s16_to_float
from dsd_fme import DsdFme
from rtlsdr import RtlSdr, RtlSdrError, capture_spectrum, chunk_centers, find_candidates
from sdrpp_launch import launch_sdrpp, sdrpp_running
from iq_demod import IQDemodProcess
from storage import ClipWriter, FavoritesStore, HistoryStore, LockoutStore
from tones import detect_subaudible
from vad import VoiceVerifier

AUDIO_SR = 48000
FRAME_BYTES = 1920  # 20 ms of mono s16le
SCAN_SPAN = 2_100_000
USABLE_HALF = 1_050_000
DEFAULT_GAIN_DB = 19.7
DEFAULT_THRESHOLD_DB = 8.0
VERIFY_SECONDS = 1.2
AUTO_RESUME_SECONDS = 8.0
REJECT_SECONDS = 900.0
RETRY_SILENCE_SECONDS = 90.0
RETRY_NOISE_SECONDS = 300.0
RESUME_REJECT_SECONDS = 120.0


def fmt_freq(freq):
    if freq is None:
        return "---.---.---"
    f = int(round(freq))
    mhz, rem = divmod(f, 1_000_000)
    khz, hz = divmod(rem, 1000)
    return f"{mhz:3d}.{khz:03d}.{hz:03d}"


def detect_comb(freq_list, min_lines=4, tol=2800.0, min_s=200_000.0, max_s=3_600_000.0):
    """Find an evenly spaced comb of narrow peaks (internal uConsole spurs)."""
    fs = np.array(sorted(set(int(round(f / 1000.0)) * 1000 for f in freq_list)), dtype=np.float64)
    if len(fs) < min_lines:
        return None
    cands = set()
    n = len(fs)
    for i in range(n):
        for j in range(i + 1, min(n, i + 8)):
            d = fs[j] - fs[i]
            if not (min_s <= d <= max_s * 1.5):
                continue
            for k in range(1, 5):
                s = d / k
                if min_s <= s <= max_s:
                    cands.add(int(round(s / 50.0)) * 50.0)
    best = None
    for S in cands:
        delta = ((fs[None, :] - fs[:, None] + S / 2.0) % S) - S / 2.0
        counts = (np.abs(delta) <= tol).sum(axis=1)
        imax = int(np.argmax(counts))
        cnt = int(counts[imax])
        if cnt < min_lines:
            continue
        members = fs[np.abs(delta[imax]) <= tol]
        span = float(members[-1] - members[0])
        if span < 2.4 * S:
            continue
        score = (cnt, span)
        if best is None or score > best[0]:
            best = (score, float(S), float(fs[imax]), members)
    if best is None:
        return None
    _score, S, anchor, members = best
    # refine spacing/phase with least squares and re-collect
    for _ in range(4):
        ks = np.round((members - members[0]) / S)
        if len(set(ks.tolist())) < 3:
            break
        A = np.vstack([ks, np.ones(len(ks))]).T
        try:
            slope, intercept = np.linalg.lstsq(A, members, rcond=None)[0]
        except Exception:
            break
        if slope <= 0:
            break
        S = float(slope)
        anchor = float(intercept)
        delta = ((fs - anchor + S / 2.0) % S) - S / 2.0
        new_members = fs[np.abs(delta) <= tol]
        if len(new_members) < min_lines:
            break
        members = new_members
    # The search can lock onto a subharmonic grid (e.g. S/3).  Prefer the
    # largest spacing that still accounts for the same lines.
    base_count = len(members)
    for mult in (6, 5, 4, 3, 2):
        S2 = S * mult
        if S2 > max_s:
            continue
        delta = ((fs - anchor + S2 / 2.0) % S2) - S2 / 2.0
        m2 = fs[np.abs(delta) <= tol]
        if len(m2) >= max(min_lines, int(0.9 * base_count)):
            S = S2
            members = m2
            break
    return anchor, S, tol, [float(x) for x in members]


class ScannerEngine:
    def __init__(self, event_queue, state_file=None, dwell=0.16, gain_db=DEFAULT_GAIN_DB):
        self.q = event_queue
        self.dwell = float(dwell)
        self.gain_db = float(gain_db)
        self._active_gain_db = None
        self._demod_gain_db = self.gain_db
        self.band_profiles = {}
        self.ppm = 0
        self.threshold_db = DEFAULT_THRESHOLD_DB
        self.auto_resume = True
        self.auto_resume_secs = AUTO_RESUME_SECONDS
        self.stop_on_digital = False
        self.live_audio = True
        self.fast_demod = True
        self.record_audio = True
        self.volume = 0.8
        self.squelch = 0.0
        self.priority_enabled = True
        self.priority_interval = 10
        self._manual_request = None
        self._current_channel = None
        self._previous_channel = None

        self._lock = threading.RLock()
        self._log_file = Path.home() / ".config" / "hamscan" / "hamscan.log"
        self._pass_checks = 0
        self._pass_chunks = 0
        self.enabled = set(b["id"] for b in BANDS if b.get("default") and not b.get("hidden"))
        self.scanning = threading.Event()
        self.running = True
        self.resume_evt = threading.Event()
        self.sdrpp_evt = threading.Event()
        self._retune_delta = 0
        self._current_proc = None
        self._dev = None
        self.audio = AudioSink(self._log)
        # One background classifier keeps VAD inference off the real-time
        # listening/playback thread without allowing work to pile up.
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="hamscan-vad"
        )
        self.voice = VoiceVerifier()
        self.digital = DsdFme(
            enabled=self.stop_on_digital,
            log=self._log,
            should_cancel=lambda: not self.running or not self.scanning.is_set(),
        )
        self.history = HistoryStore()
        self.favorites = FavoritesStore()
        self.lockouts = LockoutStore()
        self._sdrpp_proc = None
        self._pending_sdrpp = None
        self._reject_counts = {}
        self._permanent_keys = set()
        self._reject = {}
        self._load_lockouts()
        self.comb_params = None
        self.comb_checked = False
        self._comb_file = Path.home() / ".config" / "hamscan" / "spurs.json"
        self._load_comb()
        self.pass_num = 0

        self.status = {
            "state": "idle",
            "message": "Choose bands, then press Start Scan.",
            "band": None,
            "freq": None,
            "chunk_lo": None,
            "chunk_hi": None,
            "mode": None,
            "snr": None,
            "label": None,
            "pass_num": 0,
            "level": 0.0,
            "voice_age": None,
            "spectrum": None,
            "enabled_bands": sorted(self.enabled),
            "spur_count": len(self.comb_params[3]) if self.comb_params else 0,
        }
        self.thread = threading.Thread(target=self._run, name="hamscan-engine", daemon=True)
        self.thread.start()

    def _load_comb(self):
        try:
            if self._comb_file.exists():
                d = json.loads(self._comb_file.read_text())
                if time.time() - float(d.get("ts", 0)) < 14 * 86400 and float(d.get("spacing", 0)) > 0:
                    self.comb_params = (
                        float(d["anchor"]),
                        float(d["spacing"]),
                        float(d.get("tol", 2800.0)),
                        [float(x) for x in d.get("members", [])],
                    )
                    self.comb_checked = True
        except Exception:
            self.comb_params = None

    def _save_comb(self):
        if not self.comb_params:
            return
        try:
            anchor, S, tol, members = self.comb_params
            self._comb_file.parent.mkdir(parents=True, exist_ok=True)
            self._comb_file.write_text(
                json.dumps(
                    {
                        "anchor": anchor,
                        "spacing": S,
                        "tol": tol,
                        "members": members,
                        "ts": time.time(),
                    },
                    indent=2,
                )
            )
        except Exception:
            pass

    # ---------------- public controls ----------------

    def _log(self, msg, quiet=False):
        line = time.strftime("%H:%M:%S ") + str(msg)
        try:
            self._log_file.parent.mkdir(parents=True, exist_ok=True)
            if self._log_file.exists() and self._log_file.stat().st_size > 1_500_000:
                tail = self._log_file.read_text(errors="ignore").splitlines()[-500:]
                self._log_file.write_text("\n".join(tail) + "\n")
            with open(self._log_file, "a") as f:
                f.write(time.strftime("%Y-%m-%d ") + line + "\n")
        except Exception:
            pass
        if not quiet:
            self.q.put(("log", line))

    def _emit(self, **kw):
        with self._lock:
            self.status.update(kw)
            snap = dict(self.status)
            if isinstance(snap.get("spectrum"), dict):
                snap["spectrum"] = dict(snap["spectrum"])
            snap["enabled_bands"] = list(snap.get("enabled_bands", []))
        self.q.put(("status", snap))

    def set_bands(self, enabled_ids):
        with self._lock:
            old = set(self.enabled)
            self.enabled = set(enabled_ids)
            bands = sorted(self.enabled)
            if bands != sorted(old) and self.comb_params is None:
                self.comb_checked = False
        self._emit(enabled_bands=bands)

    def start_scan(self):
        with self._lock:
            if not self.enabled:
                self._emit(state="idle", message="Select at least one band first.")
                return
            self.pass_num = 0
            self._pass_checks = 0
            self._pass_chunks = 0
            self.resume_evt.clear()
            self.sdrpp_evt.clear()
            self.scanning.set()
            bands = ", ".join(b["id"] for b in BANDS if b["id"] in self.enabled)
            n_chunks = len(self._build_plan())
        self._log(
            f"Starting scan: bands=[{bands}] threshold={self.threshold_db:.1f} dB "
            f"gain={self.gain_db:.1f} dB ppm={self.ppm} chunks/pass={n_chunks} "
            f"live_audio={'ON' if self.live_audio else 'OFF'}"
        )

    def stop_scan(self):
        self.scanning.clear()
        self.resume_evt.set()
        self.sdrpp_evt.clear()
        self._kill_current_proc()
        self.audio.stop()
        # Stop -> Start retries timed failures promptly, but explicit permanent
        # lockouts survive so the same known bad channel is not reacquired.
        with self._lock:
            self._reject = {k: float("inf") for k in self._permanent_keys}
            self._reject_counts.clear()
            self._manual_request = None
        self._emit(state="idle", message="Stopped. Press Start Scan to scan again.", level=0.0)

    def resume_scan(self):
        self.resume_evt.set()

    def skip_signal(self):
        self.resume_evt.set()

    def open_in_sdrpp(self):
        self.sdrpp_evt.set()

    def close_sdrpp(self):
        p = self._sdrpp_proc
        if p and p.poll() is None:
            try:
                p.terminate()
                try:
                    p.wait(timeout=2.0)
                except Exception:
                    p.kill()
            except Exception:
                pass

    def set_threshold(self, value):
        with self._lock:
            self.threshold_db = float(value)

    def set_auto_resume(self, enabled, seconds=None):
        with self._lock:
            self.auto_resume = bool(enabled)
            if seconds is not None:
                self.auto_resume_secs = float(seconds)

    def set_stop_on_digital(self, enabled):
        with self._lock:
            self.stop_on_digital = bool(enabled)
        self.digital.set_enabled(enabled)
        if enabled:
            self._log(
                "Digital detection: DSD-FME frame sync and decoded audio"
                if self.digital.available
                else "DSD-FME unavailable; digital fallback is audio-shape only (no decoded audio)"
            )

    def digital_info(self):
        return self.digital.info()

    def set_live_audio(self, enabled):
        with self._lock:
            self.live_audio = bool(enabled)
        self._log(f"Live audio while scanning: {'ON' if enabled else 'OFF'}")

    def vad_info(self):
        return self.voice.info()

    def set_vad_enabled(self, enabled):
        self.voice.set_enabled(enabled)
        info = self.voice.info()
        if info["backend"] == "silero-vad":
            self._log(f"Voice detector: Silero VAD, threshold {info['threshold']:.2f}")
        else:
            self._log("Voice detector: heuristic (Silero VAD disabled or unavailable)")

    def set_vad_threshold(self, threshold):
        self.voice.set_threshold(threshold)

    def set_band_profiles(self, profiles):
        """Set validated per-band overrides; unspecified entries use globals."""
        clean = {}
        for bid, values in (profiles or {}).items():
            if bid not in BAND_BY_ID or not isinstance(values, dict):
                continue
            item = {}
            try:
                if values.get("threshold_db") is not None:
                    item["threshold_db"] = max(5.0, min(20.0, float(values["threshold_db"])))
                if values.get("gain_db") is not None:
                    item["gain_db"] = max(0.0, min(49.6, float(values["gain_db"])))
            except (TypeError, ValueError):
                continue
            if item:
                clean[bid] = item
        with self._lock:
            self.band_profiles = clean
        self._log(f"Band profiles updated: {clean or 'global defaults'}")

    def set_priority_enabled(self, enabled):
        with self._lock:
            self.priority_enabled = bool(enabled)

    def set_priority_interval(self, chunks):
        with self._lock:
            self.priority_interval = int(max(2, min(40, round(float(chunks)))))

    def set_squelch(self, level):
        with self._lock:
            self.squelch = max(0.0, min(0.25, float(level)))

    def set_fast_demod(self, enabled):
        with self._lock:
            self.fast_demod = bool(enabled)
        if not enabled and not self.scanning.is_set():
            self._close_dev()
        self._log(
            "Fast I/Q demodulation enabled."
            if enabled
            else "Using rtl_fm for candidate verification/listening."
        )

    def set_record_audio(self, enabled):
        with self._lock:
            self.record_audio = bool(enabled)

    def add_favorite(self, name, freq, mode="fm", tone=None):
        with self._lock:
            entry = self.favorites.add(name, freq, mode, tone=tone)
        self._log(f"Saved favorite: {entry['name']} at {fmt_freq(freq)} MHz ({mode.upper()})")
        return entry

    def replace_favorites(self, entries):
        with self._lock:
            result = self.favorites.replace_all(entries)
        return result

    def restore_favorite_defaults(self):
        with self._lock:
            self.favorites.restore_defaults()
        self._log("Restored regional favorite-channel defaults.")

    def install_region_presets(self, region_id):
        """Change regional presets without deleting user-created memories."""
        with self._lock:
            result = self.favorites.install_region_presets(region_id)
        self._log(f"Regional channel presets: {region_id}; custom Favorites preserved")
        return result

    def lockout_frequency(self, freq, label="manual lockout"):
        freq = float(freq)
        with self._lock:
            entry = self.lockouts.add(freq, label)
            key = int(round(freq / 500.0)) * 500
            self._permanent_keys.add(key)
            self._reject[key] = float("inf")
        self._log(f"Locked out {fmt_freq(freq)} MHz: {label}")
        return entry

    def clear_rejects(self, include_permanent=False):
        with self._lock:
            self._reject_counts.clear()
            if include_permanent:
                self.lockouts.clear()
                self._permanent_keys.clear()
            self._reject = {k: float("inf") for k in self._permanent_keys}
        self._log(
            "Cleared all timed and permanent lockouts."
            if include_permanent
            else "Cleared timed skip cache (permanent lockouts kept)."
        )

    def set_ppm(self, value):
        value = int(max(-100, min(100, round(float(value)))))
        with self._lock:
            changed = value != self.ppm
            self.ppm = value
        if changed:
            if not self.scanning.is_set():
                self._close_dev()
            self._log(f"Frequency correction set to {value:+d} ppm")

    def set_volume(self, value):
        with self._lock:
            self.volume = max(0.0, min(1.5, float(value)))

    def start_manual(self, freq, mode="fm"):
        freq = float(freq)
        mode = str(mode).lower()
        if not 24_000_000 <= freq <= 1_766_000_000:
            raise ValueError("Frequency is outside the R820T2 tuning range")
        if mode not in ("fm", "wfm", "am", "usb", "lsb"):
            raise ValueError("Mode must be FM, WFM, AM, USB, or LSB")
        with self._lock:
            self._manual_request = (freq, mode)
            self.scanning.set()
            self.resume_evt.set()
            self.sdrpp_evt.clear()
        self._kill_current_proc()
        self._emit(
            state="checking",
            band="Manual",
            freq=freq,
            mode=mode,
            snr=None,
            level=0.0,
            message=f"Tuning {fmt_freq(freq)} MHz ({mode.upper()}) - manual monitor",
        )
        self._log(f"Manual monitor: {fmt_freq(freq)} MHz ({mode.upper()})")

    def previous_channel(self):
        with self._lock:
            previous = self._previous_channel
        if previous is None:
            self._log("No previous channel yet.")
            return False
        freq, mode = previous
        self.start_manual(freq, mode)
        return True

    def _monitor_audio(self, x):
        """Scale playback only; squelch/volume never affect classification."""
        if self.squelch > 0.0 and len(x):
            rms = float(np.sqrt(np.mean(x * x)))
            if rms < self.squelch:
                return np.zeros_like(x)
        return x * self.volume if self.volume != 1.0 else x

    def retune(self, delta_hz):
        with self._lock:
            self._retune_delta += int(delta_hz)

    def shutdown(self):
        self.running = False
        self.scanning.clear()
        self.resume_evt.set()
        self.sdrpp_evt.clear()
        self._kill_current_proc()
        # Let the worker leave capture_spectrum before closing the USB device;
        # closing librtlsdr from another thread mid-read aborts libusb.
        try:
            self.thread.join(timeout=3.0)
        except Exception:
            pass
        self.audio.stop()
        self._close_dev()
        self._executor.shutdown(wait=False, cancel_futures=True)

    # ---------------- low level helpers ----------------

    def _kill_current_proc(self):
        with self._lock:
            p = self._current_proc
        if p:
            self._stop_proc(p)

    def _stop_proc(self, proc):
        if not proc:
            return
        with self._lock:
            if self._current_proc is proc:
                self._current_proc = None
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    proc.kill()
                    proc.wait(timeout=0.5)
        except Exception:
            pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        close = getattr(proc, "close", None)
        if close:
            try:
                close()
            except Exception:
                pass

    def _ensure_dev(self):
        if self._dev is None:
            self._dev = RtlSdr(
                index=0,
                rate=2_400_000,
                ppm=self.ppm,
                gain_db=self.gain_db,
                auto_gain=False,
            )
            self._active_gain_db = self.gain_db

    def _close_dev(self):
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:
                pass
            self._dev = None
            self._active_gain_db = None

    def _apply_band_profile(self, band):
        """Return this band's threshold and apply chunk-safe tuner gain."""
        bid = "favorites" if band["id"] == "priority" else band["id"]
        profile = self.band_profiles.get(bid, {})
        try:
            gain = float(profile.get("gain_db", self.gain_db))
        except (TypeError, ValueError):
            gain = self.gain_db
        try:
            threshold = max(5.0, min(20.0, float(profile.get("threshold_db", self.threshold_db))))
        except (TypeError, ValueError):
            threshold = self.threshold_db
        self._ensure_dev()
        if self._dev is not None and self._active_gain_db != gain:
            self._dev.set_gain(auto=False, gain_db=gain)
            self._active_gain_db = gain
        # rtl_fm opens a new receiver, so it needs this profile explicitly;
        # the in-process path already uses the latest active tuner gain.
        self._demod_gain_db = gain
        return threshold

    def _freq_key(self, freq):
        return int(round(freq / 500.0)) * 500

    def _load_lockouts(self):
        with self._lock:
            for item in self.lockouts.entries:
                key = self._freq_key(item["freq"])
                self._permanent_keys.add(key)
                self._reject[key] = float("inf")

    def _is_rejected(self, freq):
        now = time.time()
        with self._lock:
            for f, until in list(self._reject.items()):
                if until <= now:
                    self._reject.pop(f, None)
            for f, until in self._reject.items():
                if until > now and abs(freq - f) <= 4500.0:
                    return True
        return False

    def _reject_freq(self, freq, ttl=None, reason=None):
        """Adaptive retry backoff: silence is transient, stable noise is not.

        ``ttl`` is an explicit override used after a listened signal ends.
        Consecutive failures at the same channel back off exponentially up to
        the normal 15-minute ceiling instead of suppressing every intermittent
        signal for the same fixed interval.
        """
        key = self._freq_key(freq)
        now = time.time()
        if ttl is None:
            text = str(reason or "").lower()
            if "short audio" in text or "no audio" in text:
                base = 45.0
            elif "silence" in text or "not confirmed" in text:
                base = RETRY_SILENCE_SECONDS
            elif "noise" in text:
                base = RETRY_NOISE_SECONDS
            else:
                base = REJECT_SECONDS
            with self._lock:
                count = self._reject_counts.get(key, 0) + 1
                self._reject_counts[key] = count
            ttl = min(REJECT_SECONDS, base * (2.0 ** min(count - 1, 6)))
        with self._lock:
            if key not in self._permanent_keys:
                self._reject[key] = now + float(ttl)

    def _is_comb_spur(self, freq, width):
        if width >= 10_000 or not self.comb_params:
            return False
        anchor, S, tol, _members = self.comb_params
        d = ((freq - anchor + S / 2.0) % S) - S / 2.0
        return abs(d) <= max(tol, 5000.0)

    def _build_plan(self):
        with self._lock:
            ids = [b["id"] for b in BANDS if b["id"] in self.enabled]
        plan = []
        for bid in ids:
            band = BAND_BY_ID[bid]
            channels = band.get("channels")
            if channels:
                # discrete emergency/service channels: one tune per channel
                for cf, _modes in channels:
                    plan.append((band, float(cf), float(cf) - 15_000.0, float(cf) + 15_000.0))
                continue
            for center in chunk_centers(band["start"], band["stop"], span=SCAN_SPAN, overlap=60_000):
                lo = max(band["start"], center - USABLE_HALF)
                hi = min(band["stop"], center + USABLE_HALF)
                plan.append((band, center, lo, hi))

        if self.priority_enabled:
            priority = [e for e in self.favorites.entries if e.get("priority")]
            if priority:
                pband = dict(BAND_BY_ID["favorites"])
                pband["id"] = "priority"
                pband["name"] = "Priority"
                pband["summary"] = f"{len(priority)} priority channel(s)"
                pband["channels"] = [(float(e["freq"]), [e["mode"]]) for e in priority]
                slots = [
                    (pband, float(e["freq"]), float(e["freq"]) - 15_000.0, float(e["freq"]) + 15_000.0)
                    for e in priority
                ]
                if not plan:
                    return slots
                # Inject at the configured ordinary-chunk interval (longer
                # gaps are possible while candidates are being verified).
                # A final injection also runs on a short final interval so
                # small/favorites-only scans still check priorities.
                out = []
                for i, chunk in enumerate(plan):
                    out.append(chunk)
                    if (i + 1) % self.priority_interval == 0:
                        out.extend(slots)
                if len(plan) % self.priority_interval:
                    out.extend(slots)
                return out
        return plan

    def _modes_for_candidate(self, band, freq, width):
        modes = modes_for_freq(band, freq)
        if width >= 10_000:
            pref = [m for m in modes if m in ("fm", "am", "wfm")] or modes
        else:
            # Respect the band-plan order: FM-first in FM sub-bands,
            # USB/LSB-first in weak-signal SSB sub-bands.
            pref = list(modes)
        seen = []
        for m in pref:
            if m not in seen:
                seen.append(m)
        return seen[:2]

    def _tune_freq(self, freq, mode):
        if mode == "usb":
            return freq - 1200.0
        if mode == "lsb":
            return freq + 1200.0
        return freq

    def _start_rtl_fm(self, tune_hz, mode):
        if self.fast_demod:
            try:
                self._ensure_dev()
                proc = IQDemodProcess(self._dev, tune_hz, mode)
                with self._lock:
                    self._current_proc = proc
                return proc
            except Exception as exc:
                self._log(f"Fast I/Q demodulator could not start: {exc}; trying rtl_fm.")
                self.fast_demod = False
                self._close_dev()
        else:
            # A normal rtl_fm child needs exclusive access to the receiver.
            self._close_dev()
        cmd = [
            "rtl_fm",
            "-f",
            str(int(round(tune_hz))),
            "-M",
            mode,
            "-s",
            "200000",
            "-r",
            str(AUDIO_SR),
            "-g",
            str(self._demod_gain_db),
        ]
        if self.ppm:
            cmd += ["-p", str(self.ppm)]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except Exception as exc:
            self._log(f"Could not start rtl_fm: {exc}")
            return None
        with self._lock:
            self._current_proc = proc
        return proc

    def _play_audio_bytes(self, raw):
        if not raw:
            return
        self.audio.write(float_to_s16_bytes(self._monitor_audio(s16_to_float(raw))))

    def _classify(self, audio, sr=AUDIO_SR):
        if getattr(self, "voice", None) is not None:
            return self.voice.classify(audio, sr)
        return classify_audio(audio, sr)

    def _read_audio(self, proc, seconds, timeout=None, play=False):
        target = int(AUDIO_SR * 2 * seconds)
        if timeout is None:
            timeout = seconds + 3.0
        buf = bytearray()
        fd = proc.stdout.fileno()
        deadline = time.time() + timeout
        while len(buf) < target and self.running and self.scanning.is_set():
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            try:
                r, _, _ = select.select([fd], [], [], min(0.2, remaining))
            except Exception:
                break
            if not r:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(fd, min(8192, target - len(buf)))
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            if play:
                self._play_audio_bytes(chunk)
        return bytes(buf)

    # ---------------- main worker ----------------

    def _run(self):
        while self.running:
            try:
                self._run_once()
            except Exception as exc:
                self._log(f"Engine error: {exc}")
                self._emit(state="error", message=f"Engine error: {exc}")
                self._close_dev()
                time.sleep(1.0)

    def _run_once(self):
        # monitor SDR++ Brown if we launched it
        if self._sdrpp_proc is not None:
            if self._sdrpp_proc.poll() is None:
                time.sleep(0.2)
                return
            self._sdrpp_proc = None
            self._log("SDR++ Brown closed.")
            if self.scanning.is_set():
                self._emit(state="scanning", message="Resuming scan...", level=0.0)
            else:
                self._emit(state="idle", message="Ready. Press Start Scan.", level=0.0)
            return
        if self._manual_request and self.scanning.is_set():
            with self._lock:
                request = self._manual_request
                self._manual_request = None
            if request:
                # The resume flag interrupted the previous listener. It must
                # not immediately abort the newly dispatched manual listener.
                self.resume_evt.clear()
                freq, mode = request
                # Manual monitor has no band override; do not inherit the
                # previously scanned band's verification gain. In rtl_fm
                # fallback mode the SDR must stay closed until child startup.
                if self.fast_demod:
                    self._apply_band_profile({"id": "manual"})
                else:
                    self._demod_gain_db = self.gain_db
                    self._close_dev()
                proc = self._start_rtl_fm(freq, mode)
                if proc is None:
                    self.scanning.clear()
                    self._emit(state="error", message="Could not open the demodulator for manual monitor.")
                    return
                band = {"id": "manual", "name": "Manual", "summary": "manual monitor"}
                self._listen_loop(
                    proc,
                    band,
                    freq,
                    0.0,
                    mode,
                    freq,
                    "manual",
                    {"rms_raw": 0.0},
                    manual=True,
                )
            return

        if not self.scanning.is_set():
            # Do not hold the dongle while idle: SDR++ Brown or another SDR
            # application should be able to open it after Stop Scan.
            self._close_dev()
            if self.status.get("state") != "idle":
                self._emit(state="idle", message="Ready. Press Start Scan.", level=0.0)
            time.sleep(0.05)
            return
        plan = self._build_plan()
        if not plan:
            self._log("No bands selected - pick at least one band.")
            self.scanning.clear()
            self._emit(state="idle", message="Select at least one band first.", spectrum=None)
            return

        narrow_pool = {}
        planned_bands = {band["id"]: band for band, _center, _lo, _hi in plan}
        restart_loop = False
        self._pass_chunks = 0
        self._pass_checks = 0
        for band, center, lo, hi in plan:
            if not self.scanning.is_set() or not self.running:
                break
            self._pass_chunks += 1
            # capture one chunk
            try:
                threshold_for_chunk = self._apply_band_profile(band)
                freqs, psd, _meta = capture_spectrum(self._dev, center, dwell=self.dwell)
            except RtlSdrError as exc:
                self._handle_device_error(exc)
                restart_loop = True
                break
            except Exception as exc:
                self._log(f"SDR capture error: {exc}")
                self._close_dev()
                time.sleep(0.5)
                restart_loop = True
                break
            cands, noise_db = find_candidates(
                freqs, psd, lo, hi, threshold_db=threshold_for_chunk, max_candidates=4
            )
            self._emit_scan_chunk(band, center, lo, hi, freqs, psd, noise_db, cands)
            for fc, snr, width in cands:
                if not self.scanning.is_set() or not self.running:
                    break
                if self._is_rejected(fc) or self._is_comb_spur(fc, width):
                    continue
                if width < 10_000 and not self.comb_checked:
                    pool = narrow_pool.setdefault(band["id"], {})
                    key = int(round(fc / 1000.0))
                    if key not in pool or pool[key][1] < snr:
                        pool[key] = (fc, snr, width)
                    continue
                result = self._verify_and_listen(band, fc, snr, width)
                if result == "sdrpp" or result == "stopped" or not self.scanning.is_set():
                    restart_loop = True
                    break
            if restart_loop:
                break

        if restart_loop:
            if self._pending_sdrpp:
                self._launch_pending_sdrpp()
            return
        if not self.scanning.is_set() or not self.running:
            self._close_dev()
            return

        # process narrow candidates collected during the first pass
        if self.scanning.is_set():
            pool_list = []
            for bid, pool in narrow_pool.items():
                for fc, snr, width in pool.values():
                    # Priority is a synthetic runtime band, not a static
                    # BAND_BY_ID entry; retain its actual channel-plan object.
                    pool_list.append((planned_bands[bid], fc, snr, width))
            if pool_list and not self.comb_checked:
                comb = detect_comb([
                    x[1] for x in pool_list
                    if x[2] >= float(
                        self.band_profiles.get(
                            "favorites" if x[0]["id"] == "priority" else x[0]["id"], {}
                        ).get("threshold_db", self.threshold_db)
                    ) + 0.5
                ])
                if comb:
                    anchor, S, tol, members = comb
                    self.comb_params = (anchor, S, tol, members)
                    self._log(
                        f"Found internal spur comb: {len(members)} narrow lines, "
                        f"{S/1e3:.1f} kHz spacing - ignoring them."
                    )
                    self._emit(spur_count=len(members))
                    self._save_comb()
                self.comb_checked = True
            for band, fc, snr, width in pool_list:
                if not self.scanning.is_set() or not self.running:
                    break
                if self._is_rejected(fc) or self._is_comb_spur(fc, width):
                    continue
                result = self._verify_and_listen(band, fc, snr, width)
                if result == "sdrpp" or result == "stopped" or not self.scanning.is_set():
                    restart_loop = True
                    break
            if restart_loop:
                if self._pending_sdrpp:
                    self._launch_pending_sdrpp()
                return
        if not self.scanning.is_set() or not self.running:
            self._close_dev()
            return

        self.pass_num += 1
        self._log(
            f"Pass {self.pass_num} complete: {self._pass_chunks} chunks, "
            f"{self._pass_checks} candidate(s) checked, {len(self._reject)} skipped"
        )
        self._emit(pass_num=self.pass_num)

    def _handle_device_error(self, exc):
        msg = str(exc)
        self._log(msg)
        self._close_dev()
        self._emit(state="error", message=msg)
        time.sleep(2.0)
        if self.scanning.is_set():
            self._emit(state="scanning", message="Retrying RTL-SDR...")

    def _launch_pending_sdrpp(self):
        freq, mode = self._pending_sdrpp
        self._pending_sdrpp = None
        self._close_dev()
        self._emit(
            state="sdrpp",
            message=f"Opening SDR++ Brown at {fmt_freq(freq)} MHz ({mode.upper()})...",
            freq=freq,
            mode=mode,
            level=0.0,
        )
        proc = launch_sdrpp(freq, mode, ppm=self.ppm, log=self._log)
        if proc is None:
            if self.scanning.is_set():
                self._emit(state="scanning", message="SDR++ failed to start; continuing scan.")
            else:
                self._emit(state="idle", message="SDR++ failed to start.")
        else:
            self._sdrpp_proc = proc
            self._emit(
                state="sdrpp",
                message=f"SDR++ Brown open at {fmt_freq(freq)} MHz ({mode.upper()}). Close it to resume scanning.",
            )

    def _emit_scan_chunk(self, band, center, lo, hi, freqs, psd, noise_db, cands):
        floor = 10.0 ** (noise_db / 10.0)
        # Keep the strongest bin in each display column. Simple decimation
        # throws away almost every FFT bin and can make a narrow real signal
        # invisible even when it is marked as a candidate.
        step = max(1, int(np.ceil(len(psd) / 150.0)))
        p = np.maximum.reduceat(psd, np.arange(0, len(psd), step))
        vals = np.clip(10.0 * np.log10(np.maximum(p, 1e-30) / max(floor, 1e-30)), -5.0, 45.0)
        peaks = [(float(f), float(s)) for f, s, _w in cands]
        self._emit(
            state="scanning",
            manual=False,
            band=band["name"],
            freq=center,
            mode=None,
            snr=None,
            label=None,
            chunk_lo=lo,
            chunk_hi=hi,
            pass_num=self.pass_num + 1,
            spectrum={
                "center": float(center),
                "lo": float(freqs[0]),
                "hi": float(freqs[-1]),
                "vals": [round(float(v), 1) for v in vals],
                "peaks": peaks,
            },
            message=f"Scanning {band['name']} band ({band['summary']}) - {fmt_freq(center)} MHz  ·  pass {self.pass_num + 1}",
        )

    def _record_candidate(self, band, freq, mode, snr, label, pcm, metrics, **extra):
        if not self.history:
            return None
        try:
            if metrics.get("tone") is not None:
                extra.setdefault("tone", metrics["tone"])
            return self.history.add_candidate(
                band["name"],
                float(freq),
                mode,
                snr,
                label,
                pcm=pcm if self.record_audio else None,
                metrics=metrics,
                **extra,
            )
        except Exception:
            return None

    def _probe_digital(self, pcm, forced=False):
        if not self.stop_on_digital or not self.digital.available:
            return None
        result = self.digital.probe(pcm, timeout=8.0)
        if result and result.get("protocol"):
            return result
        if forced and self.running and self.scanning.is_set():
            return self.digital.probe_forced(pcm, timeout=8.0)
        return result

    def _start_decoded_listening(
        self, proc, band, freq, snr, mode, tune_hz, pcm, metrics, protocol, probe
    ):
        """Hand a synchronized channel from analog demodulation to DSD-FME."""
        self._stop_proc(proc)
        self._close_dev()
        label = f"{protocol} digital"
        digital_metrics = dict(metrics)
        digital_metrics["voice_backend"] = "dsd-fme"
        try:
            decoded = self.digital.start_monitor(
                tune_hz, gain_db=self._demod_gain_db, ppm=self.ppm, protocol=protocol
            )
            with self._lock:
                self._current_proc = decoded
        except Exception as exc:
            self._log(f"DSD-FME could not start decoded monitoring: {exc}")
            self._record_candidate(
                band, tune_hz, mode, snr, f"{label}; decoder start failed", pcm,
                digital_metrics, digital_backend="dsd-fme", digital_protocol=protocol
            )
            self._reject_freq(freq, reason="decoder start failed")
            if self.live_audio:
                self.audio.stop()
            if self.scanning.is_set():
                self._emit(state="scanning", message=f"DSD-FME start failed; continuing scan: {exc}")
            return "failed"
        event = self._record_candidate(
            band, tune_hz, mode, snr, f"{label} (frame sync confirmed)", pcm,
            digital_metrics, digital_backend="dsd-fme", digital_protocol=protocol
        )
        self._log(f"DSD-FME confirmed {protocol} synchronization at {fmt_freq(tune_hz)} MHz")
        return self._listen_loop(
            decoded, band, freq, snr, mode, tune_hz, label, digital_metrics,
            history_event=event, digital_protocol=protocol,
        )

    def _verify_and_listen(self, band, freq, snr, width):
        modes = self._modes_for_candidate(band, freq, width)
        self._pass_checks += 1
        if not self.fast_demod:
            self._close_dev()
        last_label = "no audio"
        if self.live_audio:
            self.audio.start()
        for mode in modes:
            if not self.scanning.is_set() or not self.running:
                return "stopped"
            tune_hz = self._tune_freq(freq, mode)
            self._emit(
                state="checking",
                band=band["name"],
                freq=tune_hz,
                mode=mode,
                snr=snr,
                label=None,
                voice_age=None,
                message=f"Checking {fmt_freq(freq)} MHz ({mode.upper()}) - {snr:.1f} dB"
                + ("  ·  live audio" if self.live_audio else ""),
            )
            proc = self._start_rtl_fm(tune_hz, mode)
            if proc is None:
                continue
            audio = self._read_audio(proc, VERIFY_SECONDS, play=self.live_audio)
            if not self.running or not self.scanning.is_set() or getattr(self, "_manual_request", None):
                self._stop_proc(proc)
                return "stopped"
            if getattr(proc, "error", None):
                self._log(
                    f"Fast I/Q demodulation failed ({proc.error}); "
                    "falling back to rtl_fm for subsequent checks."
                )
                self.fast_demod = False
                self._stop_proc(proc)
                self._close_dev()
                continue
            if len(audio) < int(AUDIO_SR * 2 * VERIFY_SECONDS * 0.7):
                self._stop_proc(proc)
                continue
            x = s16_to_float(audio)
            label, metrics = self._classify(x)
            last_label = label
            history_pcm = audio
            history_metrics = metrics
            digital_probe = self._probe_digital(audio)
            if digital_probe and digital_probe.get("protocol"):
                return self._start_decoded_listening(
                    proc, band, freq, snr, mode, tune_hz, audio, metrics,
                    digital_probe["protocol"], digital_probe,
                )
            accepts_first = label == "voice" or (label == "digital" and self.stop_on_digital)
            if accepts_first:
                # A single burst/noise transient can look voice-like for one
                # 1.2 s window. Confirm on another window, and also classify
                # both windows together so a natural speech pause does not
                # discard a real signal. Digital-looking audio gets a longer
                # auto probe and forced probes for modes outside auto-detect.
                self._emit(message=f"Confirming {fmt_freq(freq)} MHz ({mode.upper()})...")
                confirm_raw = self._read_audio(proc, VERIFY_SECONDS, play=self.live_audio)
                if not self.running or not self.scanning.is_set() or getattr(self, "_manual_request", None):
                    self._stop_proc(proc)
                    return "stopped"
                if len(confirm_raw) >= int(AUDIO_SR * 2 * VERIFY_SECONDS * 0.7):
                    confirm_x = s16_to_float(confirm_raw)
                    confirm_label, confirm_metrics = self._classify(confirm_x)
                    combined_label, combined_metrics = self._classify(
                        np.concatenate([x, confirm_x])
                    )
                    history_pcm = audio + confirm_raw
                    if label == "digital" and self.digital.available:
                        digital_probe = self._probe_digital(history_pcm, forced=True)
                        if digital_probe and digital_probe.get("protocol"):
                            return self._start_decoded_listening(
                                proc, band, freq, snr, mode, tune_hz, history_pcm,
                                combined_metrics, digital_probe["protocol"], digital_probe,
                            )
                    # DSD-FME is authoritative for digital when installed.
                    # Without it, retain the pre-existing shape-only fallback.
                    heuristic_digital_ok = not self.digital.available
                    accepts_confirm = confirm_label == "voice" or (
                        confirm_label == "digital" and self.stop_on_digital and heuristic_digital_ok
                    )
                    accepts_combined = combined_label == "voice" or (
                        combined_label == "digital" and self.stop_on_digital and heuristic_digital_ok
                    )
                    history_metrics = confirm_metrics if accepts_confirm else combined_metrics
                    if accepts_confirm or accepts_combined:
                        if mode == "fm" and (
                            confirm_label == "voice" or combined_label == "voice"
                        ):
                            # Tone/Code identity is metadata only. It never
                            # overrides VAD or opens audio on a silent carrier.
                            history_metrics = dict(history_metrics)
                            tone = detect_subaudible(s16_to_float(history_pcm))
                            if tone:
                                history_metrics["tone"] = tone
                        event = self._record_candidate(
                            band, tune_hz, mode, snr, f"{label} (confirmed)",
                            history_pcm, history_metrics,
                        )
                        return self._listen_loop(
                            proc, band, freq, snr, mode, tune_hz, label,
                            history_metrics, history_event=event,
                        )
                    if label == "digital" and self.digital.available:
                        last_label = "digital-like audio; no decoder frame sync"
                    else:
                        last_label = f"{label} not confirmed ({confirm_label}/{combined_label})"
                else:
                    last_label = f"{label} not confirmed (short audio)"
            extra = {}
            if self.stop_on_digital:
                extra["digital_backend"] = "dsd-fme" if self.digital.available else "heuristic-fallback"
            self._record_candidate(
                band, tune_hz, mode, snr, last_label, history_pcm, history_metrics, **extra
            )
            self._stop_proc(proc)
        if self.live_audio:
            self.audio.stop()
        self._reject_freq(freq, reason=last_label)
        self._log(
            f"Checked {fmt_freq(freq)} MHz [{'/'.join(m.upper() for m in modes)}] "
            f"SNR {snr:.1f} dB -> no voice ({last_label})",
            quiet=True,
        )
        if self.scanning.is_set():
            self._emit(
                state="scanning", label=None, snr=None, mode=None,
                message=f"Scanning {band['name']} band...",
            )
        return "failed"

    def _listen_loop(
        self,
        proc,
        band,
        freq,
        snr,
        mode,
        tune_hz,
        label,
        metrics,
        history_event=None,
        manual=False,
        digital_protocol=None,
    ):
        channel = (float(tune_hz), str(mode))
        with self._lock:
            if self._current_channel != channel:
                self._previous_channel = self._current_channel
                self._current_channel = channel
        hit_started = time.time()
        hit_entry = None
        clip_writer = ClipWriter(None)
        if self.history:
            history_event = history_event or {}
            wav_path = history_event.get("wav") if self.record_audio else None
            hit_entry = self.history.start_hit(
                band["name"],
                float(tune_hz),
                mode,
                snr,
                label,
                wav=wav_path,
                candidate=history_event.get("id"),
                voice_backend=history_event.get(
                    "voice_backend", "dsd-fme" if digital_protocol else self.voice.backend()
                ),
                digital_protocol=digital_protocol,
                tone=metrics.get("tone"),
                metadata=metrics.get("digital_metadata"),
            )
            if self.record_audio:
                clip_writer = ClipWriter(wav_path)
        audio_ok = self.audio.start()
        self._log(
            f"Signal: {fmt_freq(tune_hz)} MHz ({band['name']}, {mode.upper()}) "
            f"- {label} detected, SNR {snr:.1f} dB"
        )
        if audio_ok:
            self._log("Audio output started.")
        else:
            self._log("Audio output FAILED to start - check PipeWire/speaker volume.")
        self._emit(
            state="listening",
            manual=manual,
            band=band["name"],
            freq=tune_hz,
            mode=mode,
            snr=snr,
            label=label,
            level=min(1.0, metrics.get("rms_raw", 0.0) * 4.0),
            voice_age=0.0,
            tone=metrics.get("tone"),
            digital_metadata=metrics.get("digital_metadata"),
            message=(
                f"LISTENING: {fmt_freq(tune_hz)} MHz [{digital_protocol}] · DSD-FME decoded audio"
                if digital_protocol else f"LISTENING: {fmt_freq(tune_hz)} MHz [{mode.upper()}]"
            ),
        )
        cur_label = label
        cur_metrics = metrics
        ring_blocks = []
        ring_samples = 0
        max_samples = int(2.4 * AUDIO_SR)
        last_voice = time.time()
        last_class = 0.0
        last_emit = 0.0
        last_level = 0.0
        last_metadata = None
        voice_age = 0.0
        pending = b""
        classify_future = None
        result = "resume"
        fd = proc.stdout.fileno()
        while self.running and self.scanning.is_set():
            if self.resume_evt.is_set():
                self.resume_evt.clear()
                result = "resume"
                break
            if self.sdrpp_evt.is_set():
                self.sdrpp_evt.clear()
                self._pending_sdrpp = (tune_hz, mode)
                result = "sdrpp"
                break
            with self._lock:
                delta = self._retune_delta
                self._retune_delta = 0
            if delta:
                tune_hz += delta
                self._stop_proc(proc)
                if digital_protocol:
                    self._close_dev()
                    try:
                        proc = self.digital.start_monitor(
                            tune_hz, gain_db=self._demod_gain_db, ppm=self.ppm,
                            protocol=digital_protocol,
                        )
                        with self._lock:
                            self._current_proc = proc
                    except Exception as exc:
                        self._log(f"DSD-FME failed to restart after retune: {exc}")
                        result = "error"
                        break
                else:
                    proc = self._start_rtl_fm(tune_hz, mode)
                if proc is None:
                    self._log("Demodulator failed to restart after retune.")
                    result = "error"
                    break
                fd = proc.stdout.fileno()
                pending = b""
                self._log(f"Retuned to {fmt_freq(tune_hz)} MHz")
                self._emit(
                    freq=tune_hz,
                    message=f"LISTENING: {fmt_freq(tune_hz)} MHz [{mode.upper()}]",
                )
            try:
                r, _, _ = select.select([fd], [], [], 0.04)
            except Exception:
                result = "error"
                break
            if r:
                try:
                    data = os.read(fd, FRAME_BYTES * 8)
                except OSError:
                    data = b""
                if not data:
                    self._log(("DSD-FME" if digital_protocol else "rtl_fm") + " stopped unexpectedly.")
                    result = "error"
                    break
                pending += data
                while len(pending) >= FRAME_BYTES:
                    raw_chunk = pending[:FRAME_BYTES]
                    pending = pending[FRAME_BYTES:]
                    x = s16_to_float(raw_chunk)
                    clip_writer.write(raw_chunk)
                    # Classification and auto-resume must use receiver level,
                    # not the user's monitor volume. Muting the speaker must
                    # not make a real voice signal look like silence.
                    x_play = self._monitor_audio(x)
                    self.audio.write(float_to_s16_bytes(x_play))
                    last_level = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
                    ring_blocks.append(x.astype(np.float32))
                    ring_samples += len(x)
                    while ring_blocks and ring_samples - len(ring_blocks[0]) >= max_samples:
                        ring_samples -= len(ring_blocks.pop(0))
            # Collect completed inference without ever blocking audio reads.
            if classify_future is not None and classify_future.done():
                now = time.time()
                try:
                    detected_label, cur_metrics = classify_future.result()
                    cur_label = f"{digital_protocol} digital" if digital_protocol else detected_label
                    if detected_label == "voice" or (
                        detected_label == "digital" and self.stop_on_digital and not digital_protocol
                    ):
                        last_voice = now
                except Exception as exc:
                    self._log(f"Background voice classification failed: {exc}")
                classify_future = None
            now = time.time()
            if now - last_class >= 0.45:
                last_class = now
                if classify_future is None and ring_samples >= int(0.7 * AUDIO_SR):
                    buf = np.concatenate(ring_blocks) if ring_blocks else np.zeros(0, dtype=np.float32)
                    if len(buf) > max_samples:
                        buf = buf[-max_samples:]
                    classify_future = self._executor.submit(self._classify, buf)
                if digital_protocol:
                    snapshot = proc.snapshot()
                    digital_protocol = snapshot.get("protocol") or digital_protocol
                    cur_label = f"{digital_protocol} digital"
                    metadata = snapshot.get("metadata") or {}
                    if metadata != last_metadata:
                        last_metadata = dict(metadata)
                        if self.history and hit_entry:
                            self.history.update_hit_metadata(hit_entry.get("id"), metadata)
                        self._emit(digital_metadata=metadata)
                    if snapshot.get("active"):
                        # Synchronized data/idle frames are still channel
                        # activity; decoded speech is not required to stay.
                        last_voice = now
                voice_age = now - last_voice
                if (not manual) and self.auto_resume and voice_age > self.auto_resume_secs:
                    self._log(
                        f"No {'digital sync' if digital_protocol else 'voice'} for "
                        f"{self.auto_resume_secs:.0f}s - resuming scan."
                    )
                    result = "auto"
                    break
            if now - last_emit >= 0.15:
                last_emit = now
                self._emit(
                    freq=tune_hz,
                    level=min(1.0, max(0.0, last_level * 4.0)),
                    label=cur_label,
                    voice_age=round(voice_age, 1),
                    tone=metrics.get("tone"),
                    message=(
                        f"LISTENING: {fmt_freq(tune_hz)} MHz [{digital_protocol}] · DSD-FME decoded audio"
                        if digital_protocol else f"LISTENING: {fmt_freq(tune_hz)} MHz [{mode.upper()}]"
                    ),
                )
        if getattr(proc, "error", None) and not digital_protocol:
            self._log(
                f"Direct demodulation failed during listening ({proc.error}); "
                "subsequent candidates will use rtl_fm."
            )
            self.fast_demod = False
        if classify_future is not None:
            # Silero's session is reused by the single background worker. Drain
            # its last job before another verification can use that model.
            try:
                classify_future.result(timeout=1.0)
            except Exception:
                pass
        self._stop_proc(proc)
        self.audio.stop()
        clip_writer.close()
        if self.history and hit_entry:
            self.history.end_hit(hit_entry.get("id"), time.time() - hit_started)
        self._reject_freq(freq, RESUME_REJECT_SECONDS)
        if result == "sdrpp":
            return "sdrpp"
        return result

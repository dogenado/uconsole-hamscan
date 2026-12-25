#!/usr/bin/env python3
"""Offline regression checks for scanner verification behavior."""
import os
import sys
import threading
import time

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "hamscan"))

import engine as engine_module  # noqa: E402
from bands import BAND_BY_ID  # noqa: E402
from engine import ScannerEngine  # noqa: E402

N = int(48000 * 1.2)


def audio(marker):
    return np.full(N, marker, dtype="<i2").tobytes()


def fake_engine(readings):
    e = ScannerEngine.__new__(ScannerEngine)
    e.enabled = {"weather"}
    e.running = True
    e.scanning = threading.Event()
    e.scanning.set()
    e.resume_evt = threading.Event()
    e.live_audio = False
    e.fast_demod = False
    e.stop_on_digital = False

    class OfflineDecoder:
        available = False
        enabled = False

        def set_enabled(self, enabled):
            self.enabled = enabled

    e.digital = OfflineDecoder()
    e.gain_db = 19.7
    e.ppm = 0
    e.threshold_db = 8.0
    e._active_gain_db = 19.7
    e._demod_gain_db = 19.7
    e.band_profiles = {}
    e._pass_checks = 0
    e._dev = None
    e._sdrpp_proc = None
    e._manual_request = None
    e._lock = threading.RLock()
    e.history = None
    e.voice = None
    e.record_audio = False
    e._reject_counts = {}
    e._permanent_keys = set()
    e._reject = {}
    e.comb_params = None
    e.comb_checked = True
    e._readings = iter(readings)
    e._start_rtl_fm = lambda _freq, _mode: object()
    e._read_audio = lambda _proc, _seconds, **_kw: next(e._readings)
    e._stop_proc = lambda _proc: None
    e._emit = lambda **_kw: None
    e._log = lambda *_args, **_kw: None
    return e


def fake_classifier(x, _sr=48000):
    # The real conversion feeds float arrays here. A constant marker of 1000
    # represents voice; other markers (and mixed-window samples) are noise.
    constant = len(x) > 0 and np.ptp(x) < 1e-8
    is_voice = constant and abs(float(x[0]) - 1000.0 / 32768.0) < 1e-6
    is_digital = constant and abs(float(x[0]) - 3000.0 / 32768.0) < 1e-6
    label = "voice" if is_voice else "digital" if is_digital else "noise"
    return label, {"rms_raw": 0.1}


def main():
    original = engine_module.classify_audio
    original_tones = engine_module.detect_subaudible
    engine_module.classify_audio = fake_classifier
    engine_module.detect_subaudible = lambda _x: {
        "kind": "ctcss", "frequency": 88.5, "summary": "CTCSS 88.5 Hz"
    }
    try:
        # A single voice-looking window must not enter LISTENING when the
        # follow-up window and both combined windows do not confirm it.
        e = fake_engine([audio(1000), audio(2000)])
        listened = []
        e._listen_loop = lambda *args, **kw: listened.append(args) or "listened"
        result = e._verify_and_listen(BAND_BY_ID["weather"], 162_400_000.0, 12.0, 12_500)
        assert result == "failed", f"one-window false hit was accepted: {result}"
        assert not listened, "unconfirmed audio entered listening"
        assert e._reject, "failed candidate was not cached"

        # Two voice-like windows are confirmed and passed to the listening
        # loop without stopping the still-running rtl_fm process first.
        e = fake_engine([audio(1000), audio(1000)])
        listened = []
        e._listen_loop = lambda *args, **kw: listened.append(args) or "listened"
        result = e._verify_and_listen(BAND_BY_ID["weather"], 162_400_000.0, 12.0, 12_500)
        assert result == "listened", f"confirmed voice was rejected: {result}"
        assert len(listened) == 1, "listening loop not entered exactly once"
        assert listened[0][7]["tone"]["frequency"] == 88.5

        # A real decoder sync wins on the first window; digital-looking audio
        # is insufficient when a decoder is installed but reports no sync.
        class Decoder:
            available = True

            def __init__(self, protocol=None):
                self.protocol = protocol
                self.probes = 0

            def probe(self, pcm, timeout=8.0, decoder_args=None):
                self.probes += 1
                return {"protocol": self.protocol, "backend": "dsd-fme"}

            def probe_forced(self, pcm, timeout=8.0):
                self.probes += 1
                return {"protocol": self.protocol, "backend": "dsd-fme"} if self.protocol else None

        e = fake_engine([audio(3000)])
        e.stop_on_digital = True
        e.digital = Decoder("DMR")
        decoded = []
        e._start_decoded_listening = lambda *args, **kw: decoded.append(args) or "decoded"
        result = e._verify_and_listen(BAND_BY_ID["70cm"], 446_000_000.0, 15.0, 12_500)
        assert result == "decoded" and len(decoded) == 1
        assert decoded[0][-2] == "DMR"

        class HandoffDecoder:
            def __init__(self):
                self.calls = []
                self.monitor = object()

            def start_monitor(self, freq, gain_db, ppm, protocol):
                self.calls.append((freq, gain_db, ppm, protocol))
                return self.monitor

        e = fake_engine([])
        e.digital = HandoffDecoder()
        listened = []
        e._listen_loop = lambda *args, **kw: listened.append((args, kw)) or "decoded"
        result = e._start_decoded_listening(
            object(), BAND_BY_ID["70cm"], 446_000_000.0, 15.0, "fm",
            446_000_000.0, audio(3000), {"rms_raw": 0.1}, "DMR", {},
        )
        assert result == "decoded"
        assert e.digital.calls == [(446_000_000.0, 19.7, 0, "DMR")]
        assert e._current_proc is e.digital.monitor
        args, kwargs = listened[0]
        assert args[0] is e.digital.monitor and kwargs["digital_protocol"] == "DMR"

        e = fake_engine([audio(3000), audio(3000)])
        e.stop_on_digital = True
        e.digital = Decoder()
        listened = []
        e._listen_loop = lambda *args, **kw: listened.append(args) or "listened"
        result = e._verify_and_listen(BAND_BY_ID["70cm"], 446_000_000.0, 15.0, 12_500)
        assert result == "failed" and not listened, "shape-only audio bypassed decoder sync"

        # Without an installed decoder the original explicit fallback remains.
        e = fake_engine([audio(3000), audio(3000)])
        e.stop_on_digital = True
        listened = []
        e._listen_loop = lambda *args, **kw: listened.append(args) or "listened"
        result = e._verify_and_listen(BAND_BY_ID["70cm"], 446_000_000.0, 15.0, 12_500)
        assert result == "listened" and len(listened) == 1

        # Idle must not retain exclusive ownership of the RTL-SDR device.
        class FakeDevice:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        e = fake_engine([])
        e.scanning.clear()
        e.status = {"state": "idle"}
        dev = FakeDevice()
        e._dev = dev
        e._run_once()
        assert dev.closed == 1 and e._dev is None, "idle retained the RTL-SDR device"

        # Retry silence sooner than stable noise, with increasing backoff.
        e = fake_engine([])
        freq = 146_520_000.0
        key = e._freq_key(freq)
        before = time.time()
        e._reject_freq(freq, reason="silence")
        first_silence = e._reject[key] - before
        e._reject_freq(freq, reason="silence")
        second_silence = e._reject[key] - before
        assert 80 < first_silence < 100, first_silence
        assert second_silence > first_silence * 1.8
        other = e._freq_key(freq + 10_000)
        e._reject_freq(freq + 10_000, reason="noise")
        assert e._reject[other] - before > second_silence

        # Permanent/manual lockouts survive clearing timed retries, but can be
        # explicitly cleared through the history dialog.
        class Locks:
            def __init__(self):
                self.cleared = False

            def add(self, freq, label):
                return {"freq": freq, "label": label}

            def clear(self):
                self.cleared = True

        e.lockouts = Locks()
        e.lockout_frequency(freq, "test permanent")
        assert e._reject[key] == float("inf")
        e.clear_rejects(False)
        assert key in e._reject
        e.clear_rejects(True)
        assert key not in e._reject and e.lockouts.cleared

        # Priority memories schedule alongside ordinary bands, including short
        # plans, and disappear without touching the saved channel list.
        class Favs:
            entries = [
                {"name": "NOAA local", "freq": 162_400_000, "mode": "fm", "priority": True}
            ]

        e.favorites = Favs()
        e.enabled = {"6m"}
        e.priority_enabled = True
        e.priority_interval = 10
        plan = e._build_plan()
        priority_chunks = [chunk for chunk in plan if chunk[0]["id"] == "priority"]
        assert len(priority_chunks) == 1, plan
        assert priority_chunks[0][1] == 162_400_000.0
        e.priority_enabled = False
        assert len(e._build_plan()) == 2
        e.priority_enabled = True
        e.enabled = {"emergency"}
        e.set_priority_interval(3)
        plan = e._build_plan()
        assert sum(chunk[0]["id"] == "priority" for chunk in plan) == 2
        assert len(plan) == 7
        e._previous_channel = (146_520_000.0, "fm")
        previous_calls = []
        e.start_manual = lambda freq, mode: previous_calls.append((freq, mode))
        assert e.previous_channel()
        assert previous_calls == [(146_520_000.0, "fm")]

        # Speaker squelch must mute quiet playback but never alter the PCM
        # classified by the voice activity detector or saved to a WAV clip.
        import numpy as np

        t = np.arange(960) / 48000.0
        e.squelch = 0.05
        e.volume = 0.8
        quiet = (0.005 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
        assert not e._monitor_audio(quiet).any()
        loud = (0.2 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
        assert np.allclose(e._monitor_audio(loud), loud * 0.8)

        # The resume flag is needed to interrupt an old listener but must be
        # cleared when dispatching a newly requested manual monitor.
        e = fake_engine([])
        e._manual_request = (146_520_000.0, "fm")
        e.resume_evt.set()
        observed = []

        def check_manual(*args, **kwargs):
            observed.append((kwargs.get("manual"), e.resume_evt.is_set()))
            return "resume"

        e._listen_loop = check_manual
        e._run_once()
        assert observed == [(True, False)], observed

        class GainDevice:
            def __init__(self):
                self.gain = None
                self.calls = 0

            def set_gain(self, auto=False, gain_db=19.7):
                self.calls += 1
                self.gain = gain_db

        e = fake_engine([])
        dev = GainDevice()
        e._dev = dev
        e.set_band_profiles({"6m": {"threshold_db": 12.0, "gain_db": 25.4}, "bad": {"threshold_db": 1.0}})
        assert e.band_profiles == {"6m": {"threshold_db": 12.0, "gain_db": 25.4}}
        assert e._apply_band_profile(BAND_BY_ID["6m"]) == 12.0
        assert dev.gain == 25.4 and e._demod_gain_db == 25.4
        e._apply_band_profile(BAND_BY_ID["6m"])
        assert dev.calls == 1, "gain must be applied once per changed band, not per chunk"

        e.set_band_profiles({"favorites": {"threshold_db": 14.0, "gain_db": 21.0}})
        priority = dict(BAND_BY_ID["favorites"])
        priority["id"] = "priority"
        assert e._apply_band_profile(priority) == 14.0
        assert dev.gain == 21.0 and e._demod_gain_db == 21.0
    finally:
        engine_module.classify_audio = original
        engine_module.detect_subaudible = original_tones

    print("test_engine: OK")


if __name__ == "__main__":
    main()

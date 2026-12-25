#!/usr/bin/env python3
"""Offline regression checks for scanner verification behavior."""
import os
import sys
import threading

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
    e.live_audio = False
    e.stop_on_digital = False
    e._pass_checks = 0
    e._dev = None
    e._sdrpp_proc = None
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
    label = "voice" if is_voice else "noise"
    return label, {"rms_raw": 0.1}


def main():
    original = engine_module.classify_audio
    engine_module.classify_audio = fake_classifier
    try:
        # A single voice-looking window must not enter LISTENING when the
        # follow-up window and both combined windows do not confirm it.
        e = fake_engine([audio(1000), audio(2000)])
        listened = []
        e._listen_loop = lambda *args: listened.append(args) or "listened"
        result = e._verify_and_listen(BAND_BY_ID["weather"], 162_400_000.0, 12.0, 12_500)
        assert result == "failed", f"one-window false hit was accepted: {result}"
        assert not listened, "unconfirmed audio entered listening"
        assert e._reject, "failed candidate was not cached"

        # Two voice-like windows are confirmed and passed to the listening
        # loop without stopping the still-running rtl_fm process first.
        e = fake_engine([audio(1000), audio(1000)])
        listened = []
        e._listen_loop = lambda *args: listened.append(args) or "listened"
        result = e._verify_and_listen(BAND_BY_ID["weather"], 162_400_000.0, 12.0, 12_500)
        assert result == "listened", f"confirmed voice was rejected: {result}"
        assert len(listened) == 1, "listening loop not entered exactly once"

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
    finally:
        engine_module.classify_audio = original

    print("test_engine: OK")


if __name__ == "__main__":
    main()

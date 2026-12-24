#!/usr/bin/env python3
"""Offline checks for audio classification and spur-comb detection."""
import os
import sys
import wave

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "hamscan"))

from dsp import audio_metrics, classify_audio  # noqa: E402
from engine import detect_comb  # noqa: E402

SR = 48000


def read_wav(path):
    w = wave.open(path)
    x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
    if w.getnchannels() > 1:
        x = x.reshape(-1, w.getnchannels()).mean(axis=1)
    return x


def main():
    rng = np.random.default_rng(42)
    t = np.arange(int(2.0 * SR)) / SR

    # speech samples from the ALSA test files, if present
    speech_ok = False
    for name in ("Front_Left.wav", "Front_Center.wav"):
        p = f"/usr/share/sounds/alsa/{name}"
        if os.path.exists(p):
            label, m = classify_audio(read_wav(p))
            assert label == "voice", f"{name}: expected voice, got {label} {m['flatness']:.3f}"
            speech_ok = True
    if not speech_ok:
        print("note: ALSA speech wav files unavailable; skipped speech check")

    # quiet static should not be voice (including 1.2 s verify length)
    noise = 0.02 * rng.standard_normal(len(t))
    for dur in (1.2, 2.0):
        label, m = classify_audio(noise[: int(dur * SR)])
        assert label != "voice", f"static misclassified as voice: {m['label']}"
        assert label != "digital", f"static misclassified as digital: {m['label']}"

    # steady carrier/tone should not be voice
    tone = 0.2 * np.sin(2 * np.pi * 1000 * t) + 0.005 * rng.standard_normal(len(t))
    label, m = audio_metrics(tone)["label"], audio_metrics(tone)
    assert label == "tone", f"tone misclassified as {label}"

    # even a loud FM-broadcast-like music/noise signal with flat spectrum is not voice
    loud_noise = 0.12 * rng.standard_normal(int(1.2 * SR))
    label, m = classify_audio(loud_noise)
    assert label != "voice", f"loud static misclassified as voice: {label} {m['flatness']:.2f}"

    # spur comb detection: 837 kHz comb with small hardware drift
    base = 420.206e6
    spacing = 837_044.5
    comb_freqs = [base + n * spacing + rng.uniform(-500, 500) for n in range(18)]
    extras = [432_001_300.0, 439_300_000.0, 445_058_000.0]
    comb = detect_comb(comb_freqs + extras)
    assert comb is not None, "comb not detected"
    anchor, S, tol, members = comb
    assert abs(S - spacing) < 1000, f"bad spacing {S}"
    assert len(members) >= 14, f"too few comb members {len(members)}"
    for f in extras:
        d = ((f - anchor + S / 2.0) % S) - S / 2.0
        assert abs(d) > tol, f"non-comb frequency {f} falsely marked as spur"

    print("test_dsp: OK")


if __name__ == "__main__":
    main()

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
from rtlsdr import DEFAULT_RATE, FFT_SIZE, chunk_centers, find_candidates  # noqa: E402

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

    # ---- spectrum candidate detection ----
    n = FFT_SIZE
    offsets = np.fft.fftshift(np.fft.fftfreq(n, d=1.0 / DEFAULT_RATE))
    freqs = 100e6 + offsets
    crng = np.random.default_rng(123)

    def averaged_noise(rng):
        # ~46 averaged FFT segments, like a 0.16 s capture at 2.4 MS/s
        return rng.gamma(46.0, 1.0 / 46.0, n)

    # tilted R820T2 passband with no signals -> no false candidates
    false_pos = 0
    for _ in range(30):
        p = averaged_noise(crng) * 10 ** (np.linspace(6, 0, n) / 10)
        cands, _noise = find_candidates(freqs, p, 99.2e6, 100.8e6, threshold_db=7.0)
        false_pos += len(cands)
    assert false_pos == 0, f"{false_pos} false candidates from noise"

    # NBFM/wide voice-like signal: detected and frequency accurate to <1 kHz
    target = 99.65e6
    errors = []
    for _ in range(10):
        p = averaged_noise(crng)
        p[np.abs(freqs - target) < 5500] *= 10 ** (1.0)  # 10 dB SNR
        cands, _noise = find_candidates(freqs, p, 99.2e6, 100.8e6, threshold_db=7.0)
        hit = [c for c in cands if abs(c[0] - target) < 1000]
        assert hit, f"wide signal not detected at {target/1e6} MHz: {cands}"
        errors.append(abs(hit[0][0] - target))
    assert max(errors) < 1000, f"frequency error too large: {max(errors):.0f} Hz"

    # SSB-like 3 kHz signal: detected (wide 12.5 kHz channel must not hide it)
    for _ in range(5):
        p = averaged_noise(crng)
        p[np.abs(freqs - target) < 1500] *= 8.0
        cands, _noise = find_candidates(freqs, p, 99.2e6, 100.8e6, threshold_db=7.0)
        assert any(abs(c[0] - target) < 1000 for c in cands), f"SSB signal missed: {cands}"

    # single narrow spur must not be reported as a voice-bandwidth candidate
    p = averaged_noise(crng)
    p[np.abs(freqs - target) < 300] *= 30.0
    cands, _noise = find_candidates(freqs, p, 99.2e6, 100.8e6, threshold_db=7.0)
    assert not any(abs(c[0] - target) < 5000 for c in cands), f"narrow spur accepted: {cands}"

    # chunk_centers must cover the whole band with usable half-width overlap
    for lo, hi in [(50e6, 54e6), (420e6, 450e6), (1240e6, 1300e6)]:
        centers = chunk_centers(lo, hi, span=2_100_000, overlap=60_000)
        assert centers[0] - 1_050_000 <= lo + 1 and centers[-1] + 1_050_000 >= hi - 1
        for a, b in zip(centers, centers[1:]):
            assert b - a <= 2_100_000 - 60_000 + 1, f"gap between {a} and {b}"
        assert all((b - a) > 0 for a, b in zip(centers, centers[1:]))

    print("test_dsp: OK")


if __name__ == "__main__":
    main()

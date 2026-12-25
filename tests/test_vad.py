#!/usr/bin/env python3
"""Offline checks for VAD resampling, hysteresis and optional model loading."""
import hashlib
import json
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "hamscan"))

from dsp import audio_metrics  # noqa: E402
from vad import MODEL_PATH, SileroVAD, VoiceVerifier, activity_from_probabilities, resample_48k_to_16k  # noqa: E402


def main():
    assert activity_from_probabilities([0.0] * 20)["vad_speech"] == 0.0
    assert activity_from_probabilities([0.9] * 8)["vad_speech"] == 1.0
    # Short syllable gaps (<128 ms) are bridged when there is real speech on
    # both sides, but isolated one-frame bursts cannot form a speech run.
    p = [0.8] * 3 + [0.0] * 2 + [0.8] * 4
    assert activity_from_probabilities(p)["vad_speech"] == 1.0
    p = [0.8, 0, 0, 0, 0, 0.8, 0, 0, 0, 0, 0.8, 0, 0, 0, 0]
    assert activity_from_probabilities(p)["vad_speech"] == 0.0

    # 12 kHz must be attenuated before it aliases to 4 kHz at 16 kHz, while
    # an ordinary 1 kHz voice-band component remains.
    t = np.arange(4800) / 48000.0
    mix = np.sin(2 * np.pi * 1000 * t) + 0.6 * np.sin(2 * np.pi * 12000 * t)
    y = resample_48k_to_16k(mix)
    duration_s = len(y) / 16000.0
    power = np.abs(np.fft.rfft(y * np.hanning(len(y)))) ** 2
    f = np.fft.rfftfreq(len(y), 1 / 16000.0)
    speech = power[np.argmin(abs(f - 1000))]
    alias = power[np.argmin(abs(f - 4000))]
    assert alias / max(speech, 1e-20) < 0.01, alias / speech
    assert 0.09 < duration_s < 0.11

    silence = audio_metrics(np.zeros(48000, dtype=np.float32))
    verifier = VoiceVerifier(enabled=False, model_path=MODEL_PATH)
    label, metrics = verifier.classify(np.zeros(48000, dtype=np.float32))
    assert label == silence["label"] and metrics["voice_backend"] == "heuristic"

    if MODEL_PATH.is_file():
        metadata = json.loads(MODEL_PATH.with_name("model.json").read_text())
        digest = hashlib.sha256(MODEL_PATH.read_bytes()).hexdigest()
        assert digest == metadata["sha256"], "bundled model checksum mismatch"
        try:
            import onnxruntime  # noqa: F401
        except ImportError:
            print("test_vad: OK (ONNX inference skipped; runtime unavailable)")
            return
        model = SileroVAD()
        # 0.32 s of deterministic low-level noise should produce well-formed
        # independent probabilities and reset state on the next call.
        rng = np.random.default_rng(44)
        x = (rng.standard_normal(15360) * 0.01).astype(np.float32)
        p1 = model.probabilities(x, 48000)
        p2 = model.probabilities(x, 48000)
        assert len(p1) == 10 and len(p2) == 10
        assert np.allclose(p1, p2, atol=1e-5), "VAD state leaked between clips"
        assert all(0.0 <= value <= 1.0 for value in p1)

    print("test_vad: OK")


if __name__ == "__main__":
    main()

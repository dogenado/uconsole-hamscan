#!/usr/bin/env python3
"""Independent CTCSS/DCS vectors, polarity, noise and false-sync checks."""
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "hamscan"))

from tones import dcs_codeword, detect_ctcss, detect_dcs, detect_subaudible  # noqa: E402

SR = 48000


def dcs_wave(code, inverted=False, duration=2.4):
    word = dcs_codeword(code)
    t = np.arange(int(SR * duration)) / SR
    bits = np.array([(word >> i) & 1 for i in range(23)])
    indexes = (t * 134.4).astype(int) % 23
    nrz = bits[indexes] * 2.0 - 1.0
    if inverted:
        nrz = -nrz
    return (
        0.035 * nrz + 0.012
        + 0.018 * np.sin(2 * np.pi * 437 * t)
        + 0.009 * np.sin(2 * np.pi * 1931 * t)
        + np.random.default_rng(code + int(inverted)).normal(0, 0.003, len(t))
    )


def matches_expected(result, code):
    expected = f"{code:03o}"
    return result and (result["code"] == expected or expected in result.get("aliases", []))


def main():
    # Published on-air reference: this is independent of generating a test
    # waveform with the detector's own implementation.
    assert dcs_codeword(0o23) == 0x763813, hex(dcs_codeword(0o23))
    for code in (0o23, 0o754, 0o411):
        result = detect_dcs(dcs_wave(code))
        assert matches_expected(result, code), (oct(code), result)
        assert result["confidence"] >= 0.90
        inverted = detect_dcs(dcs_wave(code, inverted=True))
        assert inverted and inverted["confidence"] >= 0.90, (oct(code), inverted)
        # Cyclic/complement aliases are real: e.g. 023I is indistinguishable
        # from 047N on air, and 754I from 116N.
        if code == 0o23:
            assert inverted["code"] == "047" and inverted["polarity"] == "N"
        elif code == 0o754:
            assert inverted["code"] == "116" and inverted["polarity"] == "N"

    t = np.arange(int(2.4 * SR)) / SR
    noise = np.random.default_rng(42).normal(0, 0.03, len(t))
    voice = noise + 0.03 * np.sin(2 * np.pi * 733 * t) + 0.008
    assert detect_dcs(voice) is None
    ctcss = voice + 0.02 * np.sin(2 * np.pi * 88.5 * t)
    result = detect_ctcss(ctcss)
    assert result and result["frequency"] == 88.5, result
    combined = detect_subaudible(ctcss)
    assert combined["kind"] == "ctcss" and combined["frequency"] == 88.5
    wrong = detect_ctcss(voice + 0.006 * np.sin(2 * np.pi * 123.0 * t) + 0.03 * np.sin(2 * np.pi * 131.8 * t))
    assert wrong is None or wrong["frequency"] == 131.8
    assert detect_ctcss(voice) is None
    bandwidth = detect_ctcss(ctcss[: SR // 4])
    assert bandwidth is None
    print("test_tones: OK")


if __name__ == "__main__":
    main()

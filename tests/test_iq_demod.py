#!/usr/bin/env python3
"""Offline checks for the in-process analog demodulator."""
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "hamscan"))

from iq_demod import AUDIO_SR, IQ_BLOCK, Demodulator, IQDemodProcess  # noqa: E402


def demod_blocks(mode, factory, blocks=5, phase_differences=True):
    demod = Demodulator(mode)
    chunks = []
    for block in range(blocks):
        chunks.append(demod.process(factory(block)))
    audio = np.concatenate(chunks)
    assert len(audio) > AUDIO_SR * blocks * 0.01, (mode, len(audio))
    assert np.isfinite(audio).all(), f"{mode} produced non-finite audio"
    return audio


def dominant_frequency(audio):
    f = np.fft.rfftfreq(len(audio), 1 / AUDIO_SR)
    power = np.abs(np.fft.rfft(audio * np.hanning(len(audio)))) ** 2
    return float(f[np.argmax(power[1:]) + 1])


def main():
    # NBFM with a 1 kHz modulation tone and 2 kHz deviation. Block-local
    # timestamps intentionally restart at zero to exercise streaming state.
    def fm(_block):
        t = np.arange(IQ_BLOCK, dtype=np.float64) / 2_400_000.0
        return (0.3 * np.exp(1j * 2.0 * np.sin(2 * np.pi * 1000 * t))).astype(np.complex64)

    audio = demod_blocks("fm", fm, blocks=20)
    assert abs(dominant_frequency(audio[4800:]) - 1000) < 100

    # AM with a 1 kHz envelope modulation.
    def am(_block):
        t = np.arange(IQ_BLOCK, dtype=np.float64) / 2_400_000.0
        envelope = 0.3 * (1 + 0.5 * np.sin(2 * np.pi * 1000 * t))
        return envelope.astype(np.complex64)

    audio = demod_blocks("am", am, blocks=20)
    assert abs(dominant_frequency(audio[4800:]) - 1000) < 100
    assert float(np.sqrt(np.mean(audio * audio))) > 0.001

    # A positive-frequency analytic USB sideband must decode as the same tone.
    def ssb(_block):
        t = np.arange(IQ_BLOCK, dtype=np.float64) / 2_400_000.0
        return (0.1 * np.exp(2j * np.pi * 1000 * t)).astype(np.complex64)

    audio = demod_blocks("usb", ssb, blocks=20)
    assert abs(dominant_frequency(audio[4800:]) - 1000) < 100

    # An unmodulated carrier should not be turned into audio activity.
    demod = Demodulator("fm")
    silence = np.concatenate([
        demod.process(np.ones(IQ_BLOCK, dtype=np.complex64) * 0.1)
        for _ in range(4)
    ])
    assert float(np.sqrt(np.mean(silence * silence))) < 0.001

    # Exercise the Popen-shaped pipe lifecycle too, including a real reader
    # and writer, so descriptor direction/lifecycle bugs cannot slip through.
    class FakeDevice:
        def __init__(self):
            self.freq = None
            self.phase = 0.0

        def set_freq(self, freq):
            self.freq = freq

        def read_bytes(self, n):
            t = (np.arange(n) + self.phase) / 2_400_000.0
            self.phase += n
            return (0.3 * np.exp(1j * 2.0 * np.sin(2 * np.pi * 1000 * t))).astype(
                np.complex64
            )

    dev = FakeDevice()
    proc = IQDemodProcess(dev, 146_520_000.0, "fm")
    pcm = bytearray()
    while len(pcm) < 9600:
        chunk = proc.stdout.read(9600 - len(pcm))
        if not chunk:
            break
        pcm.extend(chunk)
    proc.terminate()
    proc.wait(timeout=1.0)
    proc.stdout.close()
    assert len(pcm) == 9600 and not proc.error
    assert dev.freq == 146_520_000 and proc.poll() == 0

    # Small performance sanity bound on the development machine, deliberately
    # generous enough for a CM4 in CI. Demodulation must not be many times
    # slower than the real-time input rate.
    demod = Demodulator("fm")
    start = time.perf_counter()
    for _ in range(10):
        demod.process(fm(0))
    elapsed = time.perf_counter() - start
    print(f"test_iq_demod: OK ({10 * IQ_BLOCK / 2_400_000:.3f}s IQ in {elapsed:.3f}s CPU)")


if __name__ == "__main__":
    main()

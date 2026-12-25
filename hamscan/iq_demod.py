"""Low-latency in-process demodulation using the existing librtlsdr handle.

The scanner otherwise pays a substantial startup cost each time it spawns
rtl_fm. This module implements the small analog demod subset HamScan needs;
it is not intended to replace rtl_fm for all receiver configurations. S16
mono 48 kHz audio is streamed through a pipe with a Popen-like lifecycle so
the normal verification and listening loops can remain unchanged.
"""

import os
import queue
import subprocess
import threading

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from dsp import float_to_s16_bytes

AUDIO_SR = 48000
IQ_BLOCK = 40960


def _lowpass_taps(cutoff, sample_rate, count):
    mid = (count - 1) / 2.0
    n = np.arange(count, dtype=np.float32) - mid
    taps = np.sinc(n * (2.0 * cutoff / sample_rate))
    taps *= np.hanning(count).astype(np.float32)
    taps /= max(float(taps.sum()), 1e-12)
    return taps.astype(np.float32)


class _CausalDecimator:
    """Causal FIR with persistent overlap, then integer phase decimation."""

    def __init__(self, taps, factor):
        self.taps = np.asarray(taps, dtype=np.float32)
        self.factor = int(factor)
        self.tail = None
        self.phase = 0

    def process(self, x):
        x = np.asarray(x, dtype=np.complex64)
        if self.tail is None:
            self.tail = np.zeros(len(self.taps) - 1, dtype=np.complex64)
        ext = np.concatenate([self.tail, x])
        self.tail = ext[-len(self.tail) :].copy()
        if len(x) == 0:
            return np.zeros(0, dtype=np.complex64)
        # Polyphase decimation: evaluate causal FIR outputs only at the
        # decimation phase that survives. The previous implementation formed
        # the entire 2.4 MS/s convolution and discarded 49/50 of it.
        indices = np.arange(self.phase, len(x), self.factor)
        windows = sliding_window_view(ext, len(self.taps))[indices]
        out = windows @ self.taps[::-1].astype(np.complex64)
        consumed = self.phase + len(out) * self.factor
        self.phase = (consumed - len(x)) % self.factor
        return np.asarray(out, dtype=np.complex64)


class Demodulator:
    def __init__(self, mode="fm"):
        self.mode = mode.lower()
        if self.mode not in ("fm", "wfm", "am", "usb", "lsb"):
            raise ValueError(f"Unsupported direct demodulator mode: {mode}")
        self.first = _CausalDecimator(_lowpass_taps(108_000, 2_400_000, 33), 10)
        cutoff = 88_000 if self.mode == "wfm" else 8_000 if self.mode in ("fm", "am") else 3_500
        taps = 81 if self.mode == "wfm" else 121
        self.second = _CausalDecimator(_lowpass_taps(cutoff, 240_000, taps), 5)
        self.previous = 0j
        self._warmup_blocks = 2  # ~34 ms: avoid causal-filter startup transients
        # A normalized 20 ms FIR tail closely matches the one-pole deemphasis
        # filter, while vectorized block filtering avoids a 48k/s Python loop
        # on the CM4. Preserving the old tail prevents inter-block crackle.
        tau = 75e-6 if self.mode == "fm" else 50e-6
        alpha = float(np.exp(-1.0 / (tau * AUDIO_SR)))
        h = (1.0 - alpha) * alpha ** np.arange(960, dtype=np.float32)
        self.deemph_taps = (h / h.sum()).astype(np.float32)
        self.deemph_tail = np.zeros(len(self.deemph_taps) - 1, dtype=np.float32)
        self.level = 0.06
        self.gain = 1.0

    def _deemphasize(self, audio):
        if not len(audio):
            return audio
        ext = np.concatenate([self.deemph_tail, audio.astype(np.float32)])
        full = np.convolve(ext, self.deemph_taps, mode="full")
        count = len(self.deemph_taps)
        out = full[count - 1 : count - 1 + len(audio)]
        self.deemph_tail = ext[-len(self.deemph_tail) :].copy()
        return out.astype(np.float32)

    def process(self, iq):
        """Demodulate an arbitrary-sized IQ block, returning float mono PCM."""
        x = self.second.process(self.first.process(iq))
        if self._warmup_blocks and len(x):
            self._warmup_blocks -= 1
            self.previous = x[-1]
            return np.zeros(0, dtype=np.float32)
        if len(x) == 0:
            return np.zeros(0, dtype=np.float32)
        if self.mode in ("fm", "wfm"):
            base = np.concatenate([np.asarray([self.previous], dtype=np.complex64), x])
            product = base[1:] * np.conj(base[:-1])
            instant_hz = np.angle(product).astype(np.float32) * (AUDIO_SR / (2.0 * np.pi))
            deviation = 75_000.0 if self.mode == "wfm" else 5_000.0
            audio = instant_hz / deviation
            audio -= float(audio.mean())
            audio = self._deemphasize(audio)
        elif self.mode == "am":
            envelope = np.abs(x).astype(np.float32)
            carrier = max(float(envelope.mean()), 0.005)
            audio = (envelope - carrier) / carrier
        else:
            # With the tuner centered on the suppressed-carrier frequency,
            # the real component of the analytic baseband recovers SSB audio.
            audio = np.real(x).astype(np.float32)
        self.previous = x[-1]
        # Gentle automatic level control. The classifier can therefore see a
        # useful signal level on SSB as well as FM without amplifying silence
        # to full scale. Its amplitude envelope is smoothed across blocks.
        rms = float(np.sqrt(np.mean(audio * audio))) if len(audio) else 0.0
        self.level = 0.96 * self.level + 0.04 * max(rms, 0.00005)
        desired = float(np.clip(0.06 / self.level, 0.1, 32.0))
        self.gain = 0.93 * self.gain + 0.07 * desired
        audio = audio * self.gain
        return np.clip(audio, -1.0, 1.0).astype(np.float32)


class IQDemodProcess:
    """Popen-shaped direct-IQ process. The caller owns the shared SDR device."""

    def __init__(self, dev, tune_hz, mode):
        self.dev = dev
        self.tune_hz = float(tune_hz)
        self.mode = mode
        self.error = None
        self.returncode = None
        self._stop_event = threading.Event()
        self._iq_queue = queue.Queue(maxsize=48)  # at most ~0.82 s buffering
        self._stream_done = object()
        read_fd, self._write_fd = os.pipe()
        self.stdout = os.fdopen(read_fd, "rb", buffering=0)
        self.dev.set_freq(int(round(tune_hz)))
        self._thread = threading.Thread(
            target=self._run, name=f"hamscan-iq-{mode}", daemon=True
        )
        self._read_thread = threading.Thread(
            target=self._read_iq, name=f"hamscan-iq-read-{mode}", daemon=True
        )
        self._thread.start()
        self._read_thread.start()

    def _close_write(self):
        fd, self._write_fd = self._write_fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _read_iq(self):
        """Read I/Q while a different core filters the preceding block."""
        try:
            while not self._stop_event.is_set():
                iq = self.dev.read_bytes(IQ_BLOCK)
                while not self._stop_event.is_set():
                    try:
                        self._iq_queue.put(iq, timeout=0.2)
                        break
                    except queue.Full:
                        continue
        except Exception as exc:
            if not self._stop_event.is_set():
                self.error = str(exc)
        finally:
            while not self._stop_event.is_set():
                try:
                    self._iq_queue.put(self._stream_done, timeout=0.2)
                    break
                except queue.Full:
                    continue

    def _run(self):
        demod = Demodulator(self.mode)
        try:
            while not self._stop_event.is_set() and self._write_fd is not None:
                try:
                    iq = self._iq_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                if iq is self._stream_done:
                    break
                audio = demod.process(iq)
                raw = float_to_s16_bytes(audio)
                if self._write_fd is None:
                    break
                os.write(self._write_fd, raw)
        except Exception as exc:
            if not self._stop_event.is_set():
                self.error = str(exc)
        finally:
            if self.error:
                self.returncode = 1
            else:
                self.returncode = 0
            self._close_write()

    def poll(self):
        return self.returncode

    def terminate(self):
        self._stop_event.set()

    def wait(self, timeout=None):
        self._read_thread.join(timeout)
        self._thread.join(timeout)
        if self._read_thread.is_alive() or self._thread.is_alive():
            raise subprocess.TimeoutExpired("iq-demod", timeout)
        return self.returncode

    def kill(self):
        self._stop_event.set()
        # A blocked writer must not wait for a reader after Stop Scan.
        self._close_write()
        try:
            self._read_thread.join(0.25)
            self._thread.join(0.25)
        except Exception:
            pass

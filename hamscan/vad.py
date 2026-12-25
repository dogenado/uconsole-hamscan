"""Optional Silero ONNX voice detection with a heuristic fallback.

Uses only NumPy and onnxruntime (no PyTorch). Model input/output conventions
follow the upstream Silero VAD v6.2.3 documentation: recurrent state is reset
for each independent verification clip, and each frame includes 64 samples of
preceding context at 16 kHz.
"""

from pathlib import Path
import time

import numpy as np

from dsp import classify_audio

MODEL_PATH = Path(__file__).resolve().parent / "models" / "silero_vad.onnx"


def resample_48k_to_16k(x):
    """Low-pass before 3:1 decimation; plain x[::3] aliases RF hiss."""
    x = np.asarray(x, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if len(x) == 0:
        return x
    n = np.arange(33, dtype=np.float32) - 16.0
    cutoff = 6800.0
    sinc = np.sinc(n * (2.0 * cutoff / 48000.0))
    taps = sinc * np.hanning(33).astype(np.float32)
    taps /= max(float(taps.sum()), 1e-12)
    return np.convolve(x, taps.astype(np.float32), mode="same")[::3].astype(np.float32)


def activity_from_probabilities(probabilities, threshold=0.5):
    """Return VAD metrics with 0.2 s minimum run and <=128 ms gap bridging."""
    p = np.asarray(probabilities, dtype=np.float32)
    if len(p) == 0:
        return {
            "vad_speech": 0.0,
            "vad_voiced_s": 0.0,
            "vad_active_s": 0.0,
            "vad_mean": 0.0,
            "vad_max": 0.0,
            "vad_frames": 0.0,
        }
    raw = p >= float(threshold)
    active = raw.copy()
    # Bridge short pauses (up to 4*32 ms) only when bounded by speech.
    i = 0
    while i < len(active):
        if active[i]:
            i += 1
            continue
        j = i
        while j < len(active) and not active[j]:
            j += 1
        if i > 0 and j < len(active) and j - i <= 4:
            active[i:j] = True
        i = j
    longest = current = 0
    for flag in active:
        current = current + 1 if flag else 0
        longest = max(longest, current)
    frame_seconds = 0.032
    required = int(np.ceil(0.20 / frame_seconds))
    # Bridging tolerates syllable gaps, but isolated one-frame noise bursts
    # must not be joined into a fake 200+ ms speech run.
    speech = longest >= required and int(raw.sum()) >= 5
    return {
        "vad_speech": float(speech),
        "vad_voiced_s": float(raw.sum()) * frame_seconds,
        "vad_active_s": float(longest) * frame_seconds,
        "vad_mean": float(p.mean()),
        "vad_max": float(p.max()),
        "vad_frames": float(len(p)),
    }


class SileroVAD:
    def __init__(self, path=MODEL_PATH):
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(path), sess_options=opts, providers=["CPUExecutionProvider"]
        )

    def probabilities(self, audio, sr=48000):
        """Independent VAD probabilities for one float audio clip."""
        x = np.asarray(audio, dtype=np.float32)
        if x.ndim > 1:
            x = x.mean(axis=1)
        x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)
        if len(x) == 0:
            return []
        # Match the +48 dB/±1 waveform range expected from S16 demod audio,
        # avoiding numerical problems without boosting ordinary quiet speech.
        x = np.clip(x - float(np.mean(x)), -1.5, 1.5).astype(np.float32)
        if sr == 48000:
            x = resample_48k_to_16k(x)
        elif sr != 16000:
            raise ValueError(f"VAD supports 48 kHz or 16 kHz input, got {sr}")
        state = np.zeros((2, 1, 128), dtype=np.float32)
        context = np.zeros((1, 64), dtype=np.float32)
        sr_tensor = np.array(16000, dtype=np.int64)
        probabilities = []
        chunk_size = 512
        for start in range(0, len(x), chunk_size):
            chunk = x[start : start + chunk_size]
            if len(chunk) < chunk_size:
                chunk = np.pad(chunk, (0, chunk_size - len(chunk)))
            model_input = np.concatenate([context, chunk[np.newaxis, :]], axis=1)
            out, state = self.session.run(
                None, {"input": model_input, "state": state, "sr": sr_tensor}
            )
            probabilities.append(float(np.asarray(out).reshape(-1)[0]))
            context = model_input[:, -64:]
        return probabilities

    def evaluate(self, audio, sr=48000, threshold=0.5):
        started = time.perf_counter()
        p = self.probabilities(audio, sr)
        result = activity_from_probabilities(p, threshold)
        result["vad_ms"] = (time.perf_counter() - started) * 1000.0
        # A small histogram is useful for offline threshold tuning while still
        # keeping JSONL history compact.
        result["vad_probabilities"] = [round(float(x), 3) for x in p]
        return result


class VoiceVerifier:
    """Backend facade used by the scanner for verification and listening."""

    def __init__(self, enabled=True, threshold=0.5, model_path=MODEL_PATH):
        self.enabled = bool(enabled)  # user preference, independent of availability
        self.threshold = float(threshold)
        self.model_path = Path(model_path)
        self.model = None
        self.available = False
        self.error = None
        try:
            self.model = SileroVAD(self.model_path)
            self.available = True
        except Exception as exc:
            self.error = str(exc)

    def backend(self):
        return "silero-vad" if self.enabled and self.available else "heuristic"

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)

    def set_threshold(self, threshold):
        self.threshold = max(0.1, min(0.95, float(threshold)))

    def info(self):
        backend = self.backend()
        return {
            "backend": backend,
            "available": self.available,
            "enabled": self.enabled,
            "threshold": self.threshold,
            "error": self.error,
            "model": str(self.model_path),
        }

    def classify(self, x, sr=48000):
        heuristic_label, metrics = classify_audio(x, sr)
        metrics["heuristic_label"] = heuristic_label
        metrics["voice_backend"] = self.backend()
        if not self.available or not self.enabled:
            return heuristic_label, metrics
        # Tones/CW should not be considered speech, and an all-zero buffer
        # should not waste inference calls. Weak non-zero audio is still fed
        # through VAD because the heuristic amplitude floor may be too strict.
        if heuristic_label == "tone" or metrics.get("rms_raw", 0.0) < 1e-4:
            return heuristic_label, metrics
        try:
            vad = self.model.evaluate(x, sr, self.threshold)
        except Exception as exc:
            # A broken optional runtime must never kill the scanning loop.
            self.error = str(exc)
            self.available = False
            metrics["voice_backend"] = "heuristic"
            metrics["vad_error"] = str(exc)
            return heuristic_label, metrics
        probabilities = vad.pop("vad_probabilities")
        metrics.update(vad)
        metrics["vad_probabilities"] = probabilities
        if heuristic_label == "digital":
            # Keep real modem/digital labeling distinct from analog speech and
            # preserve the existing stop_on_digital behavior.
            return "digital", metrics
        if vad["vad_speech"] >= 0.5:
            return "voice", metrics
        return ("silence" if heuristic_label == "silence" else "noise"), metrics

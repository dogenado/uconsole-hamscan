"""Audio classification helpers for HamScan.

The scanner does not stop on just any RF carrier: it demodulates the candidate
with rtl_fm for a couple of seconds and checks whether the audio looks like
voice traffic (speech has syllables/pauses and voice-band energy) rather than
an idle repeater, static, a constant tone or a digital modem.
"""

import numpy as np

SR = 48000


def _bandpass_fft(x, sr, f_lo=250.0, f_hi=3800.0):
    """Zero-phase FFT bandpass (fast enough for 1-3 second buffers)."""
    n = len(x)
    if n == 0:
        return x
    X = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    X[(freqs < f_lo) | (freqs > f_hi)] = 0.0
    return np.fft.irfft(X, n)


def _frames_rms(x, frame, hop):
    if len(x) < frame:
        return np.array([float(np.sqrt(np.mean(x * x)))]) if len(x) else np.array([])
    n = 1 + (len(x) - frame) // hop
    idx = np.arange(frame)[None, :] + hop * np.arange(n)[:, None]
    fr = x[idx]
    return np.sqrt(np.mean(fr * fr, axis=1))


def audio_metrics(x, sr=SR):
    x = np.asarray(x, dtype=np.float64)
    if x.ndim > 1:
        x = x.mean(axis=1)
    x = x - np.mean(x) if len(x) else x
    rms_raw = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
    if len(x) < int(0.25 * sr) or rms_raw < 1e-5:
        return {
            "rms_raw": rms_raw,
            "rms_voice": 0.0,
            "dyn_db": 0.0,
            "cv": 0.0,
            "active_frac": 0.0,
            "flatness": 0.0,
            "tone_ratio": 0.0,
            "frame_rms": [],
            "label": "silence",
        }
    v = _bandpass_fft(x, sr)
    rms_voice = float(np.sqrt(np.mean(v * v)))
    frame = int(0.020 * sr)
    hop = int(0.010 * sr)
    frms = _frames_rms(v, frame, hop)
    if len(frms) == 0:
        frms = np.array([rms_voice])
    floor = float(np.percentile(frms, 10))
    p95 = float(np.percentile(frms, 95))
    peak = float(np.max(frms))
    mean = float(np.mean(frms))
    eps = 1e-7
    dyn_db = 20.0 * np.log10((max(p95, eps)) / (max(floor, eps)))
    cv = float(np.std(frms) / (mean + eps))
    thresh_active = floor + 0.25 * max(p95 - floor, 0.0)
    active_frac = float(np.mean(frms > thresh_active))
    # spectral flatness of the active audio (voice band 300-3400)
    seg_len = min(len(v), int(1.5 * sr))
    seg = v[:seg_len] * np.hanning(seg_len)
    P = np.abs(np.fft.rfft(seg)) ** 2
    f = np.fft.rfftfreq(seg_len, 1.0 / sr)
    band = P[(f >= 300) & (f <= 3400)]
    if len(band) and band.sum() > 0:
        band_safe = band + 1e-18
        flatness = float(np.exp(np.mean(np.log(band_safe))) / np.mean(band_safe))
    else:
        flatness = 0.0
    # strongest bin fraction (tones have a huge fraction in one bin)
    tone_ratio = float(band.max() / band.sum()) if len(band) and band.sum() > 0 else 0.0

    label = "noise"
    if rms_voice < 0.0018:
        label = "silence"
    elif flatness < 0.015 or tone_ratio > 0.35:
        # steady carrier / courtesy tone / CW carrier (no voice content)
        label = "tone"
    elif dyn_db < 6.5:
        if rms_voice > 0.06 and flatness > 0.5:
            label = "digital"
        else:
            label = "noise"
    elif cv < 0.45 or active_frac > 0.95 or active_frac < 0.08:
        label = "noise"
    elif dyn_db >= 8.0 and 0.10 <= active_frac <= 0.94 and 0.02 <= flatness <= 0.50:
        label = "voice"
    else:
        label = "noise"
    return {
        "rms_raw": rms_raw,
        "rms_voice": rms_voice,
        "dyn_db": float(dyn_db),
        "cv": cv,
        "active_frac": active_frac,
        "flatness": flatness,
        "tone_ratio": tone_ratio,
        "frame_rms": frms.tolist(),
        "label": label,
    }


def classify_audio(x, sr=SR):
    m = audio_metrics(x, sr)
    return m["label"], m


def s16_to_float(data):
    return np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0


def float_to_s16_bytes(x):
    return np.clip(x, -1.0, 1.0).astype("<f4").__mul__(32767.0).astype("<i2").tobytes()

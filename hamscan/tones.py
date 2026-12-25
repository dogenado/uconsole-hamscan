"""CTCSS and DCS identification from 48 kHz FM discriminator audio."""

from functools import lru_cache

import numpy as np

CTCSS_FREQUENCIES = (
    67.0, 69.3, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5,
    94.8, 97.4, 100.0, 103.5, 107.2, 110.9, 114.8, 118.8, 123.0,
    127.3, 131.8, 136.5, 141.3, 146.2, 151.4, 156.7, 159.8, 162.2,
    165.5, 167.9, 171.3, 173.8, 177.3, 179.9, 183.5, 186.2, 189.9,
    192.8, 196.6, 199.5, 203.5, 206.5, 210.7, 218.1, 225.7, 229.1,
    233.6, 241.8, 250.3, 254.1,
)
# Common EIA land-mobile codes. Rotation/polarity aliases are tracked rather
# than hidden: on-air bit patterns cannot always distinguish them.
DCS_CODES = tuple(int(code, 8) for code in (
    "023 025 026 031 032 036 043 047 051 053 054 065 071 072 073 074 "
    "114 115 116 122 125 131 132 134 143 145 152 155 156 162 165 172 174 "
    "205 212 223 225 226 243 244 245 246 251 252 255 261 263 265 266 271 "
    "274 306 311 315 325 331 332 343 346 351 356 364 365 371 411 412 413 "
    "423 426 431 432 445 446 452 454 455 462 464 465 466 503 506 516 523 "
    "526 532 546 565 606 612 624 627 631 632 654 662 664 703 712 723 731 "
    "732 734 743 754"
).split())
DCS_RATE = 134.4


def dcs_codeword(code):
    """Return the 23 transmitted bits, with bit zero sent first."""
    code = int(code)
    if not 0 <= code <= 0o777:
        raise ValueError("DCS code must be three octal digits")
    data = code | (1 << 11)
    reg = 0
    # Golay(23,12), generator 0xAE3, systematic over the transmit order.
    for i in range(12):
        feedback = ((data >> i) & 1) ^ ((reg >> 10) & 1)
        reg = (reg << 1) & 0x7ff
        if feedback:
            reg ^= 0xae3 & 0x7ff
    word = data
    for i in range(11):
        word |= ((reg >> (10 - i)) & 1) << (12 + i)
    return word


@lru_cache(maxsize=1)
def _dcs_targets():
    weights = (1 << np.arange(23, dtype=np.uint32)).astype(np.uint32)
    rows = []
    for code in DCS_CODES:
        word = dcs_codeword(code)
        for rotation in range(23):
            msb = (word >> 22) & 1
            rows.append(int(word))
            word = ((word << 1) | msb) & ((1 << 23) - 1)
    # Codes × rotations, plus the bit weights shared by all targets.
    targets = np.asarray(rows, dtype=np.uint32).reshape(len(DCS_CODES), 23)
    target_bits = ((targets[:, :, None] >> np.arange(23)) & 1).astype(np.uint8)
    return targets, target_bits, weights


def _ctcss_candidates(x, sr=48000):
    x = np.asarray(x, dtype=np.float64)
    if len(x) < int(0.45 * sr):
        return {}
    sr = int(sr)
    # Moving-average decimation suppresses RF/voice-band content without an
    # external scipy dependency. The first null is at 3 kHz, far above CTCSS.
    used = len(x) - len(x) % 16
    if used != len(x):
        x = x[:used]
    dec = x.reshape(-1, 16).mean(axis=1)
    dec = dec - np.mean(dec)
    dec = dec * np.hanning(len(dec))
    dec_sr = sr / 16.0
    power = np.abs(np.fft.rfft(dec)) ** 2
    freqs = np.fft.rfftfreq(len(dec), 1.0 / dec_sr)
    result = {}
    for freq in CTCSS_FREQUENCIES:
        center = int(round(freq * len(dec) / dec_sr))
        left = max(1, center - 1)
        peak = float(np.max(power[left:center + 2]))
        local = (freqs >= max(45.0, freq - 8.0)) & (freqs <= freq + 8.0)
        local[np.abs(freqs - freq) <= max(1.5, 1.5 * dec_sr / len(dec))] = False
        floor = float(np.median(power[local])) if np.any(local) else 0.0
        contrast = 10.0 * np.log10((peak + 1e-30) / (floor + 1e-30))
        result[freq] = (peak, contrast)
    return result


def detect_ctcss(x, sr=48000):
    """Return a CTCSS detection only when the tone is stable across halves."""
    x = np.asarray(x)
    halves = [x, x[:len(x) // 2], x[len(x) // 2:]]
    spectra = [_ctcss_candidates(part, sr) for part in halves]
    if not all(spectra):
        return None
    ranked = sorted(CTCSS_FREQUENCIES, key=lambda f: spectra[0][f][0], reverse=True)
    freq = ranked[0]
    if any(max(s, key=lambda f: s[f][0]) != freq for s in spectra[1:]):
        return None
    contrast = min(spectra[0][freq][1], spectra[1][freq][1], spectra[2][freq][1])
    if contrast < 9.0:
        return None
    return {
        "kind": "ctcss",
        "frequency": float(freq),
        "contrast_db": round(float(contrast), 1),
        "confidence": round(min(1.0, max(0.0, (contrast - 8.0) / 16.0)), 2),
        "summary": f"CTCSS {freq:.1f} Hz",
    }


def _lowpass_resample_dcs(x, sr):
    x = np.asarray(x, dtype=np.float64)
    n = len(x)
    if n < int(0.7 * sr):
        return np.zeros(0)
    spectrum = np.fft.rfft(x - np.mean(x))
    frequencies = np.fft.rfftfreq(n, 1.0 / float(sr))
    spectrum[np.abs(frequencies) > 250.0] = 0.0
    low = np.fft.irfft(spectrum, n)
    # Ten output samples per bit makes the four phase clocks inexpensive and
    # deterministic; interpolation follows, not precedes, voice suppression.
    out_n = int(n * (DCS_RATE * 10.0) / float(sr))
    if out_n < 300:
        return np.zeros(0)
    old_t = np.arange(n) / float(sr)
    new_t = np.arange(out_n) / (DCS_RATE * 10.0)
    return np.interp(new_t, old_t, low)


def _recover_bits(filtered, inverted=False):
    if filtered.size < 300:
        return np.zeros(0, dtype=np.uint8)
    # Track high/low extremes to tolerate an off-centre discriminator's DC.
    hi, lo = np.percentile(filtered, (99.0, 1.0))
    if hi - lo < 1e-5:
        return np.zeros(0, dtype=np.uint8)
    midpoint = (hi + lo) / 2.0
    best = None
    for offset in (0, 2, 5, 7):
        blocks = [filtered[start:start + 10] for start in range(offset, len(filtered) - 9, 10)]
        if len(blocks) < 46:
            continue
        levels = np.asarray([block.mean() for block in blocks])
        bits = (levels > midpoint).astype(np.uint8)
        if inverted:
            bits = 1 - bits
        if best is None:
            best = []
        best.append(bits)
    return best or []


def detect_dcs(x, sr=48000, min_match=0.72):
    """Identify a repeated DCS word, recovering arbitrary phase and polarity."""
    filtered = _lowpass_resample_dcs(x, sr)
    if not len(filtered):
        return None
    targets, _target_bits, weights = _dcs_targets()
    best = None
    for polarity, inverted in (("N", False), ("I", True)):
        for bits in _recover_bits(filtered, inverted=inverted):
            windows = np.lib.stride_tricks.sliding_window_view(bits, 23)
            if len(windows) < 12:
                continue
            words = windows.astype(np.uint32) @ weights
            xor = words[:, None, None] ^ targets[None, :, :]
            distances = _popcount(xor)
            matches = distances.min(axis=2) <= 2
            scores = matches.mean(axis=0)
            phase_best = int(np.argmax(scores))
            score = float(scores[phase_best])
            if best is None or score > best[0]:
                best = (score, polarity, scores)
    if best is None or best[0] < min_match:
        return None
    score, polarity, scores = best
    code_index = int(np.argmax(scores))
    aliases = [
        f"{code:03o}" for code, value in zip(DCS_CODES, scores)
        if value >= max(min_match, score - 0.025)
    ]
    code = DCS_CODES[code_index]
    result = {
        "kind": "dcs",
        "code": f"{code:03o}",
        "polarity": polarity,
        "confidence": round(score, 2),
        "summary": f"DCS {code:03o}{polarity}",
    }
    if len(aliases) > 1:
        result["aliases"] = aliases
        result["summary"] += " (" + "/".join(aliases) + ")"
    return result


# A 256-entry table plus shifts is much smaller than an 8-million-entry table.
_POP8 = np.array([int(value).bit_count() for value in range(256)], dtype=np.uint8)


def _popcount(values):
    values = np.asarray(values, dtype=np.uint32)
    return (
        _POP8[values & 0xff] + _POP8[(values >> 8) & 0xff]
        + _POP8[(values >> 16) & 0xff]
    )


# Replace the lookup name used by the hot loop without allocating at detection.
_POPCOUNT = _popcount


def detect_subaudible(x, sr=48000):
    """Prefer an actual DCS codeword; otherwise report a stable CTCSS tone."""
    dcs = detect_dcs(x, sr)
    if dcs:
        return dcs
    return detect_ctcss(x, sr)


def tone_summary(tone):
    if not tone:
        return ""
    return str(tone.get("summary") or "")

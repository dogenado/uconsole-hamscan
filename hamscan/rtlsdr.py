"""Minimal ctypes binding to librtlsdr + spectrum helpers for HamScan.

No pyrtlsdr dependency; uses the librtlsdr shared library installed with
rtl-sdr / sdrpp-brown.
"""

import ctypes
import ctypes.util
import numpy as np

DEFAULT_RATE = 2_400_000
FFT_SIZE = 8192


class RtlSdrError(RuntimeError):
    pass


def _find_library():
    for name in ("librtlsdr.so.0", "librtlsdr.so", ctypes.util.find_library("rtlsdr")):
        if not name:
            continue
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    raise RtlSdrError("librtlsdr not found (install rtl-sdr / librtlsdr0)")


class RtlSdr:
    def __init__(self, index=0, rate=DEFAULT_RATE, ppm=0, gain_db=None, auto_gain=True):
        self.lib = _find_library()
        self._setup_signatures()
        self.dev = ctypes.c_void_p()
        self.rate = int(rate)
        self.index = index
        self.ppm = int(ppm)
        self.gain_db = gain_db
        self.auto_gain = auto_gain
        self.freq = 0
        err = self.lib.rtlsdr_open(ctypes.byref(self.dev), ctypes.c_uint32(index))
        if err < 0 or not self.dev:
            raise RtlSdrError(
                f"Could not open RTL-SDR device {index} (err {err}). "
                "Is SDR++ Brown or another SDR program using it?"
            )
        self._check(self.lib.rtlsdr_set_sample_rate(self.dev, self.rate), "set_sample_rate")
        self.actual_rate = int(self.lib.rtlsdr_get_sample_rate(self.dev))
        # Note: this librtlsdr build enables direct sampling briefly after
        # set_sample_rate; the first set_center_freq call switches it off and
        # tunes the R820T2.  Do not call rtlsdr_set_direct_sampling here -- the
        # vendor build's helper leaves the register in the wrong state.
        if self.ppm:
            self.lib.rtlsdr_set_freq_correction(self.dev, self.ppm)
        self.set_gain(auto=auto_gain, gain_db=gain_db)
        self._check(self.lib.rtlsdr_reset_buffer(self.dev), "reset_buffer")

    def _setup_signatures(self):
        lib = self.lib
        lib.rtlsdr_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32]
        lib.rtlsdr_open.restype = ctypes.c_int
        lib.rtlsdr_close.argtypes = [ctypes.c_void_p]
        lib.rtlsdr_close.restype = ctypes.c_int
        lib.rtlsdr_set_sample_rate.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.rtlsdr_set_sample_rate.restype = ctypes.c_int
        lib.rtlsdr_get_sample_rate.argtypes = [ctypes.c_void_p]
        lib.rtlsdr_get_sample_rate.restype = ctypes.c_uint32
        lib.rtlsdr_set_center_freq.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.rtlsdr_set_center_freq.restype = ctypes.c_int
        lib.rtlsdr_get_center_freq.argtypes = [ctypes.c_void_p]
        lib.rtlsdr_get_center_freq.restype = ctypes.c_uint32
        lib.rtlsdr_set_freq_correction.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.rtlsdr_set_freq_correction.restype = ctypes.c_int
        lib.rtlsdr_set_tuner_gain_mode.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.rtlsdr_set_tuner_gain_mode.restype = ctypes.c_int
        lib.rtlsdr_set_tuner_gain.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.rtlsdr_set_tuner_gain.restype = ctypes.c_int
        lib.rtlsdr_get_tuner_gains.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        lib.rtlsdr_get_tuner_gains.restype = ctypes.c_int
        lib.rtlsdr_reset_buffer.argtypes = [ctypes.c_void_p]
        lib.rtlsdr_reset_buffer.restype = ctypes.c_int
        lib.rtlsdr_read_sync.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.rtlsdr_read_sync.restype = ctypes.c_int
        if hasattr(lib, "rtlsdr_set_direct_sampling"):
            lib.rtlsdr_set_direct_sampling.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.rtlsdr_set_direct_sampling.restype = ctypes.c_int
        if hasattr(lib, "rtlsdr_set_agc_mode"):
            lib.rtlsdr_set_agc_mode.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.rtlsdr_set_agc_mode.restype = ctypes.c_int

    def _check(self, err, what):
        if err < 0:
            raise RtlSdrError(f"RTL-SDR {what} failed (err {err})")

    def set_gain(self, auto=True, gain_db=None):
        lib = self.lib
        if auto or gain_db is None:
            self._check(lib.rtlsdr_set_tuner_gain_mode(self.dev, 0), "auto gain")
            if hasattr(lib, "rtlsdr_set_agc_mode"):
                lib.rtlsdr_set_agc_mode(self.dev, 1)
        else:
            # pick the closest supported gain
            n = lib.rtlsdr_get_tuner_gains(self.dev, None)
            if n > 0:
                arr = (ctypes.c_int * n)()
                lib.rtlsdr_get_tuner_gains(self.dev, arr)
                gains = list(arr)
                target = int(round(gain_db * 10))
                chosen = min(gains, key=lambda g: abs(g - target))
            else:
                chosen = int(round(gain_db * 10))
            self._check(lib.rtlsdr_set_tuner_gain_mode(self.dev, 1), "manual gain mode")
            self._check(lib.rtlsdr_set_tuner_gain(self.dev, chosen), "manual gain")
            if hasattr(lib, "rtlsdr_set_agc_mode"):
                lib.rtlsdr_set_agc_mode(self.dev, 0)

    def set_freq(self, freq):
        freq = int(round(freq))
        err = self.lib.rtlsdr_set_center_freq(self.dev, ctypes.c_uint32(freq))
        if err < 0:
            raise RtlSdrError(f"Could not tune RTL-SDR to {freq/1e6:.3f} MHz (err {err})")
        self.freq = freq
        self.lib.rtlsdr_reset_buffer(self.dev)

    def read_bytes(self, n_iq):
        """Read exactly n IQ pairs, return complex64 array."""
        n_iq = int(n_iq)
        # librtlsdr read size is int; cap single call and loop
        out = np.empty(n_iq, dtype=np.complex64)
        filled = 0
        buf = ctypes.create_string_buffer(262144 * 2)
        n_read = ctypes.c_int(0)
        remaining = n_iq
        while remaining > 0:
            want = min(remaining, 262144)
            err = self.lib.rtlsdr_read_sync(self.dev, buf, want * 2, ctypes.byref(n_read))
            if err < 0:
                raise RtlSdrError(f"RTL-SDR read failed (err {err})")
            got = n_read.value // 2
            if got <= 0:
                raise RtlSdrError("RTL-SDR read returned no data")
            raw = np.frombuffer(buf.raw, dtype=np.uint8, count=got * 2)
            i = raw[0::2].astype(np.float32) - 127.5
            q = raw[1::2].astype(np.float32) - 127.5
            out[filled : filled + got] = (i + 1j * q) * (1.0 / 128.0)
            filled += got
            remaining -= got
        return out

    def close(self):
        if getattr(self, "dev", None):
            try:
                self.lib.rtlsdr_close(self.dev)
            finally:
                self.dev = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


# ---------------------------------------------------------------------------
# Spectrum scanning helpers


def chunk_centers(start, stop, span=2_000_000, overlap=60_000):
    """Return evenly spaced tune centers covering [start, stop] with overlap."""
    width = stop - start
    if width <= span:
        return [(start + stop) / 2.0]
    max_step = max(1.0, span - overlap)
    n_steps = int(np.ceil((width - span) / max_step))
    n_steps = max(1, n_steps)
    first = start + span / 2.0
    last = stop - span / 2.0
    return [float(x) for x in np.linspace(first, last, n_steps + 1)]


def capture_spectrum(dev, center, dwell=0.18, fft_size=FFT_SIZE, trim=50_000):
    """Tune to center, capture dwell seconds, return (freqs_hz, psd_linear, meta).

    freqs is absolute RF frequency; psd is averaged |FFT|^2 per bin (linear).
    Only bins inside center +/- (rate/2 - trim) are returned.
    """
    rate = dev.actual_rate
    dev.set_freq(center)
    # flush a little after retune
    dev.read_bytes(8192)
    n_total = max(fft_size * 2, int(rate * dwell))
    n_seg = max(1, n_total // fft_size)
    n_iq = n_seg * fft_size
    iq = dev.read_bytes(n_iq)
    win = np.hanning(fft_size).astype(np.float32)
    # normalize window power
    win_norm = float(np.sum(win * win))
    acc = np.zeros(fft_size, dtype=np.float64)
    for k in range(n_seg):
        block = iq[k * fft_size : (k + 1) * fft_size]
        spec = np.fft.fftshift(np.fft.fft(block * win))
        # fftshift of full fft then take positive freqs? Simpler: use full fftshifted magnitude, keep full range
        p = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float64)
        acc += p
    acc /= max(1, n_seg) * win_norm
    # The R820T2 produces a narrow DC-offset spike at the tuned center.
    # Replace the middle few bins with a local median so it never becomes a
    # candidate or drags the noise-floor estimate.
    kc = fft_size // 2
    near = np.concatenate([acc[kc - 20 : kc - 4], acc[kc + 5 : kc + 21]])
    acc[kc - 3 : kc + 4] = float(np.median(near)) if near.size else float(np.median(acc))
    # Full fftshifted spectrum: bins from -rate/2 to +rate/2
    offsets = np.fft.fftshift(np.fft.fftfreq(fft_size, d=1.0 / rate))
    freqs = center + offsets
    mask = np.abs(offsets) <= (rate / 2.0 - trim)
    return freqs[mask], acc[mask], {"center": center, "rate": rate, "df": rate / fft_size, "dwell": dwell}


def _local_floor(psd, block=96):
    """Smooth local noise-floor estimate (median in ~28 kHz blocks, interpolated)."""
    n = len(psd)
    if n < block * 2:
        return np.full(n, max(float(np.percentile(psd, 40)), 1e-30))
    nb = n // block
    blocks = psd[: nb * block].reshape(nb, block)
    med = np.median(blocks, axis=1)
    centers = (np.arange(nb) + 0.5) * block
    floor = np.interp(np.arange(n), centers, med)
    return np.maximum(floor, 1e-30)


def _channel_snr(f, p, floor, fc, width):
    m = np.abs(f - fc) <= width / 2.0
    if not m.any():
        return -99.0
    fl = float(floor[m].mean()) if np.ndim(floor) else float(floor)
    return float(10.0 * np.log10(max(float(p[m].mean()), 1e-30) / max(fl, 1e-30)))


def _refine_center(f, p, floor, i, k, df):
    """Estimate the signal's centre from its occupied bandwidth, not one channel.

    A fixed 3 kHz/12.5 kHz window can sit on either shoulder of a wider signal
    and bias the reported frequency by several kHz.  Take the contiguous
    above-threshold region around the strongest bin and compute its
    power-weighted centroid instead.
    """
    n = len(p)
    mid = int(round(i + k / 2.0))
    half = max(k, int(round(20_000.0 / df)))
    a = max(0, mid - half)
    b = min(n, mid + half)
    if b - a < 3:
        return float(f[i] + (k - 1) * df / 2.0)
    excess = np.maximum(p[a:b] - floor[a:b], 0.0)
    if excess.max() <= 0:
        return float(f[i] + (k - 1) * df / 2.0)
    jmax = int(np.argmax(excess))
    thresh = 0.30 * excess[jmax]
    l = jmax
    while l > 0 and excess[l - 1] >= thresh:
        l -= 1
    r = jmax
    while r < len(excess) - 1 and excess[r + 1] >= thresh:
        r += 1
    segp = excess[l : r + 1]
    segf = f[a + l : a + r + 1]
    tot = float(segp.sum())
    if tot <= 0:
        return float(f[i] + (k - 1) * df / 2.0)
    return float(np.sum(segf * segp) / tot)


def find_candidates(freqs, psd, lo, hi, threshold_db=7.0, max_candidates=4):
    """Channelize PSD and return candidate peaks [(freq, snr_db, width), ...].

    Channelization runs on the *whole* captured chunk, then results are limited
    to [lo, hi].  That avoids boundary-truncation artifacts at band/channel
    edges.  A local (CFAR-like) noise floor handles R820T2 passband tilt.
    Very narrow spikes (spur comb, DC spike, constant tones) are rejected by
    comparing energy in an 800 Hz channel with the wider ones.
    """
    if len(psd) == 0:
        return [], 0.0
    df = float(freqs[1] - freqs[0]) if len(freqs) > 1 else 1.0
    f = freqs
    p = psd
    floor_spec = _local_floor(p)
    floor_scalar = float(np.median(floor_spec))
    raw = []
    for width in (12_500, 3_000):
        k = max(1, int(round(width / df)))
        if k >= len(p):
            continue
        cs = np.concatenate([[0.0], np.cumsum(p)])
        ch = (cs[k:] - cs[:-k]) / k  # mean power in each channel
        fcs = np.concatenate([[0.0], np.cumsum(floor_spec)])
        fl_ch = (fcs[k:] - fcs[:-k]) / k
        centers = f[: len(ch)] + (k - 1) * df / 2.0
        snr_db = 10.0 * np.log10(np.maximum(ch, 1e-30) / np.maximum(fl_ch, 1e-30))
        in_band = (centers >= lo) & (centers <= hi)
        above = np.where((snr_db >= max(4.0, threshold_db - 2.0)) & in_band)[0]
        if len(above) == 0:
            continue
        order = above[np.argsort(snr_db[above])[::-1]]
        picked = []
        min_sep_bins = max(1, int(round((width * 0.6) / df)))
        for i in order:
            if any(abs(i - j) < min_sep_bins for j in picked):
                continue
            picked.append(i)
            fc = _refine_center(f, p, floor_spec, i, k, df)
            raw.append((fc, float(snr_db[i]), width))
            if len(picked) >= 16:
                break
    candidates = []
    for fc, _snr, width in raw:
        if not (lo <= fc <= hi):
            continue
        snr_wide = _channel_snr(f, p, floor_spec, fc, 12_500)
        snr_mid = _channel_snr(f, p, floor_spec, fc, 3_000)
        snr_narrow = _channel_snr(f, p, floor_spec, fc, 800)
        best = max(snr_wide, snr_mid)
        if best < threshold_db:
            continue
        # pure/narrow spurs: energy concentrated well below the 3 kHz
        # voice channel (spur comb, residual DC spike, constant carriers)
        if snr_narrow - snr_mid > 4.0:
            continue
        if (snr_narrow - snr_mid > 2.5) and (snr_narrow - snr_wide > 8.0):
            continue
        eff_snr = snr_wide if snr_wide >= snr_mid else snr_mid
        eff_width = 12_500 if snr_wide >= snr_mid else 3_000
        candidates.append((fc, eff_snr, eff_width))
    candidates.sort(key=lambda x: -x[1])
    merged = []
    for fc, snr, width in candidates:
        if any(abs(fc - m[0]) < 10_500 for m in merged):
            continue
        merged.append((fc, snr, width))
        if len(merged) >= max_candidates:
            break
    noise_db = 10.0 * np.log10(max(floor_scalar, 1e-30))
    return merged, noise_db

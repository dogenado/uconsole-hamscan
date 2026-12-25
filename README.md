# HamScan — uConsole RTL-SDR ham band scanner

A small Tkinter app built for the uConsole (CM4, 1280×720) with the
HackerGadgets RTL-SDR expansion board (R820T2 tuner, 24–1766 MHz).
It scans selected ham bands, checks active signals for actual voice traffic,
and stops and plays the audio when it finds a conversation. It can also hand
the signal over to SDR++ Brown, pre-tuned, with one key press.

## Screenshots

**Idle / band and service picker** — toggle each ham band plus Weather and Emerg services:

![HamScan idle screen](docs/screenshots/idle.png)

**Favorites** — saved channels, restored presets, frequency/mode editing, and saving the active signal:

![HamScan favorite-channel manager](docs/screenshots/favorites.png)

**History and recordings** — checks, hit duration, WAV replay, favoriting and permanent lockouts:

![HamScan history and recordings](docs/screenshots/history.png)

**Channel activity** — hit counts, listening time, recent/busiest sorting and CSV export:

![HamScan channel activity](docs/screenshots/channel-activity.png)

**Detection and audio** — optional neural VAD, its speech threshold, and speaker test:

![HamScan detection and audio settings](docs/screenshots/detection.png)

**Regional/service presets** — switch managed bands and channels without losing custom memories:

![HamScan regional and service presets](docs/screenshots/region-presets.png)

**Band profiles** — per-band threshold and tuner-gain overrides, with individual/global reset:

![HamScan per-band profiles](docs/screenshots/band-profiles.png)

**Scanning and checking a candidate** — spectrum display, live audio verification and persistent log:

![HamScan scanning and checking a candidate](docs/screenshots/scanning.png)

**Listening on a voice signal** — audio monitor, auto-resume countdown, SDR++ hand-off and fine tune:

![HamScan listening view](docs/screenshots/listening.png)

## What it does

- **Regional/service presets** under Detection / audio → Region / presets:
  US/Canada or IARU Region 1-oriented ham ranges, mode segments, calling
  channels, Weather availability and service lists. Managed presets can change
  without deleting custom Favorites, priorities, band profiles or PPM settings.
  National allocations vary within every region; these are receive-only
  starting points, not legal advice.
- Band picker **inside the app** (click each row to toggle it): 12m, 10m, 6m,
  4m, 2m, 1.25m, 70cm, 33cm, 23cm, plus:
  - **Weather** — NOAA Weather Radio channels 162.400–162.550 MHz (NFM, US/Canada).
  - **Emerg** — typical emergency/service channels: CB channel 9 (27.065 MHz AM),
    civil aviation guard (121.500 MHz AM), marine VHF channel 16
    (156.800 MHz FM), military aviation guard (243.000 MHz AM), and GMRS
    channel 20 (462.675 MHz FM). Check your local band plan as allocations vary.
  - **Favs** — saved channels from `favorites.json`: seven NOAA channels,
    aviation/marine/CB/GMRS service channels, and US FM calling channels are
    preloaded. Open **Favorites** to add, rename, remove, or restore channels.
    Frequency and mode are editable; **Save active signal** saves the current
    hit. Enable the Favs band to scan memories (new selections apply next pass).
    **Listen now** manually monitors any entered channel without entering the
    normal scan, and does not auto-resume on its own. **Toggle priority**
    priorities can be checked alongside any selected bands (including when
    Favs itself is off), injected at a GUI-adjustable interval plus on short
    passes. JSON import/export uses `~/hamscan-favorites.json`; CHIRP CSV import
    uses `~/hamscan-favorites.csv`. Imports merge matching frequencies while
    preserving other memories. CHIRP CTCSS/DCS metadata is retained, as are
    priorities through edits, import/export and named-channel updates. Escape
    closes dialogs safely.
  `Common` / `All` / `None` shortcuts are provided; the selection is remembered
  next time.
- Scans each 2 MHz chunk with librtlsdr, builds a spectrum, and picks out
  signals above the noise floor. It automatically rejects the uConsole's
  internal narrow spur comb (≈837 kHz spacing) and remembers it in
  `~/.config/hamscan/spurs.json`.
- A candidate is **verified** by demodulating 1.2 s of audio with `rtl_fm`
  (FM, AM, USB or LSB as appropriate for the band plan). When available, the
  bundled **Silero VAD v6.2.3 ONNX model** classifies 16 kHz receiver audio
  (inference measured around 80–100 ms per 1.2 s candidate on the CM4). The
  model is MIT-licensed, works with `onnxruntime` and NumPy, and does not need
  PyTorch. The original voice-band energy/dynamics classifier remains an
  automatic fallback. Idle repeaters, static, constant tones and spurs are
  rejected, while voice-like hits get a second confirmation window. Confirmed
  FM voice also gets **CTCSS/DCS identification** with patience for slow DCS
  framing. Tone/code identity is metadata only; it never opens squelch or
  overrides VAD. Recovered tone/code and confidence are saved to candidates,
  hits and Favorites. DCS rotation/polarity aliases are shown rather than
  presented as uniquely identifiable codes.
- **Fast in-process I/Q demodulation** (on by default) reuses the open
  RTL-SDR instead of starting `rtl_fm` for every candidate/mode. Polyphase
  filtering computes only retained samples, capture and demodulation run in
  separate threads with bounded buffering, and warm-up suppresses filter
  transients. On the CM4, measured FM/WFM demodulation takes about 43–48% of
  real time and direct candidate checks save roughly 0.8–1.0 seconds compared
  with the previous `rtl_fm` checks. Disable it under Detection / audio to use
  `rtl_fm`; stream/device failures automatically fall back to `rtl_fm`.
- On a voice hit it locks onto the frequency and plays the demodulated audio
  through the uConsole speaker/headphones.
- In listening mode:
  - `Enter` or **RESUME SCAN** returns to scanning (the frequency is skipped
    for 2 minutes so it does not immediately bounce back).
  - **Open in SDR++ Brown** or `S` launches SDR++ Brown full-screen, tuned to
    the same frequency and mode, using a temporary config copy (your normal
    SDR++ Brown config is left untouched). Close SDR++ to return to HamScan,
    which resumes scanning automatically.
  - `−1k` / `+1k` fine-tunes the received frequency (useful for SSB).
  - **Auto-resume when signal ends** is on by default; it resumes scanning
    after the configured hang interval (default 8 s). Manual Listen Now does
    not auto-resume.
  - **Tap the spectrum** to monitor the clicked frequency (snapping to a
    nearby detected peak), or use **Previous** to return to the prior channel.
  - Analog CTCSS/DCS and digital identity appear alongside the frequency/mode.
  - **+ Fav** saves the current frequency/mode as a named memory.
  - **Lockout** permanently skips the current channel and resumes scanning;
    use **History / clips → Clear ALL lockouts** if you want to clear it.
- **Live audio while scanning (unmute)** checkbox (on by default): while
  scanning, each candidate that is checked plays its demodulated audio in
  real time. A first 1.2 s window is checked immediately; a voice-like hit is
  confirmed on a second 1.2 s window before HamScan enters listening mode.
  Once confirmed it keeps playing continuously. This lets you hear what the
  scanner is checking even when the automatic voice test is not convinced.
- **Detection / audio** opens detector and monitor settings: enable/disable
  neural VAD, adjust its independent threshold (0.2–0.8, default 0.5), compare
  fast I/Q demodulation with `rtl_fm`, enable genuine DSD-FME synchronization
  and decoded audio, control speaker-only squelch (0–0.250 RMS, off by
  default), set auto-resume hang time (2–30 s, default 8 s), and play **Test
  beep**. Higher VAD thresholds reject more noise false positives; lower ones
  favor weak/brief speech. Squelch and monitor volume affect only playback,
  never classification or WAV capture. Candidate/hit history stores the backend
  and VAD probabilities for tuning.
- **Signal threshold** slider (5–20 dB over noise floor): lower it for weak
  indoor signals, raise it if you get too many candidates. **Detection / audio
  → Band profiles** adds per-band threshold and R820T2 gain overrides. Changes
  are saved in `state.json` and applied on the next chunk; unspecified bands
  use the global defaults, and priority memories use the Favorites profile.
- **Frequency correction** (`+` / `−` ppm, saved in `state.json`): RTL-SDR
  crystal error shifts every tuned frequency, which matters most at 70 cm /
  23 cm. If a known signal (repeater, NOAA weather channel, broadcast station)
  is received consistently off-frequency, use `+`/`−` to add the correction;
  it is applied to both the spectrum capture and `rtl_fm` verification.
- **Stop on digital** checkbox (off by default) uses the separately installed
  **DSD-FME** decoder when available. Finite candidate probes require actual
  frame synchronization—not just flat-spectrum modem-like audio. Auto probes
  cover DMR, P25, D-Star, YSF and X2-TDMA; digital-shaped candidates also get
  forced NXDN48/96, dPMR and M17 probes. On synchronization, HamScan stops,
  identifies the mode, lets DSD-FME tune that single channel, and plays decoded
  speech through its existing volume, squelch and recording path. If DSD-FME is
  absent, the old audio-shape fallback remains available but supplies no
  decoded digital voice, and Detection / audio says so explicitly. DMR active
  slot, color code, talkgroup and source ID, P25 NAC, NXDN RAN and available
  D-Star callsign/repeater fields are extracted from actual decoder reports
  and merged into the live hit/history. This is not a trunk tracker and does
  not configure or bypass encryption. See the
  [optional decoder setup and notices](docs/dsd-fme.md).
- `Esc` stops scanning/returns to idle. `Q` or **Quit** exits.
- **Test beep** plays a short tone through the same audio path used when a
  signal is found, so you can confirm the uConsole speaker works.
- **Record clips + history** (on by default) writes short mono 48 kHz WAV
  candidates to `~/.config/hamscan/recordings/` and appends receiver audio for
  up to 120 seconds per hit. A 64 MiB quota removes oldest WAVs first.
  **History / clips** lists recent checks and hits with frequency, mode, SNR,
  result and listening duration. Selected clips can be replayed, favorited,
  or permanently locked out. History entries and hit timing are still kept
  when WAV recording is switched off.
- **History / clips → Channel activity** aggregates actual listening hits by
  frequency, with hit count, accumulated listening time, last heard and known
  tone/digital identity. Rejected checks do not inflate activity counts. Open
  a channel directly with Listen now, switch recent/busiest sorting, or export
  `~/hamscan-activity.csv`.
- With **Live audio while scanning** on, you hear each candidate briefly while
  it is being checked (`CHECKING`, amber badge). With it off, HamScan is silent
  while scanning and only plays audio after the badge turns green **LISTENING**
  with `Signal: ... voice detected`.

## How to know it is scanning / listening

- **SCANNING** (blue badge): the spectrum trace redraws every ~0.3 s, the big
  frequency changes as it steps through each 2 MHz chunk, and the status line
  says `Scanning <band> ... pass N`. The header shows `pass N` and how many
  internal spurs are being ignored.
- **CHECKING** (amber badge): a candidate was found; it shows the frequency,
  mode and SNR for the 1.2 s audio verification. Voice-like hits get a second
  1.2 s confirmation window (speech pauses are allowed by also classifying
  both windows together). The log records each rejected candidate as
  `no voice (...)` in the log file, and each completed pass as
  `Pass N complete: ... chunks, ... candidate(s) checked`.
- **LISTENING** (green badge): it stopped on voice, the frequency/mode/SNR and
  **VOICE** appear, the audio-monitor bars move, and the log shows
  `Signal: ... voice detected` and `Audio output started.`
- **Adaptive retries:** a silent or unconfirmed candidate is retried sooner
  than stable noise, with exponential backoff up to 15 minutes; explicit
  lockouts are separate and persistent. Stop → Start clears timed skips but
  keeps permanent lockouts.
- **Persistent log:** `~/.config/hamscan/hamscan.log` records every start,
  pass completion, checked candidate, signal hit, and audio start/failure.
  Run `tail -f ~/.config/hamscan/hamscan.log` to watch it live.
- If you enabled many bands it takes longer per pass; 10m/6m/2m/70cm are the
  usual starting set. Indoor reception may only produce noise/carriers for a
  while — use **Test beep** to verify the speaker independently.

## Files

```
hamscan/
  hamscan.py        entry point
  gui.py            Tkinter UI
  engine.py         scanner state machine, rtl_fm verification, listening, spur comb
  rtlsdr.py         ctypes librtlsdr wrapper + spectrum/channel detection
  iq_demod.py       threaded polyphase analog demodulator + Popen-like stream
  dsd_fme.py        real sync probes, decoded monitor + decoder metadata
  tones.py          CTCSS analysis + clock/polarity/rotation DCS decoder
  regions.py        regional bands, services + managed channel presets
  dsp.py            fallback voice/digital/tone/noise audio classifier
  vad.py            optional Silero inference, resampling, VAD confidence
  models/           pinned Silero VAD v6.2.3 ONNX model + checksum
  bands.py          ham band plans and mode segments
  audio_sink.py     PipeWire/Pulse raw PCM playback helper
  storage.py        favorites, lockouts, JSONL history, bounded WAV clips
  sdrpp_launch.py   launch SDR++ Brown pre-tuned full-screen
tests/test_dsp.py   offline classifier, detector + comb detection checks
tests/test_engine.py  offline verification, retry + device-lifecycle checks
tests/test_storage.py  favorites, lockouts, history + WAV quota checks
tests/test_vad.py   resampling, VAD hysteresis + optional ONNX inference
tests/test_iq_demod.py  analog modes, filter boundaries + pipe lifecycle
tests/test_dsd_fme.py  sync parsing, PCM conversion + decoder metadata/lifecycle
tests/test_tones.py    CTCSS tests + independent DCS/polarity/noise vectors
tests/test_regions.py  regional plans + managed/custom channel migration
install.sh          installs to /opt/hamscan + /usr/local/bin/hamscan
```

## Development checks

The tests use synthetic radio/audio samples and do not need an RTL-SDR:

```bash
python3 tests/test_dsp.py
python3 tests/test_engine.py
python3 tests/test_storage.py
python3 tests/test_vad.py
python3 tests/test_iq_demod.py
python3 tests/test_dsd_fme.py
python3 tests/test_tones.py
python3 tests/test_regions.py
```

They cover voice/noise/tone classification, local-floor candidate detection,
frequency-centroid accuracy, spur rejection, coverage of scan chunks,
voice-window confirmation, adaptive retries, channel persistence, bounded
recordings, VAD resampling/hysteresis, priority scheduling and JSON import,
squelch isolation, band-profile changes, manual-resume state, hit duration, and
releasing the receiver when idle. `test_vad.py` also runs real inference if
ONNX Runtime is installed. `test_iq_demod.py` confirms reference convolution
boundaries, analog modulation, carrier suppression and the live PCM pipe
lifecycle. `test_dsd_fme.py` checks genuine-sync parsing versus no-carrier text,
P25 labels, DMR stereo/mono conversion, decoder metadata and child-process
cleanup. `test_tones.py` pins DCS 023 to the published on-air word and verifies
code recovery, polarity/aliases and noise rejection. `test_regions.py` covers
band-plan switching and managed/custom channel migration. External DMR/YSF
discriminator vectors have also been exercised through the wrapper on the CM4;
they are not redistributed in this repository.

## Install (on the uConsole)

Core requirements: `rtl-sdr` (librtlsdr + `rtl_fm`), `sdrpp-brown`, Python 3
with NumPy and Tkinter, PipeWire/PulseAudio. For neural voice detection, also
install the optional ARM64 ONNX Runtime (already installed on the development
uConsole):

```bash
python3 -m pip install --user --break-system-packages 'onnxruntime>=1.16.1,<2'
```

If it is unavailable, HamScan starts normally with the heuristic classifier
and the Detection dialog explains how to enable VAD. For real digital sync and
decoded speech, install the optional external DSD-FME/mbelib programs using
[docs/dsd-fme.md](docs/dsd-fme.md); this is not needed for analog scanning.

From this project directory:

```bash
./install.sh
```

Then run `hamscan` from a terminal or via rofi/desktop menu. The installer also
adds a login autostart fix (`uconsole-audio-fix`) because the bcm2835 headphone
card sometimes comes up with only PipeWire's `auto_null` dummy sink.

Settings, including band profiles and decoder switches, are saved in
`~/.config/hamscan/state.json`; learned spur comb data is in
`~/.config/hamscan/spurs.json`. Favorites and explicit permanent lockouts are
in `favorites.json` and `lockouts.json`. Recent checks and listening hits are
in `history.jsonl`, with optional bounded audio under `recordings/`. Decoder
logs are in `dsd-fme.log`. See [docs/vad-research.md](docs/vad-research.md) for
the neural VAD licensing findings and [docs/dsd-fme.md](docs/dsd-fme.md) for
external decoder setup, validation and legal notices.

## Notes / limitations

- **Scanning accuracy:** candidates are detected against a local (not global)
  noise floor, so the R820T2 passband tilt does not hide weak signals at one
  edge of a 2 MHz chunk or raise the noise floor at the other. The DC spike at
  the tune centre is suppressed, and very narrow spurs/carriers (the uConsole
  internal comb, single-bin spikes) are rejected before the 1.2 s audio
  verification. Candidate frequency is the centroid of the signal's occupied
  bandwidth rather than one fixed channel, which keeps NBFM/SSB hits centred.
  Chunks are evenly spaced and overlap slightly so no part of a band is missed.
  A higher threshold reduces noise-driven checks; lower it for weak signals.
- The first board's R820T2 tuner only covers roughly 24–1766 MHz, so HF bands
  below 12m are not scanned. 12m and 10m are the HF bands included.
- The fast demodulator covers analog FM/WFM/AM/USB/LSB audio. Digital decoding
  is deliberately delegated to a separate confirmed-sync DSD-FME process after
  the analog candidate probe. Keep `rtl_fm` selected for comparison/testing or
  if direct analog demodulation is unsuitable on another host.
- Analog voice detection and DSD-FME frame sync are independent paths. Morse/
  CW is not stopped on (keyed tones look like a tone). Digital detection is
  conventional-channel only, not trunk tracking; forced-mode probes need a
  digital-like first window and enough captured signal to synchronize. Local
  digital channels still require a clear signal and accurate PPM correction.
- Dialogs use unmanaged full-screen overlays rather than a second i3 fullscreen
  client; this avoids Tk/X11 `BadWindow` failures when returning to HamScan.
- Reception indoors with the whip antenna is limited; extend the antenna and
  try near a window. Start with the default threshold, or lower it to ~6 dB
  for weak signals. Monitor volume affects only the speaker; classification
  and auto-resume always use the unscaled receiver audio.
- Only one program can own the RTL-SDR at a time. If SDR++ Brown or another SDR
  program is already using it, close that program first; HamScan reports a
  clear error if the dongle cannot be opened. **Stop Scan releases the
  device**, so another SDR program can then open it without quitting HamScan.
- Receive-only, as is the RTL-SDR hardware. Check your local regulations for
  what you may receive.

## License

HamScan's own source code is released into the public domain under the
[Unlicense](UNLICENSE). The independently developed inference code is also
covered by the Unlicense. The bundled **Silero VAD v6.2.3 model** is separately
MIT-licensed; its complete notice and the ONNX Runtime notice are in
[licenses/](licenses/). The pinned model SHA-256 is in
`hamscan/models/model.json`.

It uses separately installed programs/libraries at runtime — SDR++ Brown
(GPLv3), rtl-sdr / librtlsdr, ONNX Runtime (MIT), optional DSD-FME/mbelib, NumPy
and Tkinter — which remain under their own licenses. HamScan invokes external
programs rather than bundling their source code. DSD-FME mixes ISC-style main
code with GPLv2 D-Star helpers; mbelib is ISC and includes a patent warning.
No decoder or key-loader source/binaries are redistributed here. See
[docs/dsd-fme.md](docs/dsd-fme.md) and the copied notices in [licenses/](licenses/).

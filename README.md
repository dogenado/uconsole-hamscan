# HamScan — uConsole RTL-SDR ham band scanner

A small Tkinter app built for the uConsole (CM4, 1280×720) with the
HackerGadgets RTL-SDR expansion board (R820T2 tuner, 24–1766 MHz).
It scans selected ham bands, checks active signals for actual voice traffic,
and stops and plays the audio when it finds a conversation. It can also hand
the signal over to SDR++ Brown, pre-tuned, with one key press.

## What it does

- Band picker **inside the app** (click each row to toggle it): 12m, 10m, 6m,
  4m, 2m, 1.25m, 70cm, 33cm, 23cm. `Common` / `All` / `None` shortcuts are
  provided; the selection is remembered next time.
- Scans each 2 MHz chunk with librtlsdr, builds a spectrum, and picks out
  signals above the noise floor. It automatically rejects the uConsole's
  internal narrow spur comb (≈837 kHz spacing) and remembers it in
  `~/.config/hamscan/spurs.json`.
- A candidate is **verified** by demodulating 1.2 s of audio with `rtl_fm`
  (FM, AM, USB or LSB as appropriate for the band plan) and checking for
  speech-like behaviour: voice-band energy, syllable/pause dynamics, and
  non-noise spectrum. Idle repeaters, static, constant tones and spurs are
  rejected.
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
  - **Auto-resume when signal ends (~8 s)** is on by default; it resumes
    scanning once no voice has been detected for ~8 seconds.
- **Signal threshold** slider (5–20 dB over noise floor): lower it for weak
  indoor signals, raise it if you get too many candidates.
- **Also stop on digital signals** checkbox (off by default). When enabled,
  flat-spectrum constant-envelope modem audio (DMR/Fusion-like) is treated as
  activity and stops the scan; for those you can press `S` to use SDR++ Brown's
  DSD mode.
- `Esc` stops scanning/returns to idle. `Q` or **Quit** exits.

## Files

```
hamscan/
  hamscan.py        entry point
  gui.py            Tkinter UI
  engine.py         scanner state machine, rtl_fm verification, listening, spur comb
  rtlsdr.py         ctypes librtlsdr wrapper + spectrum/channel detection
  dsp.py            voice/digital/tone/noise audio classifier
  bands.py          ham band plans and mode segments
  audio_sink.py     PipeWire/Pulse raw PCM playback helper
  sdrpp_launch.py   launch SDR++ Brown pre-tuned full-screen
tests/test_dsp.py   offline classifier + comb detection checks
install.sh          installs to /opt/hamscan + /usr/local/bin/hamscan
```

## Install (on the uConsole)

Requirements already present on this uConsole: `rtl-sdr` (librtlsdr +
`rtl_fm`), `sdrpp-brown`, Python 3 with NumPy and Tkinter, PipeWire/PulseAudio.

From this project directory:

```bash
./install.sh
```

Then run `hamscan` from a terminal or via rofi/desktop menu. The installer also
adds a login autostart fix (`uconsole-audio-fix`) because the bcm2835 headphone
card sometimes comes up with only PipeWire's `auto_null` dummy sink.

Settings are saved in `~/.config/hamscan/state.json`; learned spur comb data is
in `~/.config/hamscan/spurs.json`.

## Notes / limitations

- The first board's R820T2 tuner only covers roughly 24–1766 MHz, so HF bands
  below 12m are not scanned. 12m and 10m are the HF bands included.
- Voice detection is aimed at analog voice (FM/AM/SSB). Morse/CW is not
  stopped on (keyed tones look like a tone), and digital modes are only stopped
  on when the checkbox is enabled.
- Reception indoors with the whip antenna is limited; extend the antenna and
  try near a window. Start with the default threshold, or lower it to ~6 dB
  for weak signals.
- Only one program can own the RTL-SDR at a time. If SDR++ Brown or another SDR
  program is already using it, close that program first; HamScan reports a
  clear error if the dongle cannot be opened.
- Receive-only, as is the RTL-SDR hardware. Check your local regulations for
  what you may receive.

# Optional DSD-FME digital decoder

HamScan can use a **separately installed** `dsd-fme` executable. It does not
vendor or link DSD-FME, mbelib, AMBE decoder code, or encryption/key-loader
code. Without the executable, analog scanning and Silero VAD are unchanged;
Stop on digital falls back to the original audio-shape classifier and cannot
provide decoded digital audio.

## Validated uConsole CM4 build

The development uConsole was built and tested on Raspberry Pi OS Bookworm
ARM64 with these exact upstream revisions:

- DSD-FME `audio_work`: `45fd696ef3b888fb9dcc707152f520317abbf125`
- mbelib `ambe_tones`: `30dc79074ca022366a27d705b8023011d9600339`

Reproduce that installation in a scratch directory:

```bash
sudo apt-get install -y build-essential cmake git \
  libpulse-dev libsndfile1-dev libfftw3-dev liblapack-dev \
  libncurses-dev librtlsdr-dev

git clone https://github.com/lwvmobile/mbelib.git
cd mbelib
git checkout 30dc79074ca022366a27d705b8023011d9600339
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j4
sudo cmake --install build
sudo ldconfig
cd ..

git clone https://github.com/lwvmobile/dsd-fme.git
cd dsd-fme
git checkout 45fd696ef3b888fb9dcc707152f520317abbf125
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j4
sudo cmake --install build
sudo ldconfig
dsd-fme -h
```

The pinned DSD-FME build emitted an upstream compiler warning about an
iteration in `crypt-kir.c`. HamScan does not invoke any cryptographic/key
options. This is recorded for build transparency, not patched silently in this
repository.

## What HamScan invokes

A finite mono 48 kHz WAV candidate is passed to:

```text
dsd-fme [optional forced mode] -i candidate.wav -s 48000 -o null
```

Only positive decoder frame-sync reports (`Sync: +DMR`, `Sync: +P25p1`, and the
corresponding actual mode lines) are accepted. Auto detection covers DMR,
P25, D-Star, YSF and X2-TDMA. If the initial audio-shape prefilter sees a
digital-like candidate, extra finite probes are run for NXDN48, NXDN96, dPMR
and M17, which DSD-FME marks as unable to auto-detect. No synchronization means
no decoder-confirmed digital hit.

After sync, HamScan releases its own analog demodulator and opens a conventional
single-frequency decoder monitor:

```text
dsd-fme [mode flag] -i rtl:0:FREQ:GAIN:PPM:12:0:2 -o -
```

Decoded S16 8 kHz PCM (stereo for DMR, mono for the other modes) is downmixed
where required and converted to HamScan's normal mono 48 kHz stream. This keeps
speaker volume/squelch, WAV recording, sync display, auto-resume and decoder
shutdown under HamScan control. This is conventional-channel integration, not
a trunk tracker, and encrypted calls are not made intelligible.

Decoder output is logged to `~/.config/hamscan/dsd-fme.log`. Enable the feature
using **Detection / audio** or the main **Stop on digital** checkbox. The dialog
shows whether real decoding is available.

## Validation performed

Offline tests cover sync parsing, rejection of negative/no-carrier reports,
P25 phase names, stereo conversion, unavailable-decoder behavior and process
termination. On the uConsole, the public discriminator sample
`f4exb/dsdcc/samples/dmr_it_8.dis` produced real `Sync: +DMR` and 19.68 seconds
of decoded nonzero PCM through HamScan's conversion wrapper. The companion
`ysf_f5zoo.dis` vector produced real YSF sync. Ordinary recorded FM/static clips
and random noise produced no sync. The samples are used only as external test
fixtures and are not redistributed in this repository.

A particular local digital repeater/channel still needs suitable reception,
frequency correction and an adequate antenna. No live local digital channel is
claimed merely because offline vectors pass.

## Notices and legal scope

DSD-FME's main code carries ISC-style permission, while its D-Star helper files
include GPLv2 terms. mbelib carries ISC terms. Their upstream notices remain
authoritative. HamScan only executes separately installed programs and includes
none of their source or binaries.

mbelib specifically warns that encoded speech algorithms and compiled objects
may be covered by patents. Its README says users must check applicable patent
restrictions or licensing requirements before compiling or using it. Users are
responsible for codec patent and receive/decryption rules in their jurisdiction.
See the upstream projects:

- <https://github.com/lwvmobile/dsd-fme.git> (`COPYRIGHT`)
- <https://github.com/lwvmobile/mbelib.git> (`COPYRIGHT`, `README.md`)

# Optional VAD: licensing and integration notes

HamScan does not yet vendor a neural voice-activity model. The next detection
phase will use an independently installed ONNX Runtime with a pinned model and
this repository will include the corresponding third-party license notices.
The current heuristic remains available as a fallback.

## Verified upstream licenses

- **Silero VAD:** MIT. The repository's [LICENSE](https://github.com/snakers4/silero-vad/blob/master/LICENSE)
  covers the software and associated files, and the README explicitly says the
  model has no non-commercial or vendor restrictions.
- A README badge's alt text once said `CC BY-NC 4.0`, conflicting with the
  actual MIT license and link. Asked specifically about the v6.2.3 ONNX model,
  commercial use and redistribution, the repository owner answered **MIT**:
  [issue comment](https://github.com/snakers4/silero-vad/issues/816#issuecomment-6393620007).
- **ONNX Runtime:** [MIT](https://github.com/microsoft/onnxruntime/blob/main/LICENSE).

There is no GPL or non-commercial restriction to resolve, and no conflict with
HamScan's own Unlicense. If the model/runtime is redistributed, its copyright
and MIT permission notices must accompany that distribution. Pin the exact
model version and SHA-256; do not rely on a moving `master` download.

For the first integration, prefer direct `onnxruntime` inference on 16 kHz
mono float audio over short frames. PyTorch is not needed, which keeps the
CM4 install small. Measure on the real recordings under `recordings/`: plain
FM static, SSB speech, digital bursts, tones, and confirmed speech have very
different error profiles. VAD confidence and method should be added to the
JSONL candidate/hit fields so old and new classifiers can be compared offline.

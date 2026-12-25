# Optional VAD: licensing and integration notes

HamScan bundles pinned **Silero VAD v6.2.3** (`hamscan/models/silero_vad.onnx`)
and infers it directly with `onnxruntime` and NumPy. MIT notices for the model
and runtime are in `licenses/`; the original heuristic remains available as a
fallback and can also be selected manually in Detection / audio.

Implementation status: active on the uConsole (ARM64, ONNX Runtime 1.32).
The exact model SHA-256 is checked in `hamscan/models/model.json` and the test
suite. Anti-aliased 48→16 kHz resampling, independent per-clip recurrent state,
0.2-second activity runs and 128 ms gap bridging are implemented. Candidate
history keeps the backend, heuristic label, confidence and per-frame VAD
probabilities for offline tuning. ONNX inference measured about 80–100 ms per
1.2-second candidate on the CM4. User-adjustable VAD threshold defaults to
0.50 and is independent of RF sensitivity and monitor volume.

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

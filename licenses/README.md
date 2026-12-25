# Third-party notices

- `Silero-VAD-LICENSE.txt`: Silero VAD v6.2.3 MIT license, copyright
  2020-present Silero Team. The bundled model is
  `hamscan/models/silero_vad.onnx`, pinned by SHA-256 in
  `hamscan/models/model.json`. It was obtained from the upstream v6.2.3 tag,
  not a moving branch. The owner explicitly confirmed MIT for the ONNX weights
  in upstream issue #816.
- `ONNX-Runtime-LICENSE.txt`: ONNX Runtime MIT license, copyright Microsoft
  Corporation. ONNX Runtime is an optional separately installed runtime, not a
  binary vendored by HamScan.
- `DSD-FME-COPYRIGHT.txt`: external DSD-FME's mixed ISC-style main-code and
  GPLv2 D-Star helper notices. No decoder source or binary is included.
- `mbelib-COPYRIGHT.txt`: external mbelib ISC notice and its patent warning.
  HamScan does not implement or bundle an AMBE codec.

No third-party Python source files are vendored. HamScan's own code, including
the inference wrapper, storage, scanner and GUI, uses the repository Unlicense.

#!/usr/bin/env python3
"""DSD-FME sync parsing, decoded PCM conversion and lifecycle checks."""
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "hamscan"))

from dsd_fme import (  # noqa: E402
    DsdFme,
    DsdMonitor,
    decoded_to_48k_mono,
    digital_metadata_summary,
    normalize_protocol,
    parse_metadata_line,
    parse_sync_log,
    sync_is_inactive,
)


def main():
    assert parse_sync_log("21:00 Sync: +DMR [slot1] | VC1") == "DMR"
    assert parse_sync_log("21:00 Sync: +P25p1") == "P25 Phase 1"
    assert parse_sync_log("21:00 Sync: +P25p2") == "P25 Phase 2"
    assert parse_sync_log("21:00 Sync: +YSF") == "YSF"
    assert parse_sync_log("17:36:02 Sync: NXDN48 RDCH Voice RAN 01") == "NXDN48"
    assert parse_sync_log("17:36:02 Sync: NXDN96 RDCH Voice RAN 01") == "NXDN96"
    assert parse_sync_log("Sync: -DMR\nNo Carrier") is None
    assert parse_sync_log("Decoding DMR BS/MS Simplex") is None
    assert sync_is_inactive("No Carrier")
    assert sync_is_inactive("Sync: -DMR")
    assert not sync_is_inactive("Sync: +DMR")
    assert normalize_protocol("P25p2") == "P25 Phase 2"

    metadata = parse_metadata_line("Sync: +DMR slot1 [SLOT2] | Color Code=04 | VC2")
    assert metadata == {"color_code": 4, "slot": 2}
    call = "\x1b[32m SLOT 2 TGT=19535 SRC=2222223 Group Call \x1b[0m"
    metadata = parse_metadata_line(call)
    assert metadata == {"slot": 2, "talkgroup": 19535, "source_id": 2222223}
    assert digital_metadata_summary(metadata) == "TS2 · TG19535 · SRC2222223"
    assert parse_metadata_line("WACN: BEE00; NAC: 295; NAC: 295")["nac"] == "295"
    assert parse_metadata_line("Sync: NXDN48 RDCH Voice RAN 01")["ran"] == 1
    dstar = parse_metadata_line("MYCALL: F1ZIL /C URCALL: CQCQCQ")
    assert dstar["mycall"] == "F1ZIL /C"
    assert digital_metadata_summary(dstar) == "MYF1ZIL /C · URCQCQCQ"

    mono = np.array([-32768, -100, 0, 32767], dtype="<i2")
    raw = mono.tobytes()
    converted = np.frombuffer(decoded_to_48k_mono(raw, 1), dtype="<i2")
    assert len(converted) == len(mono) * 6
    assert np.array_equal(converted.reshape(-1, 6), np.repeat(mono[:, None], 6, axis=1))

    stereo = np.array([[1000, 3000], [-2000, 2000]], dtype="<i2").tobytes()
    mixed = np.frombuffer(decoded_to_48k_mono(stereo, 2), dtype="<i2")
    assert len(mixed) == 12
    assert np.array_equal(mixed[::6], np.array([2000, 0], dtype="<i2"))
    assert decoded_to_48k_mono(b"", 1) == b""

    class Owner:
        executable = sys.executable
        logs = []

        def _append_log(self, label, text):
            self.logs.append((label, text))

    owner = Owner()
    # Generate 40 ms of native-endian stereo S16, finish with one positive sync
    # and keep the process alive until the lifecycle test terminates it.
    script = (
        "import os,sys,struct,time; "
        "frames=b''.join(struct.pack('<hh',1000,3000) for _ in range(320)); "
        "os.write(1,frames); sys.stderr.write('Audio Out Device: -\\n'); "
        "sys.stderr.flush(); time.sleep(0.1); sys.stderr.write('Sync: +DMR [SLOT1]\\n'); "
        "sys.stderr.flush(); time.sleep(30)"
    )
    monitor = DsdMonitor(owner, ["-c", script], "DMR", channels=2)
    try:
        fd = monitor.stdout.fileno()
        data = os.read(fd, 6 * 2 * 320)
        samples = np.frombuffer(data, dtype="<i2")
        assert len(samples) == 6 * 320
        assert np.all(samples[::6] == 2000)
        deadline = time.time() + 2
        while time.time() < deadline and monitor.snapshot()["protocol"] != "DMR":
            time.sleep(0.02)
        assert monitor.snapshot()["active"]
        assert monitor.poll() is None
    finally:
        if monitor.poll() is None:
            monitor.terminate()
            try:
                monitor.wait(timeout=2)
            except Exception:
                monitor.kill()
                monitor.wait(timeout=2)
        monitor.stdout.close()
    assert monitor.poll() is not None

    class Missing(DsdFme):
        def __init__(self):
            super().__init__(enabled=True, executable=None)
            self.executable = None

    missing = Missing()
    assert not missing.available
    assert missing.probe(b"\0" * 100) is None

    started = time.monotonic()
    decoder = DsdFme(
        enabled=True,
        executable=sys.executable,
        should_cancel=lambda: time.monotonic() - started > 0.3,
    )
    response = decoder.probe(
        b"\0" * 9600, timeout=20,
        decoder_args=["-c", "import time; time.sleep(30)"],
    )
    assert response["cancelled"] and response["protocol"] is None
    assert time.monotonic() - started < 4, "canceled probe did not stop promptly"
    print("test_dsd_fme: OK")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Offline checks for channel memories, history and bounded recordings."""
import json
import os
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "hamscan"))

from bands import BAND_BY_ID  # noqa: E402
from storage import (  # noqa: E402
    DEFAULT_FAVORITES,
    ClipWriter,
    FavoritesStore,
    HistoryStore,
    LockoutStore,
)


def pcm(seconds=0.1, value=1200):
    return np.full(int(48000 * seconds), value, dtype="<i2").tobytes()


def main():
    with tempfile.TemporaryDirectory(prefix="hamscan-test-") as root:
        favs = FavoritesStore(root)
        noaa = [e for e in favs.entries if e["name"].startswith("NOAA")]
        assert len(noaa) == 7, "seven standard NOAA channels not provisioned"
        assert any(e["name"] == "2m calling (US)" for e in favs.entries)
        assert len(BAND_BY_ID["favorites"]["channels"]) == len(DEFAULT_FAVORITES)

        favs.add("Local repeater", 146_700_000, "fm")
        reloaded = FavoritesStore(root)
        entry = next(e for e in reloaded.entries if e["name"] == "Local repeater")
        assert entry["freq"] == 146_700_000 and entry["mode"] == "fm"
        favs.add("Local repeater (new name)", 146_700_000, "fm")
        assert sum(e["name"].startswith("Local repeater") for e in favs.entries) == 1

        favs.add("NOAA test duplicate", 162_400_100, "fm")
        assert sum(abs(e["freq"] - 162_400_000) <= 250 for e in favs.entries) == 1
        favs.restore_defaults()
        assert len(favs.entries) == len(DEFAULT_FAVORITES), "restore defaults failed"

        favs.entries[0]["priority"] = True
        favs.replace_all(favs.entries)
        freq = favs.entries[0]["freq"]
        favs.add("Renamed priority", freq, favs.entries[0]["mode"])
        assert next(e for e in favs.entries if abs(e["freq"] - freq) <= 250)["priority"]
        export_path = favs.export_to(Path(root, "export.json"))
        assert json.loads(export_path.read_text())
        incoming = Path(root, "incoming.json")
        incoming.write_text(json.dumps({"channels": [
            {"name": "Imported repeater", "freq": 147_030_000, "mode": "fm", "priority": True}
        ]}))
        count, _ = favs.import_merge(incoming)
        assert count == 1
        loaded = FavoritesStore(root)
        assert next(e for e in loaded.entries if e["name"] == "Imported repeater")["priority"]
        assert any(abs(e["freq"] - freq) <= 250 for e in loaded.entries), "import replaced rather than merged"
        chirp = Path(root, "chirp.csv")
        chirp.write_text(
            "Location,Name,Frequency,Mode,Tone,rToneFreq,DtcsCode,DtcsPolarity\n"
            "1,Local FM,146.725000,NFM,TSQL,88.5,023,N\n"
            "2,Local DCS,446.500000,FM,DTCS,88.5,047,I\n"
        )
        count, _ = loaded.import_merge(chirp)
        assert count == 2
        assert next(e for e in loaded.entries if e["name"] == "Local FM")["tone"]["frequency"] == 88.5
        dcs_channel = next(e for e in loaded.entries if e["name"] == "Local DCS")
        assert dcs_channel["tone"]["code"] == "047" and dcs_channel["tone"]["polarity"] == "I"
        updated = loaded.add("Local DCS renamed", dcs_channel["freq"], "fm")
        assert updated["tone"]["code"] == "047"
        favs.restore_defaults()
        assert not any(e.get("priority") for e in favs.entries)

        locks = LockoutStore(root)
        locks.add(443_025_000, "test spur")
        assert any(e["freq"] == 443_025_000 for e in LockoutStore(root).entries)
        locks.clear()
        assert not LockoutStore(root).entries

        history = HistoryStore(root, max_audio_bytes=50_000)
        candidate = history.add_candidate(
            "2m", 146_520_000, "fm", 12.5, "voice (confirmed)", pcm(0.15),
            metrics={
                "rms_raw": 0.12,
                "flatness": 0.25,
                "voice_backend": "silero-vad",
                "vad_max": 0.96,
                "vad_probabilities": [0.1, 0.96],
            },
        )
        assert candidate["wav"] and Path(candidate["wav"]).is_file()
        assert candidate["voice_backend"] == "silero-vad"
        assert candidate["metrics"]["vad_max"] == 0.96
        assert candidate["vad_probabilities"] == [0.1, 0.96]
        hit = history.start_hit(
            "2m", 146_520_000, "fm", 12.5, "voice", wav=candidate["wav"],
            candidate=candidate["id"],
        )
        writer = ClipWriter(candidate["wav"])
        initial_frames = writer.frames
        writer.write(pcm(0.2))
        writer.close()
        with wave.open(candidate["wav"], "rb") as wav:
            assert wav.getnchannels() == 1 and wav.getframerate() == 48000
            assert wav.getnframes() > initial_frames
        history.update_hit_metadata(hit["id"], {"slot": 2, "talkgroup": 19535})
        history.end_hit(hit["id"], 4.25)
        rows = history.list_history()
        ended = next(row for row in rows if row["id"] == hit["id"])
        assert ended["ended"] is True and abs(ended["duration"] - 4.25) < 0.001
        assert ended["metadata"] == {"slot": 2, "talkgroup": 19535}
        assert any(row["id"] == candidate["id"] for row in rows)
        second = history.start_hit("2m", 146_520_100, "fm", 10, "voice")
        history.end_hit(second["id"], 1.75)
        activity = history.activity_summary()
        assert len(activity) == 1
        assert activity[0]["hit_count"] == 2
        assert abs(activity[0]["activity_seconds"] - 6.0) < 0.001
        assert activity[0]["metadata"]["talkgroup"] == 19535
        exported, count = history.export_activity_csv(Path(root, "activity.csv"))
        exported_text = exported.read_text()
        assert count == 1 and "19535" in exported_text
        assert "146520000" in exported_text

        # The bounded audio quota should remove oldest files, never corrupt the
        # JSONL history or prevent newer clips from being saved.
        newest = None
        for i in range(8):
            newest = history.add_candidate(
                "2m", 146_520_000 + i * 1000, "fm", 9, "noise", pcm(0.2)
            )
        files = list(Path(root, "recordings").glob("*.wav"))
        assert sum(p.stat().st_size for p in files) <= 50_000
        assert newest and Path(newest["wav"]).exists(), "newest clip was pruned"
        assert not Path(candidate["wav"]).exists(), "oldest clip was not pruned"

    print("test_storage: OK")


if __name__ == "__main__":
    main()

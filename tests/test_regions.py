#!/usr/bin/env python3
"""Regional band plans and managed-favorite migration checks."""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "hamscan"))

from bands import BAND_BY_ID  # noqa: E402
from regions import apply_region, regional_favorites  # noqa: E402
from storage import FavoritesStore  # noqa: E402


def main():
    try:
        apply_region("us_ca")
        two_m = BAND_BY_ID["2m"]
        assert two_m["stop"] == 148_000_000
        assert not BAND_BY_ID["weather"].get("hidden")
        assert any(e["name"] == "GMRS channel 20" for e in regional_favorites("us_ca"))

        apply_region("r1")
        assert BAND_BY_ID["2m"] is two_m
        assert two_m["stop"] == 146_000_000
        assert BAND_BY_ID["70cm"]["start"] == 430_000_000
        assert BAND_BY_ID["70cm"]["stop"] == 440_000_000
        assert BAND_BY_ID["6m"]["stop"] == 52_000_000
        assert BAND_BY_ID["weather"]["hidden"]
        assert BAND_BY_ID["33cm"]["hidden"]
        assert BAND_BY_ID["emergency"]["channels"][0] == (27_065_000, ["fm"])
        assert any(e["freq"] == 145_500_000 for e in regional_favorites("r1"))
        assert next(
            e for e in regional_favorites("r1") if e["name"] == "70cm all-mode calling"
        )["freq"] == 432_200_000

        with tempfile.TemporaryDirectory(prefix="hamscan-region-") as root:
            favs = FavoritesStore(root)
            assert any(e.get("preset_region") == "r1" for e in favs.entries)
            custom = favs.add("My local repeater", 145_725_000, "fm")
            assert custom["name"] == "My local repeater"
            guard = next(e for e in favs.entries if e["name"] == "Aviation guard")
            guard["priority"] = True
            favs.replace_all(favs.entries)
            favs.install_region_presets("us_ca")
            assert any(e["name"] == "My local repeater" for e in favs.entries)
            assert any(e["name"] == "NOAA WX 1" for e in favs.entries)
            assert any(e["name"] == "GMRS channel 20" for e in favs.entries)
            assert not any(e["name"] == "2m FM calling" for e in favs.entries)
            assert next(e for e in favs.entries if e["name"] == "Aviation guard")["priority"]
            # A no-op refresh must not reset priority choices.
            favs.install_region_presets("us_ca")
            assert next(e for e in favs.entries if e["name"] == "Aviation guard")["priority"]
            assert BAND_BY_ID["favorites"]["channels"]

        # Legacy shipped channels lacked preset_region; migrate them without
        # duplicating entries or losing their priority flags.
        apply_region("us_ca")
        with tempfile.TemporaryDirectory(prefix="hamscan-region-legacy-") as root:
            favs = FavoritesStore(root)
            for entry in favs.entries:
                entry.pop("preset_region", None)
            noaa = next(e for e in favs.entries if e["name"] == "NOAA WX 1")
            noaa["priority"] = True
            noaa["preset_region"] = ""
            favs.replace_all(favs.entries)
            favs.install_region_presets("us_ca")
            assert sum(e["name"] == "NOAA WX 1" for e in favs.entries) == 1
            assert next(e for e in favs.entries if e["name"] == "NOAA WX 1")["priority"]

        try:
            apply_region("not-a-region")
            raise AssertionError("unknown region was accepted")
        except ValueError:
            pass
    finally:
        apply_region("us_ca")
    print("test_regions: OK")


if __name__ == "__main__":
    main()

"""Selectable regional band/service presets.

These are practical defaults, not legal advice: national allocations and
permitted modes vary within IARU regions. Existing user memories and band
profiles are deliberately independent of the active preset.
"""

import copy

from bands import BANDS

BASE_BANDS = copy.deepcopy(BANDS)
CURRENT_REGION = "us_ca"

REGIONS = {
    "us_ca": {
        "name": "US / Canada",
        "description": "US/Canada ham defaults, NOAA weather and US calling/GMRS presets",
    },
    "r1": {
        "name": "IARU Region 1",
        "description": "Europe/Africa-oriented ham ranges and calling presets; national plans vary",
    },
}

_NOAA = [
    {"name": f"NOAA WX {i}", "freq": 162_400_000 + (i - 1) * 25_000, "mode": "fm"}
    for i in range(1, 8)
]
_US_CALLING = [
    {"name": "CB channel 9", "freq": 27_065_000, "mode": "am"},
    {"name": "Aviation guard", "freq": 121_500_000, "mode": "am"},
    {"name": "Marine channel 16", "freq": 156_800_000, "mode": "fm"},
    {"name": "Military aviation guard", "freq": 243_000_000, "mode": "am"},
    {"name": "GMRS channel 20", "freq": 462_675_000, "mode": "fm"},
    {"name": "6m calling (US)", "freq": 52_525_000, "mode": "fm"},
    {"name": "2m calling (US)", "freq": 146_520_000, "mode": "fm"},
    {"name": "70cm calling (US)", "freq": 446_000_000, "mode": "fm"},
]
_R1_PRESETS = [
    {"name": "CB channel 9 (CEPT FM)", "freq": 27_065_000, "mode": "fm"},
    {"name": "Aviation guard", "freq": 121_500_000, "mode": "am"},
    {"name": "Marine channel 16", "freq": 156_800_000, "mode": "fm"},
    {"name": "Military aviation guard", "freq": 243_000_000, "mode": "am"},
    {"name": "10m FM calling", "freq": 29_600_000, "mode": "fm"},
    {"name": "6m all-mode calling", "freq": 50_110_000, "mode": "usb"},
    {"name": "4m FM calling", "freq": 70_450_000, "mode": "fm"},
    {"name": "2m all-mode calling", "freq": 144_300_000, "mode": "usb"},
    {"name": "2m FM calling", "freq": 145_500_000, "mode": "fm"},
    {"name": "70cm all-mode calling", "freq": 432_200_000, "mode": "usb"},
    {"name": "70cm FM calling", "freq": 433_500_000, "mode": "fm"},
    {"name": "23cm all-mode calling", "freq": 1_296_200_000, "mode": "usb"},
    {"name": "23cm FM calling", "freq": 1_297_500_000, "mode": "fm"},
]
_COMMON_US_EMERG = [
    (27_065_000, ["am"]),
    (121_500_000, ["am"]),
    (156_800_000, ["fm"]),
    (243_000_000, ["am"]),
    (462_675_000, ["fm"]),
]
_R1_EMERG = [
    (27_065_000, ["fm"]),
    (121_500_000, ["am"]),
    (156_800_000, ["fm"]),
    (243_000_000, ["am"]),
]


def region_ids():
    return tuple(REGIONS)


def region_info(region_id=None):
    return REGIONS.get(region_id or CURRENT_REGION, REGIONS["us_ca"])


def regional_favorites(region_id=None):
    region_id = region_id or CURRENT_REGION
    entries = _NOAA + _US_CALLING if region_id == "us_ca" else copy.deepcopy(_R1_PRESETS)
    result = []
    for entry in copy.deepcopy(entries):
        entry["preset_region"] = region_id
        result.append(entry)
    return result


def known_preset_signatures():
    known = set()
    for region_id in REGIONS:
        for item in regional_favorites(region_id):
            known.add((item["name"], int(item["freq"]), item["mode"]))
    return known


def apply_region(region_id):
    """Reset shared band definitions, then apply the selected regional plan."""
    global CURRENT_REGION
    if region_id not in REGIONS:
        raise ValueError("Unknown regional preset")
    by_id = {band["id"]: band for band in BANDS}
    # Mutate the original dictionaries: BAND_BY_ID and other modules retain
    # references to them, including the Favorites channel store.
    for base in BASE_BANDS:
        target = by_id[base["id"]]
        target.clear()
        target.update(copy.deepcopy(base))
    if region_id == "r1":
        updates = {
            "6m": {"stop": 52_000_000},
            "2m": {
                "stop": 146_000_000,
                "segments": [
                    (0, 144_300_000, ["usb", "lsb"]),
                    (144_300_000, 145_000_000, ["fm", "usb"]),
                    (145_000_000, 10**12, ["fm"]),
                ],
            },
            "70cm": {
                "start": 430_000_000,
                "stop": 440_000_000,
                "segments": [
                    (0, 432_000_000, ["usb", "lsb"]),
                    (432_000_000, 432_400_000, ["usb", "lsb", "fm"]),
                    (432_400_000, 10**12, ["fm"]),
                ],
            },
            "1.25m": {"hidden": True, "default": False},
            "33cm": {"hidden": True, "default": False},
            "weather": {"hidden": True, "default": False},
            "emergency": {
                "summary": "CB9/Air/Sea (R1)",
                "channels": copy.deepcopy(_R1_EMERG),
            },
        }
        for band_id, values in updates.items():
            by_id[band_id].update(values)
    CURRENT_REGION = region_id
    # BAND_BY_ID maps contain the existing dictionary objects, so their
    # identities (and all importer references) survive this replacement.
    return BANDS

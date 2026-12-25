"""Ham band definitions for HamScan.

Frequencies are in Hz.  The HackerGadgets RTL-SDR board (R820T2 tuner)
tunes roughly 24 MHz - 1766 MHz, so only bands inside that range are listed.
Each band has one or more mode segments: (start, stop, [modes to try]).
Modes are rtl_fm style: fm, am, usb, lsb.
"""

BANDS = [
    {
        "id": "12m",
        "name": "12m",
        "start": 24_890_000,
        "stop": 24_990_000,
        "summary": "SSB / CW",
        "segments": [(0, 10**12, ["usb", "lsb"])],
        "default": False,
    },
    {
        "id": "10m",
        "name": "10m",
        "start": 28_000_000,
        "stop": 29_700_000,
        "summary": "SSB / CW / FM",
        "segments": [
            (0, 29_100_000, ["usb", "lsb"]),
            (29_100_000, 29_500_000, ["fm", "usb", "lsb"]),
            (29_500_000, 10**12, ["fm"]),
        ],
        "default": True,
    },
    {
        "id": "6m",
        "name": "6m",
        "start": 50_000_000,
        "stop": 54_000_000,
        "summary": "SSB / CW / FM",
        "segments": [
            (0, 50_500_000, ["usb", "lsb"]),
            (50_500_000, 10**12, ["fm", "usb", "lsb"]),
        ],
        "default": True,
    },
    {
        "id": "4m",
        "name": "4m",
        "start": 70_000_000,
        "stop": 70_500_000,
        "summary": "FM / SSB (EU)",
        "segments": [(0, 10**12, ["fm", "usb", "lsb"])],
        "default": False,
    },
    {
        "id": "2m",
        "name": "2m",
        "start": 144_000_000,
        "stop": 148_000_000,
        "summary": "FM / SSB / CW",
        "segments": [
            (0, 144_200_000, ["usb", "lsb", "fm"]),
            (144_200_000, 10**12, ["fm", "usb"]),
        ],
        "default": True,
    },
    {
        "id": "1.25m",
        "name": "1.25m",
        "start": 222_000_000,
        "stop": 225_000_000,
        "summary": "FM (US)",
        "segments": [(0, 10**12, ["fm"])],
        "default": False,
    },
    {
        "id": "70cm",
        "name": "70cm",
        "start": 420_000_000,
        "stop": 450_000_000,
        "summary": "FM / SSB / digital",
        "segments": [
            (0, 432_000_000, ["fm"]),
            (432_000_000, 432_400_000, ["usb", "lsb", "fm"]),
            (432_400_000, 10**12, ["fm"]),
        ],
        "default": True,
    },
    {
        "id": "33cm",
        "name": "33cm",
        "start": 902_000_000,
        "stop": 928_000_000,
        "summary": "FM / digital (US)",
        "segments": [(0, 10**12, ["fm"])],
        "default": False,
    },
    {
        "id": "23cm",
        "name": "23cm",
        "start": 1_240_000_000,
        "stop": 1_300_000_000,
        "summary": "FM / SSB / digital",
        "segments": [
            (0, 1_296_000_000, ["fm"]),
            (1_296_000_000, 1_296_400_000, ["usb", "lsb", "fm"]),
            (1_296_400_000, 10**12, ["fm"]),
        ],
        "default": False,
    },
    {
        "id": "weather",
        "name": "Weather",
        "start": 162_400_000,
        "stop": 162_550_000,
        "summary": "NOAA WX (US)",
        "segments": [(0, 10**12, ["fm"])],
        "default": False,
    },
    {
        "id": "emergency",
        "name": "Emerg",
        "start": 27_065_000,
        "stop": 462_675_000,
        "summary": "CB9/Air/Sea/GMRS",
        "channels": [
            (27_065_000, ["am"]),    # CB channel 9 emergency
            (121_500_000, ["am"]),   # civil aviation guard / emergency
            (156_800_000, ["fm"]),   # marine VHF channel 16 distress
            (243_000_000, ["am"]),   # military aviation guard / emergency
            (462_675_000, ["fm"]),   # GMRS channel 20 emergency/travel
        ],
        "segments": [],
        "default": False,
    },
    {
        "id": "favorites",
        "name": "Favs",
        "start": 24_000_000,
        "stop": 1_766_000_000,
        "summary": "saved channels",
        "channels": [],  # populated from favorites.json by FavoritesStore
        "segments": [],
        "default": False,
    },
    # Hidden band used only by the automated/live smoke test on broadcast FM
    {
        "id": "fm_broadcast",
        "name": "FM",
        "start": 88_000_000,
        "stop": 108_000_000,
        "summary": "FM broadcast (test)",
        "segments": [(0, 10**12, ["wfm"])],
        "default": False,
        "hidden": True,
    },
]

BAND_BY_ID = {b["id"]: b for b in BANDS}


def modes_for_freq(band, freq):
    """Return ordered list of rtl_fm modes to try for a candidate frequency."""
    channels = band.get("channels")
    if channels:
        for cf, modes in channels:
            if abs(freq - cf) <= 20_000:
                return list(modes)
        return ["fm"]
    for lo, hi, modes in band["segments"]:
        if lo <= freq < hi:
            return list(modes)
    return ["fm"]


def all_bands():
    return list(BANDS)

"""Tkinter GUI for HamScan (designed for the 1280x720 uConsole display)."""

import json
import queue
import threading
import time
import tkinter as tk
import wave
from collections import deque
from pathlib import Path
from tkinter import font as tkfont

import numpy as np

from audio_sink import AudioSink
from bands import BAND_BY_ID, BANDS, modes_for_freq
from engine import DEFAULT_THRESHOLD_DB, ScannerEngine, fmt_freq
from dsd_fme import digital_metadata_summary
from regions import REGIONS, apply_region, region_info
from storage import MODES
from tones import tone_summary

BG = "#080c11"
PANEL = "#111821"
PANEL2 = "#18222f"
PANEL3 = "#1f2c3c"
BORDER = "#2b3a4d"
TEXT = "#e8eff7"
MUTED = "#8393a7"
DIM = "#58687b"
ACCENT = "#38bdf8"
GREEN = "#34d399"
GREEN_DARK = "#0f3d2e"
AMBER = "#fbbf24"
RED = "#f87171"
PINK = "#fb7185"

STATE_LABELS = {
    "idle": ("IDLE", DIM, PANEL3),
    "scanning": ("SCANNING", BG, ACCENT),
    "checking": ("CHECKING", BG, AMBER),
    "listening": ("LISTENING", BG, GREEN),
    "sdrpp": ("SDR++ OPEN", BG, PINK),
    "error": ("ERROR", BG, RED),
}


class HScaleCanvas(tk.Canvas):
    """Simple dark horizontal slider for the touch-friendly uConsole UI."""

    def __init__(self, parent, width, height, minv, maxv, step, value, command,
                 bg=PANEL, accent=ACCENT, track="#0a1119", knob=TEXT):
        super().__init__(parent, width=width, height=height, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self.w = width
        self.h = height
        self.minv = float(minv)
        self.maxv = float(maxv)
        self.step = float(step)
        self.value = float(value)
        self.command = command
        self.accent = accent
        self.track = track
        self.knob = knob
        self.pad = 9
        self.bind("<Button-1>", self._on_click)
        self.bind("<B1-Motion>", self._on_click)
        self.bind("<ButtonRelease-1>", self._on_click)
        self._snap()
        self._draw()

    def _snap(self):
        v = round((self.value - self.minv) / self.step) * self.step + self.minv
        self.value = max(self.minv, min(self.maxv, round(v, 4)))

    def _draw(self):
        self.delete("all")
        cy = self.h / 2.0
        x0, x1 = self.pad, self.w - self.pad
        frac = (self.value - self.minv) / max(1e-9, self.maxv - self.minv)
        kx = x0 + frac * (x1 - x0)
        self.create_rectangle(x0, cy - 3, x1, cy + 3, fill=self.track, outline=BORDER)
        if kx > x0:
            self.create_rectangle(x0, cy - 3, kx, cy + 3, fill=self.accent, outline="")
        r = 7
        self.create_oval(kx - r, cy - r, kx + r, cy + r, fill=self.knob, outline=self.accent, width=2)

    def _on_click(self, event):
        x = max(self.pad, min(self.w - self.pad, event.x))
        frac = (x - self.pad) / max(1, self.w - 2 * self.pad)
        val = self.minv + frac * (self.maxv - self.minv)
        old = self.value
        self.value = val
        self._snap()
        self._draw()
        if self.command and self.value != old:
            self.command(self.value)

    def set_value(self, value):
        self.value = float(value)
        self._snap()
        self._draw()


class HamScanGUI:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.state_path = Path.home() / ".config" / "hamscan" / "state.json"
        self.visible_bands = [b for b in BANDS if not b.get("hidden")]
        self.band_enabled = set(b["id"] for b in self.visible_bands if b.get("default"))
        self.prev_state = None
        self.status = {
            "state": "idle",
            "message": "Choose bands, then press Start Scan.",
            "enabled_bands": sorted(self.band_enabled),
            "spur_count": 0,
        }
        self.level_history = deque(maxlen=90)
        self._load_state()
        apply_region(self.region_value)
        self.visible_bands = [b for b in BANDS if not b.get("hidden")]
        visible_ids = {b["id"] for b in self.visible_bands}
        self.band_enabled.intersection_update(visible_ids)

        self.engine = ScannerEngine(self.q)
        self.engine.install_region_presets(self.region_value)
        self.engine.set_bands(self.band_enabled)
        self.engine.set_threshold(self.threshold_value)
        self.engine.set_auto_resume(self.auto_resume_value, self.auto_resume_secs)
        self.engine.set_stop_on_digital(self.digital_value)
        self.engine.set_live_audio(self.live_audio_value)
        self.engine.set_record_audio(self.record_audio_value)
        self.engine.set_vad_enabled(self.vad_enabled_value)
        self.engine.set_vad_threshold(self.vad_threshold_value)
        self.engine.set_fast_demod(self.fast_demod_value)
        self.engine.set_priority_enabled(self.priority_enabled_value)
        self.engine.set_priority_interval(self.priority_interval_value)
        self.engine.set_squelch(self.squelch_value)
        self.engine.set_band_profiles(self.band_profiles_value)
        self.engine.set_ppm(self.ppm_value)
        self.engine.set_volume(self.volume_percent / 100.0)

        self._replay_sink = None
        self._replay_stop = False
        self._build_ui()
        self._apply_band_styles()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind("<Return>", self._on_enter)
        self.root.bind("<space>", self._on_enter)
        self.root.bind("<Escape>", lambda e: self._on_stop())
        self.root.bind("s", lambda e: self._on_sdrpp())
        self.root.bind("S", lambda e: self._on_sdrpp())
        self.root.bind("q", lambda e: self.on_close())
        self.root.bind("Q", lambda e: self.on_close())
        self.root.after(50, self._pump)
        self._draw_spectrum()
        self._update_action_bar()

    # ---------------- persistence ----------------

    def _load_state(self):
        self.threshold_value = DEFAULT_THRESHOLD_DB
        self.auto_resume_value = True
        self.auto_resume_secs = 8.0
        self.digital_value = False
        self.live_audio_value = True
        self.record_audio_value = True
        self.vad_enabled_value = True
        self.vad_threshold_value = 0.5
        self.fast_demod_value = True
        self.priority_enabled_value = True
        self.priority_interval_value = 10
        self.squelch_value = 0.0
        self.band_profiles_value = {}
        self.region_value = "us_ca"
        self.ppm_value = 0
        self.volume_percent = 80
        try:
            if self.state_path.exists():
                data = json.loads(self.state_path.read_text())
                ids = set(b["id"] for b in self.visible_bands)
                bands = [b for b in data.get("bands", []) if b in ids]
                if bands:
                    self.band_enabled = set(bands)
                self.threshold_value = float(data.get("threshold_db", self.threshold_value))
                self.auto_resume_value = bool(data.get("auto_resume", self.auto_resume_value))
                self.auto_resume_secs = float(data.get("auto_resume_secs", self.auto_resume_secs))
                self.digital_value = bool(data.get("stop_on_digital", self.digital_value))
                self.live_audio_value = bool(data.get("live_audio", self.live_audio_value))
                self.record_audio_value = bool(data.get("record_audio", self.record_audio_value))
                self.vad_enabled_value = bool(data.get("vad_enabled", self.vad_enabled_value))
                self.vad_threshold_value = float(data.get("vad_threshold", self.vad_threshold_value))
                self.fast_demod_value = bool(data.get("fast_demod", self.fast_demod_value))
                self.priority_enabled_value = bool(data.get("priority_enabled", self.priority_enabled_value))
                self.priority_interval_value = int(data.get("priority_interval", self.priority_interval_value))
                self.squelch_value = float(data.get("squelch", self.squelch_value))
                profiles = data.get("band_profiles", self.band_profiles_value)
                self.band_profiles_value = profiles if isinstance(profiles, dict) else {}
                region = str(data.get("region", self.region_value))
                self.region_value = region if region in REGIONS else "us_ca"
                self.ppm_value = int(data.get("ppm", self.ppm_value))
                self.volume_percent = int(data.get("volume", self.volume_percent))
        except Exception:
            pass
        self.threshold_value = max(5.0, min(20.0, self.threshold_value))
        self.ppm_value = max(-100, min(100, self.ppm_value))
        self.vad_threshold_value = max(0.2, min(0.8, self.vad_threshold_value))
        self.auto_resume_secs = max(2.0, min(30.0, self.auto_resume_secs))
        self.squelch_value = max(0.0, min(0.25, self.squelch_value))
        self.priority_interval_value = max(2, min(40, self.priority_interval_value))
        self.volume_percent = max(0, min(100, self.volume_percent))

    def _save_state(self):
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "bands": sorted(self.band_enabled),
                "threshold_db": self.threshold_value,
                "auto_resume": self.auto_resume_value,
                "auto_resume_secs": self.auto_resume_secs,
                "stop_on_digital": self.digital_value,
                "live_audio": self.live_audio_value,
                "record_audio": self.record_audio_value,
                "vad_enabled": self.vad_enabled_value,
                "vad_threshold": self.vad_threshold_value,
                "fast_demod": self.fast_demod_value,
                "priority_enabled": self.priority_enabled_value,
                "priority_interval": self.priority_interval_value,
                "squelch": self.squelch_value,
                "band_profiles": self.band_profiles_value,
                "region": self.region_value,
                "ppm": self.ppm_value,
                "volume": self.volume_percent,
            }
            self.state_path.write_text(json.dumps(data, indent=2))
        except Exception:
            pass

    # ---------------- UI construction ----------------

    def _font(self, size, weight="normal", family="DejaVu Sans Mono"):
        return tkfont.Font(family=family, size=size, weight=weight)

    def _build_ui(self):
        self.root.title("HamScan")
        self.root.configure(bg=BG)
        self.root.geometry("1280x720+0+0")
        try:
            self.root.attributes("-fullscreen", True)
        except Exception:
            pass

        f_title = self._font(18, "bold")
        f_sub = self._font(10)
        f_band = self._font(10, "bold")
        f_small = self._font(9)
        f_smallb = self._font(9, "bold")
        f_big = self._font(34, "bold")
        f_med = self._font(14, "bold")
        f_medn = self._font(12)
        f_btn = self._font(12, "bold")
        f_log = self._font(9)

        # ---------- top bar ----------
        top = tk.Frame(self.root, bg=PANEL, height=58)
        top.pack(side="top", fill="x")
        top.pack_propagate(False)
        tk.Frame(self.root, bg=BORDER, height=1).pack(side="top", fill="x")
        tk.Label(top, text="HAMSCAN", bg=PANEL, fg=TEXT, font=f_title).pack(side="left", padx=(16, 8))
        tk.Label(top, text="uConsole · RTL-SDR band scanner", bg=PANEL, fg=MUTED, font=f_sub).pack(
            side="left", padx=(0, 12)
        )

        self.quit_btn = tk.Button(
            top,
            text="Quit",
            command=self.on_close,
            bg=PANEL2,
            fg=MUTED,
            activebackground=PANEL3,
            activeforeground=TEXT,
            font=f_smallb,
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            cursor="hand2",
        )
        self.quit_btn.pack(side="right", padx=(4, 14))

        self.state_label = tk.Label(top, text="IDLE", bg=PANEL3, fg=MUTED, font=f_smallb, padx=14, pady=5)
        self.state_label.pack(side="right", padx=8)

        self.spur_label = tk.Label(top, text="", bg=PANEL, fg=MUTED, font=f_small)
        self.spur_label.pack(side="right", padx=10)

        tk.Label(
            top,
            text="Enter Start/Resume · S SDR++ · Esc Stop · Q Quit",
            bg=PANEL,
            fg=DIM,
            font=f_small,
        ).pack(side="right", padx=8)

        # ---------- main content ----------
        content = tk.Frame(self.root, bg=BG)
        content.pack(side="top", fill="both", expand=True, padx=10, pady=8)

        # left panel
        left = tk.Frame(content, bg=PANEL, width=424, highlightthickness=1, highlightbackground=BORDER)
        left.pack(side="left", fill="y", padx=(0, 8))
        left.pack_propagate(False)

        hdr = tk.Frame(left, bg=PANEL)
        hdr.pack(fill="x", padx=12, pady=(10, 4))
        tk.Label(hdr, text="BANDS & SERVICES", bg=PANEL, fg=TEXT, font=f_med, anchor="w").pack(side="left")
        tk.Label(hdr, text="click to toggle", bg=PANEL, fg=DIM, font=f_small).pack(side="right")

        self.bands_frame = tk.Frame(left, bg=PANEL)
        self.bands_frame.pack(fill="x", padx=10, pady=(0, 2))
        self.band_font = f_band
        self._build_band_buttons()

        quick = tk.Frame(left, bg=PANEL)
        quick.pack(fill="x", padx=10, pady=(2, 4))
        for label, ids in (
            ("Common", ["10m", "6m", "2m", "70cm"]),
            ("All", [b["id"] for b in self.visible_bands]),
            ("None", []),
        ):
            tk.Button(
                quick,
                text=label,
                command=lambda ids=ids: self._set_bands(ids),
                bg=PANEL2,
                fg=MUTED,
                activebackground=PANEL3,
                activeforeground=TEXT,
                font=f_smallb,
                relief="flat",
                bd=0,
                padx=10,
                pady=4,
                cursor="hand2",
            ).pack(side="left", padx=(0, 6))

        tk.Frame(left, bg=BORDER, height=1).pack(fill="x", padx=12, pady=(2, 6))

        # sensitivity
        srow = tk.Frame(left, bg=PANEL)
        srow.pack(fill="x", padx=12, pady=(0, 0))
        tk.Label(srow, text="Signal threshold", bg=PANEL, fg=TEXT, font=f_smallb).pack(side="left")
        self.thresh_label = tk.Label(
            srow, text=f"{self.threshold_value:.1f} dB", bg=PANEL, fg=ACCENT, font=f_smallb
        )
        self.thresh_label.pack(side="right")
        self.thresh_scale = HScaleCanvas(
            left,
            width=392,
            height=26,
            minv=5.0,
            maxv=20.0,
            step=0.5,
            value=self.threshold_value,
            command=self._on_threshold,
            bg=PANEL,
            accent=ACCENT,
        )
        self.thresh_scale.pack(anchor="w", padx=10, pady=(0, 0))

        # options
        opts = tk.Frame(left, bg=PANEL)
        opts.pack(fill="x", padx=12, pady=(2, 0))
        self.auto_var = tk.BooleanVar(value=self.auto_resume_value)
        self.digital_var = tk.BooleanVar(value=self.digital_value)
        self.live_var = tk.BooleanVar(value=self.live_audio_value)
        self.record_var = tk.BooleanVar(value=self.record_audio_value)
        cb_style = dict(
            bg=PANEL,
            fg=TEXT,
            selectcolor=PANEL3,
            activebackground=PANEL,
            activeforeground=TEXT,
            highlightthickness=0,
            bd=0,
            font=f_small,
            anchor="w",
        )
        tk.Checkbutton(
            opts,
            text="Live audio while scanning (unmute)",
            variable=self.live_var,
            command=self._on_live_audio,
            **cb_style,
        ).pack(fill="x")
        tk.Checkbutton(
            opts,
            text="Auto-resume when signal ends",
            variable=self.auto_var,
            command=self._on_auto_resume,
            **cb_style,
        ).pack(fill="x")
        orow = tk.Frame(opts, bg=PANEL)
        orow.pack(fill="x")
        tk.Checkbutton(
            orow,
            text="Stop on digital (decoder)",
            variable=self.digital_var,
            command=self._on_digital,
            **cb_style,
        ).pack(side="left")
        tk.Checkbutton(
            orow,
            text="Record clips + history",
            variable=self.record_var,
            command=self._on_record,
            **cb_style,
        ).pack(side="right")

        prow = tk.Frame(opts, bg=PANEL)
        prow.pack(fill="x", pady=(4, 0))
        tk.Label(prow, text="Frequency correction", bg=PANEL, fg=TEXT, font=f_small).pack(side="left")
        for sym, delta in (("+", 1), ("\u2212", -1)):
            tk.Button(
                prow,
                text=sym,
                command=lambda d=delta: self._on_ppm(d),
                bg=PANEL2,
                fg=TEXT,
                activebackground=PANEL3,
                activeforeground=TEXT,
                font=f_smallb,
                relief="flat",
                bd=0,
                padx=7,
                pady=1,
                cursor="hand2",
            ).pack(side="right", padx=(3, 0))
        self.ppm_label = tk.Label(
            prow, text=f"{self.ppm_value:+d} ppm", bg=PANEL, fg=ACCENT, font=f_smallb, width=8
        )
        self.ppm_label.pack(side="right")

        utility = tk.Frame(left, bg=PANEL)
        utility.pack(anchor="w", padx=12, pady=(8, 0))
        for text, cmd in (
            ("Favorites", self._on_favorites),
            ("History / clips", self._on_history),
            ("Detection / audio", self._on_detection),
        ):
            tk.Button(
                utility,
                text=text,
                command=cmd,
                bg=PANEL2,
                fg=TEXT,
                activebackground=PANEL3,
                activeforeground=TEXT,
                font=f_smallb,
                relief="flat",
                bd=0,
                padx=10,
                pady=5,
                cursor="hand2",
            ).pack(side="left", padx=(0, 6))

        tk.Label(
            left,
            text="RTL-SDR R820T2 · 2.4 MS/s · gain 19.7 dB\nLog: ~/.config/hamscan/hamscan.log",
            bg=PANEL,
            fg=DIM,
            font=f_small,
            justify="left",
            anchor="w",
        ).pack(side="bottom", anchor="w", padx=12, pady=(0, 6))

        # right panel
        right = tk.Frame(content, bg=BG)
        right.pack(side="left", fill="both", expand=True)

        # status card
        card = tk.Frame(right, bg=PANEL, height=124, highlightthickness=1, highlightbackground=BORDER)
        card.pack(fill="x")
        card.pack_propagate(False)

        left_card = tk.Frame(card, bg=PANEL)
        left_card.pack(side="left", fill="both", expand=True, padx=14, pady=8)
        self.freq_label = tk.Label(left_card, text="---.---.---", bg=PANEL, fg=TEXT, font=f_big, anchor="w")
        self.freq_label.pack(anchor="w")
        self.meta_label = tk.Label(left_card, text="MHz", bg=PANEL, fg=MUTED, font=f_medn, anchor="w")
        self.meta_label.pack(anchor="w", pady=(0, 2))
        self.msg_label = tk.Label(
            left_card,
            text=self.status["message"],
            bg=PANEL,
            fg=MUTED,
            font=f_small,
            anchor="w",
            justify="left",
        )
        self.msg_label.pack(anchor="w", fill="x")

        right_card = tk.Frame(card, bg=PANEL, width=210)
        right_card.pack(side="right", fill="y", padx=14, pady=10)
        right_card.pack_propagate(False)
        self.snr_label = tk.Label(right_card, text="SNR  --", bg=PANEL, fg=ACCENT, font=f_med, anchor="e")
        self.snr_label.pack(anchor="e")
        self.class_label = tk.Label(right_card, text="", bg=PANEL, fg=GREEN, font=f_smallb, anchor="e")
        self.class_label.pack(anchor="e", pady=(2, 6))
        self.level_canvas = tk.Canvas(right_card, width=182, height=16, bg=PANEL3, highlightthickness=0)
        self.level_canvas.pack(anchor="e")
        self.level_fill = self.level_canvas.create_rectangle(0, 0, 0, 16, fill=GREEN, width=0)
        self.age_label = tk.Label(right_card, text="", bg=PANEL, fg=DIM, font=f_small, anchor="e")
        self.age_label.pack(anchor="e", pady=(4, 0))

        # spectrum canvas
        spec_wrap = tk.Frame(right, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        spec_wrap.pack(fill="both", expand=True, pady=(8, 8))
        self.spectrum_canvas = tk.Canvas(spec_wrap, bg="#05090d", highlightthickness=0, height=300)
        self.spectrum_canvas.pack(fill="both", expand=True)
        self.spectrum_canvas.bind("<Configure>", lambda e: self._draw_spectrum())
        self.spectrum_canvas.bind("<Button-1>", self._on_spectrum_click)

        # log panel
        log_wrap = tk.Frame(right, bg=PANEL, height=112, highlightthickness=1, highlightbackground=BORDER)
        log_wrap.pack(fill="x")
        log_wrap.pack_propagate(False)
        tk.Label(log_wrap, text="LOG", bg=PANEL, fg=DIM, font=f_smallb).pack(anchor="w", padx=8, pady=(4, 0))
        self.log_text = tk.Text(
            log_wrap,
            bg=PANEL,
            fg=MUTED,
            font=f_log,
            relief="flat",
            bd=0,
            highlightthickness=0,
            height=5,
            wrap="none",
            state="disabled",
        )
        self.log_text.pack(fill="both", expand=True, padx=8, pady=(0, 4))
        self.log_text.tag_configure("ok", foreground=GREEN)
        self.log_text.tag_configure("warn", foreground=AMBER)
        self.log_text.tag_configure("err", foreground=RED)

        # action bar
        action = tk.Frame(right, bg=BG, height=62)
        action.pack(fill="x", pady=(8, 0))
        action.pack_propagate(False)
        self.action_frame = tk.Frame(action, bg=BG)
        self.action_frame.pack(side="left", fill="both", expand=True)

        vol_frame = tk.Frame(action, bg=BG)
        vol_frame.pack(side="right", fill="y", padx=(8, 0))
        self.vol_label = tk.Label(
            vol_frame, text=f"VOL {self.volume_percent}%", bg=BG, fg=MUTED, font=f_smallb
        )
        self.vol_label.pack(anchor="e")
        self.vol_scale = HScaleCanvas(
            vol_frame,
            width=154,
            height=26,
            minv=0,
            maxv=100,
            step=1,
            value=self.volume_percent,
            command=self._on_volume,
            bg=BG,
            accent=ACCENT,
        )
        self.vol_scale.pack(anchor="e")

    def _build_band_buttons(self):
        for child in self.bands_frame.winfo_children():
            child.destroy()
        self.band_buttons = {}
        for band in self.visible_bands:
            row = tk.Frame(
                self.bands_frame, bg=PANEL2, highlightthickness=1,
                highlightbackground=BORDER, height=27,
            )
            row.pack(fill="x", pady=1)
            row.pack_propagate(False)
            btn = tk.Button(
                row,
                text=self._band_text(band, band["id"] in self.band_enabled),
                anchor="w", bg=PANEL2, fg=TEXT,
                activebackground=PANEL3, activeforeground=TEXT,
                font=self.band_font, relief="flat", bd=0, padx=8, pady=0,
                cursor="hand2", command=lambda bid=band["id"]: self._toggle_band(bid),
            )
            btn.pack(fill="both", expand=True)
            self.band_buttons[band["id"]] = btn

    def _band_text(self, band, enabled):
        mark = "●" if enabled else "○"
        start = band["start"] / 1e6
        stop = band["stop"] / 1e6
        if band["id"] == "12m":
            rng = "24.890–24.990"
        elif band["id"] == "1.25m":
            rng = "222.000–225.000"
        elif band["id"] == "23cm":
            rng = "1240–1300"
        else:
            rng = f"{start:.3f}–{stop:.3f}"
        if band["id"] == "weather":
            rng = "162.400–162.550"
        elif band["id"] == "emergency":
            rng = f"{len(band.get('channels', []))} ch"
        elif band["id"] == "favorites":
            rng = f"{len(band.get('channels', []))} ch"
        summary = {
            "70cm": "FM / SSB / dig",
            "23cm": "FM / SSB / dig",
            "favorites": "saved channels",
        }.get(band["id"], band["summary"])
        return f"{mark}  {band['name']:<7} {rng:>15}  {summary}"

    # ---------------- UI callbacks ----------------

    def _toggle_band(self, bid):
        if bid in self.band_enabled:
            self.band_enabled.discard(bid)
        else:
            self.band_enabled.add(bid)
        self.engine.set_bands(self.band_enabled)
        self._apply_band_styles()
        self._save_state()

    def _set_bands(self, ids):
        ids = set(ids)
        if ids == self.band_enabled:
            return
        self.band_enabled = ids
        self.engine.set_bands(self.band_enabled)
        self._apply_band_styles()
        self._save_state()

    def _apply_band_styles(self):
        for b in self.visible_bands:
            bid = b["id"]
            on = bid in self.band_enabled
            btn = self.band_buttons[bid]
            btn.configure(
                text=self._band_text(b, on),
                bg=GREEN_DARK if on else PANEL2,
                fg=TEXT if on else MUTED,
            )

    def _on_threshold(self, val):
        self.threshold_value = float(val)
        self.thresh_label.configure(text=f"{self.threshold_value:.1f} dB")
        self.engine.set_threshold(self.threshold_value)
        self._save_state()

    def _on_record(self):
        self.record_audio_value = bool(self.record_var.get())
        self.engine.set_record_audio(self.record_audio_value)
        self._save_state()

    def _on_live_audio(self):
        self.live_audio_value = bool(self.live_var.get())
        self.engine.set_live_audio(self.live_audio_value)
        self._save_state()

    def _on_auto_resume(self):
        self.auto_resume_value = bool(self.auto_var.get())
        self.engine.set_auto_resume(self.auto_resume_value, self.auto_resume_secs)
        self._save_state()

    def _on_digital(self):
        self.digital_value = bool(self.digital_var.get())
        self.engine.set_stop_on_digital(self.digital_value)
        self._save_state()

    def _on_ppm(self, delta):
        self.ppm_value = max(-100, min(100, self.ppm_value + delta))
        self.ppm_label.configure(text=f"{self.ppm_value:+d} ppm")
        self.engine.set_ppm(self.ppm_value)
        self._save_state()

    def _on_volume(self, val):
        self.volume_percent = int(float(val))
        self.vol_label.configure(text=f"VOL {self.volume_percent}%")
        self.engine.set_volume(self.volume_percent / 100.0)
        self._save_state()

    def _on_test_audio(self):
        self.engine._log("Test audio: playing beep through default sink...")
        threading.Thread(target=self._play_test_tone, daemon=True).start()

    def _play_test_tone(self):
        try:
            sink = AudioSink(log=self.engine._log)
            if not sink.start():
                self.engine._log("Test audio FAILED: could not open audio sink.")
                return
            sr = 48000
            n = int(0.75 * sr)
            t = np.arange(n) / sr
            env = np.minimum(1.0, np.minimum(t / 0.02, (0.75 - t) / 0.06))
            x = (0.3 * np.sin(2 * np.pi * 880.0 * t) * np.clip(env, 0, 1) * 32767).astype("<i2")
            for i in range(0, n, 960):
                sink.write(x[i : i + 960].tobytes())
                time.sleep(0.02)
            sink.stop()
            self.engine._log("Test audio finished. If you heard no beep, check speaker volume/sink.")
        except Exception as exc:
            self.engine._log(f"Test audio error: {exc}")

    # ---------------- favorites / history dialogs ----------------

    def _dialog_button(self, parent, text, command, color=PANEL2, fg=TEXT):
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=color,
            fg=fg,
            activebackground=PANEL3,
            activeforeground=TEXT,
            font=self._font(10, "bold"),
            relief="flat",
            bd=0,
            padx=12,
            pady=6,
            cursor="hand2",
        )

    def _new_dialog(self, title, subtitle):
        win = tk.Toplevel(self.root)
        win.configure(bg=BG)
        win.title(title)
        # Avoid two -fullscreen clients in i3: that changes main-window state
        # when a dialog opens and can crash Tk with BadWindow on close. An
        # unmanaged overlay covers the same 1280x720 display without letting
        # the window manager alter either window's fullscreen property.
        win.geometry("1280x720+0+0")
        win.transient(self.root)
        try:
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.lift()
            win.focus_force()
        except Exception:
            pass
        bar = tk.Frame(win, bg=PANEL, height=65)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        tk.Label(bar, text=title, bg=PANEL, fg=TEXT, font=self._font(20, "bold")).pack(
            side="left", padx=18
        )
        tk.Label(bar, text=subtitle, bg=PANEL, fg=MUTED, font=self._font(10)).pack(
            side="left", padx=10
        )
        body = tk.Frame(win, bg=BG)
        body.pack(fill="both", expand=True, padx=16, pady=12)
        win.protocol("WM_DELETE_WINDOW", lambda: self._close_dialog(win))
        win.bind("<Escape>", lambda _event: self._close_dialog(win))
        return win, body

    def _close_dialog(self, win):
        try:
            win.destroy()
        except Exception:
            pass
        # The dialog is an unmanaged overlay, so main-window fullscreen state
        # was never changed by i3. Restore focus only after the overlay is gone.
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

    def _on_favorites(self):
        win, body = self._new_dialog(
            "FAVORITES", "Saved memories · enable the Favs band to scan them"
        )
        entries = []
        listbox = tk.Listbox(
            body,
            bg=PANEL,
            fg=TEXT,
            selectbackground=GREEN_DARK,
            selectforeground=TEXT,
            font=self._font(11),
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            activestyle="none",
        )
        listbox.pack(fill="both", expand=True, padx=2, pady=(2, 8))

        form = tk.Frame(body, bg=PANEL)
        form.pack(fill="x", padx=2, pady=4)
        name_var = tk.StringVar(value="2m calling (local)")
        freq_var = tk.StringVar(value="146.520000")
        mode_var = tk.StringVar(value="fm")
        entry_style = dict(
            bg=PANEL2,
            fg=TEXT,
            insertbackground=TEXT,
            font=self._font(11),
            relief="flat",
            bd=5,
        )
        for col, (title, var, width) in enumerate(
            (("Name", name_var, 29), ("Frequency (MHz)", freq_var, 17))
        ):
            tk.Label(form, text=title, bg=PANEL, fg=MUTED, font=self._font(9)).grid(
                row=0, column=col, sticky="w", padx=8, pady=(7, 0)
            )
            tk.Entry(form, textvariable=var, width=width, **entry_style).grid(
                row=1, column=col, sticky="w", padx=8, pady=(0, 8)
            )
        tk.Label(form, text="Mode", bg=PANEL, fg=MUTED, font=self._font(9)).grid(
            row=0, column=2, sticky="w", padx=8
        )
        mode_menu = tk.OptionMenu(form, mode_var, *MODES)
        mode_menu.configure(
            bg=PANEL2,
            fg=TEXT,
            activebackground=PANEL3,
            activeforeground=TEXT,
            font=self._font(10, "bold"),
            relief="flat",
            bd=0,
            width=5,
            highlightthickness=0,
        )
        mode_menu.grid(row=1, column=2, sticky="w", padx=8, pady=(0, 8))
        status = tk.Label(body, text="", bg=BG, fg=MUTED, font=self._font(9), anchor="w")
        status.pack(fill="x", padx=4, pady=2)

        def refresh():
            nonlocal entries
            entries = list(self.engine.favorites.entries)
            listbox.delete(0, "end")
            for item in entries:
                tone = tone_summary(item.get("tone"))
                listbox.insert(
                    "end",
                    f"{'*' if item.get('priority') else ' '} {item['name']:<35} "
                    f"{item['freq']/1e6:10.6f} MHz  {item['mode'].upper():>3}"
                    + (f" · {tone}" if tone else ""),
                )
            self._apply_band_styles()

        def selected():
            sel = listbox.curselection()
            return int(sel[0]) if sel else None

        def on_select(_event=None):
            idx = selected()
            if idx is not None and idx < len(entries):
                item = entries[idx]
                name_var.set(item["name"])
                freq_var.set(f"{item['freq']/1e6:.6f}")
                mode_var.set(item["mode"])

        def add_from_form():
            try:
                freq = float(freq_var.get().strip()) * 1_000_000.0
                item = self.engine.add_favorite(name_var.get(), freq, mode_var.get())
                status.configure(
                    text=f"Saved {item['name']} · {item['freq']/1e6:.6f} MHz {item['mode'].upper()}",
                    fg=GREEN,
                )
                refresh()
            except Exception as exc:
                status.configure(text=f"Could not save favorite: {exc}", fg=RED)

        def save_active():
            st = self.status
            if st.get("state") not in ("listening", "checking") or not st.get("freq"):
                status.configure(text="Start listening or checking a signal first.", fg=AMBER)
                return
            name = f"{st.get('band') or 'Saved'} {st['freq']/1e6:.6f} MHz"
            try:
                self.engine.add_favorite(
                    name, st["freq"], st.get("mode") or "fm", tone=st.get("tone")
                )
                status.configure(text="Active signal saved to Favorites.", fg=GREEN)
                refresh()
            except Exception as exc:
                status.configure(text=f"Could not save favorite: {exc}", fg=RED)

        def remove():
            idx = selected()
            if idx is None:
                status.configure(text="Select a channel to remove.", fg=AMBER)
                return
            name = entries[idx]["name"]
            remaining = [item for i, item in enumerate(entries) if i != idx]
            self.engine.replace_favorites(remaining)
            status.configure(text=f"Removed {name}.", fg=MUTED)
            refresh()

        def defaults():
            self.engine.restore_favorite_defaults()
            status.configure(text="Restored NOAA, service, calling and emergency presets.", fg=GREEN)
            refresh()

        def close():
            self._close_dialog(win)

        def enable_and_close():
            self.band_enabled.add("favorites")
            self.engine.set_bands(self.band_enabled)
            self._apply_band_styles()
            self._save_state()
            close()

        def toggle_priority():
            idx = selected()
            if idx is None:
                status.configure(text="Select a channel to mark as a priority.", fg=AMBER)
                return
            entries[idx]["priority"] = not entries[idx].get("priority", False)
            enabled = entries[idx]["priority"]
            self.engine.replace_favorites(entries)
            status.configure(
                text=(
                    "Priority enabled: this channel will be checked alongside any band scan."
                    if enabled
                    else "Priority removed from this channel."
                ),
                fg=GREEN if enabled else MUTED,
            )
            refresh()

        def export_favs():
            try:
                path = self.engine.favorites.export_to(Path.home() / "hamscan-favorites.json")
                status.configure(text=f"Exported {len(entries)} channels to {path}", fg=GREEN)
            except Exception as exc:
                status.configure(text=f"Export failed: {exc}", fg=RED)

        def import_favs():
            try:
                count, path = self.engine.favorites.import_merge(Path.home() / "hamscan-favorites.json")
                refresh()
                status.configure(text=f"Merged {count} channels from {path}", fg=GREEN)
            except Exception as exc:
                status.configure(text=f"Import failed: {exc}", fg=RED)

        def import_csv():
            try:
                count, path = self.engine.favorites.import_merge(Path.home() / "hamscan-favorites.csv")
                refresh()
                status.configure(text=f"Merged {count} CHIRP channel(s) from {path}", fg=GREEN)
            except Exception as exc:
                status.configure(text=f"CHIRP CSV import failed: {exc}", fg=RED)

        def listen_from_form():
            try:
                freq = float(freq_var.get().strip()) * 1_000_000.0
                self.engine.start_manual(freq, mode_var.get())
                close()
            except Exception as exc:
                status.configure(text=f"Could not start manual monitor: {exc}", fg=RED)

        tools = tk.Frame(body, bg=BG)
        tools.pack(fill="x", pady=(4, 2))
        for text, callback in (
            ("Toggle priority", toggle_priority),
            ("Export JSON", export_favs),
            ("Import JSON", import_favs),
            ("Import CHIRP CSV", import_csv),
        ):
            self._dialog_button(tools, text, callback).pack(side="left", padx=(0, 8))
        priority_var = tk.BooleanVar(value=self.priority_enabled_value)
        priority_check = tk.Checkbutton(
            tools,
            text="Check priorities alongside any band scan",
            variable=priority_var,
            bg=BG,
            fg=TEXT,
            selectcolor=PANEL3,
            activebackground=BG,
            activeforeground=TEXT,
            highlightthickness=0,
            bd=0,
            font=self._font(9),
        )
        priority_check.pack(side="right", padx=6)

        def toggle_priority_scan():
            self.priority_enabled_value = bool(priority_var.get())
            self.engine.set_priority_enabled(self.priority_enabled_value)
            self._save_state()

        priority_check.configure(command=toggle_priority_scan)

        interval_text = tk.StringVar(
            value=f"Priority check every {self.priority_interval_value} ordinary chunks"
        )
        tk.Label(body, textvariable=interval_text, bg=BG, fg=MUTED, font=self._font(9)).pack(
            anchor="w", padx=8, pady=(5, 0)
        )

        def interval_changed(value):
            self.priority_interval_value = int(value)
            interval_text.set(f"Priority check every {self.priority_interval_value} ordinary chunks")
            self.engine.set_priority_interval(self.priority_interval_value)
            self._save_state()

        HScaleCanvas(
            body, width=560, height=24, minv=2, maxv=40, step=1,
            value=self.priority_interval_value, command=interval_changed,
            bg=BG, accent=ACCENT,
        ).pack(anchor="w", padx=6)

        buttons = tk.Frame(body, bg=BG)
        buttons.pack(fill="x", pady=(8, 2))
        for text, callback in (
            ("Add / update", add_from_form),
            ("Remove", remove),
            ("Save active signal", save_active),
            ("Listen now", listen_from_form),
            ("Restore presets", defaults),
            ("Enable Favs + close", enable_and_close),
            ("Close", close),
        ):
            self._dialog_button(
                buttons, text, callback, GREEN_DARK if text == "Add / update" else PANEL2
            ).pack(side="left", padx=(0, 8))
        listbox.bind("<<ListboxSelect>>", on_select)
        listbox.bind("<Delete>", lambda _e: remove())
        refresh()

    def _save_current_favorite(self):
        st = self.status
        if st.get("state") != "listening" or not st.get("freq"):
            return
        name = f"{st.get('band') or 'Saved'} {st['freq']/1e6:.6f} MHz"
        try:
            self.engine.add_favorite(
                name, st["freq"], st.get("mode") or "fm", tone=st.get("tone")
            )
            self._apply_band_styles()
            self._append_log(f"Favorite saved: {name}")
        except Exception as exc:
            self._append_log(f"Favorite save failed: {exc}", "warn")

    def _lockout_current(self):
        st = self.status
        if st.get("state") != "listening" or not st.get("freq"):
            return
        self.engine.lockout_frequency(st["freq"], "manual skip from listening")
        self.engine.resume_scan()

    def _history_row(self, item):
        stamp = time.strftime("%H:%M:%S", time.localtime(item.get("ts", time.time())))
        kind = "HIT " if item.get("kind") == "hit" else "chk "
        wav = "WAV" if item.get("wav") else "---"
        duration = f" {float(item.get('duration', 0.0)):5.1f}s" if item.get("kind") == "hit" else "       "
        return (
            f"{stamp} {kind}{fmt_freq(item.get('freq'))} {str(item.get('mode', '')).upper():<4}"
            f" {float(item.get('snr', 0.0)):5.1f}dB{duration} {wav} {item.get('label', '')}"
        )

    def _on_history(self):
        win, body = self._new_dialog(
            "HISTORY & CLIPS", "Newest first · oldest WAVs removed above 64 MiB"
        )
        items = []
        listbox = tk.Listbox(
            body,
            bg=PANEL,
            fg=TEXT,
            selectbackground=GREEN_DARK,
            selectforeground=TEXT,
            font=self._font(10),
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            activestyle="none",
        )
        listbox.pack(fill="both", expand=True, padx=2, pady=(2, 8))
        detail = tk.Label(
            body,
            text="Select an entry.",
            bg=BG,
            fg=MUTED,
            font=self._font(9),
            justify="left",
            anchor="w",
            wraplength=1190,
        )
        detail.pack(fill="x", padx=4, pady=4)

        def refresh():
            nonlocal items
            items = list(reversed(self.engine.history.list_history(400)))
            listbox.delete(0, "end")
            if not items:
                listbox.insert("end", "No checks or hits recorded yet. Start Scan to collect history.")
            for item in items:
                listbox.insert("end", self._history_row(item))

        def selected():
            sel = listbox.curselection()
            if not sel or not items:
                return None
            idx = int(sel[0])
            return items[idx] if idx < len(items) else None

        def show_detail(_event=None):
            item = selected()
            if not item:
                return
            wav = item.get("wav") or "no audio clip"
            identity_parts = [
                tone_summary(item.get("tone")),
                digital_metadata_summary(item.get("metadata")),
            ]
            identity = " · ".join(part for part in identity_parts if part)
            identity = f"\n{identity}" if identity else ""
            extra = (
                f" · listening {float(item.get('duration', 0.0)):.1f} s"
                if item.get("kind") == "hit"
                else ""
            )
            detail.configure(
                text=(
                    f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(item.get('ts', time.time())))}"
                    f" · {item.get('band', '')} · {item.get('mode', '').upper()}"
                    f" · SNR {float(item.get('snr', 0.0)):.1f} dB{extra}"
                    f" · {item.get('voice_backend', 'heuristic')}{identity}\n{wav}"
                )
            )

        def add_favorite():
            item = selected()
            if not item:
                detail.configure(text="Select a history entry first.")
                return
            try:
                self.engine.add_favorite(
                    f"{item.get('band') or 'Saved'} {item['freq']/1e6:.6f} MHz",
                    item["freq"],
                    item.get("mode") or "fm",
                    tone=item.get("tone"),
                )
                detail.configure(text="Added this frequency to Favorites.", fg=GREEN)
                self._apply_band_styles()
            except Exception as exc:
                detail.configure(text=f"Could not save favorite: {exc}", fg=RED)

        def lockout():
            item = selected()
            if not item:
                return
            self.engine.lockout_frequency(item["freq"], "manual skip from history")
            detail.configure(text="Permanently locked out this frequency.", fg=AMBER)

        def close():
            self._stop_replay()
            self._close_dialog(win)

        buttons = tk.Frame(body, bg=BG)
        buttons.pack(fill="x", pady=(8, 2))
        for text, callback in (
            ("Channel activity", lambda: (
                self._stop_replay(), self._close_dialog(win), self._on_activity()
            )),
            ("Replay clip", lambda: self._play_history_clip(selected())),
            ("+ Favorite", add_favorite),
            ("Permanent lockout", lockout),
            ("Clear timed skips", lambda: self.engine.clear_rejects(False)),
            ("Clear ALL lockouts", lambda: self.engine.clear_rejects(True)),
            ("Refresh", refresh),
            ("Close", close),
        ):
            self._dialog_button(buttons, text, callback).pack(side="left", padx=(0, 8))
        listbox.bind("<<ListboxSelect>>", show_detail)
        listbox.bind("<Double-Button-1>", lambda _e: self._play_history_clip(selected()))
        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", lambda _event: close())
        refresh()

    def _on_activity(self):
        win, body = self._new_dialog(
            "CHANNEL ACTIVITY", "Actual monitored hits · last heard, airtime and signal identity"
        )
        rows = []
        sort_recent = tk.BooleanVar(value=True)
        listbox = tk.Listbox(
            body, bg=PANEL, fg=TEXT, selectbackground=GREEN_DARK,
            selectforeground=TEXT, font=self._font(10), relief="flat", bd=0,
            activestyle="none", highlightthickness=1, highlightbackground=BORDER,
        )
        listbox.pack(fill="both", expand=True, padx=2, pady=4)
        detail = tk.Label(
            body, text="", bg=BG, fg=MUTED, font=self._font(10),
            anchor="w", justify="left", wraplength=1190,
        )
        detail.pack(fill="x", padx=4, pady=5)

        def refresh():
            nonlocal rows
            rows = self.engine.history.activity_summary()
            rows.sort(
                key=(lambda row: row["last_heard"]) if sort_recent.get()
                else (lambda row: row["activity_seconds"]),
                reverse=True,
            )
            listbox.delete(0, "end")
            if not rows:
                listbox.insert("end", "No listening hits yet. Rejected checks are not counted.")
            for row in rows:
                last = time.strftime("%m-%d %H:%M:%S", time.localtime(row["last_heard"]))
                identity_parts = [tone_summary(row.get("tone")), digital_metadata_summary(row.get("metadata"))]
                identity = " · ".join(part for part in identity_parts if part)
                text = (
                    f"{row['freq']/1e6:11.6f} MHz · {row['hit_count']:3d} hits · "
                    f"{row['activity_seconds']:7.1f}s · {last}"
                )
                listbox.insert("end", text + (f" · {identity}" if identity else ""))

        def selected():
            selected_indexes = listbox.curselection()
            if not selected_indexes or not rows:
                return None
            index = int(selected_indexes[0])
            return rows[index] if index < len(rows) else None

        def show_detail(_event=None):
            row = selected()
            if row:
                detail.configure(text=(
                    f"{row.get('band') or ''} · {row.get('mode', 'fm').upper()} · "
                    f"{row['hit_count']} hit(s) · last heard "
                    f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(row['last_heard']))}"
                ))

        def listen():
            row = selected()
            if not row:
                detail.configure(text="Select a channel first.", fg=AMBER)
                return
            try:
                self.engine.start_manual(row["freq"], row.get("mode") or "fm")
                self._close_dialog(win)
            except Exception as exc:
                detail.configure(text=str(exc), fg=RED)

        def export():
            try:
                path, count = self.engine.history.export_activity_csv(
                    Path.home() / "hamscan-activity.csv"
                )
                detail.configure(text=f"Exported {count} active channels to {path}", fg=GREEN)
            except Exception as exc:
                detail.configure(text=f"Export failed: {exc}", fg=RED)

        buttons = tk.Frame(body, bg=BG)
        buttons.pack(fill="x", pady=6)
        for text, callback in (
            ("Listen now", listen), ("Export CSV", export), ("Refresh", refresh),
            ("Recent / busiest", lambda: (sort_recent.set(not sort_recent.get()), refresh())),
            ("Close", lambda: self._close_dialog(win)),
        ):
            self._dialog_button(buttons, text, callback).pack(side="left", padx=(0, 8))
        listbox.bind("<<ListboxSelect>>", show_detail)
        listbox.bind("<Double-Button-1>", lambda _event: listen())
        win.bind("<Escape>", lambda _event: self._close_dialog(win))
        refresh()

    def _on_region(self):
        win, body = self._new_dialog(
            "REGION & SERVICE PRESETS", "Band ranges and managed channels · custom Favorites are retained"
        )
        panel = tk.Frame(body, bg=PANEL, padx=24, pady=22)
        panel.pack(fill="x", padx=2, pady=5)
        region_var = tk.StringVar(value=self.region_value)
        radio_style = dict(
            bg=PANEL, fg=TEXT, selectcolor=PANEL3, activebackground=PANEL,
            activeforeground=TEXT, highlightthickness=0, bd=0,
            font=self._font(12, "bold"), anchor="w", justify="left",
        )
        for region_id, info in REGIONS.items():
            tk.Radiobutton(
                panel, text=info["name"], variable=region_var, value=region_id,
                **radio_style,
            ).pack(fill="x", pady=(5, 0))
            tk.Label(
                panel, text=info["description"], bg=PANEL, fg=MUTED,
                font=self._font(10), anchor="w", justify="left", wraplength=1120,
            ).pack(fill="x", padx=28, pady=(2, 10))
        tk.Label(
            body,
            text=(
                "Changing the preset updates band extents/mode segments, managed calling/service channels "
                "and Weather availability.\n"
                "Your custom Favorites, priorities, band profiles and PPM correction are preserved.\n\n"
                "National allocations and permitted services vary within every IARU region. "
                "Check your local band plan; these are practical receive-only defaults, not legal advice."
            ),
            bg=BG, fg=MUTED, font=self._font(11), justify="left", anchor="w",
            wraplength=1160,
        ).pack(fill="x", padx=10, pady=12)
        status = tk.Label(body, text="", bg=BG, fg=GREEN, font=self._font(10), anchor="w")
        status.pack(fill="x", padx=10, pady=4)

        def apply_selected():
            region_id = region_var.get()
            self.region_value = region_id
            apply_region(region_id)
            self.visible_bands = [b for b in BANDS if not b.get("hidden")]
            visible_ids = {b["id"] for b in self.visible_bands}
            self.band_enabled.intersection_update(visible_ids)
            self.engine.set_bands(self.band_enabled)
            self.engine.install_region_presets(region_id)
            self._build_band_buttons()
            self._apply_band_styles()
            self._save_state()
            status.configure(text=f"Applied {region_info(region_id)['name']}; custom Favorites retained.")

        buttons = tk.Frame(body, bg=BG)
        buttons.pack(fill="x", padx=4, pady=8)
        self._dialog_button(buttons, "Apply preset", apply_selected).pack(side="left", padx=(0, 8))
        self._dialog_button(buttons, "Close", lambda: self._close_dialog(win)).pack(side="left")

    def _on_detection(self):
        win, body = self._new_dialog(
            "DETECTION & AUDIO", "Voice detector, speech threshold and speaker test"
        )
        panel = tk.Frame(body, bg=PANEL, padx=22, pady=20)
        panel.pack(fill="x", padx=2, pady=4)
        backend_label = tk.Label(panel, text="", bg=PANEL, fg=GREEN, font=self._font(15, "bold"))
        backend_label.pack(anchor="w")
        digital_backend_label = tk.Label(panel, text="", bg=PANEL, fg=GREEN, font=self._font(11, "bold"))
        digital_backend_label.pack(anchor="w", pady=(5, 0))
        tk.Label(
            panel,
            text=(
                "Silero VAD classifies 16 kHz receiver audio directly with ONNX Runtime.\n"
                "It runs on verification/listening audio, not on the RF spectrum. "
                "A tone is rejected before inference.\n"
                "The existing classifier remains an automatic fallback."
            ),
            bg=PANEL,
            fg=MUTED,
            justify="left",
            font=self._font(11),
        ).pack(anchor="w", pady=(12, 18))
        vad_var = tk.BooleanVar(value=self.vad_enabled_value)
        check = tk.Checkbutton(
            panel,
            text="Use Silero neural VAD for analog speech",
            variable=vad_var,
            bg=PANEL,
            fg=TEXT,
            selectcolor=PANEL3,
            activebackground=PANEL,
            activeforeground=TEXT,
            highlightthickness=0,
            bd=0,
            font=self._font(11, "bold"),
            anchor="w",
        )
        check.pack(fill="x", anchor="w", pady=(0, 8))
        fast_var = tk.BooleanVar(value=self.fast_demod_value)
        fast_check = tk.Checkbutton(
            panel,
            text="Fast in-process I/Q demodulation (fewer rtl_fm startups)",
            variable=fast_var,
            bg=PANEL,
            fg=TEXT,
            selectcolor=PANEL3,
            activebackground=PANEL,
            activeforeground=TEXT,
            highlightthickness=0,
            bd=0,
            font=self._font(10),
            anchor="w",
        )
        fast_check.pack(fill="x", anchor="w", pady=(0, 8))

        def toggle_fast():
            self.fast_demod_value = bool(fast_var.get())
            self.engine.set_fast_demod(self.fast_demod_value)
            self._save_state()

        fast_check.configure(command=toggle_fast)

        digital_var = tk.BooleanVar(value=self.digital_value)
        digital_check = tk.Checkbutton(
            panel,
            text="Stop on real digital sync and play decoded voice (DSD-FME)",
            variable=digital_var,
            bg=PANEL, fg=TEXT, selectcolor=PANEL3,
            activebackground=PANEL, activeforeground=TEXT,
            highlightthickness=0, bd=0, font=self._font(10), anchor="w",
        )
        digital_check.pack(fill="x", anchor="w", pady=(0, 0))
        tk.Label(
            panel,
            text="Auto sync: DMR/P25/D-Star/YSF/X2 · forced probes for NXDN, dPMR and M17. No key handling.",
            bg=PANEL, fg=MUTED, font=self._font(9), anchor="w",
        ).pack(anchor="w", pady=(0, 5))

        def toggle_digital():
            self.digital_value = bool(digital_var.get())
            self.digital_var.set(self.digital_value)
            self.engine.set_stop_on_digital(self.digital_value)
            self._save_state()
            refresh()

        digital_check.configure(command=toggle_digital)

        threshold_text = tk.StringVar(value=f"VAD threshold: {self.vad_threshold_value:.2f}")
        tk.Label(panel, textvariable=threshold_text, bg=PANEL, fg=TEXT, font=self._font(11, "bold")).pack(
            anchor="w", pady=(14, 0)
        )
        tk.Label(
            panel,
            text="Higher = fewer noise false positives · lower = try to catch weak/brief speech",
            bg=PANEL,
            fg=MUTED,
            font=self._font(9),
        ).pack(anchor="w", pady=(0, 8))

        def threshold_changed(value):
            self.vad_threshold_value = float(value)
            threshold_text.set(f"VAD threshold: {self.vad_threshold_value:.2f}")
            self.engine.set_vad_threshold(self.vad_threshold_value)
            self._save_state()

        slider = HScaleCanvas(
            panel,
            width=560,
            height=30,
            minv=0.2,
            maxv=0.8,
            step=0.05,
            value=self.vad_threshold_value,
            command=threshold_changed,
            bg=PANEL,
            accent=ACCENT,
        )
        slider.pack(anchor="w", pady=(0, 10))

        squelch_text = tk.StringVar(
            value=("Squelch: off" if self.squelch_value <= 0 else f"Squelch (speaker only): {self.squelch_value:.3f} RMS")
        )
        tk.Label(panel, textvariable=squelch_text, bg=PANEL, fg=TEXT, font=self._font(10, "bold")).pack(
            anchor="w", pady=(8, 0)
        )

        def squelch_changed(value):
            self.squelch_value = float(value)
            squelch_text.set("Squelch: off" if self.squelch_value <= 0 else f"Squelch (speaker only): {self.squelch_value:.3f} RMS")
            self.engine.set_squelch(self.squelch_value)
            self._save_state()

        HScaleCanvas(
            panel,
            width=560,
            height=24,
            minv=0.0,
            maxv=0.05,
            step=0.001,
            value=self.squelch_value,
            command=squelch_changed,
            bg=PANEL,
            accent=ACCENT,
        ).pack(anchor="w")
        tk.Label(
            panel,
            text="Mutes quiet speaker output only; VAD, verification and WAV capture still use raw receiver audio.",
            bg=PANEL,
            fg=MUTED,
            font=self._font(9),
        ).pack(anchor="w", pady=(0, 6))

        hang_text = tk.StringVar(value=f"Auto-resume after no voice: {self.auto_resume_secs:.0f} s")
        tk.Label(panel, textvariable=hang_text, bg=PANEL, fg=TEXT, font=self._font(10, "bold")).pack(
            anchor="w", pady=(6, 0)
        )

        def hang_changed(value):
            self.auto_resume_secs = float(value)
            hang_text.set(f"Auto-resume after no voice: {self.auto_resume_secs:.0f} s")
            self.engine.set_auto_resume(self.auto_resume_value, self.auto_resume_secs)
            self._save_state()

        HScaleCanvas(
            panel,
            width=560,
            height=24,
            minv=2.0,
            maxv=30.0,
            step=1.0,
            value=self.auto_resume_secs,
            command=hang_changed,
            bg=PANEL,
            accent=ACCENT,
        ).pack(anchor="w", pady=(0, 4))

        detail = tk.Label(
            panel,
            text="",
            bg=PANEL,
            fg=MUTED,
            font=self._font(9),
            justify="left",
            anchor="w",
            wraplength=1150,
        )
        detail.pack(fill="x", anchor="w", pady=(10, 0))

        def refresh():
            info = self.engine.vad_info()
            dinfo = self.engine.digital_info()
            self.digital_value = bool(dinfo["enabled"])
            digital_var.set(self.digital_value)
            self.digital_var.set(self.digital_value)
            digital_backend_label.configure(
                text=(
                    "DIGITAL: DSD-FME sync + decoded voice"
                    if dinfo["available"] else
                    "DIGITAL: decoder unavailable · audio-shape fallback only"
                ),
                fg=GREEN if dinfo["available"] else AMBER,
            )
            active = info["backend"] == "silero-vad"
            backend_label.configure(
                text="ACTIVE: Silero VAD" if active else "ACTIVE: heuristic classifier",
                fg=GREEN if active else AMBER,
            )
            self.vad_threshold_value = float(info["threshold"])
            self.vad_enabled_value = bool(info["enabled"])
            vad_var.set(self.vad_enabled_value)
            if info["available"]:
                detail.configure(text=f"Model: {info['model']}", fg=MUTED)
                check.configure(state="normal")
            else:
                error = info.get("error") or "Model unavailable"
                detail.configure(
                    text=(
                        f"Silero unavailable: {error}\n"
                        "Install with: python3 -m pip install --user --break-system-packages "
                        "'onnxruntime>=1.16.1,<2'\n"
                        "HamScan continues to work with the heuristic classifier."
                    ),
                    fg=AMBER,
                )
                check.configure(state="disabled")

        def toggle():
            self.vad_enabled_value = bool(vad_var.get())
            self.engine.set_vad_enabled(self.vad_enabled_value)
            self._save_state()
            refresh()

        check.configure(command=toggle)
        buttons = tk.Frame(body, bg=BG)
        buttons.pack(fill="x", pady=(12, 2))
        self._dialog_button(buttons, "Test beep", self._on_test_audio).pack(side="left", padx=(0, 8))
        self._dialog_button(
            buttons,
            "Band profiles",
            lambda: (self._close_dialog(win), self._on_band_profiles()),
        ).pack(side="left", padx=(0, 8))
        self._dialog_button(
            buttons,
            "Region / presets",
            lambda: (self._close_dialog(win), self._on_region()),
        ).pack(side="left", padx=(0, 8))
        self._dialog_button(buttons, "Close", lambda: self._close_dialog(win)).pack(side="left")
        refresh()

    def _on_band_profiles(self):
        win, body = self._new_dialog(
            "BAND PROFILES", "Threshold and tuner gain overrides · applied on the next chunk"
        )
        bands = list(self.visible_bands)
        listbox = tk.Listbox(
            body,
            bg=PANEL,
            fg=TEXT,
            selectbackground=GREEN_DARK,
            font=self._font(10),
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            activestyle="none",
        )
        listbox.pack(fill="both", expand=True, padx=2, pady=(2, 8))
        panel = tk.Frame(body, bg=PANEL)
        panel.pack(fill="x", padx=2, pady=4)
        override_var = tk.BooleanVar(value=False)
        status = tk.Label(body, text="", bg=BG, fg=MUTED, font=self._font(9), anchor="w")
        status.pack(fill="x", padx=4, pady=4)

        def refresh():
            listbox.delete(0, "end")
            for band in bands:
                profile = self.engine.band_profiles.get(band["id"], {})
                mark = "override" if profile else "global"
                threshold = profile.get("threshold_db", self.engine.threshold_db)
                gain = profile.get("gain_db", self.engine.gain_db)
                listbox.insert(
                    "end",
                    f"{band['id']:<10} threshold {threshold:5.1f} dB · gain {gain:5.1f} dB · {mark}",
                )

        def selected_band():
            selection = listbox.curselection()
            if selection:
                return bands[int(selection[0])]
            return bands[0] if bands else None

        threshold_value = tk.StringVar()
        gain_value = tk.StringVar()
        tk.Label(panel, textvariable=threshold_value, bg=PANEL, fg=TEXT, font=self._font(10)).grid(
            row=0, column=0, sticky="w", padx=12, pady=(12, 0)
        )
        tk.Label(panel, textvariable=gain_value, bg=PANEL, fg=TEXT, font=self._font(10)).grid(
            row=0, column=1, sticky="w", padx=12, pady=(12, 0)
        )

        threshold_slider = HScaleCanvas(
            panel, width=520, height=26, minv=5.0, maxv=20.0, step=0.5,
            value=self.engine.threshold_db,
            command=lambda value: threshold_value.set(f"Threshold: {value:.1f} dB"),
            bg=PANEL, accent=ACCENT,
        )
        threshold_slider.grid(row=1, column=0, padx=10, sticky="w")
        gain_slider = HScaleCanvas(
            panel, width=520, height=26, minv=0.0, maxv=49.6, step=0.1,
            value=self.engine.gain_db,
            command=lambda value: gain_value.set(f"Tuner gain: {value:.1f} dB"),
            bg=PANEL, accent=ACCENT,
        )
        gain_slider.grid(row=1, column=1, padx=10, sticky="w")

        def load_band(_event=None):
            band = selected_band()
            if not band:
                return
            profile = self.engine.band_profiles.get(band["id"], {})
            override_var.set(bool(profile))
            threshold = profile.get("threshold_db", self.engine.threshold_db)
            gain = profile.get("gain_db", self.engine.gain_db)
            threshold_slider.set_value(threshold)
            gain_slider.set_value(gain)
            threshold_value.set(f"Threshold: {threshold:.1f} dB")
            gain_value.set(f"Tuner gain: {gain:.1f} dB")

        override = tk.Checkbutton(
            panel,
            text="Override selected band (unset = use global defaults)",
            variable=override_var,
            bg=PANEL,
            fg=TEXT,
            selectcolor=PANEL3,
            activebackground=PANEL,
            activeforeground=TEXT,
            highlightthickness=0,
            bd=0,
            font=self._font(10),
            anchor="w",
        )
        override.grid(row=2, column=0, columnspan=2, sticky="w", padx=10, pady=(4, 8))

        def apply_profile():
            band = selected_band()
            if not band:
                return
            profiles = dict(self.engine.band_profiles)
            if override_var.get():
                profiles[band["id"]] = {
                    "threshold_db": float(threshold_slider.value),
                    "gain_db": float(gain_slider.value),
                }
            else:
                profiles.pop(band["id"], None)
            self.engine.set_band_profiles(profiles)
            self.band_profiles_value = dict(self.engine.band_profiles)
            self._save_state()
            self._apply_status_style_safely()
            refresh()
            status.configure(
                text=f"Saved {band['id']} profile; it takes effect at the next chunk boundary.",
                fg=GREEN,
            )

        def reset_current():
            band = selected_band()
            if not band:
                return
            profiles = dict(self.engine.band_profiles)
            profiles.pop(band["id"], None)
            self.engine.set_band_profiles(profiles)
            self.band_profiles_value = dict(self.engine.band_profiles)
            self._save_state()
            override_var.set(False)
            refresh()
            status.configure(text=f"{band['id']} restored to global defaults.", fg=MUTED)

        def reset_all():
            self.engine.set_band_profiles({})
            self.band_profiles_value = {}
            self._save_state()
            refresh()
            load_band()
            status.configure(text="All bands restored to global threshold and gain defaults.", fg=MUTED)

        buttons = tk.Frame(body, bg=BG)
        buttons.pack(fill="x", pady=(8, 2))
        for text, callback in (
            ("Apply", apply_profile),
            ("Reset this band", reset_current),
            ("Reset all", reset_all),
            ("Close", lambda: self._close_dialog(win)),
        ):
            self._dialog_button(buttons, text, callback).pack(side="left", padx=(0, 8))
        tk.Label(
            body,
            text="Priority channels use the Favorites profile. Other bands use global threshold and gain.",
            bg=BG,
            fg=MUTED,
            font=self._font(9),
        ).pack(anchor="w", padx=4)
        listbox.bind("<<ListboxSelect>>", load_band)
        refresh()
        if bands:
            listbox.selection_set(0)
            load_band()

    def _apply_status_style_safely(self):
        # Profile application doesn't change a status badge, but band list and
        # status text should not need a new full-screen redraw.
        self._apply_band_styles()

    def _play_history_clip(self, item):
        if not item:
            return
        path = item.get("wav")
        if not path or not Path(path).is_file():
            self._append_log("No saved clip for that entry (recording off, or quota cleanup removed it).")
            return
        self._stop_replay()
        self._replay_stop = False

        def worker():
            sink = AudioSink(log=self.engine._log)
            self._replay_sink = sink
            if not sink.start():
                self.engine._log("Clip replay failed to open the audio sink.")
                return
            try:
                with wave.open(str(path), "rb") as wav:
                    while not self._replay_stop:
                        raw = wav.readframes(960)
                        if not raw:
                            break
                        if self.volume_percent != 100:
                            x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
                            x = np.clip(x * (self.volume_percent / 100.0), -1.0, 1.0)
                            raw = (x * 32767.0).astype("<i2").tobytes()
                        sink.write(raw)
                self.engine._log(f"Replayed clip: {Path(path).name}")
            except Exception as exc:
                self.engine._log(f"Clip replay failed: {exc}")
            finally:
                sink.stop()
                if self._replay_sink is sink:
                    self._replay_sink = None

        threading.Thread(target=worker, daemon=True).start()

    def _stop_replay(self):
        self._replay_stop = True
        sink = self._replay_sink
        self._replay_sink = None
        if sink:
            sink.stop()

    def _on_start(self):
        if not self.band_enabled:
            self._append_log("Select at least one band first.", "warn")
            return
        self.engine.start_scan()

    def _on_stop(self):
        st = self.status.get("state")
        if st in ("scanning", "checking", "listening", "sdrpp", "error"):
            self.engine.stop_scan()

    def _on_resume(self):
        self.engine.resume_scan()

    def _on_sdrpp(self):
        if self.status.get("state") == "listening":
            self.engine.open_in_sdrpp()

    def _on_enter(self, _event=None):
        st = self.status.get("state")
        if st in ("idle", "error"):
            self._on_start()
        elif st == "listening":
            self._on_resume()
        return "break"

    def _on_close_sdrpp(self):
        self.engine.close_sdrpp()

    def on_close(self):
        self._stop_replay()
        self._save_state()
        try:
            self.engine.shutdown()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    # ---------------- event pump ----------------

    def _pump(self):
        latest_status = None
        try:
            for _ in range(80):
                try:
                    typ, payload = self.q.get_nowait()
                except queue.Empty:
                    break
                if typ == "log":
                    self._append_log(payload)
                elif typ == "status":
                    latest_status = payload
        except Exception:
            pass
        if latest_status is not None:
            self._apply_status(latest_status)
        self.root.after(50, self._pump)

    def _append_log(self, msg, tag=None):
        try:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", msg.rstrip() + "\n", tag or "")
            lines = int(self.log_text.index("end-1c").split(".")[0])
            if lines > 120:
                self.log_text.delete("1.0", f"{lines-100}.0")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass

    def _apply_status(self, st):
        prev_state = self.prev_state
        self.status = st
        state = st.get("state", "idle")
        if state == "listening" and prev_state != "listening":
            self.level_history.clear()
        if state == "listening":
            self.level_history.append(float(st.get("level") or 0.0))
        label, fg, bg = STATE_LABELS.get(state, ("?", TEXT, PANEL3))
        self.state_label.configure(text=label, fg=fg, bg=bg)
        if state == "sdrpp" and prev_state != "sdrpp":
            try:
                self.root.withdraw()
            except Exception:
                pass
        elif state != "sdrpp" and prev_state == "sdrpp":
            try:
                self.root.deiconify()
                self.root.attributes("-fullscreen", True)
            except Exception:
                pass

        freq = st.get("freq")
        self.freq_label.configure(text=fmt_freq(freq) if freq else "---.---.---")
        band = st.get("band")
        mode = st.get("mode")
        parts = ["MHz"]
        if band:
            parts.append(f"{band} band")
        if mode:
            parts.append(mode.upper())
        if state == "listening" and st.get("label"):
            parts.append(st["label"].upper())
        if state == "listening" and st.get("tone"):
            parts.append(tone_summary(st["tone"]))
        if state == "listening" and st.get("digital_metadata"):
            identity = digital_metadata_summary(st["digital_metadata"])
            if identity:
                parts.append(identity)
        self.meta_label.configure(text="  ·  ".join(parts))
        self.msg_label.configure(text=st.get("message", ""))

        snr = st.get("snr")
        self.snr_label.configure(text=f"SNR {snr:5.1f} dB" if snr is not None else "SNR  --")
        if state == "listening":
            lab = (st.get("label") or "").upper()
            color = GREEN if lab == "VOICE" else AMBER if "DIGITAL" in lab else MUTED
            self.class_label.configure(text=lab or "AUDIO", fg=color)
        elif state == "checking":
            self.class_label.configure(text="VERIFYING AUDIO", fg=AMBER)
        elif state == "sdrpp":
            self.class_label.configure(text="EXTERNAL APP", fg=PINK)
        else:
            self.class_label.configure(text="")

        lvl = max(0.0, min(1.0, float(st.get("level") or 0.0)))
        self.level_canvas.coords(self.level_fill, 0, 0, int(182 * lvl), 16)
        self.level_canvas.itemconfigure(self.level_fill, fill=GREEN if state == "listening" else ACCENT)

        if state == "listening":
            age = st.get("voice_age")
            auto = "manual monitor - no auto-resume" if st.get("manual") else (
                "auto-resume in %.0fs" % max(0.0, self.auto_resume_secs - age)
                if (age is not None and self.auto_resume_value) else ""
            )
            self.age_label.configure(text=auto)
        else:
            self.age_label.configure(text="")

        spurs = st.get("spur_count") or 0
        parts = []
        if st.get("pass_num"):
            parts.append(f"pass {st['pass_num']}")
        if spurs:
            parts.append(f"internal spurs ignored: {spurs}")
        self.spur_label.configure(text="  ·  ".join(parts))
        # Rebuilding the action bar on every status refresh makes its buttons
        # flash; only rebuild it when the state actually changes.
        if state != prev_state:
            self._update_action_bar(state)
        self._draw_spectrum()
        self.prev_state = state

    def _update_action_bar(self, state=None):
        if state is None:
            state = self.status.get("state", "idle")
        for child in self.action_frame.winfo_children():
            child.destroy()
        f_bigbtn = self._font(12, "bold")
        f_btn = self._font(10, "bold")

        def btn(parent, text, cmd, bg, fg, padx=16, pady=8, font=None):
            return tk.Button(
                parent,
                text=text,
                command=cmd,
                bg=bg,
                fg=fg,
                activebackground=PANEL3,
                activeforeground=TEXT,
                font=font or f_bigbtn,
                relief="flat",
                bd=0,
                padx=padx,
                pady=pady,
                cursor="hand2",
            )

        if state in ("idle", "error"):
            btn(self.action_frame, "▶  START SCAN", self._on_start, GREEN, BG, padx=26).pack(side="left", fill="y")
        elif state in ("scanning", "checking"):
            btn(self.action_frame, "■  STOP SCAN", self._on_stop, PANEL3, TEXT, padx=22).pack(side="left", fill="y")
            tk.Label(
                self.action_frame,
                text="Listening is automatic when voice is found",
                bg=BG,
                fg=DIM,
                font=f_btn,
            ).pack(side="left", padx=14)
        elif state == "listening":
            btn(self.action_frame, "▶  RESUME SCAN", self._on_resume, GREEN, BG, padx=20).pack(side="left", fill="y")
            btn(self.action_frame, "Open SDR++", self._on_sdrpp, PANEL3, TEXT, padx=10, pady=8, font=f_btn).pack(
                side="left", padx=(8, 0), fill="y"
            )
            btn(self.action_frame, "Previous", self.engine.previous_channel, PANEL2, TEXT, padx=8, pady=8, font=f_btn).pack(
                side="left", padx=(6, 0), fill="y"
            )
            btn(self.action_frame, "−1k", lambda: self.engine.retune(-1000), PANEL2, TEXT, padx=8, pady=8, font=f_btn).pack(
                side="left", padx=(8, 0), fill="y"
            )
            btn(self.action_frame, "+1k", lambda: self.engine.retune(1000), PANEL2, TEXT, padx=8, pady=8, font=f_btn).pack(
                side="left", padx=(4, 0), fill="y"
            )
            btn(self.action_frame, "+ Fav", self._save_current_favorite, GREEN_DARK, TEXT, padx=6, pady=8, font=f_btn).pack(
                side="left", padx=(6, 0), fill="y"
            )
            btn(self.action_frame, "Lockout", self._lockout_current, PANEL2, TEXT, padx=6, pady=8, font=f_btn).pack(
                side="left", padx=(4, 0), fill="y"
            )
        elif state == "sdrpp":
            btn(self.action_frame, "Close SDR++ & return", self._on_close_sdrpp, PINK, BG, padx=18).pack(
                side="left", fill="y"
            )
            btn(self.action_frame, "■  STOP", self._on_stop, PANEL3, TEXT, padx=14).pack(side="left", padx=(8, 0), fill="y")

    # ---------------- canvas drawing ----------------

    def _on_spectrum_click(self, event):
        if self.status.get("state") not in ("scanning", "checking"):
            return "break"
        spec = self.status.get("spectrum") or {}
        lo, hi = spec.get("lo"), spec.get("hi")
        width = self.spectrum_canvas.winfo_width()
        pad_left, pad_right = 48, 14
        plot_width = max(1, width - pad_left - pad_right)
        if not lo or not hi or hi <= lo or not pad_left <= event.x <= width - pad_right:
            return "break"
        freq = float(lo) + (event.x - pad_left) / plot_width * (float(hi) - float(lo))
        peaks = spec.get("peaks") or []
        if peaks:
            nearest = min(peaks, key=lambda peak: abs(float(peak[0]) - freq))
            pixels = abs(float(nearest[0]) - freq) / (float(hi) - float(lo)) * plot_width
            if pixels <= 24:
                freq = float(nearest[0])
        band = next((b for b in self.visible_bands if b["name"] == self.status.get("band")), None)
        mode = modes_for_freq(band, freq)[0] if band else "fm"
        try:
            self.engine.start_manual(freq, mode)
        except Exception as exc:
            self.engine._log(f"Tap-to-tune failed: {exc}")
        return "break"

    def _draw_spectrum(self):
        c = self.spectrum_canvas
        try:
            w = c.winfo_width()
            h = c.winfo_height()
        except Exception:
            return
        if w < 20 or h < 20:
            return
        c.delete("all")
        st = self.status
        state = st.get("state", "idle")
        pad_l, pad_r, pad_t, pad_b = 48, 14, 26, 26

        if state == "listening":
            self._draw_audio_monitor(c, w, h, st)
            return

        # background grid
        for db in (0, 10, 20, 30, 40):
            y = h - pad_b - (db / 45.0) * (h - pad_t - pad_b)
            c.create_line(pad_l, y, w - pad_r, y, fill="#16212d")
            c.create_text(pad_l - 6, y, text=f"{db}", anchor="e", fill=DIM, font=("DejaVu Sans Mono", 8))

        spec = st.get("spectrum")
        if not spec or not spec.get("vals"):
            # idle / error placeholder
            title = "RTL-SDR scanner ready" if state in ("idle", "error") else "Waiting for spectrum..."
            c.create_text(w // 2, h // 2 - 10, text=title, fill=MUTED, font=("DejaVu Sans Mono", 14, "bold"))
            c.create_text(
                w // 2,
                h // 2 + 18,
                text="Select one or more ham bands on the left, then press START SCAN.",
                fill=DIM,
                font=("DejaVu Sans Mono", 10),
            )
            return
        vals = spec["vals"]
        n = len(vals)
        lo, hi = spec["lo"], spec["hi"]
        plot_w = w - pad_l - pad_r
        plot_h = h - pad_t - pad_b

        def x_of(freq):
            return pad_l + (freq - lo) / max(1.0, hi - lo) * plot_w

        def y_of(db):
            db = max(-5.0, min(45.0, db))
            return h - pad_b - ((db + 5.0) / 50.0) * plot_h

        # filled area
        pts = []
        for i, v in enumerate(vals):
            f = lo + (hi - lo) * i / max(1, n - 1)
            pts.extend([x_of(f), y_of(v)])
        if len(pts) >= 4:
            base_y = h - pad_b
            poly = [pad_l, base_y] + pts + [w - pad_r, base_y]
            c.create_polygon(poly, fill="#0b2a3d", outline="")
            c.create_line(pts, fill=ACCENT, width=1.5)

        # frequency ticks
        for k in range(5):
            frac = k / 4.0
            f = lo + (hi - lo) * frac
            x = pad_l + plot_w * frac
            anchor = "w" if k == 0 else "e" if k == 4 else "center"
            tx = pad_l if k == 0 else (w - pad_r) if k == 4 else x
            c.create_line(x, h - pad_b, x, h - pad_b + 5, fill=DIM)
            c.create_text(tx, h - 8, text=f"{f/1e6:.3f}", anchor=anchor, fill=MUTED, font=("DejaVu Sans Mono", 8))
        c.create_text(w - pad_r, 10, text="MHz", anchor="e", fill=DIM, font=("DejaVu Sans Mono", 8))

        # peaks (label only if there is room, strongest first)
        labeled_x = []
        for peak in sorted(spec.get("peaks", []), key=lambda p: -p[1]):
            pf, psnr = peak
            if not (lo <= pf <= hi):
                continue
            x = x_of(pf)
            c.create_line(x, pad_t, x, h - pad_b, fill=AMBER, dash=(2, 3))
            if all(abs(x - lx) > 125 for lx in labeled_x):
                labeled_x.append(x)
                c.create_text(
                    min(x + 3, w - pad_r - 110),
                    pad_t + 4,
                    text=f"{pf/1e6:.4f} {psnr:.0f}dB",
                    anchor="nw",
                    fill=AMBER,
                    font=("DejaVu Sans Mono", 8),
                )

        # checking marker
        if state == "checking" and st.get("freq"):
            cf = st["freq"]
            if lo <= cf <= hi:
                x = x_of(cf)
                c.create_line(x, pad_t, x, h - pad_b, fill=AMBER, width=2)
        band = st.get("band")
        title = f"SPECTRUM  ·  {band} band" if band else "SPECTRUM"
        center = spec.get("center") or st.get("freq")
        if center:
            title += f"  ·  chunk center {fmt_freq(center)} MHz"
        if state == "checking" and st.get("freq"):
            title += f"  ·  checking {fmt_freq(st['freq'])}"
        c.create_text(pad_l + 4, 10, text=title, anchor="w", fill=MUTED, font=("DejaVu Sans Mono", 9, "bold"))

    def _draw_audio_monitor(self, c, w, h, st):
        pad_l, pad_r, pad_t, pad_b = 48, 14, 26, 26
        plot_w = w - pad_l - pad_r
        plot_h = h - pad_t - pad_b
        base_y = h - pad_b
        # grid
        for frac in (0.25, 0.5, 0.75, 1.0):
            y = base_y - frac * plot_h
            c.create_line(pad_l, y, w - pad_r, y, fill="#16212d")
        c.create_text(pad_l, 10, text="AUDIO MONITOR", anchor="w", fill=MUTED, font=("DejaVu Sans Mono", 9, "bold"))
        data = list(self.level_history)
        if not data:
            return
        # use roughly 2/3 of width for recent history
        bar_slot = 6
        count = max(1, int(plot_w / bar_slot))
        data = data[-count:]
        lab = (st.get("label") or "").lower()
        color = GREEN if lab == "voice" else AMBER if lab == "digital" else ACCENT
        x0 = pad_l + max(0, plot_w - len(data) * bar_slot)
        for i, lvl in enumerate(data):
            lvl = max(0.0, min(1.0, float(lvl)))
            bh = max(2, int((lvl ** 0.7) * plot_h))
            x = x0 + i * bar_slot
            c.create_rectangle(x, base_y - bh, x + bar_slot - 2, base_y, fill=color, width=0)
        # centre text
        lab_txt = (st.get("label") or "audio").upper()
        c.create_text(
            w - pad_r - 4,
            pad_t + 8,
            text=f"{fmt_freq(st.get('freq'))} MHz  ·  {(st.get('mode') or '').upper()}  ·  {lab_txt}",
            anchor="ne",
            fill=color if lab == "voice" else AMBER if lab == "digital" else MUTED,
            font=("DejaVu Sans Mono", 11, "bold"),
        )
        if self.auto_resume_value and not st.get("manual") and st.get("voice_age") is not None:
            left = max(0.0, self.auto_resume_secs - float(st.get("voice_age") or 0.0))
            c.create_text(
                pad_l + 4,
                pad_t + 8,
                text=f"voice age {float(st.get('voice_age')):.1f}s  ·  auto-resume in {left:.1f}s",
                anchor="nw",
                fill=DIM,
                font=("DejaVu Sans Mono", 8),
            )

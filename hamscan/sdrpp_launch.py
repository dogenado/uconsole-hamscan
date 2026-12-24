"""Launch SDR++ Brown pre-tuned to a frequency/mode found by HamScan.

SDR++ Brown has no command line tuning option, so we copy its config
directory, patch config.json / radio_config.json, and start it with
`-r <configdir> --autostart`.
"""

import json
import os
import pwd
import shutil
import subprocess
import time
from pathlib import Path

DEMOD_ID = {"fm": 0, "wfm": 1, "am": 2, "dsb": 3, "usb": 4, "cw": 5, "lsb": 6, "raw": 7}


def _x_env():
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    if not env.get("DISPLAY"):
        env["DISPLAY"] = ":0"
    if not env.get("XAUTHORITY"):
        try:
            pw = pwd.getpwuid(os.getuid())
            env["XAUTHORITY"] = os.path.join(pw.pw_dir, ".Xauthority")
        except Exception:
            pass
    return env


def stop_existing_sdrpp(log=None):
    try:
        r = subprocess.run(["pgrep", "-x", "sdrpp"], capture_output=True, text=True, timeout=2)
        pids = [int(x) for x in r.stdout.split() if x.strip()]
    except Exception:
        pids = []
    for sig in ("TERM", "KILL"):
        if not pids:
            break
        for pid in pids:
            try:
                os.kill(pid, getattr(__import__("signal"), "SIG" + sig))
            except ProcessLookupError:
                pass
            except Exception:
                pass
        time.sleep(0.8)
        try:
            r = subprocess.run(["pgrep", "-x", "sdrpp"], capture_output=True, text=True, timeout=1)
            alive = set(int(x) for x in r.stdout.split() if x.strip())
            pids = [p for p in pids if p in alive]
        except Exception:
            pids = []
    if log and pids:
        log("Could not close existing SDR++ Brown process")


def _fullscreen_window(pid, log=None):
    env = _x_env()
    if not shutil.which("xdotool"):
        return False
    win = None
    for _ in range(14):
        try:
            r = subprocess.run(
                ["xdotool", "search", "--pid", str(pid)],
                env=env,
                capture_output=True,
                text=True,
                timeout=2,
            )
            wins = [w.strip() for w in r.stdout.splitlines() if w.strip()]
            if wins:
                win = wins[-1]
                break
        except Exception:
            pass
        time.sleep(0.25)
    if not win:
        return False
    if shutil.which("i3-msg"):
        try:
            subprocess.run(
                ["i3-msg", f"[id={win}] fullscreen enable"],
                env=env,
                capture_output=True,
                text=True,
                timeout=2,
            )
            subprocess.run(["xdotool", "windowactivate", win], env=env, capture_output=True, timeout=2)
            return True
        except Exception:
            pass
    try:
        subprocess.run(["xdotool", "windowsize", win, "1280", "720"], env=env, capture_output=True, timeout=2)
        subprocess.run(["xdotool", "windowmove", win, "0", "0"], env=env, capture_output=True, timeout=2)
        return True
    except Exception:
        return False


def launch_sdrpp(freq_hz, mode="fm", ppm=0, log=None):
    home = Path.home()
    src = home / ".config" / "sdrpp-brown"
    dst = home / ".config" / "hamscan" / "sdrpp-config"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        shutil.rmtree(dst)
    if src.is_dir():
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns("recordings", "*.log"))
    else:
        dst.mkdir(parents=True)
    (dst / "recordings").mkdir(exist_ok=True)

    # --- main config ---
    cfg_path = dst / "config.json"
    cfg = {}
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text())
        except Exception:
            cfg = {}
    cfg["frequency"] = float(freq_hz)
    cfg["source"] = "RTL-SDR"
    cfg["selectedOffset"] = "None"
    cfg["offsetMode"] = 0
    cfg["offset"] = 0.0
    cfg["manualOffset"] = 0.0
    cfg.setdefault("vfoOffsets", {})["Radio"] = 0.0
    cfg.setdefault("streams", {}).setdefault("Radio", {})
    cfg["streams"]["Radio"]["muted"] = False
    cfg["streams"]["Radio"]["sink"] = cfg["streams"]["Radio"].get("sink") or "Audio"
    cfg["streams"]["Radio"]["volume"] = max(float(cfg["streams"]["Radio"].get("volume", 0.8)), 0.7)
    cfg.setdefault("windowSize", {"w": 1280, "h": 720})
    cfg["windowSize"]["w"] = 1280
    cfg["windowSize"]["h"] = 720
    # make sure modules needed for audio + radio are enabled
    mi = cfg.setdefault("moduleInstances", {})
    for name, mod in (("RTL-SDR Source", "rtl_sdr_source"), ("Radio", "radio")):
        mi.setdefault(name, {"module": mod, "enabled": True})
        if isinstance(mi[name], dict):
            mi[name]["enabled"] = True
    for name in ("Audio Sink", "Brown Audio Sink"):
        if name in mi and isinstance(mi[name], dict):
            mi[name]["enabled"] = True
    cfg_path.write_text(json.dumps(cfg, indent=4))

    # --- radio/demod config ---
    rc_path = dst / "radio_config.json"
    rc = {}
    if rc_path.exists():
        try:
            rc = json.loads(rc_path.read_text())
        except Exception:
            rc = {}
    radio = rc.setdefault("Radio", {})
    for k in ("FM", "WFM", "AM", "DSB", "USB", "CW", "LSB", "RAW"):
        radio.setdefault(k, {})
    radio["selectedDemodId"] = DEMOD_ID.get(mode, 0)
    rc_path.write_text(json.dumps(rc, indent=4))

    # --- RTL-SDR device config ---
    rt_path = dst / "rtl_sdr_config.json"
    rt = {}
    if rt_path.exists():
        try:
            rt = json.loads(rt_path.read_text())
        except Exception:
            rt = {}
    rt["device"] = rt.get("device", "")
    devs = rt.setdefault("devices", {})
    if not devs:
        devs["[25062501] Generic RTL2832U OEM##0"] = {}
    for name, d in devs.items():
        if not isinstance(d, dict):
            continue
        d.setdefault("biasT", False)
        d["directSampling"] = 0
        d.setdefault("gain", 16)
        d["offsetTuning"] = False
        d["ppm"] = int(ppm)
        d["rtlAgc"] = True
        d["sampleRate"] = 2400000.0
        d["tunerAgc"] = True
    rt_path.write_text(json.dumps(rt, indent=4))

    stop_existing_sdrpp(log)
    env = _x_env()
    log_path = home / ".config" / "hamscan" / "sdrpp.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logf = open(log_path, "w")
    try:
        proc = subprocess.Popen(
            ["sdrpp", "-r", str(dst), "--autostart"],
            env=env,
            stdout=logf,
            stderr=subprocess.STDOUT,
            cwd=str(home),
        )
    finally:
        logf.close()
    # wait briefly for the window to appear, then make it fill the uConsole screen
    deadline = time.time() + 4.0
    while time.time() < deadline and proc.poll() is None:
        if _fullscreen_window(proc.pid, log):
            break
        time.sleep(0.25)
    time.sleep(1.2)
    if proc.poll() is not None:
        tail = ""
        try:
            tail = "\n".join(log_path.read_text(errors="ignore").splitlines()[-8:])
        except Exception:
            pass
        if log:
            log(f"SDR++ Brown exited immediately (code {proc.returncode}). {tail}")
        return None
    if log:
        log(f"Opened SDR++ Brown at {freq_hz/1e6:.4f} MHz ({mode.upper()})")
    return proc


def sdrpp_running():
    try:
        r = subprocess.run(["pgrep", "-x", "sdrpp"], capture_output=True, text=True, timeout=1)
        return bool(r.stdout.strip())
    except Exception:
        return False

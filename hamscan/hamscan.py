#!/usr/bin/env python3
"""HamScan - ham band scanner for the uConsole RTL-SDR board."""

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def main():
    os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        import tkinter as tk
        from gui import HamScanGUI
    except Exception as exc:
        print(f"HamScan: failed to import GUI: {exc}", file=sys.stderr)
        return 1
    try:
        root = tk.Tk()
    except Exception as exc:
        print(f"HamScan: cannot open display: {exc}", file=sys.stderr)
        return 1
    app = HamScanGUI(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

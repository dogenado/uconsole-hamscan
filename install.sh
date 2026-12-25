#!/bin/bash
# Install HamScan system-wide for the current desktop user.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="/opt/hamscan"

sudo mkdir -p "$APP_DIR"
sudo rm -rf "$APP_DIR/hamscan"
sudo cp -a "$SRC/hamscan" "$APP_DIR/hamscan"
if [ -d "$SRC/licenses" ]; then
    sudo cp -a "$SRC/licenses" "$APP_DIR/licenses"
fi
sudo find "$APP_DIR/hamscan" -name "__pycache__" -type d -prune -exec rm -rf {} +
sudo find "$APP_DIR/hamscan" -name "*.pyc" -delete
sudo chown -R root:root "$APP_DIR"
sudo chmod -R a+rX "$APP_DIR"

sudo install -m 0755 "$SRC/launcher.sh" /usr/local/bin/hamscan
sudo install -m 0755 "$SRC/uconsole-audio-fix.sh" /usr/local/bin/uconsole-audio-fix
sudo mkdir -p /usr/share/icons/hicolor/128x128/apps
sudo install -m 0644 "$SRC/hamscan/icon.png" /usr/share/icons/hicolor/128x128/apps/hamscan.png
sudo install -m 0644 "$SRC/hamscan.desktop" /usr/share/applications/hamscan.desktop

mkdir -p "$HOME/.config/autostart"
cat > "$HOME/.config/autostart/uconsole-audio-fix.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=uConsole audio sink fix
Exec=/usr/local/bin/uconsole-audio-fix
Terminal=false
NoDisplay=true
X-GNOME-Autostart-enabled=true
EOF

# desktop database / icon cache are optional
if command -v update-desktop-database >/dev/null 2>&1; then
    sudo update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    sudo gtk-update-icon-cache -q /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi

echo "HamScan installed."
if /usr/bin/python3 -c 'import onnxruntime' >/dev/null 2>&1; then
    echo "Voice detection: Silero VAD + ONNX Runtime is ready."
else
    echo "Voice detection: heuristic fallback."
    echo "Enable neural VAD: python3 -m pip install --user --break-system-packages 'onnxruntime>=1.16.1,<2'"
fi
if command -v dsd-fme >/dev/null 2>&1; then
    echo "Digital detection: DSD-FME sync and decoded voice are ready (enable Stop on digital)."
else
    echo "Digital detection: optional DSD-FME not found; analog scanning is unaffected."
fi
echo "Run it from the desktop/rofi as 'hamscan' or type: hamscan"

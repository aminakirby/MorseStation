#!/usr/bin/env bash
# ------------------------------------------------------------------
#  Builds Morse Station for Linux (tested target: Raspberry Pi 4/5,
#  64-bit Raspberry Pi OS) into a single program: dist/MorseStation
#    1. Checks the system packages it needs
#    2. Creates a clean Python environment in build-env-linux/
#    3. Bundles morse_station.py and the morsestation folder with PyInstaller
#  Run it with:  bash build.sh
# ------------------------------------------------------------------
set -euo pipefail
cd "$(dirname "$0")"

missing=()
command -v python3 >/dev/null 2>&1 || missing+=(python3)
python3 -c 'import tkinter' >/dev/null 2>&1 || missing+=(python3-tk)
python3 -c 'import ensurepip' >/dev/null 2>&1 || missing+=(python3-venv)
ldconfig -p 2>/dev/null | grep -q 'libportaudio.so.2' || missing+=(libportaudio2)
command -v objdump >/dev/null 2>&1 || missing+=(binutils)   # PyInstaller needs it
if [ ${#missing[@]} -gt 0 ]; then
    echo "Some system packages are missing. Install them with:"
    echo
    echo "    sudo apt install ${missing[*]}"
    echo
    echo "then run this script again."
    exit 1
fi

echo
echo "=== [1/2] Setting up build environment (build-env-linux/) ==="
if [ ! -x build-env-linux/bin/python ]; then
    python3 -m venv build-env-linux
fi
build-env-linux/bin/python -m pip install --upgrade pip --quiet
build-env-linux/bin/python -m pip install --quiet -r requirements.txt pyinstaller

echo
echo "=== [2/2] Bundling with PyInstaller ==="
build-env-linux/bin/python -m PyInstaller --noconfirm --clean --onefile --windowed \
    --name MorseStation --workpath build-linux --specpath build-linux \
    --add-data "$PWD/morsestation/web/page:morsestation/web/page" morse_station.py

app="$PWD/dist/MorseStation"
echo
echo "=== Done ==="
echo "Program: $app"
echo "Run it:  $app"

# Keying a radio needs access to serial ports
if ! id -nG | grep -qw dialout; then
    echo
    echo "Note: to key a radio, add yourself to the 'dialout' group, then log out and back in:"
    echo "    sudo usermod -aG dialout \$USER"
fi

# Offer a desktop menu entry (only when run from a terminal)
if [ -t 0 ]; then
    echo
    read -r -p "Add Morse Station to the desktop menu? [y/N] " answer
    if [[ "$answer" =~ ^[Yy] ]]; then
        dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
        mkdir -p "$dir"
        cat > "$dir/morsestation.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Morse Station
Comment=Decode and send Morse code
Exec="$app"
Icon=audio-input-microphone
Terminal=false
Categories=HamRadio;AudioVideo;Utility;
EOF
        echo "Added. Look for Morse Station in the menu (under Other or Sound & Video)."
    fi
fi

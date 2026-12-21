#!/usr/bin/env python3
"""
Morse Station - decode Morse code from an audio input and send typed text
as Morse, either as an audio tone or by keying a radio in CW mode through
the DTR or RTS line of a serial port (e.g. the FT-991A "Standard COM Port").

Runs on Windows and Linux (including Raspberry Pi 4/5).

Requirements:  pip install numpy sounddevice pyserial cryptography
               (Linux also needs: sudo apt install python3-tk libportaudio2)
Run:           python morse_station.py

The code lives in the morsestation folder:
    morse.py        Morse table, text to key timing, tone generation
    decoder.py      receive: decoding Morse from an audio input
    transmit.py     transmit: audio tone player and serial radio keyer
    phrases.py      common phrases, fill-in fields, phrase editor
    settings.py     where settings are saved
    theme.py        light / dark theme detection
    common.py       shared platform details
    web/server.py   web access: HTTPS server, login, phone API
    web/dialog.py   the "Web access..." window
    web/page/       the phone page (index.html, app.css, app.js)
    app.py          the main window
"""

import sys

try:
    import numpy  # noqa: F401
    import sounddevice  # noqa: F401
except ImportError:
    print("Missing dependencies. Install them with:\n    pip install numpy sounddevice pyserial")
    sys.exit(1)

from morsestation.app import main

if __name__ == '__main__':
    main()

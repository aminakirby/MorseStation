"""Where settings are saved."""

import os
import sys

from .common import IS_WINDOWS


def settings_path():
    """Windows: %APPDATA%\\MorseStation\\settings.json
    Linux:   ~/.config/MorseStation/settings.json"""
    if IS_WINDOWS:
        base = os.environ.get('APPDATA') or os.path.expanduser('~')
    else:
        base = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    return os.path.join(base, 'MorseStation', 'settings.json')


def legacy_settings_path():
    """Where an earlier version saved phrases: next to MorseStation.exe or this script."""
    if getattr(sys, 'frozen', False):
        base = os.path.dirname(sys.executable)
    else:
        # next to morse_station.py, one folder above this package
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, 'MorseStation_phrases.json')

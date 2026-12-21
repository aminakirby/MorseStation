"""Shared platform details and audio helpers."""

import sys


IS_WINDOWS = sys.platform == 'win32'
MONO_FONT = 'Consolas' if IS_WINDOWS else 'DejaVu Sans Mono'
SAMPLE_RATES = (48000, 44100)  # tried if a device refuses its default rate


def _rates(info):
    """Sample rates to try for a device: its default first, then common ones."""
    rates = [int(info['default_samplerate'])]
    return rates + [r for r in SAMPLE_RATES if r not in rates]

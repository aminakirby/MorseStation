"""Morse code tables, text to key timing, and tone generation."""


import numpy as np


# --------------------------------------------------------------------------
# Morse tables
# --------------------------------------------------------------------------

MORSE = {
    'A': '.-', 'B': '-...', 'C': '-.-.', 'D': '-..', 'E': '.', 'F': '..-.',
    'G': '--.', 'H': '....', 'I': '..', 'J': '.---', 'K': '-.-', 'L': '.-..',
    'M': '--', 'N': '-.', 'O': '---', 'P': '.--.', 'Q': '--.-', 'R': '.-.',
    'S': '...', 'T': '-', 'U': '..-', 'V': '...-', 'W': '.--', 'X': '-..-',
    'Y': '-.--', 'Z': '--..',
    '0': '-----', '1': '.----', '2': '..---', '3': '...--', '4': '....-',
    '5': '.....', '6': '-....', '7': '--...', '8': '---..', '9': '----.',
    '.': '.-.-.-', ',': '--..--', '?': '..--..', "'": '.----.', '!': '-.-.--',
    '/': '-..-.', '(': '-.--.', ')': '-.--.-', '&': '.-...', ':': '---...',
    ';': '-.-.-.', '=': '-...-', '+': '.-.-.', '-': '-....-', '_': '..--.-',
    '"': '.-..-.', '$': '...-..-', '@': '.--.-.',
}
REVERSE = {v: k for k, v in MORSE.items()}
REVERSE.update({
    '...-.-': '<SK>', '-.-.-': '<KA>', '........': '<HH>', '...-.': '<SN>',
    '.-.-': '<AA>', '-.--.': '(',
})


def tokenize(text):
    """Split text into (morse_code | None-for-word-space, start_idx, end_idx).
    Prosigns can be written as <AR>, <SK>, etc. (letters sent with no gap)."""
    tokens = []
    up = text.upper()
    i = 0
    while i < len(up):
        ch = up[i]
        if ch.isspace():
            j = i
            while j < len(up) and up[j].isspace():
                j += 1
            tokens.append((None, i, j))
            i = j
            continue
        if ch == '<':
            j = up.find('>', i)
            if j > i + 1:
                code = ''.join(MORSE.get(c, '') for c in up[i + 1:j])
                if code:
                    tokens.append((code, i, j + 1))
                i = j + 1
                continue
        code = MORSE.get(ch)
        if code:
            tokens.append((code, i, i + 1))
        i += 1
    return tokens


def key_segments(text, wpm, eff_wpm):
    """Turn text into Morse timing: a list of (key_down, seconds, (text_start, text_end) | None).
    The text span is set on the first element of each character."""
    unit = 1.2 / wpm
    if eff_wpm < wpm:
        # ARRL Farnsworth timing: characters at `wpm`, extra spacing to reach `eff_wpm`
        ta = (60.0 * wpm - 37.2 * eff_wpm) / (eff_wpm * wpm)
        char_gap, word_gap = 3.0 * ta / 19.0, 7.0 * ta / 19.0
    else:
        char_gap, word_gap = 3.0 * unit, 7.0 * unit

    segs = []          # (is_tone, seconds, mark_info or None)
    pending_gap = 0.0
    for code, a, b in tokenize(text):
        if code is None:
            if pending_gap:
                pending_gap = word_gap
            continue
        if pending_gap:
            segs.append((False, pending_gap, None))
        for k, el in enumerate(code):
            if k:
                segs.append((False, unit, None))
            segs.append((True, unit if el == '.' else 3 * unit, (a, b) if k == 0 else None))
        pending_gap = char_gap
    segs.append((False, 0.15, None))  # short tail
    return segs


def build_audio(text, fs, wpm, eff_wpm, freq, volume, rise_ms):
    """Render text to a float32 numpy array of Morse audio.
    Returns (audio, marks) where marks = [(sample_start, sample_end, text_start, text_end)]."""
    segs = key_segments(text, wpm, eff_wpm)
    rise = max(1, int(rise_ms / 1000.0 * fs))
    out, marks = [], []
    n0 = 0
    cur = None
    for tone, sec, mark in segs:
        n = int(round(sec * fs))
        if mark is not None:
            if cur:
                marks.append((cur[0], n0, cur[1], cur[2]))
            cur = (n0, mark[0], mark[1])
        if tone:
            idx = np.arange(n0, n0 + n)
            s = np.sin(2 * np.pi * freq * idx / fs)
            r = min(rise, n // 2)
            if r > 0:
                ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(r) / r)
                s[:r] *= ramp
                s[n - r:] *= ramp[::-1]
            out.append((s * volume).astype(np.float32))
        else:
            out.append(np.zeros(n, np.float32))
        n0 += n
    if cur:
        marks.append((cur[0], n0, cur[1], cur[2]))
    audio = np.concatenate(out) if out else np.zeros(0, np.float32)
    return audio, marks

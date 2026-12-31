"""Shared, dependency-free speech checks. Keep the gateway patch in sync."""

import array
import re
import sys


def spoken_words(text):
    """Validate single-level cues and remove them without merging adjacent words."""
    cue = r"\[[^\[\]]+\]"
    plain = re.sub(cue, "", text)
    if "[" in plain or "]" in plain or re.search(r"\[\s*\]", text):
        raise ValueError("Use complete, non-empty [acting cues] without nested brackets.")
    if not any(char.isalnum() for char in plain):
        raise ValueError("Include spoken words outside [acting cues].")

    def boundary(match):
        before = text[:match.start()]
        after = text[match.end():]
        if not before or not after or after[0] in ".,!?;:…。，！？":
            return ""
        if before[-1].isalnum() and after[0].isalnum():
            return " "
        return " " if match[0].strip() != match[0] else ""

    return re.sub(r"\s*(?:" + cue + r"\s*)+", boundary, text).strip()


def _samples(pcm, width):
    if width == 3:
        return [int.from_bytes(pcm[i:i+3], "little", signed=True) for i in range(0, len(pcm), 3)]
    values = array.array("h" if width == 2 else "i")
    values.frombytes(pcm)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _varies(block, threshold):
    # Exclude isolated peaks and DC. A quiet whisper can still vary over many samples.
    ordered = sorted(block)
    trim = len(ordered) // 100
    return ordered[-1-trim] - ordered[trim] >= threshold


def has_signal(pcm, channels, bits, rate):
    """Require two non-flat 20 ms blocks after the model's mono downmix."""
    width = bits // 8
    size = (rate // 50) * channels * width
    threshold = (16 << (bits - 16)) * channels
    active = 0
    for offset in range(0, len(pcm) - size + 1, size):
        block = _samples(pcm[offset:offset+size], width)
        if channels == 2:
            block = [left + right for left, right in zip(block[::2], block[1::2])]
        if _varies(block, threshold):
            active += 1
            if active == 2:
                return True
    return False


def take_quality(pcm, rate, text):
    """Estimate audible edges of generated mono PCM16. Preserve internal pauses."""
    samples = _samples(pcm, 2)
    peak = max(-min(samples), max(samples))
    block = rate // 50
    # Keep the original peak-based edge timings for comparison across worker versions.
    threshold = max(180, peak * 0.035)
    edges = []
    active = []
    for i in range(0, len(samples), block):
        part = samples[i:i+block]
        if max(max(part), -min(part)) >= threshold:
            edges.append(i)
        if len(part) >= block // 2 and _varies(part, 180):
            active.append(i)
    warnings = []
    if peak >= 32767:
        warnings.append("peak_at_full_scale")
    if peak < 328 or len(active) < 2:
        warnings.append("near_silent")
    elif text:
        span = (min(len(samples), active[-1] + block) - active[0]) / rate
        spoken = spoken_words(text)
        hangul = len(re.findall("[가-힣]", spoken))
        latin = len(re.findall("[A-Za-z]", spoken))
        # Deliberately generous rates. Short exclamations need no minimum duration.
        if (hangul >= 6 and hangul > 20 * span) or (latin >= 18 and latin > 50 * span):
            warnings.append("short_for_text")
    lead = (edges[0] if edges else len(samples)) / rate
    tail = max(0, len(samples) - edges[-1] - block) / rate if edges else 0
    if lead >= 1:
        warnings.append("long_lead_in")
    if tail >= 1:
        warnings.append("long_tail")
    return dict(lead_in_seconds=round(lead, 3), tail_seconds=round(tail, 3),
                peak=round(peak / 32768, 5), warnings=warnings)

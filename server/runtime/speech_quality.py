"""Shared, dependency-free speech checks. Keep the gateway patch in sync."""

import array
import re
import sys


def spoken_words(text, *, reference=False):
    """Validate single-level cues and remove them without merging adjacent words."""
    if reference and ("[" in text or "]" in text):
        raise ValueError("Use only the spoken words for --reference-text. Remove [acting cues].")
    cue = r"\[[^\[\]]+\]"
    plain = re.sub(cue, "", text)
    if "[" in plain or "]" in plain or re.search(r"\[\s*\]", text):
        raise ValueError("Use complete, non-empty [acting cues] without nested brackets.")
    if not any(char.isalnum() for char in plain):
        raise ValueError("Include spoken words outside [acting cues].")

    opening, closing = "([{“‘«‹「『〈《（", ".,!?;:…。，！？)]}”’»›」』〉》）"

    def boundary(match):
        before = text[:match.start()]
        after = text[match.end():]
        if not before or not after or before[-1] in opening:
            return ""
        # A leading apostrophe in ’til or ’90s is part of the next word.
        elision = after.startswith("’") and len(after) > 1 and after[1].isascii() and after[1].isalnum()
        if after[0] in closing and not elision:
            return ""
        # Straight quotes can also close the preceding phrase or open the next.
        if before[-1] in "\"'" and (len(before) == 1 or before[-2].isspace() or before[-2] in opening):
            return ""
        if after[0] in "\"'" and (len(after) == 1 or after[1].isspace() or after[1] in closing):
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
        # Ignore isolated edge bursts (even if a click straddles two blocks).
        # Three active blocks within 100 ms still allow pauses between phrases.
        runs = [(a, b) for a, b in zip(active, active[2:]) if b - a <= 4 * block]
        first, last = (runs[0][0], runs[-1][1]) if runs else (active[0], active[-1])
        span = (min(len(samples), last + block) - first) / rate
        spoken = spoken_words(text)
        hangul = len(re.findall("[가-힣]", spoken))
        latin = len(re.findall("[A-Za-z]", spoken))
        # Combine both scripts, preserving the 6-syllable / 18-letter exemptions
        # and generous rates of 20 syllables or 50 letters per second.
        if 3 * hangul + latin >= 18 and 5 * hangul + 2 * latin > 100 * span:
            warnings.append("short_for_text")
    lead = (edges[0] if edges else len(samples)) / rate
    tail = max(0, len(samples) - edges[-1] - block) / rate if edges else 0
    if lead >= 1:
        warnings.append("long_lead_in")
    if tail >= 1:
        warnings.append("long_tail")
    return dict(lead_in_seconds=round(lead, 3), tail_seconds=round(tail, 3),
                peak=round(peak / 32768, 5), warnings=warnings)

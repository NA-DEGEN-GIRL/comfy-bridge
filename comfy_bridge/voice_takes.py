"""Offline packing of caller-selected speech takes. Never submit or choose a take."""

import hashlib
import io
import json
import os
import re
import stat
import wave
from pathlib import Path

from . import BridgeError, invalid
from .artifacts import manifest
from .speech_quality import spoken_words, take_quality
from .voices import LANGUAGES, SPEECH_REFERENCE, TRANSCRIPT_LIMIT, _pcm_payload, _plain, check_speech_text

RATE = 44100
GAP = bytes(2 * (RATE // 10))


def _read(path, limit):
    _plain(path, stat.S_ISREG)
    with path.open("rb") as stream:
        blob = stream.read(limit + 1)
    if len(blob) > limit:
        raise ValueError
    return blob


def _take(name, role, anchor, anchor_text):
    path = Path(name)

    def reject(reason):
        invalid(f"Invalid {role} take. {reason}", "from_takes")

    try:
        _plain(path.parent, stat.S_ISDIR)
        receipt = json.loads(_read(path.parent / "receipt.json", 256 * 1024).decode("utf-8"))
        if not isinstance(receipt, dict) or receipt.get("task") != "speech":
            raise ValueError
        files = manifest(receipt)
        info = receipt["info"]
        # Follow the client's path semantics and retain the receipt's canonical spelling.
        basename = os.path.normcase(path.name)
        entry, = [item for item in files if os.path.normcase(item["filename"]) == basename]
        take, = [item for item in info["takes"] if os.path.normcase(item["wav"]) == basename]
        if path.suffix.lower() != ".wav" or info["language"] not in LANGUAGES:
            raise ValueError
        text = info["text"]
        options = info.get("options", {})
        if not isinstance(options, dict) or not isinstance(text, str):
            raise ValueError
        original = options.get("text", text)
        if not isinstance(original, str) or original.strip() != text.strip():
            raise ValueError
        if options.get("language", info["language"]) != info["language"]:
            raise ValueError
        seed = take["seed"]
        if type(seed) is not int or not 0 <= seed < 2**31:
            raise ValueError
        # Older receipts may lack an explicit index. Check it against the
        # worker's canonical take name before storing the job/index pair.
        match = re.fullmatch(r"take-(0[1-9]|10)\.wav", entry["filename"], re.IGNORECASE)
        if not match:
            raise ValueError
        index = take.get("index", int(match[1]))
        if type(index) is not int or index != int(match[1]):
            raise ValueError
        check_speech_text("text", text)
        spoken = spoken_words(text)
        if len(text) > TRANSCRIPT_LIMIT:
            raise ValueError
        check_speech_text("reference_text", spoken)
        used = info["reference_used"]
        source = info.get("reference_sha256")
        warnings, finish = take["warnings"], take["finish_reason"]
        if not isinstance(warnings, list) or not all(isinstance(code, str) for code in warnings):
            raise ValueError
        audio = _read(path, SPEECH_REFERENCE["max_bytes"])
    except (OSError, KeyError, ValueError, TypeError, RecursionError, BridgeError):
        reject("Select a fetched speech WAV beside its complete original receipt.json.")
    digest = hashlib.sha256(audio).hexdigest()
    if len(audio) != entry["bytes"] or digest != entry["sha256"]:
        reject("The WAV no longer matches the receipt. Restore the original file.")
    if finish != "stop" or "generation_limit" in warnings:
        reject("Select a complete take that finished normally.")
    if anchor is None:
        if used is not False or source is not None:
            reject("Start with a new, unreferenced voice. Use supplied recordings directly.")
    elif used is not True or source != anchor["sha256"] or info["language"] != anchor["language"]:
        reject("Generate both expressions directly from the selected neutral WAV in its language.")
    elif "reference_text_sha256" in info and info["reference_text_sha256"] != hashlib.sha256(
            anchor_text.encode("utf-8")).hexdigest():
        reject("The reference transcript does not match the neutral take's spoken words.")
    try:
        channels, bits, rate, pcm = _pcm_payload(audio)
        if (channels, bits, rate) != (1, 16, RATE):
            raise ValueError
    except (BridgeError, ValueError):
        reject("Expected an intact 44.1 kHz mono PCM16 speech output.")
    # A short expression may be under one second. The neutral WAV must stand alone.
    limits = SPEECH_REFERENCE["seconds"]
    frames = len(pcm) // 2
    if anchor is None and not limits["min"] * RATE <= frames <= limits["max"] * RATE:
        reject("Choose a neutral recording lasting 1-15 seconds so it can serve as a reference.")
    if frames > limits["max"] * RATE:
        reject("Choose a shorter expression. The complete profile must fit within 15 seconds.")
    # Older receipts have no duration sanity check. Inspect the verified bytes as well.
    flags = set(warnings).union(take_quality(pcm, rate, spoken)["warnings"])
    if "near_silent" in flags:
        reject("The recording is nearly silent. Choose an audible take.")
    if "short_for_text" in flags:
        reject("The recording is too short for its words. Check for missing speech and choose another take.")
    selected = {
        "role": role, "job": receipt["id"], "index": index, "wav": entry["filename"], "seed": seed,
        "reference_used": used,
        "sha256": digest, "language": info["language"], "warnings": warnings,
    }
    if used:
        selected["reference_sha256"] = source
    return pcm, spoken, selected


def assemble(names):
    parts, lines, selected = [], [], []
    for role, name in zip(("neutral", "strong", "soft"), names, strict=True):
        pcm, text, take = _take(name, role, selected[0] if selected else None, lines[0] if lines else None)
        if any(t["job"] == take["job"] or t["sha256"] == take["sha256"] for t in selected):
            invalid("Select three distinct recordings from separate speech jobs.", "from_takes")
        parts.append(pcm)
        lines.append(text)
        selected.append(take)
    transcript = " ".join(lines)
    if len(transcript) > TRANSCRIPT_LIMIT:
        invalid("Choose shorter takes. The combined transcript including spaces must fit "
                f"{TRANSCRIPT_LIMIT} characters.", "from_takes")
    frames = sum(len(part) // 2 for part in parts) + 2 * (len(GAP) // 2)
    limits = SPEECH_REFERENCE["seconds"]
    if not limits["min"] * RATE <= frames <= limits["max"] * RATE:
        invalid("The combined recording including both gaps must be 1-15 seconds. "
                "Choose different takes or shorter lines. No audio was cut.", "from_takes")
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setparams((1, 2, RATE, 0, "NONE", ""))
        stream.writeframes(GAP.join(parts))
    return selected[0]["language"], transcript, output.getvalue(), {
        "sources": selected, "seconds": round(frames / RATE, 4),
        "warnings": [] if 8 * RATE <= frames <= 13 * RATE else ["outside_target_duration"],
    }

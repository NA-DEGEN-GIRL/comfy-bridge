"""Local voice profiles. Only the validated WAV and speech inputs go to the gateway."""

import hashlib
import json
import re
import stat
import struct
from contextlib import suppress
from pathlib import Path

from . import BridgeError, invalid
from .speech_quality import has_signal, spoken_words

LANGUAGES = ["ko", "en"]
TRANSCRIPT_LIMIT = 300
SPEECH_REFERENCE = {
    "encoding": "integer PCM WAV",
    "channels": [1, 2],
    "bits_per_sample": [16, 24, 32],
    "sample_rate_hz": {"min": 16000, "max": 48000},
    "seconds": {"min": 1, "max": 15},
    "max_bytes": 8 * 1024**2,
}


def check_speech_text(key, value, *, legacy_profile=False):
    if not isinstance(value, str) or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]", value):
        invalid(f"{key} must be text without control characters.", key)
    if re.search(r"\[\s*(?:speaker|backchannel)(?=\b|[_\d])|<\|", value, re.IGNORECASE):
        invalid("Omit speaker, backchannel and <|...|> control tokens.", key)
    if key != "direction":
        try:
            spoken_words(value, reference=key == "reference_text" and not legacy_profile)
        except ValueError as exc:
            invalid(str(exc), key)
    if key == "reference_text" and len(value) > TRANSCRIPT_LIMIT:
        invalid(f"Supply at most {TRANSCRIPT_LIMIT} characters for --reference-text.", key)


def check_reference(path):
    with path.open("rb") as stream:
        data = stream.read(SPEECH_REFERENCE["max_bytes"] + 1)
    channels, bits, rate, pcm = _pcm_payload(data)
    seconds = SPEECH_REFERENCE["seconds"]
    frames = len(pcm) // (channels * (bits // 8))
    if not seconds["min"] * rate <= frames <= seconds["max"] * rate:
        invalid("Choose a reference WAV lasting 1-15 seconds.", "reference")
    if not has_signal(pcm, channels, bits, rate):
        invalid("Reference has no sustained signal in mono. Check silence and stereo polarity.", "reference")
    return data


def _pcm_payload(data):
    """Check RIFF lengths and integer PCM, including extensible WAV on Python 3.11."""
    limits = SPEECH_REFERENCE

    def bad_wav():
        invalid(
            "Use a complete PCM WAV, mono or stereo, 16/24/32-bit integer, "
            "16000-48000 Hz and at most 8 MiB.",
            "reference",
        )

    if not 12 <= len(data) <= limits["max_bytes"]:
        bad_wav()
    riff, size, wave = struct.unpack_from("<4sI4s", data)
    if riff != b"RIFF" or wave != b"WAVE" or size + 8 != len(data):
        bad_wav()

    offset = 12
    fmt = payload = None
    while offset < len(data):
        if offset + 8 > len(data):
            bad_wav()
        chunk, length = struct.unpack_from("<4sI", data, offset)
        offset += 8
        end = offset + length
        if end > len(data):
            bad_wav()
        if chunk == b"fmt ":
            if fmt is not None or length < 16:
                bad_wav()
            fmt = memoryview(data)[offset:end]
        elif chunk == b"data":
            if fmt is None or payload is not None:
                bad_wav()
            payload = memoryview(data)[offset:end]
        # RIFF pads odd-length chunks to the next word boundary.
        offset = end + (length & 1)
    if payload is None:
        bad_wav()
    encoding, channels, rate, byte_rate, align, bits = struct.unpack_from("<HHIIHH", fmt)
    if encoding == 0xFFFE:  # WAVE_FORMAT_EXTENSIBLE with KSDATAFORMAT_SUBTYPE_PCM
        pcm = bytes.fromhex("01000000 0000 1000 8000 00aa00389b71")
        if len(fmt) < 40 or fmt[24:40] != pcm:
            bad_wav()
        extra, valid_bits = struct.unpack_from("<HH", fmt, 16)
        if not 22 <= extra <= len(fmt) - 18 or valid_bits not in (0, bits):
            bad_wav()
    elif encoding != 1:
        bad_wav()
    hz = limits["sample_rate_hz"]
    if (
        channels not in limits["channels"]
        or bits not in limits["bits_per_sample"]
        or not hz["min"] <= rate <= hz["max"]
        or align != channels * (bits // 8)
        or byte_rate != rate * align
        or not payload or len(payload) % align
    ):
        bad_wav()
    return channels, bits, rate, payload


def _manifest(language, transcript, audio, *, legacy_profile=False):
    check_speech_text("reference_text", transcript, legacy_profile=legacy_profile)
    if language not in LANGUAGES:
        invalid("Use a profile with language ko or en.", "profile")
    fields = {
        "schema_version": 1,
        "language": language,
        "reference_text": transcript,
        "reference_sha256": hashlib.sha256(audio).hexdigest(),
    }
    # A second digest also catches a changed transcript or language on disk.
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    return dict(fields, profile_sha256=hashlib.sha256(canonical).hexdigest())


def create_profile(args):
    if args.from_takes is not None:
        if args.reference_text is not None or args.language is not None:
            invalid("Omit --reference-text and --language with --from-takes. Both come from the receipts.",
                    "from_takes")
        from .voice_takes import assemble

        language, text, audio, details = assemble(args.from_takes)
        return {**_save_profile(args.folder, language, text, audio, details["sources"]), **details}
    if args.reference_text is None:
        invalid("Supply the exact transcript with --reference-text.", "reference_text")
    source = Path(args.reference)
    if source.suffix.lower() != ".wav" or not source.is_file():
        invalid("Select an existing .wav file for --reference.", "reference")
    return _save_profile(args.folder, args.language or "ko", args.reference_text, check_reference(source))


def _save_profile(destination, language, transcript, audio, takes=None):
    fields = _manifest(language, transcript, audio)
    # Optional, local-only provenance. Keep the v1 manifest portable and avoid
    # copying arbitrary receipt fields, paths or dialogue into the sidecar.
    provenance = {
        "schema_version": 1, "profile_sha256": fields["profile_sha256"],
        "method": "import", "origin": "unknown",
        "sources": [{"role": "reference", "sha256": fields["reference_sha256"]}],
    }
    if takes is not None:
        keys = ("role", "job", "index", "sha256", "reference_used", "reference_sha256")
        provenance.update(method="from_takes", origin="speech_receipts",
                          sources=[{k: take[k] for k in keys if k in take} for take in takes])
    folder = Path(destination)
    try:
        folder.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        invalid("Choose a new profile folder. Existing files and folders are never replaced.", "folder")

    created = []
    try:
        for name, data in (
            ("reference.wav", audio),
            ("sources.json", (json.dumps(provenance, indent=2) + "\n").encode()),
            ("voice.json", (json.dumps(fields, ensure_ascii=False, indent=2) + "\n").encode()),
        ):
            path = folder / name
            with path.open("xb") as stream:
                created.append(path)
                stream.write(data)
    except (OSError, KeyboardInterrupt):
        for path in created:
            with suppress(OSError):
                path.unlink()
        with suppress(OSError):
            folder.rmdir()
        raise
    return {
        "folder": str(folder.absolute()),
        "language": language,
        "reference_sha256": fields["reference_sha256"],
        "profile_sha256": fields["profile_sha256"],
    }


def _plain(path, kind):
    info = path.lstat()
    # Windows directory junctions are reparse points, even on Python 3.11.
    junction = hasattr(info, "st_reparse_tag") and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    if not kind(info.st_mode) or junction:
        invalid("Use a regular profile folder and files without links or junctions.", "profile")


def load_profile(name):
    folder = Path(name)
    manifest = folder / "voice.json"
    clip = folder / "reference.wav"
    try:
        if not name:
            raise ValueError
        _plain(folder, stat.S_ISDIR)
        _plain(manifest, stat.S_ISREG)
        _plain(clip, stat.S_ISREG)
        with manifest.open("rb") as stream:
            raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError
        fields = json.loads(raw.decode("utf-8"))
        if not isinstance(fields, dict) or type(fields.get("schema_version")) is not int:
            raise ValueError
        audio = check_reference(clip)
        expected = _manifest(fields["language"], fields["reference_text"], audio, legacy_profile=True)
        if fields != expected:
            invalid("Profile changed or unsupported. Restore both original files or create a new profile.", "profile")
        # Verify the unmodified transcript first. Legacy profiles can contain
        # acting cues, but only the spoken words belong in a new request.
        transcript = fields["reference_text"]
        if "[" in transcript:
            transcript = spoken_words(transcript)
            check_speech_text("reference_text", transcript)
    except BridgeError as exc:
        invalid(f"Invalid voice profile. {exc}", "profile")
    except (OSError, ValueError, KeyError, RecursionError):
        invalid("Cannot read this profile. Copy the complete folder created by voice create.", "profile")
    # The uploader sends this snapshot even if the file changes while waiting for a GPU.
    return fields["language"], transcript, audio

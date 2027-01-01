"""One local ZONOS3-Small Q4 session per line. Return every take, never rank them."""

import hashlib
import json
import math
import os
import re
import struct
import tempfile
import time
import unicodedata
import wave
from pathlib import Path

from backend import VENDOR, WEIGHTS, input_file, integer, run, sha, write
from gpu import smi
from speech_quality import has_signal, spoken_words, take_quality

RUNTIME = VENDOR / "zonos3-small"
WEIGHT_DIR = WEIGHTS / "zonos3-small"
REFERENCE_LIMIT = 8 * 1024 * 1024
RESIDENT_MIB = 48 * 1024
HYBRID_MIB = 28 * 1024
SAMPLE_RATE = 44100
OPTIONS = {"temperature": "0.75", "top_p": "0.69", "top_k": "80",
           "repetition_penalty": "2.4", "text_normalization": "false"}


def phrase(value, name, limit, spoken=False):
    if not isinstance(value, str) or len(value) > limit or any(
        unicodedata.category(c) == "Cc" and c not in "\r\n\t" for c in value
    ) or re.search(r"\[\s*(?:speaker|backchannel)(?=\b|[_\d])|<\|", value, re.I):
        raise ValueError(f"Invalid {name}. Use a single speaker and up to {limit} characters.")
    if spoken:
        words = spoken_words(value)
        if name == "reference_text" and "[" in value:
            # Older clients sent raw profile cues. Condition and hash only
            # the spoken words, keeping new dialogue and direction intact.
            return phrase(words, name, limit)
    return value.strip()


def prepare(p):
    language = p.get("language", "ko")
    voice = p.get("voice", "any")
    if language not in ("ko", "en") or voice not in ("any", "male", "female"):
        raise ValueError("Use ko or en with any, male or female.")
    text = phrase(p.get("text"), "text", 300, True)
    direction = phrase(p.get("direction", ""), "direction", 500)
    transcript = phrase(p.get("reference_text", ""), "reference_text", 300, bool(p.get("reference")))
    if bool(p.get("reference")) != bool(transcript):
        raise ValueError("Supply a reference WAV and its transcript together.")
    seed = integer(p.get("seed", 42), 0, 2147483647)
    takes = integer(p.get("takes", 5), 1, 10)
    role = {"any": "A single voice", "male": "A male voice", "female": "A female voice"}[voice]
    lang = {"ko": "Korean", "en": "English"}[language]
    instruction = " ".join(filter(None, [
        f"{role} speaking {lang}.", direction,
        "Clean, dry studio dialogue. One voice only, no music or sound effects."
    ]))
    # The codec emits 15 frames/s. Short dialogue uses the tested 12 s budget.
    chars = len(re.sub(r"\[[^\[\]]*\]", "", text))
    budget = min(900, max(180, 45 + chars * (5 if language == "ko" else 2)))
    options = dict(OPTIONS, instruction=instruction, max_tokens=str(budget))
    batch = [
        dict(id=f"take-{i+1:02}", language=language, seed=(seed+i) % (2**31),
             text=text, options=options) for i in range(takes)
    ]
    return batch, transcript


def reference(src, dst):
    """Validate the actual upload and strip all metadata before inference."""
    bad = "Use a complete 1–15 second PCM WAV, 16–48 kHz, mono/stereo, 16/24/32-bit, up to 8 MiB."
    with src.open("rb") as f:
        payload = f.read(REFERENCE_LIMIT + 1)
    if len(payload) > REFERENCE_LIMIT or len(payload) < 12 or struct.unpack_from(
        "<4sI4s", payload
    ) != (b"RIFF", len(payload) - 8, b"WAVE"):
        raise ValueError(bad)
    offset = 12
    fmt = samples = None
    while offset < len(payload):
        if offset + 8 > len(payload):
            raise ValueError(bad)
        chunk, size = struct.unpack_from("<4sI", payload, offset)
        start = offset + 8
        end = start + size
        if end > len(payload):
            raise ValueError(bad)
        if chunk == b"fmt ":
            if fmt is not None or size < 16:
                raise ValueError(bad)
            fmt = payload[start:end]
        if chunk == b"data":
            if fmt is None or samples is not None:
                raise ValueError(bad)
            samples = payload[start:end]
        offset = end + (size & 1)
    if samples is None:
        raise ValueError(bad)
    tag, channels, rate, byte_rate, align, bits = struct.unpack_from("<HHIIHH", fmt)
    if tag == 65534:
        if len(fmt) < 40 or fmt[24:40] != bytes.fromhex("0100000000001000800000aa00389b71"):
            raise ValueError(bad)
        extra, valid = struct.unpack_from("<HH", fmt, 16)
        if not 22 <= extra <= len(fmt)-18 or valid not in (0, bits):
            raise ValueError(bad)
    elif tag != 1:
        raise ValueError(bad)
    if (channels not in (1, 2) or bits not in (16, 24, 32) or not 16000 <= rate <= 48000
            or align != channels * (bits // 8) or byte_rate != rate * align
            or len(samples) % align or not byte_rate <= len(samples) <= 15 * byte_rate):
        raise ValueError(bad)
    if not has_signal(samples, channels, bits, rate):
        raise ValueError("Reference has no sustained signal in mono. Check silence and stereo polarity.")
    with wave.open(str(dst), "wb") as wav:
        wav.setparams((channels, bits // 8, rate, 0, "NONE", ""))
        wav.writeframes(samples)
    return hashlib.sha256(payload).hexdigest()


def mode():
    available = next(int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines()
                     if line.startswith("MemAvailable:"))
    if available < 64 * 1024**2:
        raise RuntimeError("Speech needs at least 64 GiB of available host RAM. Retry when free.")
    free = int(dict(smi("gpu=uuid,memory.free")).get(os.environ["CUDA_VISIBLE_DEVICES"], 0))
    if free < HYBRID_MIB:
        raise RuntimeError("Speech needs at least 28 GiB free on a selected GPU. Check GPU settings.")
    return 0 if free >= RESIDENT_MIB else 20


def stats(log):
    result = {}
    key = None
    for line in log.read_text(errors="replace").splitlines():
        if re.fullmatch(r"request_id=take-\d\d", line):
            key = line.partition("=")[2]
        elif key and line.startswith("custom_schema_output="):
            record = json.loads(line.partition("=")[2])
            if record["schema"] != "zonos3_small_generation_v1" or key in result:
                raise RuntimeError("Unexpected local speech metrics.")
            result[key] = record["data"]
            key = None
    return result


def analyze(wav, metrics, text=""):
    with wave.open(str(wav), "rb") as f:
        count = f.getnframes()
        if (f.getframerate(), f.getnchannels(), f.getsampwidth()) != (SAMPLE_RATE, 1, 2) or not (
            0 < count <= 65 * SAMPLE_RATE
        ):
            raise RuntimeError("Unexpected voice clip format or duration.")
        pcm = f.readframes(count)
    if len(pcm) != 2 * count:
        raise RuntimeError("Incomplete speech WAV.")
    quality = take_quality(pcm, SAMPLE_RATE, text)
    if metrics["finish_reason"] != "stop":
        quality["warnings"].insert(0, "generation_limit" if metrics["finish_reason"] == "length" else "check_ending")
    generation = float(metrics["wall_ms"]) / 1000
    if not math.isfinite(generation) or generation <= 0:
        raise RuntimeError("Invalid local speech timing.")
    return dict(seconds=round(count / SAMPLE_RATE, 4), generation_seconds=round(generation, 4),
                finish_reason=metrics["finish_reason"], **quality)


def generate(job, p, policy, check):
    batch, transcript = prepare(p)
    cpu_layers = mode()
    threads = min(8, policy["threads"], len(os.sched_getaffinity(0)))
    env = dict(os.environ, OMP_NUM_THREADS=str(threads), OPENBLAS_NUM_THREADS=str(min(threads, 2)),
               LD_LIBRARY_PATH=str(RUNTIME / "lib"))
    info = dict(engine="zonos3_small", model="ZONOS3-Small", quantization="Q4_0",
                runtime_revision=(RUNTIME / "revision.txt").read_text().strip(),
                weights_manifest_sha256=sha(RUNTIME / "weights.sha256"),
                execution="hybrid" if cpu_layers else "cuda", cpu_expert_layers=cpu_layers,
                language=batch[0]["language"], voice=p.get("voice", "any"), text=batch[0]["text"],
                direction=p.get("direction", ""), sampling=batch[0]["options"], reference_used=bool(transcript),
                sample_rate_hz=SAMPLE_RATE, channels=1, takes=[])
    files = []
    # Keep reference latents and any CLI scratch files out of published artifacts.
    with tempfile.TemporaryDirectory(dir=job) as tmp:
        work = Path(tmp)
        if transcript:
            ref = work / "ref.wav"
            info["reference_sha256"] = reference(input_file(p["reference"], {".wav"}), ref)
            info["reference_text_sha256"] = hashlib.sha256(transcript.encode("utf-8")).hexdigest()
            for row in batch:
                row.update(voice_ref=str(ref), reference_text=transcript)
        manifest = write(work / "batch.json", batch)
        cmd = [RUNTIME/"audiocpp_cli", "--task", "tts", "--family", "zonos3_small",
               "--model", WEIGHT_DIR/"backbone-q4_0.gguf",
               "--model-spec-override", RUNTIME/"model_specs/zonos3_small.json",
               "--backend", "cuda", "--threads", threads, "--request-sequence", manifest,
               "--out-dir", work/"render", "--metrics", "--log"]
        if cpu_layers:
            cmd.extend(["--moe-cpu-expert-layers", cpu_layers])
        start = time.monotonic()
        run(cmd, job, check, env=env, limit=1200)
        info["session_seconds"] = round(time.monotonic() - start, 3)
        metrics = stats(job / "worker.log")
        if set(metrics) != {r["id"] for r in batch}:
            raise RuntimeError("The model did not finish all requested takes.")
        encode = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n"]
        for index, row in enumerate(batch, 1):
            check()
            key = row["id"]
            src = work / "render" / (key + ".wav")
            wav, ogg = job / (key + ".wav"), job / (key + ".ogg")
            if src.is_symlink() or not src.is_file():
                raise RuntimeError("Missing generated WAV.")
            take = analyze(src, metrics[key], row["text"])
            src.replace(wav)
            encode.extend(["-i", wav])
            files.extend([wav, ogg])
            info["takes"].append(dict(index=index, seed=row["seed"], wav=wav.name, ogg=ogg.name, **take))
        for i, ogg in enumerate(files[1::2]):
            encode.extend(["-map", f"{i}:a:0", "-map_metadata", "-1", "-c:a", "libvorbis", "-q:a", 6, ogg])
        run(encode, job, check, limit=90)
        for ogg in files[1::2]:
            with ogg.open("rb") as f:
                if f.read(4) != b"OggS":
                    raise RuntimeError("Invalid Ogg output.")
    return files, info

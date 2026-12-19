"""Download verified files into a single job directory without replacing user data."""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from . import BridgeError, check_id
from .transport import NETWORK_ERRORS, unavailable

WINDOWS_DEVICE = re.compile(
    r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)", re.IGNORECASE
)


def reject(message):
    raise BridgeError("UNSAFE_ARTIFACT", message, exit_code=5)


def manifest(result):
    rid = check_id(result.get("id"))
    entries = result.get("files")
    if (
        result.get("status") != "completed"
        or not isinstance(entries, list)
        or not entries
    ):
        reject("No completed artifact list.")
    seen = {"receipt.json"}
    for item in entries:
        if not isinstance(item, dict):
            reject("Bad file descriptor.")
        name, digest, size = item.get("filename"), item.get("sha256"), item.get("bytes")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,140}", name)
            or name.endswith(".")
            or WINDOWS_DEVICE.match(name)
            or name.lower() in seen
            or item.get("subfolder") != "comfy3d/" + rid
            or item.get("type") != "output"
            or not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or type(size) is not int
            or size <= 0
        ):
            reject("The gateway returned an invalid or colliding file descriptor.")
        seen.add(name.lower())
    return entries


def same_file(target, size, digest):
    if target.is_symlink():
        reject("Refusing a symbolic link in the destination.")
    if not target.exists():
        return False
    if target.is_file() and target.stat().st_size == size:
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == digest:
                return True
    raise BridgeError(
        "OUTPUT_CONFLICT",
        f"Local file differs or is unsafe: {target.name}. Choose a new --out.",
        exit_code=5,
    )


def save(target, size, digest, chunks):
    if same_file(target, size, digest):
        return
    temp = None
    try:
        count, hasher = 0, hashlib.sha256()
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temp = Path(stream.name)
            for chunk in chunks:
                count += len(chunk)
                if count > size:
                    break
                stream.write(chunk)
                hasher.update(chunk)
        if count != size or hasher.hexdigest() != digest:
            raise BridgeError(
                "INTEGRITY_MISMATCH",
                "Size or SHA256 mismatch: " + target.name,
                exit_code=5,
                retry=True,
            )
        # Create-if-absent on the same filesystem. A concurrent fetch cannot clobber a file.
        try:
            if os.name == "nt":
                # Windows rename refuses replacement, including on volumes without hard links.
                os.rename(temp, target)
                temp = None
            else:
                os.link(temp, target)
        except FileExistsError:
            if not same_file(target, size, digest):
                raise
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def download(client, item):
    with client.artifact(item) as response:
        try:
            while chunk := response.read(1024**2):
                yield chunk
        except NETWORK_ERRORS:
            raise unavailable() from None


def fetch(client, result, destination):
    entries = manifest(result)
    base = Path(destination).resolve()
    folder = base / result["id"]
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.resolve() != folder:
        reject("Refusing a linked job directory.")
    receipt = (
        json.dumps(
            result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False
        )
        + "\n"
    ).encode()
    receipt_hash = hashlib.sha256(receipt).hexdigest()
    same_file(folder / "receipt.json", len(receipt), receipt_hash)
    for item in entries:
        chunks = download(client, item)
        try:
            save(folder / item["filename"], item["bytes"], item["sha256"], chunks)
        finally:
            chunks.close()
    save(folder / "receipt.json", len(receipt), receipt_hash, [receipt])
    return {
        "id": result["id"],
        "task": result.get("task"),
        "status": "completed",
        "folder": str(folder),
        "files": entries,
        "info": result.get("info", {}),
    }

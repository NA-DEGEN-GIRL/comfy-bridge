"""Settings never depend on the checkout or the caller's working directory."""

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import BridgeError


def user_dir(kind):
    if os.name == "nt":
        key = "APPDATA" if kind == "config" else "LOCALAPPDATA"
        path = os.environ.get(key) or Path.home() / "AppData" / (
            "Roaming" if kind == "config" else "Local"
        )
    else:
        default = ".config" if kind == "config" else ".local/state"
        path = os.environ.get("XDG_" + kind.upper() + "_HOME") or Path.home() / default
    path = Path(path)
    if not path.is_absolute():
        raise BridgeError("INVALID_CONFIG", "User directories must be absolute.")
    return path / "comfy-bridge"


@dataclass(frozen=True)
class Settings:
    transport: str
    port: int
    host: str | None
    sources: dict
    path: Path

    def public(self):
        return dict(
            transport=self.transport,
            port=self.port,
            host_configured=bool(self.host),
            sources=self.sources,
            config_file=str(self.path),
        )


def settings(args, *, inspect=False):
    explicit = getattr(args, "config", None) or os.environ.get("COMFY_BRIDGE_CONFIG")
    path = Path(explicit).expanduser() if explicit else user_dir("config") / "config.toml"
    if not path.is_absolute():
        raise BridgeError("INVALID_CONFIG", "Use an absolute --config path.")
    try:
        with path.open("rb") as stream:
            raw = tomllib.load(stream)
    except FileNotFoundError:
        if explicit:
            raise BridgeError("CONFIG_MISSING", "The specified config file is missing.") from None
        raw = {}
    except (OSError, ValueError):
        raise BridgeError("INVALID_CONFIG", "Cannot read the TOML config.") from None
    section = raw.get("connection", {})
    if (
        set(raw) - {"connection"}
        or not isinstance(section, dict)
        or set(section) - {"transport", "port", "host"}
    ):
        raise BridgeError(
            "INVALID_CONFIG", "Expected only [connection] with transport, port and optional host."
        )
    sources = {}

    def pick(key, default=None):
        for origin, value in (
            ("cli", getattr(args, key, None)),
            ("environment", os.environ.get("COMFY_BRIDGE_" + key.upper())),
            ("config", section.get(key)),
            ("default", default),
        ):
            if value is not None:
                sources[key] = origin
                return value
        sources[key] = "unset"
        return None

    transport, host, port = pick("transport"), pick("host"), pick("port", 8188)
    if transport is None and not inspect:
        raise BridgeError(
            "CONFIG_MISSING",
            "Choose --transport direct or ssh, or create the per-user config.",
            next_command="comfy-bridge config",
        )
    if transport not in (None, "direct", "ssh"):
        raise BridgeError("INVALID_CONFIG", "Transport must be direct or ssh.")
    if isinstance(port, str) and re.fullmatch("[0-9]{1,5}", port):
        port = int(port)
    if type(port) is not int or not 1 <= port <= 65535:
        raise BridgeError("INVALID_CONFIG", "Port must be an integer from 1 to 65535.")
    if host is not None and (
        not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,252}", host)
    ):
        raise BridgeError(
            "INVALID_CONFIG", "Use a plain SSH config alias. Configure identity and user in OpenSSH."
        )
    if transport == "ssh" and not host:
        raise BridgeError("CONFIG_MISSING", "SSH transport needs a host alias.")
    if transport == "direct" and getattr(args, "host", None) is not None:
        raise BridgeError("INVALID_CONFIG", "--host is only meaningful with SSH.")
    return Settings(transport, port, host, sources, path)

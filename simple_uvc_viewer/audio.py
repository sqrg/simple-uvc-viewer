"""Audio passthrough via a PulseAudio/PipeWire loopback module.

A module-loopback with 5 ms latency is loaded into the sound server, so the
audio never passes through this process: it can't add latency or
stutter if the UI is busy. Volume is applied to the loopback's playback
stream.

Works anywhere `pactl` talks to PipeWire or PulseAudio. On macOS/Windows this
module would be replaced by a GStreamer audio pipeline.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass

from gi.repository import Gio

TAG = "SimpleUvcViewerLoopback"
LATENCY_MSEC = 5


class AudioError(Exception):
    pass


@dataclass(frozen=True)
class AudioSource:
    name: str
    description: str


def _pactl(*args: str, timeout: float = 3) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["pactl", *args], capture_output=True, text=True, timeout=timeout, check=False
    )


def available() -> bool:
    return shutil.which("pactl") is not None


def list_sources() -> list[AudioSource]:
    if not available():
        return []
    try:
        data = json.loads(_pactl("-f", "json", "list", "sources").stdout or "[]")
    except (json.JSONDecodeError, subprocess.SubprocessError, OSError):
        return []
    sources = []
    for s in data:
        name = s.get("name", "")
        props = s.get("properties", {})
        if name.endswith(".monitor") or props.get("device.class") == "monitor":
            continue
        sources.append(AudioSource(name, s.get("description") or name))
    return sources


def cleanup_stale() -> None:
    """Unload loopbacks left behind if a previous run was killed."""
    if not available():
        return
    try:
        out = _pactl("list", "short", "modules").stdout
    except (subprocess.SubprocessError, OSError):
        return
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[1] == "module-loopback" and TAG in parts[2]:
            _pactl("unload-module", parts[0])


class Loopback:
    def __init__(self) -> None:
        self.module: str | None = None
        self._sink_input: str | None = None
        self._wanted: int | None = None
        self._applied: int | None = None
        self._busy = False

    def start(self, source: str, volume: int, muted: bool) -> None:
        try:
            result = _pactl(
                "load-module", "module-loopback",
                f"source={source}",
                f"latency_msec={LATENCY_MSEC}",
                f"sink_input_properties=media.name={TAG}",
                f"source_output_properties=media.name={TAG}",
            )
        except (subprocess.SubprocessError, OSError) as e:
            raise AudioError(str(e)) from e
        if result.returncode != 0:
            raise AudioError(result.stderr.strip() or "pactl load-module failed")
        self.module = result.stdout.strip()

        # The playback stream appears asynchronously.
        deadline = time.monotonic() + 1.0
        while self._sink_input is None and time.monotonic() < deadline:
            self._sink_input = self._find_sink_input()
            if self._sink_input is None:
                time.sleep(0.03)
        self.set_volume(volume, muted)

    def _find_sink_input(self) -> str | None:
        try:
            data = json.loads(_pactl("-f", "json", "list", "sink-inputs").stdout or "[]")
        except (json.JSONDecodeError, subprocess.SubprocessError, OSError):
            return None
        for s in data:
            if str(s.get("owner_module")) == self.module:
                return str(s["index"])
        return None

    def is_alive(self) -> bool:
        """False if the sound server dropped our module (e.g. the device was unplugged)."""
        if self.module is None:
            return False
        try:
            out = _pactl("list", "short", "modules").stdout
        except (subprocess.SubprocessError, OSError):
            return True  # can't tell; assume fine
        return any(line.split("\t", 1)[0] == self.module for line in out.splitlines())

    def set_volume(self, volume: int, muted: bool) -> None:
        """Non-blocking. Rapid changes are coalesced: one pactl call at a time."""
        self._wanted = 0 if muted else max(0, min(100, int(volume)))
        self._kick()

    def _kick(self) -> None:
        if self._busy or self._sink_input is None or self._wanted == self._applied:
            return
        value = self._wanted
        self._busy = True
        try:
            proc = Gio.Subprocess.new(
                ["pactl", "set-sink-input-volume", self._sink_input, f"{value}%"],
                Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE,
            )
        except Exception:  # noqa: BLE001 - volume is best-effort
            self._busy = False
            return
        proc.wait_async(None, self._on_done, value)

    def _on_done(self, proc: Gio.Subprocess, result, value: int) -> None:
        try:
            proc.wait_finish(result)
        except Exception:  # noqa: BLE001
            pass
        self._busy = False
        if self.module is None:
            return
        self._applied = value
        self._kick()

    def stop(self) -> None:
        if self.module is not None:
            try:
                _pactl("unload-module", self.module)
            except (subprocess.SubprocessError, OSError):
                pass
        self.module = None
        self._sink_input = None

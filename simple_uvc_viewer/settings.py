"""Remembers the last used device, mode, audio source and volume."""

from __future__ import annotations

import json
import os

from gi.repository import GLib

DEFAULTS = {
    "device": None,
    "width": 1920,
    "height": 1080,
    "fps": "60/1",
    "audio_source": None,   # None = auto-pick (matching the video device)
    "audio_enabled": True,
    "volume": 100,
    "muted": False,
}


class Settings(dict):
    def __init__(self) -> None:
        super().__init__(DEFAULTS)
        self._path = os.path.join(GLib.get_user_config_dir(), "simple-uvc-viewer", "settings.json")
        try:
            with open(self._path, encoding="utf-8") as f:
                stored = json.load(f)
            self.update({k: v for k, v in stored.items() if k in DEFAULTS})
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dict(self), f, indent=2)
            os.replace(tmp, self._path)
        except OSError:
            pass

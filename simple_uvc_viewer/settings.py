"""Remembers the last used device, mode, audio source, volume and presets."""

from __future__ import annotations

import copy
import json
import os
import re

from gi.repository import GLib

from . import scaling

DEFAULT_PRESETS = [
    {"name": "Switch", "width": 1920, "height": 1080, "fps": "60/1"},
    {"name": "Steam Deck", "width": 1280, "height": 720, "fps": "60/1"},
]

DEFAULTS = {
    "device": None,
    "width": 1920,
    "height": 1080,
    "fps": "60/1",
    "audio_source": None,   # None = auto-pick (matching the video device)
    "audio_enabled": True,
    "volume": 100,
    "muted": False,
    "show_stats": False,
    "scaling": "fit",
    "hide_titlebar": False,
    "tearing": False,
    "no_vsync": False,      # GDK_DEBUG=no-vsync, read at startup (see app.py)
    "presets": DEFAULT_PRESETS,
}


def preset_key(name: str) -> str:
    """'Steam Deck', 'steam-deck' and 'steamdeck' all match."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


class Settings(dict):
    def __init__(self) -> None:
        super().__init__(copy.deepcopy(DEFAULTS))
        self._path = os.path.join(GLib.get_user_config_dir(), "simple-uvc-viewer", "settings.json")
        try:
            with open(self._path, encoding="utf-8") as f:
                stored = json.load(f)
            self.update({k: v for k, v in stored.items() if k in DEFAULTS})
        except (OSError, ValueError):
            pass
        self["presets"] = [p for p in self["presets"] if _valid_preset(p)]
        if self["scaling"] not in scaling.MODES:
            self["scaling"] = DEFAULTS["scaling"]

    def find_preset(self, name: str) -> dict | None:
        key = preset_key(name)
        return next((p for p in self["presets"] if preset_key(p["name"]) == key), None)

    def save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dict(self), f, indent=2)
            os.replace(tmp, self._path)
        except OSError:
            pass


def _valid_preset(p: object) -> bool:
    return (
        isinstance(p, dict)
        and isinstance(p.get("name"), str) and p["name"].strip() != ""
        and isinstance(p.get("width"), int) and isinstance(p.get("height"), int)
        and isinstance(p.get("fps"), str)
    )

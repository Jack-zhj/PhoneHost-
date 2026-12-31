"""配置持久化：记录画质预设、窗口尺寸等。"""
from __future__ import annotations

import json
import os
from typing import Any, Dict


APP_NAME = "PhoneHost"
APP_TITLE = "手机主机管家"
APP_VERSION = "0.6.5"


def config_dir() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    path = os.path.join(base, APP_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def config_file() -> str:
    return os.path.join(config_dir(), "config.json")


DEFAULTS: Dict[str, Any] = {
    "preset": "balanced",
    "max_fps": 0,
    "max_size": 0,
    "bit_rate": "",
    "stay_awake": True,
    "turn_screen_off": False,
    "window_w": 1040,
    "window_h": 660,
    "last_serial": "",
    "reverse_fps": "10",
    "reverse_quality": "65",
    "reverse_width": "1920",
    "reverse_port": "8765",
    "reverse_usb": False,
    "reverse_auto_width": True,
    "reverse_bluetooth": True,
    "reverse_remote": False,
    "cast_autoscan": True,
    "cast_dirs": [],
    "scrcpy_fullscreen": True,
    "scrcpy_wide": False,
    "scrcpy_borderless": True,
    "cast_autofill": True,
    "cast_fill_mode": "crop",
}


def load() -> Dict[str, Any]:
    data = dict(DEFAULTS)
    try:
        with open(config_file(), "r", encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            data.update(saved)
    except Exception:  # noqa: BLE001
        pass
    return data


def save(data: Dict[str, Any]) -> None:
    try:
        with open(config_file(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass

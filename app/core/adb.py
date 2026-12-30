"""adb 封装：查找 adb、执行命令、设备发现、无线连接。"""
from __future__ import annotations

import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _subprocess_kwargs() -> dict:
    kw = dict(stdout=-1, stderr=-1, stdin=-1)
    if os.name == "nt":
        kw["creationflags"] = CREATE_NO_WINDOW
    return kw


@dataclass
class Device:
    serial: str
    state: str
    model: str = ""
    product: str = ""
    transport: str = "usb"

    @property
    def online(self) -> bool:
        return self.state == "device"

    @property
    def name(self) -> str:
        if self.model:
            return self.model.replace("_", " ")
        return self.serial


def find_adb() -> Optional[str]:
    """按优先级查找可用的 adb.exe。"""
    candidates: List[str] = []
    env = os.environ.get("SCRCPY_HOST_ADB")
    if env:
        candidates.append(env)
    # 打包进 exe 的资源
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
        candidates.append(os.path.join(base, "adb", "adb.exe"))
        candidates.append(os.path.join(base, "scrcpy", "adb.exe"))
        candidates.append(os.path.join(os.path.dirname(sys.executable), "adb", "adb.exe"))
        candidates.append(os.path.join(os.path.dirname(sys.executable), "scrcpy", "adb.exe"))
    # 项目 vendor 目录
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    candidates.append(os.path.join(here, "vendor", "adb", "adb.exe"))
    # 常规安装位置
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        candidates.append(os.path.join(local, "Android", "Sdk", "platform-tools", "adb.exe"))
    for c in (
        r"C:\Android\platform-tools\adb.exe",
        r"C:\platform-tools\adb.exe",
        os.path.join(os.environ.get("ProgramFiles", ""), "platform-tools", "adb.exe"),
    ):
        candidates.append(c)
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    which = shutil.which("adb")
    return which


class Adb:
    def __init__(self, adb_path: Optional[str] = None):
        self.path = adb_path or find_adb()

    @property
    def available(self) -> bool:
        return bool(self.path) and os.path.isfile(self.path)

    def run(self, args: List[str], timeout: float = 15.0, serial: Optional[str] = None) -> Tuple[int, str, str]:
        """执行 adb 命令，返回 (returncode, stdout, stderr)。"""
        if not self.available:
            return 127, "", "未找到 adb.exe"
        cmd = [self.path]
        if serial:
            cmd += ["-s", serial]
        cmd += args
        try:
            import subprocess

            p = subprocess.run(cmd, capture_output=True, timeout=timeout, **({"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}))
            out = self._decode(p.stdout)
            err = self._decode(p.stderr)
            return p.returncode, out, err
        except Exception as e:  # noqa: BLE001
            return 1, "", str(e)

    @staticmethod
    def _decode(b: bytes) -> str:
        for enc in ("utf-8", "gbk", "latin-1"):
            try:
                return b.decode(enc)
            except UnicodeDecodeError:
                continue
        return b.decode("utf-8", errors="replace")

    # ---- 设备发现 ----
    def devices(self) -> List[Device]:
        code, out, err = self.run(["devices", "-l"], timeout=10)
        if code != 0:
            return []
        result: List[Device] = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            info = {}
            for token in parts[2:]:
                if ":" in token:
                    k, v = token.split(":", 1)
                    info[k] = v
            transport = "wifi" if (":" in serial or info.get("transport_id") is None and "." in serial) else "usb"
            if serial.startswith("emulator-") or ":" in serial:
                transport = "wifi" if ":" in serial else "emulator"
            result.append(
                Device(
                    serial=serial,
                    state=state,
                    model=info.get("model", ""),
                    product=info.get("product", ""),
                    transport=transport,
                )
            )
        return result

    def online_devices(self) -> List[Device]:
        return [d for d in self.devices() if d.online]

    # ---- 查询设备属性 ----
    def prop(self, serial: str, key: str) -> str:
        code, out, _ = self.run(["shell", "getprop", key], timeout=6, serial=serial)
        return out.strip() if code == 0 else ""

    def device_summary(self, serial: str) -> dict:
        """读取型号、安卓版本、分辨率、电池等摘要信息。"""
        info = {
            "model": self.prop(serial, "ro.product.model"),
            "manufacturer": self.prop(serial, "ro.product.manufacturer"),
            "android": self.prop(serial, "ro.build.version.release"),
            "sdk": self.prop(serial, "ro.build.version.sdk"),
            "abi": self.prop(serial, "ro.product.cpu.abi"),
        }
        code, out, _ = self.run(["shell", "wm", "size"], timeout=6, serial=serial)
        m = re.search(r"(\d+)x(\d+)", out or "")
        info["size"] = f"{m.group(1)}x{m.group(2)}" if m else ""
        code, out, _ = self.run(["shell", "dumpsys", "battery"], timeout=8, serial=serial)
        m = re.search(r"level=(\d+)", out or "")
        info["battery"] = f"{m.group(1)}%" if m else ""
        return info

    # ---- 无线调试 ----
    def pair(self, address: str, code: str) -> Tuple[bool, str]:
        """adb pair <ip:port> <配对码>"""
        if not address or not code:
            return False, "需要填写地址与配对码"
        code_rc, out, err = self.run(["pair", address.strip(), code.strip()], timeout=20)
        text = (out + "\n" + err).strip()
        ok = code_rc == 0 and ("Successfully paired" in text or "paired" in text.lower())
        return ok, text

    def connect(self, address: str) -> Tuple[bool, str]:
        """adb connect <ip:port>"""
        if not address:
            return False, "需要填写地址"
        rc, out, err = self.run(["connect", address.strip()], timeout=15)
        text = (out + "\n" + err).strip()
        ok = "connected to" in text.lower() and "cannot" not in text.lower() and "failed" not in text.lower()
        return ok, text

    def disconnect(self, address: Optional[str] = None) -> Tuple[int, str, str]:
        if address:
            return self.run(["disconnect", address], timeout=10)
        return self.run(["disconnect"], timeout=10)

    def start_server(self) -> bool:
        code, out, err = self.run(["start-server"], timeout=15)
        return code == 0

    def kill_server(self) -> None:
        self.run(["kill-server"], timeout=10)

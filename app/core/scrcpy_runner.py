"""scrcpy 进程管理：定位可执行文件、拼装参数、启停与日志。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from typing import List, Optional


CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


@dataclass
class ScrcpyOptions:
    """scrcpy 启动参数。"""
    serial: str = ""
    max_size: int = 0            # 0 = 原始分辨率；>0 限制长边
    video_bit_rate: str = ""     # 例如 "8M"、"2M"
    max_fps: int = 0             # 0 = 不限制
    stay_awake: bool = True
    turn_screen_off: bool = False
    record_path: str = ""        # 录屏文件
    no_audio: bool = True
    extra: List[str] = field(default_factory=list)  # 追加自定义参数
    # ---- 全屏 / 宽屏适配（按电脑屏幕分辨率） ----
    fullscreen: bool = False            # -f 启动即全屏铺满电脑屏幕
    window_borderless: bool = False     # --window-borderless 无边框
    always_on_top: bool = False         # --always-on-top 窗口置顶
    display_orientation: int = 0        # --display-orientation 90 = 手机画面按横屏显示
    capture_orientation: str = ""       # --capture-orientation 例如 "@90"
    window_width: int = 0               # 非全屏时按电脑屏幕分辨率定窗口尺寸
    window_height: int = 0
    window_x: int = 0
    window_y: int = 0
    window_title: str = ""
    new_display: str = ""               # --new-display=WxH/dpi 虚拟显示（按电脑分辨率扩展桌面式宽屏）
    start_app: str = ""                 # --start-app=+?pkg
    keep_active: bool = False           # --keep-active

    def to_args(self) -> List[str]:
        args: List[str] = []
        if self.serial:
            args += ["-s", self.serial]
        if self.max_size and self.max_size > 0:
            args += ["--max-size", str(self.max_size)]
        if self.video_bit_rate:
            args += ["--video-bit-rate", self.video_bit_rate]
        if self.max_fps and self.max_fps > 0:
            args += ["--max-fps", str(self.max_fps)]
        if self.stay_awake:
            args.append("--stay-awake")
        if self.turn_screen_off:
            args.append("--turn-screen-off")
        if self.record_path:
            args += ["--record", self.record_path]
        if self.no_audio:
            args.append("--no-audio")
        if self.fullscreen:
            args.append("--fullscreen")
        if self.window_borderless:
            args.append("--window-borderless")
        if self.always_on_top:
            args.append("--always-on-top")
        if self.display_orientation:
            args += ["--display-orientation", str(self.display_orientation)]
        if self.capture_orientation:
            args += ["--capture-orientation", self.capture_orientation]
        if self.window_width > 0:
            args += ["--window-width", str(self.window_width)]
        if self.window_height > 0:
            args += ["--window-height", str(self.window_height)]
        if self.window_width > 0 or self.window_height > 0:
            args += ["--window-x", str(max(0, self.window_x))]
            args += ["--window-y", str(max(0, self.window_y))]
        if self.window_title:
            args += ["--window-title", self.window_title]
        if self.new_display:
            args.append(f"--new-display={self.new_display}")
        if self.start_app:
            args.append(f"--start-app={self.start_app}")
        if self.keep_active:
            args.append("--keep-active")
        args += self.extra
        return args


def primary_screen_size() -> tuple:
    """电脑主显示器物理分辨率（像素），失败时退回 1920x1080。

    Qt 在 150% 缩放的 Windows 上给的是逻辑尺寸（1280x720），这里用 Win32
    EnumDisplaySettingsW 取真实像素，保证 scrcpy 全屏/窗口按电脑屏幕分辨率对齐。
    """
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class DEVMODEW(ctypes.Structure):
                _fields_ = [
                    ("dmDeviceName", wintypes.WCHAR * 32),
                    ("dmSpecVersion", wintypes.WORD),
                    ("dmDriverVersion", wintypes.WORD),
                    ("dmSize", wintypes.WORD),
                    ("dmDriverExtra", wintypes.WORD),
                    ("dmFields", wintypes.DWORD),
                    ("dmPositionX", ctypes.c_long),
                    ("dmPositionY", ctypes.c_long),
                    ("dmDisplayOrientation", wintypes.DWORD),
                    ("dmDisplayFixedOutput", wintypes.DWORD),
                    ("dmColor", ctypes.c_short),
                    ("dmDuplex", ctypes.c_short),
                    ("dmYResolution", ctypes.c_short),
                    ("dmTTOption", ctypes.c_short),
                    ("dmCollate", ctypes.c_short),
                    ("dmFormName", wintypes.WCHAR * 32),
                    ("dmLogPixels", wintypes.WORD),
                    ("dmBitsPerPel", wintypes.DWORD),
                    ("dmPelsWidth", wintypes.DWORD),
                    ("dmPelsHeight", wintypes.DWORD),
                    ("dmDisplayFlags", wintypes.DWORD),
                    ("dmDisplayFrequency", wintypes.DWORD),
                    ("dmICMMethod", wintypes.DWORD),
                    ("dmICMIntent", wintypes.DWORD),
                    ("dmMediaType", wintypes.DWORD),
                    ("dmDitherType", wintypes.DWORD),
                    ("dmReserved1", wintypes.DWORD),
                    ("dmReserved2", wintypes.DWORD),
                    ("dmPanningWidth", wintypes.DWORD),
                    ("dmPanningHeight", wintypes.DWORD),
                ]

            user32 = ctypes.windll.user32
            dm = DEVMODEW()
            dm.dmSize = ctypes.sizeof(DEVMODEW)
            # ENUM_CURRENT_SETTINGS = -1
            if user32.EnumDisplaySettingsW(None, 0xFFFFFFFF, ctypes.byref(dm)):
                if dm.dmPelsWidth > 0 and dm.dmPelsHeight > 0:
                    return int(dm.dmPelsWidth), int(dm.dmPelsHeight)
        except Exception:  # noqa: BLE001
            pass
    try:
        from PyQt5.QtWidgets import QApplication
        scr = QApplication.primaryScreen()
        if scr is not None:
            g = scr.geometry()
            return int(g.width()), int(g.height())
    except Exception:  # noqa: BLE001
        pass
    return 1920, 1080


class ScrcpyRunner:
    """管理一个 scrcpy.exe 子进程。"""

    def __init__(self, log_cb=None, exit_cb=None):
        self.exe = self.find_scrcpy()
        self.proc: Optional[subprocess.Popen] = None
        self.log_cb = log_cb
        self.exit_cb = exit_cb
        self._reader_thread: Optional[threading.Thread] = None
        self._logs: List[str] = []
        self._stopping = False

    # ---- 定位 scrcpy.exe ----
    @staticmethod
    def find_scrcpy() -> Optional[str]:
        candidates: List[str] = []
        env = os.environ.get("SCRCPY_HOST_SCRCPY")
        if env:
            candidates.append(env)
        if getattr(sys, "frozen", False):
            base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
            candidates.append(os.path.join(base, "scrcpy", "scrcpy.exe"))
            candidates.append(os.path.join(os.path.dirname(sys.executable), "scrcpy", "scrcpy.exe"))
        here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        candidates.append(os.path.join(here, "vendor", "scrcpy", "scrcpy.exe"))
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            candidates.append(os.path.join(local, "scrcpy", "scrcpy.exe"))
        for c in (r"C:\scrcpy\scrcpy.exe", r"C:\Program Files\scrcpy\scrcpy.exe"):
            candidates.append(c)
        for c in candidates:
            if c and os.path.isfile(c):
                return c
        return shutil.which("scrcpy")

    @property
    def available(self) -> bool:
        return bool(self.exe) and os.path.isfile(self.exe)

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def version(self) -> str:
        if not self.available:
            return ""
        try:
            p = subprocess.run([self.exe, "--version"], capture_output=True, timeout=8,
                               **({"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}))
            text = (p.stdout + p.stderr).decode("utf-8", errors="replace")
            for line in text.splitlines():
                if line.strip():
                    return line.strip()
        except Exception:  # noqa: BLE001
            pass
        return ""

    def start(self, opts: ScrcpyOptions) -> bool:
        if not self.available:
            self._emit("未找到 scrcpy.exe，请先点击“下载 scrcpy”")
            return False
        if self.running:
            self._emit("scrcpy 已在运行")
            return False
        # 清掉上一个进程的残留日志
        self._logs = []
        self._stopping = False
        cmd = [self.exe] + opts.to_args()
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=os.path.dirname(self.exe),
                **({"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}),
            )
        except Exception as e:  # noqa: BLE001
            self._emit(f"启动 scrcpy 失败：{e}")
            return False
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()
        return True

    def _read_loop(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    self._logs.append(line)
                self._emit(line)
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                proc.stdout.close()
            except Exception:  # noqa: BLE001
                pass
            # 进程自行退出（如用户关闭 scrcpy 窗口）且不是由 stop() 触发时通知界面
            if not self._stopping and self.exit_cb:
                try:
                    self.exit_cb(proc.poll())
                except Exception:  # noqa: BLE001
                    pass

    def _emit(self, text: str) -> None:
        if self.log_cb:
            try:
                self.log_cb(text)
            except Exception:  # noqa: BLE001
                pass

    def stop(self) -> None:
        proc = self.proc
        if proc is None:
            return
        self._stopping = True
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        self._emit("scrcpy 已停止")
        self.proc = None

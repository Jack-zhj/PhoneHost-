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
        args += self.extra
        return args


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

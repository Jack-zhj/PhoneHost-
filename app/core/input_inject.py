"""Windows 键鼠输入注入（SendInput，纯 ctypes）。"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import time

ULONG_PTR = ctypes.c_size_t

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_EXTENDEDKEY = 0x0001

# 扩展键（方向键、Del、Home/End 等）需要带扩展标志，否则部分程序收不到
EXTENDED_VK = {0x2E, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2C}


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


VK_CODES = {
    "Enter": 0x0D,
    "Backspace": 0x08,
    "Escape": 0x1B,
    "Tab": 0x09,
    "Delete": 0x2E,
    "Space": 0x20,
    "ArrowUp": 0x26,
    "ArrowDown": 0x28,
    "ArrowLeft": 0x25,
    "ArrowRight": 0x27,
    "Home": 0x24,
    "End": 0x23,
}


class InputInjector:
    def __init__(self):
        self.user32 = ctypes.windll.user32
        self.user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
        self.user32.SendInput.restype = wt.UINT
        self.user32.GetSystemMetrics.restype = ctypes.c_int
        self.user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        self._size = ctypes.sizeof(_INPUT)

    # ------------------------------------------------------------------ 基础
    def _send(self, inp: _INPUT) -> bool:
        n = self.user32.SendInput(1, ctypes.byref(inp), self._size)
        return n == 1

    def _screen_metrics(self) -> tuple[int, int]:
        return (max(1, self.user32.GetSystemMetrics(0)),
                max(1, self.user32.GetSystemMetrics(1)))

    def _abs_xy(self, x: int, y: int) -> tuple[int, int]:
        sw, sh = self._screen_metrics()
        nx = int(round(max(0, min(sw - 1, x)) * 65535 / (sw - 1)))
        ny = int(round(max(0, min(sh - 1, y)) * 65535 / (sh - 1)))
        return nx, ny

    def _mouse(self, flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> bool:
        inp = _INPUT()
        inp.type = INPUT_MOUSE
        inp.u.mi.dx = dx
        inp.u.mi.dy = dy
        inp.u.mi.mouseData = data & 0xFFFFFFFF
        inp.u.mi.dwFlags = flags
        return self._send(inp)

    def _key(self, vk: int = 0, scan: int = 0, flags: int = 0) -> bool:
        inp = _INPUT()
        inp.type = INPUT_KEYBOARD
        inp.u.ki.wVk = vk
        inp.u.ki.wScan = scan
        inp.u.ki.dwFlags = flags
        return self._send(inp)

    # ------------------------------------------------------------------ 鼠标动作
    def move(self, x: int, y: int) -> None:
        nx, ny = self._abs_xy(x, y)
        self._mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, nx, ny)

    def mouse_down(self, x: int, y: int, button: str = "left") -> None:
        self.move(x, y)
        flag = {"left": MOUSEEVENTF_LEFTDOWN, "right": MOUSEEVENTF_RIGHTDOWN,
                "middle": MOUSEEVENTF_MIDDLEDOWN}.get(button, MOUSEEVENTF_LEFTDOWN)
        self._mouse(flag)

    def mouse_up(self, x: int, y: int, button: str = "left") -> None:
        self.move(x, y)
        flag = {"left": MOUSEEVENTF_LEFTUP, "right": MOUSEEVENTF_RIGHTUP,
                "middle": MOUSEEVENTF_MIDDLEUP}.get(button, MOUSEEVENTF_LEFTUP)
        self._mouse(flag)

    def click(self, x: int, y: int, button: str = "left") -> None:
        self.mouse_down(x, y, button)
        time.sleep(0.02)
        self.mouse_up(x, y, button)

    def double_click(self, x: int, y: int, button: str = "left") -> None:
        """双击：两次点击间隔 60ms 以内，可被资源管理器/程序识别为双击。"""
        self.click(x, y, button)
        time.sleep(0.06)
        self.click(x, y, button)

    def wheel(self, delta: int) -> None:
        """delta > 0 向上滚，< 0 向下滚（1 格 = 120 单位）。"""
        self._mouse(MOUSEEVENTF_WHEEL, 0, 0, int(delta) * 120)

    # ------------------------------------------------------------------ 键盘动作
    def type_text(self, text: str) -> None:
        """逐字符用 Unicode 方式注入（支持中文、输入法结果）。"""
        for ch in text:
            data = ch.encode("utf-16-le")
            for i in range(0, len(data), 2):
                unit = int.from_bytes(data[i:i + 2], "little")
                self._key(0, unit, KEYEVENTF_UNICODE)
                self._key(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)

    def press_key(self, code: str) -> None:
        vk = VK_CODES.get(code)
        if vk is None:
            if len(code) == 1:
                self.type_text(code)
            return
        # 扩展键：带扩展标志，避免部分程序把方向键误判成数字键盘
        ext = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VK else 0
        self._key(vk, 0, ext)
        self._key(vk, 0, KEYEVENTF_KEYUP | ext)

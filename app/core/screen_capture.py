"""Windows 屏幕捕获（GDI BitBlt）+ JPEG 编码，纯 ctypes，无额外依赖。"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import io

from PIL import Image

SRCCOPY = 0x00CC0020
BI_RGB = 0


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


def ensure_dpi_aware() -> None:
    """让进程按物理像素取屏幕尺寸（失败则忽略，通常 Qt 已经设过）。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass


def screen_size() -> tuple[int, int]:
    ensure_dpi_aware()
    return ctypes.windll.user32.GetSystemMetrics(0), ctypes.windll.user32.GetSystemMetrics(1)


class ScreenCapturer:
    """抓取主屏画面并编码为 JPEG。可重复调用 capture_jpeg()。"""

    def __init__(self, max_width: int = 1280, quality: int = 65):
        ensure_dpi_aware()
        self.max_width = max(320, int(max_width))
        self.quality = max(30, min(95, int(quality)))

        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32

        self.user32.GetDC.restype = ctypes.c_void_p
        self.user32.GetDC.argtypes = [wt.HWND]
        self.user32.ReleaseDC.argtypes = [wt.HWND, ctypes.c_void_p]
        self.gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
        self.gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        self.gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
        self.gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        self.gdi32.SelectObject.restype = ctypes.c_void_p
        self.gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.gdi32.BitBlt.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, wt.DWORD,
        ]
        self.gdi32.GetDIBits.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, wt.UINT, wt.UINT,
            ctypes.c_void_p, ctypes.c_void_p, wt.UINT,
        ]
        self.gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        self.gdi32.DeleteDC.argtypes = [ctypes.c_void_p]

        self._w, self._h = screen_size()
        self._hdc_screen = None
        self._mdc = None
        self._bmp = None
        self._buf = None
        self._init_resources()

    # ------------------------------------------------------------------ 资源
    def _init_resources(self):
        self._w, self._h = screen_size()
        self.user32.GetDC.restype = ctypes.c_void_p
        self._hdc_screen = self.user32.GetDC(None)
        self._mdc = self.gdi32.CreateCompatibleDC(self._hdc_screen)
        self._bmp = self.gdi32.CreateCompatibleBitmap(self._hdc_screen, self._w, self._h)
        self._buf = ctypes.create_string_buffer(self._w * self._h * 4)

    def close(self):
        try:
            if self._bmp:
                self.gdi32.DeleteObject(self._bmp)
            if self._mdc:
                self.gdi32.DeleteDC(self._mdc)
            if self._hdc_screen:
                self.user32.ReleaseDC(None, self._hdc_screen)
        except Exception:  # noqa: BLE001
            pass
        self._bmp = self._mdc = self._hdc_screen = None

    def set_max_width(self, width: int) -> None:
        """线程安全地调整输出宽度（手机分辨率变化时由服务端调用）。"""
        try:
            self.max_width = max(320, int(width))
        except Exception:  # noqa: BLE001
            pass

    def screen_size(self) -> tuple[int, int]:
        w, h = screen_size()
        if (w, h) != (self._w, self._h):
            # 分辨率变化：重建资源
            self.close()
            self._init_resources()
        return self._w, self._h

    # ------------------------------------------------------------------ 抓帧
    def capture_image(self) -> Image.Image:
        """抓取当前屏幕为 PIL Image（RGB，可能已缩放）。"""
        w, h = self._w, self._h
        old = self.gdi32.SelectObject(self._mdc, self._bmp)
        try:
            self.gdi32.BitBlt(self._mdc, 0, 0, w, h, self._hdc_screen, 0, 0, SRCCOPY)
        finally:
            self.gdi32.SelectObject(self._mdc, old)

        bi = _BITMAPINFO()
        bi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bi.bmiHeader.biWidth = w
        bi.bmiHeader.biHeight = -h  # 负值 = top-down
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        bi.bmiHeader.biCompression = BI_RGB
        self.gdi32.GetDIBits(self._mdc, self._bmp, 0, h, self._buf, ctypes.byref(bi), 0)
        img = Image.frombuffer("RGB", (w, h), self._buf, "raw", "BGRX", 0, 1)
        if w > self.max_width:
            nw = self.max_width
            nh = max(1, int(round(h * nw / w)))
            # LANCZOS：缩小后文字边缘更锐利（BILINEAR 会把小字糊掉）
            img = img.resize((nw, nh), Image.LANCZOS)
        else:
            # frombuffer 共享 self._buf 内存，下一次抓屏会覆盖它；这里复制一份让调用方安全保留
            img = img.copy()
        return img

    def capture_jpeg(self) -> bytes:
        """抓屏并编码 JPEG（清晰档：用 LANCZOS 缩放 + 4:4:4 采样，保证小字锐利）。"""
        img = self.capture_image()
        out = io.BytesIO()
        img.save(out, "JPEG", quality=self.quality, subsampling=0)
        return out.getvalue()


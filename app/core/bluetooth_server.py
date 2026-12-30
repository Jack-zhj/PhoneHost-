"""电脑端蓝牙 RFCOMM 服务：手机 App 通过蓝牙直连（无需同一 Wi-Fi）。

- 用 Windows Winsock AF_BTH 监听 RFCOMM 通道（4~15 中挑空闲）
- 手机连上后，发送 "URL http://<ip>:<port>/\n" 让 App 直接打开页面
- 之后可通过同一连接发送按键/断开指令（保留协议）
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import socket
import threading
import time
from typing import Callable, List, Optional

AF_BTH = 32
BTPROTO_RFCOMM = 3
BTHPROTO_RFCOMM = 3

# 与手机 App（com.phonehost.remote.MainActivity.CUSTOM_UUID）保持一致
CUSTOM_UUID_STR = "7a11c5e0-9d3e-4b2f-8f6a-2c5d1e7b9a01"
SPP_UUID_STR = "00001101-0000-1000-8000-00805F9B34FB"
CANDIDATE_CHANNELS = list(range(4, 16))


class _BLUETOOTH_FIND_RADIO_PARAMS(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD)]


class _BLUETOOTH_RADIO_INFO(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("address", ctypes.c_ulonglong),
        ("szName", wt.WCHAR * 248),
        ("ulClassofDevice", wt.ULONG),
        ("lmpSubversion", wt.USHORT),
        ("manufacturer", wt.USHORT),
    ]


def _find_first_radio(bth):
    """返回 (find_handle, radio_handle) 或 (None, None)。必须传 BLUETOOTH_FIND_RADIO_PARAMS。"""
    params = _BLUETOOTH_FIND_RADIO_PARAMS()
    params.dwSize = ctypes.sizeof(params)
    h = ctypes.c_void_p()
    find = bth.BluetoothFindFirstRadio(ctypes.byref(params), ctypes.byref(h))
    if not find:
        return None, None
    return find, h


def local_radio_info() -> dict:
    """返回本机蓝牙适配器信息：{name, address, ok}。address 为可 bind 的 MSB 顺序 MAC。"""
    info = {"name": "", "address": "", "ok": False}
    try:
        bth = ctypes.WinDLL("bthprops.cpl")
        bth.BluetoothFindFirstRadio.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        bth.BluetoothFindFirstRadio.restype = ctypes.c_void_p
        bth.BluetoothGetRadioInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_BLUETOOTH_RADIO_INFO)]
        bth.BluetoothGetRadioInfo.restype = wt.DWORD
        bth.BluetoothFindRadioClose.argtypes = [ctypes.c_void_p]
        find, h = _find_first_radio(bth)
        if not find:
            return info
        try:
            ri = _BLUETOOTH_RADIO_INFO()
            ri.dwSize = ctypes.sizeof(ri)
            if bth.BluetoothGetRadioInfo(h, ctypes.byref(ri)) == 0:
                a = ri.address
                # BLUETOOTH_ADDRESS 按 LSB 顺序存字节，socket.bind 需要 MSB 顺序（与系统显示一致）
                mac = ":".join(f"{(a >> (8 * i)) & 0xFF:02X}" for i in range(5, -1, -1))
                info["name"] = ri.szName
                info["address"] = mac
                info["ok"] = True
        finally:
            bth.BluetoothFindRadioClose(find)
    except Exception:  # noqa: BLE001
        pass
    return info


def enable_discoverable(enable: bool = True) -> bool:
    """让电脑蓝牙处于可被手机连接的状态（不修改系统设置，只在本次会话生效）。"""
    try:
        bth = ctypes.WinDLL("bthprops.cpl")
        bth.BluetoothFindFirstRadio.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        bth.BluetoothFindFirstRadio.restype = ctypes.c_void_p
        bth.BluetoothEnableDiscovery.argtypes = [ctypes.c_void_p, wt.BOOL]
        bth.BluetoothEnableDiscovery.restype = wt.BOOL
        bth.BluetoothEnableIncomingConnections.argtypes = [ctypes.c_void_p, wt.BOOL]
        bth.BluetoothEnableIncomingConnections.restype = wt.BOOL
        bth.BluetoothFindRadioClose.argtypes = [ctypes.c_void_p]
        find, h = _find_first_radio(bth)
        if not find:
            return False
        try:
            bth.BluetoothEnableDiscovery(h, bool(enable))
            bth.BluetoothEnableIncomingConnections(h, bool(enable))
            return True
        finally:
            bth.BluetoothFindRadioClose(find)
    except Exception:  # noqa: BLE001
        return False


class BluetoothServer:
    """监听 RFCOMM，等待手机 App 连接，连接后把电脑页面地址发给手机。"""

    def __init__(self, log: Optional[Callable[[str], None]] = None,
                 on_client: Optional[Callable[[int], None]] = None):
        self.log = log
        self.on_client = on_client
        self.port = 8765
        self.channel: Optional[int] = None
        self.running = False
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._clients: List[socket.socket] = []
        self._lock = threading.Lock()
        self.address = ""

    def _emit(self, text: str):
        if self.log:
            try:
                self.log(text)
            except Exception:  # noqa: BLE001
                pass

    def start(self, page_port: int = 8765) -> bool:
        """启动蓝牙监听。成功返回 True。"""
        if self.running:
            return True
        self.port = int(page_port)
        info = local_radio_info()
        self.address = info.get("address", "")
        if not info.get("ok") or not self.address:
            self._emit("## 未检测到蓝牙适配器（或蓝牙已关闭），无法使用蓝牙直连")
            return False
        enable_discoverable(True)
        last_err = None
        for ch in CANDIDATE_CHANNELS:
            try:
                s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
                s.bind((self.address, ch))
                s.listen(2)
                s.settimeout(0.5)
                self._sock = s
                self.channel = ch
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                try:
                    s.close()
                except Exception:  # noqa: BLE001
                    pass
        if self._sock is None:
            self._emit(f"## 蓝牙监听失败：{last_err}（请确认蓝牙已开启且未被其他程序占用）")
            return False
        self.running = True
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        self._emit(f"## 蓝牙直连已就绪：{info.get('name', '')} ({self.address}) 通道 {self.channel}")
        return True

    def stop(self):
        self.running = False
        try:
            if self._sock:
                self._sock.close()
        except Exception:  # noqa: BLE001
            pass
        self._sock = None
        with self._lock:
            for c in self._clients:
                try:
                    c.close()
                except Exception:  # noqa: BLE001
                    pass
            self._clients.clear()
        self._notify()
        if self._thread:
            self._thread.join(timeout=1.5)
            self._thread = None

    def _notify(self):
        if self.on_client:
            try:
                self.on_client(len(self._clients))
            except Exception:  # noqa: BLE001
                pass

    def _accept_loop(self):
        while self.running:
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except Exception:  # noqa: BLE001
                break
            with self._lock:
                self._clients.append(conn)
            self._notify()
            self._emit(f"## 手机已通过蓝牙连接：{addr}")
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket):
        from .reverse_server import local_ips
        try:
            conn.settimeout(1.0)
            # 先发一个欢迎 + 页面地址（手机 App 读到后直接加载）
            ip = local_ips()[0] if local_ips() else "127.0.0.1"
            url = f"http://{ip}:{self.port}/"
            try:
                conn.sendall(f"URL {url}\n".encode("utf-8"))
            except Exception:  # noqa: BLE001
                pass
            # 之后保持连接，读取手机发来的指令（如 BYE/按键），目前只做心跳
            while self.running:
                try:
                    data = conn.recv(256)
                except socket.timeout:
                    continue
                except Exception:  # noqa: BLE001
                    break
                if not data:
                    break
                text = data.decode("utf-8", "ignore").strip()
                if text == "BYE":
                    break
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            with self._lock:
                if conn in self._clients:
                    self._clients.remove(conn)
            self._notify()
            self._emit("## 蓝牙连接已断开")

"""蓝牙 RFCOMM 数据隧道 —— 手机在没有同一 Wi-Fi 时，也能把页面/画面数据完全走蓝牙。

原理：
- 手机 App 连上电脑蓝牙后，在手机本地起一个代理监听 127.0.0.1:8765（端口可配）
- 本隧道服务把每个本地新连接映射成一条独立 RFCOMM 连接（电脑端为每个连接再连本机页面服务）
- 电脑端对每个隧道连接：再建一条到 127.0.0.1:<page_port> 的 TCP 连接，双向原样转发字节

帧格式（单字节类型 + 4 字节大端长度 + 载荷）：
    'O' OPEN   手机声明一条新逻辑连接（携带 conn id），电脑据此建立新的到 page 的 TCP
    'D' DATA   载荷为原始字节（HTTP 请求/响应、WebSocket 帧）
    'C' CLOSE  关闭该逻辑连接
    手机 -> 电脑 也用同样的帧，电脑侧用 (conn id) → socket 的映射转发。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import socket
import struct
import threading
import time
from typing import Callable, Dict, List, Optional

AF_BTH = 32
BTPROTO_RFCOMM = 3
CUSTOM_UUID_STR = "7a11c5e0-9d3e-4b2f-8f6a-2c5d1e7b9a01"
SPP_UUID_STR = "00001101-0000-1000-8000-00805F9B34FB"
CANDIDATE_CHANNELS = list(range(4, 16))

_T_OPEN = ord("O")
_T_DATA = ord("D")
_T_CLOSE = ord("C")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf.extend(chunk)
    return bytes(buf)


def _read_frame(sock: socket.socket) -> tuple[int, bytes]:
    head = _recv_exact(sock, 5)
    typ = head[0]
    ln = struct.unpack(">I", head[1:5])[0]
    if ln == 0:
        return typ, b""
    return typ, _recv_exact(sock, ln)


def _write_frame(sock: socket.socket, typ: int, payload: bytes = b"", lock: Optional[threading.Lock] = None):
    data = struct.pack(">BI", typ, len(payload)) + payload
    if lock:
        with lock:
            sock.sendall(data)
    else:
        sock.sendall(data)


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
    """让电脑蓝牙处于可被手机发现 + 可被连接的状态（不修改系统设置，只在本次会话生效）。

    要点（Windows 文档）：必须先允许「传入连接」再开启「可发现」，否则 EnableDiscovery 会失败；
    同时部分机型切换顺序会互相覆盖，这里两种顺序都调用一次，并用 BluetoothIsDiscoverable 校验。
    """
    try:
        bth = ctypes.WinDLL("bthprops.cpl")
        bth.BluetoothFindFirstRadio.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        bth.BluetoothFindFirstRadio.restype = ctypes.c_void_p
        bth.BluetoothEnableDiscovery.argtypes = [ctypes.c_void_p, wt.BOOL]
        bth.BluetoothEnableDiscovery.restype = wt.BOOL
        bth.BluetoothEnableIncomingConnections.argtypes = [ctypes.c_void_p, wt.BOOL]
        bth.BluetoothEnableIncomingConnections.restype = wt.BOOL
        bth.BluetoothIsDiscoverable.argtypes = [ctypes.c_void_p]
        bth.BluetoothIsDiscoverable.restype = wt.BOOL
        bth.BluetoothFindRadioClose.argtypes = [ctypes.c_void_p]
        find, h = _find_first_radio(bth)
        if not find:
            return False
        try:
            val = bool(enable)
            bth.BluetoothEnableIncomingConnections(h, val)
            bth.BluetoothEnableDiscovery(h, val)
            if val:
                # 个别驱动在连续调用时会丢掉前一次设置：校验未生效再补一次
                if not bth.BluetoothIsDiscoverable(h):
                    bth.BluetoothEnableIncomingConnections(h, True)
                    bth.BluetoothEnableDiscovery(h, True)
                return bool(bth.BluetoothIsDiscoverable(h))
            return True
        finally:
            bth.BluetoothFindRadioClose(find)
    except Exception:  # noqa: BLE001
        return False


def bluetooth_status() -> dict:
    """当前本机蓝牙状态：{name, address, discoverable, connectable, ok}。"""
    info = local_radio_info()
    info.update({"discoverable": False, "connectable": False})
    try:
        bth = ctypes.WinDLL("bthprops.cpl")
        bth.BluetoothIsDiscoverable.argtypes = [ctypes.c_void_p]
        bth.BluetoothIsDiscoverable.restype = wt.BOOL
        bth.BluetoothIsConnectable.argtypes = [ctypes.c_void_p]
        bth.BluetoothIsConnectable.restype = wt.BOOL
        bth.BluetoothFindFirstRadio.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        bth.BluetoothFindFirstRadio.restype = ctypes.c_void_p
        bth.BluetoothFindRadioClose.argtypes = [ctypes.c_void_p]
        find, h = _find_first_radio(bth)
        if find:
            try:
                info["discoverable"] = bool(bth.BluetoothIsDiscoverable(h))
                info["connectable"] = bool(bth.BluetoothIsConnectable(h))
            finally:
                bth.BluetoothFindRadioClose(find)
    except Exception:  # noqa: BLE001
        pass
    return info


class BluetoothTunnelServer:
    """蓝牙 RFCOMM 隧道服务端：手机 App 连上后即可在无 Wi-Fi 情况下使用完整页面与画面。"""

    def __init__(self, log: Optional[Callable[[str], None]] = None,
                 on_client: Optional[Callable[[int], None]] = None):
        self.log = log
        self.on_client = on_client
        self.page_port = 8765
        self.channel: Optional[int] = None
        self.running = False
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._keep_loop: Optional[threading.Thread] = None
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
        if self.running:
            return True
        self.page_port = int(page_port)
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
                s.listen(4)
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
        self._keep_loop = threading.Thread(target=self._keep_discoverable_loop, daemon=True)
        self._keep_loop.start()
        self._emit(f"## 蓝牙直连已就绪：{info.get('name', '')} ({self.address}) 通道 {self.channel}（通道随电脑配置自动选择）")
        st = bluetooth_status()
        disc = st.get("discoverable", False)
        self._emit(f"## 本机蓝牙名称「{info.get('name', '')}」 地址 {self.address} · 可被发现：{'是' if disc else '否'}")
        if not disc:
            self._emit("## 提示：当前电脑蓝牙不可被发现，手机搜索附近蓝牙将找不到它。"
                       "请到 Windows 设置 → 蓝牙和其他设备 → 设备 → 蓝牙设备发现 改为「高级」，"
                       "并勾选「更多蓝牙设置 → 允许蓝牙设备查找此电脑」；也可在手机 App 里直接输入上面这个蓝牙地址连接")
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

    def _keep_discoverable_loop(self):
        """后台保持可被发现：BluetoothEnableDiscovery 只在调用进程存活期间有效，
        且系统设置（设备发现=默认）可能随时把它关掉，这里每 20 秒补一次。"""
        while self.running:
            try:
                st = bluetooth_status()
                if st.get("ok") and not st.get("discoverable"):
                    enable_discoverable(True)
            except Exception:  # noqa: BLE001
                pass
            for _ in range(20):
                if not self.running:
                    return
                time.sleep(1.0)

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

    # ------------------------------------------------------------------ 单条 RFCOMM 连接上的多路复用
    def _handle_client(self, conn: socket.socket):
        # 先阻塞读（隧道空闲时也要长连接保持），用 stop() 关闭 socket 结束线程
        conn.settimeout(None)
        wlock = threading.Lock()
        # 先发握手行，让 App 立刻知道通道/页面端口可用
        try:
            _write_frame(conn, ord("H"), f"PHONEHOST-TUNNEL 1 PORT {self.page_port}\n".encode("utf-8"), wlock)
        except Exception:  # noqa: BLE001
            pass
        conns: Dict[int, socket.socket] = {}
        conns_lock = threading.Lock()

        def pipe_back(cid: int, local: socket.socket):
            try:
                while True:
                    data = local.recv(16384)
                    if not data:
                        break
                    _write_frame(conn, _T_DATA, struct.pack(">I", cid) + data, wlock)
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    local.close()
                except Exception:  # noqa: BLE001
                    pass
                with conns_lock:
                    conns.pop(cid, None)
                try:
                    _write_frame(conn, _T_CLOSE, struct.pack(">I", cid), wlock)
                except Exception:  # noqa: BLE001
                    pass

        try:
            while self.running:
                try:
                    typ, payload = _read_frame(conn)
                except socket.timeout:
                    continue
                except Exception as e:  # noqa: BLE001
                    self._emit(f"## 隧道读取结束：{e!r}")
                    break
                if typ == _T_OPEN:
                    if len(payload) < 4:
                        continue
                    cid = struct.unpack(">I", payload[:4])[0]
                    target_port = self.page_port
                    if len(payload) > 4:
                        # 允许手机请求转发到本机其他端口（目前只允许 page_port）
                        try:
                            p = int(payload[4:8].decode("ascii"))
                            if p == self.page_port:
                                target_port = p
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        local = socket.create_connection(("127.0.0.1", target_port), timeout=4)
                        local.settimeout(None)
                        with conns_lock:
                            conns[cid] = local
                        threading.Thread(target=pipe_back, args=(cid, local), daemon=True).start()
                    except Exception:  # noqa: BLE001
                        _write_frame(conn, _T_CLOSE, struct.pack(">I", cid), wlock)
                elif typ == _T_DATA:
                    if len(payload) < 4:
                        continue
                    cid = struct.unpack(">I", payload[:4])[0]
                    data = payload[4:]
                    with conns_lock:
                        local = conns.get(cid)
                    if local:
                        try:
                            local.sendall(data)
                        except Exception:  # noqa: BLE001
                            pass
                elif typ == _T_CLOSE:
                    if len(payload) < 4:
                        continue
                    cid = struct.unpack(">I", payload[:4])[0]
                    with conns_lock:
                        local = conns.pop(cid, None)
                    if local:
                        try:
                            local.close()
                        except Exception:  # noqa: BLE001
                            pass
                else:
                    self._emit(f"## 隧道收到未知帧 type={typ} len={len(payload)}")
                    continue
        finally:
            with conns_lock:
                for local in conns.values():
                    try:
                        local.close()
                    except Exception:  # noqa: BLE001
                        pass
                conns.clear()
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            with self._lock:
                if conn in self._clients:
                    self._clients.remove(conn)
            self._notify()
            self._emit("## 蓝牙连接已断开")

"""电视投屏 / 访问控制：DLNA（UPnP AV）+ adb 电视控制的统一后端。

组成：
1. `CastLibrary`（DLNA 媒体库）：把电脑上的媒体/视频目录暴露成「媒体库」，
   电视在「视频/媒体」应用（或手机 DLNA 客户端）里直接浏览播放。
2. `CastServer`：同一端口提供
   - DLNA MediaServer（ContentDirectory/ConnectionManager，SSDP 广播，电视可搜到）；
   - 投屏控制页 `/cast`（手机 / 电脑 / 电视浏览器都能打开）：选视频、媒体库、电视设备、adb 遥控器；
   - 视频直推：浏览器选视频文件 → 分块上传进电脑 → 电视按 HTTP Range 拉流（不整段读内存，支持拖动进度）；
   - 媒体库文件 Range 流式读取（DLNA `/cast/dlna/<id>/<name>`）；
   - adb 电视控制：连接 Android 电视 IP、列出/启动电视 App、发送方向键/确定/返回/主页/音量键等。
   - SSDP 发现局域网电视（DLNA 渲染器 / 服务器 / AirPlay），带手动 IP 兜底。
"""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid as _uuid
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple

from .adb import Adb
from .reverse_server import local_ips

# ------------------------------------------------------------------ 常量
SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900
CAST_PORT = 8654
_APP_TITLE = "PhoneHost Media Server"
_DEVICE_TYPE_MEDIA_SERVER = "urn:schemas-upnp-org:device:MediaServer:1"
_DEVICE_TYPE_MEDIA_RENDERER = "urn:schemas-upnp-org:device:MediaRenderer:1"
_SERVICE_CONTENT_DIRECTORY = "urn:schemas-upnp-org:service:ContentDirectory:1"
_SERVICE_CONNECTION_MANAGER = "urn:schemas-upnp-org:service:ConnectionManager:1"

_VIDEO_EXT = {".mp4", ".m4v", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m2ts",
              ".mpg", ".mpeg", ".webm", ".3gp", ".rmvb", ".rm", ".vob"}
_AUDIO_EXT = {".mp3", ".flac", ".aac", ".m4a", ".wav", ".ogg", ".opus", ".wma"}
_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"}

_MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mkv": "video/x-matroska",
    ".webm": "video/webm", ".mov": "video/quicktime", ".avi": "video/x-msvideo",
    ".ts": "video/mp2t", ".m2ts": "video/mp2t", ".mpg": "video/mpeg", ".mpeg": "video/mpeg",
    ".flv": "video/x-flv", ".wmv": "video/x-ms-wmv", ".3gp": "video/3gpp",
    ".rmvb": "application/vnd.rn-realmedia-vbr", ".rm": "application/vnd.rn-realmedia",
    ".mp3": "audio/mpeg", ".flac": "audio/flac", ".aac": "audio/aac",
    ".m4a": "audio/mp4", ".wav": "audio/wav", ".ogg": "audio/ogg", ".opus": "audio/opus",
    ".wma": "audio/x-ms-wma",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".bmp": "image/bmp", ".webp": "image/webp",
}


# ------------------------------------------------------------------ 小工具
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _is_ip(s: str) -> bool:
    try:
        if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", s or ""):
            return False
        return all(0 <= int(p) <= 255 for p in s.split("."))
    except Exception:  # noqa: BLE001
        return False


def local_ip_for(ip: str) -> str:
    """取得本机用于访问目标 ip 的网卡地址。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((ip, 9))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:  # noqa: BLE001
        ips = local_ips()
        return ips[0] if ips else "127.0.0.1"


def guess_subnet() -> str:
    ip = local_ip_for("223.5.5.5")
    parts = ip.split(".")
    if len(parts) == 4 and not ip.startswith("127."):
        return ".".join(parts[:3]) + "."
    return ""


def _xml_escape(s: Any) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def _json_body(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _mime_for(name: str) -> str:
    return _MIME.get(os.path.splitext(name)[1].lower(), "application/octet-stream")


def _kind_for(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    if ext in _VIDEO_EXT:
        return "video"
    if ext in _AUDIO_EXT:
        return "audio"
    if ext in _IMAGE_EXT:
        return "image"
    return "video"


def _stable_uuid() -> str:
    try:
        return str(_uuid.uuid5(_uuid.NAMESPACE_DNS, "phonehost-media-server"))
    except Exception:  # noqa: BLE001
        return "phonehost-media-server-1"


# ------------------------------------------------------------------ 媒体库
class CastLibrary:
    """把若干本地目录扫描成 DLNA 虚拟目录树（根 → 视频/音频/图片 → 文件夹 → 文件）。"""

    def __init__(self, dirs: Optional[List[str]] = None):
        self.lock = threading.RLock()
        self.dirs: List[str] = []
        self.items: List[Dict[str, Any]] = []
        self.by_id: Dict[str, Dict[str, Any]] = {}
        self.scanned_at = 0.0
        self._seq = 0
        self.set_dirs(dirs or [])

    def set_dirs(self, dirs: List[str]) -> int:
        with self.lock:
            self.dirs = []
            seen = set()
            for d in dirs:
                if not d:
                    continue
                ap = os.path.abspath(os.path.expanduser(d))
                if ap in seen:
                    continue
                seen.add(ap)
                self.dirs.append(ap)
        return self.scan(force=True)

    def add_dir(self, d: str) -> int:
        with self.lock:
            return self.set_dirs(self.dirs + [d])

    def scan(self, force: bool = False) -> int:
        with self.lock:
            if not force and self.items and time.time() - self.scanned_at < 25.0:
                return len(self.items)
            items: List[Dict[str, Any]] = []
            by_id: Dict[str, Dict[str, Any]] = {}
            for d in list(self.dirs):
                if not os.path.isdir(d):
                    continue
                base = os.path.basename(os.path.normpath(d)) or d
                for root, dirs_, files in os.walk(d):
                    dirs_[:] = sorted(x for x in dirs_ if not x.startswith(".") and not x.startswith("$"))
                    rel = os.path.relpath(root, d)
                    folder = base if rel == "." else base + "/" + rel.replace(os.sep, "/")
                    for fn in sorted(files):
                        if fn.startswith("."):
                            continue
                        ext = os.path.splitext(fn)[1].lower()
                        if ext not in _VIDEO_EXT and ext not in _AUDIO_EXT and ext not in _IMAGE_EXT:
                            continue
                        full = os.path.join(root, fn)
                        try:
                            if not os.path.isfile(full):
                                continue
                            size = os.path.getsize(full)
                        except OSError:
                            continue
                        self._seq += 1
                        mid = f"m{self._seq}"
                        it = {"id": mid, "title": os.path.splitext(fn)[0], "filename": fn, "path": full,
                              "kind": _kind_for(fn), "mime": _mime_for(fn), "size": size, "folder": folder}
                        items.append(it)
                        by_id[mid] = it
            self.items = items
            self.by_id = by_id
            self.scanned_at = time.time()
            return len(items)

    def find(self, media_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            return self.by_id.get(media_id)

    def publish(self, path: str, title: str = "", kind: str = "",
                filename: str = "", mime: str = "") -> Dict[str, Any]:
        """把一个文件直接发布进媒体库（不要求它在已添加的目录里），返回条目。"""
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        with self.lock:
            for it in self.items:
                if it["path"] == path:
                    return it
            self._seq += 1
            mid = f"p{self._seq}"
            fn = filename or os.path.basename(path)
            if not os.path.splitext(fn)[1]:
                fn = fn + ".mp4"
            it = {"id": mid, "title": title or os.path.splitext(fn)[0], "filename": fn, "path": path,
                  "kind": kind or _kind_for(fn), "mime": mime or _mime_for(fn),
                  "size": os.path.getsize(path), "folder": "直接发布"}
            self.items.append(it)
            self.by_id[mid] = it
            return it

    def list_folder(self, kind: str, folder: str = "") -> List[Dict[str, Any]]:
        with self.lock:
            if kind not in ("video", "audio", "image"):
                return []
            return [it for it in self.items if it["kind"] == kind and (not folder or it["folder"] == folder)]

    def folders(self, kind: str) -> List[str]:
        with self.lock:
            seen: List[str] = []
            for it in self.items:
                if it["kind"] == kind and it["folder"] not in seen:
                    seen.append(it["folder"])
            return seen

    def folder_children(self, kind: str, folder: str) -> List[Tuple[str, int]]:
        """某文件夹下的直接子文件夹（含叶子文件夹，如「直接发布」）。"""
        with self.lock:
            out: List[Tuple[str, int]] = []
            seen = set()
            prefix = (folder + "/") if folder else ""
            for it in self.items:
                if it["kind"] != kind:
                    continue
                f = it["folder"]
                if folder:
                    if not f.startswith(prefix):
                        continue
                    rest = f[len(prefix):]
                else:
                    rest = f
                if not rest:
                    continue
                sub = (prefix + rest.split("/", 1)[0]) if folder else rest.split("/", 1)[0]
                if sub not in seen:
                    seen.add(sub)
                    out.append((sub, 0))
            return out


# ------------------------------------------------------------------ 视频直推（分块上传 + Range 拉流）
class InputStaging:
    """浏览器分块上传 → 本地临时文件，电视按 Range 流式拉取。"""

    def __init__(self, tmp_dir: str):
        self.tmp_dir = tmp_dir
        os.makedirs(tmp_dir, exist_ok=True)
        self.lock = threading.RLock()
        self.tracks: Dict[str, Dict[str, Any]] = {}

    def _track_path(self, gid: str) -> str:
        safe = re.sub(r"[^a-zA-Z0-9_\-]", "", gid)
        return os.path.join(self.tmp_dir, safe + ".bin")

    def open(self, name: str = "", size: int = 0, mime: str = "", grant_id: str = ""):
        with self.lock:
            # 清理旧已结束会话（超过 30 分钟）
            now = time.time()
            old = [k for k, v in self.tracks.items()
                   if now - (v.get("updated") or v.get("created") or 0) > 1800 and v.get("eof")]
            for k in old:
                p = self._track_path(k)
                try:
                    os.remove(p)
                except OSError:
                    pass
                self.tracks.pop(k, None)

            if grant_id and grant_id in self.tracks:
                t = self.tracks[grant_id]
                self.tracks[grant_id] = {"grantId": grant_id, "name": name or t.get("name") or "",
                                         "size": int(size or 0), "type": mime or t.get("type") or "",
                                         "created": t.get("created") or now, "updated": now,
                                         "eof": False, "dlna": False, "title": ""}
                # 重新选择文件：截断旧内容
                try:
                    open(self._track_path(grant_id), "wb").close()
                except OSError:
                    pass
                return self.tracks[grant_id]

            gid = _uuid.uuid4().hex[:16]
            t = {"grantId": gid, "name": name or "", "size": int(size or 0), "type": mime or "",
                 "created": now, "updated": now, "eof": False, "dlna": False, "title": ""}
            self.tracks[gid] = t
            try:
                open(self._track_path(gid), "wb").close()
            except OSError:
                pass
            return t

    def append(self, gid: str, offset: int, data: bytes) -> bool:
        with self.lock:
            t = self.tracks.get(gid)
            if t is None:
                return False
        p = self._track_path(gid)
        try:
            with open(p, "r+b" if os.path.exists(p) else "wb") as f:
                f.seek(max(0, int(offset)))
                f.write(data)
            with self.lock:
                t = self.tracks.get(gid)
                if t is not None:
                    t["updated"] = time.time()
            return True
        except OSError:
            return False

    def mark_eof(self, gid: str, size: int = 0) -> bool:
        with self.lock:
            t = self.tracks.get(gid)
            if t is None:
                return False
            t["eof"] = True
            t["updated"] = time.time()
            if size:
                t["size"] = max(int(t.get("size") or 0), int(size))
        return True

    def get(self, gid: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            return self.tracks.get(gid)

    def path_of(self, gid: str) -> str:
        return self._track_path(gid)


# ------------------------------------------------------------------ 媒体/控制 HTTP 服务
def _make_handler(srv: "CastServer"):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "PhoneHost/1.0 UPnP/1.0"

        def log_message(self, fmt, *args):  # noqa: A003
            pass

        def handle(self):
            # 电视/手机浏览器经常在服务端还在读请求时就断开连接 → 吞掉 WinError 10053/10054，别刷整段 traceback
            try:
                super().handle()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError):
                self.close_connection = True

        def handle_one_request(self):  # noqa: N802
            try:
                super().handle_one_request()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError):
                self.close_connection = True

        def finish(self):
            try:
                super().finish()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
                pass

        # ---------- 响应 ----------
        def _send(self, code: int, body: bytes = b"", ctype: str = "text/plain; charset=utf-8",
                  extra: Optional[Dict[str, str]] = None, head: bool = False):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body and not head:
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

        def _json(self, obj: Any, code: int = 200, head: bool = False):
            self._send(code, _json_body(obj), "application/json; charset=utf-8", head=head)

        def do_OPTIONS(self):  # noqa: N802
            self._send(200, b"", "text/plain", {"Allow": "GET, HEAD, POST, OPTIONS"})

        def do_HEAD(self):  # noqa: N802
            self._route(None, head=True)

        def do_GET(self):  # noqa: N802
            self._route(None, head=False)

        def do_POST(self):  # noqa: N802
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            data = self.rfile.read(length) if 0 < length <= 8 * 1024 * 1024 else b""
            self._route(data, head=False)

        def _route(self, body: Optional[bytes], head: bool):
            parsed = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(parsed.path or "/")
            qs = urllib.parse.parse_qs(parsed.query or "")
            try:
                if path in ("/", "/cast", "/cast/"):
                    return self._page(head)
                if path in ("/cast/dd.xml", "/cast/description.xml", "/description.xml"):
                    return self._send(200, srv.dd_xml().encode("utf-8"), "text/xml; charset=utf-8", head=head)
                if path in ("/cast/renderer.xml",):
                    return self._send(200, srv.renderer_xml().encode("utf-8"), "text/xml; charset=utf-8", head=head)
                if path.startswith("/cast/upnp/"):
                    return self._upnp(path, body, head)
                if path.startswith("/cast/video/"):
                    return self._video(path[len("/cast/video/"):], head)
                if path.startswith("/cast/dlna/"):
                    return self._dlna(path[len("/cast/dlna/"):], head)
                if path.startswith("/cast/file/"):
                    return self._file(path[len("/cast/file/"):], head)
                if path == "/cast/api/status":
                    return self._json(srv.public_status(), head=head)
                if path == "/cast/api/dirs":
                    return self._api_dirs(qs, head)
                if path == "/cast/api/media":
                    return self._api_media(qs, head)
                if path == "/cast/api/scan":
                    n = srv.library.scan(force=True)
                    return self._json({"ok": True, "count": n}, head=head)
                if path == "/cast/api/input":
                    return self._api_input(body, qs, head)
                if path == "/cast/api/play":
                    return self._api_play(body, head)
                if path == "/cast/api/ctl":
                    return self._api_ctl(body, head)
                if path == "/cast/api/devices":
                    if "scan" in qs:
                        srv.device_scan()
                    return self._json({"devices": srv.device_list()}, head=head)
                if path == "/cast/api/adb/connect":
                    return self._api_adb(body, "connect", head)
                if path == "/cast/api/adb/disconnect":
                    return self._api_adb(body, "disconnect", head)
                if path == "/cast/api/adb/apps":
                    serial = (qs.get("serial") or [""])[0]
                    return self._json({"apps": srv.adb_app_list(serial)}, head=head)
                if path == "/cast/api/adb/launch":
                    return self._api_adb(body, "launch", head)
                if path == "/cast/api/adb/key":
                    return self._api_adb(body, "key", head)
                if path == "/cast/api/adb/storage":
                    serial = str((qs.get("serial") or [""])[0])
                    return self._json(srv.adb_storage(serial), head=head)
                if path == "/cast/api/adb/uninstall":
                    return self._api_adb(body, "uninstall", head)
                if path == "/cast/api/adb/clearcache":
                    return self._api_adb(body, "clearcache", head)
                if path == "/cast/api/adb/cleardata":
                    return self._api_adb(body, "cleardata", head)
                if path == "/cast/api/adb/install":
                    return self._api_adb(body, "install", head)
                if path == "/cast/api/play/quiet":
                    return self._json({"ok": True}, head=head)
                return self._send(404, b"not found", head=head)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            except Exception as e:  # noqa: BLE001
                try:
                    self._send(500, f"error: {e}".encode("utf-8", "replace"), head=head)
                except Exception:  # noqa: BLE001
                    pass

        # ---------- 页面 ----------
        def _page(self, head: bool):
            html = _CAST_HTML.encode("utf-8")
            self._send(200, b"" if head else html, "text/html; charset=utf-8", head=head)

        # ---------- UPnP SOAP ----------
        def _upnp(self, path: str, body: Optional[bytes], head: bool):
            # /cast/upnp/<cd|cm>/<control|event|scpd.xml>
            parts = path[len("/cast/upnp/"):].split("/")
            if len(parts) < 2:
                return self._send(404, b"not found", head=head)
            svc, what = parts[0], parts[1]
            if what == "scpd.xml":
                return self._send(200, srv.scpd_xml(svc).encode("utf-8"), "text/xml; charset=utf-8", head=head)
            if what == "event":
                # 事件订阅：简单返回 200 + SID 即可（部分电视只要求能订阅成功）
                self.send_response(200)
                self.send_header("SID", "uuid:" + _stable_uuid())
                self.send_header("TIMEOUT", "Second-1800")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if what != "control":
                return self._send(404, b"not found", head=head)
            soap = ""
            try:
                soap = (body or b"").decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                soap = ""
            action = ""
            m = re.search(r"<u:([A-Za-z0-9_]+)", soap)
            if m:
                action = m.group(1)
            else:
                m = re.search(r":Body[^>]*>\s*<[^>]*:?([A-Za-z0-9_]+)", soap)
                if m:
                    action = m.group(1)
            ok, xml = srv.handle_soap(svc, action, soap)
            if ok:
                self._send(200, xml.encode("utf-8"), 'text/xml; charset="utf-8"', head=head)
            else:
                self._send(500, xml.encode("utf-8") if xml else b"", "text/xml; charset=utf-8", head=head)

        # ---------- 本地媒体文件（支持 Range） ----------
        def _parse_range(self, total: int) -> Tuple[int, int, bool]:
            rng = (self.headers.get("Range") or "").strip()
            if not rng:
                return 0, total - 1, False
            m = re.match(r"bytes=(\d*)-(\d*)$", rng)
            if not m:
                return 0, total - 1, False
            a, b = m.group(1), m.group(2)
            if a == "" and b:
                n = int(b)
                return max(0, total - n), total - 1, True
            start = int(a or 0)
            end = int(b) if b else total - 1
            return max(0, start), min(end, total - 1), True

        def _send_file(self, path: str, ctype: str, head: bool):
            try:
                total = os.path.getsize(path)
            except OSError:
                return self._send(404, b"missing", head=head)
            # 上传中的文件：size 未知时按有限流（非 Range）从当前位置往后读
            start, end, ranged = self._parse_range(total)
            if start > end or start >= total:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            length = end - start + 1
            code = 206 if ranged else 200
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if ranged:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if head:
                return
            self._copy_file(path, start, length)

        def _copy_file(self, path: str, start: int, length: int):
            sent = 0
            try:
                with open(path, "rb") as f:
                    f.seek(start)
                    while sent < length:
                        chunk = f.read(min(256 * 1024, length - sent))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        sent += len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        def _dlna(self, rest: str, head: bool):
            mid = rest.split("/", 1)[0]
            it = srv.library.find(mid)
            if it is None:
                return self._send(404, b"no such media", head=head)
            return self._send_file(it["path"], it["mime"], head)

        def _file(self, rest: str, head: bool):
            return self._dlna(rest, head)

        # ---------- 视频直推：流式 Range（边上传边拉取） ----------
        def _video(self, rest: str, head: bool):
            seg = rest.split("/", 1)
            gid = seg[0] if seg else ""
            tr = srv.staging.get(gid)
            if tr is None:
                return self._send(404, b"no such track", head=head)
            path = srv.staging.path_of(gid)
            try:
                if os.path.exists(path):
                    total = os.path.getsize(path)
                else:
                    total = 0
            except OSError:
                total = 0
            # 上传还没结束（大小未知）：不支持 Range，直接把已有内容发完，电视边播边缓冲
            if not tr.get("eof") and total <= 0:
                return self._send(404, b"empty", head=head)
            start, end, ranged = self._parse_range(total) if total > 0 else (0, -1, False)
            if total <= 0:
                return self._send(404, b"empty", head=head)
            if start > end or start >= total:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            length = end - start + 1
            code = 206 if ranged else 200
            self.send_response(code)
            self.send_header("Content-Type", tr.get("type") or _mime_for(tr.get("name") or "video.mp4"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if ranged:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if head:
                return
            self._copy_file(path, start, length)

        # ---------- API ----------
        def _body_json(self, body: Optional[bytes]) -> Dict[str, Any]:
            try:
                if body:
                    v = json.loads(body.decode("utf-8", "replace") or "{}")
                    if isinstance(v, dict):
                        return v
            except Exception:  # noqa: BLE001
                pass
            return {}

        def _api_dirs(self, qs, head: bool):
            if "add" in qs:
                d = (qs.get("add") or [""])[0].strip()
                n = srv.library.add_dir(d) if d else srv.library.scan()
                return self._json({"ok": True, "dirs": list(srv.library.dirs), "count": n}, head=head)
            if "remove" in qs:
                d = (qs.get("remove") or [""])[0].strip()
                with srv.library.lock:
                    dirs = [x for x in srv.library.dirs if x != d]
                n = srv.library.set_dirs(dirs)
                return self._json({"ok": True, "dirs": list(srv.library.dirs), "count": n}, head=head)
            if "rescan" in qs:
                srv.library.scan(force=True)
            return self._json({"dirs": list(srv.library.dirs), "count": len(srv.library.items)}, head=head)

        def _api_media(self, qs, head: bool):
            kind = (qs.get("kind") or ["video"])[0]
            folder = (qs.get("folder") or [""])[0]
            if "rescan" in qs:
                srv.library.scan(force=True)
            # folder 为空 = 根（只给顶层文件夹）；folder="*" = 全部媒体；其余 = 该文件夹下的条目
            if folder == "*":
                items = srv.library.list_folder(kind, "")
                subs = srv.library.folder_children(kind, "")
            elif folder == "":
                items = []
                subs = srv.library.folder_children(kind, "")
            else:
                items = srv.library.list_folder(kind, folder)
                subs = srv.library.folder_children(kind, folder)
            out = []
            for it in items:
                out.append({
                    "id": it["id"], "title": it["title"], "filename": it["filename"],
                    "kind": it["kind"], "mime": it["mime"], "size": it["size"], "folder": it["folder"],
                    "url": f"/cast/dlna/{it['id']}/{urllib.parse.quote(it['filename'])}",
                })
            return self._json({
                "kind": kind, "folder": folder,
                "folders": [{"path": p, "name": p.split("/")[-1]} for p, _ in subs],
                "items": out, "count": len(out),
            }, head=head)

        def _api_input(self, body: Optional[bytes], qs, head: bool):
            ct = (self.headers.get("Content-Type") or "").lower()
            if ct.startswith("application/octet-stream"):
                # 分块上传：X-Offset / X-Name / X-Total / X-Mime
                gid = (self.headers.get("X-Grant") or "").strip()
                try:
                    off = int(self.headers.get("X-Offset") or 0)
                except ValueError:
                    off = 0
                if not gid or body is None:
                    return self._json({"ok": False, "error": "缺少 grantId 或数据"}, code=400, head=head)
                ok = srv.staging.append(gid, off, body)
                return self._json({"ok": ok, "grantId": gid, "offset": off + len(body)}, head=head)
            msg = self._body_json(body)
            op = str(msg.get("op") or "")
            if op == "open":
                t = srv.staging.open(str(msg.get("name") or ""), int(msg.get("size") or 0),
                                     str(msg.get("type") or ""), str(msg.get("grantId") or ""))
                return self._json({"ok": True, "grantId": t["grantId"], "size": t["size"],
                                   "type": t["type"], "name": t["name"]}, head=head)
            if op == "eof":
                gid = str(msg.get("grantId") or "")
                srv.staging.mark_eof(gid, int(msg.get("size") or 0))
                return self._json({"ok": True}, head=head)
            if op == "publish":
                gid = str(msg.get("grantId") or "")
                tr = srv.staging.get(gid)
                if tr is None:
                    return self._json({"ok": False, "error": "先选择视频"}, code=404, head=head)
                path = srv.staging.path_of(gid)
                if not os.path.isfile(path):
                    return self._json({"ok": False, "error": "视频还没上传"}, code=404, head=head)
                it = srv.library.publish(path, str(msg.get("title") or tr.get("name") or "视频"),
                                         str(msg.get("kind") or "video"),
                                         filename=str(tr.get("name") or ""), mime=str(tr.get("type") or "video/mp4"))
                tr["dlna"] = True
                url = f"{srv._base}/cast/dlna/{it['id']}/{urllib.parse.quote(it['filename'])}"
                return self._json({"ok": True, "id": it["id"], "url": url, "title": it["title"]}, head=head)
            if op == "play":
                gid = str(msg.get("grantId") or "")
                tr = srv.staging.get(gid)
                if tr is None:
                    return self._json({"ok": False, "error": "先选择视频"}, code=404, head=head)
                path = srv.staging.path_of(gid)
                if not os.path.isfile(path):
                    return self._json({"ok": False, "error": "视频还没上传"}, code=404, head=head)
                it = srv.library.publish(path, str(msg.get("title") or tr.get("name") or "视频"),
                                         str(msg.get("kind") or "video"),
                                         filename=str(tr.get("name") or ""), mime=str(tr.get("type") or "video/mp4"))
                tr["dlna"] = True
                url = f"{srv._base}/cast/dlna/{it['id']}/{urllib.parse.quote(it['filename'])}"
                srv.apply_fill_config(msg.get("fill_mode"), msg.get("fill_enabled"))
                target = str(msg.get("device") or "").strip()
                it, note = srv.maybe_fit(it, target)
                url = f"{srv._base}/cast/dlna/{it['id']}/{urllib.parse.quote(it['filename'])}"
                res = srv.cast_file(it, target=target, fit=False, fit_note=note)
                res["url"] = url
                res["title"] = it["title"]
                if note:
                    res["fit"] = note
                return self._json(res, head=head)
            if op == "stop":
                srv.report_stop()
                return self._json({"ok": True}, head=head)
            return self._json({"ok": False, "error": f"未知 op: {op}"}, code=400, head=head)

        def _api_play(self, body: Optional[bytes], head: bool):
            msg = self._body_json(body)
            srv.apply_fill_config(msg.get("fill_mode"), msg.get("fill_enabled"))
            mid = str(msg.get("id") or "").strip()
            it = srv.library.find(mid)
            if it is None:
                return self._json({"ok": False, "error": "媒体库里没有这个文件"}, code=404, head=head)
            target = str(msg.get("device") or "").strip()
            it, note = srv.maybe_fit(it, target)
            res = srv.cast_file(it, target=target, fit=False, fit_note=note)
            res["title"] = it.get("title") or it["filename"]
            if note:
                res["fit"] = note
            res["fill_mode"] = srv.fill_mode
            res["fill_enabled"] = srv.fill_enabled
            return self._json(res, head=head)

        def _api_ctl(self, body: Optional[bytes], head: bool):
            msg = self._body_json(body)
            res = srv.cast_control(str(msg.get("action") or ""), msg.get("value"),
                                   target=str(msg.get("device") or "").strip())
            return self._json(res, head=head)

        def _api_adb(self, body: Optional[bytes], what: str, head: bool):
            msg = self._body_json(body)
            if what == "connect":
                ok, text = srv.adb_connect(str(msg.get("address") or ""))
                return self._json({"ok": ok, "text": text}, head=head)
            if what == "disconnect":
                rc, out, err = srv.adb_disconnect(str(msg.get("address") or ""))
                return self._json({"ok": rc == 0, "text": (out + err).strip()}, head=head)
            serial = str(msg.get("serial") or "")
            if what == "launch":
                ok, err = srv.adb_launch(serial, str(msg.get("pkg") or ""))
                return self._json({"ok": ok, "error": err}, head=head)
            if what == "key":
                ok, err = srv.adb_key(serial, str(msg.get("key") or ""))
                return self._json({"ok": ok, "error": err}, head=head)
            if what == "uninstall":
                ok, err = srv.adb_uninstall(serial, str(msg.get("pkg") or ""))
                return self._json({"ok": ok, "error": err, "pkg": str(msg.get("pkg") or "")}, head=head)
            if what == "clearcache":
                if "all" in msg and not msg.get("pkg"):
                    return self._json(srv.adb_trim_all_caches(serial), head=head)
                return self._json(srv.adb_clear_cache(serial, str(msg.get("pkg") or "")), head=head)
            if what == "cleardata":
                return self._json(srv.adb_clear_data(serial, str(msg.get("pkg") or "")), head=head)
            if what == "install":
                gid = str(msg.get("grantId") or "")
                if gid:
                    return self._json(srv.adb_install_staged(serial, gid), head=head)
                return self._json(srv.adb_install(serial, str(msg.get("path") or "")), head=head)
            return self._json({"ok": False, "error": "未知操作"}, code=400, head=head)

    return Handler


# ------------------------------------------------------------------ CastServer
class CastServer:
    """DLNA MediaServer + 投屏控制页 + adb 电视控制。"""

    def __init__(self, name: str = _APP_TITLE, port: int = CAST_PORT,
                 on_log: Optional[Callable[[str], None]] = None,
                 on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
                 on_device: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
                 on_state: Optional[Callable[[str], None]] = None):
        self.name = name or _APP_TITLE
        self.port = int(port)
        self.on_log = on_log
        self.on_progress = on_progress
        self.on_device = on_device
        self.on_state = on_state
        self.library = CastLibrary()
        self.staging = InputStaging(os.path.join(
            os.environ.get("TEMP") or os.environ.get("TMP") or ".", "phonehost_cast"))

        self._lock = threading.RLock()
        self._sock: Optional[socket.socket] = None
        self._http: Optional[ThreadingHTTPServer] = None
        self._threads: List[threading.Thread] = []
        self._stop = threading.Event()
        self._ssdp_v6: Optional[socket.socket] = None
        self.running = False
        self.uuid = "uuid:" + _stable_uuid()
        self.ip = local_ip_for("223.5.5.5")
        self._base = f"http://{self.ip}:{self.port}"

        self._session: Optional[Dict[str, Any]] = None
        self._session_lock = threading.RLock()
        self._devices: Dict[str, Dict[str, Any]] = {}
        self._devices_at = 0.0
        self._adb = Adb()
        self._adb_ready = threading.Event()
        self._adb_ready.set()
        self._self_pkg = "com.phonehost.remote"
        self.fill_mode = "crop"        # 电视全屏适配模式：crop(裁剪铺满) / blur(模糊背景) / stretch(拉伸) / off(关闭)
        self.fill_enabled = True

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        if self.running:
            return True
        self._stop.clear()
        try:
            # 绑定 0.0.0.0：局域网电视用 self.ip 访问；本机反代（127.0.0.1:8654）也能连通
            self._http = ThreadingHTTPServer(("", self.port), _make_handler(self))
            self._http.daemon_threads = True
        except OSError as e:
            self._emit(f"## 电视投屏服务启动失败：端口 {self.port} 不可用（{e}）")
            return False
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_REUSEPORT", socket.SO_REUSEADDR), 1)
            except Exception:  # noqa: BLE001
                pass
            s.bind(("", SSDP_PORT))
            mreq = socket.inet_aton(SSDP_ADDR) + socket.inet_aton("0.0.0.0")
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            try:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.ip))
            except Exception:  # noqa: BLE001
                pass
            s.settimeout(0.3)
            self._sock = s
        except OSError:
            # 1900 已被其它 DLNA 服务占用：只能做搜索方，不能作为被电视发现的媒体服务器
            self._sock = None
            self._emit("## 提示：SSDP 1900 端口被占用（可能有其它投屏软件在跑），电视可能搜不到本机媒体库；直推 / adb 遥控仍可用")
        self.running = True
        for fn, nm in ((self._http_loop, "cast-http"), (self._ssdp_loop, "cast-ssdp"),
                       (self._probe_loop, "cast-probe")):
            t = threading.Thread(target=fn, name=nm, daemon=True)
            t.start()
            self._threads.append(t)
        self._emit(f"## 电视投屏服务已启动：{self._base}/cast")
        if self.on_state:
            try:
                self.on_state("on")
            except Exception:  # noqa: BLE001
                pass
        return True

    def stop(self) -> None:
        if not self.running:
            return
        self._stop.set()
        try:
            if self._sock is not None:
                try:
                    # 发 ssdp:byebye
                    self._send_notify("ssdp:byebye")
                except Exception:  # noqa: BLE001
                    pass
        finally:
            try:
                if self._http is not None:
                    self._http.shutdown()
                    self._http.server_close()
            except Exception:  # noqa: BLE001
                pass
            self._http = None
            try:
                if self._sock is not None:
                    self._sock.close()
            except Exception:  # noqa: BLE001
                pass
            self._sock = None
            self.running = False
            self._emit("## 电视投屏服务已停止")
            if self.on_state:
                try:
                    self.on_state("off")
                except Exception:  # noqa: BLE001
                    pass

    def _emit(self, text: str) -> None:
        if self.on_log:
            try:
                self.on_log(text)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 线程
    def _http_loop(self):
        try:
            if self._http is not None:
                self._http.serve_forever(poll_interval=0.3)
        except Exception:  # noqa: BLE001
            pass

    def _ssdp_loop(self):
        last_adv = 0.0
        while not self._stop.is_set():
            try:
                if time.time() - last_adv > 2.0:
                    last_adv = time.time()
                    if self._sock is not None:
                        self._send_notify("ssdp:alive")
                self._pump_ssdp()
            except Exception:  # noqa: BLE001
                time.sleep(0.05)

    def _pump_ssdp(self) -> None:
        s = self._sock
        if s is None:
            time.sleep(0.2)
            return
        try:
            data, addr = s.recvfrom(4096)
        except socket.timeout:
            return
        except OSError:
            return
        if not data:
            return
        text = data.decode("utf-8", "replace")
        head = text.split("\r\n\r\n", 1)[0]
        lines = head.split("\r\n")
        if not lines:
            return
        first = lines[0].upper()
        if first.startswith("NOTIFY"):
            self._on_notify(lines, addr[0])
        elif first.startswith("M-SEARCH"):
            if "ssdp:discover" in text.lower():
                self._answer_search(addr, head)

    # ---------- SSDP ----------
    def _st_list(self) -> List[str]:
        return [
            "upnp:rootdevice",
            self.uuid,
            _DEVICE_TYPE_MEDIA_SERVER,
            _SERVICE_CONTENT_DIRECTORY,
            _SERVICE_CONNECTION_MANAGER,
        ]

    def _send_notify(self, nts: str) -> None:
        s = self._sock
        if s is None:
            return
        for st in self._st_list():
            msg = (
                "NOTIFY * HTTP/1.1\r\n"
                f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
                f"NT: {st}\r\n"
                f"NTS: {nts}\r\n"
                f"USN: {self.uuid}::{st}\r\n"
                f"LOCATION: {self._base}/cast/dd.xml\r\n"
                "CACHE-CONTROL: max-age=1800\r\n"
                "SERVER: Windows/10 UPnP/1.0 PhoneHost/1.0\r\n"
                f"BOOTID.UPNP.ORG: {int(time.time()) & 0x7FFFFFFF}\r\n"
                "\r\n"
            )
            try:
                s.sendto(msg.encode("utf-8"), (SSDP_ADDR, SSDP_PORT))
            except Exception:  # noqa: BLE001
                pass

    def _answer_search(self, addr, head: str) -> None:
        st = ""
        for line in head.split("\r\n")[1:]:
            if line.lower().startswith("st:"):
                st = line.split(":", 1)[1].strip()
                break
        s = self._sock
        if s is None:
            return
        for stx in self._st_list():
            if st != "ssdp:all" and st != stx:
                continue
            msg = (
                "HTTP/1.1 200 OK\r\n"
                "CACHE-CONTROL: max-age=1800\r\n"
                "EXT:\r\n"
                f"LOCATION: {self._base}/cast/dd.xml\r\n"
                "SERVER: Windows/10 UPnP/1.0 PhoneHost/1.0\r\n"
                f"ST: {stx}\r\n"
                f"USN: {self.uuid}::{stx}\r\n"
                "BOOTID.UPNP.ORG: 1\r\n"
                "CONTENT-LENGTH: 0\r\n"
                "\r\n"
            )
            try:
                s.sendto(msg.encode("utf-8"), addr)
            except Exception:  # noqa: BLE001
                pass

    def _on_notify(self, lines: List[str], ip: str) -> None:
        if not _is_ip(ip) or ip == self.ip:
            return
        nt = ""
        for line in lines[1:]:
            if line.lower().startswith("nt:"):
                nt = line.split(":", 1)[1].strip().lower()
        if "mediarenderer" in nt or "mediaserver" in nt or "airplay" in nt:
            self._remember_device(ip, kind=("renderer" if "renderer" in nt else ("airplay" if "airplay" in nt else "server")),
                                  name="", st=[nt])

    def _remember_device(self, ip: str, kind: str = "", name: str = "", st: Optional[List[str]] = None,
                         location: str = "", model: str = ""):
        if not _is_ip(ip) or ip == self.ip:
            return
        with self._lock:
            rec = self._devices.setdefault(ip, {"ip": ip, "name": "", "kind": "", "st": [],
                                                "location": "", "model": "", "last": 0.0, "ports": []})
            rec["last"] = time.time()
            if kind:
                # kind 升级：同一台设备可能先被 ssdp:all 记成 dlna，再被 MediaRenderer:1 记成 renderer
                rank = {"dlna": 1, "airplay": 2, "server": 2, "renderer": 3}
                if rank.get(kind, 0) > rank.get(rec.get("kind") or "", 0):
                    rec["kind"] = kind
            if name:
                rec["name"] = name
            if location:
                rec["location"] = location
            if model:
                rec["model"] = model
            for x in (st or []):
                if x and x not in rec["st"]:
                    rec["st"].append(x)

    # ---------- 发现电视（SSDP 搜索 + 描述抓取） ----------
    def device_scan(self, timeout: float = 1.6) -> List[Dict[str, Any]]:
        msg_tpl = ("M-SEARCH * HTTP/1.1\r\n"
                   f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
                   'MAN: "ssdp:discover"\r\n'
                   "MX: 2\r\n"
                   "ST: {st}\r\n\r\n")
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.settimeout(0.35)
        except Exception:  # noqa: BLE001
            return self.device_list()
        try:
            for st in ("urn:schemas-upnp-org:device:MediaRenderer:1",
                       "urn:schemas-upnp-org:device:MediaServer:1",
                       "ssdp:all"):
                for target in self._search_targets():
                    try:
                        s.sendto(msg_tpl.format(st=st).encode("utf-8"), (target, SSDP_PORT))
                    except Exception:  # noqa: BLE001
                        pass
            end = time.time() + timeout
            seen_loc: Set = set()
            while time.time() < end:
                try:
                    data, addr = s.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                text = data.decode("utf-8", "replace")
                loc = ""
                stx = ""
                for line in text.split("\r\n")[1:]:
                    low = line.lower()
                    if low.startswith("location:"):
                        loc = line.split(":", 1)[1].strip()
                    elif low.startswith("st:"):
                        stx = line.split(":", 1)[1].strip().lower()
                ip = addr[0]
                if not _is_ip(ip) or ip == self.ip:
                    continue
                kind = "renderer" if "renderer" in stx else ("server" if "server" in stx else "dlna")
                self._remember_device(ip, kind=kind, st=[stx], location=loc)
                if loc and (ip, loc) not in seen_loc:
                    seen_loc.add((ip, loc))
                    self._fetch_device_desc(ip, loc)
        finally:
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass
        self._devices_at = time.time()
        devs = self.device_list()
        if self.on_device:
            try:
                self.on_device(devs)
            except Exception:  # noqa: BLE001
                pass
        return devs

    def _search_targets(self) -> List[str]:
        out = [SSDP_ADDR]
        net = guess_subnet()
        if net:
            out.insert(0, net + "255")
        return out

    def _fetch_device_desc(self, ip: str, location: str) -> None:
        try:
            u = urllib.parse.urlsplit(location)
            if u.scheme not in ("http",):
                return
            req = urllib.request.Request(location, headers={"User-Agent": "PhoneHost/1.0"})
            with urllib.request.urlopen(req, timeout=1.2) as r:
                data = r.read(65536)
            text = data.decode("utf-8", "replace")
            root = ET.fromstring(text)
            ns = ""
            tag = root.tag
            if tag.startswith("{"):
                ns = tag[1:tag.index("}")]
            def txt(p: str) -> str:
                el = root.find((".//" + (("{" + ns + "}") if ns else "") + p))
                return (el.text or "").strip() if el is not None else ""
            name = txt("device/friendlyName") or txt("friendlyName")
            model = txt("device/modelName") or txt("modelName")
            if name:
                self._remember_device(ip, name=name, model=model, location=location)
                self._lock.acquire()
                try:
                    self._devices[ip]["desc"] = {"name": name, "model": model}
                finally:
                    self._lock.release()
        except Exception:  # noqa: BLE001
            pass

    def _probe_loop(self):
        n = 0
        while not self._stop.is_set():
            try:
                if n % 2 == 0:
                    self.device_scan(timeout=1.4)
                n += 1
            except Exception:  # noqa: BLE001
                pass
            self._stop.wait(20.0)

    def device_list(self) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            out = []
            for ip, rec in self._devices.items():
                if now - rec.get("last", 0) > 300:
                    continue
                out.append({
                    "id": ip, "ip": ip, "name": rec.get("name") or ip,
                    "kind": rec.get("kind") or "dlna",
                    "st": list(rec.get("st") or []),
                    "location": rec.get("location") or "",
                    "model": rec.get("model") or "",
                    "desc": rec.get("desc") or {},
                })
            out.sort(key=lambda x: (0 if x["kind"] == "renderer" else 1, x["name"]))
            return out

    # ---------- 描述 / SCPD / SOAP ----------
    def dd_xml(self) -> str:
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<root xmlns="urn:schemas-upnp-org:device-1-0">\n'
            '  <specVersion><major>1</major><minor>0</minor></specVersion>\n'
            '  <device>\n'
            f'    <deviceType>{_DEVICE_TYPE_MEDIA_SERVER}</deviceType>\n'
            '    <friendlyName>' + _xml_escape(self.name) + '</friendlyName>\n'
            '    <manufacturer>PhoneHost</manufacturer>\n'
            '    <manufacturerURL>https://github.com/Jack-zhj/PhoneHost-</manufacturerURL>\n'
            '    <modelDescription>PhoneHost 电视投屏媒体服务器</modelDescription>\n'
            '    <modelName>PhoneHost MediaServer</modelName>\n'
            '    <modelNumber>1.0</modelNumber>\n'
            f'    <UDN>{self.uuid}</UDN>\n'
            '    <serviceList>\n'
            '      <service>\n'
            f'        <serviceType>{_SERVICE_CONTENT_DIRECTORY}</serviceType>\n'
            '        <serviceId>urn:upnp-org:serviceId:ContentDirectory</serviceId>\n'
            '        <controlURL>/cast/upnp/cd/control</controlURL>\n'
            '        <eventSubURL>/cast/upnp/cd/event</eventSubURL>\n'
            '        <SCPDURL>/cast/upnp/cd/scpd.xml</SCPDURL>\n'
            '      </service>\n'
            '      <service>\n'
            f'        <serviceType>{_SERVICE_CONNECTION_MANAGER}</serviceType>\n'
            '        <serviceId>urn:upnp-org:serviceId:ConnectionManager</serviceId>\n'
            '        <controlURL>/cast/upnp/cm/control</controlURL>\n'
            '        <eventSubURL>/cast/upnp/cm/event</eventSubURL>\n'
            '        <SCPDURL>/cast/upnp/cm/scpd.xml</SCPDURL>\n'
            '      </service>\n'
            '    </serviceList>\n'
            '  </device>\n'
            '</root>\n'
        )

    def renderer_xml(self) -> str:
        # 本机不作为渲染器接收画面（渲染职责在电视），保留空壳避免老电视探测报错
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<root xmlns="urn:schemas-upnp-org:device-1-0">\n'
            '  <specVersion><major>1</major><minor>0</minor></specVersion>\n'
            '  <device>\n'
            f'    <deviceType>{_DEVICE_TYPE_MEDIA_RENDERER}</deviceType>\n'
            '    <friendlyName>' + _xml_escape(self.name) + '</friendlyName>\n'
            '    <manufacturer>PhoneHost</manufacturer>\n'
            '    <modelName>PhoneHost MediaRenderer</modelName>\n'
            f'    <UDN>{self.uuid}</UDN>\n'
            '  </device>\n'
            '</root>\n'
        )

    def scpd_xml(self, svc: str) -> str:
        if svc == "cm":
            return (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<scpd xmlns="urn:schemas-upnp-org:service-1-0">\n'
                '  <specVersion><major>1</major><minor>0</minor></specVersion>\n'
                '  <actionList><action><name>GetProtocolInfo</name>'
                '<argumentList><argument><name>Source</name><direction>out</direction>'
                '<relatedStateVariable>SourceProtocolInfo</relatedStateVariable></argument>'
                '<argument><name>Sink</name><direction>out</direction>'
                '<relatedStateVariable>SinkProtocolInfo</relatedStateVariable></argument></argumentList>'
                '</action></actionList>\n'
                '  <serviceStateTable>'
                '<stateVariable sendEvents="no"><name>SourceProtocolInfo</name><dataType>string</dataType></stateVariable>'
                '<stateVariable sendEvents="no"><name>SinkProtocolInfo</name><dataType>string</dataType></stateVariable>'
                '</serviceStateTable>\n'
                '</scpd>\n'
            )
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<scpd xmlns="urn:schemas-upnp-org:service-1-0">\n'
            '  <specVersion><major>1</major><minor>0</minor></specVersion>\n'
            '  <actionList>\n'
            '    <action><name>Browse</name><argumentList>'
            '<argument><name>ObjectID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_ObjectID</relatedStateVariable></argument>'
            '<argument><name>BrowseFlag</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_BrowseFlag</relatedStateVariable></argument>'
            '<argument><name>Filter</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Filter</relatedStateVariable></argument>'
            '<argument><name>StartingIndex</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Index</relatedStateVariable></argument>'
            '<argument><name>RequestedCount</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>'
            '<argument><name>SortCriteria</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_SortCriteria</relatedStateVariable></argument>'
            '<argument><name>Result</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Result</relatedStateVariable></argument>'
            '<argument><name>NumberReturned</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>'
            '<argument><name>TotalMatches</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>'
            '<argument><name>UpdateID</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_UpdateID</relatedStateVariable></argument>'
            '</argumentList></action>\n'
            '    <action><name>GetSearchCapabilities</name><argumentList>'
            '<argument><name>SearchCaps</name><direction>out</direction><relatedStateVariable>SearchCapabilities</relatedStateVariable></argument>'
            '</argumentList></action>\n'
            '    <action><name>GetSortCapabilities</name><argumentList>'
            '<argument><name>SortCaps</name><direction>out</direction><relatedStateVariable>SortCapabilities</relatedStateVariable></argument>'
            '</argumentList></action>\n'
            '    <action><name>GetSystemUpdateID</name><argumentList>'
            '<argument><name>Id</name><direction>out</direction><relatedStateVariable>SystemUpdateID</relatedStateVariable></argument>'
            '</argumentList></action>\n'
            '  </actionList>\n'
            '  <serviceStateTable>\n'
            '    <stateVariable sendEvents="yes"><name>SystemUpdateID</name><dataType>ui4</dataType><defaultValue>0</defaultValue></stateVariable>\n'
            '    <stateVariable sendEvents="no"><name>SearchCapabilities</name><dataType>string</dataType></stateVariable>\n'
            '    <stateVariable sendEvents="no"><name>SortCapabilities</name><dataType>string</dataType></stateVariable>\n'
            '    <stateVariable sendEvents="no"><name>A_ARG_TYPE_ObjectID</name><dataType>string</dataType></stateVariable>\n'
            '    <stateVariable sendEvents="no"><name>A_ARG_TYPE_BrowseFlag</name><dataType>string</dataType><allowedValueList><allowedValue>BrowseMetadata</allowedValue><allowedValue>BrowseDirectChildren</allowedValue></allowedValueList></stateVariable>\n'
            '    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Filter</name><dataType>string</dataType></stateVariable>\n'
            '    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Index</name><dataType>ui4</dataType></stateVariable>\n'
            '    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Count</name><dataType>ui4</dataType></stateVariable>\n'
            '    <stateVariable sendEvents="no"><name>A_ARG_TYPE_SortCriteria</name><dataType>string</dataType></stateVariable>\n'
            '    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Result</name><dataType>string</dataType></stateVariable>\n'
            '    <stateVariable sendEvents="no"><name>A_ARG_TYPE_UpdateID</name><dataType>ui4</dataType></stateVariable>\n'
            '  </serviceStateTable>\n'
            '</scpd>\n'
        )

    def handle_soap(self, svc: str, action: str, soap: str) -> Tuple[bool, str]:
        args = _soap_args(soap)
        if svc == "cm":
            if action == "GetProtocolInfo":
                return True, _soap_resp("GetProtocolInfo", {
                    "Source": "http-get:*:video/mp4:*,http-get:*:video/x-matroska:*,"
                              "http-get:*:video/webm:*,http-get:*:audio/mpeg:*,"
                              "http-get:*:image/jpeg:*",
                    "Sink": ""})
            return False, _soap_fault("401", "Unknown action")
        if svc == "cd":
            if action == "Browse":
                self.library.scan()
                obj_id = (args.get("ObjectID") or "0").strip()
                flag = (args.get("BrowseFlag") or "BrowseDirectChildren").strip()
                return True, self._cd_browse(obj_id, flag)
            if action == "GetSearchCapabilities":
                return True, _soap_resp("GetSearchCapabilities", {"SearchCaps": ""})
            if action == "GetSortCapabilities":
                return True, _soap_resp("GetSortCapabilities", {"SortCaps": ""})
            if action == "GetSystemUpdateID":
                return True, _soap_resp("GetSystemUpdateID", {"Id": "1"})
            return False, _soap_fault("401", "Unknown action")
        return False, _soap_fault("401", "Unknown service")

    def _cd_browse(self, obj_id: str, flag: str) -> str:
        xml, total = self._cd_didl(obj_id)
        return _soap_resp("Browse", {
            "Result": xml, "NumberReturned": str(total), "TotalMatches": str(total), "UpdateID": "1"})

    def _cd_didl(self, obj_id: str) -> Tuple[str, int]:
        lib = self.library
        if obj_id == "0":
            kids = [("2", "视频"), ("3", "音频"), ("4", "图片")]
            inner = "".join(
                f'<container id="{cid}" parentID="0" restricted="1" searchable="1">'
                f'<dc:title>{_xml_escape(t)}</dc:title>'
                '<upnp:class>object.container.storageFolder</upnp:class></container>'
                for cid, t in kids)
            return self._wrap_didl(inner), len(kids)
        if obj_id in ("2", "3", "4"):
            kind = {"2": "video", "3": "audio", "4": "image"}[obj_id]
            inner, n = self._didl_folder(kind, "", obj_id)
            return self._wrap_didl(inner), n
        if obj_id.startswith("k:"):
            # k:<kind>:<folder>
            rest = obj_id[2:]
            k, _, folder = rest.partition(":")
            if k in ("video", "audio", "image"):
                inner, n = self._didl_folder(k, folder, "2" if k == "video" else ("3" if k == "audio" else "4"))
                return self._wrap_didl(inner), n
        return self._wrap_didl(""), 0

    def _didl_folder(self, kind: str, folder: str, parent: str) -> Tuple[str, int]:
        lib = self.library
        parts: List[str] = []
        n = 0
        for sub, _ in lib.folder_children(kind, folder):
            parts.append(
                f'<container id="k:{kind}:{_xml_escape(sub)}" parentID="{parent}" restricted="1" searchable="1">'
                f'<dc:title>{_xml_escape(sub.split("/")[-1])}</dc:title>'
                '<upnp:class>object.container.storageFolder</upnp:class></container>')
            n += 1
        for it in lib.list_folder(kind, folder):
            rid = it["id"]
            url = f"{self._base}/cast/dlna/{rid}/{urllib.parse.quote(it['filename'])}"
            cls = ("object.item.videoItem" if kind == "video" else
                   ("object.item.audioItem.musicTrack" if kind == "audio" else "object.item.imageItem.photo"))
            parts.append(
                f'<item id="{rid}" parentID="{parent}" restricted="1">'
                f'<dc:title>{_xml_escape(it["title"])}</dc:title>'
                f'<upnp:class>{cls}</upnp:class>'
                f'<res protocolInfo="http-get:*:{it["mime"]}:*" size="{it["size"]}">{_xml_escape(url)}</res>'
                '</item>')
            n += 1
        return "".join(parts), n

    @staticmethod
    def _wrap_didl(inner: str) -> str:
        return ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" '
                'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
                + inner + '</DIDL-Lite>')

    # ------------------------------------------------------------------ 直推：给电视发播放指令（UPnP）
    def _pick_renderer(self, target: str = "") -> Optional[Dict[str, Any]]:
        devs = self.device_list()
        if target:
            for d in devs:
                if d["ip"] == target or d["name"] == target:
                    return d
            return None
        for d in devs:
            if d["kind"] == "renderer":
                return d
        return None

    def _avt_control_url(self, dev: Dict[str, Any]) -> str:
        """从设备描述里拿到 AVTransport 的 controlURL；拿不到就用渲染器默认端口 49152。"""
        base = ""
        try:
            u = urllib.parse.urlsplit(dev.get("location") or "")
            if u.scheme and u.netloc:
                base = f"{u.scheme}://{u.netloc}"
        except Exception:  # noqa: BLE001
            base = ""
        if not base:
            base = f"http://{dev['ip']}:49152"
        return base.rstrip("/") + "/AVTransport/control"

    def _resolve_renderer_services(self, dev: Dict[str, Any]) -> Dict[str, Any]:
        """读渲染器设备描述，解析 AVTransport / RenderingControl 的 controlURL 与其 SCPD 动作。"""
        out: Dict[str, Any] = {"avt": "", "rc": "", "actions": {}, "base": ""}
        loc = dev.get("location") or ""
        if not loc:
            # device_list() 早期版本没带 location：按 IP 回查内部记录
            with self._lock:
                rec = self._devices.get(dev.get("ip") or "")
                loc = (rec or {}).get("location") or ""
        if not loc:
            return out
        try:
            req = urllib.request.Request(loc, headers={"User-Agent": "PhoneHost/1.0"})
            with urllib.request.urlopen(req, timeout=2.0) as r:
                text = r.read(131072).decode("utf-8", "replace")
            root = ET.fromstring(text)
            u = urllib.parse.urlsplit(loc)
            base = f"{u.scheme}://{u.netloc}"
            out["base"] = base
            for svc in root.iter():
                if svc.tag.split("}")[-1] != "service":
                    continue
                stype = ""
                curl = ""
                for ch in svc:
                    ct = ch.tag.split("}")[-1]
                    if ct == "serviceType":
                        stype = (ch.text or "")
                    elif ct == "controlURL":
                        curl = (ch.text or "").strip()
                if not curl:
                    continue
                full = urllib.parse.urljoin(base + "/", curl)
                if "AVTransport" in stype:
                    out["avt"] = full
                elif "RenderingControl" in stype:
                    out["rc"] = full
            # 读 AVTransport SCPD，看看支持哪些动作（老设备可能没有 Seek/Next）
            spd = ""
            for svc in root.iter():
                if svc.tag.split("}")[-1] != "service":
                    continue
                stype = scpd = ""
                for ch in svc:
                    ct = ch.tag.split("}")[-1]
                    if ct == "serviceType":
                        stype = (ch.text or "")
                    elif ct == "SCPDURL":
                        scpd = (ch.text or "").strip()
                if "AVTransport" in stype and scpd:
                    try:
                        su = urllib.parse.urljoin(base + "/", scpd)
                        with urllib.request.urlopen(urllib.request.Request(su, headers={"User-Agent": "PhoneHost/1.0"}), timeout=1.5) as rr:
                            st = rr.read(131072).decode("utf-8", "replace")
                        acts = set(re.findall(r"<name>\s*([A-Za-z0-9_]+)\s*</name>", st))
                        out["actions"] = acts
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        return out

    def _dial_probe(self, ip: str) -> List[Dict[str, Any]]:
        """探测电视的 DIAL（Cast）服务：GET http://ip:8008/ssdp/device-desc.xml / http://ip:8008/apps。"""
        out: List[Dict[str, Any]] = []
        for port in (8008, 8009):
            try:
                req = urllib.request.Request(f"http://{ip}:{port}/ssdp/device-desc.xml", headers={"User-Agent": "PhoneHost/1.0"})
                with urllib.request.urlopen(req, timeout=1.0) as r:
                    text = r.read(32768).decode("utf-8", "replace")
                root = ET.fromstring(text)
                apps = []
                for el in root.iter():
                    if el.tag.split("}")[-1] in ("application", "app"):
                        nm = ""
                        for ch in el:
                            if ch.tag.split("}")[-1] == "name":
                                nm = (ch.text or "").strip()
                        if nm:
                            apps.append(nm)
                if apps:
                    out.append({"port": port, "apps": apps, "desc": text[:400]})
            except Exception:  # noqa: BLE001
                continue
        return out

    def _dial_cast(self, ip: str, url: str, title: str) -> Dict[str, Any]:
        """DIAL 投屏：优先选 YouTube 类应用（可接受 v= 视频地址），其实质是把浏览器/播放器 App 打开到该 URL。"""
        probes = []
        try:
            probes = self._dial_probe(ip)
        except Exception:  # noqa: BLE001
            probes = []
        if not probes:
            return {"ok": False, "error": "无 DIAL 服务"}
        prefer = ("YouTube", "PlayMovies", "YouTubeTV", "OrangeCinema", "TVPlayer", "DMP")
        for pr in probes:
            apps = pr.get("apps") or []
            chosen = ""
            for want in prefer:
                for a in apps:
                    if want.lower() in a.lower():
                        chosen = a
                        break
                if chosen:
                    break
            if not chosen and apps:
                chosen = apps[0]
            if not chosen:
                continue
            try:
                body = urllib.parse.urlencode({"v": url}).encode("utf-8")
                payload = (
                    f'<?xml version="1.0" encoding="UTF-8"?>'
                    f'<service xmlns="urn:dial-multiscreen-org:schemas:dial"><name>{chosen}</name>'
                    f'<options allowStop="true"/><launch xmlns="urn:dial-multiscreen-org:schemas:dial">'
                    f'<name>{chosen}</name><parameters>{urllib.parse.quote(url, safe="")}</parameters>'
                    f'</launch></service>'
                ).encode("utf-8")
                req = urllib.request.Request(f"http://{ip}:{pr['port']}/apps/{urllib.parse.quote(chosen)}",
                                             data=payload, method="POST",
                                             headers={"Content-Type": "application/xml; charset=utf-8",
                                                      "User-Agent": "PhoneHost/1.0"})
                with urllib.request.urlopen(req, timeout=2.0) as r:
                    code = r.status
                    r.read(2048)
                if code in (200, 201, 202, 204):
                    return {"ok": True, "app": chosen, "port": pr["port"]}
            except urllib.error.HTTPError as e:
                # 405/400 等：DIAL 的 YouTube 可能要求 v= URL 直接作为 body
                try:
                    req = urllib.request.Request(
                        f"http://{ip}:{pr['port']}/apps/{urllib.parse.quote(chosen)}",
                        data=urllib.parse.urlencode({"v": url}).encode(), method="POST",
                        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "PhoneHost/1.0"})
                    with urllib.request.urlopen(req, timeout=2.0) as r2:
                        if r2.status in (200, 201, 202, 204):
                            return {"ok": True, "app": chosen, "port": pr["port"]}
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                continue
        return {"ok": False, "error": "DIAL 不接受投屏"}

    def _soap_post(self, url: str, service: str, action: str, args: Dict[str, str], timeout: float = 3.0) -> Tuple[bool, str]:
        parts = "".join(f"<{k}>{_xml_escape(v)}</{k}>" for k, v in args.items())
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            f'<s:Body><u:{action} xmlns:u="{service}">{parts}</u:{action}></s:Body></s:Envelope>'
        ).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"{service}#{action}"',
            "User-Agent": "PhoneHost/1.0 UPnP/1.0",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return True, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            try:
                return False, e.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                return False, str(e)
        except Exception as e:  # noqa: BLE001
            return False, str(e)

    def apply_fill_config(self, mode: Any = None, enabled: Any = None) -> None:
        m = str(mode or "").strip()
        if m in ("crop", "blur", "stretch", "off"):
            self.fill_mode = m
            if m == "off":
                self.fill_enabled = False
        if enabled is not None:
            self.fill_enabled = bool(enabled) and self.fill_mode != "off"

    def maybe_fit(self, it: Dict[str, Any], target: str = "") -> Tuple[Dict[str, Any], str]:
        """按电视分辨率做全屏适配，返回 (媒体条目, 说明)。"""
        if not self.fill_enabled or str(it.get("kind") or "video") != "video":
            return it, ""
        dev = self._pick_renderer(target)
        if dev is None:
            return it, ""
        try:
            it2, note = self.fit_video_to_tv(it, dev)
            if it2 is not None:
                return it2, note
        except Exception as e:  # noqa: BLE001
            self._emit(f"## 自动全屏适配跳过：{e}")
        return it, ""

    def cast_file(self, it: Dict[str, Any], target: str = "", fit: bool = True,
                  fit_note: str = "") -> Dict[str, Any]:
        """让电视（选中的 DLNA 渲染器）播放媒体库里的某个文件。"""
        dev = self._pick_renderer(target)
        if dev is None:
            return {"ok": False, "error": "没有发现可投屏的电视（DLNA 渲染器）"}
        if fit:
            # 视频投到电视前：按电视屏幕比例自动做「全屏适配」（ffmpeg 可用时）
            it, fit_note = self.maybe_fit(it, target)
        url = f"{self._base}/cast/dlna/{it['id']}/{urllib.parse.quote(it['filename'])}"
        res = self._cast_to_renderer(dev, url, it.get("title") or it["filename"], it, fit_note=fit_note)
        if fit_note:
            res["fit"] = fit_note
        return res

    # ------------------------------------------------------------------ 电视全屏适配（ffmpeg）
    _TEMP_FIT: Dict[str, Tuple[float, int, str]] = {}

    @staticmethod
    def find_ffmpeg() -> str:
        """查找本机可用的 ffmpeg.exe（环境变量 / 程序目录 / PATH / 常见工具目录）。"""
        cands: List[str] = []
        env = os.environ.get("PHONEHOST_FFMPEG")
        if env:
            cands.append(env)
        if getattr(sys, "frozen", False):
            base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
            cands.append(os.path.join(base, "ffmpeg", "ffmpeg.exe"))
            cands.append(os.path.join(os.path.dirname(sys.executable), "ffmpeg", "ffmpeg.exe"))
        here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        cands.append(os.path.join(here, "vendor", "ffmpeg", "ffmpeg.exe"))
        cands.append(os.path.join(here, "vendor", "ffmpeg", "bin", "ffmpeg.exe"))
        w = shutil.which("ffmpeg")
        if w:
            cands.append(w)
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            cands.append(os.path.join(local, "Microsoft", "WinGet", "Links", "ffmpeg.exe"))
        cands += [
            r"C:\ffmpeg\bin\ffmpeg.exe", r"C:\ffmpeg\ffmpeg.exe",
            r"D:\ffmpeg\bin\ffmpeg.exe", r"D:\yt-dlp-toolkit\ffmpeg.exe",
        ]
        for c in cands:
            try:
                if c and os.path.isfile(c):
                    return c
            except OSError:
                continue
        return ""

    def tv_resolution(self, dev: Optional[Dict[str, Any]]) -> Tuple[int, int]:
        """电视分辨率：优先用已连接的 adb 读 wm size，否则按 1920×1080（16:9）。"""
        if dev and dev.get("ip"):
            try:
                for d in self._adb.online_devices():
                    if str(d.serial).split(":")[0] == dev["ip"]:
                        rc, out, _ = self._adb.run(["shell", "wm", "size"], timeout=6, serial=d.serial)
                        m = re.search(r"(\d+)x(\d+)", out or "")
                        if rc == 0 and m:
                            w, h = int(m.group(1)), int(m.group(2))
                            if w > 0 and h > 0:
                                return w, h
            except Exception:  # noqa: BLE001
                pass
        return 1920, 1080

    def _probe_video(self, ffmpeg: str, path: str) -> Dict[str, Any]:
        """用 ffmpeg -i 解析视频宽高 / 显示宽高比 / 时长 / 是否有音轨。"""
        try:
            p = subprocess.run([ffmpeg, "-hide_banner", "-i", path],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
                               **({"creationflags": CREATE_NO_WINDOW, "stdin": subprocess.DEVNULL}
                                  if os.name == "nt" else {"stdin": subprocess.DEVNULL}))
            txt = (p.stderr or b"").decode("utf-8", "replace") + (p.stdout or b"").decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return {}
        info: Dict[str, Any] = {"audio": False}
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
        if m:
            info["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        mv = re.search(r"Stream #\d+:\d+[^\n]*Video:[^\n]*?(\d{2,5})x(\d{2,5})(?:[^\n]*?\[SAR (\d+):(\d+) DAR (\d+):(\d+)\])?", txt)
        if not mv:
            return {}
        w, h = int(mv.group(1)), int(mv.group(2))
        if mv.group(3) and mv.group(4) and mv.group(5) and mv.group(6):
            # 有 DAR（显示宽高比）时按 DAR 计算，兼容非方形像素
            dar = int(mv.group(5)) / max(1.0, float(mv.group(6)))
        else:
            dar = w / max(1.0, float(h))
        info.update({"w": w, "h": h, "aspect": dar})
        info["audio"] = bool(re.search(r"Stream #\d+:\d+[^\n]*Audio:", txt))
        return info

    def fit_video_to_tv(self, it: Dict[str, Any], dev: Optional[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], str]:
        """把与电视屏幕比例不一致的视频做成「全屏适配」版本，返回 (新媒体条目, 说明)。

        - 比例已一致（误差 < 3%）→ 直接用原文件；
        - 横屏且比电视更宽（如 2.35:1 电影）→ 裁剪两侧铺满电视屏幕（重编码，短片段）；
        - 竖屏/更窄（如 4:3、9:16）→ 模糊背景铺满 + 中间完整显示（不裁内容）；
        - 长视频（> 3 分钟）→ 用无损 remux 改显示宽高比（瞬间完成，电视自动拉伸铺满）。
        """
        src = str(it.get("path") or "")
        if not src or not os.path.isfile(src):
            return None, ""
        ff = self.find_ffmpeg()
        if not ff:
            return None, ""
        info = self._probe_video(ff, src)
        if not info or not info.get("w"):
            return None, ""
        va = float(info["aspect"])
        tv_w, tv_h = self.tv_resolution(dev)
        tv_a = tv_w / max(1.0, float(tv_h))
        if abs(va - tv_a) / tv_a < 0.03:
            return None, ""
        # 目标输出分辨率（长边不超过 1920，保证电视端流畅 & 编码快）
        if tv_w >= tv_h:
            W = min(tv_w, 1920)
            H = int(round(W / tv_a / 2.0) * 2)
        else:
            H = min(tv_h, 1920)
            W = int(round(H * tv_a / 2.0) * 2)
        W, H = max(16, W), max(16, H)
        dur = float(info.get("duration") or 0)
        mode = str(self.fill_mode or "crop")
        long_video = dur > 180.0
        if long_video or mode == "stretch":
            action = "stretch"
        elif va >= tv_a:
            action = "crop"
        else:
            action = "blur"
        fit_dir = os.path.join(os.path.dirname(self.staging.tmp_dir), "phonehost_cast_fit")
        os.makedirs(fit_dir, exist_ok=True)
        key_src = f"{src}|{os.path.getsize(src)}|{int(os.path.getmtime(src))}|{W}x{H}|{action}"
        key = hashlib.md5(key_src.encode("utf-8", "replace")).hexdigest()[:20]
        out_path = os.path.join(fit_dir, f"fit_{key}.mp4")
        if not os.path.isfile(out_path) or os.path.getsize(out_path) < 1024:
            if action == "crop":
                vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,"
                      f"crop={W}:{H},setsar=1")
                cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", src, "-vf", vf,
                       "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                       "-c:a", "copy", "-movflags", "+faststart", out_path]
            elif action == "blur":
                vf = (f"[0:v]split=2[bg][fg];"
                      f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=24:4[bg2];"
                      f"[fg]scale={W}:{H}:force_original_aspect_ratio=decrease[fg2];"
                      f"[bg2][fg2]overlay=(W-w)/2:(H-h)/2,setsar=1[outv]")
                cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", src,
                       "-filter_complex", vf, "-map", "[outv]", "-map", "0:a?",
                       "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
                       "-c:a", "copy", "-movflags", "+faststart", out_path]
            else:  # stretch: 无损 remux，仅改显示宽高比（播放器/电视自动拉伸铺满）
                cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", src,
                       "-c", "copy", "-aspect", f"{W}:{H}", "-movflags", "+faststart", out_path]
            try:
                p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900,
                                   **({"creationflags": CREATE_NO_WINDOW, "stdin": subprocess.DEVNULL}
                                      if os.name == "nt" else {"stdin": subprocess.DEVNULL}))
                if p.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) < 1024:
                    err = (p.stderr or b"").decode("utf-8", "replace")[-160:]
                    self._emit(f"## 自动全屏适配失败：{err or 'ffmpeg 返回错误'}")
                    try:
                        if os.path.isfile(out_path):
                            os.remove(out_path)
                    except OSError:
                        pass
                    return None, ""
            except Exception as e:  # noqa: BLE001
                self._emit(f"## 自动全屏适配失败：{e}")
                return None, ""
        title = str(it.get("title") or "视频")
        try:
            it2 = self.library.publish(out_path, title + "（全屏）", kind="video",
                                       filename=os.path.splitext(os.path.basename(out_path))[0] + ".mp4",
                                       mime="video/mp4")
        except Exception:  # noqa: BLE001
            return None, ""
        label = {"crop": "裁剪铺满", "blur": "模糊背景铺满", "stretch": "拉伸铺满（无损快速）"}.get(action, action)
        note = f"已按电视 {tv_w}×{tv_h} 自动全屏适配：{label}"
        if action != "stretch":
            note += f" → {W}×{H}"
        return it2, note

    def _cast_to_renderer(self, dev: Dict[str, Any], url: str, title: str,
                          it: Optional[Dict[str, Any]] = None, fit_note: str = "") -> Dict[str, Any]:
        svc = self._resolve_renderer_services(dev)
        ctls = [c for c in (svc.get("avt"), self._avt_control_url(dev)) if c]
        # 去重保序
        seen = set()
        ctls = [c for c in ctls if not (c in seen or seen.add(c))]
        meta = (
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            f'<item id="{(it or {}).get("id", "0")}" parentID="0" restricted="1">'
            f'<dc:title>{_xml_escape(title)}</dc:title>'
            '<upnp:class>object.item.videoItem</upnp:class>'
            f'<res protocolInfo="http-get:*:{(it or {}).get("mime", "video/mp4")}:*">{_xml_escape(url)}</res>'
            '</item></DIDL-Lite>'
        )
        ok = False
        detail = ""
        used = ""
        # 第一优先：带元数据（最标准）；失败则退回空元数据（有些电视不认 DIDL）；再试不带 controlURL 的渲染器默认端口
        attempts = []
        for ctl in ctls:
            attempts.append((ctl, meta))
            attempts.append((ctl, ""))
        extra_base = f"http://{dev['ip']}:49152/AVTransport/control"
        if extra_base not in ctls:
            attempts.append((extra_base, meta))
            attempts.append((extra_base, ""))
        for ctl, md in attempts:
            ok, detail = self._soap_post(ctl, "urn:schemas-upnp-org:service:AVTransport:1", "SetAVTransportURI", {
                "InstanceID": "0", "CurrentURI": url, "CurrentURIMetaData": md})
            if ok:
                used = ctl
                break
        if ok:
            self._soap_post(used, "urn:schemas-upnp-org:service:AVTransport:1", "Play",
                            {"InstanceID": "0", "Speed": "1"})
            with self._session_lock:
                self._session = {"title": title, "url": url, "device": dev.get("name") or dev["ip"],
                                 "control": used, "ip": dev["ip"], "updated": time.time(),
                                 "position": 0, "duration": 0, "paused": False,
                                 "fit": fit_note}
            if self.on_progress:
                try:
                    self.on_progress(dict(self._session))
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": True, "device": dev.get("name") or dev["ip"], "control": used}
        # 兜底：部分电视不支持 UPnP AVTransport 投屏指令，但普遍支持 DIAL（Cast）：
        # 对局域网 8008 端口 GET /ssdp/device-desc.xml，再用 POST /apps/<AppName> 启动并传 v=<视频地址>
        dial = self._dial_cast(dev["ip"], url, title)
        if dial.get("ok"):
            with self._session_lock:
                self._session = {"title": title, "url": url, "device": dev.get("name") or dev["ip"],
                                 "control": "", "ip": dev["ip"], "updated": time.time(),
                                 "position": 0, "duration": 0, "paused": False, "via": "dial",
                                 "fit": fit_note}
            if self.on_progress:
                try:
                    self.on_progress(dict(self._session))
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": True, "device": dev.get("name") or dev["ip"], "control": "dial", "via": "dial",
                    "app": dial.get("app")}
        return {"ok": False, "error": "电视不接受播放指令：" + str(detail)[:140],
                "device": dev.get("name") or dev["ip"]}

    def cast_control(self, action: str, value: Any = None, target: str = "") -> Dict[str, Any]:
        """对正在投屏的电视渲染器发控制指令：play / pause / stop / seek / vol / mute / next / prev。"""
        dev = None
        with self._session_lock:
            s = dict(self._session) if self._session else None
        if s and s.get("ip"):
            dev = self._pick_renderer(s["ip"]) or self._pick_renderer(target)
        if dev is None:
            dev = self._pick_renderer(target)
        if dev is None:
            return {"ok": False, "error": "没有可控制的电视（先投屏一次）"}
        svc = self._resolve_renderer_services(dev)
        avt = s.get("control") if (s and s.get("control")) else (svc.get("avt") or self._avt_control_url(dev))
        act = (action or "").lower()
        ok, detail = True, ""
        if act == "play":
            ok, detail = self._soap_post(avt, "urn:schemas-upnp-org:service:AVTransport:1", "Play",
                                         {"InstanceID": "0", "Speed": "1"})
        elif act == "pause":
            ok, detail = self._soap_post(avt, "urn:schemas-upnp-org:service:AVTransport:1", "Pause",
                                         {"InstanceID": "0"})
        elif act == "stop":
            ok, detail = self._soap_post(avt, "urn:schemas-upnp-org:service:AVTransport:1", "Stop",
                                         {"InstanceID": "0"})
        elif act in ("seek", "seekabs", "seekrel"):
            cur = int(s.get("position") or 0) if s else 0
            dur = int(s.get("duration") or 0) if s else 0
            if act == "seek":
                sec = max(0, int(value or 0))
            elif act == "seekrel":
                sec = max(0, cur + int(value or 0))
            else:
                sec = max(0, cur + int(value or 0))
            if dur:
                sec = min(sec, max(0, dur - 1))
            h, m, ss = sec // 3600, (sec % 3600) // 60, sec % 60
            ok, detail = self._soap_post(avt, "urn:schemas-upnp-org:service:AVTransport:1", "Seek",
                                         {"InstanceID": "0", "Unit": "REL_TIME",
                                          "Target": f"{h}:{m:02d}:{ss:02d}"})
            if ok:
                with self._session_lock:
                    if self._session:
                        self._session["position"] = sec
                        self._session["updated"] = time.time()
        elif act in ("vol", "mute", "unmute"):
            rc = svc.get("rc") or ""
            if not rc:
                rc = f"http://{dev['ip']}:49152/MediaRenderer/RenderingControl/control"
            if act == "vol":
                v = max(0, min(100, int(value if value is not None else 50)))
                ok, detail = self._soap_post(rc, "urn:schemas-upnp-org:service:RenderingControl:1", "SetVolume",
                                             {"InstanceID": "0", "Channel": "Master", "DesiredVolume": str(v)})
            else:
                ok, detail = self._soap_post(rc, "urn:schemas-upnp-org:service:RenderingControl:1", "SetMute",
                                             {"InstanceID": "0", "Channel": "Master",
                                              "DesiredMute": "1" if act == "mute" else "0"})
        elif act in ("next", "prev"):
            ok, detail = self._soap_post(avt, "urn:schemas-upnp-org:service:AVTransport:1",
                                         "Next" if act == "next" else "Previous", {"InstanceID": "0"})
            if not ok:
                # 真机实测：TCL 等电视对 Next/Previous 返回 SOAP Fault（无播放列表/只支持单文件），
                # 不把原始 XML 抛给界面，给一句能看懂的提示
                return {"ok": False, "error": ("电视不支持“下一集”" if act == "next" else "电视不支持“上一集”")
                        + "（当前是单个视频，没有播放列表）", "soap_fault": True}
        elif act == "position":
            ok, detail = self._soap_post(avt, "urn:schemas-upnp-org:service:AVTransport:1", "GetPositionInfo",
                                         {"InstanceID": "0"})
            if ok:
                pos = _parse_clock(_soap_value(detail, "RelTime"))
                dur = _parse_clock(_soap_value(detail, "TrackDuration"))
                with self._session_lock:
                    if self._session:
                        self._session["position"] = pos
                        if dur:
                            self._session["duration"] = dur
                        self._session["updated"] = time.time()
                return {"ok": True, "position": pos, "duration": dur}
            return {"ok": False, "error": "读取播放进度失败：" + _friendly_soap_error(detail)}
        else:
            return {"ok": False, "error": f"未知操作：{action}"}
        if act in ("play", "pause", "stop"):
            with self._session_lock:
                if self._session:
                    self._session["paused"] = (act == "pause")
                    if act == "stop":
                        self._session["position"] = 0
                        self._session["stopped"] = True
                    else:
                        self._session["stopped"] = False
                    self._session["updated"] = time.time()
            if act == "stop" and ok:
                # 停止后清空“正在播放”会话，避免界面还显示上一条视频在播
                with self._session_lock:
                    self._session = None
                if self.on_progress:
                    try:
                        self.on_progress({})
                    except Exception:  # noqa: BLE001
                        pass
        return {"ok": ok, "error": ("" if ok else _friendly_soap_error(detail))}

    # ------------------------------------------------------------------ adb 电视控制
    def adb_connect(self, address: str) -> Tuple[bool, str]:
        addr = (address or "").strip()
        if not addr:
            return False, "请填电视 IP（网络 ADB 默认 5555 端口）"
        if ":" not in addr:
            addr += ":5555"
        return self._adb.connect(addr)

    def adb_disconnect(self, address: str) -> Tuple[int, str, str]:
        addr = (address or "").strip()
        if addr and ":" not in addr:
            addr += ":5555"
        return self._adb.disconnect(addr or None)

    def adb_tv_list(self) -> List[Dict[str, str]]:
        if not self._adb.available:
            return []
        out: List[Dict[str, str]] = []
        try:
            for d in self._adb.online_devices():
                out.append({"serial": d.serial, "name": d.name, "transport": d.transport})
        except Exception:  # noqa: BLE001
            pass
        return out

    def _adb_run(self, serial: str, args: List[str], timeout: float = 8.0) -> Tuple[int, str, str]:
        if not serial:
            return 1, "", "缺少电视序列号"
        return self._adb.run(args, timeout=timeout, serial=serial)

    def adb_app_list(self, serial: str) -> List[Dict[str, str]]:
        if not serial:
            return []
        rc, out, _ = self._adb_run(serial, ["shell", "pm", "list", "packages", "-3"], timeout=10)
        pkgs: List[str] = []
        if rc == 0:
            for line in out.splitlines():
                line = line.strip()
                if line.startswith("package:"):
                    pkgs.append(line[len("package:"):].strip())
        # 电视预装/常用的视频 App（不是 -3 用户应用也会列出来，方便一键打开）
        known = {
            "com.tencent.qqlive.tv": "腾讯视频", "com.qiyi.video.speaker": "爱奇艺",
            "com.qiyi.video.pad": "爱奇艺", "com.ktcp.video": "优酷", "tv.danmaku.bili": "哔哩哔哩",
            "com.bilibili.tv": "哔哩哔哩 TV", "com.cctv.cctvvideo": "央视频", "com.hunantv.imgo.tv": "芒果TV",
            "com.sohu.tv": "搜狐视频", "com.letv.tv": "乐视视频", "com.storm.smart": "暴风影音",
            "com.google.android.youtube": "YouTube", "com.netflix.ninja": "Netflix",
            "com.plexapp.android": "Plex", "org.jellyfin.androidtv": "Jellyfin",
            "com.ss.android.ugc.aweme.tv": "抖音 TV", "com.xiaomi.mitv.tvplayer": "小米电视播放器",
            "com.android.tv.settings": "系统设置", "com.mitv.tvhome": "小米电视桌面",
            "com.hisense.tv": "海信电视", "com.ffalcon.tv": "雷鸟电视",
        }
        labels = self._app_labels(serial, list(known.keys()) + pkgs)
        outl: List[Dict[str, str]] = []
        seen = set()
        for pkg in pkgs:
            seen.add(pkg)
            outl.append({"package": pkg, "name": labels.get(pkg) or known.get(pkg) or pkg})
        for pkg, nm in known.items():
            if pkg not in seen and ("tv" in pkg.lower() or "video" in pkg.lower() or pkg in labels):
                seen.add(pkg)
                outl.append({"package": pkg, "name": labels.get(pkg) or nm})
        return outl

    def _app_labels(self, serial: str, pkgs: List[str]) -> Dict[str, str]:
        if not pkgs:
            return {}
        rc, out, _ = self._adb_run(serial, ["shell", "dumpsys", "package"] + pkgs[:80], timeout=12)
        labels: Dict[str, str] = {}
        if rc != 0:
            return labels
        cur = ""
        for line in out.splitlines():
            s = line.strip()
            m = re.match(r"Package \[([^\]]+)\]", s)
            if m:
                cur = m.group(1)
                continue
            if cur and s.startswith("application-label:"):
                labels[cur] = s.split(":", 1)[1].strip().strip("'\"")
        return labels

    def adb_launch(self, serial: str, pkg: str) -> Tuple[bool, str]:
        pkg = (pkg or "").strip()
        if not pkg:
            return False, "缺少 App 包名"
        rc, out, err = self._adb_run(
            serial, ["shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1"], timeout=10)
        text = (out + "\n" + err).strip()
        ok = rc == 0 and "No activities found" not in text and "aborted" not in text.lower()
        return ok, ("" if ok else text[-200:] or "启动失败")

    def adb_key(self, serial: str, code: str) -> Tuple[bool, str]:
        keymap = {
            "up": "KEYCODE_DPAD_UP", "down": "KEYCODE_DPAD_DOWN",
            "left": "KEYCODE_DPAD_LEFT", "right": "KEYCODE_DPAD_RIGHT",
            "ok": "KEYCODE_DPAD_CENTER", "enter": "KEYCODE_ENTER",
            "back": "KEYCODE_BACK", "home": "KEYCODE_HOME", "menu": "KEYCODE_MENU",
            "power": "KEYCODE_POWER", "volup": "KEYCODE_VOLUME_UP", "voldown": "KEYCODE_VOLUME_DOWN",
            "mute": "KEYCODE_MUTE", "play": "KEYCODE_MEDIA_PLAY_PAUSE",
            "next": "KEYCODE_MEDIA_NEXT", "prev": "KEYCODE_MEDIA_PREVIOUS",
        }
        kc = keymap.get((code or "").lower())
        if not kc:
            u = (code or "").upper()
            if re.fullmatch(r"KEYCODE_[A-Z0-9_]+", u):
                kc = u
            else:
                return False, f"未知按键：{code}"
        rc, out, err = self._adb_run(serial, ["shell", "input", "keyevent", kc], timeout=8)
        return rc == 0, (out + err).strip()

    # ------------------------------------------------------------------ 电视/设备管理（卸载 / 安装 / 清缓存）
    @staticmethod
    def _valid_pkg(pkg: str) -> str:
        pkg = (pkg or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)+", pkg):
            return ""
        return pkg

    def adb_storage(self, serial: str) -> Dict[str, Any]:
        """读取设备存储与缓存占用（dumpsys diskstats + df /data）。"""
        out_info: Dict[str, Any] = {"ok": False}
        if not serial:
            return {"ok": False, "error": "缺少设备序列号"}
        rc, out, err = self._adb_run(serial, ["shell", "dumpsys", "diskstats"], timeout=10)
        txt = out or ""
        m = re.search(r"Data-Free:\s*(\d+)K\s*/\s*(\d+)K", txt)
        if m:
            free_k, total_k = int(m.group(1)), int(m.group(2))
            out_info["free"] = free_k * 1024
            out_info["total"] = total_k * 1024
            out_info["used"] = max(0, (total_k - free_k) * 1024)
        m = re.search(r"App Cache Size:\s*(\d+)", txt)
        if m:
            out_info["cache"] = int(m.group(1))
        m = re.search(r"App Data Size:\s*(\d+)", txt)
        if m:
            out_info["app_data"] = int(m.group(1))
        m = re.search(r"App Size:\s*(\d+)", txt)
        if m:
            out_info["app_size"] = int(m.group(1))
        rc2, out2, _ = self._adb_run(serial, ["shell", "df", "/data"], timeout=8)
        m = re.search(r"(\d+)\s+(\d+)\s+(\d+)\s+(\d+)%\s+/data", out2 or "")
        if m:
            out_info["df_free"] = int(m.group(3)) * 1024
            out_info["df_total"] = int(m.group(2)) * 1024
        rc3, out3, _ = self._adb_run(serial, ["shell", "vmstat"], timeout=8)
        # vmstat 不适合直接换算，这里只用 free 内存做参考（可选）
        out_info["ok"] = bool(out_info.get("total") or out_info.get("df_total"))
        if not out_info["ok"]:
            out_info["error"] = (out or err or "读取存储信息失败")[:200]
        return out_info

    def adb_uninstall(self, serial: str, pkg: str) -> Tuple[bool, str]:
        pkg = self._valid_pkg(pkg)
        if not serial:
            return False, "缺少设备序列号"
        if not pkg:
            return False, "缺少 App 包名"
        # 不能卸载系统关键应用 / 自己
        if pkg in ("android", "com.android.systemui", "com.android.settings"):
            return False, "这是系统关键应用，不能卸载"
        try:
            rc, out, err = self._adb_run(serial, ["uninstall", pkg], timeout=15)
            text = (out + "\n" + err).strip()
            ok = rc == 0 and ("Success" in text or "success" in text)
            if not ok:
                # 系统预装应用可尝试只对当前用户卸载
                rc2, out2, err2 = self._adb_run(serial, ["shell", "pm", "uninstall", "--user", "0", pkg], timeout=15)
                text2 = (out2 + "\n" + err2).strip()
                ok = rc2 == 0 and ("Success" in text2 or "success" in text2)
                text = text2 or text
            return ok, ("" if ok else text[-200:])
        except Exception as e:  # noqa: BLE001
            return False, str(e)

    def adb_trim_all_caches(self, serial: str) -> Dict[str, Any]:
        """一键清理全部 App 缓存（pm trim-caches，部分机型不会立即释放）。"""
        if not serial:
            return {"ok": False, "error": "缺少设备序列号"}
        try:
            rc, out, err = self._adb_run(serial, ["shell", "pm", "trim-caches", "999G"], timeout=12)
            text = (out + "\n" + err).strip()
            ok = rc == 0 and "Error" not in text
            return {"ok": ok, "mode": "trim",
                    "text": "已向系统发起清理全部缓存（部分机型不会立刻变小）" if ok else text[-160:]}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    def adb_clear_cache(self, serial: str, pkg: str) -> Dict[str, Any]:
        """清缓存：先 force-stop，再尝试 pm clear --cache-only（部分机型会挂起，超时兜底）。

        pkg 为空 = 一键清理全部 App 缓存（pm trim-caches）。
        """
        pkg = (pkg or "").strip()
        if not serial:
            return {"ok": False, "error": "缺少设备序列号"}
        if not pkg:
            return self.adb_trim_all_caches(serial)
        pkg = self._valid_pkg(pkg)
        if not pkg:
            return {"ok": False, "error": "缺少 App 包名"}
        if pkg in ("android", "com.android.systemui", "com.android.settings"):
            return {"ok": False, "error": "这是系统关键应用，不清缓存"}
        # 1) 停止应用，释放占用（也避免缓存文件被写）
        try:
            self._adb_run(serial, ["shell", "am", "force-stop", pkg], timeout=6)
        except Exception:  # noqa: BLE001
            pass
        # 2) pm clear --cache-only：vivo 等部分机型会一直挂起 → 超时兜底
        try:
            rc, out, err = self._adb_run(
                serial, ["shell", "pm", "clear", "--cache-only", pkg], timeout=6)
        except Exception:  # noqa: BLE001
            rc, out, err = 1, "", "timeout"
        text = (out + "\n" + err).strip()
        # 3) 超时后服务端可能残留（下一次 adb 命令会立即返回 timeout），稍等再试
        if rc != 0:
            try:
                time.sleep(0.4)
                rc, out, err = self._adb_run(
                    serial, ["shell", "pm", "clear", "--cache-only", "--user", "0", pkg], timeout=5)
                text = (out + "\n" + err).strip()
            except Exception:  # noqa: BLE001
                pass
        ok = rc == 0 and ("Success" in text or "success" in text)
        if ok:
            return {"ok": True, "mode": "cache", "text": "已清理缓存"}
        # 4) 兜底：pm trim-caches（不保证缩小，但能触发系统清理）
        try:
            self._adb_run(serial, ["shell", "pm", "trim-caches", "999G"], timeout=10)
        except Exception:  # noqa: BLE001
            pass
        if "timed out" in text.lower() or "timeout" in text.lower() or "time out" in text.lower():
            return {"ok": False, "timeout": True, "need_full": True,
                    "error": "这台设备不支持只清缓存（命令无响应）；可以改用「清除数据」（会清空该 App 的数据和缓存）"}
        return {"ok": False, "need_full": True, "error": (text[-160:] or "清理缓存失败")}

    def adb_clear_data(self, serial: str, pkg: str) -> Dict[str, Any]:
        """清除应用数据（pm clear，慎用：会清空该 App 数据和缓存）。"""
        pkg = self._valid_pkg(pkg)
        if not serial:
            return {"ok": False, "error": "缺少设备序列号"}
        if not pkg:
            return {"ok": False, "error": "缺少 App 包名"}
        if pkg in ("android", "com.android.systemui", "com.android.settings"):
            return {"ok": False, "error": "这是系统关键应用，不能清除数据"}
        try:
            self._adb_run(serial, ["shell", "am", "force-stop", pkg], timeout=6)
            rc, out, err = self._adb_run(serial, ["shell", "pm", "clear", pkg], timeout=10)
            text = (out + "\n" + err).strip()
            ok = rc == 0 and ("Success" in text or "success" in text)
            return {"ok": ok, "text": ("" if ok else text[-200:] or "清除失败")}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    def adb_install_staged(self, serial: str, gid: str) -> Dict[str, Any]:
        """安装已通过 /cast/api/input 分块上传到电脑的 APK。"""
        if not serial:
            return {"ok": False, "error": "缺少设备序列号"}
        tr = self.staging.get(gid)
        src = self.staging.path_of(gid)
        if tr is None or not os.path.isfile(src):
            return {"ok": False, "error": "APK 还没上传完成"}
        name = str(tr.get("name") or "app.apk")
        if not name.lower().endswith(".apk"):
            name += ".apk"
        tmp = src + "_" + re.sub(r"[^A-Za-z0-9_.\-]", "_", name)
        try:
            import shutil
            shutil.copyfile(src, tmp)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"整理上传文件失败：{e}"}
        try:
            res = self.adb_install(serial, tmp)
            res["name"] = name
            return res
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def adb_install(self, serial: str, apk_path: str) -> Dict[str, Any]:
        """把电脑上的 APK 安装到设备（adb install -r）。"""
        if not serial:
            return {"ok": False, "error": "缺少设备序列号"}
        apk_path = (apk_path or "").strip()
        if not apk_path or not os.path.isfile(apk_path):
            return {"ok": False, "error": "找不到 APK 文件"}
        if not apk_path.lower().endswith(".apk"):
            return {"ok": False, "error": "请选择 .apk 安装包"}
        try:
            rc, out, err = self._adb_run(serial, ["install", "-r", apk_path], timeout=180)
            text = (out + "\n" + err).strip()
            ok = rc == 0 and "Success" in text
            if not ok and "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in text:
                # 签名不一致：卸载旧版后重装
                try:
                    rc2, out2, err2 = self._adb_run(serial, ["uninstall", self._pkg_from_apk(apk_path)], timeout=20)
                    text2 = (out2 + "\n" + err2).strip()
                    if rc2 == 0 and "Success" in text2:
                        rc, out, err = self._adb_run(serial, ["install", "-r", apk_path], timeout=180)
                        text = (out + "\n" + err).strip()
                        ok = rc == 0 and "Success" in text
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": ok, "text": ("安装成功" if ok else (text[-240:] or "安装失败")),
                    "name": os.path.basename(apk_path)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    @staticmethod
    def _pkg_from_apk(apk_path: str) -> str:
        """尽量从 apk 文件名推断包名（失败就返回空，让 adb 报错）。"""
        try:
            import zipfile
            with zipfile.ZipFile(apk_path) as z:
                if "AndroidManifest.xml" in z.namelist():
                    # 二进制 manifest 不做完整解析，交给 aapt 之外的简易字符串搜索
                    data = z.read("AndroidManifest.xml")
                    m = re.search(rb"com\.[A-Za-z0-9_.]{3,}", data)
                    if m:
                        return m.group(0).decode("ascii", "ignore")
        except Exception:  # noqa: BLE001
            pass
        return ""

    # ------------------------------------------------------------------ 状态 / 会话
    def report_play(self, payload: Dict[str, Any]) -> None:
        with self._session_lock:
            self._session = {
                "title": str(payload.get("title") or ""),
                "position": int(payload.get("position") or 0),
                "duration": int(payload.get("duration") or 0),
                "paused": bool(payload.get("paused")),
                "track": str(payload.get("track") or ""),
                "updated": time.time(),
            }
        if self.on_progress:
            try:
                self.on_progress(dict(self._session))
            except Exception:  # noqa: BLE001
                pass

    def report_stop(self) -> None:
        with self._session_lock:
            self._session = None

    def public_status(self) -> Dict[str, Any]:
        with self._session_lock:
            s = dict(self._session) if self._session else None
        return {
            "running": self.running,
            "ip": self.ip,
            "port": self.port,
            "base": self._base,
            "device": self.name,
            "devices": self.device_list(),
            "adb_devices": self.adb_tv_list(),
            "now": s,
            "adb_available": self._adb.available,
            "fill_enabled": bool(self.fill_enabled),
            "fill_mode": self.fill_mode,
            "ffmpeg": bool(self.find_ffmpeg()),
        }


# ------------------------------------------------------------------ SOAP 辅助
def _soap_value(xml: str, tag: str) -> str:
    """从 SOAP 响应里取某标签的文本。"""
    try:
        m = re.search(rf"<(?:\w+:)?{re.escape(tag)}>([^<]*)</(?:\w+:)?{re.escape(tag)}>", xml or "")
        return (m.group(1).strip() if m else "")
    except Exception:  # noqa: BLE001
        return ""


_UPNP_ERRORS = {
    "401": "操作无效",
    "402": "参数无效",
    "501": "电视处理失败",
    "600": "参数越界",
    "601": "参数不在范围内",
    "701": "当前状态不允许这个操作（比如电视还没开始播放）",
    "702": "不支持的切换",
    "705": "电视播放器被占用",
    "710": "电视不支持拖动进度（Seek）",
    "711": "拖动目标超出视频时长",
    "712": "电视不支持这个播放模式",
    "714": "电视无法执行该操作",
    "716": "电视找不到资源",
    "717": "电视不支持这个播放速度",
    "718": "播放会话无效（重新投屏一次）",
}


def _friendly_soap_error(detail: str) -> str:
    """把电视返回的 SOAP Fault 原文（<s:Envelope…UPnPError…>）转成一句人话；普通错误原样截断。"""
    txt = str(detail or "")
    m = re.search(r"<(?:\w+:)?errorCode>\s*(\d+)\s*</(?:\w+:)?errorCode>", txt)
    if m:
        code = m.group(1)
        desc = _UPNP_ERRORS.get(code) or _soap_value(txt, "errorDescription") or "电视拒绝了该操作"
        if desc and not re.search(r"[\u4e00-\u9fff]", desc):
            desc = f"电视返回错误 {code}：{desc}"
        else:
            desc = f"{desc}（错误码 {code}）"
        return desc
    if "UPnPError" in txt or "<s:Fault" in txt or "Fault" in txt[:200]:
        return "电视拒绝了该操作"
    return txt[:160]


def _parse_clock(text: str) -> int:
    """UPnP 时间 '0:01:23' / '00:01:23.500' → 秒。"""
    if not text:
        return 0
    parts = str(text).strip().split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(float(parts[2]))
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(float(parts[1]))
        return int(float(parts[0]))
    except Exception:  # noqa: BLE001
        return 0


def _soap_args(body: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        root = ET.fromstring(body)
    except Exception:  # noqa: BLE001
        return out
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag in ("Body", "Envelope"):
            continue
        txt = (el.text or "").strip()
        if txt:
            out[tag] = txt
    return out


def _soap_resp(action: str, args: Dict[str, str]) -> str:
    parts = "".join(f"<{k}>{_xml_escape(v)}</{k}>" for k, v in args.items())
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action}Response xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
        f"{parts}</u:{action}Response></s:Body></s:Envelope>"
    )


def _soap_fault(code: str, desc: str) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        '<s:Body><s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring>'
        '<detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0">'
        f'<errorCode>{_xml_escape(code)}</errorCode><errorDescription>{_xml_escape(desc)}</errorDescription>'
        '</UPnPError></detail></s:Fault></s:Body></s:Envelope>'
    )


# ------------------------------------------------------------------ 投屏控制页（手机 / 电脑 / 电视通用）
_CAST_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b0e13">
<title>电视投屏 · 手机主机管家</title>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:#080b10;color:#e6edf3;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;padding-bottom:86px}
.wrap{max-width:780px;margin:0 auto;padding:12px 12px 20px}
.top{display:flex;align-items:center;gap:8px;margin:6px 0 12px}
.top h1{font-size:17px;margin:0;flex:1}
.badge{font-size:11px;padding:3px 9px;border-radius:999px;background:#122b1b;color:#4ade80;border:1px solid #1f4a30}
.badge.off{background:#2a1a1e;color:#f59a9a;border-color:#4a2a30}
.card{background:linear-gradient(180deg,#131b27,#0f151f);border:1px solid #202a38;border-radius:14px;padding:12px;margin-bottom:10px}
.card h2{font-size:13px;margin:0 0 8px;color:#9fb2c8;font-weight:600;letter-spacing:.3px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
button{background:#18212e;color:#dbe6f5;border:1px solid #293545;border-radius:10px;padding:9px 12px;font-size:13px;font-family:inherit}
button:active{transform:scale(.97)}
button.pri{background:linear-gradient(180deg,#5b97ff,#3d7cf0);border-color:#5b97ff;color:#fff;font-weight:700}
button.ok{background:#12351f;border-color:#1f6b3d;color:#7ef0ac}
button.warn{background:#3a2a14;border-color:#7a5a20;color:#fbd38d}
input[type=text]{background:#0c1219;border:1px solid #223040;border-radius:10px;color:#eef4fb;padding:9px 11px;font-size:13px;flex:1;min-width:110px;outline:none;font-family:inherit}
input[type=text]:focus{border-color:#4f8ef7}
video{width:100%;border-radius:12px;background:#000;max-height:46vh}
.pad{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;max-width:280px;margin:8px auto 0}
.pad button{padding:13px 0;font-size:13px}
.dpad{display:flex;flex-direction:column;align-items:center;gap:6px;margin-top:6px}
.dpad .line{display:flex;gap:6px}
.dpad button{min-width:64px;padding:12px 0;font-size:14px}
.dpad button.ok{min-width:64px}
.list{max-height:44vh;overflow:auto;margin-top:8px;border-top:1px solid #1c2532}
.it{display:flex;align-items:center;gap:10px;padding:10px 4px;border-bottom:1px solid #17202c;cursor:pointer}
.it:active{background:#141d29}
.it .ic{width:34px;height:34px;border-radius:9px;background:#1a2433;display:flex;align-items:center;justify-content:center;font-size:15px;flex:none}
.it .nm{flex:1;min-width:0;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.it .sz{font-size:11px;color:#6b7a8f;flex:none}
.it.sel .ic{background:#1d3157;color:#8ab6ff}
.folder{color:#8ab6ff;font-size:12px;padding:6px 2px;cursor:pointer}
.toast{position:fixed;left:50%;bottom:84px;transform:translateX(-50%);background:rgba(12,16,23,.92);padding:9px 15px;border-radius:12px;border:1px solid rgba(255,255,255,.12);font-size:13px;display:none;z-index:50;max-width:86vw;text-align:center;line-height:1.6}
.bar{position:fixed;left:0;right:0;bottom:0;background:rgba(10,13,18,.95);border-top:1px solid #1c2532;padding:8px 12px;display:flex;gap:8px;align-items:center;backdrop-filter:blur(12px);flex-wrap:wrap}
.bar .t{flex:1;font-size:12px;color:#a9b8cb;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:120px}
.bar button{flex:none;white-space:nowrap}
#barPos{flex:none;white-space:nowrap;font-size:11px}
/* 手机窄屏：底栏一行放得下（标题可省略，按钮不换行；进度条贴底栏顶部绝对定位，不再单独占一行） */
.bar .prog{position:absolute;left:0;right:0;top:0;margin:0;border-radius:0}
@media (max-width:560px){
  .bar{gap:5px;padding:12px 8px 6px;flex-wrap:nowrap}
  .bar .t{min-width:0;font-size:11px}
  .bar button{padding:7px 9px;font-size:12px}
}
.prog{height:4px;background:#1c2532;border-radius:2px;overflow:hidden;flex:0 0 100%;margin-bottom:6px}
.prog>i{display:block;height:100%;width:0;background:linear-gradient(90deg,#4f8ef7,#7ee2b8);transition:width .4s}
.muted{color:#7f8fa3;font-size:12px;line-height:1.65}
.tag{font-size:11px;color:#9fb2c8;background:#121a25;border:1px solid #1c2836;padding:2px 8px;border-radius:999px;margin:0 6px 6px 0;display:inline-block}
.tabs{display:flex;gap:6px;margin-bottom:10px;overflow:auto}
.tabs button{flex:none;padding:7px 12px;font-size:12px;border-radius:999px}
.tabs button.on{background:linear-gradient(135deg,#3b82f6,#6366f1);border-color:#93c5fd;color:#fff}
.hidden{display:none!important}
</style></head>
<body><div class="wrap">
<div class="top"><h1>📺 电视投屏</h1><span class="badge" id="st">连接中…</span></div>
<div class="tabs">
  <button data-tab="push" class="on">视频直推</button>
  <button data-tab="lib">媒体库</button>
  <button data-tab="dev">电视设备</button>
  <button data-tab="ctl">遥控器</button>
  <button data-tab="mgr">电视管理</button>
</div>

<div id="tab-push" class="tabc">
  <div class="card">
    <h2>选视频 → 投到电视</h2>
    <div id="pushBox" class="muted">点下面的按钮选电脑 / 手机里的视频，选完就可以点「在电视上播放」</div>
    <div class="row" style="margin-top:8px">
      <button class="pri" id="btnPick">选择视频文件</button>
      <input type="file" id="fileIn" accept="video/*" style="display:none">
      <button id="btnStop">停止 / 清空</button>
    </div>
    <div id="pushVideoWrap" class="hidden" style="margin-top:10px">
      <video id="pv" controls playsinline></video>
      <div class="row" style="margin-top:8px">
        <button class="ok" id="btnPlay">▶ 在电视上播放</button>
        <span class="muted" id="pvInfo"></span>
      </div>
    </div>
    <div class="muted" id="pushHint" style="margin-top:8px">视频会上传到电脑，电视从电脑直接拉流播放（支持拖进度条）；也可以直接在电视的「媒体 / 视频」应用里浏览「媒体库」。</div>
    <div class="row" style="margin-top:10px">
      <label class="muted" style="flex:1;min-width:180px">电视全屏适配：<select id="fillMode" style="background:#0c1219;border:1px solid #223040;border-radius:8px;color:#eef4fb;padding:6px 8px;font-size:12px;margin-left:4px">
        <option value="crop">裁剪铺满屏幕（推荐）</option>
        <option value="blur">模糊背景铺满（不裁画面）</option>
        <option value="stretch">拉伸铺满（无损·长视频）</option>
        <option value="off">关闭（原样播放）</option>
      </select></label>
    </div>
  </div>
</div>

<div id="tab-lib" class="tabc hidden">
  <div class="card">
    <h2>电脑媒体库（同局域网电视可搜索播放）</h2>
    <div class="row"><input type="text" id="dirIn" placeholder="文件夹路径，如 D:\电影"><button id="btnAdd">添加</button><button id="btnRescan">刷新</button></div>
    <div id="dirs" class="muted" style="margin-top:8px"></div>
    <div id="libPath" class="muted" style="margin-top:6px"></div>
    <div id="libList" class="list"></div>
    <div class="row" style="margin-top:10px"><button class="ok" id="btnPlaySel">▶ 用电视播放选中</button></div>
  </div>
</div>

<div id="tab-dev" class="tabc hidden">
  <div class="card">
    <h2>局域网电视 / 投屏设备</h2>
    <div id="devList" class="muted">正在搜索…</div>
    <div class="row" style="margin-top:8px"><button id="btnSearch">重新搜索</button></div>
  </div>
  <div class="card">
    <h2>Android 电视（adb 方式：选 App / 遥控）</h2>
    <div class="row"><input type="text" id="adbIp" placeholder="电视 IP（网络 ADB 默认 5555）"><button id="btnAdbConn">连接</button></div>
    <div id="adbList" class="muted" style="margin-top:8px"></div>
  </div>
</div>

<div id="tab-ctl" class="tabc hidden">
  <div class="card">
    <h2>电视遥控器（adb 已连接）</h2>
    <div id="ctlDev" class="muted">未连接 Android 电视</div>
    <div class="dpad">
      <button data-k="up">▲</button>
      <div class="line"><button data-k="left">◀</button><button data-k="ok" class="ok">OK</button><button data-k="right">▶</button></div>
      <button data-k="down">▼</button>
    </div>
    <div class="pad">
      <button data-k="back">返回</button><button data-k="home">主页</button><button data-k="menu">菜单</button>
      <button data-k="play">播放/暂停</button><button data-k="prev">上一集</button><button data-k="next">下一集</button>
      <button data-k="volup">音量+</button><button data-k="voldown">音量-</button><button data-k="mute">静音</button>
      <button data-k="power">电源</button><button data-k="enter">确定</button><button data-k="ok">OK</button>
    </div>
  </div>
  <div class="card">
    <h2>电视上的 App（点一下在电视上打开）</h2>
    <div id="appList" class="list"></div>
  </div>
</div>

<div id="tab-mgr" class="tabc hidden">
  <div class="card">
    <h2>电视存储与清理</h2>
    <div id="mgrDev" class="muted">未连接 Android 电视（先到「电视设备」页 adb 连接）</div>
    <div id="mgrStor" class="muted" style="margin-top:8px">读取存储信息…</div>
    <div class="row" style="margin-top:8px">
      <button id="btnStor">刷新存储</button>
      <button class="warn" id="btnTrim">一键清缓存（全部 App）</button>
    </div>
    <div class="muted" style="margin-top:8px">部分电视系统不支持只清缓存命令，会提示改用「清除数据」（会清空该 App 的数据和缓存，慎用）。</div>
  </div>
  <div class="card">
    <h2>安装应用（APK）</h2>
    <div class="row">
      <button class="pri" id="btnPickApk">选择 APK 安装包</button>
      <input type="file" id="apkIn" accept=".apk,application/vnd.android.package-archive" style="display:none">
      <span class="muted" id="apkInfo">未选择</span>
    </div>
    <div class="prog" id="apkProgBox" style="display:none;flex:0 0 100%;margin-top:10px"><i id="apkProg"></i></div>
    <div class="muted" id="apkHint" style="margin-top:8px">APK 先上传到电脑，再通过 adb 安装到电视（自动覆盖安装）。</div>
  </div>
  <div class="card">
    <h2>电视上的 App（可卸载 / 清缓存）</h2>
    <div id="mgrApps" class="list"></div>
  </div>
</div>
</div>
<div class="bar"><div class="prog" id="barProgBox" style="cursor:pointer"><i id="barProg"></i></div>
<span class="t" id="barTxt">未在播放</span><span class="muted" id="barPos"></span>
<button id="barBack" title="后退30秒">⏪</button>
<button id="barPlay">▶</button>
<button id="barStop">⏹</button>
<button id="barFwd" title="前进30秒">⏩</button>
<button id="barFit" title="电视全屏适配（按电视分辨率自动铺满）">全屏适配:开</button>
</div>
<div class="toast" id="toast"></div>
<script>
(function(){
var $=function(id){return document.getElementById(id)};
var st=$('st'), toast=$('toast');
function T(t,ms){ toast.textContent=t; toast.style.display='block'; clearTimeout(T._t); T._t=setTimeout(function(){toast.style.display='none'}, ms||1800); }
// 传输层：直接打开页面时用 fetch；被「手机控制电脑」页面用 iframe 嵌入时，
// 改走外层页面的同源 WebSocket RPC（`__phCastRpc`）——这样经公网隧道 / 手机 App
// （iframe 里的请求带不上访问令牌，且隧道对带请求体的 POST 支持不好）也能正常控制。
var RPC=(function(){ try{ if(window.parent&&window.parent!==window&&window.parent.__phCastRpc) return window.parent.__phCastRpc; }catch(e){} return null; })();
function toB64(u8){
  var s='',CH=0x8000;
  for(var i=0;i<u8.length;i+=CH){ s+=String.fromCharCode.apply(null, u8.subarray(i,i+CH)); }
  return btoa(s);
}
function rpcCall(method,p,headers,bodyText){
  var H=headers||{};
  if(bodyText) H['Content-Type']=H['Content-Type']||'application/json';
  return RPC(method,p,H,bodyText||'').then(function(res){
    var t=res&&res.text||'', v;
    try{ v=JSON.parse(t); }catch(e){ v={ok:(res&&res.status<400), status:res&&res.status, text:t}; }
    return v;
  });
}
function api(p,opt){
  opt=opt||{};
  var m=(opt.method||'GET').toUpperCase();
  if(RPC){
    if(m==='GET') return rpcCall('GET',p,opt.headers||null,null);
    var b=opt.body;
    if(typeof b!=='string'){ b=(b==null)?'':JSON.stringify(b); }
    return rpcCall(m,p,opt.headers||null,b);
  }
  return fetch(p,opt).then(function(r){
    if(!r.ok){
      // 例如 /cast/dlna/xxx 404（旧条目已过期）：别把错误页当 JSON 抛异常
      return r.text().then(function(t){
        try{ return JSON.parse(t); }catch(e){ return {ok:false, status:r.status, text:t}; }
      });
    }
    return r.json();
  });
}
function post(p,body){ return api(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})}); }
function fmtSz(n){ if(!n)return ''; var u=['B','KB','MB','GB']; var i=0; while(n>=1024&&i<3){n/=1024;i++;} return n.toFixed(i?1:0)+' '+u[i]; }
function fmtD(s){ s=Math.max(0,Math.floor(s||0)); var m=Math.floor(s/60); var h=Math.floor(m/60); m=m%60; s=s%60; return (h?h+':':'')+(h&&m<10?'0':'')+m+':'+(s<10?'0':'')+s; }
function esc(s){ return String(s||'').replace(/[<>&"]/g,function(c){ return {'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;'}[c]; }); }
var SEL={push:null, lib:null};

// 标签
document.querySelectorAll('.tabs button').forEach(function(b){
  b.onclick=function(){
    document.querySelectorAll('.tabs button').forEach(function(x){x.classList.remove('on')});
    b.classList.add('on');
    document.querySelectorAll('.tabc').forEach(function(c){c.classList.add('hidden')});
    $('tab-'+b.getAttribute('data-tab')).classList.remove('hidden');
    var t=b.getAttribute('data-tab');
    if(t==='dev') loadDev(); if(t==='lib') loadLib(); if(t==='ctl') loadCtl(); if(t==='mgr') loadMgr();
  };
});

// ================= 视频直推 =================
var cur=null;
$('btnPick').onclick=function(){ $('fileIn').click(); };
$('fileIn').onchange=function(){
  var f=this.files&&this.files[0]; if(!f) return;
  var body={op:'open',name:f.name,size:f.size,type:f.type||''};
  if(cur&&cur.grantId) body.grantId=cur.grantId;
  post('/cast/api/input',body).then(function(r){
    if(!r.ok){ T('打开失败：'+(r.error||'未知')); return; }
    cur={grantId:r.grantId,size:f.size,name:f.name,file:f};
    $('pushVideoWrap').classList.remove('hidden');
    // 预览直接用本地文件（object URL）：不占电脑/隧道带宽，也不用等上传完，
    // 电视那边是电视自己按 Range 从电脑拉流
    var pv=$('pv');
    try{ if(pv._omb){ URL.revokeObjectURL(pv._omb); } }catch(e){}
    try{ pv._omb=URL.createObjectURL(f); pv.src=pv._omb; }
    catch(e){ pv.src='/cast/video/'+r.grantId+'/'+encodeURIComponent(f.name); }
    $('pushBox').innerHTML='<span class="tag">已选</span>'+esc(f.name)+' · '+fmtSz(f.size);
    $('pvInfo').textContent='正在传给电脑…';
    post('/cast/api/input',{op:'publish',grantId:r.grantId,title:f.name.replace(/\.[^.]+$/,'')}).then(function(p){
      if(p.ok) $('pvInfo').textContent='已就绪 · '+fmtSz(f.size);
    });
    startFeeder(f, r.grantId, r.size);
  }).catch(function(e){ T('失败：'+e); });
};
var feedStop=false, feedGen=0;
function startFeeder(f, gid, size){
  feedGen++; var gen=feedGen; feedStop=false;
  var off=0, CH=256*1024, total=f.size||size||0;
  (function next(){
    if(feedStop || gen!==feedGen) return;
    if(off>=total){ post('/cast/api/input',{op:'eof',grantId:gid,size:off}).catch(function(){}); return; }
    f.slice(off,off+CH).arrayBuffer().then(function(buf){
      if(feedStop || gen!==feedGen) return;
      var hdrs={'Content-Type':'application/octet-stream','X-Grant':gid,
          'X-Offset':String(off),'X-Total':String(total)};
      var step;
      if(RPC){
        step=rpcCall('POST','/cast/api/input',hdrs,toB64(new Uint8Array(buf))).then(function(r){
          if(!r.ok) throw new Error('HTTP '+(r.status||'?'));
        });
      } else {
        step=fetch('/cast/api/input',{method:'POST',headers:hdrs,body:buf}).then(function(r){
          if(!r.ok) throw new Error('HTTP '+r.status);
        });
      }
      return step.then(function(){
          off+=buf.byteLength;
          if(off<total) next(); else post('/cast/api/input',{op:'eof',grantId:gid,size:off}).catch(function(){});
        });
    }).catch(function(e){ T('传输中断：'+e); });
  })();
}
// 电视全屏适配开关（localStorage 持久化）
var fillEnabled=true, fillMode='crop';
try{ fillEnabled=(localStorage.getItem('ph_fill')!=='0'); fillMode=localStorage.getItem('ph_fill_mode')||'crop'; }catch(e){}
function applyFillUI(){
  fillEnabled = fillMode!=='off';
  try{ localStorage.setItem('ph_fill', fillEnabled?'1':'0'); localStorage.setItem('ph_fill_mode', fillMode); }catch(e){}
  if($('fillMode')) $('fillMode').value=fillMode;
  if($('barFit')) $('barFit').textContent='全屏适配:'+(fillEnabled?'开':'关');
}
if($('fillMode')) $('fillMode').onchange=function(){ fillMode=this.value; applyFillUI(); T(fillEnabled?('全屏适配：'+this.options[this.selectedIndex].text):'已关闭全屏适配'); };
if($('barFit')) $('barFit').onclick=function(){ fillMode=(fillEnabled?'off':'crop'); applyFillUI(); T(fillEnabled?'全屏适配已开：按电视屏幕分辨率自动铺满':'已关闭全屏适配',1200); };
applyFillUI();
function fillCfg(){ return {fill_mode:fillMode, fill_enabled:(fillMode!=='off')}; }
$('btnPlay').onclick=function(){
  if(!cur){ T('先选一个视频文件'); return; }
  var dev=SEL.push&&SEL.push.id?SEL.push.id:'';
  post('/cast/api/input',Object.assign({op:'play',grantId:cur.grantId,title:cur.name.replace(/\.[^.]+$/,''),device:dev},fillCfg())).then(function(r){
    T(r.ok?('已投到 '+(r.device||'电视')):('投屏失败：'+(r.error||'请先在「电视设备」里搜索到电视')))
  }).catch(function(e){ T('投屏失败：'+e); });
};
$('btnStop').onclick=function(){
  feedStop=true; feedGen++;
  $('pushVideoWrap').classList.add('hidden');
  try{ if($('pv')._omb){ URL.revokeObjectURL($('pv')._omb); $('pv')._omb=null; } }catch(e){}
  $('pv').removeAttribute('src');
  $('pushBox').textContent='已停止，可重新选择视频';
  post('/cast/api/input',{op:'stop'}).catch(function(){});
};

// ================= 媒体库 =================
var libFolder='';
function loadLib(){
  // 根目录传 folder=*（列出全部媒体）+ 顶层文件夹；进入某个文件夹后只列该文件夹内容
  var fq=libFolder?('folder='+encodeURIComponent(libFolder)):'folder=*';
  api('/cast/api/media?kind=video&'+fq+'&rescan=1').then(function(r){
    var h='';
    (r.folders||[]).forEach(function(f){
      h+='<div class="folder" data-dir="'+esc(f.path)+'">📁 '+esc(f.name)+'</div>';
    });
    (r.items||[]).forEach(function(it){
      h+='<div class="it" data-id="'+it.id+'" data-url="'+esc(it.url)+'" data-title="'+esc(it.title)+'" data-folder="'+esc(it.folder)+'"><span class="ic">🎬</span><div class="nm">'+esc(it.title)+'<div class="muted" style="font-size:11px">'+esc(it.folder)+'</div></div><span class="sz">'+fmtSz(it.size)+'</span></div>';
    });
    if(!h) h='<div class="muted" style="padding:10px 4px">还没有视频：在上面添加文件夹（如 D:\\电影）后刷新</div>';
    $('libList').innerHTML=h;
    $('libPath').innerHTML=libFolder?('当前目录：'+esc(libFolder)+' <button id="btnLibRoot" style="padding:2px 8px;font-size:11px;margin-left:6px">返回全部</button>'):'当前目录：全部';
    var br=$('btnLibRoot'); if(br){ br.onclick=function(){ libFolder=''; loadLib(); }; }
    $('libList').querySelectorAll('.folder').forEach(function(el){ el.onclick=function(){ libFolder=el.getAttribute('data-dir'); loadLib(); }; });
    $('libList').querySelectorAll('.it').forEach(function(el){ el.onclick=function(){
      $('libList').querySelectorAll('.it').forEach(function(x){x.classList.remove('sel')});
      el.classList.add('sel');
      SEL.lib={id:el.getAttribute('data-id'),title:el.getAttribute('data-title'),url:el.getAttribute('data-url')};
      $('barTxt').textContent='已选：'+SEL.lib.title;
    };});
  }).catch(function(e){ $('libList').innerHTML='<div class="muted">加载失败：'+esc(e)+'</div>'; });
  api('/cast/api/dirs').then(function(r){
    var d=(r.dirs||[]).map(function(x){return '<span class="tag">'+esc(x)+'</span>'}).join(' ');
    $('dirs').innerHTML=d||'<span class="muted">未添加媒体目录</span>';
  }).catch(function(){});
}
$('btnAdd').onclick=function(){
  var d=$('dirIn').value.trim(); if(!d){ T('先填文件夹路径'); return; }
  api('/cast/api/dirs?add='+encodeURIComponent(d)).then(function(r){ $('dirIn').value=''; T('已添加，共 '+(r.count||0)+' 个媒体文件'); loadLib(); });
};
$('btnRescan').onclick=loadLib;
$('btnPlaySel').onclick=function(){
  if(!SEL.lib){ T('先在列表里选一个视频'); return; }
  var dev=SEL.push&&SEL.push.id?SEL.push.id:'';
  post('/cast/api/play',Object.assign({id:SEL.lib.id,device:dev},fillCfg())).then(function(r){
    T(r.ok?('已在 '+(r.device||'电视')+' 上播放：'+SEL.lib.title+(r.fit?('（'+r.fit+'）'):'')):('投屏失败：'+(r.error||'未发现电视渲染器')));
  }).catch(function(e){ T('投屏失败：'+e); });
};

// ================= 设备 =================
var devTimer=null;
function loadDev(){
  api('/cast/api/status').then(function(r){
    if(r.running) st.classList.remove('off'); else st.classList.add('off');
    st.textContent=r.running?('服务在线 · '+(r.ip||'')):'电脑端未启动投屏服务';
    var d=r.devices||[], h='';
    if(!d.length){
      h='<div class="muted" style="padding:8px 2px">没搜到 DLNA 电视：确认电视和电脑在同一 Wi-Fi，并在电视上打开「媒体 / 投屏」类应用；也可在下面用 adb 连接 Android 电视。</div>';
    } else {
      d.forEach(function(x){
        var sel=SEL.push&&SEL.push.id===x.id?' sel':'';
        h+='<div class="it'+sel+'" data-dev="'+esc(x.id)+'"><span class="ic">📺</span><div class="nm">'+esc(x.name)+' <span class="muted" style="font-size:11px">'+esc(x.ip)+'</span><div class="muted" style="font-size:11px">'+esc((x.st||[]).slice(0,2).join(' · ')||x.kind||'')+'</div></div>'+(x.kind==='renderer'?'<span class="sz">可投屏</span>':'')+'</div>';
      });
    }
    $('devList').innerHTML=h;
    $('devList').querySelectorAll('.it').forEach(function(el){ el.onclick=function(){
      $('devList').querySelectorAll('.it').forEach(function(x){x.classList.remove('sel')});
      el.classList.add('sel');
      var ip=el.getAttribute('data-dev'), nm=el.querySelector('.nm').childNodes[0].textContent;
      SEL.push={id:ip,name:nm}; T('已选电视：'+nm,1200);
      $('barTxt').textContent='目标电视：'+nm;
    };});
    var ad=r.adb_devices||[], ah='';
    if(!ad.length){
      ah='<div class="muted" style="padding:6px 2px">未连接。电视需打开「开发者选项 → ADB 调试」；同一 Wi-Fi 下网络 ADB 端口一般是 5555（部分品牌是随机端口，填电视屏幕上显示的）。</div>';
    } else {
      ad.forEach(function(x){ ah+='<div class="it" data-adb="'+esc(x.serial)+'"><span class="ic">📱</span><div class="nm">'+esc(x.name||'Android 电视')+' <span class="muted" style="font-size:11px">'+esc(x.serial)+'</span></div></div>'; });
    }
    $('adbList').innerHTML=ah;
    $('adbList').querySelectorAll('.it').forEach(function(el){ el.onclick=function(){ ctlSerial=el.getAttribute('data-adb'); $('ctlDev').innerHTML='<span class="tag">当前电视</span>'+esc(ctlSerial); loadApps(); if($('tab-mgr')&&!$('tab-mgr').classList.contains('hidden')) loadMgr(); T('已选 adb 电视',1000); }; });
    if(!ctlSerial && ad.length){ ctlSerial=ad[0].serial; }
    if($('ctlDev')) $('ctlDev').innerHTML=ctlSerial?('<span class="tag">当前电视</span>'+esc(ctlSerial)):'未连接 Android 电视（先到「电视设备」页 adb 连接）';
    if($('mgrDev')) $('mgrDev').innerHTML=ctlSerial?('<span class="tag">当前电视</span>'+esc(ctlSerial)):'未连接 Android 电视（先到「电视设备」页 adb 连接）';
  }).catch(function(){ st.classList.add('off'); st.textContent='连接不到电脑端服务'; });
}
$('btnSearch').onclick=function(){ $('devList').textContent='正在搜索局域网电视…'; api('/cast/api/devices?scan=1').then(function(){ loadDev(); T('搜索完成',900); }); };
$('btnAdbConn').onclick=function(){
  var ip=$('adbIp').value.trim(); if(!ip){ T('先填电视 IP'); return; }
  post('/cast/api/adb/connect',{address:ip}).then(function(r){ T(r.ok?'ADB 连接成功':('连接失败：'+(r.text||''))); loadDev(); });
};

// ================= 遥控器 =================
var ctlSerial='';
function loadCtl(){ loadDev(); }
function loadApps(){
  if(!ctlSerial){ $('appList').innerHTML='<div class="muted" style="padding:8px">先连接 Android 电视</div>'; return; }
  $('appList').innerHTML='<div class="muted" style="padding:8px">读取电视 App 列表…</div>';
  api('/cast/api/adb/apps?serial='+encodeURIComponent(ctlSerial)).then(function(r){
    var h='';(r.apps||[]).forEach(function(a){
      h+='<div class="it" data-pkg="'+esc(a.package)+'"><span class="ic">▶</span><div class="nm">'+esc(a.name||a.package)+'<div class="muted" style="font-size:11px">'+esc(a.package)+'</div></div></div>';
    });
    $('appList').innerHTML=h||'<div class="muted" style="padding:8px">电视上没有可启动的 App</div>';
    $('appList').querySelectorAll('.it').forEach(function(el){ el.onclick=function(){
      post('/cast/api/adb/launch',{serial:ctlSerial,pkg:el.getAttribute('data-pkg')}).then(function(r){ T(r.ok?'已在电视上打开':'启动失败：'+(r.error||'')); });
    };});
  }).catch(function(){ $('appList').innerHTML='<div class="muted">读取失败</div>'; });
}
document.querySelectorAll('.dpad button,.pad button').forEach(function(b){
  b.onclick=function(){
    var k=b.getAttribute('data-k'); if(!k) return;
    if(!ctlSerial){ T('先在「电视设备」页 adb 连接电视'); return; }
    post('/cast/api/adb/key',{serial:ctlSerial,key:k}).then(function(r){ if(!r.ok) T('失败：'+(r.error||'')); }).catch(function(){});
  };
});

// ================= 电视管理（安装 / 卸载 / 清缓存） =================
function loadMgr(){
  if(!ctlSerial){
    // 直接切到本页时还没选过 adb 电视：先刷新设备列表（会自动选中第一台 adb 设备），稍后再重试
    loadDev();
    setTimeout(function(){
      if(ctlSerial){ loadMgr(); return; }
      if($('mgrDev')) $('mgrDev').innerHTML='未连接 Android 电视（先到「电视设备」页 adb 连接）';
      if($('mgrStor')) $('mgrStor').textContent='';
      if($('mgrApps')) $('mgrApps').innerHTML='<div class="muted" style="padding:8px">先连接 Android 电视</div>';
    }, 600);
    return;
  }
  $('mgrDev').innerHTML='<span class="tag">当前电视</span>'+esc(ctlSerial);
  loadMgrStorage(); loadMgrApps();
}
function loadMgrStorage(){
  if(!ctlSerial) return;
  $('mgrStor').textContent='读取存储信息…';
  api('/cast/api/adb/storage?serial='+encodeURIComponent(ctlSerial)).then(function(r){
    if(!r||!r.ok){ $('mgrStor').textContent='读取存储失败：'+(r&&r.error||'未知'); return; }
    var h='';
    if(r.total){ h+='<div>存储空间：已用 '+fmtSz(r.used)+' / 共 '+fmtSz(r.total)+'，剩余 '+fmtSz(r.free)+'</div>'; }
    if(r.cache){ h+='<div style="margin-top:4px">应用缓存占用：<b style="color:#fbd38d">'+fmtSz(r.cache)+'</b></div>'; }
    if(r.app_data){ h+='<div>应用数据：'+fmtSz(r.app_data)+' · 应用大小：'+fmtSz(r.app_size||0)+'</div>'; }
    if(!h) h='存储信息为空';
    $('mgrStor').innerHTML=h;
  }).catch(function(e){ $('mgrStor').textContent='读取存储失败：'+e; });
}
function confirmBox(msg){
  return window.confirm(msg);
}
function loadMgrApps(){
  if(!ctlSerial){ $('mgrApps').innerHTML='<div class="muted" style="padding:8px">先连接 Android 电视</div>'; return; }
  $('mgrApps').innerHTML='<div class="muted" style="padding:8px">读取电视 App 列表…</div>';
  api('/cast/api/adb/apps?serial='+encodeURIComponent(ctlSerial)).then(function(r){
    var apps=(r&&r.apps)||[]; var h='';
    apps.forEach(function(a){
      var pkg=a.package||'';
      h+='<div class="it" style="cursor:default" data-pkg="'+esc(pkg)+'"><span class="ic">📦</span><div class="nm">'+esc(a.name||pkg)+'<div class="muted" style="font-size:11px">'+esc(pkg)+'</div></div>'+
        '<button class="warn" data-act="clear" style="padding:6px 9px;font-size:11px">清缓存</button>'+
        '<button style="padding:6px 9px;font-size:11px" data-act="launch">打开</button>'+
        '<button style="padding:6px 9px;font-size:11px;color:#f59a9a;border-color:#4a2a30" data-act="del">卸载</button></div>';
    });
    $('mgrApps').innerHTML=h||'<div class="muted" style="padding:8px">电视上没有可管理的 App</div>';
    $('mgrApps').querySelectorAll('.it').forEach(function(el){
      var pkg=el.getAttribute('data-pkg');
      el.querySelectorAll('button').forEach(function(btn){
        btn.onclick=function(ev){
          ev.stopPropagation();
          var act=btn.getAttribute('data-act');
          if(act==='launch'){
            post('/cast/api/adb/launch',{serial:ctlSerial,pkg:pkg}).then(function(r){ T(r.ok?'已在电视上打开':'启动失败：'+(r.error||'')); });
            return;
          }
          if(act==='del'){
            if(!confirmBox('确定从电视卸载「'+(pkg)+'」吗？')) return;
            btn.disabled=true; btn.textContent='卸载中…';
            post('/cast/api/adb/uninstall',{serial:ctlSerial,pkg:pkg}).then(function(r){
              T(r.ok?'已卸载：'+pkg:('卸载失败：'+(r.error||'')));
              loadMgrApps(); loadMgrStorage();
            }).catch(function(e){ btn.disabled=false; btn.textContent='卸载'; T('卸载失败：'+e); });
            return;
          }
          if(act==='clear'){
            if(!confirmBox('清理「'+pkg+'」的缓存？')) return;
            btn.disabled=true; btn.textContent='清理中…';
            post('/cast/api/adb/clearcache',{serial:ctlSerial,pkg:pkg}).then(function(r){
              if(r&&r.ok){ T('已清理缓存：'+pkg); btn.disabled=false; btn.textContent='清缓存'; loadMgrStorage(); return; }
              if(r&&r.need_full){
                var msg='这台设备不支持只清缓存；是否改为「清除数据」？\n（会清空该 App 的数据和缓存，下次打开需重新登录/设置）';
                if(confirmBox(msg)){
                  post('/cast/api/adb/cleardata',{serial:ctlSerial,pkg:pkg}).then(function(r2){
                    T(r2&&r2.ok?'已清除数据：'+pkg:('清除失败：'+(r2&&r2.error||'')));
                    btn.disabled=false; btn.textContent='清缓存'; loadMgrStorage();
                  });
                } else { btn.disabled=false; btn.textContent='清缓存'; T('已取消',900); }
                return;
              }
              T('清理缓存失败：'+(r&&r.error||''));
              btn.disabled=false; btn.textContent='清缓存';
            }).catch(function(e){ btn.disabled=false; btn.textContent='清缓存'; T('清理缓存失败：'+e); });
          }
        };
      });
    });
  }).catch(function(){ $('mgrApps').innerHTML='<div class="muted">读取失败</div>'; });
}
$('btnStor').onclick=function(){ loadMgrStorage(); };
$('btnTrim').onclick=function(){
  if(!ctlSerial){ T('先在「电视设备」页 adb 连接电视'); return; }
  if(!confirmBox('清理电视上所有 App 的缓存？（部分电视可能不支持）')) return;
  var btn=this; btn.disabled=true; btn.textContent='清理中…';
  post('/cast/api/adb/clearcache',{serial:ctlSerial,all:true}).then(function(r){
    btn.disabled=false; btn.textContent='一键清缓存（全部 App）';
    T(r&&r.ok?'已清理缓存':('清理失败：'+(r&&r.error||'设备不支持'))); loadMgrStorage();
  }).catch(function(e){ btn.disabled=false; btn.textContent='一键清缓存（全部 App）'; T('清理失败：'+e); });
};
$('btnPickApk').onclick=function(){ $('apkIn').click(); };
$('apkIn').onchange=function(){
  var f=this.files&&this.files[0]; if(!f) return;
  if(!ctlSerial){ T('先在「电视设备」页 adb 连接电视'); return; }
  $('apkInfo').textContent=f.name+' · '+fmtSz(f.size);
  post('/cast/api/input',{op:'open',name:f.name,size:f.size,type:f.type||'application/vnd.android.package-archive'}).then(function(r){
    if(!r.ok){ T('打开失败：'+(r.error||'')); return; }
    var gid=r.grantId, off=0, CH=256*1024, total=f.size||0;
    $('apkProgBox').style.display='block'; $('apkProg').style.width='0%';
    $('apkHint').textContent='正在上传 APK 到电脑…';
    (function next(){
      if(off>=total){ uploadDone(gid,total); return; }
      f.slice(off,off+CH).arrayBuffer().then(function(buf){
        var hdrs={'Content-Type':'application/octet-stream','X-Grant':gid,'X-Offset':String(off),'X-Total':String(total)};
        var step;
        if(RPC){ step=rpcCall('POST','/cast/api/input',hdrs,toB64(new Uint8Array(buf))).then(function(r){ if(!r.ok) throw new Error('HTTP '+(r.status||'?')); }); }
        else { step=fetch('/cast/api/input',{method:'POST',headers:hdrs,body:buf}).then(function(r){ if(!r.ok) throw new Error('HTTP '+r.status); }); }
        return step.then(function(){
          off+=buf.byteLength;
          $('apkProg').style.width=Math.round(off/Math.max(1,total)*100)+'%';
          if(off<total) next(); else uploadDone(gid,off);
        });
      }).catch(function(e){ $('apkHint').textContent='上传失败：'+e; });
    })();
  }).catch(function(e){ T('上传失败：'+e); });
};
function uploadDone(gid,size){
  post('/cast/api/input',{op:'eof',grantId:gid,size:size}).catch(function(){});
  $('apkHint').textContent='上传完成，正在安装到电视…';
  post('/cast/api/adb/install',{serial:ctlSerial,grantId:gid}).then(function(r){
    $('apkProgBox').style.display='none';
    $('apkHint').textContent=r.ok?('安装成功：'+(r.name||'')):('安装失败：'+(r.text||r.error||'未知'));
    T(r.ok?'已安装到电视':('安装失败：'+(r.text||r.error||'')), 3000);
    loadMgrApps(); loadMgrStorage();
  }).catch(function(e){ $('apkHint').textContent='安装失败：'+e; });
}

// ================= 电视播放远程控制 =================
function ctl(action, value){
  var dev=SEL.push&&SEL.push.id?SEL.push.id:'';
  return post('/cast/api/ctl',{action:action,value:value,device:dev}).then(function(r){
    if(!r.ok&&r.error) T('电视控制失败：'+r.error);
    return r;
  }).catch(function(e){ T('电视控制失败：'+e); return {ok:false}; });
}
var pausedUI=false;
$('barPlay').onclick=function(){
  pausedUI=!pausedUI;
  ctl(pausedUI?'pause':'play').then(function(r){
    if(r.ok){ $('barPlay').textContent=pausedUI?'▶':'⏸'; T(pausedUI?'已暂停':'继续播放',900); }
  });
};
$('barStop').onclick=function(){ pausedUI=false; $('barPlay').textContent='▶'; ctl('stop').then(function(r){ if(r.ok) T('已停止',900); }); };
$('barBack').onclick=function(){ ctl('seekrel',-30); };
$('barFwd').onclick=function(){ ctl('seekrel',30); };
$('barProgBox').onclick=function(ev){
  var box=this.getBoundingClientRect();
  var ratio=Math.max(0,Math.min(1,(ev.clientX-box.left)/Math.max(1,box.width)));
  var n=window.__lastNow;
  if(!n||!n.duration){ T('先让电视播放当前视频，再拖动进度',1400); return; }
  ctl('seek', Math.round(n.duration*ratio));
};
// ================= 状态轮询 =================
function poll(){
  api('/cast/api/status').then(function(r){
    st.textContent=r.running?('服务在线 · '+(r.ip||'')):'电脑端未启动投屏服务';
    st.classList.toggle('off', !r.running);
    var n=r.now;
    window.__lastNow=n||null;
    if(n){
      $('barTxt').textContent='正在播放：'+(n.title||n.track||'')+(n.fit?(' · '+n.fit):'');
      var pct=n.duration?Math.min(100,Math.round(n.position/n.duration*100)):0;
      $('barProg').style.width=pct+'%';
      $('barPos').textContent=(n.paused?'已暂停 · ':'')+fmtD(n.position)+(n.duration?' / '+fmtD(n.duration):'');
    } else {
      // 电视已停止（或会话被清空）→ 复位底栏，不再残留「正在播放」
      $('barTxt').textContent='未在播放'; $('barProg').style.width='0'; $('barPos').textContent='';
      $('barPlay').textContent='▶'; pausedUI=false;
    }
  }).catch(function(){ st.classList.add('off'); st.textContent='连接不到电脑端服务'; });
}
poll(); loadDev(); setInterval(poll, 2000);
// DLNA 投屏时电脑端拿不到电视进度 → 轮询时顺手读一次电视进度，让进度条/时间跟着走
setInterval(function(){
  if(!window.__lastNow || !window.__lastNow.device || !window.__lastNow.control) return;
  ctl('position').then(function(r){
    if(!r||!r.ok) return;
    var n=window.__lastNow; if(!n) return;
    if(r.duration) n.duration=r.duration;
    n.position=r.position||0;
  });
}, 2100);
window.__cast={state:function(){return {sel:SEL,cur:cur,ctl:ctlSerial};}};
})();
</script></body></html>"""

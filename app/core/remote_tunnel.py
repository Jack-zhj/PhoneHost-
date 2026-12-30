"""公网远程访问隧道：把本机「手机控制电脑」页面服务暴露到公网，只要双方能上网就能互相访问。

实现方式（按优先级自动尝试，只依赖系统自带能力，无需管理员权限、无需注册账号）：
1. SSH 反向隧道（`ssh -R 80:127.0.0.1:<port>`），服务商依次尝试：
   - serveo.net                → https://<随机子域>.serveousercontent.com
   - localhost.run             → https://<随机子域>.lhr.life
   - pinggy.io (ssh -p 443)    → https://<随机子域>.a.free.pinggy.link
   服务商分配公网地址后，其边缘节点把公网 HTTPS 流量转发回本机端口。
2. cloudflared quick tunnel（内置 `vendor/cloudflared/cloudflared.exe`，作为兜底）。

对外行为：
- 构造 `RemoteTunnel(port, on_url, on_log, on_stop, token)`，调用 `start()` 后在后台线程里
  启动隧道进程、解析出公网地址后通过 `on_url(url)` 回调；隧道进程意外退出会自动换下一个
  方案重试（最多 3 轮）。
- `stop()` 结束隧道进程，并回调 `on_stop()`。
- 公网地址是 https，页面内 JS 会自动用 wss:// 连接，无需改动手机端页面。
- 访问令牌：`token` 由调用方生成并同时写入 ReverseServer.access_token；公网地址形如
  `https://xxx/?k=<token>`，没有令牌的公网请求会被 ReverseServer 拒绝（403）。
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, List, Optional, Tuple


# 隧道服务商定义：(名称, ssh 参数模板（不含可执行文件）, 公网地址正则)
_PROVIDERS: List[Tuple[str, List[str], str]] = [
    (
        "serveo.net",
        ["-R", "80:127.0.0.1:{port}", "serveo.net"],
        r"https://[a-z0-9\-]+\.serveousercontent\.com",
    ),
    (
        "localhost.run",
        ["-R", "80:127.0.0.1:{port}", "localhost.run"],
        r"https://[a-z0-9\-]+\.lhr\.life",
    ),
    (
        "pinggy.io",
        ["-p", "443", "-R", "0:127.0.0.1:{port}", "a.pinggy.io"],
        r"https://[a-z0-9\-]+\.(?:a\.free\.pinggy\.link|pinggy\.link)",
    ),
]

# cloudflared 输出里的公网地址（trycloudflare 快速隧道）
_CF_URL_RE = re.compile(r"https://[a-z0-9\-]+\.trycloudflare\.com")

_CREATE_NO_WINDOW = 0x08000000


def _find_ssh() -> Optional[str]:
    """定位系统 OpenSSH 客户端（Windows 10/11 自带，或 Git 附带）。"""
    cands: List[str] = []
    if os.name == "nt":
        cands += [
            os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe"),
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "OpenSSH", "ssh.exe"),
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Git", "usr", "bin", "ssh.exe"),
        ]
    w = shutil.which("ssh")
    if w:
        cands.append(w)
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def _find_cloudflared() -> Optional[str]:
    """定位 cloudflared.exe：打包后在 _MEIPASS/cloudflared，开发时在项目 vendor/cloudflared。"""
    cands: List[str] = []
    base = getattr(sys, "_MEIPASS", None)
    if base:
        cands.append(os.path.join(base, "cloudflared", "cloudflared.exe"))
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    cands.append(os.path.join(here, "vendor", "cloudflared", "cloudflared.exe"))
    if base:
        cands.append(os.path.join(os.path.dirname(sys.executable), "vendor", "cloudflared", "cloudflared.exe"))
    w = shutil.which("cloudflared")
    if w:
        cands.append(w)
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def find_cloudflared() -> Optional[str]:
    return _find_cloudflared()


class RemoteTunnel:
    """把本机 HTTP/WS 服务通过 SSH 反向隧道（或 cloudflared）暴露为公网 https 地址。"""

    def __init__(self, port: int,
                 on_url: Optional[Callable[[str], None]] = None,
                 on_log: Optional[Callable[[str], None]] = None,
                 on_stop: Optional[Callable[[], None]] = None,
                 token: str = ""):
        self.port = int(port)
        self.on_url = on_url
        self.on_log = on_log
        self.on_stop = on_stop
        self.token = token or secrets.token_urlsafe(6)
        self.url: str = ""              # 公网根地址，如 https://xxx.serveousercontent.com
        self.access_url: str = ""       # 带访问令牌的完整地址（给用户打开 / 扫码）
        self.provider: str = ""
        self.running = False
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._drain: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 日志
    def _emit(self, text: str):
        if self.on_log:
            try:
                self.on_log(text)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        if self.running:
            return True
        if not (1 <= self.port <= 65535):
            self._emit("## 远程访问启动失败：端口无效")
            return False
        self._stop.clear()
        self.running = True
        self._thread = threading.Thread(target=self._run, name="remote-tunnel", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        self.running = False
        self._kill_proc()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=4)
        self._thread = None
        self.url = ""
        self.access_url = ""
        self.provider = ""
        try:
            if self.on_stop:
                self.on_stop()
        except Exception:  # noqa: BLE001
            pass

    def _kill_proc(self):
        with self._lock:
            p = self._proc
            self._proc = None
        if p is None:
            return
        try:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=2)
                except Exception:  # noqa: BLE001
                    try:
                        p.kill()
                    except Exception:  # noqa: BLE001
                        pass
            try:
                if p.stdin:
                    p.stdin.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                if p.stdout:
                    p.stdout.close()
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass

    @property
    def pid(self) -> int:
        with self._lock:
            p = self._proc
            return int(p.pid) if p is not None and p.poll() is None else 0

    # ------------------------------------------------------------------ 隧道主循环
    def _run(self):
        try:
            ssh = _find_ssh()
            cf = _find_cloudflared()
            attempts: List[Tuple[str, str, str, List[str], str]] = []
            if ssh:
                for name, args, pat in _PROVIDERS:
                    attempts.append(("ssh", name, ssh, args, pat))
            if cf:
                attempts.append(("cloudflared", "cloudflared", cf, [], ""))
            if not attempts:
                self._emit("## 远程访问不可用：未找到系统 OpenSSH（ssh.exe）与 cloudflared")
                return

            # 最多 3 轮；每轮里按顺序尝试各服务商，第一个成功拿到公网地址的就用
            for _round in range(3):
                if self._stop.is_set():
                    break
                used = None
                for kind, name, exe, args, pat in attempts:
                    if self._stop.is_set():
                        break
                    if self._try_one(kind, name, exe, args, pat):
                        used = (kind, name, exe, args, pat)
                        break
                if self._stop.is_set():
                    break
                if used is None:
                    time.sleep(1.5)
                    continue
                # 已建立：等待隧道进程退出（断开就换下一个方案重连）
                self._wait_proc()
                if self._stop.is_set():
                    break
                self._emit(f"## 公网隧道断开（{used[1]}），正在自动重连…")
                time.sleep(1.2)
            if not self._stop.is_set():
                self._emit("## 公网隧道暂时不可用（服务商限流或网络受限），请稍后重试；局域网 / 蓝牙连接不受影响")
        except Exception as e:  # noqa: BLE001
            self._emit(f"## 远程访问异常：{e}")
        finally:
            self._kill_proc()
            self.running = False
            self.url = ""
            self.access_url = ""
            self.provider = ""
            if not self._stop.is_set() and self.on_stop:
                try:
                    self.on_stop()
                except Exception:  # noqa: BLE001
                    pass

    def _build_cmd(self, kind: str, exe: str, args: List[str]):
        if kind == "ssh":
            cmd = [exe, "-tt",
                   "-o", "StrictHostKeyChecking=no",
                   "-o", "UserKnownHostsFile=/dev/null",
                   "-o", "ConnectTimeout=15",
                   "-o", "ServerAliveInterval=20",
                   "-o", "ServerAliveCountMax=3",
                   "-o", "ExitOnForwardFailure=yes"] + [a.format(port=self.port) for a in args]
            return cmd
        return [exe, "tunnel", "--url", f"http://127.0.0.1:{self.port}", "--no-autoupdate"]

    def _try_one(self, kind: str, name: str, exe: str, args: List[str], pat: str) -> bool:
        """启动一个隧道进程并等它输出公网地址；成功返回 True（此时进程仍在运行）。"""
        self._emit(f"## 正在通过 {name} 建立公网隧道…")
        cmd = self._build_cmd(kind, exe, args)
        regex = re.compile(pat) if pat else _CF_URL_RE
        try:
            env = dict(os.environ)
            env.setdefault("TERM", "xterm")
            proc = subprocess.Popen(
                cmd,
                # ssh 需要保留 stdin 管道：-tt 分配伪终端，DEVNULL 会立刻 EOF 断开
                stdin=subprocess.PIPE if kind == "ssh" else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                env=env,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as e:  # noqa: BLE001
            self._emit(f"## {name} 启动失败：{e}")
            return False
        with self._lock:
            self._proc = proc

        deadline = time.time() + 35.0
        buf = b""
        url = ""
        try:
            while time.time() < deadline and not self._stop.is_set():
                if proc.poll() is not None:
                    try:
                        rest = proc.stdout.read() if proc.stdout else b""
                    except Exception:  # noqa: BLE001
                        rest = b""
                    buf += rest or b""
                    break
                try:
                    chunk = proc.stdout.read(1) if proc.stdout else b""
                except Exception:  # noqa: BLE001
                    chunk = b""
                if not chunk:
                    time.sleep(0.02)
                    continue
                buf += chunk
                if len(buf) > 131072:
                    buf = buf[-65536:]
                m = regex.search(buf.decode("utf-8", errors="replace"))
                if m:
                    url = m.group(0).rstrip("/")
                    break
            if url:
                self.url = url
                # serveo 对匿名隧道会在浏览器里插一页「Continue to Site」警告页；
                # 地址附带 serveo-skip-browser-warning=true 时它会 302 到干净地址并下发 cookie，用户无感知
                if "serveo" in name:
                    self.access_url = f"{url}/?k={self.token}&serveo-skip-browser-warning=true"
                else:
                    self.access_url = f"{url}/?k={self.token}"
                self.provider = name
                # 之后持续读走进程输出，避免管道写满把隧道卡住
                self._start_drain(proc)
                self._emit(f"## 公网隧道已建立（{name}）：{self.access_url}")
                self._emit("## 手机只要联网（Wi-Fi / 4G / 5G 均可）打开该地址，或在 App 里粘贴该地址即可远程控制")
                if self.on_url:
                    try:
                        self.on_url(self.access_url)
                    except Exception:  # noqa: BLE001
                        pass
                return True
            text = buf.decode("utf-8", errors="replace")
            hint = ""
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                low = line.lower()
                if any(k in low for k in ("429", "rate", "error", "failed", "denied", "permission", "too many")):
                    hint = line
            if hint:
                self._emit(f"## {name} 未分配公网地址：{hint[:120]}")
            else:
                self._emit(f"## {name} 未分配公网地址，换下一个隧道方案…")
        finally:
            if not url:
                self._kill_proc()
        return False

    def _start_drain(self, proc: subprocess.Popen):
        """后台线程持续读走隧道进程的 stdout/stderr，并在进程退出时清理。"""
        def _drain():
            try:
                out = proc.stdout
                if out is None:
                    return
                while True:
                    chunk = out.read(4096)
                    if not chunk:
                        break
            except Exception:  # noqa: BLE001
                pass
        t = threading.Thread(target=_drain, name="tunnel-drain", daemon=True)
        t.start()
        self._drain = t

    def _wait_proc(self):
        with self._lock:
            p = self._proc
        if p is None:
            return
        while not self._stop.is_set():
            if p.poll() is not None:
                return
            time.sleep(0.3)


def mask_token(url: str) -> str:
    """给日志显示用：隐藏访问令牌中间部分。"""
    if "k=" not in url:
        return url
    head, _, tok = url.partition("k=")
    if len(tok) <= 6:
        return url
    return f"{head}k={tok[:3]}…{tok[-2:]}"

"""公网远程访问隧道：把本机「手机控制电脑」页面服务暴露到公网，只要双方能上网就能互相访问。

实现方式（按优先级自动尝试，只依赖系统内置能力，无需管理员权限、无需注册账号）：
1. SSH 反向隧道（`ssh -R 80:127.0.0.1:<port>`），服务商依次尝试：
   - serveo.net（22 端口，失败自动改走 443） → https://<随机子域>.serveousercontent.com
   - pinggy.io（443 端口，免费）              → https://<随机子域>.free.pinggy.net / .run.pinggy-free.link
   - localhost.run（需 ssh 密钥才下发地址）   → https://<随机子域>.lhr.life
2. cloudflared quick tunnel（内置 `vendor/cloudflared/cloudflared.exe`，作为兜底）。

在「另一台电脑」上也能成功建立的关键处理（v0.6.1）：
- 独立后台读线程读取子进程输出（非阻塞）：旧版在主循环里用阻塞 `stdout.read(1)` 判超时，
  服务商输出分块到达时会卡死在 read 上、永不超时（实测 localhost.run 会卡 45s+ 拖死整条隧道）；
- 忽略目标机残留的 `~/.ssh/config`（`-F NUL`）并禁用密码/交互提示（`BatchMode=yes`），
  避免陌生电脑上的 ssh 配置或密码弹窗阻塞隧道；
- 内置 ssh.exe / ssh-keygen.exe（随 exe 打包到 `_MEIPASS/ssh/`）：目标电脑没装 OpenSSH
  （精简版系统/旧 Windows）也能建隧道；首次运行自动生成专用 ed25519 密钥（存配置目录，
  不碰用户 ~/.ssh），并显式 `-i` 传入，认证失败时自动换 443 端口重试；
- 匹配各服务商 2026-12 实测的真实域名（pinggy 免费隧道是 *.free.pinggy.net / *.run.pinggy-free.link）；
- 各服务商等待上限收紧，避免一个慢服务商耗尽整轮重试时间。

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

import base64
import hashlib
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import threading
import time
from typing import Callable, List, Optional, Tuple


# 隧道服务商定义：(名称, ssh 参数模板（不含可执行文件）, 公网地址正则)
# 正则必须覆盖各服务商真实分配的域名（2026-12 实测）：
#   serveo        https://<hex>-<ip>.serveousercontent.com
#   pinggy 免费   https://<名>.free.pinggy.net 或 https://<名>.run.pinggy-free.link
#   localhost.run https://<名>.lhr.life（需要 ssh 密钥；无密钥时只输出欢迎信息不下发地址）
_PROVIDERS: List[Tuple[str, List[str], str]] = [
    (
        "serveo.net",
        ["-R", "80:127.0.0.1:{port}", "serveo.net"],
        r"https://[a-z0-9\-]+\.serveousercontent\.com",
    ),
    (
        "pinggy.io",
        ["-p", "443", "-R", "0:127.0.0.1:{port}", "a.pinggy.io"],
        r"https://[a-z0-9\-]+\.(?:free\.pinggy\.net|run\.pinggy-free\.link|a\.free\.pinggy\.link|pinggy\.link)",
    ),
    (
        "localhost.run",
        ["-R", "80:127.0.0.1:{port}", "localhost.run"],
        r"https://[a-z0-9\-]+\.lhr\.life",
    ),
]

# 各服务商等待公网地址的上限（秒）
_TIMEOUTS = {"serveo.net": 18.0, "pinggy.io": 20.0, "localhost.run": 10.0}

# cloudflared 输出里的公网地址（trycloudflare 快速隧道）
_CF_URL_RE = re.compile(r"https://[a-z0-9\-]+\.trycloudflare\.com")

_CREATE_NO_WINDOW = 0x08000000

# Windows 加载器在 exe 依赖缺失/入口点缺失时会弹「无法定位程序输入点…」模态框并卡住进程；
# 调用方（PyInstaller 打包的 GUI 程序）设置 SEM_FAILCRITICALERRORS 可让子进程直接返回错误码。
_HARD_ERROR_FLAGS = 0x0001 | 0x0002   # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX
_BAD_RETCODES = {0xC0000135, 0xC0000139, 0xC000007B, 0xC0000142}   # DLL 缺失 / 入口点缺失 / 无效映像 / DLL 初始化失败


def _no_error_dialogs():
    """让子进程（ssh.exe 等）加载失败时直接返回错误码，不弹系统模态框。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetErrorMode(_HARD_ERROR_FLAGS)
    except Exception:  # noqa: BLE001
        pass


_DLL_ERR_KEYS = (
    "无法定位程序输入点",
    "procedure entry point",
    "entry point",
    "ordinal",
    "无法找到入口",
    "找不到指定的模块",
    "libcrypto",
    "0xc0000139",
    "0xc0000135",
    "0xc0000142",
    "0xc000007b",
)


def _looks_like_dll_error(text: str) -> bool:
    """判断输出是否是 Windows 加载器报的 DLL / 入口点错误（多种编码都试一下）。"""
    if not text:
        return False
    low = text.lower()
    return any(k in low for k in _DLL_ERR_KEYS)


def _find_ssh(exclude=None) -> Optional[str]:
    """定位 ssh 客户端：优先随 exe 打包的副本，其次系统 OpenSSH，最后 Git 附带。

    会先验证候选确实能运行（云电脑上系统里存在不兼容的 libcrypto.dll 时，ssh.exe 也可能
    被同名 DLL 抢加载而报「无法定位程序输入点」）；随包的 ssh 目录里已附带配套 libcrypto.dll。
    exclude 里的路径视为已损坏，不再返回。
    """
    ex = {os.path.normcase(os.path.abspath(p)) for p in (exclude or ())}
    cands: List[str] = []
    base = getattr(sys, "_MEIPASS", None)
    if base:
        cands.append(os.path.join(base, "ssh", "ssh.exe"))
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    cands.append(os.path.join(here, "vendor", "ssh", "ssh.exe"))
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
        if not c or not os.path.isfile(c):
            continue
        if os.path.normcase(os.path.abspath(c)) in ex:
            continue
        if _ssh_runs(c):
            return c
    return None


def _find_ssh_keygen() -> Optional[str]:
    """定位 ssh-keygen（首次生成专用临时密钥用）。"""
    cands: List[str] = []
    base = getattr(sys, "_MEIPASS", None)
    if base:
        cands.append(os.path.join(base, "ssh", "ssh-keygen.exe"))
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    cands.append(os.path.join(here, "vendor", "ssh", "ssh-keygen.exe"))
    if os.name == "nt":
        cands += [
            os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh-keygen.exe"),
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "OpenSSH", "ssh-keygen.exe"),
        ]
    w = shutil.which("ssh-keygen")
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


# ---------------------------------------------------------------------------
# 纯 Python 生成 OpenSSH ed25519 私钥
#
# 云电脑 / 精简系统上调用随包的 ssh-keygen.exe 会报「无法定位程序输入点 EVP_MD_CTX_new
# 于动态链接库 ...\ssh-keygen.exe 上」——这是因为 OpenSSH 依赖 libcrypto.dll，而系统里
# 存在不兼容的同名 DLL 被抢先加载。用纯 Python 生成私钥后完全不需要 ssh-keygen.exe：
# 只依赖 ssh.exe 本身（能连上就能用）。
# ---------------------------------------------------------------------------

_ED_P = 2 ** 255 - 19
_ED_D = (-121665 * pow(121666, _ED_P - 2, _ED_P)) % _ED_P
_ED_I = pow(2, (_ED_P - 1) // 4, _ED_P)


def _ed_xrecover(y: int) -> int:
    xx = ((y * y - 1) * pow(_ED_D * y * y + 1, _ED_P - 2, _ED_P)) % _ED_P
    x = pow(xx, (_ED_P + 3) // 8, _ED_P)
    if (x * x - xx) % _ED_P:
        x = (x * _ED_I) % _ED_P
    if x & 1:
        x = _ED_P - x
    return x


_ED_BY = (4 * pow(5, _ED_P - 2, _ED_P)) % _ED_P
_ED_B = (_ed_xrecover(_ED_BY), _ED_BY)


def _ed_add(p, q):
    x1, y1 = p
    x2, y2 = q
    t = (_ED_D * x1 * x2 * y1 * y2) % _ED_P
    return (((x1 * y2 + x2 * y1) * pow(1 + t, _ED_P - 2, _ED_P)) % _ED_P,
            ((y1 * y2 + x1 * x2) * pow(1 - t, _ED_P - 2, _ED_P)) % _ED_P)


def _ed_mul(p, e: int):
    r = (0, 1)
    while e:
        if e & 1:
            r = _ed_add(r, p)
        p = _ed_add(p, p)
        e >>= 1
    return r


def _ed_pubkey(seed: bytes) -> bytes:
    """从 32 字节私钥种子推出 32 字节公钥（ed25519 标准算法）。"""
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    x, y = _ed_mul(_ED_B, a)
    out = bytearray(y.to_bytes(32, "little"))
    out[31] |= (x & 1) << 7
    return bytes(out)


def _write_openssh_ed25519(path: str, comment: str = "phonehost") -> bool:
    """生成一个未加密的 OpenSSH ed25519 私钥文件（直接写盘，返回是否成功）。"""
    try:
        seed = secrets.token_bytes(32)
        pub = _ed_pubkey(seed)
        chk = int.from_bytes(secrets.token_bytes(4), "big")
        pub_blob = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + pub
        priv = (struct.pack(">II", chk, chk)
                + struct.pack(">I", 11) + b"ssh-ed25519"
                + struct.pack(">I", 32) + pub
                + struct.pack(">I", 64) + seed + pub
                + struct.pack(">I", len(comment)) + comment.encode("utf-8"))
        pad = 8 - (len(priv) % 8)
        if pad:
            priv += bytes(range(1, pad + 1))
        blob = (b"openssh-key-v1\0"
                + struct.pack(">I", 4) + b"none"       # ciphername
                + struct.pack(">I", 4) + b"none"       # kdfname
                + struct.pack(">I", 0)                 # kdfoptions
                + struct.pack(">I", 1)                 # number of keys
                + struct.pack(">I", len(pub_blob)) + pub_blob
                + struct.pack(">I", len(priv)) + priv)
        b64 = base64.b64encode(blob).decode("ascii")
        pem = ("-----BEGIN OPENSSH PRIVATE KEY-----\n"
               + "\n".join(b64[i:i + 70] for i in range(0, len(b64), 70))
               + "\n-----END OPENSSH PRIVATE KEY-----\n")
        d = os.path.dirname(os.path.abspath(path))
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="ascii", newline="\n") as f:
            f.write(pem)
        try:
            os.replace(tmp, path)
        except Exception:  # noqa: BLE001
            with open(path, "w", encoding="ascii", newline="\n") as f:
                f.write(pem)
            try:
                os.remove(tmp)
            except Exception:  # noqa: BLE001
                pass
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except Exception:  # noqa: BLE001
        return False


def _ssh_runs(exe: str) -> bool:
    """验证 ssh.exe 能正常运行（不被不兼容的 libcrypto.dll 等依赖搞挂）。"""
    _no_error_dialogs()
    try:
        r = subprocess.run([exe, "-V"], capture_output=True, timeout=8,
                           creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0)
        out = ((r.stdout or b"") + (r.stderr or b"")).lower()
        if r.returncode == 0 or b"openssh" in out:
            return True
        # ssh-keygen 不认 -V，会打印 unknown option / usage —— 能打印这些说明进程本身能跑起来
        return b"unknown option" in out or b"usage" in out
    except Exception:  # noqa: BLE001
        return False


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
        self._key_path: str = ""
        # 最近一次 _try_one 是否因 exe 自身无法加载（DLL 冲突 / 入口点缺失）而失败
        self._exe_broken: bool = False

    # ------------------------------------------------------------------ 日志
    def _emit(self, text: str):
        if self.on_log:
            try:
                self.on_log(text)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 专用 SSH 密钥
    def _ssh_key(self) -> str:
        """准备一个专用 ed25519 密钥（放配置目录，不碰用户 ~/.ssh）。失败返回空串。

        优先用纯 Python 生成（见 `_write_openssh_ed25519`）：云电脑 / 精简系统上
        ssh-keygen.exe 可能因 libcrypto.dll 版本冲突直接弹「无法定位程序输入点」，
        纯 Python 生成则完全不需要启动它。
        """
        if self._key_path:
            return self._key_path
        try:
            from . import config as _config

            d = _config.config_dir()
            key = os.path.join(d, "tunnel_ed25519")
            ok = False
            try:
                if os.path.isfile(key) and os.path.getsize(key) > 0:
                    with open(key, "r", encoding="ascii", errors="ignore") as f:
                        ok = f.readline().strip() == "-----BEGIN OPENSSH PRIVATE KEY-----"
            except Exception:  # noqa: BLE001
                ok = False
            if not ok:
                ok = _write_openssh_ed25519(key)
            if not ok:
                # 纯 Python 生成失败时再退回 ssh-keygen（正常不会走到这里）
                kg = _find_ssh_keygen()
                if kg and _ssh_runs(kg):
                    try:
                        r = subprocess.run(
                            [kg, "-t", "ed25519", "-N", "", "-f", key, "-q"],
                            capture_output=True, timeout=15,
                            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
                        )
                        ok = r.returncode == 0 and os.path.isfile(key)
                    except Exception:  # noqa: BLE001
                        ok = False
            if not ok:
                return ""
            self._key_path = key
            return key
        except Exception:  # noqa: BLE001
            return ""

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
            _no_error_dialogs()   # 防止坏掉的 ssh.exe 在云电脑上弹「无法定位程序输入点」系统模态框
            ssh = _find_ssh()
            cf = _find_cloudflared()
            attempts: List[Tuple[str, str, str, List[str], str]] = []
            if ssh:
                for name, args, pat in _PROVIDERS:
                    attempts.append(("ssh", name, ssh, args, pat))
                # 兜底：22 端口被公司/校园网封掉时，serveo 再走 443 端口试一次
                for name, args, pat in _PROVIDERS:
                    if name == "serveo.net":
                        attempts.append(("ssh", name + "/443", ssh, ["-p", "443"] + args, pat))
            if cf:
                attempts.append(("cloudflared", "cloudflared", cf, [], ""))
            if not attempts:
                self._emit("## 远程访问不可用：未找到 ssh.exe 与 cloudflared（可安装系统 OpenSSH 或重新下载完整版程序）")
                return

            # 最多 3 轮；每轮里按顺序尝试各服务商，第一个成功拿到公网地址的就用
            dead_ssh = set()     # 已被证明在本机无法运行的 ssh.exe（DLL 冲突 / 入口点缺失）
            for _round in range(3):
                if self._stop.is_set():
                    break
                used = None
                for kind, name, exe, args, pat in attempts:
                    if self._stop.is_set():
                        break
                    if kind == "ssh" and exe in dead_ssh:
                        continue
                    if self._try_one(kind, name, exe, args, pat):
                        used = (kind, name, exe, args, pat)
                        break
                    # ssh.exe 进程秒退且输出「无法定位程序输入点 / entry point」类错误：
                    # 这是系统里冲突的 libcrypto.dll 抢加载导致的（云电脑上常见），换下一个候选 ssh
                    if kind == "ssh" and self._exe_broken:
                        dead_ssh.add(exe)
                        self._exe_broken = False
                        nxt = _find_ssh(exclude=dead_ssh)
                        if nxt is None:
                            self._emit("## 当前 ssh.exe 无法运行（系统 DLL 冲突），改用其他隧道方案…")
                        else:
                            self._emit(f"## ssh.exe 无法运行（DLL 冲突），换用 {nxt}")
                            for i, (k, n, e, a, p) in enumerate(attempts):
                                if k == "ssh":
                                    attempts[i] = (k, n, nxt, a, p)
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
                   # 忽略目标机残留的 ~/.ssh/config（陌生电脑上可能阻塞或改坏参数）
                   "-F", "NUL" if os.name == "nt" else "/dev/null",
                   "-o", "StrictHostKeyChecking=no",
                   "-o", "UserKnownHostsFile=" + ("NUL" if os.name == "nt" else "/dev/null"),
                   "-o", "ConnectTimeout=8",
                   "-o", "ServerAliveInterval=20",
                   "-o", "ServerAliveCountMax=3",
                   "-o", "ExitOnForwardFailure=yes",
                   # 只允许公钥 / 键盘交互（serveo 用 keyboard-interactive 免密放行），
                   # 禁用密码认证，避免陌生电脑的密码提示卡住隧道
                   "-o", "PreferredAuthentications=publickey,keyboard-interactive",
                   "-o", "PasswordAuthentication=no"]
            key = self._ssh_key()
            if key:
                cmd += ["-i", key, "-o", "IdentitiesOnly=yes"]
            cmd += [a.format(port=self.port) for a in args]
            return cmd
        return [exe, "tunnel", "--url", f"http://127.0.0.1:{self.port}", "--no-autoupdate"]

    def _try_one(self, kind: str, name: str, exe: str, args: List[str], pat: str) -> bool:
        """启动一个隧道进程并等它输出公网地址；成功返回 True（此时进程仍在运行）。"""
        base_name = name.split("/", 1)[0]
        self._emit(f"## 正在通过 {name} 建立公网隧道…")
        cmd = self._build_cmd(kind, exe, args)
        regex = re.compile(pat) if pat else _CF_URL_RE
        is_ssh = kind == "ssh"
        self._exe_broken = False
        _no_error_dialogs()
        started = time.time()
        try:
            env = dict(os.environ)
            env.setdefault("TERM", "xterm")
            proc = subprocess.Popen(
                cmd,
                # ssh 需要保留 stdin 管道：-tt 分配伪终端，DEVNULL 会立刻 EOF 断开
                stdin=subprocess.PIPE if is_ssh else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                env=env,
                creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as e:  # noqa: BLE001
            if is_ssh and _looks_like_dll_error(str(e) + " " + repr(getattr(e, "winerror", ""))):
                self._exe_broken = True
            self._emit(f"## {name} 启动失败：{e}")
            return False
        with self._lock:
            self._proc = proc

        timeout = _TIMEOUTS.get(base_name, 18.0) if is_ssh else 22.0
        buf = bytearray()
        state = {"url": ""}
        found = threading.Event()

        def _reader():
            # 独立线程非阻塞地读走输出：即使 -tt 输出分块到达，也不会卡在 read 上导致超时失效；
            # 找到地址后仍继续读走（drain），避免管道写满把隧道卡住；进程退出时自然结束。
            try:
                out = proc.stdout
                if out is None:
                    return
                read = getattr(out, "read1", None) or out.read
                while True:
                    chunk = read(2048)
                    if not chunk:
                        break
                    if not state["url"]:
                        buf.extend(chunk)
                        if len(buf) > 131072:
                            del buf[: len(buf) - 65536]
                        m = regex.search(buf.decode("utf-8", errors="replace"))
                        if m:
                            state["url"] = m.group(0).rstrip("/")
                            found.set()
            except Exception:  # noqa: BLE001
                pass
            finally:
                found.set()

        th = threading.Thread(target=_reader, name="tunnel-reader", daemon=True)
        th.start()
        deadline = time.time() + timeout
        while not found.is_set() and not self._stop.is_set() and time.time() < deadline:
            if proc.poll() is not None:
                th.join(timeout=0.3)
                break
            found.wait(0.1)
        url = state["url"]
        if url and proc.poll() is None:
            self.url = url
            # serveo 对匿名隧道会在浏览器里插一页「Continue to Site」警告页；
            # 地址附带 serveo-skip-browser-warning=true 时它会 302 到干净地址并下发 cookie，用户无感知
            if "serveo" in name:
                self.access_url = f"{url}/?k={self.token}&serveo-skip-browser-warning=true"
            else:
                self.access_url = f"{url}/?k={self.token}"
            self.provider = base_name
            self._drain = th
            self._emit(f"## 公网隧道已建立（{name}）：{self.access_url}")
            self._emit("## 手机只要联网（Wi-Fi / 4G / 5G 均可）打开该地址，或在 App 里粘贴该地址即可远程控制")
            if self.on_url:
                try:
                    self.on_url(self.access_url)
                except Exception:  # noqa: BLE001
                    pass
            return True

        # 失败/超时：清理进程（进程退出后读线程自然结束）
        rc = proc.poll()
        elapsed = time.time() - started
        self._kill_proc()
        try:
            th.join(timeout=0.6)
        except Exception:  # noqa: BLE001
            pass
        text = bytes(buf).decode("utf-8", errors="replace")
        # 判定 ssh.exe 本身是否无法在本机加载：Windows 加载器在入口点缺失 / DLL 冲突时
        # 返回 0xC0000139 等 NTSTATUS 退出码，且进程通常 1~2 秒内就退出
        if is_ssh and elapsed < 8.0 and (
            (rc is not None and (int(rc) & 0xFFFFFFFF) in _BAD_RETCODES)
            or _looks_like_dll_error(text)
        ):
            self._exe_broken = True
            self._emit(f"## ssh 客户端无法在本机运行（退出码 {rc}）：系统存在不兼容的动态链接库")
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
        return False

    def _start_drain(self, proc: subprocess.Popen):
        """兼容保留：后台线程读走隧道进程输出。"""
        def _drain():
            try:
                out = proc.stdout
                if out is None:
                    return
                while True:
                    chunk = out.read1(4096)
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
            time.sleep(1.0)


def mask_token(url: str) -> str:
    """给日志显示用：隐藏访问令牌中间部分。"""
    if "k=" not in url:
        return url
    head, _, tok = url.partition("k=")
    if len(tok) <= 6:
        return url
    return f"{head}k={tok[:3]}…{tok[-2:]}"

"""「手机控制电脑」页签：手机浏览器扫码看电脑桌面并触控操作。"""
from __future__ import annotations

import io
from typing import Optional

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QImage, QPixmap
from PyQt5.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..core import config
from ..core.tunnel_server import BluetoothTunnelServer
from ..core.reverse_server import ReverseServer, local_ips
from ..core.remote_tunnel import RemoteTunnel, mask_token
from .styles import COLORS

try:
    import qrcode
except Exception:  # noqa: BLE001
    qrcode = None


class ReversePage(QWidget):
    log_signal = pyqtSignal(str)
    client_signal = pyqtSignal(int)
    frame_signal = pyqtSignal(int)
    remote_signal = pyqtSignal(str)   # 公网隧道地址（跨线程回传 UI）

    def __init__(self, parent=None):
        super().__init__(parent)
        self.server: Optional[ReverseServer] = None
        self.bt_server: Optional[BluetoothTunnelServer] = None
        self.tunnel: Optional[RemoteTunnel] = None
        self._lan_url = ""
        self._remote_url = ""
        self._bt_clients = 0
        self._frames = 0
        self._last_frame_bytes = 0
        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(1000)
        self._stats_timer.timeout.connect(self._update_stats)
        self._build_ui()
        self._wire()
        self._load_prefs()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFocusPolicy(Qt.NoFocus)
        scroll.setStyleSheet(
            "QScrollArea { background: transparent; } QScrollArea > QWidget > QWidget { background: transparent; }"
        )
        outer.addWidget(scroll, 1)
        self._scroll = scroll

        content = QWidget()
        scroll.setWidget(content)
        root = QVBoxLayout(content)
        root.setContentsMargins(24, 20, 24, 16)
        root.setSpacing(12)

        # 标题行
        head = QHBoxLayout()
        head.setSpacing(10)
        title = QLabel("手机控制电脑")
        title.setObjectName("CardTitle")
        title.setStyleSheet("font-size: 18px;")
        head.addWidget(title)
        head.addSpacing(4)
        self.badge = QLabel("未启动")
        self.badge.setStyleSheet(
            "background:#1a212b; border:1px solid #27313f; border-radius:9px;"
            "padding:2px 10px; color:#8b98a9; font-size:12px;"
        )
        head.addWidget(self.badge)
        head.addStretch(1)
        root.addLayout(head)

        sub = QLabel("手机扫码用浏览器即可操控，也可安装 Android App 经 Wi-Fi / 蓝牙直连，或开启「远程访问」在任何网络远程控制 · 连上自动全屏隐藏工具栏 · 按手机分辨率铺满 · 横竖屏 · 双击/右键")
        sub.setObjectName("Muted")
        sub.setWordWrap(True)
        root.addWidget(sub)

        # ---------------- 连接卡片 ----------------
        card = QFrame()
        card.setObjectName("Card")
        cv = QHBoxLayout(card)
        cv.setContentsMargins(18, 14, 18, 14)
        cv.setSpacing(16)

        # 二维码
        self.qr_label = QLabel()
        self.qr_label.setFixedSize(168, 168)
        self.qr_label.setAlignment(Qt.AlignCenter)
        self.qr_label.setStyleSheet(
            "background:#ffffff; border-radius:10px; color:#8b98a9; font-size:12px;"
        )
        self.qr_label.setText("未启动")
        cv.addWidget(self.qr_label)

        # 右侧信息
        right = QVBoxLayout()
        right.setSpacing(8)
        self.url_edit = QLineEdit()
        self.url_edit.setReadOnly(True)
        self.url_edit.setPlaceholderText("点击「启动服务」后显示访问地址")
        self.url_edit.setMinimumHeight(32)
        self.url_edit.setStyleSheet("background:#0f141b; border:1px solid #263040; border-radius:8px; padding:6px 10px; color:#8ab6ff; font-family:Consolas,monospace;")
        right.addWidget(self.url_edit)

        op_row = QHBoxLayout()
        op_row.setSpacing(10)
        self.btn_start = QPushButton("启动服务")
        self.btn_start.setObjectName("Primary")
        self.btn_start.setMinimumHeight(38)
        self.btn_start.setMinimumWidth(120)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setObjectName("Danger")
        self.btn_stop.setMinimumHeight(38)
        self.btn_stop.setEnabled(False)
        op_row.addWidget(self.btn_start)
        op_row.addWidget(self.btn_stop)
        op_row.addSpacing(6)
        self.chk_usb = QCheckBox("USB 直连（需连接手机）")
        self.chk_usb.setToolTip("用 adb reverse 把电脑端口转发到手机 localhost，无需手机与电脑在同一 Wi-Fi")
        op_row.addWidget(self.chk_usb)
        op_row.addStretch(1)
        right.addLayout(op_row)

        # 参数行
        param_row = QHBoxLayout()
        param_row.setSpacing(10)
        param_row.addWidget(self._muted("帧率"))
        self.fps_edit = QLineEdit("10")
        self.fps_edit.setFixedWidth(52)
        self.fps_edit.setAlignment(Qt.AlignCenter)
        param_row.addWidget(self.fps_edit)
        param_row.addWidget(self._muted("画质"))
        self.quality_edit = QLineEdit("65")
        self.quality_edit.setFixedWidth(52)
        self.quality_edit.setAlignment(Qt.AlignCenter)
        param_row.addWidget(self.quality_edit)
        param_row.addWidget(self._muted("最大宽"))
        self.width_edit = QLineEdit("1920")
        self.width_edit.setFixedWidth(62)
        self.width_edit.setAlignment(Qt.AlignCenter)
        self.width_edit.setToolTip("画面最大宽度。开启「按手机分辨率自适应」后，实际宽度会在该上限内按手机屏幕自动调整")
        param_row.addWidget(self.width_edit)
        param_row.addWidget(self._muted("端口"))
        self.port_edit = QLineEdit("8765")
        self.port_edit.setFixedWidth(62)
        self.port_edit.setAlignment(Qt.AlignCenter)
        param_row.addWidget(self.port_edit)
        param_row.addStretch(1)
        right.addLayout(param_row)

        auto_row = QHBoxLayout()
        auto_row.setSpacing(8)
        self.chk_auto = QCheckBox("按手机分辨率自适应画面（默认开）")
        self.chk_auto.setToolTip("根据连入手机的物理分辨率与横竖屏方向自动调整抓屏宽度，使画面铺满且清晰")
        auto_row.addWidget(self.chk_auto)
        auto_row.addSpacing(10)
        self.chk_bt = QCheckBox("蓝牙直连（手机 App）")
        self.chk_bt.setToolTip("手机安装「手机控制电脑」App 后，通过蓝牙 RFCOMM 直连电脑，无需同一 Wi-Fi")
        auto_row.addWidget(self.chk_bt)
        auto_row.addSpacing(10)
        self.chk_remote = QCheckBox("远程访问（公网，双方能上网即可）")
        self.chk_remote.setToolTip("通过公网隧道把页面服务暴露为 https 地址：手机在任意网络（Wi-Fi / 4G / 5G）打开该地址即可控制电脑，\n地址带随机访问令牌保护")
        auto_row.addWidget(self.chk_remote)
        auto_row.addStretch(1)
        right.addLayout(auto_row)

        # 公网地址行（启用远程访问后显示）
        self.remote_row = QWidget()
        rl = QHBoxLayout(self.remote_row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(8)
        rl.addWidget(self._muted("公网地址"))
        self.remote_edit = QLineEdit()
        self.remote_edit.setReadOnly(True)
        self.remote_edit.setPlaceholderText("正在建立公网隧道…")
        self.remote_edit.setMinimumHeight(30)
        self.remote_edit.setStyleSheet("background:#0f141b; border:1px solid #263040; border-radius:8px; padding:5px 10px; color:#7ee2b8; font-family:Consolas,monospace;")
        rl.addWidget(self.remote_edit, 1)
        self.btn_copy_remote = QPushButton("复制")
        self.btn_copy_remote.setObjectName("Muted")
        self.btn_copy_remote.setToolTip("复制公网地址（含访问令牌）发给手机，在 App 里粘贴连接或浏览器打开")
        rl.addWidget(self.btn_copy_remote)
        self.remote_row.setVisible(False)
        right.addWidget(self.remote_row)

        self.status_label = QLabel("")
        self.status_label.setObjectName("Muted")
        self.status_label.setWordWrap(True)
        right.addWidget(self.status_label)
        right.addStretch(1)
        cv.addLayout(right, 1)
        root.addWidget(card)

        # ---------------- 使用说明 ----------------
        card2 = QFrame()
        card2.setObjectName("Card")
        cv2 = QVBoxLayout(card2)
        cv2.setContentsMargins(18, 12, 18, 14)
        cv2.setSpacing(8)
        t2 = QLabel("使用说明")
        t2.setObjectName("CardTitle")
        cv2.addWidget(t2)
        tips = [
            ("1", "手机与电脑连同一个 Wi-Fi，扫码打开页面；画面按手机分辨率铺满（竖屏自动旋转 90° 显示，点「旋转」切 自动/0°/90°/270°，点「铺满」切换 裁边铺满/完整显示，点「全屏」隐藏地址栏并尝试横屏）"),
            ("2", "手势：轻点 = 左键；双击 = 双击（打开文件/程序）；长按 = 右键菜单；双指轻点 = 右键；也可点「右键」按钮后点任意位置 = 右键"),
            ("3", "单指按住拖动 = 按住鼠标拖动（拖文件/选文字）；双指上下滑动 = 滚轮（滚页面/缩放）"),
            ("4", "点「键盘」输入文字回车发送到电脑（空回车 = 退格）；点「按键」有回车/退格/Esc/Del/方向键"),
            ("5", "没有 Wi-Fi 也可用 USB：勾选「USB 直连」并连上手机（需开 USB 调试），再在手机浏览器打开 127.0.0.1 地址"),
            ("6", "首次启动若弹出 Windows 防火墙提示，请勾选「专用网络」并允许访问，否则手机连不上电脑"),
            ("7", "不在同一网络也能连：勾选「远程访问（公网）」再启动，电脑会自动建立公网隧道并显示「公网地址」；手机在任意 Wi-Fi/4G/5G 打开该地址（或 App 里粘贴该地址）即可控制，刷新/换网络后地址不变；地址含随机访问令牌，仅持有该地址的人能连，请勿公开分享"),
        ]
        for num, text in tips:
            row = QHBoxLayout()
            row.setSpacing(8)
            n = QLabel(num)
            n.setStyleSheet("color:#8ab6ff; font-weight:600; font-size:12px;")
            n.setFixedWidth(14)
            t = QLabel(text)
            t.setObjectName("Muted")
            t.setWordWrap(True)
            row.addWidget(n)
            row.addWidget(t, 1)
            cv2.addLayout(row)
        root.addWidget(card2)

        # ---------------- 日志 ----------------
        log_head = QHBoxLayout()
        lt = QLabel("运行日志")
        lt.setObjectName("CardTitle")
        log_head.addWidget(lt)
        log_head.addStretch(1)
        self.btn_clear_log = QPushButton("清空")
        self.btn_clear_log.setObjectName("Muted")
        log_head.addWidget(self.btn_clear_log)
        root.addLayout(log_head)

        from PyQt5.QtWidgets import QPlainTextEdit

        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("Log")
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(500)
        self.log_view.setMinimumHeight(110)
        self.log_view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        root.addWidget(self.log_view, 1)

        self._refresh_stats_label("")

    @staticmethod
    def _muted(text: str) -> QLabel:
        lb = QLabel(text)
        lb.setObjectName("Muted")
        return lb

    # ------------------------------------------------------------------ 事件
    def _wire(self):
        self.btn_start.clicked.connect(self._on_start)
        self.btn_stop.clicked.connect(self._on_stop)
        self.btn_clear_log.clicked.connect(self.log_view.clear)
        self.chk_usb.stateChanged.connect(self._on_usb_toggled)
        self.chk_remote.stateChanged.connect(self._on_remote_toggled)
        self.btn_copy_remote.clicked.connect(self._copy_remote_url)
        self.log_signal.connect(self._append_log)
        self.client_signal.connect(self._on_clients)
        self.frame_signal.connect(self._on_frame)
        self.remote_signal.connect(self._on_remote_url)

    def _load_prefs(self):
        cfg = config.load()
        self.fps_edit.setText(str(cfg.get("reverse_fps", 10)))
        self.quality_edit.setText(str(cfg.get("reverse_quality", 65)))
        self.width_edit.setText(str(cfg.get("reverse_width", 1920)))
        self.port_edit.setText(str(cfg.get("reverse_port", 8765)))
        self.chk_usb.setChecked(bool(cfg.get("reverse_usb", False)))
        self.chk_auto.setChecked(bool(cfg.get("reverse_auto_width", True)))
        self.chk_bt.setChecked(bool(cfg.get("reverse_bluetooth", False)))
        self.chk_remote.setChecked(bool(cfg.get("reverse_remote", False)))

    def _save_prefs(self):
        try:
            cfg = config.load()
            cfg["reverse_fps"] = self.fps_edit.text().strip() or "10"
            cfg["reverse_quality"] = self.quality_edit.text().strip() or "65"
            cfg["reverse_width"] = self.width_edit.text().strip() or "1920"
            cfg["reverse_port"] = self.port_edit.text().strip() or "8765"
            cfg["reverse_usb"] = bool(self.chk_usb.isChecked())
            cfg["reverse_auto_width"] = bool(self.chk_auto.isChecked())
            cfg["reverse_bluetooth"] = bool(self.chk_bt.isChecked())
            cfg["reverse_remote"] = bool(self.chk_remote.isChecked())
            config.save(cfg)
        except Exception:  # noqa: BLE001
            pass

    def _append_log(self, text: str):
        self.log_view.appendPlainText(text)
        sb = self.log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_clients(self, n: int):
        if self.server is not None:
            # 蓝牙隧道已连上 → 蓝牙清晰档；蓝牙断开（客户端清零）→ 恢复原画质
            try:
                self.server.set_low_bandwidth(n > 0 and self.bt_server is not None)
            except Exception:  # noqa: BLE001
                pass
        self._update_badge(n)

    def _update_badge(self, n: int):
        if n > 0:
            self.status_label.setText(f"已连接 {n} 个手机端，画面实时传输中")
            self.badge.setText("已连接")
            self.badge.setStyleSheet(
                "background:#122b1b; border:1px solid #1f4a30; border-radius:9px;"
                "padding:2px 10px; color:#4ade80; font-size:12px;"
            )
        else:
            self._refresh_stats_label(self.status_label.text())

    def _on_frame(self, nbytes: int):
        self._frames += 1
        self._last_frame_bytes = nbytes

    def _update_stats(self):
        if self.server and self.server.running:
            fps = self._frames
            self._frames = 0
            kb = self._last_frame_bytes / 1024.0
            self._refresh_stats_label(f"推流中 · {fps} fps · {kb:.0f} KB/帧")

    def _refresh_stats_label(self, base: str):
        if self.server and self.server.running:
            if not base or "推流中" not in base:
                self.status_label.setText("服务已启动，等待手机连接…")
            return
        self.status_label.setText("")

    # ------------------------------------------------------------------ USB 直连
    def _on_usb_toggled(self):
        if self.server and self.server.running:
            self._append_log("## USB 直连开关已改变，将在下次启动服务时生效")

    def _apply_adb_reverse(self, enable: bool) -> bool:
        """用 adb reverse 把电脑端口转发到手机（需手机已连接且已开 USB 调试）。"""
        try:
            from ..core.adb import Adb

            adb = Adb()
            if not adb.available:
                self._append_log("## 未找到 adb，无法使用 USB 直连")
                return False
            devs = adb.online_devices()
            if not devs:
                self._append_log("## 没有在线的 USB 设备，无法开启 USB 直连（请确认手机已连且已开 USB 调试）")
                return False
            ok_all = True
            for d in devs:
                if enable:
                    code, out, err = adb.run(["reverse", f"tcp:{self.server.port}", f"tcp:{self.server.port}"],
                                             timeout=8, serial=d.serial)
                else:
                    code, out, err = adb.run(["reverse", "--remove", f"tcp:{self.server.port}"],
                                             timeout=8, serial=d.serial)
                if code != 0:
                    ok_all = False
                    self._append_log(f"## adb reverse 失败：{(out + err).strip()}")
                else:
                    self._append_log(f"## USB 直连已{'开启' if enable else '关闭'}：{d.name}")
            return ok_all
        except Exception as e:  # noqa: BLE001
            self._append_log(f"## USB 直连异常：{e}")
            return False

    # ------------------------------------------------------------------ 启动/停止
    def _on_start(self):
        if self.server and self.server.running:
            return
        try:
            fps = max(1, min(30, int(self.fps_edit.text().strip() or "10")))
            quality = max(30, min(95, int(self.quality_edit.text().strip() or "65")))
            width = max(480, min(2560, int(self.width_edit.text().strip() or "1920")))
            port = max(1024, min(65535, int(self.port_edit.text().strip() or "8765")))
        except ValueError:
            QMessageBox.warning(self, "参数有误", "帧率 / 画质 / 宽度 / 端口 需要是数字")
            return

        self.server = ReverseServer(
            fps=fps, quality=quality, max_width=width,
            auto_width=bool(self.chk_auto.isChecked()),
            max_width_cap=width,
            on_frame_bytes=lambda n: self.frame_signal.emit(n),
            on_client=lambda n: self.client_signal.emit(n),
            log=lambda t: self.log_signal.emit(t),
        )
        self._frames = 0
        ok = self.server.start(port)
        if not ok:
            QMessageBox.warning(self, "启动失败", f"端口 {port} 可能被占用，换一个端口试试。")
            self.server = None
            return

        ips = local_ips()
        ip = ips[0] if ips else "127.0.0.1"
        self._lan_url = f"http://{ip}:{port}/"
        self._remote_url = ""
        self.url_edit.setText(self._lan_url)
        self._set_qr(self._lan_url)
        self._set_running_ui(True)
        self._stats_timer.start()
        self._append_log(f"## 服务已启动：{self._lan_url}")
        self._append_log("## 若手机打不开页面：确认同一 Wi-Fi，并允许 Windows 防火墙「专用网络」访问")
        if self.chk_usb.isChecked():
            self._apply_adb_reverse(True)
        if self.chk_bt.isChecked():
            self._start_bt_server(port)
        if self.chk_remote.isChecked():
            self._start_remote(port)
        self._save_prefs()

    # ------------------------------------------------------------------ 远程访问（公网）
    def _on_remote_toggled(self):
        if self.server and self.server.running:
            self._append_log("## 远程访问开关已改变，将在下次启动服务时生效")
        self.remote_row.setVisible(self.chk_remote.isChecked())

    def _start_remote(self, port: int):
        """建立公网隧道（ssh 反向隧道 / cloudflared，自动挑选可用方案）。"""
        self._stop_remote()
        if self.server is None:
            return
        import secrets
        token = secrets.token_urlsafe(6)
        self.server.access_token = token
        self.remote_row.setVisible(True)
        self.remote_edit.setText("正在建立公网隧道…")
        self.remote_edit.setPlaceholderText("正在建立公网隧道…")
        self.tunnel = RemoteTunnel(
            port=port,
            token=token,
            on_url=lambda u: self.remote_signal.emit(u),
            on_log=lambda t: self.log_signal.emit(t),
            on_stop=lambda: self.remote_signal.emit(""),
        )
        self.tunnel.start()

    def _on_remote_url(self, url: str):
        """（UI 线程）收到公网地址 / 隧道断开（url 为空）。"""
        if url:
            self._remote_url = url
            self.remote_edit.setText(url)
            # 二维码直接用公网地址：手机扫码在任意网络都能连
            self._set_qr(url)
            self._append_log(f"## 公网地址已就绪：{mask_token(url)}")
        else:
            self._remote_url = ""
            self.remote_edit.clear()
            if self.server and self.server.running:
                self.remote_edit.setPlaceholderText("隧道已断开")
                if self._lan_url:
                    self._set_qr(self._lan_url)

    def _copy_remote_url(self):
        url = self.remote_edit.text().strip()
        if not url or "正在" in url:
            return
        try:
            from PyQt5.QtWidgets import QApplication

            QApplication.clipboard().setText(url)
            self._append_log("## 已复制公网地址，粘贴到手机 App 的地址栏或手机浏览器即可")
        except Exception:  # noqa: BLE001
            pass

    def _stop_remote(self):
        t = self.tunnel
        self.tunnel = None
        if self.server is not None:
            self.server.access_token = ""
        if t is not None:
            try:
                t.stop()
            except Exception:  # noqa: BLE001
                pass
        self._remote_url = ""
        self.remote_edit.clear()

    # ------------------------------------------------------------------ 蓝牙直连
    def _start_bt_server(self, port: int):
        if self.bt_server and self.bt_server.running:
            return
        self._bt_clients = 0
        self.bt_server = BluetoothTunnelServer(
            log=lambda t: self.log_signal.emit(t),
            on_client=self._on_bt_clients,
        )
        ok = self.bt_server.start(port)
        if ok:
            self._append_log("## 手机打开「手机控制电脑」App 即可通过蓝牙自动连接（或在 App 里搜索附近蓝牙配对电脑）")
        else:
            self.bt_server = None

    def _on_bt_clients(self, n: int):
        """蓝牙隧道客户端数变化（在隧道线程里回调）：已连上就切蓝牙清晰档，断了就恢复。"""
        self._bt_clients = n
        if self.server is not None:
            try:
                self.server.set_low_bandwidth(n > 0)
            except Exception:  # noqa: BLE001
                pass
        self.client_signal.emit(n)

    def _stop_bt_server(self):
        if self.bt_server:
            try:
                self.bt_server.stop()
            except Exception:  # noqa: BLE001
                pass
            self.bt_server = None

    def _on_stop(self):
        if self.chk_usb.isChecked():
            self._apply_adb_reverse(False)
        self._stats_timer.stop()
        self._stop_remote()
        self._stop_bt_server()
        if self.server:
            self.server.stop()
            self.server = None
        self._set_running_ui(False)
        self._append_log("## 服务已停止")

    def _set_running_ui(self, running: bool):
        self.btn_start.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        self.fps_edit.setEnabled(not running)
        self.quality_edit.setEnabled(not running)
        self.width_edit.setEnabled(not running)
        self.port_edit.setEnabled(not running)
        self.chk_auto.setEnabled(not running)
        self.chk_bt.setEnabled(not running)
        self.chk_remote.setEnabled(not running)
        if running:
            self.badge.setText("已启动")
            self.badge.setStyleSheet(
                "background:#122b1b; border:1px solid #1f4a30; border-radius:9px;"
                "padding:2px 10px; color:#4ade80; font-size:12px;"
            )
            self.status_label.setText("服务已启动，等待手机连接…")
        else:
            self.badge.setText("未启动")
            self.badge.setStyleSheet(
                "background:#1a212b; border:1px solid #27313f; border-radius:9px;"
                "padding:2px 10px; color:#8b98a9; font-size:12px;"
            )
            self.status_label.setText("")
            self.url_edit.clear()
            self.remote_edit.clear()
            self.qr_label.setPixmap(QPixmap())
            self.qr_label.setText("未启动")

    # ------------------------------------------------------------------ 二维码
    def _set_qr(self, url: str):
        if qrcode is None:
            self.qr_label.setText("未安装 qrcode 库，\n请手动输入地址")
            return
        try:
            qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=6, border=2)
            qr.add_data(url)
            qr.make(fit=True)
            pil = qr.make_image(fill_color="black", back_color="white").convert("RGB")
            buf = io.BytesIO()
            pil.save(buf, "PNG")
            img = QImage.fromData(buf.getvalue(), "PNG")
            pix = QPixmap.fromImage(img).scaled(168, 168, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.qr_label.setPixmap(pix)
        except Exception as e:  # noqa: BLE001
            self.qr_label.setText(f"二维码生成失败：{e}")

    # ------------------------------------------------------------------ 生命周期
    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        try:
            self._scroll.verticalScrollBar().setValue(0)
        except Exception:  # noqa: BLE001
            pass

    def shutdown(self):
        self._stats_timer.stop()
        self._save_prefs()
        if self.chk_usb.isChecked() and self.server:
            self._apply_adb_reverse(False)
        self._stop_remote()
        self._stop_bt_server()
        if self.server:
            try:
                self.server.stop()
            except Exception:  # noqa: BLE001
                pass
            self.server = None

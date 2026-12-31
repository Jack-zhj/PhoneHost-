"""「电脑控制手机」scrcpy 投屏页签。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, List, Optional

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..core import config
from ..core.adb import Adb, Device
from ..core.device_probe import list_mtp_devices
from ..core.scrcpy_runner import ScrcpyOptions, ScrcpyRunner, primary_screen_size
from .usb_debug_dialog import UsbDebugDialog
from .wireless_dialog import WirelessDialog


@dataclass
class _Preset:
    key: str
    title: str
    subtitle: str
    max_size: int
    bit_rate: str
    max_fps: int


PRESETS: List[_Preset] = [
    _Preset("hd", "高清", "原始 · 8M", 0, "8M", 0),
    _Preset("balanced", "均衡", "1080p · 4M", 1080, "4M", 0),
    _Preset("smooth", "流畅", "720p · 2M", 720, "2M", 60),
    _Preset("battery", "省电", "720p · 1M", 720, "1M", 30),
]


class _AdbWorker(QThread):
    """后台跑 adb 命令，避免卡 UI。"""
    done = pyqtSignal(str, object)

    def __init__(self, fn, tag: str, *args):
        super().__init__()
        self._fn = fn
        self._tag = tag
        self._args = args

    def run(self):
        try:
            res = self._fn(*self._args)
        except Exception as e:  # noqa: BLE001
            res = e
        self.done.emit(self._tag, res)


class ScrcpyPage(QWidget):
    """scrcpy 投屏页签：设备选择、画质预设、连接/断开、日志。"""

    log_signal = pyqtSignal(str)
    exited_signal = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.adb = Adb()
        self.runner = ScrcpyRunner(log_cb=self._on_runner_log, exit_cb=self._on_runner_exit)
        self.devices: List[Device] = []
        self._workers: List[QThread] = []
        self._busy = False
        self._state = "idle"  # idle / connected
        self._last_preset = "balanced"
        self._last_serial = ""
        self._signature = ""          # 设备列表签名，用于自动轮询去重
        self._mtp_sig = ""
        self._poll_busy = False
        self._auto_tried = set()      # 已自动连接过的序列号，避免反复弹窗

        self._build_ui()
        self._wire()
        self.refresh_devices(auto=True)
        # 自动轮询：插入手机 / 开启 USB 调试后自动出现，无需手动刷新
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self._poll_devices)
        self._poll_timer.start()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # 可滚动区域，适配小分辨率 / 高缩放屏
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFocusPolicy(Qt.NoFocus)
        scroll.setStyleSheet("QScrollArea { background: transparent; } QScrollArea > QWidget > QWidget { background: transparent; }")
        outer.addWidget(scroll, 1)
        self._scroll = scroll

        content = QWidget()
        scroll.setWidget(content)
        content_lay = QVBoxLayout(content)
        content_lay.setContentsMargins(24, 20, 24, 10)
        content_lay.setSpacing(12)
        root = content_lay

        # 标题行
        head = QHBoxLayout()
        head.setSpacing(10)
        title = QLabel("电脑控制手机")
        title.setObjectName("CardTitle")
        title.setStyleSheet("font-size: 18px;")
        head.addWidget(title)
        head.addSpacing(4)
        self.badge = QLabel("未连接")
        self.badge.setObjectName("Muted")
        self.badge.setStyleSheet(
            "background:#1a212b; border:1px solid #27313f; border-radius:9px;"
            "padding:2px 10px; color:#8b98a9; font-size:12px;"
        )
        head.addWidget(self.badge)
        head.addStretch(1)
        self.btn_refresh = QPushButton("刷新设备")
        head.addWidget(self.btn_refresh)
        root.addLayout(head)

        sub = QLabel("通过 scrcpy 把手机画面投到电脑，并直接用键鼠控制 · 免 root、免安装 App")
        sub.setObjectName("Muted")
        sub.setWordWrap(True)
        root.addWidget(sub)

        # ---------------- 设备卡片 ----------------
        card_dev = self._card()
        dv = QVBoxLayout(card_dev)
        dv.setContentsMargins(18, 14, 18, 14)
        dv.setSpacing(8)

        dv_head = QHBoxLayout()
        dv_head.addWidget(self._card_title("选择设备"))
        dv_head.addStretch(1)
        self.btn_wireless = QPushButton("无线连接…")
        dv_head.addWidget(self.btn_wireless)
        dv.addLayout(dv_head)

        self.device_combo = QComboBox()
        self.device_combo.setMinimumHeight(32)
        self.device_combo.setPlaceholderText("正在搜索设备…")
        dv.addWidget(self.device_combo)

        self.device_hint = QLabel("")
        self.device_hint.setObjectName("Hint")
        self.device_hint.setWordWrap(True)
        dv.addWidget(self.device_hint)

        # 检测到 MTP 手机但没有 adb 设备时的提示条
        self.mtp_bar = QFrame()
        self.mtp_bar.setObjectName("MtpBar")
        self.mtp_bar.setStyleSheet(
            "QFrame#MtpBar { background: #231c10; border: 1px solid #4a3a1a; border-radius: 10px; }"
        )
        mb = QHBoxLayout(self.mtp_bar)
        mb.setContentsMargins(12, 8, 10, 8)
        mb.setSpacing(10)
        self.mtp_label = QLabel("")
        self.mtp_label.setStyleSheet("color:#f5c76b; font-size:12px;")
        self.mtp_label.setWordWrap(True)
        mb.addWidget(self.mtp_label, 1)
        self.btn_mtp_guide = QPushButton("开启指南")
        self.btn_mtp_guide.setStyleSheet(
            "QPushButton { background:#3a2e16; border:1px solid #5a4620; color:#f5c76b;"
            " border-radius:7px; padding:5px 12px; font-size:12px; }"
            "QPushButton:hover { background:#4a3a1c; }"
        )
        self.btn_mtp_guide.setCursor(Qt.PointingHandCursor)
        mb.addWidget(self.btn_mtp_guide, 0)
        self.mtp_bar.setVisible(False)
        dv.addWidget(self.mtp_bar)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        self.info_cells: Dict[str, QLabel] = {}
        specs = [("model", "型号"), ("android", "Android"), ("size", "分辨率"), ("battery", "电量")]
        for col, (key, cap) in enumerate(specs):
            cell = self._info_cell(cap)
            self.info_cells[key] = cell.findChild(QLabel, "InfoVal")
            grid.addWidget(cell, 0, col)
        dv.addLayout(grid)
        root.addWidget(card_dev)

        # ---------------- 画质卡片 ----------------
        card_q = self._card()
        qv = QVBoxLayout(card_q)
        qv.setContentsMargins(18, 14, 18, 14)
        qv.setSpacing(10)

        qv.addWidget(self._card_title("画质预设"))
        row = QHBoxLayout()
        row.setSpacing(8)
        self.preset_btns: Dict[str, QPushButton] = {}
        for p in PRESETS:
            b = QPushButton(f"{p.title}\n{p.subtitle}")
            b.setObjectName("Preset")
            b.setCheckable(True)
            b.setMinimumHeight(54)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, key=p.key: self._on_preset(key))
            self.preset_btns[p.key] = b
            row.addWidget(b, 1)
        qv.addLayout(row)

        opts_row = QHBoxLayout()
        opts_row.setSpacing(18)
        self.chk_awake = QCheckBox("保持唤醒（投屏时手机不息屏）")
        self.chk_awake.setChecked(True)
        self.chk_screenoff = QCheckBox("投屏后关闭手机屏幕")
        opts_row.addWidget(self.chk_awake)
        opts_row.addWidget(self.chk_screenoff)
        opts_row.addStretch(1)
        qv.addLayout(opts_row)
        root.addWidget(card_q)

        # ---------------- 屏幕适配卡片 ----------------
        card_disp = self._card()
        dsv = QVBoxLayout(card_disp)
        dsv.setContentsMargins(18, 14, 18, 14)
        dsv.setSpacing(8)

        dsv.addWidget(self._card_title("屏幕显示（按电脑屏幕分辨率自动适配）"))
        disp_row = QHBoxLayout()
        disp_row.setSpacing(18)
        self.chk_fullscreen = QCheckBox("全屏显示（铺满电脑屏幕）")
        self.chk_wide = QCheckBox("宽屏全屏（横屏旋转 + 铺满电脑屏幕）")
        self.chk_borderless = QCheckBox("无边框")
        disp_row.addWidget(self.chk_fullscreen)
        disp_row.addWidget(self.chk_wide)
        disp_row.addWidget(self.chk_borderless)
        disp_row.addStretch(1)
        dsv.addLayout(disp_row)

        self.disp_hint = QLabel("")
        self.disp_hint.setObjectName("Hint")
        self.disp_hint.setWordWrap(True)
        dsv.addWidget(self.disp_hint)
        root.addWidget(card_disp)

        self._load_prefs()

        # ---------------- 操作区 ----------------
        action_row = QHBoxLayout()
        action_row.setSpacing(10)
        self.btn_connect = QPushButton("开始投屏")
        self.btn_connect.setObjectName("Primary")
        self.btn_connect.setMinimumHeight(38)
        self.btn_connect.setMinimumWidth(140)
        self.btn_disconnect = QPushButton("断开")
        self.btn_disconnect.setObjectName("Danger")
        self.btn_disconnect.setMinimumHeight(38)
        self.btn_disconnect.setEnabled(False)
        action_row.addWidget(self.btn_connect)
        action_row.addWidget(self.btn_disconnect)
        action_row.addSpacing(10)
        self.status_label = QLabel("")
        self.status_label.setObjectName("Muted")
        action_row.addWidget(self.status_label)
        action_row.addStretch(1)
        root.addLayout(action_row)

        # ---------------- 日志区（随内容一起滚动） ----------------
        log_head = QHBoxLayout()
        log_head.addWidget(self._card_title("运行日志"))
        log_head.addStretch(1)
        self.btn_clear_log = QPushButton("清空")
        self.btn_clear_log.setObjectName("Muted")
        log_head.addWidget(self.btn_clear_log)
        root.addLayout(log_head)

        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("Log")
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(800)
        self.log_view.setMinimumHeight(130)
        self.log_view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        root.addWidget(self.log_view, 1)

        self._select_preset("balanced")

    # ------------------------------------------------------------------ 小组件
    @staticmethod
    def _card() -> QFrame:
        f = QFrame()
        f.setObjectName("Card")
        return f

    @staticmethod
    def _card_title(text: str) -> QLabel:
        lb = QLabel(text)
        lb.setObjectName("CardTitle")
        return lb

    def _info_cell(self, caption: str) -> QFrame:
        f = QFrame()
        f.setObjectName("InfoCell")
        lay = QVBoxLayout(f)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(0)
        k = QLabel(caption)
        k.setObjectName("InfoKey")
        v = QLabel("—")
        v.setObjectName("InfoVal")
        lay.addWidget(k)
        lay.addWidget(v)
        return f

    # ------------------------------------------------------------------ 事件绑定
    def _wire(self):
        self.btn_refresh.clicked.connect(lambda: self.refresh_devices(auto=False))
        self.btn_wireless.clicked.connect(self._on_wireless)
        self.device_combo.currentIndexChanged.connect(self._on_device_changed)
        self.btn_connect.clicked.connect(self._on_connect)
        self.btn_disconnect.clicked.connect(self._on_disconnect)
        self.btn_clear_log.clicked.connect(self.log_view.clear)
        self.btn_mtp_guide.clicked.connect(self._on_mtp_guide)
        self.log_signal.connect(self._append_log)
        self.exited_signal.connect(self._on_runner_exited)
        self.chk_fullscreen.stateChanged.connect(self._on_display_changed)
        self.chk_wide.stateChanged.connect(self._on_display_changed)
        self.chk_borderless.stateChanged.connect(self._on_display_changed)

    # ------------------------------------------------------------------ 显示偏好
    def _on_display_changed(self, *_a):
        # 宽屏全屏必须全屏 + 无边框（否则横屏旋转后仍带窗口边框）
        if self.chk_wide.isChecked():
            self.chk_fullscreen.blockSignals(True)
            self.chk_borderless.blockSignals(True)
            self.chk_fullscreen.setChecked(True)
            self.chk_borderless.setChecked(True)
            self.chk_fullscreen.blockSignals(False)
            self.chk_borderless.blockSignals(False)
        self._update_display_hint()

    def _update_display_hint(self):
        try:
            sw, sh = primary_screen_size()
        except Exception:  # noqa: BLE001
            sw, sh = 1920, 1080
        if self.chk_wide.isChecked():
            mode = f"宽屏全屏：手机画面按 {sw}×{sh} 横屏铺满整个电脑屏幕（无边框）"
        elif self.chk_fullscreen.isChecked():
            mode = f"全屏显示：投屏窗口全屏铺满 {sw}×{sh} 电脑屏幕（竖屏画面居中，两侧留黑）"
        elif self.chk_borderless.isChecked():
            mode = "窗口模式 · 无边框"
        else:
            mode = "窗口模式 · 按画质预设显示"
        self.disp_hint.setText(mode + "。电脑屏幕分辨率变化后重新连接即可自动适配。")

    def _load_prefs(self):
        cfg = config.load()
        self.chk_fullscreen.setChecked(bool(cfg.get("scrcpy_fullscreen", True)))
        self.chk_wide.setChecked(bool(cfg.get("scrcpy_wide", False)))
        self.chk_borderless.setChecked(bool(cfg.get("scrcpy_borderless", True)))
        self._update_display_hint()

    def _save_prefs(self):
        try:
            cfg = config.load()
            cfg["scrcpy_fullscreen"] = bool(self.chk_fullscreen.isChecked())
            cfg["scrcpy_wide"] = bool(self.chk_wide.isChecked())
            cfg["scrcpy_borderless"] = bool(self.chk_borderless.isChecked())
            config.save(cfg)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 日志
    def _on_runner_log(self, text: str):
        """在后台线程被调用，通过信号转回 GUI 线程。"""
        try:
            self.log_signal.emit(text)
        except Exception:  # noqa: BLE001
            pass

    def _on_runner_exit(self, code):
        """scrcpy 进程自行退出（例如用户关了投屏窗口）时在后台线程被调用。"""
        try:
            self.exited_signal.emit()
        except Exception:  # noqa: BLE001
            pass

    def _on_runner_exited(self):
        if self._state != "connected":
            return
        self._state = "idle"
        self._set_connected_ui(False)
        self.status_label.setText("")
        self._append_log("## scrcpy 进程已退出，回到未连接状态")

    def _append_log(self, text: str):
        self.log_view.appendPlainText(text)
        sb = self.log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    # ------------------------------------------------------------------ 自动轮询
    def _poll_devices(self):
        """每 2 秒静默轮询一次：设备变化时自动刷新界面。"""
        if self._poll_busy or self._busy or self._state == "connected":
            return
        self._poll_busy = True
        w = _AdbWorker(self._poll_devices_once, "poll")
        self._workers.append(w)
        w.done.connect(self._on_poll_result)
        w.finished.connect(lambda: self._workers.remove(w) if w in self._workers else None)
        w.start()

    def _poll_devices_once(self):
        return self.adb.devices()

    def _on_poll_result(self, tag: str, result):
        self._poll_busy = False
        if not isinstance(result, list):
            return
        sig = "|".join(f"{d.serial}:{d.state}" for d in result)
        if sig == self._signature:
            return
        self._signature = sig
        self.devices = result
        self._fill_device_combo()
        if self.devices:
            self._append_log(f"发现 {len(self.devices)} 台设备")
            # 刚连上且在线时，自动尝试连接（用户无需再点一次）
            if self._auto_connect_pending():
                QTimer.singleShot(400, self._try_auto_connect)

    def _auto_connect_pending(self) -> bool:
        serial = self.device_combo.currentData()
        if not serial or serial in self._auto_tried:
            return False
        dev = next((d for d in self.devices if d.serial == serial), None)
        return bool(dev and dev.online)

    def _try_auto_connect(self):
        if self._state == "connected" or self._busy:
            return
        if self._auto_connect_pending():
            self._auto_tried.add(self.device_combo.currentData())
            self._append_log("## 设备已就绪，自动开始投屏…")
            self._on_connect()

    # ------------------------------------------------------------------ 设备
    def refresh_devices(self, auto: bool = False):
        if self._busy:
            return
        self.status_label.setText("正在搜索设备…")
        self._set_busy(True)
        w = _AdbWorker(self.adb.devices, "devices")
        self._workers.append(w)
        w.done.connect(self._on_devices_loaded)
        w.finished.connect(lambda: self._workers.remove(w) if w in self._workers else None)
        w.start()

    def _on_devices_loaded(self, tag: str, result):
        self._set_busy(False)
        self.status_label.setText("")
        if not isinstance(result, list):
            self.devices = []
            return
        sig = "|".join(f"{d.serial}:{d.state}" for d in result)
        changed = sig != self._signature
        self._signature = sig
        self.devices = result
        self._fill_device_combo()
        if self.devices and changed:
            self._append_log(f"发现 {len(self.devices)} 台设备")

    def _fill_device_combo(self):
        combo = self.device_combo
        prev_serial = combo.currentData() if combo.currentIndex() >= 0 else None
        if not prev_serial:
            prev_serial = self._last_serial
        combo.blockSignals(True)
        combo.clear()
        online = [d for d in self.devices if d.online]
        offline = [d for d in self.devices if not d.online]
        for d in online:
            tag = "USB" if d.transport == "usb" else ("Wi-Fi" if d.transport == "wifi" else d.transport)
            combo.addItem(f"{d.name}  ·  {d.serial}  [{tag}]", d.serial)
        for d in offline:
            combo.addItem(f"{d.serial}  [{d.state}]", d.serial)
        idx = combo.findData(prev_serial) if prev_serial else -1
        if idx < 0 and combo.count() > 0:
            idx = 0  # 信号阻塞期间 addItem 不会自动选中，需手动选第一项
        if idx >= 0:
            combo.setCurrentIndex(idx)
        combo.blockSignals(False)

        if not self.devices:
            mtp = list_mtp_devices()
            if mtp:
                names = "、".join(mtp[:3])
                self.mtp_label.setText(f"检测到手机已连接（{names}），但未开启「USB 调试」")
                self.mtp_bar.setVisible(True)
                self.device_hint.setText("开启 USB 调试后会自动连接；也可以重新插拔数据线再等几秒。")
                self.device_hint.setStyleSheet("color:#f59e0b;")
            else:
                self.mtp_bar.setVisible(False)
                self.device_hint.setText(
                    "没有发现设备。请用数据线连接手机并在手机上允许「USB 调试」授权；"
                    "或点击右上角「无线连接…」（需 Android 11+）。"
                )
                self.device_hint.setStyleSheet("color:#f59e0b;")
            self.device_combo.setPlaceholderText("未发现设备")
            self._clear_info()
            self._update_connect_enabled()
            return

        self.mtp_bar.setVisible(False)

        # 有设备但未授权时，给出明确提示
        unauth = [d for d in self.devices if d.state == "unauthorized"]
        if unauth:
            self.device_hint.setStyleSheet("color:#f59e0b;")
            self.device_hint.setText(
                "手机已检测到但未授权：请查看手机屏幕上的「允许 USB 调试吗？」弹窗，"
                "勾选「始终允许」并点确定；若没弹窗，请重新插拔数据线。"
            )
        else:
            self.device_hint.setStyleSheet("")
            self.device_hint.setText("选择设备后点击「开始投屏」，scrcpy 窗口会自动弹出，键鼠可直接操作手机。")
        self.device_combo.setPlaceholderText("请选择设备")
        self._on_device_changed(combo.currentIndex())

    def _on_device_changed(self, index: int):
        serial = self.device_combo.itemData(index) if index >= 0 else None
        if not serial:
            return
        self._last_serial = serial
        self._clear_info(serial)
        self._update_connect_enabled()
        w = _AdbWorker(self.adb.device_summary, "summary", serial)
        self._workers.append(w)
        w.done.connect(self._on_summary_loaded)
        w.finished.connect(lambda: self._workers.remove(w) if w in self._workers else None)
        w.start()

    def _on_summary_loaded(self, tag: str, info):
        if not isinstance(info, dict):
            return
        if not self.device_combo.currentData():
            return
        self.info_cells["model"].setText(info.get("model") or "—")
        self.info_cells["android"].setText(info.get("android") or "—")
        self.info_cells["size"].setText(info.get("size") or "—")
        self.info_cells["battery"].setText(info.get("battery") or "—")
        if info.get("model"):
            self._append_log(
                f"设备信息：{info.get('manufacturer', '')} {info.get('model', '')}"
                f" · Android {info.get('android', '?')} · {info.get('size', '?')}"
            )

    def _clear_info(self, serial: str = ""):
        for k in self.info_cells.values():
            k.setText("—")
        if serial:
            for d in self.devices:
                if d.serial == serial and d.model:
                    self.info_cells["model"].setText(d.model)
                    break

    # ------------------------------------------------------------------ 预设
    def _select_preset(self, key: str):
        for k, b in self.preset_btns.items():
            b.setChecked(k == key)
        self._last_preset = key

    def _on_preset(self, key: str):
        self._select_preset(key)

    def _current_preset(self) -> _Preset:
        for p in PRESETS:
            if p.key == self._last_preset:
                return p
        return PRESETS[1]

    # ------------------------------------------------------------------ 连接/断开
    def _update_connect_enabled(self):
        serial = self.device_combo.currentData()
        online = any(d.serial == serial and d.online for d in self.devices) if serial else False
        self.btn_connect.setEnabled(online and not self._busy and self._state != "connected")
        self.btn_disconnect.setEnabled(self._state == "connected" and not self._busy)
        self.btn_wireless.setEnabled(not self._busy and self._state != "connected")
        self.btn_refresh.setEnabled(not self._busy and self._state != "connected")

    def _set_busy(self, busy: bool):
        self._busy = busy
        if busy and not self.status_label.text():
            self.status_label.setText("处理中…")
        if not busy and self.status_label.text() == "处理中…":
            self.status_label.setText("")
        self._update_connect_enabled()

    def _on_connect(self):
        serial = self.device_combo.currentData()
        if not serial:
            return
        dev = next((d for d in self.devices if d.serial == serial), None)
        if dev is None or not dev.online:
            QMessageBox.warning(self, "无法连接", "设备不在线，请检查 USB 调试授权。")
            return
        if not self.runner.available:
            QMessageBox.warning(
                self, "缺少 scrcpy",
                "未找到 scrcpy.exe。请确认 vendor/scrcpy/scrcpy.exe 存在，或把 scrcpy 放入软件目录。",
            )
            return

        preset = self._current_preset()
        fullscreen = bool(self.chk_fullscreen.isChecked())
        wide = bool(self.chk_wide.isChecked())
        borderless = bool(self.chk_borderless.isChecked()) or wide
        try:
            sw, sh = primary_screen_size()
        except Exception:  # noqa: BLE001
            sw, sh = 1920, 1080
        opts = ScrcpyOptions(
            serial=serial,
            max_size=preset.max_size,
            video_bit_rate=preset.bit_rate,
            max_fps=preset.max_fps,
            stay_awake=self.chk_awake.isChecked(),
            turn_screen_off=self.chk_screenoff.isChecked(),
            no_audio=True,
            fullscreen=fullscreen,
            window_borderless=borderless,
            display_orientation=90 if wide else 0,
            # 非全屏时若开启无边框，窗口直接按电脑屏幕分辨率定尺寸
            window_width=(0 if fullscreen else (sw if borderless else 0)),
            window_height=(0 if fullscreen else (sh if borderless else 0)),
        )
        if self.runner.start(opts):
            self._state = "connected"
            self._set_connected_ui(True)
            mode_txt = "宽屏全屏" if wide else ("全屏" if fullscreen else "窗口")
            self._append_log(f"## 开始投屏：{serial} · {preset.title} · {mode_txt}（电脑屏幕 {sw}×{sh}）")
            self.status_label.setText(f"投屏进行中 · {dev.name} · {mode_txt}")
            # 有些失败（设备离线）会让 scrcpy 启动后立刻退出，这里做一次延迟检查
            QTimer.singleShot(1200, self._check_after_start)
        else:
            self.status_label.setText("启动失败")
            self._append_log("## 启动 scrcpy 失败，请查看日志或确认 scrcpy 路径")

    def _check_after_start(self):
        """启动后检查 scrcpy 是否还活着；若已退出则复位界面。"""
        if self._state == "connected" and not self.runner.running:
            self._state = "idle"
            self._set_connected_ui(False)
            self.status_label.setText("投屏启动失败，请查看上方日志")
            self._append_log("## 投屏启动后立即退出，请根据上方日志排查（设备离线 / 未授权调试 / 线材）")

    def _on_disconnect(self):
        self.runner.stop()
        self._state = "idle"
        self._set_connected_ui(False)
        self.status_label.setText("")
        self._append_log("## 已断开")
        self.refresh_devices(auto=True)

    def _set_connected_ui(self, connected: bool):
        self.badge.setText("已连接" if connected else "未连接")
        if connected:
            self.badge.setStyleSheet(
                "background:#122b1b; border:1px solid #1f4a30; border-radius:9px;"
                "padding:2px 10px; color:#4ade80; font-size:12px;"
            )
        else:
            self.badge.setStyleSheet(
                "background:#1a212b; border:1px solid #27313f; border-radius:9px;"
                "padding:2px 10px; color:#8b98a9; font-size:12px;"
            )
        self.device_combo.setEnabled(not connected)
        for b in self.preset_btns.values():
            b.setEnabled(not connected)
        self.chk_awake.setEnabled(not connected)
        self.chk_screenoff.setEnabled(not connected)
        self.chk_fullscreen.setEnabled(not connected)
        self.chk_wide.setEnabled(not connected)
        self.chk_borderless.setEnabled(not connected and not self.chk_wide.isChecked())
        self._update_connect_enabled()

    # ------------------------------------------------------------------ USB 调试指南
    def _on_mtp_guide(self):
        mtp = list_mtp_devices()
        name = mtp[0] if mtp else "Android 手机"
        dlg = UsbDebugDialog(name, self)
        if dlg.exec_() == dlg.Accepted and dlg._found_serial:
            self._append_log(f"## USB 调试已就绪：{dlg._found_serial}，正在连接…")
            self._signature = ""
            self._auto_tried.discard(dlg._found_serial)
            self.refresh_devices(auto=True)
        else:
            self.refresh_devices(auto=True)

    # ------------------------------------------------------------------ 无线连接
    def _on_wireless(self):
        dlg = WirelessDialog(self.adb, self)
        if dlg.exec_() == dlg.Accepted:
            self._append_log(f"无线设备已连接：{dlg.connect_address}")
            self.refresh_devices(auto=True)

    # ------------------------------------------------------------------ 生命周期
    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        # 首次显示后把滚动位置拉回顶部（避免焦点导致启动时视图偏移）
        try:
            self._scroll.verticalScrollBar().setValue(0)
        except Exception:  # noqa: BLE001
            pass

    def shutdown(self):
        self._save_prefs()
        try:
            self._poll_timer.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.runner.stop()
        except Exception:  # noqa: BLE001
            pass

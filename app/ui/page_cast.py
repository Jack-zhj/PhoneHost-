"""「电视投屏」页签：DLNA 媒体库 + 手机/电脑投屏控制页 + Android 电视 adb 遥控。"""
from __future__ import annotations

import io
import os
from typing import Any, Callable, Dict, List, Optional

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QImage, QPixmap
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..core import config
from ..core.cast_server import CAST_PORT, CastServer
from .styles import COLORS

try:
    import qrcode
except Exception:  # noqa: BLE001
    qrcode = None


class _Job(QThread):
    """在后台线程里跑阻塞操作（adb 命令 / 设备扫描），完成后回主线程。"""

    done = pyqtSignal(object)

    def __init__(self, fn: Callable[[], Any], parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            r = self._fn()
        except Exception as e:  # noqa: BLE001
            r = {"ok": False, "error": str(e)}
        self.done.emit(r)


class CastPage(QWidget):
    log_signal = pyqtSignal(str)
    device_signal = pyqtSignal(object)
    state_signal = pyqtSignal(str)
    progress_signal = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.server: Optional[CastServer] = None
        self._jobs: List[_Job] = []
        self._devices: List[Dict[str, Any]] = []
        self._scanning = False
        self._adb_serial = ""
        self._sel_device = ""
        self._poll = QTimer(self)
        self._poll.setInterval(2500)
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
        title = QLabel("电视投屏")
        title.setObjectName("CardTitle")
        title.setStyleSheet("font-size: 18px;")
        head.addWidget(title)
        self.badge = QLabel("未启动")
        self.badge.setStyleSheet(
            "background:#1a212b; border:1px solid #27313f; border-radius:9px;"
            "padding:2px 10px; color:#8b98a9; font-size:12px;"
        )
        head.addWidget(self.badge)
        head.addStretch(1)
        self.btn_start = QPushButton("启动投屏服务")
        self.btn_start.setObjectName("Primary")
        self.btn_start.setMinimumHeight(34)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setObjectName("Danger")
        self.btn_stop.setMinimumHeight(34)
        self.btn_stop.setEnabled(False)
        head.addWidget(self.btn_start)
        head.addWidget(self.btn_stop)
        root.addLayout(head)

        sub = QLabel(
            "电脑 / 手机把视频投到电视并遥控：① 电脑当 DLNA 媒体库，电视「媒体/视频」应用可直接搜到播放；"
            "② 打开投屏页选视频「在电视上播放」；③ Android 电视可用 adb 连接后发送按键、启动电视上的 App"
        )
        sub.setObjectName("Muted")
        sub.setWordWrap(True)
        root.addWidget(sub)

        # ---------------- 连接卡片 ----------------
        card = QFrame()
        card.setObjectName("Card")
        cv = QHBoxLayout(card)
        cv.setContentsMargins(18, 14, 18, 14)
        cv.setSpacing(16)

        self.qr_label = QLabel()
        self.qr_label.setFixedSize(150, 150)
        self.qr_label.setAlignment(Qt.AlignCenter)
        self.qr_label.setStyleSheet("background:#ffffff; border-radius:10px; color:#8b98a9; font-size:12px;")
        self.qr_label.setText("未启动")
        cv.addWidget(self.qr_label)

        right = QVBoxLayout()
        right.setSpacing(8)
        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self.url_edit = QLineEdit()
        self.url_edit.setReadOnly(True)
        self.url_edit.setPlaceholderText("启动服务后显示手机/电脑投屏控制页地址")
        self.url_edit.setMinimumHeight(32)
        self.url_edit.setStyleSheet(
            "background:#0f141b; border:1px solid #263040; border-radius:8px; padding:6px 10px;"
            "color:#8ab6ff; font-family:Consolas,monospace;"
        )
        url_row.addWidget(self.url_edit, 1)
        self.btn_copy = QPushButton("复制")
        self.btn_copy.setObjectName("Muted")
        url_row.addWidget(self.btn_copy)
        self.btn_open = QPushButton("浏览器打开")
        self.btn_open.setObjectName("Muted")
        url_row.addWidget(self.btn_open)
        right.addLayout(url_row)

        self.status_label = QLabel("")
        self.status_label.setObjectName("Muted")
        self.status_label.setWordWrap(True)
        right.addWidget(self.status_label)

        self.now_label = QLabel("")
        self.now_label.setObjectName("Muted")
        self.now_label.setWordWrap(True)
        right.addWidget(self.now_label)
        right.addStretch(1)
        cv.addLayout(right, 1)
        root.addWidget(card)

        # ---------------- 双列：设备 + 遥控 ----------------
        grid_row = QHBoxLayout()
        grid_row.setSpacing(12)

        # 左列：电视设备
        left = QFrame()
        left.setObjectName("Card")
        lv = QVBoxLayout(left)
        lv.setContentsMargins(16, 12, 16, 14)
        lv.setSpacing(8)
        lt = QLabel("局域网电视（DLNA 投屏设备）")
        lt.setObjectName("CardTitle")
        lv.addWidget(lt)
        lrow = QHBoxLayout()
        lrow.setSpacing(8)
        self.btn_scan = QPushButton("搜索电视")
        lrow.addWidget(self.btn_scan)
        self.chk_autoscan = QCheckBox("自动搜索")
        self.chk_autoscan.setToolTip("每 20 秒在局域网里用 SSDP 搜索一次 DLNA 电视 / 投屏设备")
        lrow.addWidget(self.chk_autoscan)
        lrow.addStretch(1)
        lv.addLayout(lrow)
        self.dev_list = QListWidget()
        self.dev_list.setMinimumHeight(96)
        self.dev_list.setMaximumHeight(140)
        self.dev_list.setStyleSheet(
            "QListWidget { background:#0c1219; border:1px solid #1a2331; border-radius:10px; padding:4px; }"
            "QListWidget::item { padding:6px 8px; border-radius:7px; color:#dbe6f5; }"
            "QListWidget::item:selected { background:#1d2b45; color:#a9c8ff; }"
        )
        lv.addWidget(self.dev_list)
        self.dev_hint = QLabel("点击一台电视可设为投屏目标；未搜索到时请确认电视与电脑在同一 Wi-Fi，并在电视上打开「媒体/投屏」应用")
        self.dev_hint.setObjectName("Muted")
        self.dev_hint.setWordWrap(True)
        lv.addWidget(self.dev_hint)
        fill_row = QHBoxLayout()
        fill_row.setSpacing(8)
        fill_row.addWidget(QLabel("投电视全屏适配"))
        self.cmb_fill = QComboBox()
        self.cmb_fill.addItem("裁边铺满（横屏视频）", "crop")
        self.cmb_fill.addItem("模糊背景铺满（竖屏视频）", "blur")
        self.cmb_fill.addItem("拉伸铺满（长视频不转码）", "stretch")
        self.cmb_fill.addItem("关闭（原比例播放）", "off")
        self.cmb_fill.setMinimumWidth(190)
        fill_row.addWidget(self.cmb_fill)
        fill_row.addStretch(1)
        lv.addLayout(fill_row)
        self.fill_hint = QLabel("视频投到电视前按电视分辨率自动铺满（需要本机有 ffmpeg，未检测到时按原比例播放）")
        self.fill_hint.setObjectName("Muted")
        self.fill_hint.setWordWrap(True)
        lv.addWidget(self.fill_hint)
        grid_row.addWidget(left, 1)

        # 右列：adb 遥控器
        right_card = QFrame()
        right_card.setObjectName("Card")
        rv = QVBoxLayout(right_card)
        rv.setContentsMargins(16, 12, 16, 14)
        rv.setSpacing(8)
        rt = QLabel("Android 电视遥控（adb）")
        rt.setObjectName("CardTitle")
        rv.addWidget(rt)
        arow = QHBoxLayout()
        arow.setSpacing(8)
        self.adb_ip = QLineEdit()
        self.adb_ip.setPlaceholderText("电视 IP（网络 ADB 默认 5555，如 192.168.1.50）")
        arow.addWidget(self.adb_ip, 1)
        self.btn_adb_conn = QPushButton("连接")
        arow.addWidget(self.btn_adb_conn)
        self.btn_adb_disc = QPushButton("断开")
        arow.addWidget(self.btn_adb_disc)
        rv.addLayout(arow)

        self.adb_status = QLabel("未连接 Android 电视。电视需在「设置 → 关于 → 开发者选项」里打开 ADB 调试并允许授权。")
        self.adb_status.setObjectName("Muted")
        self.adb_status.setWordWrap(True)
        rv.addWidget(self.adb_status)

        pad = QGridLayout()
        pad.setSpacing(6)
        self._pad_buttons: List[QPushButton] = []
        pad.addWidget(self._kb("返回", "back"), 0, 0)
        pad.addWidget(self._kb("主页", "home"), 0, 1)
        pad.addWidget(self._kb("菜单", "menu"), 0, 2)
        pad.addWidget(self._kb("音-", "voldown"), 0, 3)
        pad.addWidget(self._kb("音+", "volup"), 0, 4)
        pad.addWidget(self._kb("静音", "mute"), 0, 5)

        pad.addWidget(self._kb("◀", "left"), 1, 1)
        pad.addWidget(self._kb("OK", "ok", primary=True), 1, 2)
        pad.addWidget(self._kb("▶", "right"), 1, 3)
        pad.addWidget(self._kb("电源", "power"), 1, 4)
        pad.addWidget(self._kb("⏮ 上一集", "prev"), 1, 5)

        pad.addWidget(self._kb("▲", "up"), 2, 2)
        pad.addWidget(self._kb("▼", "down"), 3, 2)
        pad.addWidget(self._kb("⏯ 播放/暂停", "play"), 2, 1)
        pad.addWidget(self._kb("⏭ 下一集", "next"), 2, 4)
        pad.addWidget(self._kb("确定", "enter"), 3, 4)
        rv.addLayout(pad)

        self.app_list = QListWidget()
        self.app_list.setMinimumHeight(110)
        self.app_list.setMaximumHeight(150)
        self.app_list.setStyleSheet(
            "QListWidget { background:#0c1219; border:1px solid #1a2331; border-radius:10px; padding:4px; }"
            "QListWidget::item { padding:6px 8px; border-radius:7px; color:#dbe6f5; }"
            "QListWidget::item:selected { background:#1d2b45; color:#a9c8ff; }"
        )
        rv.addWidget(self.app_list)
        app_row = QHBoxLayout()
        app_row.setSpacing(8)
        self.btn_apps = QPushButton("刷新电视 App 列表")
        app_row.addWidget(self.btn_apps)
        self.btn_launch = QPushButton("在电视上打开")
        self.btn_launch.setObjectName("Primary")
        app_row.addWidget(self.btn_launch)
        app_row.addStretch(1)
        rv.addLayout(app_row)
        self.app_hint = QLabel("双击 App 也可直接在电视上打开（电视需已用 adb 连接）")
        self.app_hint.setObjectName("Muted")
        self.app_hint.setWordWrap(True)
        rv.addWidget(self.app_hint)
        grid_row.addWidget(right_card, 1)
        root.addLayout(grid_row)

        # ---------------- 电视管理（安装 / 卸载 / 清缓存） ----------------
        card_mgr = QFrame()
        card_mgr.setObjectName("Card")
        mg = QVBoxLayout(card_mgr)
        mg.setContentsMargins(16, 12, 16, 14)
        mg.setSpacing(8)
        mg_title = QLabel("电视管理（adb 已连接）")
        mg_title.setObjectName("CardTitle")
        mg.addWidget(mg_title)
        self.mgr_stor = QLabel("未读取存储信息")
        self.mgr_stor.setObjectName("Muted")
        self.mgr_stor.setWordWrap(True)
        mg.addWidget(self.mgr_stor)
        mg_row = QHBoxLayout()
        mg_row.setSpacing(8)
        self.btn_stor = QPushButton("刷新存储")
        self.btn_clear_cache = QPushButton("清缓存")
        self.btn_clear_data = QPushButton("清除数据")
        self.btn_uninstall = QPushButton("卸载应用")
        self.btn_install_apk = QPushButton("安装 APK…")
        self.btn_install_apk.setObjectName("Primary")
        for b in (self.btn_stor, self.btn_clear_cache, self.btn_clear_data, self.btn_uninstall, self.btn_install_apk):
            mg_row.addWidget(b)
        mg_row.addStretch(1)
        mg.addLayout(mg_row)
        mg_hint = QLabel("清缓存/卸载/清除数据针对上面选中的电视 App；安装 APK 会把电脑上的 .apk 传到电视自动覆盖安装")
        mg_hint.setObjectName("Muted")
        mg_hint.setWordWrap(True)
        mg.addWidget(mg_hint)
        root.addWidget(card_mgr)

        # ---------------- 媒体库文件夹 ----------------
        card2 = QFrame()
        card2.setObjectName("Card")
        mv = QVBoxLayout(card2)
        mv.setContentsMargins(16, 12, 16, 14)
        mv.setSpacing(8)
        mt = QLabel("电脑媒体库（DLNA 媒体服务器，电视「媒体/视频」应用可搜到）")
        mt.setObjectName("CardTitle")
        mv.addWidget(mt)
        mrow = QHBoxLayout()
        mrow.setSpacing(8)
        self.dir_edit = QLineEdit()
        self.dir_edit.setPlaceholderText("媒体文件夹路径，如 D:\\电影")
        mrow.addWidget(self.dir_edit, 1)
        self.btn_browse = QPushButton("浏览…")
        mrow.addWidget(self.btn_browse)
        self.btn_add_dir = QPushButton("添加")
        mrow.addWidget(self.btn_add_dir)
        self.btn_rescan = QPushButton("刷新")
        mrow.addWidget(self.btn_rescan)
        mv.addLayout(mrow)
        self.dirs_label = QLabel("未添加媒体文件夹")
        self.dirs_label.setObjectName("Muted")
        self.dirs_label.setWordWrap(True)
        mv.addWidget(self.dirs_label)
        root.addWidget(card2)

        # ---------------- 使用说明 ----------------
        card3 = QFrame()
        card3.setObjectName("Card")
        v3 = QVBoxLayout(card3)
        v3.setContentsMargins(16, 12, 16, 14)
        v3.setSpacing(6)
        t3 = QLabel("使用说明")
        t3.setObjectName("CardTitle")
        v3.addWidget(t3)
        tips = [
            ("1", "点「启动投屏服务」后，本机会在局域网广播 DLNA 媒体库（名称 PhoneHost Media Server），电视的「媒体 / 视频 / 本地媒体」应用里能搜到它并直接浏览播放；同时生成投屏控制页地址，手机 / 电脑浏览器、手机 App 里的地址栏打开都能用"),
            ("2", "投屏控制页（本机浏览器 / 手机浏览器 / 公网地址）里：「视频直推」选视频文件 → 上传到电脑 → 点「在电视上播放」由电视拉流，底部进度条可点按跳转、暂停/停止/快进 30 秒；「媒体库」选电脑上的视频直接投到电视"),
            ("3", "电视搜索不到媒体库时：确认电视与电脑同一 Wi-Fi；Windows 防火墙弹窗选「专用网络」允许；部分电视需要在「媒体」应用里选「网络媒体 / DLNA」手动刷新"),
            ("4", "Android 电视遥控 / 启动电视 App：在电视「设置 → 关于」连点版本号打开开发者选项 → 打开 ADB 调试 → 填电视 IP 点「连接」（首次电视上会弹授权，请选允许）；之后可用方向键/OK/返回/音量/播放控制电视，点 App 列表可在电视上打开对应 App"),
            ("5", "手机上的远程控制：远程访问（公网）地址的页面里已带「电视投屏」标签页，手机在任意网络也能控制投屏（手机和电脑看到的是同一个投屏控制页）"),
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
            v3.addLayout(row)
        root.addWidget(card3)

        # ---------------- 日志 ----------------
        log_head = QHBoxLayout()
        lt2 = QLabel("运行日志")
        lt2.setObjectName("CardTitle")
        log_head.addWidget(lt2)
        log_head.addStretch(1)
        self.btn_clear_log = QPushButton("清空")
        self.btn_clear_log.setObjectName("Muted")
        log_head.addWidget(self.btn_clear_log)
        root.addLayout(log_head)

        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("Log")
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(400)
        self.log_view.setMinimumHeight(100)
        self.log_view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        root.addWidget(self.log_view, 1)

    def _kb(self, text: str, key: str, primary: bool = False) -> QPushButton:
        b = QPushButton(text)
        b.setProperty("castkey", key)
        b.setMinimumHeight(32)
        if primary:
            b.setObjectName("Primary")
        b.setCursor(Qt.PointingHandCursor)
        b.setStyleSheet(
            "QPushButton { background:#131b26; border:1px solid #263243; border-radius:9px; padding:5px 8px;"
            "color:#cbd7e6; font-size:12px; } QPushButton:hover { background:#182231; border-color:#35465c; }"
            "QPushButton:pressed { background:#1c3152; }"
        )
        b.clicked.connect(lambda _=False, k=key: self._send_tv_key(k))
        return b

    # ------------------------------------------------------------------ 事件
    def _wire(self):
        self.btn_start.clicked.connect(self._on_start)
        self.btn_stop.clicked.connect(self._on_stop)
        self.btn_scan.clicked.connect(self._on_scan)
        self.btn_copy.clicked.connect(self._copy_url)
        self.btn_open.clicked.connect(self._open_url)
        self.btn_browse.clicked.connect(self._on_browse)
        self.btn_add_dir.clicked.connect(self._on_add_dir)
        self.btn_rescan.clicked.connect(self._on_rescan)
        self.btn_adb_conn.clicked.connect(self._on_adb_connect)
        self.btn_adb_disc.clicked.connect(self._on_adb_disconnect)
        self.btn_apps.clicked.connect(self._on_refresh_apps)
        self.btn_launch.clicked.connect(self._on_launch_app)
        self.app_list.itemDoubleClicked.connect(lambda _it: self._on_launch_app())
        self.btn_stor.clicked.connect(self._on_refresh_storage)
        self.btn_clear_cache.clicked.connect(self._on_clear_cache)
        self.btn_clear_data.clicked.connect(self._on_clear_data)
        self.btn_uninstall.clicked.connect(self._on_uninstall_app)
        self.btn_install_apk.clicked.connect(self._on_install_apk)
        self.dev_list.itemClicked.connect(self._on_dev_clicked)
        self.btn_clear_log.clicked.connect(self.log_view.clear)
        self.log_signal.connect(self._append_log)
        self.device_signal.connect(self._apply_devices)
        self.state_signal.connect(self._apply_state)
        self.progress_signal.connect(self._apply_progress)
        self._poll.timeout.connect(self._on_poll)
        self.chk_autoscan.stateChanged.connect(self._apply_autoscan)
        self.cmb_fill.currentIndexChanged.connect(self._apply_fill_mode)

    def _apply_autoscan(self, *_a):
        # 自动搜索：开启时启动轮询，关闭时停掉轮询（仍可手动点「搜索电视」）
        if self.server is None or not self.server.running:
            return
        if self.chk_autoscan.isChecked():
            if not self._poll.isActive():
                self._poll.start()
        else:
            if self._poll.isActive():
                self._poll.stop()

    def _apply_fill_mode(self, *_a):
        mode = self.cmb_fill.currentData() or "crop"
        cfg = config.load()
        cfg["cast_fill_mode"] = mode
        cfg["cast_autofill"] = (mode != "off")
        config.save(cfg)
        s = self.server
        if s is not None and s.running:
            try:
                s.apply_fill_config(mode, mode != "off")
            except Exception:  # noqa: BLE001
                pass
        self._append_log("## 投电视全屏适配：" + {"crop": "裁边铺满", "blur": "模糊背景铺满",
                                               "stretch": "拉伸铺满（不转码）", "off": "关闭"}.get(mode, mode))

    def _load_prefs(self):
        cfg = config.load()
        self.chk_autoscan.setChecked(bool(cfg.get("cast_autoscan", True)))
        _fm = str(cfg.get("cast_fill_mode", "crop") or "crop")
        if not cfg.get("cast_autofill", True):
            _fm = "off"
        _i = self.cmb_fill.findData(_fm)
        if _i >= 0:
            self.cmb_fill.blockSignals(True)
            self.cmb_fill.setCurrentIndex(_i)
            self.cmb_fill.blockSignals(False)
        dirs = cfg.get("cast_dirs", []) or []
        if isinstance(dirs, list):
            self._set_dirs_text([str(x) for x in dirs if x])

    def _save_prefs(self):
        try:
            cfg = config.load()
            cfg["cast_autoscan"] = bool(self.chk_autoscan.isChecked())
            _fm = self.cmb_fill.currentData() or "crop"
            cfg["cast_fill_mode"] = _fm
            cfg["cast_autofill"] = (_fm != "off")
            dirs = list(self.server.library.dirs) if self.server is not None else []
            cfg["cast_dirs"] = dirs
            config.save(cfg)
        except Exception:  # noqa: BLE001
            pass

    def _append_log(self, text: str):
        self.log_view.appendPlainText(text)
        sb = self.log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    # ------------------------------------------------------------------ 启动/停止
    def _on_start(self):
        if self.server is not None and self.server.running:
            return
        self.server = CastServer(
            port=CAST_PORT,
            on_log=lambda t: self.log_signal.emit(t),
            on_device=lambda d: self.device_signal.emit(d),
            on_state=lambda s: self.state_signal.emit(s),
            on_progress=lambda p: self.progress_signal.emit(p),
        )
        cfg = config.load()
        try:
            self.server.library.set_dirs([str(x) for x in (cfg.get("cast_dirs", []) or []) if x])
        except Exception:  # noqa: BLE001
            pass
        try:
            # 视频投电视自动全屏适配（默认开启，模式 crop/blur/stretch/off）
            self.server.apply_fill_config(cfg.get("cast_fill_mode", "crop"), bool(cfg.get("cast_autofill", True)))
        except Exception:  # noqa: BLE001
            pass
        ok = self.server.start()
        if not ok:
            QMessageBox.warning(self, "启动失败", f"电视投屏服务启动失败（端口 {CAST_PORT} 可能被占用）")
            self.server = None
            return
        self._set_running_ui(True)
        if self.chk_autoscan.isChecked():
            self._poll.start()
        self.device_signal.emit(self.server.device_list())
        self._on_scan()
        self._save_prefs()

    def _on_stop(self):
        self._poll.stop()
        s = self.server
        self.server = None
        if s is not None:
            try:
                s.stop()
            except Exception:  # noqa: BLE001
                pass
        self._set_running_ui(False)
        self._save_prefs()

    def _set_running_ui(self, running: bool):
        self.btn_start.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        self._apply_state("on" if running else "off")
        if not running:
            self.url_edit.clear()
            self.qr_label.setPixmap(QPixmap())
            self.qr_label.setText("未启动")
            self.status_label.setText("")
            self.now_label.setText("")
            self.dev_list.clear()
            self.app_list.clear()

    def _apply_state(self, state: str):
        if state == "on" and self.server is not None:
            self.badge.setText("运行中")
            self.badge.setStyleSheet(
                "background:#122b1b; border:1px solid #1f4a30; border-radius:9px;"
                "padding:2px 10px; color:#4ade80; font-size:12px;"
            )
            url = f"{self.server._base}/cast"
            self.url_edit.setText(url)
            self._set_qr(url)
            self.status_label.setText(
                f"DLNA 媒体库已广播（{self.server.name}）· adb {'可用' if self.server._adb.available else '不可用'}"
            )
        else:
            self.badge.setText("未启动")
            self.badge.setStyleSheet(
                "background:#1a212b; border:1px solid #27313f; border-radius:9px;"
                "padding:2px 10px; color:#8b98a9; font-size:12px;"
            )

    def _copy_url(self):
        url = self.url_edit.text().strip()
        if not url:
            return
        try:
            QApplication.clipboard().setText(url)
            self._append_log("## 已复制投屏控制页地址")
        except Exception:  # noqa: BLE001
            pass

    def _open_url(self):
        url = self.url_edit.text().strip()
        if not url:
            return
        try:
            import webbrowser

            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 电视设备
    def _on_scan(self):
        if self.server is None or not self.server.running:
            return
        s = self.server
        self._run_bg(lambda: s.device_scan(timeout=1.5), self._after_scan)

    def _after_scan(self, devs):
        if isinstance(devs, list):
            self.device_signal.emit(devs)
        self._poll_apps_if_needed()

    def _apply_devices(self, devs):
        self._devices = list(devs or [])
        cur = self.dev_list.currentItem()
        cur_id = cur.data(Qt.UserRole) if cur is not None else ""
        self.dev_list.clear()
        sel_row = -1
        for i, d in enumerate(self._devices):
            kind = d.get("kind") or "dlna"
            tag = "可投屏" if kind == "renderer" else ("媒体服务器" if kind == "server" else ("AirPlay" if kind == "airplay" else "DLNA"))
            text = f"📺 {d.get('name') or d.get('ip')}  ·  {d.get('ip')}  [{tag}]"
            it = QListWidgetItem(text)
            it.setData(Qt.UserRole, d.get("ip") or d.get("id"))
            if d.get("ip") == self._sel_device or d.get("ip") == cur_id:
                sel_row = i
            self.dev_list.addItem(it)
        if sel_row >= 0:
            self.dev_list.setCurrentRow(sel_row)
        elif self._sel_device:
            for i, d in enumerate(self._devices):
                if d.get("ip") == self._sel_device or d.get("name") == self._sel_device:
                    self.dev_list.setCurrentRow(i)
                    break
        if not self._devices and self.server is not None and self.server.running:
            self.dev_hint.setText("暂未搜索到 DLNA 电视。请确认电视与电脑同一 Wi-Fi，并在电视上打开「媒体/投屏」应用；也可用右侧 adb 方式连接 Android 电视。")
        self._poll_apps_if_needed()

    def _on_dev_clicked(self, item: QListWidgetItem):
        ip = item.data(Qt.UserRole) or ""
        name = ""
        for d in self._devices:
            if d.get("ip") == ip:
                name = d.get("name") or ip
                break
        self._append_log(f"## 已选择投屏目标：{name or ip}（所有投屏会广播给局域网电视，选中的电视作为首选目标）")

    # ------------------------------------------------------------------ 媒体库目录
    def _set_dirs_text(self, dirs: List[str]):
        self._pending_dirs = dirs
        self.dirs_label.setText("已添加：" + "  ·  ".join(dirs) if dirs else "未添加媒体文件夹")

    def _on_browse(self):
        d = QFileDialog.getExistingDirectory(self, "选择媒体文件夹", self.dir_edit.text().strip() or os.path.expanduser("~"))
        if d:
            self.dir_edit.setText(d)

    def _on_add_dir(self):
        d = self.dir_edit.text().strip()
        if not d:
            return
        if not os.path.isdir(d):
            QMessageBox.information(self, "文件夹不存在", f"找不到文件夹：{d}")
            return
        cfg = config.load()
        dirs = [str(x) for x in (cfg.get("cast_dirs", []) or []) if x]
        if d not in dirs:
            dirs.append(d)
        cfg["cast_dirs"] = dirs
        config.save(cfg)
        self._set_dirs_text(dirs)
        self.dir_edit.clear()
        if self.server is not None:
            n = self.server.library.set_dirs(dirs)
            self._append_log(f"## 已添加媒体文件夹：{d}（共 {n} 个媒体文件）")
        else:
            self._append_log(f"## 已保存媒体文件夹：{d}（启动投屏服务后生效）")

    def _on_rescan(self):
        if self.server is not None:
            n = self.server.library.scan(force=True)
            self._append_log(f"## 媒体库已刷新：{n} 个媒体文件")

    # ------------------------------------------------------------------ adb 电视
    def _run_bg(self, fn: Callable[[], Any], cb: Callable[[Any], None]):
        job = _Job(fn, self)
        self._jobs.append(job)

        def _done(r):
            try:
                self._jobs.remove(job)
            except ValueError:
                pass
            try:
                cb(r)
            except Exception as e:  # noqa: BLE001
                self._append_log(f"## 后台任务回调异常：{e}")

        job.done.connect(_done)
        job.start()

    def _on_adb_connect(self):
        if self.server is None:
            self._append_log("## 请先启动投屏服务")
            return
        ip = self.adb_ip.text().strip()
        if not ip:
            QMessageBox.information(self, "需要电视 IP", "请填写电视 IP（如 192.168.1.50），网络 ADB 默认 5555 端口")
            return
        s = self.server
        self.adb_status.setText("正在连接电视 adb…")

        def work():
            ok, text = s.adb_connect(ip)
            return {"ok": ok, "text": text, "ip": ip}

        self._run_bg(work, self._after_adb_connect)

    def _after_adb_connect(self, r):
        if not isinstance(r, dict):
            return
        ok = bool(r.get("ok"))
        text = str(r.get("text") or "")
        self._append_log(f"## adb 连接 {'成功' if ok else '失败'}：{text[:180]}")
        self.adb_status.setText(("adb 已连接：" + text[:160]) if ok else ("连接失败：" + text[:160]))
        self._on_poll()

    def _on_adb_disconnect(self):
        if self.server is None:
            return
        s = self.server
        self._run_bg(lambda: s.adb_disconnect(self.adb_ip.text().strip()), lambda r: self._append_log("## 已断开 adb：" + str(r)[:120]))

    def _on_refresh_apps(self):
        if self.server is None or not self._adb_serial:
            self._append_log("## 先连接 Android 电视（填电视 IP 点「连接」）")
            return
        s = self.server
        serial = self._adb_serial
        self._run_bg(lambda: s.adb_app_list(serial), self._after_apps)

    def _after_apps(self, apps):
        if not isinstance(apps, list):
            return
        self.app_list.clear()
        for a in apps:
            nm = a.get("name") or a.get("package") or ""
            pkg = a.get("package") or ""
            it = QListWidgetItem(f"{nm}   ({pkg})")
            it.setData(Qt.UserRole, pkg)
            self.app_list.addItem(it)
        if apps:
            self.app_list.setCurrentRow(0)

    def _on_launch_app(self):
        if self.server is None or not self._adb_serial:
            self._append_log("## 先连接 Android 电视")
            return
        it = self.app_list.currentItem()
        if it is None:
            return
        pkg = it.data(Qt.UserRole) or ""
        s = self.server
        serial = self._adb_serial
        def back(r):
            if isinstance(r, tuple) and r and r[0]:
                self._append_log(f"## 已在电视上打开：{pkg}")
            else:
                err = r[1] if isinstance(r, tuple) and len(r) > 1 else r
                self._append_log(f"## 打开 {pkg} 失败：{str(err)[:140]}")
        self._run_bg(lambda: s.adb_launch(serial, pkg), back)

    # ------------------------------------------------------------------ 电视管理（安装/卸载/清缓存）
    @staticmethod
    def _fmt_sz(n) -> str:
        try:
            n = float(n or 0)
        except (TypeError, ValueError):
            return "0 B"
        for u in ("B", "KB", "MB", "GB", "TB"):
            if n < 1024 or u == "TB":
                return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
            n /= 1024.0
        return f"{n:.1f} TB"

    def _mgr_serial(self) -> str:
        if self._adb_serial:
            return self._adb_serial
        if self.server is not None:
            try:
                devs = self.server.adb_tv_list()
            except Exception:  # noqa: BLE001
                devs = []
            if devs:
                self._adb_serial = str(devs[0].get("serial") or "")
        return self._adb_serial

    def _on_refresh_storage(self):
        if self.server is None:
            self._append_log("## 请先启动投屏服务")
            return
        serial = self._mgr_serial()
        if not serial:
            self.mgr_stor.setText("先连接 Android 电视（上方填电视 IP 点「连接」）")
            return
        s = self.server
        self.mgr_stor.setText("正在读取电视存储信息…")

        def back(r):
            if not isinstance(r, dict) or not r.get("ok"):
                self.mgr_stor.setText("读取存储失败：" + str((r or {}).get("error") or "未知")[:120])
                return
            parts = []
            if r.get("total"):
                parts.append(f"存储：已用 {self._fmt_sz(r.get('used'))} / 共 {self._fmt_sz(r.get('total'))}，剩余 {self._fmt_sz(r.get('free'))}")
            if r.get("cache"):
                parts.append(f"应用缓存：{self._fmt_sz(r.get('cache'))}")
            if r.get("app_data"):
                parts.append(f"应用数据：{self._fmt_sz(r.get('app_data'))} · 应用大小：{self._fmt_sz(r.get('app_size'))}")
            self.mgr_stor.setText("  |  ".join(parts) or "存储信息为空")
            self._append_log("## 电视存储：" + ("  ".join(parts) or "空"))

        self._run_bg(lambda: s.adb_storage(serial), back)

    def _selected_pkg(self) -> str:
        it = self.app_list.currentItem()
        if it is None:
            return ""
        return str(it.data(Qt.UserRole) or "")

    def _on_clear_cache(self):
        if self.server is None:
            return
        pkg = self._selected_pkg()
        if not pkg:
            self._append_log("## 先在 App 列表里选中一个电视 App")
            return
        if QMessageBox.question(self, "清理缓存", f"清理「{pkg}」的缓存？（不会删除数据）") != QMessageBox.Yes:
            return
        s = self.server
        serial = self._mgr_serial()

        def back(r):
            if isinstance(r, dict) and r.get("ok"):
                self._append_log(f"## 已清理缓存：{pkg}")
                self._on_refresh_storage()
                return
            if isinstance(r, dict) and r.get("need_full"):
                ans = QMessageBox.question(
                    self, "只清缓存不可用",
                    f"{r.get('error') or '这台设备不支持只清缓存'}\n\n是否改为「清除数据」？（会清空该 App 的数据和缓存）",
                )
                if ans == QMessageBox.Yes:
                    self._run_bg(lambda: s.adb_clear_data(serial, pkg), self._after_clear_data(pkg))
                return
            self._append_log(f"## 清理缓存失败：{str((r or {}).get('error') or r)[:160]}")

        self._run_bg(lambda: s.adb_clear_cache(serial, pkg), back)

    def _after_clear_data(self, pkg: str):
        def back(r):
            if isinstance(r, dict) and r.get("ok"):
                self._append_log(f"## 已清除数据：{pkg}")
                self._on_refresh_storage()
            else:
                self._append_log(f"## 清除数据失败：{str((r or {}).get('error') or r)[:160]}")
        return back

    def _on_clear_data(self):
        if self.server is None:
            return
        pkg = self._selected_pkg()
        if not pkg:
            self._append_log("## 先在 App 列表里选中一个电视 App")
            return
        if QMessageBox.question(
            self, "清除数据",
            f"确定清除「{pkg}」的全部数据与缓存？\n该 App 的登录状态/设置会丢失，下次打开需重新设置。",
        ) != QMessageBox.Yes:
            return
        s = self.server
        serial = self._mgr_serial()
        self._run_bg(lambda: s.adb_clear_data(serial, pkg), self._after_clear_data(pkg))

    def _on_uninstall_app(self):
        if self.server is None:
            return
        pkg = self._selected_pkg()
        if not pkg:
            self._append_log("## 先在 App 列表里选中一个电视 App")
            return
        if QMessageBox.question(self, "卸载应用", f"确定从电视卸载「{pkg}」？") != QMessageBox.Yes:
            return
        s = self.server
        serial = self._mgr_serial()

        def back(r):
            if isinstance(r, tuple) and r and r[0]:
                self._append_log(f"## 已卸载：{pkg}")
                self._on_refresh_apps()
                self._on_refresh_storage()
            else:
                err = r[1] if isinstance(r, tuple) and len(r) > 1 else r
                self._append_log(f"## 卸载 {pkg} 失败：{str(err)[:160]}")

        self._run_bg(lambda: s.adb_uninstall(serial, pkg), back)

    def _on_install_apk(self):
        if self.server is None:
            self._append_log("## 请先启动投屏服务")
            return
        serial = self._mgr_serial()
        if not serial:
            self._append_log("## 先连接 Android 电视（填电视 IP 点「连接」）")
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择要安装到电视的 APK", "", "Android 安装包 (*.apk)")
        if not path:
            return
        s = self.server
        self._append_log(f"## 正在安装 APK 到电视：{os.path.basename(path)} …")
        self.mgr_stor.setText("正在安装 APK 到电视…")

        def back(r):
            if isinstance(r, dict) and r.get("ok"):
                self._append_log(f"## 已安装到电视：{r.get('name') or os.path.basename(path)}")
                self.mgr_stor.setText(f"已安装：{r.get('name') or os.path.basename(path)}")
                self._on_refresh_apps()
                self._on_refresh_storage()
            else:
                err = (r or {}).get("text") or (r or {}).get("error") or str(r)
                self._append_log(f"## 安装 APK 失败：{str(err)[:200]}")
                self.mgr_stor.setText("安装失败：" + str(err)[:120])

        self._run_bg(lambda: s.adb_install(serial, path), back)

    def _send_tv_key(self, key: str):
        if self.server is None:
            self._append_log("## 请先启动投屏服务")
            return
        s = self.server
        # 没手动选电视时自动取当前 adb 在线设备，手机 / 电脑都能直接遥控
        if not self._adb_serial:
            try:
                devs = s.adb_tv_list()
            except Exception:  # noqa: BLE001
                devs = []
            if devs:
                self._adb_serial = str(devs[0].get("serial") or "")
                self.adb_status.setText(f"adb 已连接电视：{devs[0].get('name') or self._adb_serial}（{self._adb_serial}）")
        if not self._adb_serial:
            self._append_log("## 先连接 Android 电视（右侧填电视 IP 点「连接」）")
            return
        serial = self._adb_serial
        self._run_bg(lambda: s.adb_key(serial, key), lambda r: self._after_key(key, r))

    def _after_key(self, key: str, r):
        if isinstance(r, tuple) and r and r[0]:
            return
        err = r[1] if isinstance(r, tuple) and len(r) > 1 else r
        self._append_log(f"## 电视按键 {key} 发送失败：{str(err)[:120]}")

    # ------------------------------------------------------------------ 轮询状态
    def _on_poll(self):
        if self.server is None or not self.server.running:
            return
        s = self.server
        if self.chk_autoscan.isChecked() and not self._scanning:
            self._scanning = True
            def _scan_done(_r):
                self._scanning = False
            self._run_bg(lambda: s.device_scan(timeout=1.2), _scan_done)
        try:
            st = s.public_status()
        except Exception:  # noqa: BLE001
            return
        adb_devs = st.get("adb_devices") or []
        if adb_devs:
            self._adb_serial = adb_devs[0].get("serial") or ""
            nm = adb_devs[0].get("name") or self._adb_serial
            self.adb_status.setText(f"adb 已连接电视：{nm}（{self._adb_serial}）")
        elif self._adb_serial:
            self._adb_serial = ""
            self.app_list.clear()
            self.adb_status.setText("未连接 Android 电视。电视需在「设置 → 关于 → 开发者选项」里打开 ADB 调试并允许授权。")
        # 设备列表：如果 UI 还是空的但服务端搜到了，补上
        devs = st.get("devices") or []
        if devs and len(devs) != len(self._devices):
            self.device_signal.emit(devs)
        # 当前播放状态
        now = st.get("now") or {}
        if now:
            pos = int(now.get("position") or 0)
            dur = int(now.get("duration") or 0)
            self.now_label.setText(f"电视正在播放：{now.get('title') or ''}  ·  {'已暂停' if now.get('paused') else '播放中'}  ·  {pos}s" + (f" / {dur}s" if dur else ""))
        elif self.now_label.text():
            self.now_label.setText("")

    def _poll_apps_if_needed(self):
        # 已选电视但 App 列表为空时，首次自动拉取（adb 在线时）
        if self.server is not None and self._adb_serial and self.app_list.count() == 0:
            pass

    def _apply_progress(self, p):
        if not isinstance(p, dict):
            return
        title = p.get("title") or ""
        if title:
            self.now_label.setText(f"电视正在播放：{title}")
        else:
            # 电视已停止（cast_control('stop') 会推空 dict）→ 清掉“正在播放”
            self.now_label.setText("")

    # ------------------------------------------------------------------ 二维码
    def _set_qr(self, url: str):
        if qrcode is None:
            self.qr_label.setText("未安装 qrcode 库")
            return
        try:
            qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=6, border=2)
            qr.add_data(url)
            qr.make(fit=True)
            pil = qr.make_image(fill_color="black", back_color="white").convert("RGB")
            buf = io.BytesIO()
            pil.save(buf, "PNG")
            img = QImage.fromData(buf.getvalue(), "PNG")
            pix = QPixmap.fromImage(img).scaled(150, 150, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.qr_label.setPixmap(pix)
        except Exception as e:  # noqa: BLE001
            self.qr_label.setText(f"二维码生成失败：{e}")

    # ------------------------------------------------------------------ 生命周期
    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        # 把已保存的媒体目录显示出来
        cfg = config.load()
        dirs = [str(x) for x in (cfg.get("cast_dirs", []) or []) if x]
        if dirs and self.dirs_label.text() in ("", "未添加媒体文件夹"):
            self._set_dirs_text(dirs)

    def shutdown(self):
        self._poll.stop()
        self._save_prefs()
        s = self.server
        self.server = None
        if s is not None:
            try:
                s.stop()
            except Exception:  # noqa: BLE001
                pass

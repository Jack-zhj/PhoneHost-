"""主窗口：侧边栏导航 + 「电脑控制手机」/「手机控制电脑」双页签。"""
from __future__ import annotations

import os
import sys
from typing import Dict, Optional

from PyQt5.QtCore import Qt, QSize
from PyQt5.QtGui import QIcon, QPixmap
from PyQt5.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from ..core import config
from ..core.adb import Adb
from ..core.scrcpy_runner import ScrcpyRunner
from .page_cast import CastPage
from .page_reverse import ReversePage
from .page_scrcpy import ScrcpyPage
from .styles import QSS


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.cfg = config.load()
        self.setWindowTitle(f"{config.APP_TITLE}  v{config.APP_VERSION}")
        # 初始尺寸：不超过当前屏幕可用区域
        avail = QApplication.primaryScreen().availableGeometry()
        init_w = min(int(self.cfg.get("window_w", 1040)), max(760, int(avail.width() * 0.92)))
        init_h = min(int(self.cfg.get("window_h", 660)), max(520, int(avail.height() * 0.92)))
        self.resize(init_w, init_h)
        self.setMinimumSize(760, 520)

        icon_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "resources", "icon.ico")
        if not os.path.isfile(icon_path) and getattr(sys, "frozen", False):
            icon_path = os.path.join(getattr(sys, "_MEIPASS", ""), "resources", "icon.ico")
        if os.path.isfile(icon_path):
            self.setWindowIcon(QIcon(icon_path))

        root_widget = QWidget()
        root_widget.setObjectName("Root")
        root = QHBoxLayout(root_widget)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---------------- 侧边栏 ----------------
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(220)
        side_lay = QVBoxLayout(sidebar)
        side_lay.setContentsMargins(14, 18, 14, 14)
        side_lay.setSpacing(6)

        brand = QLabel("手机主机管家")
        brand.setObjectName("Brand")
        side_lay.addWidget(brand)
        brand_sub = QLabel("Phone Host · 让旧手机发挥余热")
        brand_sub.setObjectName("BrandSub")
        side_lay.addWidget(brand_sub)
        side_lay.addSpacing(18)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons: Dict[str, QPushButton] = {}
        nav_items = [("scrcpy", "电脑控制手机"), ("reverse", "手机控制电脑"), ("cast", "电视投屏")]
        for key, text in nav_items:
            b = QPushButton(text)
            b.setObjectName("NavBtn")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            self.nav_buttons[key] = b
            self.nav_group.addButton(b)
            side_lay.addWidget(b)

        side_lay.addStretch(1)

        foot = QLabel(f"v{config.APP_VERSION} · 本地运行，无需联网账号")
        foot.setObjectName("SidebarFoot")
        foot.setWordWrap(True)
        side_lay.addWidget(foot)

        root.addWidget(sidebar)

        # ---------------- 内容区 ----------------
        self.stack = QStackedWidget()
        self.page_scrcpy = ScrcpyPage()
        self.stack.addWidget(self.page_scrcpy)

        self.page_reverse = ReversePage()
        self.stack.addWidget(self.page_reverse)

        self.page_cast = CastPage()
        self.stack.addWidget(self.page_cast)

        root.addWidget(self.stack, 1)
        self.setCentralWidget(root_widget)

        # 状态栏
        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self._refresh_env_status()

        self.nav_buttons["scrcpy"].setChecked(True)
        self.stack.setCurrentIndex(0)

        self.nav_buttons["scrcpy"].clicked.connect(lambda: self._switch(0))
        self.nav_buttons["reverse"].clicked.connect(lambda: self._switch(1))
        self.nav_buttons["cast"].clicked.connect(lambda: self._switch(2))

    def _switch(self, index: int):
        self.stack.setCurrentIndex(index)

    def _refresh_env_status(self):
        adb = Adb()
        runner = ScrcpyRunner()
        parts = []
        parts.append("adb: 已就绪" if adb.available else "adb: 未找到（无线连接不可用）")
        parts.append("scrcpy: " + (runner.version() or "未找到") if runner.available else "scrcpy: 未找到")
        self.status.showMessage("   |   ".join(parts))

    def closeEvent(self, event):  # noqa: N802
        # 保存窗口尺寸与设置
        self.cfg["window_w"] = self.width()
        self.cfg["window_h"] = self.height()
        config.save(self.cfg)
        try:
            self.page_scrcpy.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.page_reverse.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.page_cast.shutdown()
        except Exception:  # noqa: BLE001
            pass
        super().closeEvent(event)

"""「USB 调试开启指南」对话框：针对已通过 MTP 连接但未开 adb 的手机给出分步说明。

对话框打开期间会每 1.5 秒自动检测 adb 设备：
- 一旦检测到在线设备，自动提示成功并关闭；
- 检测到「未授权」时，提示去手机上点「允许 USB 调试」。
"""
from __future__ import annotations

from typing import List

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from ..core.adb import Adb
from ..core.device_probe import GENERIC_COMMON, detect_brand, steps_for


class _AdbCheck(QThread):
    """后台跑一次 adb devices，不阻塞对话框。"""
    done = pyqtSignal(object)

    def __init__(self, adb: Adb):
        super().__init__()
        self.adb = adb

    def run(self):
        try:
            res = self.adb.devices()
        except Exception:  # noqa: BLE001
            res = []
        self.done.emit(res)


class UsbDebugDialog(QDialog):
    def __init__(self, device_name: str, parent=None):
        super().__init__(parent)
        self.device_name = device_name
        self.adb = Adb()
        self._checking = False
        self._workers: List[_AdbCheck] = []
        self._found_serial: str = ""
        brand = detect_brand(device_name)
        steps = steps_for(device_name)

        self.setWindowTitle("开启 USB 调试")
        self.setModal(True)
        self.setMinimumWidth(520)
        self.setStyleSheet(
            """
            QDialog { background: #121720; }
            QLabel#DlgTitle { color: #e8eef5; font-size: 16px; font-weight: 600; }
            QLabel#DlgSub { color: #8b98a9; font-size: 12px; }
            QLabel#StepNum { color: #8ab6ff; font-size: 12px; font-weight: 600; }
            QLabel#StepText { color: #dbe3ec; font-size: 13px; }
            QLabel#Warn { color: #f59e0b; font-size: 12px; }
            QLabel#Tip { color: #6b7788; font-size: 12px; }
            QLabel#StatusWait { color: #8b98a9; font-size: 12px; }
            QLabel#StatusOk { color: #4ade80; font-size: 12px; font-weight: 600; }
            QLabel#StatusWarn { color: #f5c76b; font-size: 12px; }
            """
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.setSpacing(10)

        self.title_label = QLabel(f"检测到手机「{self.device_name}」，但还没开启 USB 调试")
        self.title_label.setObjectName("DlgTitle")
        self.title_label.setWordWrap(True)
        root.addWidget(self.title_label)

        sub = QLabel(
            f"它已经以「便携设备 / MTP」方式连上电脑（厂商：{brand}），"
            "只要按下面步骤开启 USB 调试，本工具就能投屏。"
        )
        sub.setObjectName("DlgSub")
        sub.setWordWrap(True)
        root.addWidget(sub)

        # ---------------- 步骤卡片 ----------------
        card = QFrame()
        card.setObjectName("Card")
        card.setStyleSheet("QFrame#Card { background: #151a22; border: 1px solid #222a36; border-radius: 12px; }")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(16, 12, 16, 12)
        cv.setSpacing(8)
        for i, text in enumerate(steps, 1):
            row = QHBoxLayout()
            row.setSpacing(10)
            num = QLabel(f"{i}")
            num.setObjectName("StepNum")
            num.setFixedWidth(18)
            num.setAlignment(Qt.AlignTop)
            lbl = QLabel(text)
            lbl.setObjectName("StepText")
            lbl.setWordWrap(True)
            row.addWidget(num)
            row.addWidget(lbl, 1)
            cv.addLayout(row)
        root.addWidget(card)

        # ---------------- 常见坑 ----------------
        tips_title = QLabel("常见坑")
        tips_title.setObjectName("Warn")
        root.addWidget(tips_title)
        tips = QVBoxLayout()
        tips.setSpacing(4)
        for t in GENERIC_COMMON:
            lbl = QLabel("· " + t)
            lbl.setObjectName("Tip")
            lbl.setWordWrap(True)
            tips.addWidget(lbl)
        root.addLayout(tips)

        # ---------------- 实时状态 ----------------
        self.status_label = QLabel("正在自动检测… 开好 USB 调试后插拔一次数据线即可，无需再点按钮。")
        self.status_label.setObjectName("StatusWait")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        root.addSpacing(4)
        foot = QHBoxLayout()
        self.btn_check = QPushButton("我开好了，立即重试")
        self.btn_check.setObjectName("Primary")
        self.btn_check.setMinimumHeight(34)
        foot.addWidget(self.btn_check)
        foot.addStretch(1)
        self.btn_close = QPushButton("关闭")
        foot.addWidget(self.btn_close)
        root.addLayout(foot)

        self.btn_check.clicked.connect(self._manual_check)
        self.btn_close.clicked.connect(self.reject)

        # 定时自动检测
        self._timer = QTimer(self)
        self._timer.setInterval(1500)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._tick()

    # ------------------------------------------------------------------ 检测逻辑
    def _tick(self):
        if self._checking:
            return
        self._checking = True
        w = _AdbCheck(self.adb)
        self._workers.append(w)
        w.done.connect(self._on_result)
        w.finished.connect(lambda: self._workers.remove(w) if w in self._workers else None)
        w.start()

    def _on_result(self, result):
        self._checking = False
        if not isinstance(result, list):
            result = []
        online = [d for d in result if d.online]
        unauth = [d for d in result if d.state == "unauthorized"]
        if online:
            d = online[0]
            self._found_serial = d.serial
            self.status_label.setObjectName("StatusOk")
            self.status_label.setStyleSheet("color:#4ade80; font-size:12px; font-weight:600;")
            self.status_label.setText(f"检测到设备已就绪：{d.name}（{d.serial}）—— 关闭本窗口即可投屏。")
            self.btn_check.setText("设备已就绪，开始投屏")
            self._timer.stop()
            return
        if unauth:
            self.status_label.setStyleSheet("color:#f5c76b; font-size:12px;")
            self.status_label.setText(
                "检测到手机，但还没授权：请查看手机屏幕上的「允许 USB 调试吗？」弹窗，"
                "勾选「始终允许」并点确定。"
            )
            return
        # 还没看到
        if self.status_label.objectName() != "StatusOk":
            self.status_label.setStyleSheet("color:#8b98a9; font-size:12px;")
            self.status_label.setText(
                "还在等手机出现… 请确认 USB 调试已打开，并已重新插拔数据线。"
            )

    def _manual_check(self):
        if self._found_serial:
            self.accept()
        else:
            self._tick()

    def closeEvent(self, event):  # noqa: N802
        self._timer.stop()
        super().closeEvent(event)

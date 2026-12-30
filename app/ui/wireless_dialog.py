"""无线调试（Android 11+）配对与连接对话框。"""
from __future__ import annotations

from typing import List, Tuple

from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)


class _Worker(QThread):
    done = pyqtSignal(bool, str)

    def __init__(self, fn, *args):
        super().__init__()
        self._fn = fn
        self._args = args

    def run(self):
        try:
            ok, text = self._fn(*self._args)
        except Exception as e:  # noqa: BLE001
            ok, text = False, str(e)
        self.done.emit(ok, text)


class WirelessDialog(QDialog):
    """两步：配对（Android 11+）后连接。"""

    def __init__(self, adb, parent=None):
        super().__init__(parent)
        self.adb = adb
        self.connect_address: str = ""
        self._workers: List[_Worker] = []
        self.setWindowTitle("无线连接手机")
        self.setModal(True)
        self.setFixedWidth(420)
        self.setStyleSheet(
            """
            QDialog { background: #121720; }
            QLabel#Step { color: #8ab6ff; font-size: 12px; font-weight: 600; }
            QLabel#DlgTitle { color: #e8eef5; font-size: 15px; font-weight: 600; }
            QLabel#DlgHint { color: #6b7788; font-size: 12px; }
            """
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.setSpacing(10)

        title = QLabel("无线连接手机")
        title.setObjectName("DlgTitle")
        root.addWidget(title)

        hint = QLabel(
            "手机需为 Android 11 及以上。\n"
            "先在手机上打开：设置 → 开发者选项 → 无线调试。"
        )
        hint.setObjectName("DlgHint")
        hint.setWordWrap(True)
        root.addWidget(hint)

        # ---------- 第一步：配对 ----------
        step1 = QLabel("第 1 步 · 配对（首次使用需要）")
        step1.setObjectName("Step")
        root.addWidget(step1)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.pair_addr = QLineEdit()
        self.pair_addr.setPlaceholderText("配对地址，如 192.168.1.5:37777")
        self.pair_code = QLineEdit()
        self.pair_code.setPlaceholderText("6 位配对码")
        self.pair_code.setFixedWidth(110)
        self.btn_pair = QPushButton("配对")
        self.btn_pair.setObjectName("Primary")
        row1.addWidget(self.pair_addr, 1)
        row1.addWidget(self.pair_code)
        row1.addWidget(self.btn_pair)
        root.addLayout(row1)

        self.pair_result = QLabel("")
        self.pair_result.setObjectName("DlgHint")
        self.pair_result.setWordWrap(True)
        root.addWidget(self.pair_result)

        # ---------- 第二步：连接 ----------
        step2 = QLabel("第 2 步 · 连接")
        step2.setObjectName("Step")
        root.addWidget(step2)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.conn_addr = QLineEdit()
        self.conn_addr.setPlaceholderText("连接地址，如 192.168.1.5:37001")
        self.btn_connect = QPushButton("连接")
        self.btn_connect.setObjectName("Primary")
        row2.addWidget(self.conn_addr, 1)
        row2.addWidget(self.btn_connect)
        root.addLayout(row2)

        self.conn_result = QLabel("")
        self.conn_result.setObjectName("DlgHint")
        self.conn_result.setWordWrap(True)
        root.addWidget(self.conn_result)

        root.addSpacing(4)
        foot = QHBoxLayout()
        foot.addStretch(1)
        self.btn_close = QPushButton("关闭")
        foot.addWidget(self.btn_close)
        root.addLayout(foot)

        self.btn_pair.clicked.connect(self._on_pair)
        self.btn_connect.clicked.connect(self._on_connect)
        self.btn_close.clicked.connect(self.reject)

    # ---- 异步执行 ----
    def _run_async(self, fn, *args, on_done=None):
        w = _Worker(fn, *args)
        self._workers.append(w)

        def _finish(ok: bool, text: str):
            try:
                if on_done:
                    on_done(ok, text)
            finally:
                if w in self._workers:
                    self._workers.remove(w)

        w.done.connect(_finish)
        w.start()

    def _set_busy(self, busy: bool):
        for b in (self.btn_pair, self.btn_connect):
            b.setEnabled(not busy)

    # ---- 配对 ----
    def _on_pair(self):
        addr = self.pair_addr.text().strip()
        code = self.pair_code.text().strip()
        if not addr or not code:
            self.pair_result.setText("请填写配对地址和配对码")
            return
        self.pair_result.setText("正在配对…")
        self._set_busy(True)
        self._run_async(self.adb.pair, addr, code, on_done=self._pair_done)

    def _pair_done(self, ok: bool, text: str):
        self._set_busy(False)
        if ok:
            self.pair_result.setText("配对成功，请填写上面的连接地址进行第 2 步。")
            self.pair_result.setStyleSheet("color:#22c55e;")
            if self.pair_addr.text().strip() and not self.conn_addr.text().strip():
                # 尝试自动去掉配对端口之外不猜端口，交给用户填
                pass
        else:
            self.pair_result.setStyleSheet("color:#f08a8a;")
            self.pair_result.setText("配对失败：" + (text or "请检查地址/配对码，并在手机上确认"))

    # ---- 连接 ----
    def _on_connect(self):
        addr = self.conn_addr.text().strip()
        if not addr:
            self.conn_result.setText("请填写连接地址")
            return
        self.conn_result.setText("正在连接…")
        self._set_busy(True)
        self._run_async(self.adb.connect, addr, on_done=self._connect_done)

    def _connect_done(self, ok: bool, text: str):
        self._set_busy(False)
        if ok:
            self.connect_address = self.conn_addr.text().strip()
            self.conn_result.setStyleSheet("color:#22c55e;")
            self.conn_result.setText("连接成功，关闭此窗口后选择该设备即可投屏。")
            self.accept()
        else:
            self.conn_result.setStyleSheet("color:#f08a8a;")
            self.conn_result.setText("连接失败：" + (text or "请确认手机与电脑在同一 Wi-Fi"))

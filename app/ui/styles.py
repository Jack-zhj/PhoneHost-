"""全局样式表与调色板（扁平深色主题）。"""
from __future__ import annotations

import os
import sys

COLORS = {
    "bg": "#0a0d12",
    "panel": "#111722",
    "panel2": "#161e2b",
    "border": "#222c3a",
    "text": "#eef4fb",
    "muted": "#8e9cb0",
    "accent": "#4f8ef7",
    "accent_hover": "#3b77e6",
    "green": "#34d399",
    "red": "#f87171",
    "amber": "#fbbf24",
    "violet": "#a78bfa",
}

QSS = """
* { font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", sans-serif; }
QWidget#Root { background: #0a0d12; }
QWidget { color: #eef4fb; font-size: 13px; }

/* 侧边栏（带纵向渐变层次） */
QFrame#Sidebar {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #0d1219, stop:1 #080b10);
    border-right: 1px solid #19212c;
}
QLabel#Brand { color: #ffffff; font-size: 17px; font-weight: 700; letter-spacing: 0.5px; }
QLabel#BrandSub { color: #64748b; font-size: 11px; }
QPushButton#NavBtn {
    background: transparent; border: 1px solid transparent; border-radius: 10px;
    color: #93a2b8; text-align: left; padding: 11px 15px; font-size: 13.5px;
}
QPushButton#NavBtn:hover { background: #121a26; color: #dbe6f5; }
QPushButton#NavBtn:checked {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #1b3157, stop:1 #16243c);
    border: 1px solid #2c4a78; color: #a9c8ff; font-weight: 600;
}
QLabel#SidebarFoot { color: #4a5768; font-size: 11px; }

/* 卡片：轻微渐变 + 柔边 */
QFrame#Card {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #131b27, stop:1 #0f151f);
    border: 1px solid #202a38; border-radius: 14px;
}
QLabel#CardTitle { color: #f1f6fc; font-size: 14px; font-weight: 700; letter-spacing: 0.3px; }
QLabel#Muted { color: #8e9cb0; font-size: 12px; }
QLabel#Hint { color: #6b7a8f; font-size: 12px; }

/* 按钮 */
QPushButton {
    background: #18212e; color: #dbe6f5; border: 1px solid #293545;
    border-radius: 9px; padding: 8px 14px;
}
QPushButton:hover { background: #1f2b3c; border-color: #3b4c63; }
QPushButton:pressed { background: #141c27; }
QPushButton:disabled { background: #121821; color: #49566a; border-color: #1c2430; }

QPushButton#Primary {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #5b97ff, stop:1 #3d7cf0);
    border: 1px solid #5b97ff; color: #ffffff; font-weight: 700;
}
QPushButton#Primary:hover { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #6aa3ff, stop:1 #4a86f5); }
QPushButton#Primary:disabled { background: #1a2942; border-color: #1a2942; color: #5d7590; }
QPushButton#Danger { background: #2a1a1e; border: 1px solid #4a2a30; color: #f59a9a; }
QPushButton#Danger:hover { background: #3a2329; }
QPushButton#Danger:disabled { background: #121821; border-color: #1c2430; color: #49566a; }

QPushButton#Preset {
    background: #131b26; border: 1px solid #263243; border-radius: 11px;
    padding: 12px 10px; color: #cbd7e6; font-weight: 600; font-size: 13px;
}
QPushButton#Preset:hover { background: #182231; border-color: #35465c; }
QPushButton#Preset:checked {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #1c3152, stop:1 #16263f);
    border: 1px solid #4f8ef7; color: #a9c8ff;
}

/* 输入控件 */
QComboBox, QLineEdit {
    background: #0c1219; border: 1px solid #223040; border-radius: 9px;
    padding: 6px 10px; color: #eef4fb; selection-background-color: #3b82f6;
}
QComboBox:hover, QLineEdit:hover { border-color: #35485f; }
QComboBox:focus, QLineEdit:focus { border-color: #4f8ef7; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox QAbstractItemView {
    background: #121a26; border: 1px solid #2a3444; color: #eef4fb;
    selection-background-color: #1d2b45; outline: none;
}
QCheckBox { spacing: 8px; color: #cbd7e6; }
QCheckBox:disabled { color: #5b6878; }
QCheckBox::indicator {
    width: 16px; height: 16px;
    image: url(__CHK_OFF__);
    border: none; background: transparent;
}
QCheckBox::indicator:hover { image: url(__CHK_OFF_HOVER__); }
QCheckBox::indicator:checked { image: url(__CHK_ON__); border: none; background: transparent; }
QCheckBox::indicator:checked:hover { image: url(__CHK_ON__); }
QCheckBox::indicator:disabled { image: url(__CHK_OFF_DISABLED__); }
QCheckBox::indicator:checked:disabled { image: url(__CHK_ON_DISABLED__); }

/* 信息格 */
QFrame#InfoCell {
    background: #0e151f; border: 1px solid #1d2836; border-radius: 10px;
}
QLabel#InfoKey { color: #6b7a8f; font-size: 11px; }
QLabel#InfoVal { color: #eef4fb; font-size: 13px; font-weight: 600; }

/* 日志 */
QPlainTextEdit#Log {
    background: #080c12; border: 1px solid #1a2331; border-radius: 11px;
    color: #9db0c6; font-family: "Cascadia Mono", "Consolas", monospace; font-size: 12px;
    padding: 10px; selection-background-color: #1d2b45;
}

/* 分隔线 */
QFrame#Line { background: #1a2331; max-height: 1px; min-height: 1px; border: none; }

/* 滚动条 */
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: #263243; border-radius: 5px; min-height: 30px; }
QScrollBar::handle:vertical:hover { background: #3a4a60; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal { background: transparent; height: 10px; }
QScrollBar::handle:horizontal { background: #263243; border-radius: 5px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }

/* 状态栏 */
QStatusBar { background: #080b10; color: #7c8a9c; border-top: 1px solid #19212c; font-size: 12px; }
QStatusBar::item { border: none; }
"""


def _res_dir() -> str:
    """资源目录：脚本运行时为 app/resources，打包后为 _MEIPASS/resources。"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, "resources").replace("\\", "/")
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(here, "resources").replace("\\", "/")


def _build_qss() -> str:
    d = _res_dir()

    def _u(name: str) -> str:
        return d + "/" + name

    q = QSS
    q = q.replace("__CHK_OFF_HOVER__", _u("chk_off_hover.png"))
    q = q.replace("__CHK_OFF_DISABLED__", _u("chk_off_disabled.png"))
    q = q.replace("__CHK_ON_DISABLED__", _u("chk_on_disabled.png"))
    q = q.replace("__CHK_OFF__", _u("chk_off.png"))
    q = q.replace("__CHK_ON__", _u("chk_on.png"))
    return q


QSS = _build_qss()

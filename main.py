"""手机主机管家 —— 应用入口。"""
from __future__ import annotations

import os
import sys

# 确保以脚本/打包方式都能找到 app 包
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from PyQt5.QtCore import Qt  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.styles import QSS  # noqa: E402


def _suppress_error_dialogs() -> None:
    """Windows 上禁止系统为加载失败（DLL 缺失 / 入口点缺失）弹模态对话框。

    天翼云电脑等环境存在不兼容的 libcrypto.dll，随包的 ssh.exe 被同名 DLL 抢占加载时
    会弹出「无法定位程序输入点 EVP_MD_CTX_new」，把整个程序卡死。设置该错误模式后，
    加载失败只会让子进程直接返回错误码，由程序自己换方案。
    """
    if os.name != "nt":
        return
    try:
        import ctypes

        SM_CLEAN_FLAG = 0x0001 | 0x0002 | 0x8000  # SEM_FAILCRITICALERRORS|SEM_NOGPFAULTERRORBOX|SEM_NOOPENFILEERRORBOX
        ctypes.windll.kernel32.SetErrorMode(SM_CLEAN_FLAG)
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    _suppress_error_dialogs()
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    app.setApplicationName("PhoneHost")
    app.setOrganizationName("PhoneHost")
    app.setStyleSheet(QSS)

    win = MainWindow()
    win.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())

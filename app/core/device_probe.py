"""Windows 便携设备（MTP/WPD）探测：识别「已连上但未开 USB 调试」的手机。

纯 ctypes 调用 SetupAPI，不依赖 PowerShell / WMI，打包后可用。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys
from typing import List


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("ClassGuid", _GUID),
        ("DevInst", wt.DWORD),
        ("Reserved", ctypes.c_void_p),
    ]


# {EEC5AD98-8080-425F-922A-DABF3DE3F69A} —— WPD (便携设备) 类
_GUID_WPD = _GUID(0xEEC5AD98, 0x8080, 0x425F, (ctypes.c_ubyte * 8)(0x92, 0x2A, 0xDA, 0xBF, 0x3D, 0xE3, 0xF6, 0x9A))

_SPDRP_DEVICEDESC = 0x00000000
_SPDRP_FRIENDLYNAME = 0x0000000C
_DIGCF_PRESENT = 0x00000002


def list_mtp_devices() -> List[str]:
    """返回当前以 MTP/便携设备方式连接的手机名称列表（去重、去空）。"""
    if os.name != "nt":
        return []
    try:
        setupapi = ctypes.windll.setupapi
    except Exception:  # noqa: BLE001
        return []

    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(_GUID), ctypes.c_wchar_p, wt.HWND, wt.DWORD]
    setupapi.SetupDiEnumDeviceInfo.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_SP_DEVINFO_DATA)]
    setupapi.SetupDiEnumDeviceInfo.restype = wt.BOOL
    setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), wt.DWORD,
        ctypes.POINTER(wt.DWORD), ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
    ]
    setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wt.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]

    names: List[str] = []
    h = setupapi.SetupDiGetClassDevsW(ctypes.byref(_GUID_WPD), None, None, _DIGCF_PRESENT)
    if not h:
        return names
    try:
        idx = 0
        while True:
            dev = _SP_DEVINFO_DATA()
            dev.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
            if not setupapi.SetupDiEnumDeviceInfo(h, idx, ctypes.byref(dev)):
                break
            idx += 1
            name = ""
            for prop in (_SPDRP_FRIENDLYNAME, _SPDRP_DEVICEDESC):
                buf = ctypes.create_unicode_buffer(512)
                req = wt.DWORD()
                if setupapi.SetupDiGetDeviceRegistryPropertyW(
                    h, ctypes.byref(dev), prop, None, buf, ctypes.sizeof(buf), ctypes.byref(req)
                ):
                    name = buf.value.strip()
                    if name:
                        break
            if name and name not in names:
                names.append(name)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(h)
    return names


# ----------------------------------------------------------------- 厂商识别与步骤
_BRANDS = [
    ("vivo", ("vivo", "iqoo")),
    ("xiaomi", ("xiaomi", "redmi", "mi ", "poco", "小米", "红米")),
    ("huawei", ("huawei", "honor", "华为", "荣耀")),
    ("oppo", ("oppo", "oneplus", "realme", "一加", "真我")),
    ("samsung", ("samsung", "三星")),
]

# 每个品牌的开启步骤（简明版）
STEPS = {
    "vivo": [
        "打开「设置」→「系统管理」→「关于手机」",
        "连续点击「软件版本号」7 次 → 提示「已处于开发者模式」",
        "返回「设置」→「系统管理」→「开发者选项」",
        "打开「USB 调试」；有「USB 调试（安全设置）」也一并打开",
        "下拉通知栏，USB 用途改成「传输文件」或「管理文件」",
        "重新插拔数据线 → 手机弹出「允许 USB 调试吗？」→ 勾选「始终允许」→ 确定",
        "快捷键：拨号键盘输入 *#*#7777#*#* 可直接跳到开发者选项",
        "若手机连点「软件版本号」无反应：试试点「关于手机」里版本号旁边的「更多参数」，或拨号 *#*#7777#*#*",
    ],
    "xiaomi": [
        "打开「设置」→「我的设备」→「全部参数」",
        "连续点击「MIUI 版本」/「OS 版本」7 次，直到提示已处于开发者模式",
        "返回「设置」→「更多设置」→「开发者选项」",
        "打开「USB 调试」和「USB 安装」（或「USB 调试（安全设置）」）",
        "重新插拔数据线，手机弹出「允许 USB 调试吗？」→ 勾选「始终允许」→ 确定",
    ],
    "huawei": [
        "打开「设置」→「关于手机」",
        "连续点击「版本号」7 次，直到提示已处于开发者模式",
        "返回「设置」→「系统和更新」→「开发人员选项」",
        "打开「USB 调试」和「仅充电模式下允许 ADB 调试」",
        "重新插拔数据线，手机弹出「允许 USB 调试吗？」→ 勾选「始终允许」→ 确定",
    ],
    "oppo": [
        "打开「设置」→「关于本机」→「版本信息」",
        "连续点击「版本号」7 次，直到提示已处于开发者模式",
        "返回「设置」→「系统设置」/「其他设置」→「开发者选项」",
        "打开「USB 调试」；若有「USB 调试（安全设置）」也一并打开",
        "重新插拔数据线，手机弹出「允许 USB 调试吗？」→ 勾选「始终允许」→ 确定",
    ],
    "samsung": [
        "打开「设置」→「关于手机」→「软件信息」",
        "连续点击「编译编号」7 次，直到提示已处于开发者模式",
        "返回「设置」→「开发者选项」",
        "打开「USB 调试」",
        "重新插拔数据线，手机弹出「允许 USB 调试吗？」→ 勾选「始终允许」→ 确定",
    ],
    "generic": [
        "打开「设置」→「关于手机」",
        "连续点击「版本号」7 次，直到提示已处于开发者模式",
        "返回「设置」→「系统」/「更多设置」→「开发者选项」",
        "打开「USB 调试」",
        "重新插拔数据线，手机弹出「允许 USB 调试吗？」→ 勾选「始终允许」→ 确定",
    ],
}

GENERIC_COMMON = [
    "数据线必须支持数据传输（很多充电线只能充电）",
    "USB 连接模式要选「传输文件 / MTP」，不能是「仅充电」",
    "手机自带的虚拟光驱（如 F: 盘、CD 驱动器）是厂商驱动盘，与本工具无关，可以忽略",
]


def detect_brand(name: str) -> str:
    low = (name or "").lower()
    for brand, keys in _BRANDS:
        for k in keys:
            if k in low:
                return brand
    return "generic"


def steps_for(name: str) -> List[str]:
    return STEPS.get(detect_brand(name), STEPS["generic"])

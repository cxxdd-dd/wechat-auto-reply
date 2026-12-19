# -*- coding: utf-8 -*-
"""项目路径与运行时引导。

所有模块都通过本模块定位项目内文件；bootstrap() 会把 vendor/ 放到
sys.path 最前面，确保优先使用项目内 vendored 的 wechatauto 子集。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = PROJECT_ROOT / "vendor"
APP_DIR = PROJECT_ROOT / "app"
DATA_DIR = PROJECT_ROOT / "data"
LOG_DIR = DATA_DIR / "logs"
CONFIG_PATH = PROJECT_ROOT / "config.json"
STATE_PATH = DATA_DIR / "state.json"
SENT_LOG_PATH = DATA_DIR / "sent_history.json"
LOCK_PATH = DATA_DIR / "plugin.lock"
STICKER_DIR = PROJECT_ROOT / "表情包"
STICKER_META_PATH = STICKER_DIR / "表情说明.json"

_BOOTSTRAPPED = False


def bootstrap() -> None:
    """初始化运行环境（幂等）：vendor 路径、数据目录、DPI 感知。"""
    global _BOOTSTRAPPED
    if _BOOTSTRAPPED:
        return
    _BOOTSTRAPPED = True

    vendor = str(VENDOR_DIR)
    if vendor not in sys.path:
        sys.path.insert(0, vendor)

    for d in (DATA_DIR, LOG_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    # 进程 DPI 感知：必须在任何窗口坐标/截图操作之前设置
    if os.name == "nt":
        try:
            import ctypes

            try:
                ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            except Exception:
                try:
                    ctypes.windll.shcore.SetProcessDpiAwareness(2)
                except Exception:
                    ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

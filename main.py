# -*- coding: utf-8 -*-
"""微信自动回复插件 - 程序入口。

启动顺序：路径/DPI 初始化 → 日志 → 单实例检查 → 控制器后台线程 → GUI/托盘。
日常双击 `启动.bat`（pythonw，无控制台）；排查问题用 `调试启动.bat`。
"""
from __future__ import annotations

import ctypes
import logging
import sys
import time

MUTEX_NAME = "Global\\WxAutoReply_Plugin_SingleInstance"
ERROR_ALREADY_EXISTS = 183


def _single_instance_guard() -> bool:
    """防止重复启动导致同一消息被回复两次。"""
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return True
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            try:
                ctypes.windll.user32.MessageBoxW(
                    None,
                    "微信自动回复插件已经在运行中。\n请查看系统托盘图标。",
                    "微信自动回复", 0x40)
            except Exception:  # noqa: BLE001
                pass
            return False
        _single_instance_guard.handle = handle  # 保持句柄，进程退出自动释放
        return True
    except Exception:  # noqa: BLE001
        return True


def main() -> int:
    from app import paths
    paths.bootstrap()

    from app.logs import setup_logging
    setup_logging()
    log = logging.getLogger("main")

    if not _single_instance_guard():
        log.info("检测到已有实例在运行，本次启动退出")
        return 0

    log.info("=" * 60)
    log.info("微信自动回复插件启动")

    from app.config import load_config
    try:
        cfg = load_config()
    except Exception:  # noqa: BLE001
        log.exception("读取配置失败，使用默认配置")
        from app.config import DEFAULT_CONFIG
        import copy
        cfg = copy.deepcopy(DEFAULT_CONFIG)

    from app.controller import Controller
    controller = Controller(cfg)
    try:
        controller.start()
    except Exception:  # noqa: BLE001
        log.exception("控制器启动失败")
        return 1

    try:
        from app.gui import SettingsApp
    except Exception:  # noqa: BLE001
        log.exception("界面模块加载失败，进入无界面运行模式（按 Ctrl+C 退出）")
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
        finally:
            controller.shutdown()
        return 1

    try:
        app = SettingsApp(controller)
        if cfg.get("app", {}).get("start_minimized", True):
            app.start_hidden()
        else:
            app.show_window()
        app.run()
    except Exception:  # noqa: BLE001
        log.exception("界面运行异常")
        return 1
    finally:
        controller.shutdown()
    log.info("程序退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())

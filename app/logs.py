# -*- coding: utf-8 -*-
"""日志配置。

注意：vendored 的 wechatauto.logger 在被导入时会清空 root logger 的 handlers
并加一个彩色 console handler，所以必须先把它导入进来，再配置我们自己的
UTF-8 文件日志（覆盖它）。UI 日志由 Controller 自己的 handler 负责。
"""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from . import paths

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def _prepare_vendor_logger() -> None:
    """导入 vendored 包以触达其 logger 初始化，然后关掉它自带的文件日志。"""
    try:  # pragma: no cover - 依赖 vendor 包
        import wechatauto.db  # noqa: F401  触发 wxlog 初始化
        from wechatauto.param import WxParam
        try:
            WxParam.ENABLE_FILE_LOGGER = False
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001 - vendor 缺失时不影响我们的日志
        pass


def setup_logging(level: str = "INFO") -> logging.Logger:
    paths.bootstrap()
    _prepare_vendor_logger()

    root = logging.getLogger()
    for handler in list(root.handlers):
        try:
            root.removeHandler(handler)
        except Exception:  # noqa: BLE001
            pass
    root.setLevel(logging.DEBUG)

    formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)

    file_handler = RotatingFileHandler(
        str(paths.LOG_DIR / "app.log"), maxBytes=5 * 1024 * 1024,
        backupCount=5, encoding="utf-8")
    file_handler.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    # 有控制台（调试启动）时同时输出到控制台；pythonw 无窗口时跳过
    try:
        if sys.stdout is not None and sys.stdout.isatty():
            console = logging.StreamHandler(sys.stdout)
            console.setLevel(getattr(logging, str(level).upper(), logging.INFO))
            console.setFormatter(formatter)
            root.addHandler(console)
    except Exception:  # noqa: BLE001
        pass

    # 第三方库降噪
    for name in ("comtypes", "urllib3", "requests", "httpx", "httpcore",
                 "asyncio", "PIL", "openai", "wechatauto"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return logging.getLogger("app")

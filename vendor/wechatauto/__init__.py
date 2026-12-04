# -*- coding: utf-8 -*-
"""vendored subset of wechatauto-replica 1.3.0.2 (Apache-2.0).

原包 PyPI: wechatauto-replica 1.3.0.2，原模块名 wechatauto。
此处仅保留本插件用到的 6 个模块（db / uia_driver / accessibility /
rhythm / param / logger），未修改其代码；完整许可证见同目录 LICENSE。
"""

from __future__ import annotations

from .param import WxParam, WxResponse, PROJECT_NAME


def __getattr__(name):
    # 延迟导入，避免仅用 DB 功能时也加载 UIA 依赖
    if name in ("WeChatDB", "GroupMemberWatcher", "Listener",
                "auto_detect_db_dir", "list_accounts", "_find_account_dirs"):
        from . import db as _db
        return getattr(_db, name)
    if name in ("WeChatUIA",):
        from .uia_driver import WeChatUIA
        return WeChatUIA
    if name in ("wxlog",):
        from .logger import wxlog
        return wxlog
    raise AttributeError(name)


__all__ = [
    "WeChatDB", "GroupMemberWatcher", "Listener",
    "auto_detect_db_dir", "list_accounts", "WeChatUIA",
    "WxParam", "WxResponse", "PROJECT_NAME", "wxlog",
]

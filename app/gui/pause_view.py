# -*- coding: utf-8 -*-
"""账号级暂停的展示语义（设置窗口与系统托盘共用）。

背景：全局暂停（``status["paused"]``）和账号级暂停（``status["accounts"][i]["paused"]``）
是两层独立的开关。只单独暂停每个已连接账号时，全局 ``paused`` 仍是 False、后台线程
仍在运行；但此时实际上没有任何账号会回复，界面与托盘都不应再显示「运行中」。

本模块只做纯函数推导，不依赖 tkinter / pystray，便于单测。
"""
from __future__ import annotations

from typing import Any, Dict, List

PAUSE_KIND_GLOBAL = "global"
PAUSE_KIND_ALL_ACCOUNTS = "all_accounts"


def account_entries(status: Any) -> List[Dict[str, Any]]:
    """状态字典里的账号条目（过滤掉无效项）。"""
    if not isinstance(status, dict):
        return []
    raw = status.get("accounts")
    if not isinstance(raw, (list, tuple)):
        return []
    return [
        item for item in raw
        if isinstance(item, dict) and str(item.get("account") or "").strip()
    ]


def connected_accounts(status: Any) -> List[Dict[str, Any]]:
    """已连接的账号条目。

    ``connected`` 缺省时按已连接处理，兼容只构造最小状态字典的调用方。
    """
    return [item for item in account_entries(status) if bool(item.get("connected", True))]


def accounts_paused_count(status: Any) -> int:
    """已单独暂停且当前已连接的账号数（未连接账号不参与展示统计）。"""
    return sum(1 for item in connected_accounts(status) if bool(item.get("paused")))


def all_connected_accounts_paused(status: Any) -> bool:
    """所有已连接账号是否都已被单独暂停（没有已连接账号时为 False）。"""
    connected = connected_accounts(status)
    return bool(connected) and all(bool(item.get("paused")) for item in connected)


def pause_kind(status: Any) -> str:
    """返回当前实际生效的暂停类型。

    - ``"global"``：全局暂停（优先，无论启停/运行状态）；
    - ``"all_accounts"``：未全局暂停、已启用且正在运行，但所有已连接账号都被单独暂停；
    - ``""``：没有生效中的暂停（至少还有一个已连接账号在自动回复，或未启用/未运行）。
    """
    if not isinstance(status, dict):
        return ""
    if bool(status.get("paused")):
        return PAUSE_KIND_GLOBAL
    if not bool(status.get("enabled", True)):
        return ""
    if not bool(status.get("running", False)):
        return ""
    if all_connected_accounts_paused(status):
        return PAUSE_KIND_ALL_ACCOUNTS
    return ""


def is_effectively_paused(status: Any) -> bool:
    """界面语义上是否处于「已暂停」态（全局暂停或全部账号单独暂停）。"""
    return bool(pause_kind(status))


def pause_button_text(status: Any) -> str:
    """主暂停按钮文字：有效暂停时是「恢复自动回复」，否则是「暂停自动回复」。"""
    return "恢复自动回复" if is_effectively_paused(status) else "暂停自动回复"

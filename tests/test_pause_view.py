# -*- coding: utf-8 -*-
"""账号级暂停的展示语义（纯函数 + 托盘，不启动 Tk）。

运行方式（项目根目录）::

    python tests/test_pause_view.py
"""
from __future__ import annotations

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from app.gui.pause_view import (  # noqa: E402
    PAUSE_KIND_ALL_ACCOUNTS,
    PAUSE_KIND_GLOBAL,
    accounts_paused_count,
    all_connected_accounts_paused,
    connected_accounts,
    is_effectively_paused,
    pause_button_text,
    pause_kind,
)
from app.gui.tray import TrayHandle, _status_state, _tooltip_for  # noqa: E402


def _acc(account: str, nickname: str, *, connected: bool = True, paused: bool = False) -> dict:
    return {"account": account, "nickname": nickname, "label": nickname,
            "connected": connected, "paused": paused}


def _status(**overrides):
    st = {
        "running": True,
        "enabled": True,
        "paused": False,
        "wechat_ok": True,
        "accounts": [_acc("a", "账号一"), _acc("b", "账号二")],
        "whitelist_count": 3,
        "pending_count": 1,
    }
    st.update(overrides)
    return st


def main() -> int:
    # 1) 正常运行
    st = _status()
    assert pause_kind(st) == ""
    assert is_effectively_paused(st) is False
    assert pause_button_text(st) == "暂停自动回复"
    assert accounts_paused_count(st) == 0
    assert all_connected_accounts_paused(st) is False
    assert _status_state(st) == "running"
    assert TrayHandle(lambda: st, lambda a: None)._toggle_text() == "暂停自动回复"

    # 2) 全局暂停（最高优先级，即使 enabled=False）
    st = _status(paused=True, pause_reason="manual", enabled=False)
    assert pause_kind(st) == PAUSE_KIND_GLOBAL
    assert is_effectively_paused(st) is True
    assert pause_button_text(st) == "恢复自动回复"
    assert _status_state(st) == "paused"

    # 3) 没有全局暂停，但所有已连接账号都被单独暂停：后台 running 也算有效暂停
    st = _status(accounts=[_acc("a", "账号一", paused=True), _acc("b", "账号二", paused=True)])
    assert pause_kind(st) == PAUSE_KIND_ALL_ACCOUNTS
    assert is_effectively_paused(st) is True
    assert pause_button_text(st) == "恢复自动回复"
    assert accounts_paused_count(st) == 2
    assert all_connected_accounts_paused(st) is True
    assert _status_state(st) == "paused"
    assert TrayHandle(lambda: st, lambda a: None)._toggle_text() == "恢复自动回复"
    tip = _tooltip_for(st)
    assert "已暂停（全部账号单独暂停）" in tip, tip
    assert "账号一已暂停" in tip and "账号二已暂停" in tip, tip

    # 4) 只暂停部分账号：整体仍算运行中，但提示列出各账号状态
    st = _status(accounts=[_acc("a", "账号一"), _acc("b", "账号二", paused=True)])
    assert pause_kind(st) == ""
    assert is_effectively_paused(st) is False
    assert pause_button_text(st) == "暂停自动回复"
    assert accounts_paused_count(st) == 1
    assert all_connected_accounts_paused(st) is False
    assert _status_state(st) == "running"
    tip = _tooltip_for(st)
    assert "运行中" in tip and "账号一运行中" in tip and "账号二已暂停" in tip, tip

    # 5) 未连接的暂停账号不参与「全部暂停」与统计
    st = _status(accounts=[_acc("a", "账号一"),
                           _acc("b", "账号二", connected=False, paused=True)])
    assert pause_kind(st) == ""
    assert is_effectively_paused(st) is False
    assert accounts_paused_count(st) == 0
    assert all_connected_accounts_paused(st) is False
    assert _status_state(st) == "running"
    assert len(connected_accounts(st)) == 1
    # 已连接的都暂停、另有未连接账号也暂停：仍算「全部（已连接）账号暂停」
    st = _status(accounts=[_acc("a", "账号一", paused=True),
                           _acc("b", "账号二", connected=False, paused=True)])
    assert pause_kind(st) == PAUSE_KIND_ALL_ACCOUNTS
    assert accounts_paused_count(st) == 1
    assert _status_state(st) == "paused"

    # 6) 没有已连接账号时不能判定为「全部账号单独暂停」
    st = _status(accounts=[_acc("a", "账号一", connected=False, paused=True)])
    assert pause_kind(st) == ""
    assert accounts_paused_count(st) == 0
    assert all_connected_accounts_paused(st) is False
    assert _status_state(st) == "running"

    # 7) 未启用 / 未运行：不显示账号级暂停态（由「未启用 / 未运行」接管）
    all_paused = [_acc("a", "账号一", paused=True), _acc("b", "账号二", paused=True)]
    assert pause_kind(_status(accounts=all_paused, enabled=False)) == ""
    assert pause_kind(_status(accounts=all_paused, running=False)) == ""
    assert _status_state(_status(accounts=all_paused, enabled=False)) == "disabled"
    assert _status_state(_status(accounts=all_paused, running=False)) == "disabled"
    # 全局暂停仍优先于停用（旧行为）
    assert pause_kind(_status(paused=True, accounts=all_paused, enabled=False)) == PAUSE_KIND_GLOBAL
    assert _status_state(_status(paused=True, accounts=all_paused, enabled=False)) == "paused"
    # 微信断开：运行中无暂停时 disabled；全部账号暂停仍显示 paused（页面仍提示已暂停）
    assert _status_state(_status(wechat_ok=False)) == "disabled"
    assert _status_state(_status(wechat_ok=False, accounts=all_paused)) == "paused"

    # 8) 异常/缺失输入不崩溃
    for bad in (None, {}, {"accounts": None}, {"accounts": "oops"}, {"accounts": [None, 1, "x"]}):
        assert pause_kind(bad) == ""
        assert accounts_paused_count(bad) == 0
        assert all_connected_accounts_paused(bad) is False
        assert is_effectively_paused(bad) is False
    assert pause_button_text(None) == "暂停自动回复"
    assert _tooltip_for(None)
    # 账号缺省 connected=True（兼容最小状态字典）
    st = {"running": True, "enabled": True, "accounts": [{"account": "a", "nickname": "甲", "paused": True}]}
    assert pause_kind(st) == PAUSE_KIND_ALL_ACCOUNTS
    assert all_connected_accounts_paused(st) is True

    print("pause_view + tray 单元测试通过（8 组）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

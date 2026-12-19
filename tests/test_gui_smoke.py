# -*- coding: utf-8 -*-
"""界面冒烟测试（全自动、无人工操作、不用真实微信）。

运行方式（在项目根目录）::

    set PYTHONIOENCODING=utf-8
    python tests/test_gui_smoke.py

测试内容：
    1. 用 FakeController（实现 docs/GUI_SPEC.md 里的全部接口）创建真实的 tkinter 窗口；
    2. 刷新一次状态与日志，检查中文状态文案、日志增量拉取；
    3. 白名单页后台拉取好友、添加好友到白名单；
    4. 暂停/恢复、启用/停用、立即检查等按钮；
    5. 大模型页后台“测试连接”，保存配置（apply_config 收到完整 config dict）；
    6. 待办页：后台读取待办清单/群列表、标记完成、添加群到待办白名单、保存写回；
    7. 用 PIL 截一张窗口图保存到 tests/gui_smoke.png；
    8. 1.5 秒后自动销毁窗口、退出码 0。
"""
from __future__ import annotations

import copy
import os
import sys
import time
import traceback
from typing import Any, Dict, List, Optional

# ---- 让脚本可以从项目根目录或任意目录运行 ----
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

try:  # 避免 Windows 控制台中文乱码
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover - 老版本 Python
    pass

SCREENSHOT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gui_smoke.png")
TODO_SCREENSHOT_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "gui_smoke_todo.png"
)
PAUSED_SCREENSHOT_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "gui_smoke_all_paused.png"
)
STICKER_SCREENSHOT_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "gui_smoke_stickers.png"
)

FRIENDS: List[Dict[str, Any]] = [
    {
        "username": "wxid_zhangsan",
        "display_name": "张三",
        "remark": "同事",
        "nick_name": "张三",
        "alias": "zhangsan_88",
        "pinyin": "zhangsan",
    },
    {
        "username": "wxid_lisi",
        "display_name": "李四",
        "remark": "大学同学",
        "nick_name": "李四",
        "alias": "lisi_666",
        "pinyin": "lisi",
    },
    {
        "username": "wxid_wangwu",
        "display_name": "王五",
        "remark": "",
        "nick_name": "小五",
        "alias": "wangwu_01",
        "pinyin": "wangwu",
    },
]

# 待办页假数据：两条待办（total/pending 由 FakeController.list_todos 返回）
TODO_ITEMS: List[Dict[str, Any]] = [
    {
        "id": "todo001",
        "title": "周五下午3点开班会，地点：教学楼A301",
        "time_text": "周五 15:00",
        "place": "教学楼A301",
        "chatroom": "123@chatroom",
        "chat_name": "测试群一",
        "sender": "张三",
        "msg_time": time.time() - 3600,
        "created_at": time.time() - 3600,
        "status": "pending",
        "source": "auto",
        "raw_text": "周五下午3点开班会，地点：教学楼A301",
    },
    {
        "id": "todo002",
        "title": "明天上午10点去取快递",
        "time_text": "明天 10:00",
        "place": "菜鸟驿站",
        "chatroom": "456@chatroom",
        "chat_name": "测试群二",
        "sender": "李四",
        "msg_time": time.time() - 1800,
        "created_at": time.time() - 1800,
        "status": "pending",
        "source": "manual",
        "raw_text": "明天上午10点去取快递",
    },
]

TODO_GROUPS: List[Dict[str, Any]] = [
    {
        "username": "123@chatroom",
        "display_name": "测试群一",
        "remark": "",
        "nick_name": "测试群一",
        "accounts": ["账号A"],
    },
    {
        "username": "456@chatroom",
        "display_name": "测试群二",
        "remark": "",
        "nick_name": "测试群二",
        "accounts": ["账号A"],
    },
]


class FakeController:
    """按 GUI_SPEC 实现的假 Controller：只记录调用，不做任何真实操作。"""

    def __init__(self) -> None:
        from app.config import DEFAULT_CONFIG

        self.config: Dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self.paused = False
        self.pause_reason = ""
        self.enabled = True
        self.last_reply_time = time.time() - 120

        self.logs: List[tuple] = [
            (1, "2026-11-26 22:00:00 [INFO] 测试日志：程序启动"),
            (2, "2026-11-26 22:00:01 [INFO] 测试日志：微信已连接（测试昵称）"),
            (3, "2026-11-26 22:00:02 [WARNING] 测试日志：尚未配置 API Key"),
        ]
        self._next_seq = 4

        # 调用记录，供断言
        self.apply_calls = 0
        self.applied: Optional[Dict[str, Any]] = None
        self.reload_calls = 0
        self.shutdown_calls = 0
        self.list_friends_calls: List[bool] = []
        self.search_calls: List[str] = []
        self.test_llm_calls: List[Optional[Dict[str, Any]]] = []
        self.force_check_calls = 0
        self.pause_calls = 0
        self.resume_calls = 0
        self.set_enabled_calls: List[bool] = []
        self.opened_folders: List[str] = []
        self.get_status_calls = 0

        # 多账号：两个假账号 + 单独暂停状态
        self.accounts: List[Dict[str, Any]] = [
            {"account": "wxid_test1_aaaa", "wxid": "wxid_test1",
             "nickname": "测试号一", "label": "测试号一", "connected": True,
             "error": "", "paused": False, "pending": 1},
            {"account": "wxid_test2_bbbb", "wxid": "wxid_test2",
             "nickname": "测试号二", "label": "测试号二", "connected": True,
             "error": "", "paused": False, "pending": 0},
        ]
        self.account_paused: Dict[str, bool] = {a["account"]: False for a in self.accounts}
        self.toggle_account_calls: List[str] = []

        # 待办页假数据 + 调用记录
        self.todo_items: List[Dict[str, Any]] = copy.deepcopy(TODO_ITEMS)
        self.list_todos_calls: List[bool] = []
        self.list_groups_calls: List[bool] = []
        self.set_todo_done_calls: List[tuple] = []
        self.delete_todo_calls: List[str] = []
        self.clear_done_todos_calls = 0
        self.add_todo_manual_calls: List[str] = []

    # ---- 配置 ----
    def get_config(self) -> Dict[str, Any]:
        return copy.deepcopy(self.config)

    def apply_config(self, cfg: Dict[str, Any]) -> tuple:
        if not isinstance(cfg, dict):
            return False, "配置不是字典"
        self.apply_calls += 1
        self.config = copy.deepcopy(cfg)
        self.applied = copy.deepcopy(cfg)
        self._append_log("[INFO] 配置已保存（测试）")
        return True, ""

    def reload_config(self) -> Dict[str, Any]:
        self.reload_calls += 1
        return copy.deepcopy(self.config)

    def get_config_path(self) -> str:
        return os.path.join(PROJECT_ROOT, "config.json")

    # ---- 状态 ----
    def get_status(self) -> Dict[str, Any]:
        self.get_status_calls += 1
        friends = (self.config.get("whitelist") or {}).get("friends") or {}
        return {
            "running": True,
            "enabled": self.enabled,
            "paused": self.paused,
            "pause_reason": self.pause_reason if self.paused else "",
            "wechat_ok": True,
            "wechat_error": "",
            "self_nickname": "测试昵称",
            "whitelist_count": len(friends),
            "pending_count": 2,
            "last_reply_time": self.last_reply_time,
            "last_reply_target": "张三",
            "last_reply_text": "在的，马上看。",
            "last_error": "",
            "resume_in_seconds": 0,
            "log_seq": self.logs[-1][0] if self.logs else 0,
            "accounts": copy.deepcopy(self.accounts),
            "account_count": len(self.accounts),
            "account_ready_count": sum(1 for a in self.accounts if a.get("connected")),
            "accounts_paused_count": sum(
                1 for a in self.accounts if a.get("connected") and a.get("paused")),
            "accounts_all_paused": bool(self.accounts) and all(
                a.get("paused") for a in self.accounts if a.get("connected")),
            # 待办摘要（docs/TODO_FEATURE_SPEC.md §2.4）
            "todo_enabled": bool((self.config.get("todo") or {}).get("enabled", True)),
            "todo_groups": len(((self.config.get("todo") or {}).get("groups")) or {}),
            "todo_pending": self._pending_todo_count(),
            "todo_total": 3,
        }

    def get_logs(self, after_seq: int = 0) -> tuple:
        try:
            after = int(after_seq)
        except (TypeError, ValueError):
            after = 0
        entries = [(seq, text) for seq, text in self.logs if seq > after]
        latest = self.logs[-1][0] if self.logs else after
        return entries, latest

    # ---- 控制 ----
    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self.set_enabled_calls.append(self.enabled)
        self._append_log("[INFO] 自动回复已{}（测试）".format("启用" if self.enabled else "停用"))

    def pause(self, reason: str = "手动暂停") -> None:
        self.paused = True
        self.pause_reason = reason
        self.pause_calls += 1
        self._append_log("[INFO] 已暂停：{}（测试）".format(reason))

    def resume(self) -> None:
        self.paused = False
        self.pause_reason = ""
        self.resume_calls += 1
        self._append_log("[INFO] 已恢复自动回复（测试）")

    def toggle_pause(self) -> bool:
        if self.paused:
            self.resume()
        else:
            self.pause("手动暂停")
        return self.paused

    def force_check(self) -> None:
        self.force_check_calls += 1
        self._append_log("[INFO] 已请求立即检查（测试）")

    # ---- 多账号单独开关 ----
    def account_paused(self, account: str) -> bool:
        return bool(self.account_paused.get(str(account), False))

    def pause_account(self, account: str) -> None:
        self.account_paused[str(account)] = True

    def resume_account(self, account: str) -> None:
        account = str(account)
        self.account_paused[account] = False
        for acc in self.accounts:
            if acc.get("account") == account:
                acc["paused"] = False
        self._append_log("[INFO] 账号已恢复自动回复（测试）")

    def toggle_account_pause(self, account: str) -> bool:
        account = str(account)
        self.toggle_account_calls.append(account)
        paused = not bool(self.account_paused.get(account, False))
        self.account_paused[account] = paused
        for acc in self.accounts:
            if acc.get("account") == account:
                acc["paused"] = paused
        return paused

    # ---- 好友 ----
    def list_friends(self, refresh: bool = False) -> List[Dict[str, Any]]:
        self.list_friends_calls.append(bool(refresh))
        return copy.deepcopy(FRIENDS)

    def search_friends(self, keyword: str) -> List[Dict[str, Any]]:
        self.search_calls.append(str(keyword))
        keyword = str(keyword or "").strip().casefold()
        if not keyword:
            return copy.deepcopy(FRIENDS)
        result = []
        for friend in FRIENDS:
            haystack = " ".join(
                str(friend.get(key) or "")
                for key in ("display_name", "remark", "nick_name", "alias", "pinyin", "username")
            ).casefold()
            if keyword in haystack:
                result.append(copy.deepcopy(friend))
        return result

    # ---- 待办（docs/TODO_FEATURE_SPEC.md §2） ----
    def _pending_todo_count(self) -> int:
        return sum(1 for item in self.todo_items if str(item.get("status")) != "done")

    def list_groups(self, refresh: bool = False) -> List[Dict[str, Any]]:
        self.list_groups_calls.append(bool(refresh))
        return copy.deepcopy(TODO_GROUPS)

    def list_todos(self, include_done: bool = True) -> Dict[str, Any]:
        self.list_todos_calls.append(bool(include_done))
        items = [
            copy.deepcopy(item)
            for item in self.todo_items
            if include_done or str(item.get("status")) != "done"
        ]
        return {"items": items, "total": 3, "pending": self._pending_todo_count()}

    def add_todo_manual(self, text: str) -> Optional[Dict[str, Any]]:
        self.add_todo_manual_calls.append(str(text))
        now = time.time()
        item = {
            "id": "todo_new",
            "title": str(text),
            "time_text": "",
            "place": "",
            "chatroom": "",
            "chat_name": "",
            "sender": "我",
            "msg_time": now,
            "created_at": now,
            "status": "pending",
            "source": "manual",
            "raw_text": str(text),
        }
        self.todo_items.insert(0, item)
        return copy.deepcopy(item)

    def set_todo_done(self, todo_id: str, done: bool = True) -> bool:
        self.set_todo_done_calls.append((str(todo_id), bool(done)))
        for item in self.todo_items:
            if str(item.get("id")) == str(todo_id):
                item["status"] = "done" if done else "pending"
                return True
        return False

    def delete_todo(self, todo_id: str) -> bool:
        self.delete_todo_calls.append(str(todo_id))
        before = len(self.todo_items)
        self.todo_items = [i for i in self.todo_items if str(i.get("id")) != str(todo_id)]
        return len(self.todo_items) != before

    def clear_done_todos(self) -> int:
        self.clear_done_todos_calls += 1
        done_items = [i for i in self.todo_items if str(i.get("status")) == "done"]
        self.todo_items = [i for i in self.todo_items if str(i.get("status")) != "done"]
        return len(done_items)

    # ---- 大模型 ----
    def test_llm(self, cfg: Optional[Dict[str, Any]] = None) -> tuple:
        self.test_llm_calls.append(copy.deepcopy(cfg))
        return True, "连接成功（测试）"

    # ---- 其它 ----
    def open_config_folder(self) -> None:
        self.opened_folders.append("config")

    def open_log_folder(self) -> None:
        self.opened_folders.append("log")

    def shutdown(self) -> None:
        self.shutdown_calls += 1

    # ---- 内部 ----
    def _append_log(self, text: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        self.logs.append((self._next_seq, "{} {}".format(stamp, text)))
        self._next_seq += 1


def pump(root: Any, seconds: float = 0.05) -> None:
    """短暂处理 tkinter 事件（不进入 mainloop）。"""
    end = time.time() + max(0.0, seconds)
    while time.time() < end:
        try:
            root.update()
        except Exception:
            return
        time.sleep(0.005)


def wait_for(root: Any, predicate: Any, timeout: float, description: str) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            root.update()
        except Exception:
            return False
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(0.01)
    print("等待超时：{}".format(description))
    return False


def capture_window(app: Any, path: str) -> Any:
    """用 PIL 截取整个窗口（截图前临时置顶，避免被其它窗口挡住）。"""
    from PIL import ImageGrab

    root = app.root
    root.attributes("-topmost", True)
    try:
        root.deiconify()
        root.lift()
        root.update_idletasks()
        root.update()
        time.sleep(0.2)
        x = root.winfo_rootx()
        y = root.winfo_rooty()
        width = root.winfo_width()
        height = root.winfo_height()
        image = ImageGrab.grab(bbox=(x, y, x + width, y + height))
        image.save(path)
        return image
    finally:
        try:
            root.attributes("-topmost", False)
        except Exception:
            pass


def run() -> int:
    print("=" * 60)
    print("界面冒烟测试开始（FakeController，无真实微信操作）")
    print("=" * 60)

    from app.config import DEFAULT_CONFIG, PERSONALITY_PRESETS

    fake = FakeController()
    assert set(PERSONALITY_PRESETS.keys()) == {
        "温柔体贴",
        "高冷寡言",
        "幽默风趣",
        "成熟稳重",
        "元气活泼",
        "自定义",
    }, "PERSONALITY_PRESETS 内容与预期不符"

    # 托盘辅助函数（不真正启动托盘，只检查图标/状态判断）
    from app.gui.tray import TrayHandle, icon_image, start_tray, _status_state

    assert callable(start_tray) and isinstance(TrayHandle, type)
    assert _status_state({"running": True, "enabled": True, "wechat_ok": True}) == "running"
    assert _status_state({"running": True, "enabled": True, "paused": True, "wechat_ok": True}) == "paused"
    assert _status_state({"running": True, "enabled": False, "wechat_ok": True}) == "disabled"
    assert icon_image("running").size == (64, 64)
    print("[1/10] 托盘模块接口检查通过")

    # ---- 创建窗口 ----
    from app.gui import SettingsApp

    app = SettingsApp(fake, enable_tray=False)
    assert app.root is not None
    app.show_window()
    pump(app.root, 0.25)
    assert app.root.state() not in ("withdrawn", "iconic"), "窗口应该已经显示"
    print("[2/10] 窗口创建并显示，标题：{}".format(app.root.title()))

    # ---- 状态条与日志 ----
    assert wait_for(
        app.root,
        lambda: "运行中" in str(app.status_big_label.cget("text")),
        2.0,
        "状态条显示运行中",
    ), "状态条没有显示运行中：{}".format(app.status_big_label.cget("text"))
    status_text = str(app.status_info_label.cget("text"))
    assert "微信：" in status_text, "状态信息缺少微信连接状态：{}".format(status_text)
    assert "已接入 2 个账号" in status_text, "多账号状态信息不对：{}".format(status_text)
    assert "白名单" in status_text and "待回复" in status_text, "状态信息缺少白名单/待回复：{}".format(status_text)
    assert "张三" in status_text, "状态信息缺少最近自动回复对象：{}".format(status_text)

    assert wait_for(
        app.root,
        lambda: "测试日志：程序启动" in app.log_text.get("1.0", "end-1c"),
        2.0,
        "日志区出现中文日志",
    ), "日志区没有显示中文日志"
    log_content = app.log_text.get("1.0", "end-1c")
    assert "测试日志：微信已连接" in log_content
    assert "[WARNING]" in log_content
    assert log_content.count("测试日志：程序启动") == 1, "日志重复追加了"
    assert len(log_content.splitlines()) <= 400
    print("[3/10] 状态条与日志刷新正常（中文无乱码）")

    # ---- 白名单页：后台拉取好友 + 添加 ----
    app.notebook.select(1)
    assert wait_for(app.root, lambda: len(app.tv_all.get_children()) == 3, 3.0, "好友列表加载"), (
        "好友列表没有加载：{}".format(app.tv_all.get_children())
    )
    assert fake.list_friends_calls == [True], "应以后台 list_friends(True) 拉取好友：{}".format(fake.list_friends_calls)
    app.tv_all.selection_set("wxid_zhangsan")
    app.btn_add_friend.invoke()
    root_children = app.tv_white.get_children()
    assert list(root_children) == ["wxid_zhangsan"], "白名单树没有添加好友：{}".format(root_children)
    assert "wxid_zhangsan" in app._white
    assert "*" in app.root.title(), "修改后标题应带未保存标记：{}".format(app.root.title())
    # 搜索过滤
    app.var_search.set("李四")
    pump(app.root, 0.1)
    assert list(app.tv_all.get_children()) == ["wxid_lisi"], "搜索过滤结果不对：{}".format(app.tv_all.get_children())
    app.var_search.set("")
    pump(app.root, 0.1)
    assert len(app.tv_all.get_children()) == 3
    print("[4/10] 白名单页：后台拉取好友、添加、搜索过滤正常")

    # ---- 暂停 / 恢复 / 启用 / 停用 / 立即检查 ----
    app.btn_toggle_pause.invoke()
    assert wait_for(
        app.root,
        lambda: "已暂停" in str(app.status_big_label.cget("text")),
        2.0,
        "状态条显示已暂停",
    ), "暂停后状态条未更新：{}".format(app.status_big_label.cget("text"))
    assert fake.pause_calls == 1 and fake.paused is True
    assert "手动暂停" in str(app.status_big_label.cget("text")), "暂停原因未显示"
    assert str(app.btn_toggle_pause.cget("text")) == "恢复自动回复", "暂停后按钮文字应变为恢复"

    app.btn_toggle_pause.invoke()
    assert wait_for(
        app.root,
        lambda: "运行中" in str(app.status_big_label.cget("text")),
        2.0,
        "状态条恢复运行中",
    ), "恢复后状态条未更新：{}".format(app.status_big_label.cget("text"))
    assert fake.resume_calls == 1 and fake.paused is False

    app.btn_toggle_enabled.invoke()
    assert wait_for(
        app.root,
        lambda: "未启用" in str(app.status_big_label.cget("text")),
        2.0,
        "状态条显示未启用",
    ), "停用后状态条未更新：{}".format(app.status_big_label.cget("text"))
    assert fake.set_enabled_calls == [False]
    app.ov_btn_enabled.invoke()
    assert wait_for(
        app.root,
        lambda: "运行中" in str(app.status_big_label.cget("text")),
        2.0,
        "状态条恢复运行中",
    ), "启用后状态条未更新：{}".format(app.status_big_label.cget("text"))
    assert fake.set_enabled_calls == [False, True]

    app.btn_force_check.invoke()
    assert fake.force_check_calls == 1, "立即检查按钮没有调用 force_check"
    print("[5/10] 暂停/恢复、启用/停用、立即检查按钮正常")

    # ---- 各账号单独暂停 / 恢复 ----
    assert wait_for(
        app.root,
        lambda: len(getattr(app, "_account_rows", {}) or {}) == 2,
        2.0,
        "概览页生成两个账号开关",
    ), "账号开关行没有生成：{}".format(getattr(app, "_account_rows", None))
    row = app._account_rows.get("wxid_test1_aaaa")
    assert row is not None, "缺少第一个账号的开关行"
    assert "测试号一" in str(row["label"].cget("text")), "账号行没有显示昵称：{}".format(
        row["label"].cget("text"))
    row["button"].invoke()
    assert fake.toggle_account_calls == ["wxid_test1_aaaa"], "没有调用 toggle_account_pause"
    assert wait_for(
        app.root,
        lambda: "已单独暂停" in str(
            app._account_rows["wxid_test1_aaaa"]["label"].cget("text")),
        2.0,
        "账号行显示已单独暂停",
    ), "单独暂停后账号行未更新"
    assert fake.account_paused["wxid_test1_aaaa"] is True
    app._account_rows["wxid_test1_aaaa"]["button"].invoke()
    assert fake.account_paused["wxid_test1_aaaa"] is False
    assert len(fake.toggle_account_calls) == 2
    print("[5b/10] 各账号单独暂停/恢复正常")

    # ---- 全部账号单独暂停：界面/托盘应显示「已暂停」，并可一键恢复全部 ----
    from app.gui.tray import _status_state as _tray_status_state, _tooltip_for as _tray_tooltip

    # 账号开关区应排在统计卡与操作按钮之前，首屏可见。
    assert app.ov_accounts_frame.winfo_rooty() < app.ov_white_label.winfo_rooty(), \
        "账号开关区应位于统计卡上方"
    assert fake.toggle_account_pause("wxid_test1_aaaa") is True
    assert fake.toggle_account_pause("wxid_test2_bbbb") is True
    assert wait_for(
        app.root,
        lambda: "已暂停（全部账号单独暂停）" in str(app.status_big_label.cget("text"))
        and "已暂停（全部账号单独暂停）" in str(app.ov_big_label.cget("text")),
        3.0,
        "全部账号单独暂停后状态条应显示已暂停",
    ), "全部账号单独暂停仍显示：{}".format(app.status_big_label.cget("text"))
    assert fake.paused is False, "账号级全部暂停不应篡改全局 paused"
    assert str(app.btn_toggle_pause.cget("text")) == "恢复自动回复", "有效暂停时顶部按钮应为恢复"
    assert str(app.ov_btn_pause.cget("text")) == "恢复自动回复", "有效暂停时概览按钮应为恢复"
    assert "全部被单独暂停" in str(app.ov_accounts_notice.cget("text")), "应显示全部暂停提示条"
    assert bool(app.ov_accounts_notice.winfo_ismapped()), "全部暂停提示条应可见"
    assert str(app.btn_toggle_log.cget("text")) == "展开日志", "日志默认收起"
    assert not bool(app.log_body.winfo_ismapped()), "默认收起时日志正文应隐藏"
    _st = fake.get_status()
    assert _tray_status_state(_st) == "paused", "全部账号单独暂停时托盘应为暂停态"
    _tip = _tray_tooltip(_st)
    assert "全部账号单独暂停" in _tip, "托盘提示应说明全部账号单独暂停：{}".format(_tip)
    assert "测试号一已暂停" in _tip and "测试号二已暂停" in _tip, "托盘提示应列出账号：{}".format(_tip)
    app.notebook.select(0)
    pump(app.root, 0.1)
    capture_window(app, PAUSED_SCREENSHOT_PATH)
    app.ov_btn_pause.invoke()
    assert wait_for(
        app.root,
        lambda: "运行中" in str(app.status_big_label.cget("text"))
        and not any(fake.account_paused.values()),
        3.0,
        "一键恢复全部账号",
    ), "一键恢复后状态：{} / {}".format(app.status_big_label.cget("text"), fake.account_paused)
    assert "已恢复全部账号" in str(app.footer_label.cget("text")), "底部应提示已恢复全部账号"
    assert not bool(app.ov_accounts_notice.winfo_ismapped()), "恢复后提示条应隐藏"
    assert _tray_status_state(fake.get_status()) == "running"

    # ---- 只暂停部分账号：整体仍运行中，但顶部信息行/账号行应有明确提示 ----
    fake.toggle_account_pause("wxid_test2_bbbb")
    assert wait_for(
        app.root,
        lambda: "运行中" in str(app.status_big_label.cget("text"))
        and "已暂停 1 个账号" in str(app.status_info_label.cget("text"))
        and "已单独暂停" in str(app._account_rows["wxid_test2_bbbb"]["label"].cget("text")),
        3.0,
        "部分账号暂停提示",
    ), "部分暂停后：{} / {}".format(app.status_info_label.cget("text"),
                                      app._account_rows["wxid_test2_bbbb"]["label"].cget("text"))
    assert str(app.btn_toggle_pause.cget("text")) == "暂停自动回复", "部分暂停仍可暂停全局"
    assert not bool(app.ov_accounts_notice.winfo_ismapped()), "部分暂停不显示全部暂停提示条"
    _st = fake.get_status()
    assert _tray_status_state(_st) == "running"
    assert "测试号一运行中" in _tray_tooltip(_st) and "测试号二已暂停" in _tray_tooltip(_st), \
        "部分暂停时托盘提示应分别列出各账号状态：{}".format(_tray_tooltip(_st))
    fake.toggle_account_pause("wxid_test2_bbbb")
    assert wait_for(
        app.root,
        lambda: "已暂停 1 个账号" not in str(app.status_info_label.cget("text")),
        3.0,
        "恢复部分暂停后顶部提示消失",
    ), "恢复后顶部信息：{}".format(app.status_info_label.cget("text"))
    print("[5c/10] 全部/部分账号单独暂停：状态、提示、托盘与一键恢复正常")

    # ---- 性格与格式页 ----
    app.notebook.select(2)
    pump(app.root, 0.1)
    app.var_preset.set("幽默风趣")
    app._on_preset_changed()
    app.txt_custom.delete("1.0", "end")
    app.txt_custom.insert("1.0", "测试性格补充：说话简短一点。")
    app.var_max_chars.set("150")
    app.var_style_hint.set("测试风格补充")
    pump(app.root, 0.05)

    # ---- 大模型页：显示/隐藏 Key + 后台测试连接 ----
    app.notebook.select(4)
    pump(app.root, 0.1)
    app.var_api_key.set("sk-test-123456")
    app.chk_show_key.invoke()
    assert str(app.entry_api_key.cget("show")) == "", "勾选显示后 API Key 应明文显示"
    app.chk_show_key.invoke()
    assert str(app.entry_api_key.cget("show")) == "*", "取消勾选后 API Key 应隐藏"
    app.var_base_url.set("https://api.test.example/v1")
    app.btn_test_llm.invoke()
    assert wait_for(
        app.root,
        lambda: "成功" in str(app.lbl_llm_result.cget("text")),
        3.0,
        "大模型测试连接显示成功",
    ), "大模型测试结果未更新：{}".format(app.lbl_llm_result.cget("text"))
    assert len(fake.test_llm_calls) == 1, "test_llm 没有被调用"
    tested_cfg = fake.test_llm_calls[0]
    assert isinstance(tested_cfg, dict), "test_llm 应收到完整 config dict"
    assert tested_cfg["llm"]["base_url"] == "https://api.test.example/v1"
    assert tested_cfg["llm"]["api_key"] == "sk-test-123456"
    print("[6/10] 性格/格式页编辑、大模型测试连接正常")

    # ---- 回复行为页：测试模式勾选（解除防互刷）+ 警告提示 ----
    app.notebook.select(5)
    pump(app.root, 0.1)
    assert hasattr(app, "chk_test_mode"), "回复行为页缺少「测试模式」勾选框"
    assert bool(app.var_test_mode.get()) is False, "测试模式默认应为关闭"
    app.chk_test_mode.invoke()
    pump(app.root, 0.05)
    assert bool(app.var_test_mode.get()) is True, "测试模式勾选后变量应为 True"
    assert bool(app.lbl_test_mode_hint.winfo_ismapped()), "勾选测试模式后应显示警告提示"
    assert "*" in app.root.title(), "勾选测试模式后标题应带未保存标记"
    print("[6b/10] 回复行为页：测试模式勾选与警告提示正常")

    # ---- 回复行为页：本地表情包开关与触发概率 ----
    assert hasattr(app, "chk_stickers"), "回复行为页缺少「本地表情包」开关"
    assert hasattr(app, "spin_sticker_chance"), "回复行为页缺少表情包触发概率输入框"
    assert hasattr(app, "_open_sticker_folder"), "回复行为页缺少「打开表情包文件夹」按钮回调"
    assert bool(app.var_stickers_enabled.get()) is True, "本地表情包默认应启用"
    assert str(app.var_sticker_chance.get()) == "70", "表情包默认触发概率应为 70%：{}".format(
        app.var_sticker_chance.get())
    app.chk_stickers.invoke()
    pump(app.root, 0.05)
    assert bool(app.var_stickers_enabled.get()) is False, "关闭本地表情包后变量应为 False"
    app.chk_stickers.invoke()
    pump(app.root, 0.05)
    assert bool(app.var_stickers_enabled.get()) is True, "重新开启本地表情包后变量应为 True"
    app.var_sticker_chance.set("50")
    app._mark_dirty()
    pump(app.root, 0.05)
    assert "*" in app.root.title(), "修改表情包触发概率后标题应带未保存标记"
    capture_window(app, STICKER_SCREENSHOT_PATH)
    print("[6c/10] 回复行为页：本地表情包开关与触发概率正常（截图 {}）".format(
        STICKER_SCREENSHOT_PATH))

    # ---- 待办页：待办清单 / 群聊白名单 ----
    assert app.notebook.index("end") == 7, "Notebook 应有 7 页：{}".format(app.notebook.index("end"))
    assert str(app.notebook.tab(6, "text")) == "待办", "最后一页应是「待办」：{}".format(
        app.notebook.tab(6, "text"))
    app.notebook.select(6)
    assert wait_for(
        app.root,
        lambda: len(app.tv_todos.get_children()) == 2,
        3.0,
        "待办清单加载",
    ), "待办清单没有加载：{}".format(app.tv_todos.get_children())
    assert wait_for(
        app.root,
        lambda: len(app.tv_groups_all.get_children()) == 2,
        3.0,
        "群列表加载",
    ), "群列表没有加载：{}".format(app.tv_groups_all.get_children())
    assert fake.list_todos_calls == [True], "应后台调用一次 list_todos：{}".format(fake.list_todos_calls)
    assert fake.list_groups_calls == [True], "应后台调用一次 list_groups(True)：{}".format(
        fake.list_groups_calls)
    assert list(app.tv_todos.get_children()) == ["todo001", "todo002"], "待办树 iid 应为待办 id"
    todo_row = app.tv_todos.item("todo001", "values")
    assert str(todo_row[0]) == "未完成", "待办状态列不对：{}".format(todo_row)
    assert "开班会" in str(todo_row[1]), "待办内容列不对：{}".format(todo_row)
    assert str(todo_row[4]) == "测试群一", "待办「来自群聊」列不对：{}".format(todo_row)
    assert str(todo_row[6]) == "自动", "待办来源列不对：{}".format(todo_row)
    assert ":" in str(todo_row[5]), "待办消息时间列应为时间文本：{}".format(todo_row)
    assert str(app.todo_count_label.cget("text")) == "待办：3 条（未完成 2）", "待办计数不对：{}".format(
        app.todo_count_label.cget("text"))
    assert bool(app.var_todo_enabled.get()) is True, "「启用待办提取」默认应勾选"
    assert bool(app.var_todo_use_llm.get()) is True, "「用大模型判断」默认应勾选"
    app.chk_todo_enabled.invoke()
    assert bool(app.var_todo_enabled.get()) is False, "取消勾选后变量应为 False"
    app.chk_todo_enabled.invoke()
    app.chk_todo_use_llm.invoke()
    assert bool(app.var_todo_use_llm.get()) is False, "取消勾选后变量应为 False"
    app.chk_todo_use_llm.invoke()

    # 标记完成：按钮 → controller.set_todo_done → 行状态、计数
    app.tv_todos.selection_set("todo001")
    app.btn_todo_mark_done.invoke()
    assert wait_for(
        app.root,
        lambda: str(app.tv_todos.item("todo001", "values")[0]) == "已完成",
        2.0,
        "待办标记完成",
    ), "标记完成后该行状态没有变化：{}".format(app.tv_todos.item("todo001", "values"))
    assert fake.set_todo_done_calls == [("todo001", True)], "set_todo_done 调用记录不对：{}".format(
        fake.set_todo_done_calls)
    assert "未完成 1" in str(app.todo_count_label.cget("text")), "标记完成后的计数不对：{}".format(
        app.todo_count_label.cget("text"))

    # 群聊白名单：搜索过滤 + 添加
    app.var_group_search.set("测试群二")
    pump(app.root, 0.1)
    assert list(app.tv_groups_all.get_children()) == ["456@chatroom"], "群搜索过滤不对：{}".format(
        app.tv_groups_all.get_children())
    app.var_group_search.set("")
    pump(app.root, 0.1)
    assert len(app.tv_groups_all.get_children()) == 2
    app.tv_groups_all.selection_set("123@chatroom")
    app.btn_add_group.invoke()
    assert list(app.tv_groups_watched.get_children()) == ["123@chatroom"], "已监听群树不对：{}".format(
        app.tv_groups_watched.get_children())
    assert "已监听：1 个群" in str(app.group_count_label.cget("text")), "群计数不对：{}".format(
        app.group_count_label.cget("text"))
    assert "123@chatroom" in app._groups_watched
    assert "*" in app.root.title(), "修改待办白名单后标题应带未保存标记：{}".format(app.root.title())
    pump(app.root, 0.2)
    todo_image = capture_window(app, TODO_SCREENSHOT_PATH)
    assert todo_image.size == (940, 780), "待办页截图尺寸不对：{}".format(todo_image.size)
    print("[7/10] 待办页：清单读取、标记完成、群白名单添加正常（截图 {}）".format(TODO_SCREENSHOT_PATH))

    # ---- 保存 ----
    app.btn_save.invoke()
    assert fake.apply_calls == 1, "保存应调用一次 apply_config，实际 {} 次".format(fake.apply_calls)
    applied = fake.applied
    assert isinstance(applied, dict)
    assert set(applied.keys()) >= {
        "llm",
        "personality",
        "format",
        "forbidden",
        "whitelist",
        "control",
        "reply",
        "stickers",
        "todo",
    }, "apply_config 收到的不是完整配置：{}".format(sorted(applied.keys()))
    assert applied["personality"]["preset"] == "幽默风趣"
    assert "测试性格补充" in applied["personality"]["custom"]
    assert applied["format"]["max_chars"] == 150
    assert applied["reply"]["test_mode"] is True, "测试模式没有写回配置：{}".format(
        applied["reply"].get("test_mode"))
    assert applied["stickers"] == {"enabled": True, "chance": 0.5}, (
        "本地表情包配置没有写回：{}".format(applied.get("stickers")))
    assert applied["format"]["style_hint"] == "测试风格补充"
    assert applied["llm"]["base_url"] == "https://api.test.example/v1"
    assert applied["llm"]["api_key"] == "sk-test-123456"
    assert applied["whitelist"]["friends"] == {
        "wxid_zhangsan": {"display_name": "张三", "remark": "同事", "nick_name": "张三"}
    }, "白名单写回结构不对：{}".format(applied["whitelist"]["friends"])
    assert applied["todo"]["enabled"] is True, "待办启用状态没有写回：{}".format(applied["todo"])
    assert applied["todo"]["use_llm"] is True, "待办用大模型判断没有写回：{}".format(applied["todo"])
    assert "123@chatroom" in applied["todo"]["groups"], "待办群白名单没有写回：{}".format(
        applied["todo"]["groups"])
    assert applied["todo"]["groups"]["123@chatroom"]["display_name"] == "测试群一", "待办群名没有写回：{}".format(
        applied["todo"]["groups"])
    assert applied["todo"]["max_items"] == DEFAULT_CONFIG["todo"]["max_items"], (
        "待办原有配置字段不应丢失：{}".format(applied["todo"]))
    assert str(app.footer_label.cget("text")) == "已保存并应用", "保存后底部状态不对：{}".format(
        app.footer_label.cget("text")
    )
    assert not app.root.title().endswith("*"), "保存后标题不应再有未保存标记：{}".format(app.root.title())
    assert list(app.tv_groups_watched.get_children()) == ["123@chatroom"], "保存后已监听群应保留：{}".format(
        app.tv_groups_watched.get_children())
    print("[8/10] 保存流程正常：apply_config 收到完整配置，白名单/待办 dict 结构正确")

    # 关闭按钮应只是隐藏到托盘（这里托盘被禁用，不会弹警告框），再次 show 能恢复
    app.hide_window()
    pump(app.root, 0.05)
    assert app.root.state() == "withdrawn", "关闭窗口应隐藏而不是销毁：{}".format(app.root.state())
    app.show_window()
    pump(app.root, 0.1)
    assert app.root.state() not in ("withdrawn", "iconic"), "重新显示窗口失败：{}".format(app.root.state())

    # 重新载入（此时没有未保存修改，不应弹确认框）
    app.btn_reload.invoke()
    assert "重新载入" in str(app.footer_label.cget("text")), "重新载入后底部提示不对"
    assert fake.reload_calls >= 2, "reload_config 调用次数不对"
    print("[8b/10] 关闭仅隐藏到托盘、重新载入配置正常")

    # ---- 截图（概览页，方便人工查看整体布局） ----
    app.notebook.select(0)
    app.show_window()
    pump(app.root, 0.35)
    image = capture_window(app, SCREENSHOT_PATH)
    assert image.size == (940, 780), "截图尺寸不对：{}".format(image.size)
    colors = image.convert("RGB").getcolors(maxcolors=1000000)
    assert colors is not None and len(colors) > 50, "截图看起来是空白窗口"
    print("      截图已保存：{}".format(SCREENSHOT_PATH))
    print("[9/10] 概览页截图正常（940x780，内容非空白）")

    # ---- 日志区最多保留 400 行（超出裁掉最旧的） ----
    for i in range(450):
        fake._append_log("[INFO] 压力测试日志 {}".format(i))
    app.refresh_now()
    pump(app.root, 0.05)
    kept_lines = len(app.log_text.get("1.0", "end-1c").splitlines())
    assert kept_lines <= 400, "日志区超过 400 行：{}".format(kept_lines)
    assert "压力测试日志 449" in app.log_text.get("1.0", "end-1c"), "日志区应保留最新日志"
    print("      日志行数裁剪正常：保留 {} 行（上限 400）".format(kept_lines))

    # ---- 1.5 秒后自动销毁窗口 ----
    start = time.time()
    app.root.after(1500, app.quit_app)
    app.root.after(8000, lambda: app.root.destroy() if app.root.winfo_exists() else None)
    app.root.mainloop()
    elapsed = time.time() - start
    print("      窗口 mainloop 运行 {:.2f} 秒后自动退出".format(elapsed))
    assert elapsed < 5.0, "窗口没有在预期时间内自动关闭：{:.2f}s".format(elapsed)
    assert fake.shutdown_calls == 1, "退出时应调用一次 controller.shutdown()，实际 {}".format(
        fake.shutdown_calls
    )

    # ---- 收尾检查 ----
    errors = list(getattr(app, "tk_errors", []))
    assert not errors, "tkinter 回调异常：\n{}".format("\n".join(errors))
    assert os.path.isfile(SCREENSHOT_PATH), "截图文件不存在：{}".format(SCREENSHOT_PATH)
    assert os.path.getsize(SCREENSHOT_PATH) > 5000, "截图文件太小，可能没截到内容"
    assert os.path.isfile(TODO_SCREENSHOT_PATH), "待办页截图文件不存在：{}".format(TODO_SCREENSHOT_PATH)
    assert os.path.getsize(TODO_SCREENSHOT_PATH) > 5000, "待办页截图文件太小，可能没截到内容"
    print("[10/10] 窗口自动关闭、controller.shutdown() 调用、无 tkinter 回调异常")

    print("-" * 60)
    print("冒烟测试通过：退出码 0")
    print("截图：{}".format(SCREENSHOT_PATH))
    print("-" * 60)
    return 0


def main() -> int:
    try:
        return run()
    except AssertionError as exc:
        print("冒烟测试失败（断言）：{}".format(exc), file=sys.stderr)
        traceback.print_exc()
        return 1
    except Exception:
        print("冒烟测试出错：", file=sys.stderr)
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())

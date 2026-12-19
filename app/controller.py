# -*- coding: utf-8 -*-
"""插件核心控制器：轮询微信新消息 -> 生成回复 -> UI 自动化发送。

状态机要点（对应用户需求）：
- 只有白名单好友的消息会触发自动回复，其他会话一律忽略；
- 你本人在目标好友会话里发送「你可以退下了」（control.stop_phrase）后，
  自动回复整体暂停（插件不退出）；之后 30 分钟（可配置）内你没有再发消息，
  会自动恢复；期间你再发任何消息都会重新计时；
- 你手动回复某个好友后，该好友的自动回复暂停（手动接管，默认 30 分钟）；
- 所有发送前都做会话校验、限速、随机延迟，尽量贴近真人行为。

多账号（微信多开）：同一插件可以同时接入多个已登录的微信账号。
- 每个账号一套「账号运行时」（数据库句柄 + 绑定该账号窗口的发送器）；
- 全局配置（性格/格式/禁语/大模型/回复行为）与白名单共用，白名单按 wxid 匹配；
- 每个账号的水位、会话时间戳、待回复隔离；发送串行进行（同一时刻只有一个
  微信窗口在前台接收模拟键盘输入），避免键击落进错误窗口。

线程模型：一个后台 daemon 线程负责轮询/生成/发送；GUI 只通过本类暴露的
线程安全方法读写状态。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from . import accounts as accounts_mod
from . import config as appconfig
from . import paths
from . import textfmt
from . import todo as todo_mod
from .accounts import LoggedInAccount
from .llm import FilterError, LLMError, ReplyGenerator, test_connection
from .sender import SendResult, WeChatSender
from .stickers import StickerSelector
from .todo import LLMTodoExtractor, TodoStore
from .wechat_db import (WeChatData, WeChatDataError, message_placeholder,
                        message_text)

log = logging.getLogger(__name__)

POLL_INTERVAL = 2.0          # 轮询间隔（秒）
PERSIST_INTERVAL = 5.0       # 状态落盘间隔（秒）
WECHAT_RETRY_INTERVAL = 5.0  # 微信不可用时重试间隔（秒）
DISCOVERY_INTERVAL = 5.0     # 重新发现微信账号的间隔（秒）
LEGACY_RETRY_INTERVAL = 30.0  # 降级单账号模式的失败重试间隔


# ---------------------------------------------------------------------------
# GUI 日志缓冲区
# ---------------------------------------------------------------------------
class _UiLogHandler(logging.Handler):
    """把日志写入环形缓冲，供 GUI 增量拉取。"""

    def __init__(self, sink: "Controller") -> None:
        super().__init__()
        self.sink = sink
        self.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.sink._push_log(self.format(record))
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# 待回复 / 账号运行时
# ---------------------------------------------------------------------------
@dataclass
class PendingReply:
    username: str
    incoming: List[Tuple[str, str]] = field(default_factory=list)
    due_ts: float = 0.0
    created_ts: float = 0.0
    trigger_ts: float = 0.0
    account: str = ""  # 这条待回复该用哪个账号的窗口发送

    @property
    def display_name(self) -> str:
        return self.username


@dataclass
class AccountRuntime:
    """一个已登录微信账号的运行时状态。"""

    account: str
    hwnd: int = 0
    pid: int = 0
    wxid: str = ""
    nickname: str = ""
    db: Any = None            # WeChatData
    sender: Any = None        # WeChatSender
    connected: bool = False
    error: str = ""
    watermarks: Dict[str, int] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return self.nickname or self.wxid or self.account


def _norm_text(text: str) -> str:
    return "".join((text or "").split())


class Controller:
    """插件控制器（GUI / 托盘唯一入口）。"""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None,
                 discovery: Optional[Callable[[], List[LoggedInAccount]]] = None,
                 make_db: Optional[Callable[..., Any]] = None,
                 make_sender: Optional[Callable[..., Any]] = None) -> None:
        paths.bootstrap()
        self.cfg: Dict[str, Any] = appconfig.normalize_config(
            cfg if cfg is not None else appconfig.load_config())
        self.gen = ReplyGenerator(self.cfg)
        self._sticker_selector = StickerSelector(self.cfg)

        # 账号发现 / 依赖工厂（测试可注入假实现）
        self._discovery = discovery or accounts_mod.discover_logged_in_accounts
        self._make_db = make_db or WeChatData
        self._make_sender = make_sender or WeChatSender
        self._default_account = "__default__"
        self._accounts: Dict[str, AccountRuntime] = {
            self._default_account: AccountRuntime(account=self._default_account)}

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._force_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # 运行状态（持久化到 data/state.json）
        self._state = self._load_state()
        self._state.setdefault("paused", False)
        self._state.setdefault("paused_at", 0.0)
        self._state.setdefault("pause_reason", "")
        self._state.setdefault("last_manual_activity", 0.0)
        self._state.setdefault("takeover", {})
        # 每个微信账号单独的自动回复开关（多开时可用）：
        # {"<账号目录>": {"paused": bool, "paused_at": 时间戳}}
        self._state.setdefault("accounts", {})
        if not isinstance(self._state.get("accounts"), dict):
            self._state["accounts"] = {}

        # 水位/追踪（水位按账号隔离：账号 -> {username: sort_seq}）
        self._watermarks: Dict[str, Dict[str, int]] = {}
        self._legacy_watermarks: Dict[str, int] = self._load_watermarks()
        self._last_session_ts: Dict[str, Tuple[int, int]] = {}
        self._pending: Dict[str, PendingReply] = {}
        self._recent_sent: Deque[Tuple[str, str, float]] = deque(maxlen=100)
        self._reply_times: Deque[float] = deque(maxlen=2000)
        self._chat_last_reply: Dict[str, float] = {}
        self._chat_cooldown_until: Dict[str, float] = {}

        # 待办：群通知提取 + 清单持久化（data/todos.json）
        self._todo_store = TodoStore(os.path.join(str(paths.DATA_DIR), "todos.json"))
        self._todo_extractor = LLMTodoExtractor(self.cfg)
        self._todo_last_prune = 0.0

        # 账号发现状态
        self._last_discover = 0.0
        self._last_fallback_ts = 0.0
        self._ready_logged = ""

        # 展示用
        self._wechat_ok = False
        self._wechat_error = ""
        self._self_nickname = ""
        self._last_error = ""
        self._last_reply_time = 0.0
        self._last_reply_target = ""
        self._last_reply_text = ""
        self._last_poll_ts = 0.0
        self._poll_errors = 0
        self._last_persist = 0.0

        # GUI 日志
        self._logs: Deque[Tuple[int, str]] = deque(maxlen=800)
        self._log_seq = 0
        self._log_handler = _UiLogHandler(self)
        self._log_handler.setLevel(logging.DEBUG)
        root_logger = logging.getLogger()
        if all(not isinstance(h, _UiLogHandler) for h in root_logger.handlers):
            root_logger.addHandler(self._log_handler)

    # ==================================================================
    # 兼容层：单账号测试/旧代码通过 controller.db / controller.sender 访问
    # ==================================================================
    def _primary_rt(self) -> Optional[AccountRuntime]:
        rt = self._accounts.get(self._default_account)
        if rt is not None and rt.db is not None:
            return rt
        for r in self._accounts.values():
            return r
        return None

    def _rt_for(self, account: Optional[str]) -> Optional[AccountRuntime]:
        if account and account in self._accounts:
            return self._accounts[account]
        return self._primary_rt()

    def _visible_rts(self) -> List[AccountRuntime]:
        with self._lock:
            return [rt for rt in self._accounts.values()
                    if rt.account != self._default_account or rt.db is not None]

    def _connected_rts(self) -> List[AccountRuntime]:
        return [rt for rt in self._visible_rts()
                if rt.connected and rt.db is not None]

    @property
    def db(self):
        rt = self._primary_rt()
        return rt.db if rt is not None else None

    @db.setter
    def db(self, value) -> None:
        with self._lock:
            rt = self._accounts.get(self._default_account)
            if rt is None:
                rt = AccountRuntime(account=self._default_account)
                self._accounts[self._default_account] = rt
            rt.db = value
            if value is not None:
                rt.connected = True

    @property
    def sender(self):
        rt = self._primary_rt()
        return rt.sender if rt is not None else None

    @sender.setter
    def sender(self, value) -> None:
        with self._lock:
            rt = self._accounts.get(self._default_account)
            if rt is None:
                rt = AccountRuntime(account=self._default_account)
                self._accounts[self._default_account] = rt
            rt.sender = value

    # ==================================================================
    # 生命周期
    # ==================================================================
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run, name="bot-engine",
                                            daemon=True)
            self._thread.start()
        log.info("自动回复控制器已启动（enabled=%s）", self.cfg.get("enabled"))

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None
        self._persist_state(force=True)
        self._save_watermarks()
        log.info("自动回复控制器已停止")

    @property
    def running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    # ==================================================================
    # 配置
    # ==================================================================
    def get_config(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.cfg)

    def get_config_path(self) -> str:
        return str(paths.CONFIG_PATH)

    def reload_config(self) -> Dict[str, Any]:
        cfg = appconfig.load_config()
        self.apply_config(cfg)
        return self.get_config()

    def apply_config(self, cfg: Dict[str, Any]) -> Tuple[bool, str]:
        try:
            new_cfg = appconfig.normalize_config(cfg)
        except Exception as exc:  # noqa: BLE001
            return False, "配置校验失败：%s" % exc
        try:
            appconfig.save_config(new_cfg)
        except Exception as exc:  # noqa: BLE001
            return False, "保存配置失败：%s" % exc

        with self._lock:
            old_cfg = self.cfg
            old_friends = set((old_cfg.get("whitelist", {}).get("friends") or {}).keys())
            old_todo_groups = set(((old_cfg.get("todo") or {}).get("groups") or {}).keys())
            self.cfg = new_cfg
            new_friends = set((new_cfg.get("whitelist", {}).get("friends") or {}).keys())
            added = new_friends - old_friends
            removed = old_friends - new_friends
            new_todo_groups = set(((new_cfg.get("todo") or {}).get("groups") or {}).keys())
            todo_added = new_todo_groups - old_todo_groups
            todo_removed = old_todo_groups - new_todo_groups
            self.gen.update_config(new_cfg)
            self._sticker_selector.update_config(new_cfg)
            self._todo_extractor.update_config(new_cfg)
            for username in removed:
                self._pending.pop(username, None)
                for rt in self._accounts.values():
                    rt.watermarks.pop(username, None)
            for username in todo_removed:
                for rt in self._accounts.values():
                    rt.watermarks.pop(username, None)
                for key in list(self._last_session_ts.keys()):
                    if key.endswith("|" + username):
                        self._last_session_ts.pop(key, None)
        # 新增白名单好友：跳过历史消息（水位设为当前最新）。
        # 放到锁外，避免解密数据库阻塞 GUI 的状态读取。
        if added:
            self._init_watermarks_for(added)
        if todo_added:
            self._init_todo_watermarks_for(todo_added)
        log.info("配置已保存并应用：白名单 %d 位好友，待办群 %d 个，启用=%s",
                 len(new_friends), len(new_todo_groups), new_cfg.get("enabled"))
        old_todo_enabled = bool((old_cfg.get("todo") or {}).get("enabled"))
        new_todo_enabled = bool((new_cfg.get("todo") or {}).get("enabled"))
        if new_todo_enabled != old_todo_enabled:
            log.info("待办：%s", "已启用" if new_todo_enabled else "已禁用")
        for username in sorted(todo_added):
            log.info("待办：开始监听群聊「%s」",
                     appconfig.todo_group_display_name(new_cfg, username))
        for username in sorted(todo_removed):
            log.info("待办：不再监听群聊「%s」",
                     appconfig.todo_group_display_name(old_cfg, username))
        if new_todo_groups and new_todo_enabled:
            todo_cfg = new_cfg.get("todo") or {}
            try:
                self._todo_store.prune(
                    keep_days=int(todo_cfg.get("keep_days", 30) or 30),
                    max_items=int(todo_cfg.get("max_items", 300) or 300))
            except Exception as exc:  # noqa: BLE001
                log.debug("待办清理失败：%s", exc)
        old_test = self._test_mode_enabled(old_cfg)
        new_test = self._test_mode_enabled(new_cfg)
        if new_test and not old_test:
            log.warning("测试模式已开启：允许自动回复本机另一个微信账号发来的消息"
                        "（两个号可能来回对话，请控制每小时回复上限，测完及时关闭）")
        elif old_test and not new_test:
            log.info("测试模式已关闭：已恢复「防止两个账号互刷」的保护")
        return True, ""

    # ==================================================================
    # 状态 / 日志
    # ==================================================================
    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            paused = bool(self._state.get("paused"))
            pause_reason = self._state.get("pause_reason") or ""
            resume_in = 0
            if paused and pause_reason == "stop_phrase":
                minutes = int(self.cfg["control"]["resume_after_minutes"])
                elapsed = time.time() - float(self._state.get("last_manual_activity") or 0)
                resume_in = max(0, int(minutes * 60 - elapsed))
            rts = [rt for rt in self._accounts.values()
                   if rt.account != self._default_account or rt.db is not None]
            account_list = []
            account_states = self._state.get("accounts") or {}
            for rt in rts:
                acc_state = account_states.get(rt.account) or {}
                account_list.append({
                    "account": rt.account,
                    "wxid": rt.wxid,
                    "nickname": rt.nickname,
                    "label": rt.label,
                    "connected": bool(rt.connected),
                    "error": rt.error,
                    "paused": bool(acc_state.get("paused")),
                    "pending": sum(1 for p in self._pending.values()
                                   if p.account == rt.account),
                })
            pending_count = len(self._pending)
            # 账号级暂停的汇总（供界面/托盘展示）：只有「已连接且全部单独暂停」才算
            # 有效暂停；未连接的账号不参与判断，避免一个离线账号把整体误判为已暂停。
            connected_accounts = [a for a in account_list if a["connected"]]
            accounts_paused_count = sum(1 for a in connected_accounts if a["paused"])
            accounts_all_paused = bool(connected_accounts) and all(
                a["paused"] for a in connected_accounts)
            whitelist_count = len(
                (self.cfg.get("whitelist", {}) or {}).get("friends") or {})
            todo_cfg = self.cfg.get("todo") or {}
            todo_counts = self._todo_store.counts()
            return {
                "running": self.running,
                "enabled": bool(self.cfg.get("enabled")),
                "paused": paused,
                "pause_reason": pause_reason,
                "wechat_ok": self._wechat_ok,
                "wechat_error": self._wechat_error,
                "self_nickname": self._self_nickname,
                "accounts": account_list,
                "account_count": len(account_list),
                "account_ready_count": sum(1 for a in account_list if a["connected"]),
                "accounts_paused_count": accounts_paused_count,
                "accounts_all_paused": accounts_all_paused,
                "whitelist_count": whitelist_count,
                "pending_count": pending_count,
                "todo_enabled": bool(todo_cfg.get("enabled")),
                "todo_use_llm": bool(todo_cfg.get("use_llm")),
                "todo_groups": len(todo_cfg.get("groups") or {}),
                "todo_pending": int(todo_counts.get("pending") or 0),
                "todo_total": int(todo_counts.get("total") or 0),
                "last_reply_time": self._last_reply_time,
                "last_reply_target": self._last_reply_target,
                "last_reply_text": self._last_reply_text,
                "last_error": self._last_error,
                "resume_in_seconds": resume_in,
                "log_seq": self._log_seq,
                "poll_count": self._poll_errors,
            }

    def get_logs(self, after_seq: int) -> Tuple[List[Tuple[int, str]], int]:
        with self._lock:
            out = [(seq, text) for seq, text in self._logs if seq > int(after_seq)]
            return out, self._log_seq

    def _push_log(self, text: str) -> None:
        with self._lock:
            self._log_seq += 1
            self._logs.append((self._log_seq, text))

    # ==================================================================
    # 控制
    # ==================================================================
    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.cfg["enabled"] = bool(enabled)
            try:
                appconfig.save_config(self.cfg)
            except Exception as exc:  # noqa: BLE001
                log.warning("保存 enabled 状态失败：%s", exc)
            if not enabled:
                self._pending.clear()
        log.info("自动回复已%s", "启用" if enabled else "停用")

    def pause(self, reason: str = "手动暂停") -> None:
        with self._lock:
            self._state["paused"] = True
            self._state["paused_at"] = time.time()
            self._state["pause_reason"] = "manual" if reason == "手动暂停" else reason
            self._pending.clear()
            self._persist_state(force=True)
        log.info("自动回复已暂停：%s（插件继续运行，不会退出）", reason)

    def resume(self) -> None:
        with self._lock:
            self._state["paused"] = False
            self._state["paused_at"] = 0.0
            self._state["pause_reason"] = ""
            self._state["last_manual_activity"] = time.time()
            self._persist_state(force=True)
        log.info("自动回复已恢复")

    def toggle_pause(self) -> bool:
        with self._lock:
            paused = bool(self._state.get("paused"))
        if paused:
            self.resume()
        else:
            self.pause("手动暂停")
        return not paused

    # ---------------- 每个微信账号单独的自动回复开关 ----------------
    @staticmethod
    def _account_entry(state: Dict[str, Any], account: str) -> Dict[str, Any]:
        """取（必要时创建）某个账号的开关状态条目。调用方需持锁。"""
        accounts = state.get("accounts")
        if not isinstance(accounts, dict):
            accounts = state["accounts"] = {}
        entry = accounts.get(account)
        if not isinstance(entry, dict):
            entry = accounts[account] = {}
        return entry

    def account_paused(self, account: str) -> bool:
        with self._lock:
            entry = (self._state.get("accounts") or {}).get(account) or {}
            return bool(entry.get("paused"))

    def pause_account(self, account: str) -> None:
        """单独暂停某个微信账号的自动回复（其他账号照常工作）。"""
        now = time.time()
        with self._lock:
            entry = self._account_entry(self._state, account)
            entry["paused"] = True
            entry["paused_at"] = now
            rt = self._accounts.get(account)
            label = rt.label if rt is not None else account
            dropped = [u for u, p in self._pending.items() if p.account == account]
            for username in dropped:
                self._pending.pop(username, None)
            self._persist_state(force=True)
        log.info("微信账号「%s」的自动回复已单独暂停（其他账号不受影响）", label)
        if dropped:
            log.info("已取消账号「%s」的 %d 条待回复", label, len(dropped))

    def resume_account(self, account: str) -> None:
        with self._lock:
            entry = self._account_entry(self._state, account)
            entry["paused"] = False
            entry["paused_at"] = 0.0
            rt = self._accounts.get(account)
            label = rt.label if rt is not None else account
            self._persist_state(force=True)
        log.info("微信账号「%s」的自动回复已恢复", label)

    def toggle_account_pause(self, account: str) -> bool:
        """切换某个账号的暂停状态，返回切换后是否处于暂停。"""
        if self.account_paused(account):
            self.resume_account(account)
            return False
        self.pause_account(account)
        return True

    def force_check(self) -> None:
        self._force_event.set()
        log.info("已触发立即检查")

    # ==================================================================
    # 好友 / 测试
    # ==================================================================
    def list_friends(self, refresh: bool = False) -> List[Dict[str, Any]]:
        """所有已接入账号的好友并集（按 wxid 去重，附加账号标签）。"""
        rts = self._visible_rts()
        if not rts:
            return []
        merged: Dict[str, Dict[str, Any]] = {}
        errors: List[str] = []
        for rt in rts:
            if rt.db is None:
                continue
            try:
                friends = rt.db.list_friends(refresh=refresh)
            except WeChatDataError as exc:
                errors.append(str(exc))
                continue
            except Exception as exc:  # noqa: BLE001
                errors.append("读取好友列表失败：%s" % exc)
                continue
            label = rt.label
            for f in friends or []:
                username = f.get("username") or ""
                if not username:
                    continue
                if username in merged:
                    accs = merged[username].setdefault("accounts", [])
                    if label not in accs:
                        accs.append(label)
                else:
                    item = dict(f)
                    item["accounts"] = [label]
                    merged[username] = item
        if errors:
            self._set_error(errors[0])
        out = list(merged.values())
        out.sort(key=lambda x: ((x.get("pinyin") or x.get("display_name")
                                 or "").lower()))
        return out

    def search_friends(self, keyword: str) -> List[Dict[str, Any]]:
        keyword = (keyword or "").strip()
        friends = self.list_friends()
        if not keyword:
            return friends
        low = keyword.lower()
        return [f for f in friends
                if low in (f.get("display_name") or "").lower()
                or low in (f.get("remark") or "").lower()
                or low in (f.get("nick_name") or "").lower()
                or low in (f.get("username") or "").lower()
                or low in (f.get("alias") or "").lower()]

    # ==================================================================
    # 群聊 / 待办
    # ==================================================================
    def list_groups(self, refresh: bool = False) -> List[Dict[str, Any]]:
        """所有已接入账号的群聊并集（按群 username 去重，附加账号标签）。"""
        rts = self._visible_rts()
        if not rts:
            return []
        merged: Dict[str, Dict[str, Any]] = {}
        errors: List[str] = []
        for rt in rts:
            if rt.db is None:
                continue
            try:
                groups = rt.db.list_groups(refresh=refresh)
            except WeChatDataError as exc:
                errors.append(str(exc))
                continue
            except Exception as exc:  # noqa: BLE001
                errors.append("读取群聊列表失败：%s" % exc)
                continue
            label = rt.label
            for g in groups or []:
                username = g.get("username") or ""
                if not username:
                    continue
                if username in merged:
                    accs = merged[username].setdefault("accounts", [])
                    if label not in accs:
                        accs.append(label)
                else:
                    item = dict(g)
                    item["accounts"] = [label]
                    merged[username] = item
        if errors:
            self._set_error(errors[0])
        out = list(merged.values())
        out.sort(key=lambda x: ((x.get("pinyin") or x.get("display_name")
                                 or "").lower()))
        return out

    def list_todos(self, include_done: bool = True) -> Dict[str, Any]:
        """待办清单：{"items": [...], "total": N, "pending": N}。"""
        return self._todo_store.list(include_done=include_done)

    def add_todo_manual(self, text: str) -> Optional[Dict[str, Any]]:
        item = self._todo_store.add_manual(text)
        if item:
            log.info("待办：已手动添加「%s」", item.get("title", ""))
        return item

    def set_todo_done(self, todo_id: str, done: bool = True) -> bool:
        ok = self._todo_store.set_done(todo_id, done=done)
        if ok:
            log.info("待办：已标记%s", "完成" if done else "未完成")
        return ok

    def delete_todo(self, todo_id: str) -> bool:
        ok = self._todo_store.delete(todo_id)
        if ok:
            log.info("待办：已删除一条")
        return ok

    def clear_done_todos(self) -> int:
        removed = self._todo_store.clear_done()
        if removed:
            log.info("待办：已清除 %d 条已完成", removed)
        return removed

    def test_llm(self, cfg: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
        try:
            return test_connection(cfg if cfg is not None else self.get_config())
        except Exception as exc:  # noqa: BLE001
            return False, "测试失败：%s" % exc

    def open_config_folder(self) -> None:
        try:
            os.startfile(str(paths.PROJECT_ROOT))  # noqa: S606
        except Exception as exc:  # noqa: BLE001
            log.warning("打开配置文件夹失败：%s", exc)

    def open_log_folder(self) -> None:
        try:
            os.startfile(str(paths.LOG_DIR))  # noqa: S606
        except Exception as exc:  # noqa: BLE001
            log.warning("打开日志文件夹失败：%s", exc)

    def shutdown(self) -> None:
        self.stop()
        for rt in self._visible_rts():
            try:
                if rt.db is not None:
                    rt.db.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            root_logger = logging.getLogger()
            if self._log_handler in root_logger.handlers:
                root_logger.removeHandler(self._log_handler)
        except Exception:  # noqa: BLE001
            pass

    # ==================================================================
    # 内部：账号发现 / 接入
    # ==================================================================
    def _sync_accounts(self, force: bool = False) -> bool:
        """发现并接入/更新微信账号；返回是否至少有一个账号可用。"""
        with self._lock:
            if (not force
                    and time.time() - self._last_discover < DISCOVERY_INTERVAL):
                return self._accounts_ready()
            self._last_discover = time.time()

        found: List[LoggedInAccount] = []
        try:
            found = list(self._discovery() or [])
        except Exception as exc:  # noqa: BLE001
            log.warning("发现微信账号失败：%s", exc)

        if found:
            self._ensure_multi_accounts(found)
        else:
            self._ensure_fallback_account()
        self._refresh_wechat_state()
        self._connect_pending_accounts()
        self._refresh_wechat_state()
        return self._accounts_ready()

    def _accounts_ready(self) -> bool:
        return bool(self._connected_rts())

    def _ensure_multi_accounts(self, found: List[LoggedInAccount]) -> None:
        found_map: Dict[str, LoggedInAccount] = {}
        for info in found:
            if info.account and info.account not in found_map:
                found_map[info.account] = info

        with self._lock:
            old = dict(self._accounts)
        runtimes: Dict[str, AccountRuntime] = {}
        for account, info in found_map.items():
            rt = old.get(account) or AccountRuntime(account=account)
            rt.hwnd = int(info.hwnd)
            rt.pid = int(info.pid)
            rt.wxid = info.wxid or rt.wxid
            runtimes[account] = rt

        # 旧版单账号水位文件（扁平 {user: seq}）不可信：多账号时无法判断它属于
        # 哪个账号，强行套用会把另一个账号上很久以前的聊天当成新消息（重启后
        # 误回旧消息 / 被历史里的「我发的消息」取消回复）。因此忽略旧格式，
        # 统一按「跳过历史消息」重新初始化各账号水位。
        if self._legacy_watermarks:
            log.info("检测到旧版水位文件（单账号格式），已忽略；"
                     "各账号将重新跳过历史消息，只回复从现在开始的新消息")
            self._legacy_watermarks = {}

        # 连接新账号（锁外：可能涉及内存扫描/解密，耗时数秒）
        for account, rt in runtimes.items():
            if rt.db is None:
                try:
                    rt.db = self._make_db(account=account)
                except Exception as exc:  # noqa: BLE001
                    rt.db = None
                    rt.connected = False
                    rt.error = "连接数据库失败：%s" % exc
                    log.warning("账号 %s 初始化数据库失败：%s", account, exc)
            if rt.sender is None:
                try:
                    rt.sender = self._make_sender(hwnd=rt.hwnd)
                except Exception as exc:  # noqa: BLE001
                    rt.sender = None
                    rt.error = "发送器初始化失败：%s" % exc
            else:
                try:
                    rt.sender.set_window(rt.hwnd)
                except Exception:  # noqa: BLE001
                    pass
        with self._lock:
            self._accounts = runtimes

    def _ensure_fallback_account(self) -> None:
        """一个账号窗口都没识别出来时的降级方案。

        - 已接入的账号仍然保留（微信窗口可能临时不可枚举，但数据库还能读）；
        - 只有 1 个 Weixin.exe 进程时才允许旧行为「自动挑账号」；
        - 存在多个进程却识别失败时宁可不回复（避免消息发进错误账号的窗口）。
        """
        with self._lock:
            if any(rt.connected for rt in self._accounts.values()):
                return
            if (time.time() - self._last_fallback_ts) < LEGACY_RETRY_INTERVAL:
                return
            self._last_fallback_ts = time.time()

        pids: List[int] = []
        try:
            from wechatauto.db import WeChatDB
            probe = object.__new__(WeChatDB)
            pids = list(WeChatDB._find_weixin_pids(probe))
        except Exception as exc:  # noqa: BLE001
            log.debug("枚举 Weixin.exe 失败：%s", exc)

        if len(pids) > 1:
            self._set_error(
                "检测到 %d 个微信进程，但无法识别它们对应的账号窗口。"
                "请把每个微信的主窗口都打开（不要最小化到托盘）后点「立即检查」。"
                % len(pids))
            return
        if len(pids) <= 0:
            self._set_error("未检测到微信进程，请先登录微信")
            return

        log.warning("只检测到 1 个微信进程，按单账号模式接入（自动识别账号）……")
        rt = AccountRuntime(account="auto")
        try:
            rt.db = self._make_db()
            rt.sender = self._make_sender()
        except Exception as exc:  # noqa: BLE001
            rt.connected = False
            rt.error = str(exc)
            log.warning("单账号模式接入失败：%s", exc)
        with self._lock:
            self._accounts = {"auto": rt}

    def _connect_pending_accounts(self) -> None:
        for rt in self._visible_rts():
            if rt.connected or rt.db is None:
                continue
            try:
                info = rt.db.self_info()
                rt.nickname = (info or {}).get("nick_name") or ""
                rt.connected = True
                rt.error = ""
                log.info("已接入微信账号：%s（%s）", rt.nickname or rt.wxid,
                         rt.account)
            except Exception as exc:  # noqa: BLE001
                rt.connected = False
                rt.error = str(exc)
                log.warning("微信账号 %s 未就绪：%s", rt.account, exc)
                continue
            # 新接入账号：白名单好友跳过历史消息
            self._init_watermarks_for_rt(
                rt, set((self.cfg.get("whitelist", {}).get("friends") or {}).keys()))

    def _refresh_wechat_state(self) -> None:
        rts = self._visible_rts()
        connected = [rt for rt in rts if rt.connected]
        errors = [rt for rt in rts if not rt.connected]
        ok = bool(connected) and not errors
        nickname = "、".join(rt.label for rt in connected)
        error = ""
        if not connected:
            error = "；".join("%s: %s" % (rt.label, rt.error or "未连接")
                              for rt in rts) or "未检测到已登录的微信账号"
        elif errors:
            error = "已接入 %d 个账号，但 %s 未连接：%s" % (
                len(connected), "、".join(rt.label for rt in errors),
                "；".join(rt.error or "未知原因" for rt in errors))
        with self._lock:
            changed = (ok != self._wechat_ok) or (nickname != self._ready_logged)
            self._wechat_ok = ok
            self._wechat_error = "" if ok else error
            self._self_nickname = nickname
            self._ready_logged = nickname
        if changed:
            if ok:
                log.info("微信已接入 %d 个账号：%s", len(connected), nickname)
            elif connected:
                log.warning("部分微信账号未连接：%s", error)
            else:
                log.warning("微信未就绪：%s", error)

    # ==================================================================
    # 内部：状态持久化
    # ==================================================================
    @staticmethod
    def _load_json(path, default):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            return default

    @staticmethod
    def _atomic_json(path, data) -> None:
        tmp = str(path) + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, str(path))
        except Exception as exc:  # noqa: BLE001
            log.debug("保存 %s 失败：%s", path, exc)

    def _load_state(self) -> Dict[str, Any]:
        return self._load_json(paths.STATE_PATH, {}) or {}

    def _load_watermarks(self) -> Dict[str, int]:
        """加载水位。新格式 {"version":2,"accounts":{acct:{user:seq}}}；
        旧格式为扁平 {user: seq}，返回给调用方并入已接入账号。"""
        raw = self._load_json(paths.DATA_DIR / "watermarks.json", {}) or {}
        if not isinstance(raw, dict):
            return {}
        if isinstance(raw.get("accounts"), dict):
            for account, mapping in raw["accounts"].items():
                if isinstance(mapping, dict):
                    clean = {}
                    for username, seq in mapping.items():
                        try:
                            clean[str(username)] = int(seq)
                        except (TypeError, ValueError):
                            continue
                    self._watermarks[str(account)] = clean
            return {}
        legacy: Dict[str, int] = {}
        for username, seq in raw.items():
            try:
                legacy[str(username)] = int(seq)
            except (TypeError, ValueError):
                continue
        return legacy

    def _persist_state(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_persist < PERSIST_INTERVAL:
            return
        self._last_persist = now
        with self._lock:
            data = copy.deepcopy(self._state)
        self._atomic_json(paths.STATE_PATH, data)

    def _save_watermarks(self) -> None:
        with self._lock:
            accounts = {}
            for rt in self._accounts.values():
                if rt.account == self._default_account:
                    continue
                accounts[rt.account] = dict(rt.watermarks)
        self._atomic_json(paths.DATA_DIR / "watermarks.json",
                          {"version": 2, "accounts": accounts})

    # ==================================================================
    # 内部：错误 / 状态
    # ==================================================================
    def _set_error(self, text: str) -> None:
        with self._lock:
            self._last_error = text
        log.warning("%s", text)

    # ==================================================================
    # 内部：主循环
    # ==================================================================
    def _run(self) -> None:
        self._startup()
        while not self._stop_event.is_set():
            started = time.time()
            try:
                self._resume_check()
                if self._sync_accounts():
                    self._poll_once()
                    self._process_pending()
                else:
                    self._stop_event.wait(WECHAT_RETRY_INTERVAL)
            except WeChatDataError as exc:
                self._set_error(str(exc))
                for rt in self._visible_rts():
                    try:
                        rt.db.reset() if rt.db is not None else None
                        rt.sender.reset() if rt.sender is not None else None
                    except Exception:  # noqa: BLE001
                        pass
                self._stop_event.wait(WECHAT_RETRY_INTERVAL)
            except Exception as exc:  # noqa: BLE001
                self._poll_errors += 1
                self._set_error("轮询异常：%s" % exc)
                log.exception("轮询异常")
                time.sleep(2.0)
            self._persist_state()
            self._save_watermarks()
            elapsed = time.time() - started
            if self._force_event.is_set():
                self._force_event.clear()
                with self._lock:
                    self._last_discover = 0.0  # 立即检查时强制重新发现账号
                continue
            delay = max(0.2, POLL_INTERVAL - elapsed)
            self._stop_event.wait(delay)

    def _startup(self) -> None:
        log.info("正在发现已登录的微信账号（多开时逐个识别，首次可能需要十几秒）……")
        try:
            ready = self._sync_accounts(force=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("启动时发现微信账号失败：%s", exc)
            ready = False
        if ready:
            rts = self._connected_rts()
            log.info("已就绪：接入 %d 个账号（%s）",
                     len(rts), "、".join(rt.label for rt in rts))
        else:
            log.warning("启动时微信未就绪（稍后自动重试）")
        friends = self.cfg.get("whitelist", {}).get("friends") or {}
        if not friends:
            log.warning("白名单为空：目前不会自动回复任何人，请在设置中添加好友")
        else:
            log.info("白名单 %d 位好友，自动回复%s", len(friends),
                     "已启用" if self.cfg.get("enabled") else "未启用")
        todo_cfg = self.cfg.get("todo") or {}
        todo_groups = todo_cfg.get("groups") or {}
        if todo_cfg.get("enabled") and todo_groups:
            log.info("待办：监听 %d 个群聊，仅提取含时间/地点的通知消息",
                     len(todo_groups))
        elif not todo_cfg.get("enabled"):
            log.info("待办：未启用（可在设置「待办」页打开）")

    def _init_watermarks_for(self, usernames) -> None:
        for rt in self._connected_rts():
            self._init_watermarks_for_rt(rt, usernames)

    def _init_watermarks_for_rt(self, rt: AccountRuntime, usernames) -> None:
        skip_backlog = bool(self.cfg.get("reply", {}).get("skip_startup_backlog", True))
        for username in usernames:
            if rt.watermarks.get(username):
                continue
            if not skip_backlog:
                continue
            try:
                rt.watermarks[username] = rt.db.latest_seq(username)
            except Exception:  # noqa: BLE001
                pass

    def _init_todo_watermarks_for(self, usernames) -> None:
        """新增待办群聊时跳过历史消息，只提取从现在开始的通知。"""
        for rt in self._connected_rts():
            for username in usernames:
                if rt.watermarks.get(username):
                    continue
                try:
                    rt.watermarks[username] = rt.db.latest_seq(username)
                except Exception:  # noqa: BLE001
                    pass

    # ==================================================================
    # 内部：轮询
    # ==================================================================
    def _poll_once(self) -> None:
        cfg = self.get_config()
        friends: Dict[str, Any] = (cfg.get("whitelist", {}) or {}).get("friends") or {}
        for rt in self._connected_rts():
            if self._stop_event.is_set():
                return
            try:
                sessions = rt.db.get_sessions(100)
            except WeChatDataError as exc:
                rt.connected = False
                rt.error = str(exc)
                try:
                    rt.db.reset()
                except Exception:  # noqa: BLE001
                    pass
                log.warning("账号 %s 读取会话失败：%s", rt.label, exc)
                continue
            except Exception as exc:  # noqa: BLE001
                rt.error = "读取会话失败：%s" % exc
                log.warning("账号 %s 读取会话异常：%s", rt.label, exc)
                continue
            session_map = {s.get("username"): s for s in sessions or []}
            self._last_poll_ts = time.time()
            for username in list(friends.keys()):
                sess = session_map.get(username)
                if not sess:
                    continue
                try:
                    last_time = int(sess.get("last_time") or 0)
                    unread = int(sess.get("unread") or 0)
                except (TypeError, ValueError):
                    continue
                key = "%s|%s" % (rt.account, username)
                prev = self._last_session_ts.get(key)
                # 时间戳或未读数有变化才去读新消息（同一秒内多条消息也能触发）
                if prev == (last_time, unread):
                    continue
                self._last_session_ts[key] = (last_time, unread)
                try:
                    self._ingest(rt, username, cfg)
                except WeChatDataError as exc:
                    rt.connected = False
                    rt.error = str(exc)
                    log.warning("账号 %s 读取新消息失败：%s", rt.label, exc)
                except Exception as exc:  # noqa: BLE001
                    log.warning("账号 %s 处理新消息异常：%s", rt.label, exc)
            # 群聊待办：只扫描配置里「待办群聊白名单」的群
            todo_cfg = cfg.get("todo") or {}
            todo_groups: Dict[str, Any] = todo_cfg.get("groups") or {}
            if todo_cfg.get("enabled") and todo_groups:
                for username in list(todo_groups.keys()):
                    if self._stop_event.is_set():
                        return
                    sess = session_map.get(username)
                    if not sess:
                        continue
                    try:
                        last_time = int(sess.get("last_time") or 0)
                        unread = int(sess.get("unread") or 0)
                    except (TypeError, ValueError):
                        continue
                    key = "%s|%s" % (rt.account, username)
                    prev = self._last_session_ts.get(key)
                    if prev == (last_time, unread):
                        continue
                    self._last_session_ts[key] = (last_time, unread)
                    try:
                        self._ingest_group(rt, username, cfg)
                    except WeChatDataError as exc:
                        rt.connected = False
                        rt.error = str(exc)
                        log.warning("账号 %s 读取群消息失败：%s", rt.label, exc)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("账号 %s 处理群消息异常：%s", rt.label, exc)

        # 定期清理旧待办（每小时最多一次）
        if todo_cfg.get("enabled") and time.time() - self._todo_last_prune > 3600:
            self._todo_last_prune = time.time()
            try:
                self._todo_store.prune(
                    keep_days=int(todo_cfg.get("keep_days", 30) or 30),
                    max_items=int(todo_cfg.get("max_items", 300) or 300))
            except Exception as exc:  # noqa: BLE001
                log.debug("待办清理失败：%s", exc)

    def _ingest(self, rt: AccountRuntime, username: str,
                cfg: Dict[str, Any]) -> None:
        since = int(rt.watermarks.get(username, 0) or 0)
        try:
            msgs = rt.db.get_new_messages(username, since_seq=since, limit=50)
        except WeChatDataError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.debug("读取新消息失败（%s/%s）：%s", rt.account, username, exc)
            return
        for msg in msgs or []:
            try:
                self._handle_message(username, msg, cfg, account=rt.account)
            except Exception as exc:  # noqa: BLE001
                log.warning("处理消息异常：%s", exc)
            finally:
                seq = int(msg.get("sort_seq") or 0)
                if seq > int(rt.watermarks.get(username, 0) or 0):
                    rt.watermarks[username] = seq

    # ------------------------------------------------------------------
    # 内部：群聊待办
    # ------------------------------------------------------------------
    def _ingest_group(self, rt: AccountRuntime, username: str,
                      cfg: Dict[str, Any]) -> None:
        todo_cfg = cfg.get("todo") or {}
        if not todo_cfg.get("enabled"):
            return
        since = int(rt.watermarks.get(username, 0) or 0)
        try:
            msgs = rt.db.get_new_messages(username, since_seq=since, limit=50)
        except WeChatDataError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.debug("读取群消息失败（%s/%s）：%s", rt.account, username, exc)
            return
        chat_name = appconfig.todo_group_display_name(
            cfg, username,
            fallback=rt.db.display_name(username, fallback=username))
        for msg in msgs or []:
            try:
                self._handle_group_message(rt, username, chat_name, msg, cfg)
            except Exception as exc:  # noqa: BLE001
                log.warning("待办：处理群消息异常：%s", exc)
            finally:
                seq = int(msg.get("sort_seq") or 0)
                if seq > int(rt.watermarks.get(username, 0) or 0):
                    rt.watermarks[username] = seq

    def _handle_group_message(self, rt: AccountRuntime, username: str,
                              chat_name: str, msg: Dict[str, Any],
                              cfg: Dict[str, Any]) -> None:
        from .wechat_db import _is_self  # 局部导入避免循环

        todo_cfg = cfg.get("todo") or {}
        text = message_text(msg)
        if not text:
            return
        if _is_self(msg, rt.db.self_username):
            return  # 自己发的消息不需要提取
        if (msg.get("type") or "") != "文本":
            return
        sender_username = msg.get("sender_username") or ""
        try:
            sender = rt.db.display_name(sender_username, fallback=sender_username)
        except Exception:  # noqa: BLE001 - 显示名只用于展示
            sender = sender_username
        extracted = todo_mod.heuristic_extract(
            text, extra_keywords=list(todo_cfg.get("keywords") or []))
        if not extracted:
            return
        source = "auto"
        if todo_cfg.get("use_llm"):
            llm_result = self._todo_extractor.extract(text, chat_name, sender)
            if llm_result:
                extracted = llm_result
                source = "llm"
            elif not self._todo_extractor.last_error:
                # 大模型明确判定不是待办：跳过（本地启发式会有误报）
                return
        item = self._todo_store.add_auto(
            chatroom=username,
            chat_name=chat_name,
            sender=sender,
            raw_text=text,
            extracted=extracted,
            msg_time=float(msg.get("create_time") or 0),
            msg_seq=int(msg.get("sort_seq") or 0),
            source=source,
        )
        if item:
            detail = "".join(x for x in (
                (" 时间：%s" % item.get("time_text")) if item.get("time_text") else "",
                (" 地点：%s" % item.get("place")) if item.get("place") else "",
            ))
            log.info("待办：从群聊「%s」提取到「%s」%s",
                     chat_name, item.get("title", ""), detail)

    # ------------------------------------------------------------------
    def _handle_message(self, username: str, msg: Dict[str, Any],
                        cfg: Dict[str, Any],
                        account: Optional[str] = None) -> None:
        from .wechat_db import _is_self  # 局部导入避免循环
        now = time.time()
        rt = self._rt_for(account)
        if rt is None or rt.db is None:
            return
        self_username = rt.db.self_username
        content = msg.get("content") or ""
        text = message_text(msg)
        mtype = msg.get("type") or ""

        if _is_self(msg, self_username):
            if self._is_recent_bot_sent(username, content):
                return
            if text:
                self._on_manual_message(username, cfg, content, now)
            else:
                # 手动发了图片/视频/文件等非文本消息：只算「最近活动」，
                # 不取消待回复（否则发个视频就会把刚要回的自动回复吞掉）
                with self._lock:
                    self._state["last_manual_activity"] = now
                log.debug("检测到手动非文本消息（%s），仅更新最近活动时间", mtype or username)
            return

        if not text:
            if mtype and mtype != "文本":
                log.debug("忽略非文本消息（%s）：%s", mtype, username)
            return
        if self._is_own_account(username) and not self._test_mode_enabled(cfg):
            # 多开时两个号可能是好友：跳过自己另一个号发来的消息，
            # 否则两边插件会互相自动回复，形成无限对刷。
            log.debug("忽略自己另一个微信账号发来的消息（%s），避免两个号互刷",
                      username)
            return
        if self._is_own_account(username):
            log.info("测试模式：允许自动回复另一个微信账号「%s」（防互刷已临时解除）",
                     username)
        self._enqueue_reply(username, cfg, text, now,
                            account=rt.account)

    def _is_own_account(self, username: str) -> bool:
        """username 是否就是本机已接入的另一个微信账号。"""
        if not username:
            return False
        try:
            rts = self._visible_rts()
        except Exception:  # noqa: BLE001
            return False
        for rt in rts:
            if rt.wxid and rt.wxid == username:
                return True
            db = rt.db
            if db is not None and getattr(db, "self_username", "") == username:
                return True
        return False

    @staticmethod
    def _test_mode_enabled(cfg: Dict[str, Any]) -> bool:
        """配置里是否打开了「测试模式」（解除防互刷，允许回复另一个微信号）。"""
        reply = (cfg or {}).get("reply") or {}
        return bool(reply.get("test_mode"))

    def _is_recent_bot_sent(self, username: str, content: str) -> bool:
        norm = _norm_text(content)
        now = time.time()
        for u, c, ts in list(self._recent_sent):
            if u == username and c == norm and now - ts < 300:
                return True
        return False

    def _on_manual_message(self, username: str, cfg: Dict[str, Any],
                           content: str, now: float) -> None:
        control = cfg.get("control", {}) or {}
        stop_phrase = (control.get("stop_phrase") or "").strip()
        stripped = (content or "").strip()
        norm_content = _norm_text(stripped)
        norm_phrase = _norm_text(stop_phrase)
        hit_stop = bool(norm_phrase) and (
            norm_content == norm_phrase or norm_phrase in norm_content)

        with self._lock:
            self._state["last_manual_activity"] = now
            takeover = self._state.setdefault("takeover", {})
            if control.get("manual_takeover", True):
                takeover[username] = now
            cancelled = self._pending.pop(username, None) is not None

            if hit_stop:
                self._state["paused"] = True
                self._state["paused_at"] = now
                self._state["pause_reason"] = "stop_phrase"
                self._pending.clear()
        if hit_stop:
            log.info("检测到停止短语「%s」→ 自动回复已暂停（%d 分钟内无手动消息将自动恢复）",
                     stop_phrase, int(control.get("resume_after_minutes", 30) or 30))
        elif cancelled:
            log.info("检测到你在「%s」的手动消息，已取消该会话本次自动回复",
                     appconfig.friend_display_name(cfg, username,
                                                   fallback=username))
        else:
            log.debug("检测到手动消息（%s），更新最近活动时间", username)
        self._persist_state(force=hit_stop)

    def _enqueue_reply(self, username: str, cfg: Dict[str, Any],
                       text: str, now: float, account: str = "") -> None:
        reply_cfg = cfg.get("reply", {}) or {}
        min_delay = float(reply_cfg.get("min_delay_seconds", 2.0) or 2.0)
        max_delay = float(reply_cfg.get("max_delay_seconds", 8.0) or 8.0)
        coalesce = float(reply_cfg.get("coalesce_seconds", 1.5) or 1.5)
        if max_delay < min_delay:
            max_delay = min_delay
        display = appconfig.friend_display_name(cfg, username,
                                                fallback=username)
        with self._lock:
            # 暂停/停用期间不排队：恢复后不回复 30 分钟前的旧消息
            if self._state.get("paused") or not cfg.get("enabled"):
                log.debug("自动回复处于暂停/停用状态，跳过入队：%s", display)
                return
            # 该账号被单独暂停时也不入队（其他账号不受影响）
            acc_entry = (self._state.get("accounts") or {}).get(account) or {}
            if acc_entry.get("paused"):
                log.debug("微信账号「%s」已单独暂停，跳过入队：%s", account, display)
                return
            pending = self._pending.get(username)
            if pending is None:
                pending = PendingReply(username=username, created_ts=now,
                                       trigger_ts=now)
                self._pending[username] = pending
            pending.account = account or pending.account
            pending.incoming.append(("friend", text))
            pending.trigger_ts = now
            due = now + random.uniform(min_delay, max_delay)
            pending.due_ts = max(due, now + coalesce)
        log.info("收到好友「%s」的消息：%s", display, text[:80])

    # ==================================================================
    # 内部：生成并发送
    # ==================================================================
    def _process_pending(self) -> None:
        now = time.time()
        dropped: List[str] = []
        with self._lock:
            if self._state.get("paused") or not self.cfg.get("enabled"):
                return
            account_states = self._state.get("accounts") or {}
            due = []
            for username, pending in list(self._pending.items()):
                acc_state = account_states.get(pending.account) or {}
                if acc_state.get("paused"):
                    # 该账号被单独暂停：取消它的待回复，恢复后不再回旧消息
                    dropped.append(username)
                    continue
                if pending.due_ts <= now:
                    due.append((username, pending))
            for username in dropped:
                self._pending.pop(username, None)
            waiting = len(self._pending)
        if dropped:
            log.info("有 %d 条待回复所属的微信账号被单独暂停，已取消", len(dropped))
        log.debug("待回复 %d 条（已到期 %d 条）", waiting, len(due))
        # 不要持锁做网络请求/UI 自动化，否则 GUI 读状态会被卡住
        for username, pending in due:
            if self._stop_event.is_set():
                return
            try:
                self._reply_to(username, pending)
            except Exception as exc:  # noqa: BLE001
                self._set_error("回复失败：%s" % exc)
                log.exception("回复 %s 失败", username)
                with self._lock:
                    self._pending.pop(username, None)
                self._chat_cooldown_until[username] = time.time() + 120

    def _check_reply_allowed(self, username: str, cfg: Dict[str, Any],
                             now: float) -> Optional[str]:
        """返回不允许回复的原因；允许则返回 None。"""
        reply_cfg = cfg.get("reply", {}) or {}
        control = cfg.get("control", {}) or {}
        if username in self._chat_cooldown_until:
            if now < self._chat_cooldown_until[username]:
                return "冷却中"
        # 手动接管
        if control.get("manual_takeover", True):
            minutes = int(control.get("manual_takeover_minutes", 30) or 30)
            takeover_ts = float((self._state.get("takeover") or {}).get(username) or 0)
            if takeover_ts and now - takeover_ts < minutes * 60:
                return "你刚手动回复过，暂时由你接管"
        # 同一好友回复间隔
        interval = float(reply_cfg.get("per_chat_min_interval_seconds", 60.0) or 0)
        last = self._chat_last_reply.get(username, 0.0)
        if last and now - last < interval:
            return "距上次回复不足 %d 秒" % int(interval)
        # 每小时上限
        max_per_hour = int(reply_cfg.get("max_replies_per_hour", 20) or 20)
        recent = [t for t in self._reply_times if now - t < 3600]
        if len(recent) >= max_per_hour:
            return "已达每小时回复上限"
        return None

    def _reply_to(self, username: str, pending: PendingReply) -> None:
        cfg = self.get_config()
        now = time.time()
        reason = self._check_reply_allowed(username, cfg, now)
        if reason:
            log.info("暂不回复该好友（%s）：%s", reason, username)
            self._pending.pop(username, None)
            return

        rt = self._rt_for(pending.account)
        if rt is None or rt.db is None or rt.sender is None:
            log.warning("没有可用的微信账号可用于回复「%s」，已跳过", username)
            self._pending.pop(username, None)
            return
        if not rt.connected:
            log.info("微信账号「%s」未连接，稍后重试回复「%s」", rt.label, username)
            return
        if self.account_paused(rt.account):
            log.info("微信账号「%s」已单独暂停，取消本次自动回复", rt.label)
            self._pending.pop(username, None)
            return

        # 发送前再确认：用户没有在这期间手动发消息
        if self._has_recent_manual_self(rt.db, username, pending.trigger_ts):
            log.info("检测到你刚手动回复了该好友，取消本次自动回复")
            self._pending.pop(username, None)
            return

        display = appconfig.friend_display_name(cfg, username, fallback=username)
        # 同一好友在不同微信账号下备注可能不同，按发送账号重新解析显示名
        try:
            display = rt.db.display_name(username, fallback=display) or display
        except Exception:  # noqa: BLE001
            pass

        # 安全护栏：会话列表按「显示名」定位，重名好友无法安全区分，宁可不回
        try:
            duplicates = rt.db.duplicate_display_names()
        except Exception:  # noqa: BLE001 - 查重失败不应阻断正常回复
            duplicates = {}
        if display in duplicates:
            others = len(duplicates[display]) - 1
            self._set_error(
                "好友「%s」与另外 %d 位好友显示名相同，无法安全定位会话，已跳过自动回复。"
                "请在微信里给他/她设置一个唯一的备注名。" % (display, others))
            log.warning("跳过自动回复：显示名「%s」重名 %d 人（%s）",
                        display, len(duplicates[display]), ",".join(duplicates[display]))
            self._pending.pop(username, None)
            self._chat_cooldown_until[username] = time.time() + 300
            return

        history = rt.db.build_history(username, limit=int(
            (cfg.get("reply", {}) or {}).get("context_messages", 12) or 12))
        incoming = list(pending.incoming)
        # 历史里已包含本次新消息，去掉末尾对应条数避免重复
        if incoming and len(history) >= len(incoming):
            tail_texts = [_norm_text(t) for _r, t in history[-len(incoming):]]
            incoming_texts = [_norm_text(t) for r, t in incoming if r == "friend"]
            if tail_texts and incoming_texts and all(
                    any(a == b for b in incoming_texts) for a in tail_texts):
                history = history[:-len(incoming)]

        log.info("正在为「%s」（账号：%s）生成回复……", display, rt.label)
        try:
            bubbles = self.gen.generate(history, incoming)
        except (LLMError, FilterError) as exc:
            self._set_error(str(exc))
            self._pending.pop(username, None)
            self._chat_cooldown_until[username] = time.time() + 120
            return

        sent_any = False
        for idx, bubble in enumerate(bubbles):
            if idx > 0:
                time.sleep(random.uniform(0.8, 2.0))
            result: SendResult = rt.sender.send_text(
                rt.db, username, display, bubble, cfg)
            if not result.ok:
                self._set_error(result.error or "发送失败")
                try:
                    rt.sender.reset()
                except Exception:  # noqa: BLE001
                    pass
                # 常见原因：会话列表找不到该好友（从未有会话）→ 放弃本次
                self._pending.pop(username, None)
                self._chat_cooldown_until[username] = time.time() + 120
                return
            sent_any = True
            norm = _norm_text(bubble)
            with self._lock:
                self._recent_sent.append((username, norm, time.time()))
            if not result.verified:
                log.warning("消息已发送但数据库未确认（可能延迟入库）：%s", bubble)
            time.sleep(random.uniform(0.3, 0.9))

        if sent_any:
            sticker_sent = self._maybe_send_sticker(
                rt, username, display, cfg, history, incoming, bubbles)
            reply_label = " / ".join(bubbles) + (" / [表情包]" if sticker_sent else "")
            with self._lock:
                self._last_reply_time = time.time()
                self._last_reply_target = display
                self._last_reply_text = reply_label
                self._chat_last_reply[username] = time.time()
                self._reply_times.append(time.time())
                self._pending.pop(username, None)
            log.info("已自动回复「%s」（账号：%s）：%s", display, rt.label,
                     reply_label)

    def _maybe_send_sticker(self, rt, username: str, display: str,
                            cfg: Dict[str, Any],
                            history: List[Tuple[str, str]],
                            incoming: List[Tuple[str, str]],
                            bubbles: List[str]) -> bool:
        """文字回复成功后，视配置和语境从本地「表情包」文件夹补发一张图片；绝不抛异常。"""
        try:
            st_cfg = cfg.get("stickers") or {}
            if not st_cfg.get("enabled", True):
                return False
            chance = float(st_cfg.get("chance", 0.7) or 0)
            if chance <= 0:
                return False
            if not self._sticker_selector.has_candidates():
                log.debug("表情包：本地「表情包」文件夹没有可用图片，跳过")
                return False
            if random.random() >= chance:
                log.debug("表情包：本次随机未命中（概率 %.0f%%）", chance * 100)
                return False
            chosen = self._sticker_selector.select(history, incoming, bubbles)
            if chosen is None:
                return False
            log.info("表情包：为「%s」选中本地图片「%s」（%s），正在发送……",
                     display, chosen.description, chosen.filename)
            result = rt.sender.send_image(
                rt.db, username, display, chosen.path, cfg)
            if result is not None and getattr(result, "ok", False):
                if getattr(result, "verified", False):
                    log.info("表情包：已发送本地图片「%s」（%s）给「%s」",
                             chosen.description, chosen.filename, display)
                else:
                    log.warning("表情包：已发送本地图片「%s」，但数据库未确认入库（%s）",
                                chosen.filename, display)
                return True
            err = getattr(result, "error", "") if result is not None else "无返回"
            log.warning("表情包：发送本地图片「%s」失败（%s），本次仅保留文字回复",
                        chosen.filename, err)
            try:
                rt.sender.reset()
            except Exception:  # noqa: BLE001
                pass
            return False
        except Exception as exc:  # noqa: BLE001 - 表情包失败不影响文字回复
            log.warning("表情包：发送流程异常（%s），本次仅保留文字回复", exc)
            return False

    def _has_recent_manual_self(self, db, username: str,
                                since_ts: float) -> bool:
        try:
            msgs = db.get_messages(username, limit=8)
        except Exception:  # noqa: BLE001
            return False
        try:
            self_username = db.self_username
        except Exception:  # noqa: BLE001
            return False
        for msg in msgs:
            if (msg.get("sender_username") or "") != self_username:
                continue
            try:
                ctime = int(msg.get("create_time") or 0)
            except (TypeError, ValueError):
                ctime = 0
            if ctime < int(since_ts):
                continue
            if self._is_recent_bot_sent(username, msg.get("content") or ""):
                continue
            if message_text(msg) is not None:
                return True
        return False

    # ==================================================================
    # 内部：暂停 / 恢复
    # ==================================================================
    def _resume_check(self) -> None:
        with self._lock:
            if not self._state.get("paused"):
                return
            if (self._state.get("pause_reason") or "") != "stop_phrase":
                return
            minutes = int(self.cfg["control"]["resume_after_minutes"])
            last = float(self._state.get("last_manual_activity") or 0)
            if last and time.time() - last >= minutes * 60:
                self._state["paused"] = False
                self._state["paused_at"] = 0.0
                self._state["pause_reason"] = ""
                self._state["last_manual_activity"] = time.time()
                auto_resumed = True
            else:
                auto_resumed = False
        if auto_resumed:
            log.info("已自动恢复自动回复（%d 分钟无手动消息）", minutes)
            self._persist_state(force=True)

    # ==================================================================
    # 调试辅助
    # ==================================================================
    def pending_summary(self) -> Dict[str, float]:
        with self._lock:
            return {u: p.due_ts for u, p in self._pending.items()}

    def _now_str(self) -> str:
        return datetime.now().strftime("%H:%M:%S")

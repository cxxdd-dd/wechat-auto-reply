# -*- coding: utf-8 -*-
"""微信数据读取（只读解密本机数据库，不修改微信文件、不注入进程）。

封装 vendor/wechatauto/db.py::WeChatDB，提供本插件需要的语义：
- 当前账号信息
- 好友列表（用于白名单勾选）
- 会话列表（轻量轮询，判断哪些会话有新消息）
- 单聊消息读取（文本消息用于 LLM 上下文，系统消息用于识别撤回等）
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

# 微信消息类型 -> 上下文占位文本（非文本消息不触发自动回复）
TYPE_PLACEHOLDERS = {
    "图片": "[图片]",
    "语音": "[语音]",
    "视频": "[视频]",
    "动画表情": "[表情]",
    "位置": "[位置]",
    "文件/链接/卡片": "[链接/文件]",
    "音视频通话": "[通话]",
    "红包": "[红包]",
}


class WeChatDataError(RuntimeError):
    """读取微信数据失败（微信未登录 / 密钥问题 / 数据库被占用等）。"""


def _is_self(msg: Dict[str, Any], self_username: str) -> bool:
    return (msg.get("sender_username") or "") == self_username


def message_text(msg: Dict[str, Any]) -> Optional[str]:
    """文本消息返回纯文本；非文本消息返回 None。"""
    if msg.get("type") != "文本":
        return None
    text = msg.get("content")
    if not isinstance(text, str):
        return None
    return text.strip()


def message_placeholder(msg: Dict[str, Any]) -> str:
    """给非文本消息生成用于 LLM 上下文的占位文本。"""
    mtype = msg.get("type") or "消息"
    if mtype == "文本":
        return message_text(msg) or ""
    return TYPE_PLACEHOLDERS.get(mtype, "[%s]" % mtype)


def format_ts(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return ""


class WeChatData:
    """线程安全的微信数据库只读访问层（一个实例对应一个已登录账号）。"""

    def __init__(self, account: Optional[str] = None,
                 db_dir: Optional[str] = None) -> None:
        # account 为账号目录名（如 wxid_xxx_07a6）；None 时沿旧行为自动挑选。
        # 多开微信时必须显式传 account，否则会按 .db mtime 选错账号。
        self.account: Optional[str] = account
        self.db_dir: Optional[str] = db_dir
        self._lock = threading.RLock()
        self._db = None
        self._self_username = ""
        self._self_nickname = ""
        self._self_wxid = ""
        self._nick_cache: Dict[str, str] = {}
        self._friends_cache: Optional[List[Dict[str, str]]] = None
        self._friends_cache_ts = 0.0
        self._groups_cache: Optional[List[Dict[str, str]]] = None
        self._groups_cache_ts = 0.0

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------
    def _ensure_db(self):
        with self._lock:
            if self._db is not None:
                return self._db
            from wechatauto import WeChatDB  # noqa: WPS433 (vendored, lazy)
            last_err: Optional[Exception] = None
            for attempt in range(2):
                try:
                    db = WeChatDB(db_dir=self.db_dir, account=self.account)
                    info = db.get_self_info()
                    self._db = db
                    self.account = getattr(db, "account", self.account)
                    self._self_username = (info or {}).get("username") or db.wxid
                    self._self_nickname = (info or {}).get("nick_name") or ""
                    self._self_wxid = getattr(db, "wxid", "") or ""
                    log.info("微信数据库已连接：账号=%s(%s) 昵称=%s",
                             self._self_wxid, self.account, self._self_nickname)
                    return db
                except Exception as exc:  # noqa: BLE001 - 统一转成可诊断错误
                    last_err = exc
                    if attempt == 0:
                        time.sleep(1.0)
            raise WeChatDataError("连接微信数据库失败（账号 %s）：%s"
                                  % (self.account or "自动", last_err))

    def reset(self) -> None:
        """丢弃当前数据库句柄（下次调用重新解密），用于错误自愈。"""
        with self._lock:
            self._db = None
            self._nick_cache.clear()
            self._friends_cache = None
            self._friends_cache_ts = 0.0
            self._groups_cache = None
            self._groups_cache_ts = 0.0

    def _call(self, fn, *args, retries: int = 2, **kwargs):
        last_err: Optional[Exception] = None
        for attempt in range(retries + 1):
            try:
                db = self._ensure_db()
                return fn(db, *args, **kwargs)
            except WeChatDataError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                text = str(exc)
                if "数据库无可用密钥" in text:
                    raise WeChatDataError(
                        "读不到微信数据库密钥：请确认微信 4.x 已登录且保持窗口打开，"
                        "并用与微信相同的权限运行本插件（微信以管理员运行时插件也要管理员）。"
                    ) from exc
                log.warning("微信数据读取失败（第 %d 次）：%s", attempt + 1, exc)
                self.reset()
                if attempt < retries:
                    time.sleep(1.0)
        raise WeChatDataError("读取微信数据失败：%s" % (last_err,))

    # ------------------------------------------------------------------
    # 账号 / 好友
    # ------------------------------------------------------------------
    def self_info(self) -> Dict[str, str]:
        self._ensure_db()
        return {"username": self._self_username, "nick_name": self._self_nickname}

    @property
    def self_username(self) -> str:
        self._ensure_db()
        return self._self_username

    @property
    def wxid(self) -> str:
        self._ensure_db()
        return self._self_wxid

    @property
    def self_nickname(self) -> str:
        """本人昵称（未连接时为空字符串，不抛异常）。"""
        with self._lock:
            return self._self_nickname

    def close(self) -> None:
        """释放数据库句柄（插件退出/账号移除时调用）。"""
        with self._lock:
            self._db = None

    def list_friends(self, refresh: bool = False) -> List[Dict[str, str]]:
        """好友列表：local_type=1 且为个人微信号，排除自己和系统账号。"""
        with self._lock:
            now = time.time()
            if (not refresh and self._friends_cache is not None
                    and now - self._friends_cache_ts < 300):
                return list(self._friends_cache)

        def _query(db):
            conn = db._contact_conn()  # vendored 内部方法，只读 contact.db
            if conn is None:
                raise WeChatDataError("无法打开 contact.db")
            try:
                rows = conn.execute(
                    "SELECT username, remark, nick_name, alias, quan_pin FROM contact "
                    "WHERE local_type=1 AND username LIKE 'wxid_%' AND delete_flag=0"
                ).fetchall()
            finally:
                conn.close()
            friends: List[Dict[str, str]] = []
            self_username = self._self_username
            for r in rows:
                username = r["username"] or ""
                if not username or username == self_username:
                    continue
                remark = (r["remark"] or "").strip()
                nick = (r["nick_name"] or "").strip()
                display = remark or nick or username
                friends.append({
                    "username": username,
                    "display_name": display,
                    "remark": remark,
                    "nick_name": nick,
                    "alias": (r["alias"] or "").strip(),
                    "pinyin": (r["quan_pin"] or "").strip(),
                })
            friends.sort(key=lambda x: (x["pinyin"] or x["display_name"]))
            return friends

        friends = self._call(_query)
        with self._lock:
            self._friends_cache = friends
            self._friends_cache_ts = time.time()
        return list(friends)

    def list_groups(self, refresh: bool = False) -> List[Dict[str, str]]:
        """群聊列表：local_type=2 且 username 以 @chatroom 结尾。"""
        with self._lock:
            now = time.time()
            if (not refresh and self._groups_cache is not None
                    and now - self._groups_cache_ts < 300):
                return list(self._groups_cache)

        def _query(db):
            conn = db._contact_conn()  # vendored 内部方法，只读 contact.db
            if conn is None:
                raise WeChatDataError("无法打开 contact.db")
            try:
                rows = conn.execute(
                    "SELECT username, remark, nick_name, quan_pin FROM contact "
                    "WHERE local_type=2 AND username LIKE '%@chatroom' "
                    "AND delete_flag=0"
                ).fetchall()
            finally:
                conn.close()
            groups: List[Dict[str, str]] = []
            for r in rows:
                username = r["username"] or ""
                if not username:
                    continue
                remark = (r["remark"] or "").strip()
                nick = (r["nick_name"] or "").strip()
                display = remark or nick or username
                groups.append({
                    "username": username,
                    "display_name": display,
                    "remark": remark,
                    "nick_name": nick,
                    "pinyin": (r["quan_pin"] or "").strip(),
                })
            groups.sort(key=lambda x: (x["pinyin"] or x["display_name"]))
            return groups

        groups = self._call(_query)
        with self._lock:
            self._groups_cache = groups
            self._groups_cache_ts = time.time()
        return list(groups)

    def duplicate_display_names(self) -> Dict[str, List[str]]:
        """返回重名映射：display_name -> [username, ...]（只包含重名的）。

        微信会话列表按显示名定位，若两个好友显示名相同就无法安全区分，
        此时发送模块不应冒险，否则可能把消息发给另一个人。
        """
        friends = self.list_friends()
        mapping: Dict[str, List[str]] = {}
        for f in friends:
            mapping.setdefault(f["display_name"], []).append(f["username"])
        return {name: users for name, users in mapping.items() if len(users) > 1}

    def display_name(self, username: str, fallback: str = "") -> str:
        """备注优先的显示名（白名单显示名失配时兜底刷新）。"""
        if not username:
            return fallback or username
        with self._lock:
            if username in self._nick_cache:
                return self._nick_cache[username]
        try:
            name = self._call(lambda db, u: db.get_nickname(u), username)
        except Exception:  # noqa: BLE001 - 显示名只是兜底
            name = ""
        name = (name or "").strip()
        if not name or name == username:
            name = fallback or username
        with self._lock:
            self._nick_cache[username] = name
        return name

    # ------------------------------------------------------------------
    # 会话 / 消息
    # ------------------------------------------------------------------
    def get_sessions(self, limit: int = 100) -> List[Dict[str, Any]]:
        return self._call(lambda db, n: db.get_sessions(n), int(limit))

    def get_messages(self, username: str, limit: int = 20,
                     offset: int = 0) -> List[Dict[str, Any]]:
        return self._call(lambda db, u, n, o: db.get_messages(u, limit=n, offset=o),
                          username, int(limit), int(offset))

    def get_new_messages(self, username: str, since_seq: int = 0,
                         limit: int = 100) -> List[Dict[str, Any]]:
        """sort_seq 大于 since_seq 的新消息，按时间升序。"""
        return self._call(lambda db, u, s, n: db.get_new_messages(
            u, since_seq=int(s), limit=int(n)), username, int(since_seq), int(limit))

    def latest_seq(self, username: str) -> int:
        msgs = self.get_messages(username, limit=1)
        if not msgs:
            return 0
        return int(msgs[0].get("sort_seq") or 0)

    def latest_messages(self, username: str, limit: int = 5) -> List[Dict[str, Any]]:
        return self.get_messages(username, limit=limit)

    def build_history(self, username: str, limit: int = 12
                      ) -> List[Tuple[str, str]]:
        """构造 LLM 聊天上下文：[(role, text)]，role 为 'me' / 'friend'。

        自动过滤系统消息；非文本消息用占位文本。
        """
        limit = max(1, int(limit))
        msgs = self.get_messages(username, limit=limit)
        self_username = self.self_username
        out: List[Tuple[str, str]] = []
        for msg in reversed(msgs):  # get_messages 是倒序，翻转成时间升序
            mtype = msg.get("type")
            if mtype == "系统消息":
                continue
            text = message_text(msg)
            if text is None:
                text = message_placeholder(msg)
            if not text:
                continue
            role = "me" if _is_self(msg, self_username) else "friend"
            out.append((role, text))
        return out

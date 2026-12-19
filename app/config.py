# -*- coding: utf-8 -*-
"""配置模型：默认值、加载/保存、校验。

配置以 dict 形式在 GUI / 控制器 / 各模块间传递（便于 tkinter 直接读写），
结构固定如下（版本 1）：

{
  "version": 1,
  "enabled": true,                       # 自动回复总开关（托盘可切换）
  "llm":         {base_url, api_key, model, temperature, max_tokens, timeout},
  "personality": {preset, custom},
  "format":      {max_chars, allow_emoji, max_bubbles, style_hint},
  "forbidden":   {phrases: [str], max_retries},
  "whitelist":   {friends: {wxid: {display_name, remark, nick_name}}},
  "todo":        {enabled, use_llm,
                  groups: {chatroom: {display_name, remark, nick_name}},
                  max_items, keep_days, keywords: [str]},
  "control":     {stop_phrase, resume_after_minutes,
                  manual_takeover, manual_takeover_minutes},
  "reply":       {min_delay_seconds, max_delay_seconds, coalesce_seconds,
                  per_chat_min_interval_seconds, max_replies_per_hour,
                  context_messages, only_text, skip_startup_backlog,
                  test_mode},
  "stickers":    {enabled, chance},      # 自动回复时从本地「表情包」文件夹挑一张图片直接发送
  "wechat":      {use_uia, typing_min_interval, typing_max_interval,
                  restore_window_state},
  "app":         {log_level, start_minimized},
}
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
from typing import Any, Dict, List, Optional

from . import paths

CONFIG_VERSION = 1

PERSONALITY_PRESETS: Dict[str, str] = {
    "温柔体贴": "你很温柔、体贴、有耐心，说话轻声细语，会关心对方的状态，"
               "用词温暖自然，不夸张，不油腻。",
    "高冷寡言": "你性格高冷、话少，回复简短克制，不主动展开话题，"
               "但不会失礼，偶尔有点冷幽默。",
    "幽默风趣": "你性格开朗幽默，喜欢开玩笑、用轻松的语气接梗，"
               "会让聊天氛围变得愉快，但不冒犯别人。",
    "成熟稳重": "你性格成熟稳重，说话有条理、可靠，回答务实，"
               "会给出中肯的建议，不浮夸。",
    "元气活泼": "你元气满满、活泼可爱，语气轻快，喜欢用感叹号，"
               "会主动表达开心，但不过度刷屏。",
    "自定义": "",
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": CONFIG_VERSION,
    "enabled": True,
    "llm": {
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-chat",
        "temperature": 0.8,
        "max_tokens": 300,
        "timeout": 30,
    },
    "personality": {
        "preset": "温柔体贴",
        "custom": "",
    },
    "format": {
        "max_chars": 50,
        "allow_emoji": True,
        "max_bubbles": 1,
        "style_hint": "",
    },
    "forbidden": {
        "phrases": [
            "我是机器人", "我是AI", "我是人工智能",
            "作为一个AI", "语言模型", "AI助手",
        ],
        "max_retries": 1,
    },
    "whitelist": {
        "friends": {},
    },
    "todo": {
        "enabled": True,
        "use_llm": True,
        "groups": {},
        "max_items": 300,
        "keep_days": 30,
        "keywords": [],
    },
    "control": {
        "stop_phrase": "你可以退下了",
        "resume_after_minutes": 30,
        "manual_takeover": True,
        "manual_takeover_minutes": 30,
    },
    "reply": {
        "min_delay_seconds": 2.0,
        "max_delay_seconds": 8.0,
        "coalesce_seconds": 1.5,
        "per_chat_min_interval_seconds": 60.0,
        "max_replies_per_hour": 20,
        "context_messages": 12,
        "only_text": True,
        "skip_startup_backlog": True,
        "test_mode": False,
    },
    "stickers": {
        "enabled": True,
        "chance": 0.7,
    },
    "wechat": {
        "use_uia": True,
        "typing_min_interval": 0.06,
        "typing_max_interval": 0.18,
        "restore_window_state": True,
    },
    "app": {
        "log_level": "INFO",
        "start_minimized": True,
        "theme": "dark",
    },
}


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """把 override 合并进 base 的副本；只合并 dict，保持未知字段。"""
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _as_float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _as_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "是")
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_str(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def normalize_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """合并默认值并做类型/范围校验，返回一份新配置。"""
    cfg = deep_merge(DEFAULT_CONFIG, raw or {})
    cfg["version"] = CONFIG_VERSION
    cfg["enabled"] = _as_bool(cfg.get("enabled"), True)

    llm = cfg["llm"]
    llm["base_url"] = _as_str(llm.get("base_url"), DEFAULT_CONFIG["llm"]["base_url"]).strip() \
        or DEFAULT_CONFIG["llm"]["base_url"]
    llm["api_key"] = _as_str(llm.get("api_key")).strip()
    llm["model"] = _as_str(llm.get("model"), "deepseek-chat").strip() or "deepseek-chat"
    llm["temperature"] = _as_float(llm.get("temperature"), 0.8, 0.0, 2.0)
    llm["max_tokens"] = _as_int(llm.get("max_tokens"), 300, 16, 4000)
    llm["timeout"] = _as_int(llm.get("timeout"), 30, 5, 120)

    per = cfg["personality"]
    preset = _as_str(per.get("preset"), "温柔体贴")
    if preset not in PERSONALITY_PRESETS:
        preset = "自定义"
    per["preset"] = preset
    per["custom"] = _as_str(per.get("custom")).strip()

    fmt = cfg["format"]
    fmt["max_chars"] = _as_int(fmt.get("max_chars"), 50, 1, 2000)
    fmt["allow_emoji"] = _as_bool(fmt.get("allow_emoji"), True)
    fmt["max_bubbles"] = _as_int(fmt.get("max_bubbles"), 1, 1, 6)
    fmt["style_hint"] = _as_str(fmt.get("style_hint")).strip()

    fb = cfg["forbidden"]
    phrases = fb.get("phrases")
    if not isinstance(phrases, list):
        phrases = []
    fb["phrases"] = [str(p).strip() for p in phrases if str(p).strip()]
    fb["max_retries"] = _as_int(fb.get("max_retries"), 1, 0, 5)

    wl = cfg["whitelist"]
    friends = wl.get("friends")
    clean_friends: Dict[str, Dict[str, str]] = {}
    if isinstance(friends, dict):
        for username, info in friends.items():
            username = str(username).strip()
            if not username:
                continue
            info = info if isinstance(info, dict) else {}
            display = _as_str(info.get("display_name")).strip()
            clean_friends[username] = {
                "display_name": display,
                "remark": _as_str(info.get("remark")).strip(),
                "nick_name": _as_str(info.get("nick_name")).strip(),
            }
    elif isinstance(friends, list):  # 兼容旧格式：仅 wxid 列表
        for username in friends:
            username = str(username).strip()
            if username:
                clean_friends[username] = {"display_name": "", "remark": "", "nick_name": ""}
    wl["friends"] = clean_friends

    todo = cfg["todo"]
    groups = todo.get("groups")
    clean_groups: Dict[str, Dict[str, str]] = {}
    if isinstance(groups, dict):
        for username, info in groups.items():
            username = str(username).strip()
            if not username:
                continue
            info = info if isinstance(info, dict) else {}
            display = _as_str(info.get("display_name")).strip()
            clean_groups[username] = {
                "display_name": display,
                "remark": _as_str(info.get("remark")).strip(),
                "nick_name": _as_str(info.get("nick_name")).strip(),
            }
    elif isinstance(groups, list):  # 兼容简写：仅群 username 列表
        for username in groups:
            username = str(username).strip()
            if username:
                clean_groups[username] = {"display_name": "", "remark": "", "nick_name": ""}
    todo["groups"] = clean_groups
    todo["enabled"] = _as_bool(todo.get("enabled"), True)
    todo["use_llm"] = _as_bool(todo.get("use_llm"), True)
    todo["max_items"] = _as_int(todo.get("max_items"), 300, 10, 2000)
    todo["keep_days"] = _as_int(todo.get("keep_days"), 30, 1, 365)
    keywords = todo.get("keywords")
    if not isinstance(keywords, list):
        keywords = []
    todo["keywords"] = [str(k).strip() for k in keywords if str(k).strip()]

    ctl = cfg["control"]
    ctl["stop_phrase"] = _as_str(ctl.get("stop_phrase"), "你可以退下了").strip() or "你可以退下了"
    ctl["resume_after_minutes"] = _as_int(ctl.get("resume_after_minutes"), 30, 1, 1440)
    ctl["manual_takeover"] = _as_bool(ctl.get("manual_takeover"), True)
    ctl["manual_takeover_minutes"] = _as_int(ctl.get("manual_takeover_minutes"), 30, 1, 1440)

    rep = cfg["reply"]
    rep["min_delay_seconds"] = _as_float(rep.get("min_delay_seconds"), 2.0, 0.0, 120.0)
    rep["max_delay_seconds"] = _as_float(rep.get("max_delay_seconds"), 8.0, 0.0, 300.0)
    if rep["max_delay_seconds"] < rep["min_delay_seconds"]:
        rep["max_delay_seconds"] = rep["min_delay_seconds"]
    rep["coalesce_seconds"] = _as_float(rep.get("coalesce_seconds"), 1.5, 0.0, 30.0)
    rep["per_chat_min_interval_seconds"] = _as_float(
        rep.get("per_chat_min_interval_seconds"), 60.0, 0.0, 3600.0)
    rep["max_replies_per_hour"] = _as_int(rep.get("max_replies_per_hour"), 20, 1, 500)
    rep["context_messages"] = _as_int(rep.get("context_messages"), 12, 2, 60)
    rep["only_text"] = _as_bool(rep.get("only_text"), True)
    rep["skip_startup_backlog"] = _as_bool(rep.get("skip_startup_backlog"), True)
    rep["test_mode"] = _as_bool(rep.get("test_mode"), False)

    st = cfg.get("stickers")
    if not isinstance(st, dict):
        st = {}
    cfg["stickers"] = st
    st["enabled"] = _as_bool(st.get("enabled"), True)
    st["chance"] = _as_float(st.get("chance"), 0.7, 0.0, 1.0)

    wx = cfg["wechat"]
    wx["use_uia"] = _as_bool(wx.get("use_uia"), True)
    wx["typing_min_interval"] = _as_float(wx.get("typing_min_interval"), 0.06, 0.01, 2.0)
    wx["typing_max_interval"] = _as_float(wx.get("typing_max_interval"), 0.18, 0.01, 3.0)
    if wx["typing_max_interval"] < wx["typing_min_interval"]:
        wx["typing_max_interval"] = wx["typing_min_interval"]
    wx["restore_window_state"] = _as_bool(wx.get("restore_window_state"), True)

    app = cfg["app"]
    level = _as_str(app.get("log_level"), "INFO").upper()
    app["log_level"] = level if level in ("DEBUG", "INFO", "WARNING", "ERROR") else "INFO"
    app["start_minimized"] = _as_bool(app.get("start_minimized"), True)
    theme = _as_str(app.get("theme"), "dark").lower()
    app["theme"] = theme if theme in ("dark", "light") else "dark"

    return cfg


def load_config() -> Dict[str, Any]:
    """读取 config.json；不存在或损坏时返回默认配置。"""
    raw: Dict[str, Any] = {}
    try:
        if paths.CONFIG_PATH.exists():
            with open(paths.CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                raw = data
    except Exception:
        raw = {}
    return normalize_config(raw)


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """规范化并原子写盘，返回已写入的配置。"""
    cfg = normalize_config(cfg)
    paths.bootstrap()
    tmp_fd, tmp_path = tempfile.mkstemp(prefix="config_", suffix=".json",
                                       dir=str(paths.PROJECT_ROOT))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, str(paths.CONFIG_PATH))
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
    return cfg


# ---------------------------------------------------------------------------
# 便捷访问
# ---------------------------------------------------------------------------
def whitelist_usernames(cfg: Dict[str, Any]) -> List[str]:
    return list((cfg.get("whitelist", {}).get("friends") or {}).keys())


def is_whitelisted(cfg: Dict[str, Any], username: str) -> bool:
    return username in (cfg.get("whitelist", {}).get("friends") or {})


def friend_display_name(cfg: Dict[str, Any], username: str,
                        fallback: str = "") -> str:
    info = (cfg.get("whitelist", {}).get("friends") or {}).get(username) or {}
    return (info.get("display_name") or info.get("remark")
            or info.get("nick_name") or fallback or username)


def set_whitelist_friend(cfg: Dict[str, Any], username: str,
                         display_name: str = "", remark: str = "",
                         nick_name: str = "") -> None:
    cfg.setdefault("whitelist", {}).setdefault("friends", {})[username] = {
        "display_name": display_name or remark or nick_name or "",
        "remark": remark,
        "nick_name": nick_name,
    }


def remove_whitelist_friend(cfg: Dict[str, Any], username: str) -> None:
    (cfg.setdefault("whitelist", {}).setdefault("friends", {})).pop(username, None)


# ---------------------------------------------------------------------------
# 待办：群聊白名单
# ---------------------------------------------------------------------------
def todo_groups(cfg: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """返回待办监听的群聊白名单（chatroom username -> 显示信息）。"""
    return (cfg.get("todo", {}) or {}).get("groups") or {}


def is_todo_group(cfg: Dict[str, Any], username: str) -> bool:
    return username in todo_groups(cfg)


def todo_group_display_name(cfg: Dict[str, Any], username: str,
                            fallback: str = "") -> str:
    info = todo_groups(cfg).get(username) or {}
    return (info.get("display_name") or info.get("remark")
            or info.get("nick_name") or fallback or username)


def set_todo_group(cfg: Dict[str, Any], username: str,
                   display_name: str = "", remark: str = "",
                   nick_name: str = "") -> None:
    cfg.setdefault("todo", {}).setdefault("groups", {})[username] = {
        "display_name": display_name or remark or nick_name or "",
        "remark": remark,
        "nick_name": nick_name,
    }


def remove_todo_group(cfg: Dict[str, Any], username: str) -> None:
    (cfg.setdefault("todo", {}).setdefault("groups", {})).pop(username, None)

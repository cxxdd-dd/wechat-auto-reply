"""待办提取：群聊通知消息 -> 待办清单。

三层：
1. 启发式：本地正则判断一条群消息是否像通知（含时间/地点/通知类关键词），
   并尽量抽出时间、地点文本；
2. 大模型（可选）：只对启发式命中的消息调用，要求返回结构化 JSON；
3. TodoStore：data/todos.json 持久化、去重、完成/删除/清理。

设计为无副作用模块，方便单元测试。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

log = logging.getLogger("app.todo")

# ---------------------------------------------------------------------------
# 启发式规则
# ---------------------------------------------------------------------------

# 时间片段：今天/明天/周X/几月几日/几点/下午X点/9:30 等
_TIME_ATOM = (
    r"(?:"
    r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}[日号]?"
    r"|\d{1,2}[-/月]\d{1,2}[日号]?"
    r"|今天|明天|后天|大后天|今晚|明晚|今早|明早|本周[一二三四五六日天]|下周[一二三四五六日天]|这周[一二三四五六日天]"
    r"|周[一二三四五六日天]|星期[一二三四五六日天]|礼拜[一二三四五六日天]"
    r"|\d{1,2}[:：]\d{2}"
    r"|\d{1,2}\s*[点时](?:\s*\d{1,2}\s*分)?(?:\s*半)?"
    r")"
)
_TIME_RE = re.compile(
    r"(?:(?:今天|明天|后天|大后天|今早|明早|今晚|明晚|本周|下周|这周|周[一二三四五六日天]|星期[一二三四五六日天]|礼拜[一二三四五六日天])"
    r"\s*(?:上午|下午|中午|晚上|早上|凌晨|傍晚)?\s*)?" + _TIME_ATOM +
    r"(?:\s*(?:上午|下午|中午|晚上|早上|凌晨|傍晚))?"
)

# 常见地点线索
_PLACE_HINT_RE = re.compile(
    r"(?:地点|地址|场地|集合地点|集合点|地点在|教室|报告厅|大礼堂|操场|体育馆|体育场|图书馆|食堂|宿舍|会议室|教学楼|实验楼|综合楼|活动中心|学术报告厅|腾讯会议|线上|门口|楼下|广场|公园|咖啡厅|教室)[：:]?"
)
_PLACE_VALUE_RE = re.compile(
    r"(?:地点|地址|场地|集合地点|集合点)[：:]\s*([^\n，。；;！？!?]{2,30})"
)
_AT_PLACE_RE = re.compile(
    r"在\s*([\u4e00-\u9fa5A-Za-z0-9]{2,20}(?:楼|馆|厅|室|场|园|教室|门口|楼下|广场|中心))"
)

_NOTICE_WORDS = (
    "通知", "提醒", "注意", "会议", "开会", "例会", "班会", "活动", "讲座", "报告",
    "报名", "签到", "集合", "安排", "时间", "地点", "截止", "请", "务必", "参加",
    "组织", "线上", "腾讯会议", "考试", "上课", "课程", "培训", "面试", "宣讲",
    "聚会", "聚餐", "见面", "提交", "领取", "统一", "准时", "提前", "变更", "调课",
)

# 明显不是通知的消息（寒暄、表情、投票接龙等）可以用低分直接拒绝，
# 这里主要靠“时间/地点 + 通知词”同时命中来控制误报。

_MAX_TITLE = 60
_MAX_TIME_TEXT = 40
_MAX_PLACE = 40


def _clean_text(raw: str) -> str:
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\u3000]+", " ", text)
    return text.strip()


def _find_time(text: str) -> str:
    m = _TIME_RE.search(text)
    if not m:
        return ""
    frag = m.group(0).strip(" ，。；;、:：")
    return frag[:_MAX_TIME_TEXT]


def _find_place(text: str) -> str:
    m = _PLACE_VALUE_RE.search(text)
    if m:
        return m.group(1).strip(" ，。；;、:：")[:_MAX_PLACE]
    m = _AT_PLACE_RE.search(text)
    if m:
        return m.group(1).strip(" ，。；;、:：")[:_MAX_PLACE]
    m = _PLACE_HINT_RE.search(text)
    if m:
        # 「地点：图书馆三楼」之外，退化为提示词本身所在行的短片段
        start = m.start()
        frag = text[start:start + 20].strip(" ，。；;、:：")
        return frag[:_MAX_PLACE]
    return ""


def _notice_score(text: str) -> int:
    return sum(1 for w in _NOTICE_WORDS if w in text)


def _looks_like_notice(text: str) -> bool:
    """粗略判断是否像通知：至少要有时间/地点线索，并且带通知类词。"""
    if not text or len(text) < 6:
        return False
    has_time = bool(_find_time(text))
    has_place = bool(_find_place(text))
    if not has_time and not has_place:
        return False
    score = _notice_score(text)
    if has_time and has_place:
        return score >= 1
    return score >= 2


def _pick_title(text: str, time_text: str, place: str) -> str:
    """优先取含时间/地点信息的那一行，否则取第一行。"""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if not lines:
        return text[:_MAX_TITLE]
    for ln in lines:
        if (time_text and time_text in ln) or (place and place in ln):
            return ln[:_MAX_TITLE]
    # 去掉常见前缀：@某人、【通知】、[群公告]
    first = lines[0]
    first = re.sub(r"^(@\S+\s*)+", "", first)
    first = re.sub(r"^[【\[]\s*(?:群)?(?:通知|公告|提醒)\s*[】\]]\s*", "", first)
    return (first or lines[0])[:_MAX_TITLE]


def heuristic_extract(text: str, extra_keywords: Optional[List[str]] = None,
                      now: Optional[float] = None) -> Optional[Dict[str, str]]:
    """启发式提取待办；不像通知时返回 None。

    返回 {"title", "time_text", "place"}（字段可能为空字符串）。
    """
    body = _clean_text(text)
    if not body:
        return None
    if extra_keywords:
        # 用户自定义关键词：命中任意一个即可放宽通知词要求
        hit_custom = any(k and k in body for k in extra_keywords)
    else:
        hit_custom = False
    time_text = _find_time(body)
    place = _find_place(body)
    if not time_text and not place:
        return None
    if not hit_custom and not _looks_like_notice(body):
        return None
    title = _pick_title(body, time_text, place)
    if not title:
        return None
    return {
        "title": title,
        "time_text": time_text,
        "place": place,
    }


# ---------------------------------------------------------------------------
# 大模型结构化（可选）
# ---------------------------------------------------------------------------
_LLM_SYSTEM = (
    "你是群聊通知信息提取器。用户会给出一条群聊消息，请判断它是否包含"
    "需要执行的待办事项（例如通知、活动、会议、报名、截止时间、集合安排等，"
    "通常含有时间或地点）。\n"
    "只输出一个 JSON 对象，不要任何解释、不要 Markdown：\n"
    '{"is_todo": true/false, "title": "简短待办标题（不超过40字）", '
    '"time_text": "消息中出现的时间（原样摘录，没有就空字符串）", '
    '"place": "消息中出现的地点/线上方式（原样摘录，没有就空字符串）"}\n'
    "如果消息只是闲聊、寒暄、接龙、投票、表情、广告，is_todo 设为 false。"
)

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.S)


def parse_llm_json(content: str) -> Optional[Dict[str, Any]]:
    """容错解析大模型返回的 JSON（去代码块、截取第一个对象）。"""
    if not content:
        return None
    text = content.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S)
    obj: Any = None
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        m = _JSON_BLOCK_RE.search(text)
        if m:
            try:
                obj = json.loads(m.group(0))
            except (ValueError, TypeError):
                obj = None
    return obj if isinstance(obj, dict) else None


class LLMTodoExtractor:
    """把一条（启发式命中的）群消息交给大模型结构化。失败时返回 None。"""

    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.cfg = cfg
        self.last_error = ""
        self.update_config(cfg)

    def update_config(self, cfg: Dict[str, Any]) -> None:
        self.cfg = cfg

    def extract(self, raw_text: str, chat_name: str = "",
                sender: str = "") -> Optional[Dict[str, str]]:
        from .llm import LLMClient, LLMError

        cfg = self.cfg
        self.last_error = ""
        try:
            client = LLMClient(cfg)
            prompt = ("群聊：%s\n发送者：%s\n消息内容：\n%s"
                      % (chat_name or "未知群聊", sender or "未知", raw_text))
            messages = [
                {"role": "system", "content": _LLM_SYSTEM},
                {"role": "user", "content": prompt},
            ]
            content = client.chat(messages, max_tokens=300)
        except LLMError as exc:
            self.last_error = str(exc)
            log.warning("待办：大模型提取失败：%s", exc)
            return None
        except Exception as exc:  # noqa: BLE001 - 网络/配置异常都不该中断轮询
            self.last_error = str(exc)
            log.warning("待办：大模型提取异常：%s", exc)
            return None
        data = parse_llm_json(content)
        if not data or not data.get("is_todo"):
            return None
        title = str(data.get("title") or "").strip()[:_MAX_TITLE]
        if not title:
            return None
        return {
            "title": title,
            "time_text": str(data.get("time_text") or "").strip()[:_MAX_TIME_TEXT],
            "place": str(data.get("place") or "").strip()[:_MAX_PLACE],
        }


# ---------------------------------------------------------------------------
# 待办存储
# ---------------------------------------------------------------------------
_STATUS_PENDING = "pending"
_STATUS_DONE = "done"


def _content_hash(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8", "replace")).hexdigest()


class TodoStore:
    """data/todos.json 持久化（原子写 + 线程锁 + 去重/清理）。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._items: List[Dict[str, Any]] = []
        self._load()

    # -- 基本读写 -------------------------------------------------------
    def _load(self) -> None:
        with self._lock:
            if not os.path.exists(self.path):
                self._items = []
                return
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError) as exc:
                log.warning("待办：读取 %s 失败（按空清单处理）：%s", self.path, exc)
                self._items = []
                return
            items = data.get("items") if isinstance(data, dict) else data
            if not isinstance(items, list):
                self._items = []
                return
            clean: List[Dict[str, Any]] = []
            for it in items:
                if not isinstance(it, dict) or not it.get("id"):
                    continue
                clean.append({
                    "id": str(it.get("id")),
                    "title": str(it.get("title") or "")[:200],
                    "time_text": str(it.get("time_text") or "")[:100],
                    "place": str(it.get("place") or "")[:100],
                    "chatroom": str(it.get("chatroom") or ""),
                    "chat_name": str(it.get("chat_name") or ""),
                    "sender": str(it.get("sender") or ""),
                    "msg_time": float(it.get("msg_time") or 0),
                    "created_at": float(it.get("created_at") or 0),
                    "status": _STATUS_DONE if it.get("status") == _STATUS_DONE else _STATUS_PENDING,
                    "source": str(it.get("source") or "auto"),
                    "raw_text": str(it.get("raw_text") or "")[:2000],
                })
            self._items = clean

    def _save(self) -> None:
        with self._lock:
            data = {"version": 1, "items": self._items}
            directory = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(directory, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="todos_", suffix=".json", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=1)
                os.replace(tmp, self.path)
            except OSError:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    # -- 查询 -----------------------------------------------------------
    def list(self, include_done: bool = True) -> Dict[str, Any]:
        with self._lock:
            items = [dict(it) for it in self._items
                     if include_done or it["status"] != _STATUS_DONE]
        items.sort(key=lambda x: (_STATUS_DONE if x["status"] == _STATUS_DONE else "",
                                  -float(x.get("created_at") or 0)))
        total = len(self._items)
        pending = sum(1 for it in self._items if it["status"] != _STATUS_DONE)
        return {"items": items, "total": total, "pending": pending}

    def counts(self) -> Dict[str, int]:
        with self._lock:
            total = len(self._items)
            pending = sum(1 for it in self._items if it["status"] != _STATUS_DONE)
        return {"total": total, "pending": pending}

    # -- 新增 -----------------------------------------------------------
    def _dup_auto(self, chatroom: str, raw_text: str, msg_seq: Optional[int]) -> bool:
        h = _content_hash(raw_text)
        for it in self._items:
            if it.get("source") != "auto" and it.get("source") != "llm":
                continue
            if it.get("chatroom") != chatroom:
                continue
            if it.get("raw_text") == raw_text:
                return True
            if msg_seq is not None and it.get("msg_seq") == msg_seq:
                return True
            if _content_hash(str(it.get("raw_text") or "")) == h:
                return True
        return False

    def add_auto(self, chatroom: str, chat_name: str, sender: str,
                 raw_text: str, extracted: Dict[str, str],
                 msg_time: float = 0.0, msg_seq: Optional[int] = None,
                 source: str = "auto") -> Optional[Dict[str, Any]]:
        """新增自动提取的待办；重复返回 None。"""
        raw_text = (raw_text or "").strip()
        if not raw_text:
            return None
        with self._lock:
            if self._dup_auto(chatroom, raw_text, msg_seq):
                return None
            now = time.time()
            item = {
                "id": hashlib.sha1(("%s|%s|%s" % (chatroom, msg_seq, raw_text))
                                   .encode("utf-8", "replace")).hexdigest()[:12],
                "title": (extracted.get("title") or "")[:_MAX_TITLE],
                "time_text": (extracted.get("time_text") or "")[:_MAX_TIME_TEXT],
                "place": (extracted.get("place") or "")[:_MAX_PLACE],
                "chatroom": chatroom,
                "chat_name": chat_name,
                "sender": sender,
                "msg_time": float(msg_time or 0),
                "created_at": now,
                "status": _STATUS_PENDING,
                "source": source if source in ("auto", "llm") else "auto",
                "raw_text": raw_text[:2000],
            }
            if msg_seq is not None:
                item["msg_seq"] = int(msg_seq)
            self._items.append(item)
            self._save()
            return dict(item)

    def add_manual(self, text: str) -> Optional[Dict[str, Any]]:
        title = (text or "").strip()
        if not title:
            return None
        with self._lock:
            item = {
                "id": hashlib.sha1(("%s|%s" % (title, time.time_ns()))
                                   .encode("utf-8", "replace")).hexdigest()[:12],
                "title": title[:_MAX_TITLE],
                "time_text": "",
                "place": "",
                "chatroom": "",
                "chat_name": "手动添加",
                "sender": "",
                "msg_time": 0.0,
                "created_at": time.time(),
                "status": _STATUS_PENDING,
                "source": "manual",
                "raw_text": title[:2000],
            }
            self._items.append(item)
            self._save()
            return dict(item)

    # -- 修改 / 删除 -----------------------------------------------------
    def set_done(self, todo_id: str, done: bool = True) -> bool:
        with self._lock:
            for it in self._items:
                if it["id"] == todo_id:
                    it["status"] = _STATUS_DONE if done else _STATUS_PENDING
                    self._save()
                    return True
        return False

    def delete(self, todo_id: str) -> bool:
        with self._lock:
            before = len(self._items)
            self._items = [it for it in self._items if it["id"] != todo_id]
            if len(self._items) != before:
                self._save()
                return True
        return False

    def clear_done(self) -> int:
        with self._lock:
            before = len(self._items)
            self._items = [it for it in self._items if it["status"] != _STATUS_DONE]
            removed = before - len(self._items)
            if removed:
                self._save()
            return removed

    # -- 清理 -----------------------------------------------------------
    def prune(self, keep_days: int = 30, max_items: int = 300) -> int:
        """删除过旧的已完成项，并把总数压到 max_items 以内。"""
        keep_days = max(1, int(keep_days or 30))
        max_items = max(10, int(max_items or 300))
        cutoff = time.time() - keep_days * 86400.0
        with self._lock:
            before = len(self._items)
            kept = [it for it in self._items
                    if it["status"] != _STATUS_DONE or (it.get("created_at") or 0) >= cutoff]
            if len(kept) > max_items:
                # 优先保留未完成项，其余按创建时间从新到旧
                kept.sort(key=lambda x: (x["status"] == _STATUS_DONE,
                                         -(x.get("created_at") or 0)))
                kept = kept[:max_items]
            removed = before - len(kept)
            if removed:
                self._items = kept
                self._save()
            return removed

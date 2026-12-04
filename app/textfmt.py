# -*- coding: utf-8 -*-
"""回复文本的清洗、格式化、禁语检查。

LLM 的输出不能直接发：需要去掉 Markdown、多余换行、表情（若禁用）、
超长截断，并检查禁语。这里全部是纯函数，方便单元测试。
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any, Dict, Iterable, List, Optional

# 表情符号范围（覆盖常见 emoji / 颜文字符号 / 变体选择符 / ZWJ）
_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"  # 麻将/扑克/表情/交通/补充符号
    "\U00002600-\U000027BF"  # 杂项符号、装饰符号
    "\U0001F1E6-\U0001F1FF"  # 国旗区号
    "\U00002B00-\U00002BFF"  # 杂项箭头符号
    "\U00002190-\U000021FF"  # 箭头
    "\U0000FE00-\U0000FE0F"  # 变体选择符
    "\U0000200D"             # 零宽连接符
    "\U000020E3"             # 组合键帽
    "\U00003030\U0000303D\U00003297\U00003299"  # 〰〽㊗㊙
    "]+",
    flags=re.UNICODE,
)

# Markdown 标记
_MD_PATTERNS = [
    (re.compile(r"```.*?```", re.S), ""),          # 代码块
    (re.compile(r"`([^`]*)`"), r"\1"),             # 行内代码
    (re.compile(r"\*\*([^*]+)\*\*"), r"\1"),       # 粗体
    (re.compile(r"__([^_]+)__"), r"\1"),           # 粗体
    (re.compile(r"\*([^*]+)\*"), r"\1"),           # 斜体
    (re.compile(r"~~([^~]+)~~"), r"\1"),           # 删除线
    (re.compile(r"^\s{0,3}#{1,6}\s*", re.M), ""),  # 标题
    (re.compile(r"^\s*>\s?", re.M), ""),           # 引用
    (re.compile(r"^\s*[-*+]\s+", re.M), ""),       # 列表
    (re.compile(r"^\s*\d+[.、)]\s+", re.M), ""),   # 有序列表
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),  # 链接保留文字
]

# 成对包裹整句的引号/括号
_WRAP_PAIRS = [("“", "”"), ("‘", "’"), ("\"", "\""), ("'", "'"),
               ("「", "」"), ("『", "』"), ("【", "】")]

_SENTENCE_END = "，。！？；、,.!?;~～ "


def emoji_count(text: str) -> int:
    return len(_EMOJI_RE.findall(text or ""))


def strip_emoji(text: str) -> str:
    return _EMOJI_RE.sub("", text or "")


def strip_markdown(text: str) -> str:
    out = text or ""
    for pattern, repl in _MD_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _strip_wrapping_quotes(text: str) -> str:
    s = text.strip()
    for left, right in _WRAP_PAIRS:
        if len(s) >= 2 and s.startswith(left) and s.endswith(right):
            inner = s[len(left):len(s) - len(right)].strip()
            if inner:
                return inner
    return s


def flatten(text: str, sep: str = " ") -> str:
    """把多行压成一行，去掉多余空白。"""
    lines = [ln.strip() for ln in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [ln for ln in lines if ln]
    joined = sep.join(lines)
    return re.sub(r"[ \t\u3000]+", " ", joined).strip()


def clamp_length(text: str, max_chars: int) -> str:
    """按句读边界不超过 max_chars；找不到就硬截断。"""
    max_chars = max(1, int(max_chars))
    text = text or ""
    if len(text) <= max_chars:
        return text
    window = text[:max_chars]
    cut = -1
    for idx in range(len(window) - 1, -1, -1):
        if window[idx] in _SENTENCE_END:
            cut = idx + 1
            break
    if cut >= max(4, max_chars // 3):
        return window[:cut].rstrip("，。！？；、,.!?; ").strip() or window[:max_chars]
    return window.rstrip()


def clean_reply(text: str, cfg: Dict[str, Any]) -> str:
    """清洗 LLM 输出为可直接发送的微信文本（单条）。"""
    fmt = cfg.get("format", {}) or {}
    allow_emoji = bool(fmt.get("allow_emoji", True))
    max_chars = int(fmt.get("max_chars", 120) or 120)

    out = (text or "").strip()
    out = strip_markdown(out)
    out = out.replace("```", "")
    out = flatten(out)
    out = _strip_wrapping_quotes(out)
    # 去掉常见的「我：」「回复：」前缀
    out = re.sub(r"^\s*(我|回复|答|A|assistant)\s*[:：]\s*", "", out,
                 flags=re.IGNORECASE)
    if not allow_emoji:
        out = strip_emoji(out)
        out = re.sub(r"[ \t]{2,}", " ", out).strip()
    # 去掉首尾多余标点/空白
    out = out.strip(" \t\u3000,，;；、")
    return clamp_length(out, max_chars)


def split_bubbles(text: str, cfg: Dict[str, Any]) -> List[str]:
    """按配置把回复拆成 1..max_bubbles 条连续气泡。"""
    fmt = cfg.get("format", {}) or {}
    max_bubbles = max(1, int(fmt.get("max_bubbles", 1) or 1))
    max_chars = int(fmt.get("max_chars", 120) or 120)
    text = (text or "").strip()
    if not text:
        return []
    if max_bubbles == 1:
        one = clamp_length(text, max_chars)
        return [one] if one else []

    # 按句读切分，再贪心装箱
    pieces = re.findall(r"[^，。！？；、,.!?;~～]+[，。！？；、,.!?;~～]?", text)
    pieces = [p.strip() for p in pieces if p and p.strip()]
    if not pieces:
        pieces = [text]
    bubbles: List[str] = []
    current = ""
    for piece in pieces:
        candidate = (current + piece).strip()
        if current and len(candidate) > max_chars:
            bubbles.append(current.strip())
            current = piece
        elif current and len(candidate) > max_chars // 2 and len(bubbles) >= max_bubbles - 1:
            bubbles.append(current.strip())
            current = piece
        else:
            current = candidate
        if len(bubbles) >= max_bubbles:
            break
    if current.strip() and len(bubbles) < max_bubbles:
        bubbles.append(current.strip())
    if len(bubbles) > max_bubbles:
        merged = "".join(bubbles)
        bubbles = bubbles[:max_bubbles - 1] + [clamp_length(merged, max_chars * max_bubbles)]
    return [clamp_length(b, max_chars) for b in bubbles if b.strip()]


def _norm_for_match(text: str) -> str:
    s = (text or "").lower()
    s = re.sub(r"[\s\u3000]+", "", s)
    s = re.sub(r"[，。！？；、,.!?;:~～—\-_*#`\"'“”‘’「」『』【】()（）\[\]]+", "", s)
    return s


def contains_forbidden(text: str, phrases: Iterable[str]) -> Optional[str]:
    """命中禁语返回该禁语，否则返回 None（忽略空白和标点差异）。"""
    norm_text = _norm_for_match(text)
    if not norm_text:
        return None
    for phrase in phrases or []:
        phrase = (phrase or "").strip()
        if not phrase:
            continue
        norm_phrase = _norm_for_match(phrase)
        if norm_phrase and norm_phrase in norm_text:
            return phrase
    return None


def normalize_for_compare(text: str) -> str:
    """输入框回读比较用：去掉空白、占位符（表情对象）等。"""
    s = (text or "").replace("\ufffc", "").replace("\u200b", "")
    return "".join(s.split())


def similarity(a: str, b: str) -> float:
    na, nb = normalize_for_compare(a), normalize_for_compare(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()

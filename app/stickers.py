# -*- coding: utf-8 -*-
"""本地表情包：扫描程序目录下的「表情包」文件夹，按语境让大模型挑一张。

设计要点：
- 表情图片直接来自程序目录的 ``表情包/`` 文件夹，不再读取或操作微信收藏。
  选中后由 sender 把该图片文件通过剪贴板以普通图片消息直接发出去。
- 每张图的意思/标签写在同目录的 ``表情说明.json``；新增图片如果文件名本身
  有意义（例如 ``无语.jpg``）也可直接用文件名，不强制写说明。
- ``enabled: false`` 的图片（或文件名是无意义哈希且没有说明的图片）不参与
  自动挑选；拿不准、模型失败、发送失败都只当“这次不发表情”，不影响文字回复。
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import paths
from .llm import LLMClient

log = logging.getLogger(__name__)

META_FILENAME = "表情说明.json"
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
_HASH_NAME_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_TAG_SPLIT_RE = re.compile(r"[\s_\-+,，、/]+")


@dataclass(frozen=True)
class Sticker:
    """一张本地表情包图片。"""

    path: str
    description: str
    tags: Tuple[str, ...] = ()

    @property
    def filename(self) -> str:
        return os.path.basename(self.path)

    def as_dict(self) -> Dict[str, Any]:
        return {"path": self.path, "description": self.description, "tags": list(self.tags)}


class StickerLibrary:
    """「表情包」文件夹的可用图片集合；按文件名排序，保证候选顺序稳定。"""

    def __init__(self, items: Iterable[Sticker] = (), folder: Optional[str] = None,
                 skipped: Optional[Sequence[str]] = None) -> None:
        self._items: List[Sticker] = list(items)
        self.folder = folder or str(paths.STICKER_DIR)
        self.skipped: Tuple[str, ...] = tuple(skipped or ())

    def __len__(self) -> int:
        return len(self._items)

    def __bool__(self) -> bool:
        return bool(self._items)

    @property
    def items(self) -> List[Sticker]:
        return list(self._items)

    @classmethod
    def _read_meta(cls, meta_path: Path) -> Dict[str, Any]:
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except Exception as exc:  # noqa: BLE001
            log.warning("加载表情说明失败（%s），将只按文件名识别：%s", meta_path, exc)
            return {}
        raw_items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(raw_items, dict):
            if data:
                log.warning("表情说明格式异常（缺少 items 对象）：%s", meta_path)
            return {}
        # Windows 文件名不区分大小写；统一用小写键查表。
        return {str(k).strip().lower(): v for k, v in raw_items.items()}

    @classmethod
    def load(cls, folder: Optional[str] = None,
             meta_path: Optional[str] = None) -> "StickerLibrary":
        """扫描文件夹；不存在/为空时降级为空库（功能静默关闭）。"""
        folder_path = Path(folder) if folder else paths.STICKER_DIR
        if not folder_path.is_dir():
            log.info("表情包文件夹不存在（%s），自动回复不会发表情包", folder_path)
            return cls(folder=str(folder_path))
        meta_file = Path(meta_path) if meta_path else folder_path / META_FILENAME
        meta = cls._read_meta(meta_file)

        items: List[Sticker] = []
        skipped: List[str] = []
        try:
            entries = sorted(folder_path.iterdir(), key=lambda p: p.name.lower())
        except OSError as exc:
            log.warning("读取表情包文件夹失败（%s）：%s", folder_path, exc)
            return cls(folder=str(folder_path))
        for entry in entries:
            try:
                if not entry.is_file():
                    continue
            except OSError:
                continue
            name = entry.name
            if os.path.splitext(name)[1].lower() not in IMAGE_EXTENSIONS:
                continue
            raw = meta.get(name.lower())
            description = ""
            tags: Tuple[str, ...] = ()
            if isinstance(raw, dict):
                if raw.get("enabled") is False:
                    skipped.append(name)
                    continue
                description = str(raw.get("description") or "").strip()
                raw_tags = raw.get("tags") or []
                if isinstance(raw_tags, str):
                    raw_tags = _TAG_SPLIT_RE.split(raw_tags)
                if isinstance(raw_tags, (list, tuple)):
                    tags = tuple(str(t).strip() for t in raw_tags if str(t).strip())
            if not description:
                stem = os.path.splitext(name)[0].strip()
                if not stem or _HASH_NAME_RE.fullmatch(stem):
                    log.warning("表情包「%s」缺少含义说明，自动发送时会跳过它"
                                "（可在 %s 补一条，或把文件名改成能表达意思的词）",
                                name, meta_file.name)
                    skipped.append(name)
                    continue
                description = stem.replace("_", " ").replace("-", " ").strip()
                if not tags:
                    tags = tuple(t for t in _TAG_SPLIT_RE.split(stem) if t)
            try:
                if entry.stat().st_size <= 0:
                    skipped.append(name)
                    continue
            except OSError:
                skipped.append(name)
                continue
            items.append(Sticker(path=str(entry.resolve()), description=description, tags=tags))
        if not items:
            log.warning("表情包文件夹里没有可用图片：%s", folder_path)
        else:
            log.info("已加载本地表情包：%d 张可用%s", len(items),
                     ("，跳过 %d 张（未启用或缺少说明）" % len(skipped)) if skipped else "")
        return cls(items, folder=str(folder_path), skipped=skipped)


def _render_context(history: Sequence[Tuple[str, str]],
                    incoming: Sequence[Tuple[str, str]]) -> List[str]:
    def line(role: str, text: str) -> str:
        who = "我" if role == "me" else "对方"
        return "%s：%s" % (who, str(text or "").replace("\n", " ").strip())

    lines: List[str] = []
    recent_history = list(history or [])[-8:]
    if recent_history:
        lines.append("最近的聊天记录（“我”是用户本人，“对方”是好友）：")
        lines.extend(line(r, t) for r, t in recent_history)
    if incoming:
        lines.append("对方刚发来的消息：")
        lines.extend(line(r, t) for r, t in incoming)
    return lines


def build_sticker_messages(history: Sequence[Tuple[str, str]],
                           incoming: Sequence[Tuple[str, str]],
                           replies: Sequence[str],
                           candidates: Sequence[Sticker]) -> List[Dict[str, str]]:
    """构造给大模型的“是否搭一张表情包、搭哪一张”的消息。候选编号从 1 开始。"""
    system = (
        "你是微信聊天的表情包搭配助手。用户本人正在微信上用文字回复好友，"
        "已经生成好了文字回复。你的任务是判断：是否适合在文字后面再补发一张"
        "表情包图片；如果适合，就从用户「表情包」文件夹的候选图片里选出最贴切的一张。"
        "选中的图片会作为普通图片消息直接发给好友。\n"
        "判断规则：\n"
        "1. 表情包不是必须的；最多一张，拿不准、不合适就不发，宁缺毋滥。\n"
        "2. 适合：轻松日常聊天、玩笑、调侃，或需要表达开心、赞同、感谢、安慰、"
        "撒娇、害羞、期待、好奇、无奈、吐槽等情绪，且表情含义与语境、文字回复"
        "完全一致。\n"
        "3. 不适合：严肃或敏感话题（健康、金钱、工作、考试、感情问题、道歉、"
        "冲突等）、对方明显难过或正在认真求助、纯信息问答、对方在生气或质问、"
        "文字回复本身已经完整且不需要补充情绪。\n"
        "4. 只能从候选编号里选一张；不能编造编号，不能选意思相反或可能冒犯、"
        "尴尬的表情。宁可不用，也不要硬凑。\n"
        "5. 只输出一行 JSON：适合时 {\"pick\": 编号}；不适合或拿不准时 "
        "{\"pick\": null}。不要输出任何其他文字、解释或 Markdown。"
    )
    lines = _render_context(history, incoming)
    lines.append("")
    lines.append("你已经生成并准备发送的文字回复：")
    for reply in replies or ():
        text = str(reply or "").replace("\n", " ").strip()
        if text:
            lines.append("- " + text)
    lines.append("")
    lines.append("候选本地表情包图片（编号 | 图片说明 | 标签）：")
    for idx, sticker in enumerate(candidates, 1):
        tags = "、".join(sticker.tags) if sticker.tags else ""
        lines.append("%d. %s%s" % (
            idx, sticker.description, (" | 标签：" + tags) if tags else ""))
    lines.append("")
    lines.append("请判断是否补发一张表情包图片，并只输出一行 JSON（{\"pick\": 编号} 或 {\"pick\": null}）。")
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(lines)},
    ]


_NULL_TOKENS = {
    "null", "none", "nil", "n/a", "na", "no", "false", "无", "不发送",
    "不选", "跳过", "不用", "不发", "0", "-1", "",
}


def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    stripped = text.strip()
    # 去掉常见的 ```json ... ``` 代码块包裹
    fenced = re.sub(r"^```(?:json)?\s*|\s*```$", "", stripped, flags=re.IGNORECASE | re.DOTALL)
    try:
        value = json.loads(fenced)
        return value if isinstance(value, dict) else None
    except Exception:  # noqa: BLE001
        pass
    for match in re.finditer(r"\{[^{}]*\}", stripped, flags=re.DOTALL):
        try:
            value = json.loads(match.group(0))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(value, dict):
            return value
    return None


def parse_sticker_pick(raw: str, candidates: Sequence[Sticker]) -> Optional[Sticker]:
    """解析模型输出；任何不合规的输出都返回 None（表示这次不发表情）。"""
    if not raw or not candidates:
        return None
    text = str(raw).strip()
    value: Any = None
    obj = _extract_json_object(text)
    if obj is not None:
        for key in ("pick", "index", "choice", "sticker", "id", "编号"):
            if key in obj:
                value = obj[key]
                break
        if value is None:
            return None
    else:
        # 容错：部分模型可能只回一个编号或编号加说明
        m = re.match(r"^(?:#|no\.?\s*)?(\d{1,4})(?!\.\d)(?:\D|$)", text,
                     flags=re.IGNORECASE)
        if not m:
            # 容错：模型直接回了图片文件名/完整路径
            lowered = text.strip().strip('"\'“”').lower()
            for sticker in candidates:
                if lowered in (sticker.filename.lower(), sticker.path.lower()):
                    return sticker
            return None
        value = m.group(1)

    if isinstance(value, bool):
        return None
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip().lower()
        if s in _NULL_TOKENS:
            return None
        m = re.fullmatch(r"(?:#|no\.?\s*)?(\d{1,4})", s, flags=re.IGNORECASE)
        if m:
            idx = int(m.group(1))
        else:
            for sticker in candidates:
                if s in (sticker.filename.lower(), sticker.path.lower()):
                    return sticker
            return None
    elif isinstance(value, int):
        idx = value
    elif isinstance(value, float) and value.is_integer():
        idx = int(value)
    else:
        return None
    if 1 <= idx <= len(candidates):
        return candidates[idx - 1]
    return None


class StickerSelector:
    """让大模型在「表情包」文件夹的候选图片里挑一张；失败时返回 None。"""

    def __init__(self, cfg: Dict[str, Any], library: Optional[StickerLibrary] = None,
                 client: Optional[Any] = None) -> None:
        self.cfg = cfg
        self._library_override = library
        self.library: StickerLibrary = library if library is not None else StickerLibrary.load()
        self._client_override = client
        self._client: Optional[Any] = None

    def update_config(self, cfg: Dict[str, Any]) -> None:
        self.cfg = cfg
        if self._client_override is None:
            self._client = None
        if self._library_override is None:
            self.library = StickerLibrary.load()

    def refresh(self) -> StickerLibrary:
        """重新扫描文件夹；注入的测试库不会被覆盖。"""
        if self._library_override is None:
            self.library = StickerLibrary.load()
        return self.library

    def has_candidates(self) -> bool:
        return bool(self.library)

    def _get_client(self):
        if self._client_override is not None:
            return self._client_override
        if self._client is None:
            self._client = LLMClient(self.cfg)
        return self._client

    def select(self, history: Sequence[Tuple[str, str]],
               incoming: Sequence[Tuple[str, str]],
               replies: Sequence[str]) -> Optional[Sticker]:
        """返回选中的本地图片；文件夹为空、模型说不用或调用失败都返回 None。"""
        self.refresh()
        candidates = self.library.items
        if not candidates:
            log.debug("表情包：文件夹里没有可用的表情图片，跳过")
            return None
        messages = build_sticker_messages(history, incoming, replies, candidates)
        try:
            raw = self._get_client().chat(messages, max_tokens=80)
        except Exception as exc:  # noqa: BLE001 - 挑表情失败不影响文字回复
            log.warning("表情包：让大模型挑选失败，本次只发文字：%s", exc)
            return None
        picked = parse_sticker_pick(raw, candidates)
        if picked is None:
            log.info("表情包：本次不搭配表情（模型输出：%r）", (raw or "")[:120])
            return None
        log.info("表情包：选中「%s」（%s）", picked.description, picked.filename)
        return picked

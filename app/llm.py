# -*- coding: utf-8 -*-
"""大模型接入（OpenAI 兼容接口，默认 DeepSeek 官方 API）。

职责：根据聊天上下文 + 性格设定 + 格式要求 + 禁语，生成一条（或按配置
拆成几条）像真人发的微信回复。所有对模型的调用都在这里，便于统一做
错误处理、重试和禁语过滤。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import config as appconfig
from . import textfmt

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    """大模型调用失败（网络/鉴权/额度/超时等）。"""


class FilterError(RuntimeError):
    """模型输出多次触发禁语，无法得到合格回复。"""


def personality_text(cfg: Dict[str, Any]) -> str:
    """组合性格设定：预设描述 + 自定义补充。"""
    per = cfg.get("personality", {}) or {}
    preset = per.get("preset") or ""
    custom = (per.get("custom") or "").strip()
    preset_text = appconfig.PERSONALITY_PRESETS.get(preset, "")
    if preset == "自定义":
        return custom or "自然、真诚地和对方聊天。"
    parts = [preset_text] if preset_text else []
    if custom and custom != preset_text:
        parts.append(custom)
    return "；".join(parts) or "自然、真诚地和对方聊天。"


def build_system_prompt(cfg: Dict[str, Any]) -> str:
    fmt = cfg.get("format", {}) or {}
    max_chars = int(fmt.get("max_chars", 50) or 50)
    allow_emoji = bool(fmt.get("allow_emoji", True))
    style_hint = (fmt.get("style_hint") or "").strip()
    phrases = [p for p in (cfg.get("forbidden", {}) or {}).get("phrases", []) if p]

    lines = [
        "你正在微信上扮演用户本人（我）回复好友的消息。",
        "最高原则：说话要少、要短，像真人在微信上随手回一句，不写小作文。",
        "硬性要求：",
        "1. 只用第一人称、口语化中文。普通消息只回 1 句话、10~30 个字；"
        "能一句说完绝不说两句。",
        "2. 先直接回应对方，最多再补一句冷吐槽、转折或建议就收尾。"
        "不要长篇讲道理，不要连续打比方，不要举例论证，不要复盘，不要分点、不要分段。",
        "3. 只有对方明确、认真地提出需要解释的问题时，才允许稍微展开，"
        "但整条回复合计也绝不超过 %d 个字。性格设定里的示例篇幅和字数说法"
        "如果和本条冲突，以本条更短的要求为准。" % max_chars,
        "4. 绝不暴露或暗示你是 AI、机器人、程序或助手；不要解释规则；"
        "不要说“作为AI”“我是模型”之类的话。",
        "5. 只输出纯文本：不要 Markdown（不加粗、不列点、不用代码块/标题），"
        "不要加「我：」之类的前缀，不要用引号把整句包起来。",
        "6. 全部气泡加起来的汉字数不得超过 %d 个字；%s" % (
            max_chars,
            "可以使用少量表情符号。" if allow_emoji else "不要使用表情符号（emoji）。",
        ),
        "7. 不要提及“自动回复”“机器人”“模型”等字眼；不要问对方“你是真人吗”。",
        "8. 对方只是打招呼/分享日常时，就自然简短地回应；对方提问时直接回答，"
        "答完就停，不要顺势展开成长篇。",
        "",
        "性格设定：%s" % personality_text(cfg),
    ]
    if style_hint:
        lines.append("对话风格补充：%s" % style_hint)
    if phrases:
        lines.append("禁止出现的词句（一个都不许出现）：%s" % "、".join(phrases))
    return "\n".join(lines)


def build_user_prompt(history: Sequence[Tuple[str, str]],
                      incoming: Sequence[Tuple[str, str]]) -> str:
    """history/incoming: [(role, text)]，role 为 'me' 或 'friend'。"""
    def line(role: str, text: str) -> str:
        who = "我" if role == "me" else "对方"
        return "%s：%s" % (who, text)

    parts: List[str] = []
    if history:
        parts.append("最近聊天记录（“我”是你，“对方”是好友）：")
        parts.extend(line(r, t) for r, t in history)
        parts.append("")
    if incoming:
        parts.append("对方刚发来的消息：")
        parts.extend(line(r, t) for r, t in incoming)
        parts.append("")
    parts.append("请只输出你现在要发的一条微信消息本身，尽量简短（一句话能说清就不说两句），"
                 "不要任何解释、前缀或引号。")
    return "\n".join(parts)


def build_feedback_prompt(phrase: str) -> str:
    return ("你刚才的回复里出现了禁止内容「%s」，这是不允许的。"
            "请换一种说法重新回复，不要出现该内容，也不要解释原因。" % phrase)


class LLMClient:
    """对 openai 客户端的薄封装，便于替换与测试。"""

    def __init__(self, cfg: Dict[str, Any]) -> None:
        llm = cfg.get("llm", {}) or {}
        self.base_url = (llm.get("base_url") or "https://api.deepseek.com/v1").strip()
        self.api_key = (llm.get("api_key") or "").strip()
        self.model = (llm.get("model") or "deepseek-chat").strip()
        self.temperature = float(llm.get("temperature", 0.8) or 0.8)
        self.max_tokens = int(llm.get("max_tokens", 300) or 300)
        self.timeout = int(llm.get("timeout", 30) or 30)
        self._client = None

    def _get_client(self):
        if self._client is not None:
            return self._client
        if not self.api_key:
            raise LLMError("尚未配置 DeepSeek API Key，请在设置中填写后重试")
        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover
            raise LLMError("缺少 openai 依赖，请先安装 requirements.txt") from exc
        try:
            self._client = OpenAI(api_key=self.api_key, base_url=self.base_url,
                                  timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001
            raise LLMError("初始化大模型客户端失败：%s" % exc) from exc
        return self._client

    def chat(self, messages: List[Dict[str, str]],
             max_tokens: Optional[int] = None) -> str:
        client = self._get_client()
        try:
            resp = client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=self.temperature,
                max_tokens=max_tokens or self.max_tokens,
            )
        except Exception as exc:  # noqa: BLE001 - 统一包装成可展示错误
            raise LLMError(_friendly_error(exc)) from exc
        try:
            content = resp.choices[0].message.content or ""
        except (AttributeError, IndexError) as exc:
            raise LLMError("大模型返回格式异常：%s" % exc) from exc
        return content.strip()


def _friendly_error(exc: Exception) -> str:
    text = str(exc)
    low = text.lower()
    if "401" in text or "authentication" in low or "invalid api key" in low:
        return "API Key 无效或已过期（401），请检查设置中的 Key"
    if "402" in text or "insufficient balance" in low or "quota" in low:
        return "账户余额不足或额度受限，请到 DeepSeek 平台充值"
    if "429" in text or "rate limit" in low:
        return "请求过于频繁（429），稍后会自动重试"
    if "timeout" in low or "timed out" in low:
        return "请求大模型超时，请检查网络"
    if "connect" in low or "network" in low or "resolve" in low:
        return "连接大模型服务失败，请检查网络/代理"
    return "大模型调用失败：%s" % text[:200]


class ReplyGenerator:
    """生成一条符合配置要求的回复文本（已清洗、已过禁语检查）。"""

    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.cfg = cfg
        self._client: Optional[LLMClient] = None

    def update_config(self, cfg: Dict[str, Any]) -> None:
        self.cfg = cfg
        self._client = None

    def _get_client(self) -> LLMClient:
        if self._client is None:
            self._client = LLMClient(self.cfg)
        return self._client

    def generate(self, history: Sequence[Tuple[str, str]],
                 incoming: Sequence[Tuple[str, str]]) -> List[str]:
        """返回要发送的 1..max_bubbles 条文本；失败抛 LLMError/FilterError。"""
        system = build_system_prompt(self.cfg)
        user = build_user_prompt(history, incoming)
        messages: List[Dict[str, str]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        phrases = [p for p in (self.cfg.get("forbidden", {}) or {}).get("phrases", []) if p]
        max_retries = int((self.cfg.get("forbidden", {}) or {}).get("max_retries", 1) or 0)
        client = self._get_client()

        draft = ""
        for attempt in range(max_retries + 1):
            raw = client.chat(messages)
            draft = textfmt.clean_reply(raw, self.cfg)
            if not draft:
                raise LLMError("大模型返回了空内容")
            hit = textfmt.contains_forbidden(draft, phrases)
            if hit is None:
                bubbles = textfmt.split_bubbles(draft, self.cfg)
                if not bubbles:
                    raise LLMError("清洗后回复为空")
                log.info("LLM 回复：%r", " / ".join(bubbles))
                return bubbles
            log.warning("回复命中禁语「%s」，重试（%d/%d）", hit, attempt + 1, max_retries)
            if attempt >= max_retries:
                break
            messages = messages + [
                {"role": "assistant", "content": draft},
                {"role": "user", "content": build_feedback_prompt(hit)},
            ]
        raise FilterError("模型回复多次命中禁语，已放弃本次回复")


def test_connection(cfg: Dict[str, Any]) -> Tuple[bool, str]:
    """测试大模型连通性，供 GUI「测试连接」按钮使用。"""
    try:
        client = LLMClient(cfg)
        reply = client.chat(
            [{"role": "user", "content": "请只回复四个字：连接成功"}],
            max_tokens=16,
        )
        return True, "连接成功，模型回复：%s" % (reply or "(空)")[:60]
    except LLMError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, "连接失败：%s" % exc

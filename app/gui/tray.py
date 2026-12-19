# -*- coding: utf-8 -*-
"""系统托盘图标（pystray + Pillow）。

对外只有一个入口：

    handle = start_tray(status_provider, action_sink, on_stopped=None)
    ...
    handle.stop()

约定（见 docs/GUI_SPEC.md）：
    - status_provider() -> dict       与 controller.get_status() 返回结构相同
    - action_sink(action: str)        在托盘线程里被调用；界面主线程通过队列轮询处理
                                      action ∈ {"show", "toggle", "check", "quit"}
                                      （"check" 用于菜单里的「立即检查」，是对契约的补充）
    - on_stopped()                    托盘线程退出（正常停止或异常）时回调，可能来自托盘线程

实现要点：
    - 托盘图标在主线程之外的后台 daemon 线程中运行（tkinter 占用主线程）。
    - 菜单文字和图标颜色每 2 秒根据最新状态刷新；刷新在 pystray 的 setup 线程里完成。
    - .stop() 先置停止标记再调 icon.stop()，保证 setup 线程能立刻返回、不阻塞退出。
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Dict, Optional

from PIL import Image, ImageDraw

from .pause_view import (
    PAUSE_KIND_ALL_ACCOUNTS,
    accounts_paused_count,
    connected_accounts,
    is_effectively_paused,
    pause_kind,
)

try:  # pystray 属于可选运行依赖：导入失败时界面仍可启动，只是没有托盘
    import pystray
except Exception as _exc:  # pragma: no cover - 正常情况下不会走到
    pystray = None  # type: ignore[assignment]
    _PYSTRAY_IMPORT_ERROR: Optional[BaseException] = _exc
else:
    _PYSTRAY_IMPORT_ERROR = None

LOG = logging.getLogger(__name__)

ICON_NAME = "wechat-auto-reply"
ICON_TITLE = "微信自动回复"
REFRESH_SECONDS = 2.0

# 与深色主题一致的点缀色：运行=绿色、暂停=主题橙、未启用=灰
COLOR_RUNNING = "#3DDC84"
COLOR_PAUSED = "#FF7A1A"
COLOR_DISABLED = "#5A6370"

_STATE_COLORS = {
    "running": COLOR_RUNNING,
    "paused": COLOR_PAUSED,
    "disabled": COLOR_DISABLED,
}

_IMAGE_CACHE: Dict[tuple, Image.Image] = {}
_IMAGE_LOCK = threading.Lock()


def _status_state(status: Any) -> str:
    """根据状态字典判断托盘图标应该用哪种颜色。"""
    if not isinstance(status, dict):
        return "disabled"
    kind = pause_kind(status)
    # 全局暂停优先（与旧行为一致：即使同时被停用也显示暂停色）
    if kind == "global":
        return "paused"
    if not status.get("enabled", True):
        return "disabled"
    if not status.get("running", False):
        return "disabled"
    # 后台线程在跑、没有全局暂停，但所有已连接账号都被单独暂停：
    # 实际不会回复任何消息，托盘不能再亮「运行中」绿灯。
    if kind == PAUSE_KIND_ALL_ACCOUNTS:
        return "paused"
    if status.get("wechat_ok") is False:
        return "disabled"
    return "running"


def _tooltip_for(status: Any) -> str:
    status = status if isinstance(status, dict) else {}
    state = _status_state(status)
    kind = pause_kind(status)
    if state == "paused" and kind == PAUSE_KIND_ALL_ACCOUNTS:
        label = "已暂停（全部账号单独暂停）"
    else:
        label = {"running": "运行中", "paused": "已暂停", "disabled": "未启用"}.get(state, "未启用")
    parts = ["{} · {}".format(ICON_TITLE, label)]
    if status.get("wechat_ok"):
        nickname = str(status.get("self_nickname") or "").strip()
        parts.append("微信已连接" + ("（{}）".format(nickname) if nickname else ""))
    else:
        parts.append("微信未连接")
    # 有账号被单独暂停时（含全部暂停），优先在提示里列出各账号状态，
    # 避免「运行中」掩盖跳过原因；放在白名单/待回复之前，防止长昵称把状态挤出长度上限。
    connected = connected_accounts(status)
    paused_count = accounts_paused_count(status)
    if paused_count > 0 and connected:
        pieces = []
        for item in connected[:4]:
            name = str(item.get("nickname") or item.get("label") or item.get("account") or "").strip()
            if name:
                pieces.append("{}已暂停".format(name) if item.get("paused") else "{}运行中".format(name))
        if pieces:
            parts.append("、".join(pieces))
    try:
        whitelist_count = int(status.get("whitelist_count") or 0)
    except (TypeError, ValueError):
        whitelist_count = 0
    try:
        pending_count = int(status.get("pending_count") or 0)
    except (TypeError, ValueError):
        pending_count = 0
    parts.append("白名单 {} 位".format(whitelist_count))
    parts.append("待回复 {}".format(pending_count))
    return " | ".join(parts)[:120]


def _draw_icon(state: str = "running", size: int = 64) -> Image.Image:
    """用 PIL 现画托盘图标：圆角方块 + 白色聊天气泡 + 三个小点。"""
    scale = 8
    big = max(16, int(size) * scale)
    color = _STATE_COLORS.get(state, COLOR_DISABLED)
    image = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    pad = max(2, int(big * 0.04))
    draw.rounded_rectangle(
        (pad, pad, big - pad, big - pad),
        radius=int(big * 0.24),
        fill=color,
    )

    # 白色聊天气泡
    bx0, by0 = int(big * 0.17), int(big * 0.22)
    bx1, by1 = int(big * 0.83), int(big * 0.64)
    draw.rounded_rectangle(
        (bx0, by0, bx1, by1),
        radius=int(big * 0.12),
        fill="white",
    )
    # 气泡左下角的小尾巴
    tail = [
        (int(big * 0.27), by1 - int(big * 0.03)),
        (int(big * 0.27), int(big * 0.80)),
        (int(big * 0.45), by1 - int(big * 0.02)),
    ]
    draw.polygon(tail, fill="white")

    # 气泡里三个点（用状态色）
    dot_radius = max(2, int(big * 0.045))
    center_y = (by0 + by1) // 2
    for factor in (0.33, 0.50, 0.67):
        center_x = int(big * factor)
        draw.ellipse(
            (
                center_x - dot_radius,
                center_y - dot_radius,
                center_x + dot_radius,
                center_y + dot_radius,
            ),
            fill=color,
        )

    return image.resize((int(size), int(size)), Image.Resampling.LANCZOS)


def icon_image(state: str = "running", size: int = 64) -> Image.Image:
    """返回缓存过的图标图片（同一状态/尺寸只画一次）。"""
    key = (state, int(size))
    with _IMAGE_LOCK:
        image = _IMAGE_CACHE.get(key)
        if image is None:
            image = _draw_icon(state, size)
            _IMAGE_CACHE[key] = image
        return image


class TrayHandle:
    """托盘句柄：封装 pystray.Icon 及后台线程的生命周期。"""

    def __init__(
        self,
        status_provider: Callable[[], dict],
        action_sink: Callable[[str], None],
        on_stopped: Optional[Callable[[], None]] = None,
    ) -> None:
        self._status_provider = status_provider
        self._action_sink = action_sink
        self._on_stopped = on_stopped
        self._stop_event = threading.Event()
        self._icon: Optional[Any] = None
        self._thread: Optional[threading.Thread] = None
        self._started = False
        self._last_state: Optional[str] = None
        self._last_tooltip: Optional[str] = None

    # ------------------------------------------------------------------ 生命周期
    @property
    def icon(self) -> Any:
        """底层 pystray.Icon（可能为 None）。"""
        return self._icon

    @property
    def running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def start(self) -> "TrayHandle":
        if self._started:
            return self
        if pystray is None:
            raise RuntimeError("pystray 不可用：{}".format(_PYSTRAY_IMPORT_ERROR))
        self._started = True
        self._thread = threading.Thread(target=self._run, name="tray-icon", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 8.0) -> None:
        """停止托盘图标并等待后台线程退出（可重复调用）。"""
        self._stop_event.set()
        icon = self._icon
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                LOG.debug("停止托盘图标时出错", exc_info=True)
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    # ------------------------------------------------------------------ 托盘线程
    def _run(self) -> None:
        try:
            icon = pystray.Icon(
                ICON_NAME,
                icon_image("running"),
                ICON_TITLE,
                self._build_menu(),
            )
            self._icon = icon
            icon.run(setup=self._setup)
        except Exception:
            LOG.exception("托盘图标运行失败")
        finally:
            self._icon = None
            self._notify_stopped()

    def _setup(self, icon: Any) -> None:
        # pystray 的 setup 回调运行在它自己创建的 setup 线程里
        try:
            icon.visible = True
        except Exception:
            LOG.exception("显示托盘图标失败")
        self._refresh()
        if self._stop_event.is_set():
            try:
                icon.stop()
            except Exception:
                LOG.debug("停止托盘图标时出错", exc_info=True)
            return
        while not self._stop_event.wait(REFRESH_SECONDS):
            self._refresh()

    def _refresh(self) -> None:
        icon = self._icon
        if icon is None:
            return
        status = self._status()
        state = _status_state(status)
        if state != self._last_state:
            try:
                icon.icon = icon_image(state)
                self._last_state = state
            except Exception:
                LOG.debug("更新托盘图标颜色失败", exc_info=True)
        tooltip = _tooltip_for(status)
        if tooltip != self._last_tooltip:
            try:
                icon.title = tooltip
                self._last_tooltip = tooltip
            except Exception:
                LOG.debug("更新托盘提示文字失败", exc_info=True)
        try:
            icon.update_menu()
        except Exception:
            LOG.debug("更新托盘菜单失败", exc_info=True)

    def _status(self) -> dict:
        try:
            status = self._status_provider()
        except Exception:
            LOG.debug("读取状态失败", exc_info=True)
            return {}
        return status if isinstance(status, dict) else {}

    # ------------------------------------------------------------------ 菜单
    def _build_menu(self) -> Any:
        return pystray.Menu(
            pystray.MenuItem("打开设置", self._on_show, default=True),
            pystray.MenuItem(self._toggle_text, self._on_toggle),
            pystray.MenuItem("立即检查", self._on_check),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", self._on_quit),
        )

    def _toggle_text(self, item: Any = None) -> str:
        # 全局暂停或「全部账号单独暂停」都视为有效暂停，菜单提供一键恢复。
        if is_effectively_paused(self._status()):
            return "恢复自动回复"
        return "暂停自动回复"

    def _on_show(self, icon: Any = None) -> None:
        self._sink("show")

    def _on_toggle(self, icon: Any = None) -> None:
        self._sink("toggle")

    def _on_check(self, icon: Any = None) -> None:
        self._sink("check")

    def _on_quit(self, icon: Any = None) -> None:
        self._sink("quit")

    def _sink(self, action: str) -> None:
        try:
            self._action_sink(action)
        except Exception:
            LOG.exception("托盘动作回调失败：%s", action)

    def _notify_stopped(self) -> None:
        callback = self._on_stopped
        if callback is None:
            return
        try:
            callback()
        except Exception:
            LOG.exception("托盘停止回调失败")


def start_tray(
    status_provider: Callable[[], dict],
    action_sink: Callable[[str], None],
    on_stopped: Optional[Callable[[], None]] = None,
) -> TrayHandle:
    """创建并启动托盘图标，立即返回句柄（图标在后台线程中运行）。"""
    return TrayHandle(status_provider, action_sink, on_stopped).start()

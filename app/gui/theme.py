# -*- coding: utf-8 -*-
"""苹果风主题（深色 / 浅色可切换）与图形化交互控件。

设计目标（Apple 设计语言）：
- 深色模式（iOS 深色）：纯黑底 #000000 + #1C1C1E/#2C2C2E 三级层次，系统强调色；
- 浅色模式（iOS 浅色）：白底 #F2F2F7 + #FFFFFF/#E5E5EA 卡片层次，同样的系统色；
- 圆角卡片、克制留白、1px 细描边；
- 交互按钮图形化：IconButton 纯图标按钮（带 tooltip）、ToggleSwitch 苹果开关、
  SegmentedControl 分段控件、SmoothButton 渐变文字按钮；
- 支持运行时主题切换：switch_theme(root, mode) 或 toggle_theme(root)。

配色通过 :data:`PALETTES`（两套 dict）与动态函数 :func:`C` 访问，避免控件创建时
把颜色写死，从而支持热切换。

主要暴露给 app.gui.settings_window 使用：
    apply_theme(root, family, mode="dark") -> ttk.Style
    switch_theme(root, mode=None) -> str    # 返回切换后的 mode
    C(key) / C_hex(key)                    # 动态取当前主题颜色
    IconButton / SmoothButton / ToggleSwitch / SegmentedControl
    make_card / polish_tk_widgets / enhance_tree / repaint_tree_rows
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any, Callable, Dict, Optional, Tuple

# ---------------------------------------------------------------------------
# 调色板：深色 / 浅色 两套
# ---------------------------------------------------------------------------
PALETTES: Dict[str, Dict[str, str]] = {
    "dark": {
        "BG": "#000000",          # 窗口底色
        "BG_ELEV": "#1C1C1E",     # 抬升表面（卡片/次级面板）
        "PANEL": "#2C2C2E",       # 内嵌面板 / 按钮底
        "FIELD": "#1C1C1E",       # 输入框 / 树表 / 日志底
        "FIELD_HI": "#3A3A3C",
        "BORDER": "#2C2C2E",
        "BORDER_HI": "#48484A",
        "TEXT": "#F2F2F7",
        "DIM": "#AEAEB2",
        "MUTED": "#8E8E93",
        "FAINT": "#636366",
        "SEPARATOR": "#38383A",
        "ACCENT": "#0A84FF",
        "ACCENT_HI": "#409CFF",
        "ACCENT_LO": "#0066CC",
        "ACCENT_DIM": "#18314B",
        "ON_ACCENT": "#FFFFFF",
        "SUCCESS": "#30D158",
        "WARN": "#FF9F0A",
        "ERROR": "#FF453A",
        "DANGER": "#FF453A",
        "DISABLED": "#636366",
        "LINK": "#0A84FF",
        "LOG_BG": "#000000",
        "LOG_FG": "#C7C7CC",
        "TREE_BG": "#1C1C1E",
        "TREE_ODD": "#1C1C1E",
        "TREE_HOVER": "#2C2C2E",
        "TREE_SEL_BG": "#18314B",
        "TREE_SEL_FG": "#FFFFFF",
        "ICON_BG": "#1C1C1E",
        "ICON_BG_HOVER": "#2C2C2E",
        "ICON_BG_PRESS": "#3A3A3C",
        "ICON_BORDER": "#3A3A3C",
        "TOOLTIP_BG": "#3A3A3C",
        "TOOLTIP_FG": "#FFFFFF",
        "STATUS_BAR_BG": "#1C1C1E",
        "SWITCH_OFF": "#48484A",
        "TAB_ACTIVE_BG": "#1C1C1E",
    },
    "light": {
        "BG": "#F2F2F7",
        "BG_ELEV": "#FFFFFF",
        "PANEL": "#FFFFFF",
        "FIELD": "#FFFFFF",
        "FIELD_HI": "#E5E5EA",
        "BORDER": "#E5E5EA",
        "BORDER_HI": "#C7C7CC",
        "TEXT": "#1C1C1E",
        "DIM": "#3A3A3C",
        "MUTED": "#6E6E73",
        "FAINT": "#8E8E93",
        "SEPARATOR": "#E5E5EA",
        "ACCENT": "#0A84FF",
        "ACCENT_HI": "#409CFF",
        "ACCENT_LO": "#0066CC",
        "ACCENT_DIM": "#E6F3FF",
        "ON_ACCENT": "#FFFFFF",
        "SUCCESS": "#34C759",
        "WARN": "#FF9500",
        "ERROR": "#FF3B30",
        "DANGER": "#FF3B30",
        "DISABLED": "#8E8E93",
        "LINK": "#0A84FF",
        "LOG_BG": "#FFFFFF",
        "LOG_FG": "#3A3A3C",
        "TREE_BG": "#FFFFFF",
        "TREE_ODD": "#FFFFFF",
        "TREE_HOVER": "#E5E5EA",
        "TREE_SEL_BG": "#E6F3FF",
        "TREE_SEL_FG": "#1C1C1E",
        "ICON_BG": "#FFFFFF",
        "ICON_BG_HOVER": "#E5E5EA",
        "ICON_BG_PRESS": "#D1D1D6",
        "ICON_BORDER": "#E5E5EA",
        "TOOLTIP_BG": "#3A3A3C",
        "TOOLTIP_FG": "#FFFFFF",
        "STATUS_BAR_BG": "#FFFFFF",
        "SWITCH_OFF": "#C7C7CC",
        "TAB_ACTIVE_BG": "#FFFFFF",
    },
}

# 当前主题模式（由 apply_theme / switch_theme 维护）
_CURRENT_MODE: str = "dark"


def current_mode() -> str:
    return _CURRENT_MODE


def C(key: str) -> str:
    """动态取当前主题的某个颜色（字符串）。"""
    palette = PALETTES.get(_CURRENT_MODE, PALETTES["dark"])
    return palette.get(key, PALETTES["dark"].get(key, "#000000"))


# 兼容旧的模块级常量访问（如 ui_theme.PANEL / ui_theme.BG / ui_theme.ACCENT ...）。
# 通过模块 __getattr__ 动态返回当前主题色，保证主题切换后取值即时更新。
_COMPAT_KEYS = set(PALETTES["dark"].keys()) | {
    "BG", "BG_ELEV", "PANEL", "FIELD", "FIELD_HI", "BORDER", "BORDER_HI",
    "TEXT", "DIM", "MUTED", "FAINT", "SEPARATOR",
    "ACCENT", "ACCENT_HI", "ACCENT_LO", "ACCENT_DIM", "ON_ACCENT",
    "SUCCESS", "WARN", "ERROR", "DANGER", "DISABLED", "LINK",
    "LOG_BG", "LOG_FG", "TREE_BG", "TREE_ODD", "TREE_HOVER",
    "TREE_SEL_BG", "TREE_SEL_FG", "ICON_BG", "ICON_BG_HOVER",
    "ICON_BG_PRESS", "ICON_BORDER", "TOOLTIP_BG", "TOOLTIP_FG",
    "STATUS_BAR_BG", "SWITCH_OFF", "TAB_ACTIVE_BG",
}


def __getattr__(name: str) -> str:  # noqa: N807
    if name in _COMPAT_KEYS:
        return C(name)
    raise AttributeError("module 'theme' has no attribute {!r}".format(name))


# ---------------------------------------------------------------------------
# 颜色工具
# ---------------------------------------------------------------------------
def _hex_to_rgb(value: str) -> Tuple[int, int, int]:
    value = value.lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) == 8:
        return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _rgb_to_hex(rgb: Tuple[float, float, float]) -> str:
    r, g, b = (max(0, min(255, int(round(c)))) for c in rgb)
    return "#{:02X}{:02X}{:02X}".format(r, g, b)


def _mix(color_a: str, color_b: str, ratio: float) -> str:
    ratio = 0.0 if ratio < 0 else (1.0 if ratio > 1 else ratio)
    a = _hex_to_rgb(color_a)
    b = _hex_to_rgb(color_b)
    return _rgb_to_hex(tuple(a[i] + (b[i] - a[i]) * ratio for i in range(3)))


def _ease_out(ratio: float) -> float:
    return 1.0 - (1.0 - ratio) ** 3


# ---------------------------------------------------------------------------
# ttk 主题应用
# ---------------------------------------------------------------------------
def _apply_style(style: ttk.Style, root: tk.Misc, family: str) -> None:
    """根据当前 _CURRENT_MODE 应用整套 ttk 样式。"""
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    BG = C("BG")
    BG_ELEV = C("BG_ELEV")
    PANEL = C("PANEL")
    FIELD = C("FIELD")
    FIELD_HI = C("FIELD_HI")
    BORDER = C("BORDER")
    BORDER_HI = C("BORDER_HI")
    TEXT = C("TEXT")
    DIM = C("DIM")
    MUTED = C("MUTED")
    DISABLED = C("DISABLED")
    ACCENT = C("ACCENT")
    ACCENT_DIM = C("ACCENT_DIM")
    TREE_BG = C("TREE_BG")
    TREE_SEL_BG = C("TREE_SEL_BG")
    TREE_SEL_FG = C("TREE_SEL_FG")

    base_font = (family, 9)
    bold_font = (family, 9, "bold")

    try:
        root.configure(background=BG)
    except tk.TclError:
        pass

    style.configure(".", background=BG, foreground=TEXT, fieldbackground=FIELD,
                    font=base_font, borderwidth=0, focuscolor=BG)
    style.configure("TFrame", background=BG)
    style.configure("TLabel", background=BG, foreground=TEXT)
    style.configure("Muted.TLabel", background=BG, foreground=MUTED)

    style.configure(
        "TLabelframe",
        background=BG,
        bordercolor=BORDER,
        borderwidth=1,
        relief="solid",
        padding=(14, 10),
        lightcolor=BG,
        darkcolor=BG,
    )
    style.configure(
        "TLabelframe.Label",
        background=BG,
        foreground=DIM,
        font=bold_font,
        padding=(2, 0, 8, 4),
    )

    style.configure(
        "TButton",
        background=PANEL,
        foreground=TEXT,
        bordercolor=BORDER,
        lightcolor=PANEL,
        darkcolor=PANEL,
        focuscolor=BG,
        relief="flat",
        padding=(12, 5),
        font=base_font,
    )
    style.map(
        "TButton",
        background=[("disabled", PANEL)],
        foreground=[("disabled", DISABLED)],
        bordercolor=[("disabled", BORDER)],
    )

    for name in ("TEntry", "TSpinbox"):
        style.configure(
            name,
            fieldbackground=FIELD,
            foreground=TEXT,
            background=FIELD,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            insertcolor=ACCENT,
            arrowcolor=DIM,
            padding=(8, 5),
        )
        style.map(
            name,
            bordercolor=[("focus", ACCENT)],
            lightcolor=[("focus", ACCENT)],
            darkcolor=[("focus", ACCENT)],
            foreground=[("disabled", MUTED)],
        )
    style.configure(
        "TCombobox",
        fieldbackground=FIELD,
        foreground=TEXT,
        background=FIELD,
        bordercolor=BORDER,
        lightcolor=BORDER,
        darkcolor=BORDER,
        arrowcolor=DIM,
        padding=(8, 5),
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", FIELD)],
        foreground=[("readonly", TEXT)],
        bordercolor=[("focus", ACCENT)],
    )
    try:
        root.option_add("*TCombobox*Listbox.background", FIELD)
        root.option_add("*TCombobox*Listbox.foreground", TEXT)
        root.option_add("*TCombobox*Listbox.selectBackground", ACCENT_DIM)
        root.option_add("*TCombobox*Listbox.selectForeground", TREE_SEL_FG)
        root.option_add("*TCombobox*Listbox.font", base_font)
    except tk.TclError:
        pass

    for name in ("TCheckbutton", "TRadiobutton"):
        style.configure(
            name,
            background=BG,
            foreground=TEXT,
            indicatorbackground=FIELD,
            indicatorforeground=ACCENT,
            indicatorcolor=BORDER_HI,
            indicatormargin=(0, 0, 7, 0),
            focuscolor=BG,
            padding=(2, 3),
        )
        style.map(
            name,
            background=[("active", BG)],
            foreground=[("disabled", MUTED)],
            indicatorbackground=[("selected", FIELD), ("active", FIELD_HI)],
            indicatorforeground=[("selected", ACCENT), ("disabled", DISABLED)],
            indicatorcolor=[("selected", ACCENT), ("active", ACCENT)],
        )

    style.configure(
        "TNotebook",
        background=BG,
        borderwidth=0,
        bordercolor=BG,
        lightcolor=BG,
        darkcolor=BG,
        tabmargins=(6, 6, 6, 0),
    )
    style.configure(
        "TNotebook.Tab",
        background=BG,
        foreground=MUTED,
        bordercolor=BG,
        lightcolor=BG,
        darkcolor=BG,
        padding=(16, 8),
        font=base_font,
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", C("TAB_ACTIVE_BG")), ("active", C("FIELD_HI"))],
        foreground=[("selected", ACCENT), ("active", TEXT)],
        bordercolor=[("selected", C("TAB_ACTIVE_BG"))],
        lightcolor=[("selected", C("TAB_ACTIVE_BG"))],
        darkcolor=[("selected", C("TAB_ACTIVE_BG"))],
    )

    style.configure(
        "Treeview",
        background=TREE_BG,
        fieldbackground=TREE_BG,
        foreground=TEXT,
        bordercolor=BORDER,
        lightcolor=BORDER,
        darkcolor=BORDER,
        rowheight=28,
        font=base_font,
        relief="flat",
    )
    style.map(
        "Treeview",
        background=[("selected", TREE_SEL_BG)],
        foreground=[("selected", TREE_SEL_FG)],
    )
    style.configure(
        "Treeview.Heading",
        background=C("PANEL"),
        foreground=DIM,
        bordercolor=BORDER,
        lightcolor=C("PANEL"),
        darkcolor=C("PANEL"),
        relief="flat",
        padding=(8, 7),
        font=bold_font,
    )
    style.map(
        "Treeview.Heading",
        background=[("active", C("FIELD_HI"))],
        foreground=[("active", TEXT)],
    )

    for orient in ("Vertical", "Horizontal"):
        style.configure(
            orient + ".TScrollbar",
            background=C("BORDER_HI"),
            troughcolor=FIELD,
            bordercolor=FIELD,
            arrowcolor=MUTED,
            lightcolor=C("BORDER_HI"),
            darkcolor=C("BORDER_HI"),
            gripcount=0,
            arrowsize=10,
            width=10,
        )
        style.map(
            orient + ".TScrollbar",
            background=[("active", C("BORDER_HI")), ("pressed", ACCENT)],
        )

    style.configure("TLabel", background=BG, foreground=TEXT, font=base_font)


def apply_theme(root: tk.Misc, family: str = "Segoe UI", mode: str = "dark") -> ttk.Style:
    """应用指定主题（dark / light），返回 Style 实例。"""
    global _CURRENT_MODE
    if mode in PALETTES:
        _CURRENT_MODE = mode
    style = ttk.Style(root)
    _apply_style(style, root, family)
    return style


# 兼容旧名
apply_dark_theme = apply_theme


def switch_theme(root: tk.Misc, mode: Optional[str] = None, family: str = "Segoe UI") -> str:
    """运行时切换主题。mode 为 None 时在 dark/light 间来回切换。返回切换后的 mode。

    会重新应用 ttk 样式并重染所有 tk 原生控件（通过 polish_tk_widgets）与
    各 SmoothButton / IconButton / ToggleSwitch 实例（它们通过动态函数取色，
    调用各自的 refresh 方法即可跟随新主题）。
    """
    global _CURRENT_MODE
    if mode in PALETTES:
        _CURRENT_MODE = mode
    else:
        _CURRENT_MODE = "light" if _CURRENT_MODE == "dark" else "dark"

    style = ttk.Style(root)
    _apply_style(style, root, family)

    # 重染 tk 原生控件（force=True 全量重染，覆盖显式设置的背景/前景色）
    polish_tk_widgets(root, force=True)

    # 刷新所有图形化控件实例
    _refresh_all_instances(root)
    return _CURRENT_MODE


def _refresh_all_instances(root: tk.Misc) -> None:
    """遍历控件树，让 SmoothButton / IconButton / ToggleSwitch 重取主题色。"""
    try:
        stack = [root]
    except Exception:
        return
    while stack:
        widget = stack.pop()
        try:
            children = widget.winfo_children()
        except tk.TclError:
            continue
        stack.extend(children)
        refresh = getattr(widget, "_refresh_theme", None)
        if callable(refresh):
            try:
                refresh()
            except tk.TclError:
                continue


# ---------------------------------------------------------------------------
# 图形化图标（Unicode 符号模拟 SF Symbols）
# ---------------------------------------------------------------------------
_ICONS: Dict[str, str] = {
    "pause": "⏸",
    "play": "▶",
    "stop": "■",
    "power": "⏻",
    "refresh": "⟳",
    "check": "✓",
    "bolt": "⚡",
    "search": "🔍",
    "plus": "＋",
    "minus": "－",
    "arrow_right": "→",
    "arrow_left": "←",
    "trash": "🗑",
    "edit": "✎",
    "folder": "📁",
    "doc": "📄",
    "logout": "✕",
    "done": "✔",
    "undo": "↺",
    "add": "＋",
    "cog": "⚙",
    "eye": "👁",
    "sun": "☀",
    "moon": "☾",
}


def icon_symbol(name: str) -> str:
    return _ICONS.get(name, name)


# ---------------------------------------------------------------------------
# 按钮配色（按 kind，动态取主题色）
# ---------------------------------------------------------------------------
def _kind_colors(kind: str) -> Dict[str, str]:
    """根据 kind 返回当前主题下的一整套按钮颜色。"""
    ACCENT = C("ACCENT")
    ACCENT_HI = C("ACCENT_HI")
    ACCENT_LO = C("ACCENT_LO")
    ON_ACCENT = C("ON_ACCENT")
    BG_ELEV = C("BG_ELEV")
    FIELD_HI = C("FIELD_HI")
    DISABLED = C("DISABLED")
    BORDER_HI = C("BORDER_HI")
    SUCCESS = C("SUCCESS")
    WARN = C("WARN")
    DANGER = C("DANGER")
    ICON_BG = C("ICON_BG")
    ICON_BG_HOVER = C("ICON_BG_HOVER")
    ICON_BG_PRESS = C("ICON_BG_PRESS")
    ICON_BORDER = C("ICON_BORDER")
    is_dark = _CURRENT_MODE == "dark"

    common = {
        "accent": {
            "bg": ACCENT, "fg": ON_ACCENT,
            "hover_bg": ACCENT_HI, "hover_fg": ON_ACCENT,
            "press_bg": ACCENT_LO, "press_fg": ON_ACCENT,
            "disabled_bg": FIELD_HI, "disabled_fg": DISABLED, "border": ACCENT,
        },
        "green": {
            "bg": SUCCESS, "fg": "#FFFFFF",
            "hover_bg": _mix(SUCCESS, "#FFFFFF", 0.18), "hover_fg": "#FFFFFF",
            "press_bg": _mix(SUCCESS, "#000000", 0.15), "press_fg": "#FFFFFF",
            "disabled_bg": FIELD_HI, "disabled_fg": DISABLED, "border": SUCCESS,
        },
        "warn": {
            "bg": BG_ELEV, "fg": WARN,
            "hover_bg": FIELD_HI, "hover_fg": WARN,
            "press_bg": _mix(BG_ELEV, WARN, 0.2), "press_fg": WARN,
            "disabled_bg": BG_ELEV, "disabled_fg": DISABLED,
            "border": _mix(WARN, "#000000" if is_dark else "#FFFFFF", 0.5),
        },
        "danger": {
            "bg": BG_ELEV, "fg": DANGER,
            "hover_bg": FIELD_HI, "hover_fg": DANGER,
            "press_bg": _mix(BG_ELEV, DANGER, 0.2), "press_fg": DANGER,
            "disabled_bg": BG_ELEV, "disabled_fg": DISABLED,
            "border": _mix(DANGER, "#000000" if is_dark else "#FFFFFF", 0.5),
        },
        "ghost": {
            "bg": BG_ELEV, "fg": C("TEXT"),
            "hover_bg": FIELD_HI, "hover_fg": C("TEXT"),
            "press_bg": ICON_BG_PRESS, "press_fg": C("TEXT"),
            "disabled_bg": BG_ELEV, "disabled_fg": DISABLED, "border": BORDER_HI,
        },
        "toolbar": {
            "bg": C("STATUS_BAR_BG"), "fg": C("TEXT"),
            "hover_bg": FIELD_HI, "hover_fg": C("TEXT"),
            "press_bg": ICON_BG_PRESS, "press_fg": C("TEXT"),
            "disabled_bg": C("STATUS_BAR_BG"), "disabled_fg": DISABLED, "border": ICON_BORDER,
        },
        "toolbar_warn": {
            "bg": C("STATUS_BAR_BG"), "fg": WARN,
            "hover_bg": FIELD_HI, "hover_fg": WARN,
            "press_bg": ICON_BG_PRESS, "press_fg": WARN,
            "disabled_bg": C("STATUS_BAR_BG"), "disabled_fg": DISABLED, "border": ICON_BORDER,
        },
        "toolbar_green": {
            "bg": C("STATUS_BAR_BG"), "fg": SUCCESS,
            "hover_bg": FIELD_HI, "hover_fg": SUCCESS,
            "press_bg": ICON_BG_PRESS, "press_fg": SUCCESS,
            "disabled_bg": C("STATUS_BAR_BG"), "disabled_fg": DISABLED, "border": ICON_BORDER,
        },
    }
    return common.get(kind, common["ghost"])


_KIND_HINTS = (
    ("accent", ("保存", "应用", "恢复自动回复", "启用自动回复", "启用待办", "恢复")),
    ("green", ("标记完成", "完成")),
    ("warn", ("暂停", "停用", "清空", "重新载入")),
    ("danger", ("退出", "删除", "清除")),
)


def _guess_kind(text: str) -> str:
    text = (text or "").strip()
    for kind, words in _KIND_HINTS:
        if any(word in text for word in words):
            return kind
    return "ghost"


def _animate_colors(
    widget: tk.Widget,
    from_bg: str,
    to_bg: str,
    from_fg: str,
    to_fg: str,
    steps: int = 7,
    interval: int = 13,
) -> None:
    if from_bg == to_bg and from_fg == to_fg:
        return
    state = getattr(widget, "_wx_fade_state", None)
    if state is None:
        state = {"job": None, "tick": 0}
        widget._wx_fade_state = state  # type: ignore[attr-defined]
    job = state.get("job")
    if job:
        try:
            widget.after_cancel(job)
        except (tk.TclError, ValueError):
            pass
    state["tick"] = int(state.get("tick", 0)) + 1
    my_tick = state["tick"]

    def _step(index: int) -> None:
        if not widget.winfo_exists() or state.get("tick") != my_tick:
            return
        ratio = _ease_out(index / float(steps))
        try:
            widget.configure(
                background=_mix(from_bg, to_bg, ratio),
                foreground=_mix(from_fg, to_fg, ratio),
                activebackground=_mix(from_bg, to_bg, ratio),
            )
        except tk.TclError:
            return
        if index < steps:
            state["job"] = widget.after(interval, _step, index + 1)
        else:
            state["job"] = None

    _step(1)


class SmoothButton(tk.Button):
    """带颜色渐变悬停/按下反馈的按钮（支持主题热切换）。

    kind: accent / green / warn / danger / ghost / toolbar / toolbar_warn / toolbar_green
    """

    def __init__(
        self,
        master: Any,
        text: str = "",
        command: Optional[Callable[[], Any]] = None,
        kind: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        self._kind = kind or _guess_kind(text)
        self._colors = _kind_colors(self._kind)
        self._hovered = False
        self._pressed = False
        self._font = kwargs.pop("font", None)
        self._padx = kwargs.pop("padx", 16)
        self._pady = kwargs.pop("pady", 6)
        colors = self._colors
        options: Dict[str, Any] = dict(
            text=text,
            command=command,
            background=colors["bg"],
            foreground=colors["fg"],
            activebackground=colors["hover_bg"],
            activeforeground=colors["hover_fg"],
            disabledforeground=colors["disabled_fg"],
            relief="flat",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=colors["border"],
            highlightcolor=C("ACCENT"),
            cursor="hand2",
            padx=self._padx,
            pady=self._pady,
            takefocus=True,
        )
        if self._font is not None:
            options["font"] = self._font
        options.update(kwargs)
        super().__init__(master, **options)
        self.bind("<Enter>", self._on_enter, add="+")
        self.bind("<Leave>", self._on_leave, add="+")
        self.bind("<ButtonPress-1>", self._on_press, add="+")
        self.bind("<ButtonRelease-1>", self._on_release, add="+")

    def _is_disabled(self) -> bool:
        try:
            return str(self.cget("state")) == "disabled"
        except tk.TclError:
            return True

    def _bg(self) -> str:
        colors = self._colors
        if self._is_disabled():
            return colors["disabled_bg"]
        if self._pressed:
            return colors["press_bg"]
        if self._hovered:
            return colors["hover_bg"]
        return colors["bg"]

    def _fg(self) -> str:
        colors = self._colors
        if self._is_disabled():
            return colors["disabled_fg"]
        if self._pressed:
            return colors["press_fg"]
        if self._hovered:
            return colors["hover_fg"]
        return colors["fg"]

    def _apply(self, animate: bool = True) -> None:
        target_bg, target_fg = self._bg(), self._fg()
        if not animate:
            try:
                self.configure(background=target_bg, foreground=target_fg)
            except tk.TclError:
                pass
            return
        try:
            current_bg = str(self.cget("background"))
            current_fg = str(self.cget("foreground"))
        except tk.TclError:
            return
        _animate_colors(self, current_bg, target_bg, current_fg, target_fg)

    def _refresh_theme(self) -> None:
        self._colors = _kind_colors(self._kind)
        self._apply(animate=False)

    def _on_enter(self, _event: Any = None) -> None:
        self._hovered = True
        if not self._is_disabled():
            self._apply()

    def _on_leave(self, _event: Any = None) -> None:
        self._hovered = False
        self._pressed = False
        self._apply()

    def _on_press(self, _event: Any = None) -> None:
        self._pressed = True
        self._apply()

    def _on_release(self, _event: Any = None) -> None:
        self._pressed = False
        self._apply()

    def configure(self, cnf: Any = None, **kwargs: Any) -> Any:  # noqa: D401
        result = super().configure(cnf, **kwargs)
        if cnf is None and "state" in kwargs:
            self._apply(animate=False)
        return result

    config = configure


class IconButton(tk.Button):
    """纯图标按钮：圆形/胶囊底 + 符号图标 + tooltip（支持主题热切换）。

    兼容 tk.Button 的 invoke()/configure()/cget()/state。
    text 属性保留为 tooltip 文本（供测试断言），显示的是图标符号。

    参数:
        symbol: 图标键（见 _ICONS），或直接传字符/短串。
        tooltip: 悬停提示文字（同时作为按钮 text）。
        kind: accent / green / warn / danger / ghost / toolbar 等。
        size: 按钮边长（默认 34）。
    """

    def __init__(
        self,
        master: Any,
        symbol: str,
        tooltip: str = "",
        command: Optional[Callable[[], Any]] = None,
        kind: str = "ghost",
        size: int = 34,
        **kwargs: Any,
    ) -> None:
        self._tooltip = tooltip
        self._symbol = icon_symbol(symbol)
        self._label = tooltip or symbol
        self._size = int(size)
        self._kind = kind
        self._colors = _kind_colors(kind)
        self._hovered = False
        self._pressed = False
        self._tip_win: Optional[tk.Toplevel] = None
        self._tip_job: Optional[str] = None

        font = kwargs.pop("font", None)
        if font is None:
            font = ("Segoe UI Symbol", max(12, int(self._size * 0.44)))
        self._icon_font = font

        colors = self._colors
        options: Dict[str, Any] = dict(
            text=self._symbol,
            command=command,
            background=colors["bg"],
            foreground=colors["fg"],
            activebackground=colors["hover_bg"],
            activeforeground=colors["hover_fg"],
            disabledforeground=colors["disabled_fg"],
            relief="flat",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=colors["border"],
            highlightcolor=C("ACCENT"),
            cursor="hand2",
            padx=0,
            pady=0,
            takefocus=True,
            width=int(self._size * 0.14),
            font=self._icon_font,
        )
        options.update(kwargs)
        super().__init__(master, **options)

        self.bind("<Enter>", self._on_enter, add="+")
        self.bind("<Leave>", self._on_leave, add="+")
        self.bind("<ButtonPress-1>", self._on_press, add="+")
        self.bind("<ButtonRelease-1>", self._on_release, add="+")

    def _show_tip(self) -> None:
        if not self._tooltip:
            return
        try:
            self._tip_win = tk.Toplevel(self)
            self._tip_win.withdraw()
            self._tip_win.overrideredirect(True)
            self._tip_win.attributes("-topmost", True)
            label = tk.Label(
                self._tip_win,
                text=self._tooltip,
                background=C("TOOLTIP_BG"),
                foreground=C("TOOLTIP_FG"),
                font=("Segoe UI", 9),
                padx=9,
                pady=4,
            )
            label.pack()
            self._tip_win.update_idletasks()
            x = self.winfo_rootx() + self.winfo_width() // 2 - self._tip_win.winfo_width() // 2
            y = self.winfo_rooty() + self.winfo_height() + 6
            self._tip_win.geometry("+{}+{}".format(x, y))
            self._tip_win.deiconify()
        except Exception:  # noqa: BLE001
            self._tip_win = None

    def _hide_tip(self) -> None:
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except tk.TclError:
                pass
            self._tip_win = None
        if self._tip_job is not None:
            try:
                self.after_cancel(self._tip_job)
            except (tk.TclError, ValueError):
                pass
            self._tip_job = None

    def _is_disabled(self) -> bool:
        try:
            return str(self.cget("state")) == "disabled"
        except tk.TclError:
            return True

    def _apply(self, animate: bool = True) -> None:
        colors = self._colors
        if self._is_disabled():
            target_bg, target_fg = colors["disabled_bg"], colors["disabled_fg"]
        elif self._pressed:
            target_bg, target_fg = colors["press_bg"], colors["press_fg"]
        elif self._hovered:
            target_bg, target_fg = colors["hover_bg"], colors["hover_fg"]
        else:
            target_bg, target_fg = colors["bg"], colors["fg"]
        try:
            self.configure(background=target_bg, foreground=target_fg,
                           activebackground=target_bg, activeforeground=target_fg)
        except tk.TclError:
            pass

    def _refresh_theme(self) -> None:
        self._colors = _kind_colors(self._kind)
        self._apply(animate=False)

    def _on_enter(self, _event: Any = None) -> None:
        self._hovered = True
        if not self._is_disabled():
            self._apply()
            try:
                self._tip_job = self.after(450, self._show_tip)
            except tk.TclError:
                pass

    def _on_leave(self, _event: Any = None) -> None:
        self._hovered = False
        self._pressed = False
        self._apply()
        self._hide_tip()

    def _on_press(self, _event: Any = None) -> None:
        self._pressed = True
        self._hide_tip()
        self._apply()

    def _on_release(self, _event: Any = None) -> None:
        self._pressed = False
        self._apply()

    def configure(self, cnf: Any = None, **kwargs: Any) -> Any:  # noqa: D401
        result = super().configure(cnf, **kwargs)
        if cnf is None and "state" in kwargs:
            self._apply()
        return result

    config = configure

    def set_symbol(self, symbol: str) -> None:
        self._symbol = icon_symbol(symbol)
        try:
            self.configure(text=self._symbol)
        except tk.TclError:
            pass

    def set_tooltip(self, tooltip: str) -> None:
        self._tooltip = tooltip
        self._label = tooltip or self._symbol

    def set_label(self, label: str) -> None:
        """设置业务标签（同时作为 tooltip 与 cget("text") 的返回值）。"""
        self._label = label
        if not self._tooltip:
            self._tooltip = label

    def cget(self, key: str) -> Any:
        # text 返回业务标签（供测试断言 / 可访问性），实际渲染的是图标符号。
        if key == "text":
            return self._label
        return super().cget(key)


def smooth_tk_button(button: tk.Button, kind: str = "accent") -> tk.Button:
    colors = _kind_colors(kind)
    try:
        button.configure(
            background=colors["bg"],
            foreground=colors["fg"],
            activebackground=colors["hover_bg"],
            activeforeground=colors["hover_fg"],
            highlightbackground=colors["border"],
            highlightcolor=C("ACCENT"),
            highlightthickness=1,
            relief="flat",
            borderwidth=0,
            cursor="hand2",
        )
    except tk.TclError:
        return button
    state = {"hovered": False, "pressed": False, "job": None}

    def _apply(animate: bool = True) -> None:
        if str(button.cget("state")) == "disabled":
            target_bg = colors["disabled_bg"]
            target_fg = colors["disabled_fg"]
        elif state["pressed"]:
            target_bg = colors["press_bg"]
            target_fg = colors["press_fg"]
        elif state["hovered"]:
            target_bg = colors["hover_bg"]
            target_fg = colors["hover_fg"]
        else:
            target_bg = colors["bg"]
            target_fg = colors["fg"]
        if not animate:
            try:
                button.configure(background=target_bg, foreground=target_fg)
            except tk.TclError:
                pass
            return
        try:
            _animate_colors(
                button,
                str(button.cget("background")),
                target_bg,
                str(button.cget("foreground")),
                target_fg,
            )
        except tk.TclError:
            pass

    button.bind("<Enter>", lambda e: (state.__setitem__("hovered", True), _apply()), add="+")
    button.bind("<Leave>", lambda e: (state.__setitem__("hovered", False), _apply()), add="+")
    button.bind("<ButtonPress-1>", lambda e: (state.__setitem__("pressed", True), _apply()), add="+")
    button.bind("<ButtonRelease-1>", lambda e: (state.__setitem__("pressed", False), _apply()), add="+")
    return button


# ---------------------------------------------------------------------------
# 苹果开关（ToggleSwitch）
# ---------------------------------------------------------------------------
class ToggleSwitch(tk.Canvas):
    """iOS 风格开关（支持主题热切换）。

    兼容测试接口：invoke() / cget("state") / configure(state=...) / variable 绑定。
    """

    _W = 46
    _H = 26
    _PAD = 3

    def __init__(
        self,
        master: Any,
        variable: Optional[tk.BooleanVar] = None,
        command: Optional[Callable[[], None]] = None,
        text: str = "",
        font: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        height = int(kwargs.pop("height", self._H))
        width = int(kwargs.pop("width", self._W))
        self._variable = variable
        self._command = command
        self._label_text = text
        self._label_font = font or ("Segoe UI", 9)
        self._on = bool(variable.get()) if variable is not None else False
        self._state = "normal"
        self._width = width
        self._height = height
        self._r = (height - 2 * self._PAD) // 2

        super().__init__(
            master,
            width=width,
            height=height,
            background=C("BG"),
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._track = self.create_rounded_rect(
            self._PAD, self._PAD,
            width - self._PAD, height - self._PAD,
            radius=(height - 2 * self._PAD) // 2,
            fill=C("SUCCESS") if self._on else C("SWITCH_OFF"),
            outline="",
        )
        cx_on = width - self._PAD - self._r
        cx_off = self._PAD + self._r
        cx = cx_on if self._on else cx_off
        self._knob = self.create_oval(
            cx - self._r, height // 2 - self._r,
            cx + self._r, height // 2 + self._r,
            fill="#FFFFFF", outline="",
        )
        self.bind("<Button-1>", self._on_click, add="+")

        if variable is not None:
            try:
                variable.trace_add("write", self._on_var_changed)
            except tk.TclError:
                pass

    def create_rounded_rect(self, x1, y1, x2, y2, radius, **kwargs):  # type: ignore[no-untyped-def]
        points = [
            x1 + radius, y1,
            x2 - radius, y1,
            x2, y1,
            x2, y1 + radius,
            x2, y2 - radius,
            x2, y2,
            x2 - radius, y2,
            x1 + radius, y2,
            x1, y2,
            x1, y2 - radius,
            x1, y1 + radius,
            x1, y1,
        ]
        return self.create_polygon(points, smooth=True, **kwargs)

    def _on_var_changed(self, *_args: Any) -> None:
        if self._variable is None:
            return
        new_on = bool(self._variable.get())
        if new_on == self._on:
            return
        self._on = new_on
        self._repaint()

    def _repaint(self) -> None:
        track = C("SUCCESS") if self._on else C("SWITCH_OFF")
        if self._state == "disabled":
            track = C("FAINT")
        self.itemconfigure(self._track, fill=track)
        w = self._width
        h = self._height
        cx_on = w - self._PAD - self._r
        cx_off = self._PAD + self._r
        cx = cx_on if self._on else cx_off
        self.coords(
            self._knob,
            cx - self._r, h // 2 - self._r,
            cx + self._r, h // 2 + self._r,
        )

    def _refresh_theme(self) -> None:
        try:
            self.configure(background=C("BG"))
        except tk.TclError:
            pass
        self._repaint()

    def _on_click(self, _event: Any = None) -> None:
        if self._state == "disabled":
            return
        self._on = not self._on
        if self._variable is not None:
            try:
                self._variable.set(self._on)
            except tk.TclError:
                pass
        self._repaint()
        if self._command is not None:
            try:
                self._command()
            except Exception:
                pass

    def invoke(self) -> None:
        self._on_click()

    def get(self) -> bool:
        return self._on

    def set(self, value: bool) -> None:
        self._on = bool(value)
        self._repaint()

    def configure(self, cnf: Any = None, **kwargs: Any) -> Any:  # noqa: D401
        if "state" in kwargs:
            self._state = "disabled" if kwargs["state"] == "disabled" else "normal"
            kwargs = dict(kwargs)
            kwargs["state"] = "disabled" if kwargs["state"] == "disabled" else "normal"
            try:
                result = super().configure(cnf, **kwargs)
            except tk.TclError:
                result = None
            self._repaint()
            return result
        return super().configure(cnf, **kwargs)

    config = configure

    def cget(self, key: str) -> Any:
        if key == "state":
            return self._state
        return super().cget(key)


# ---------------------------------------------------------------------------
# 分段控件（SegmentedControl）
# ---------------------------------------------------------------------------
class SegmentedControl(tk.Frame):
    """iOS 分段控件（支持主题热切换）。"""

    def __init__(
        self,
        master: Any,
        values: Any,
        command: Optional[Callable[[str], None]] = None,
        variable: Optional[tk.StringVar] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(master, background=C("BG"), **kwargs)
        self._values = list(values)
        self._command = command
        self._variable = variable
        self._buttons: Dict[str, tk.Button] = {}
        self._current: Optional[str] = None

        self._container = tk.Frame(self, background=C("PANEL"))
        self._container.pack(expand=True, fill="both")
        for value in self._values:
            btn = tk.Button(
                self._container,
                text=value,
                relief="flat",
                borderwidth=0,
                highlightthickness=0,
                background=C("PANEL"),
                foreground=C("DIM"),
                activebackground=C("PANEL"),
                activeforeground=C("TEXT"),
                cursor="hand2",
                padx=12,
                pady=4,
                command=lambda v=value: self.set(v),
            )
            btn.pack(side="left")
            self._buttons[value] = btn

        if variable is not None:
            try:
                variable.trace_add("write", self._on_var_changed)
            except tk.TclError:
                pass
            if variable.get():
                self.set(variable.get(), notify=False)

    def _on_var_changed(self, *_args: Any) -> None:
        if self._variable is None:
            return
        value = self._variable.get()
        if value and value != self._current:
            self.set(value, notify=False)

    def _refresh_theme(self) -> None:
        try:
            self.configure(background=C("BG"))
            self._container.configure(background=C("PANEL"))
        except tk.TclError:
            pass
        self._restyle()

    def _restyle(self) -> None:
        for v, btn in self._buttons.items():
            if v == self._current:
                btn.configure(
                    background=C("BG_ELEV"), foreground=C("TEXT"),
                    activebackground=C("BG_ELEV"), activeforeground=C("TEXT"))
            else:
                btn.configure(
                    background=C("PANEL"), foreground=C("DIM"),
                    activebackground=C("PANEL"), activeforeground=C("TEXT"))

    def set(self, value: str, notify: bool = True) -> None:
        if value not in self._buttons:
            return
        self._current = value
        self._restyle()
        if self._variable is not None:
            try:
                self._variable.set(value)
            except tk.TclError:
                pass
        if notify and self._command is not None:
            try:
                self._command(value)
            except Exception:
                pass

    def get(self) -> Optional[str]:
        return self._current


# ---------------------------------------------------------------------------
# 树表增强
# ---------------------------------------------------------------------------
def enhance_tree(tree: ttk.Treeview) -> None:
    try:
        tree.configure(style="Treeview")
    except tk.TclError:
        pass
    try:
        tree.tag_configure("odd", background=C("TREE_BG"))
        tree.tag_configure("even", background=C("TREE_ODD"))
        tree.tag_configure("hover", background=C("TREE_HOVER"))
    except tk.TclError:
        pass

    state = {"row": "", "prev": ""}

    def _paint_rows(_event: Any = None) -> None:
        try:
            children = tree.get_children("")
        except tk.TclError:
            return
        for index, iid in enumerate(children):
            if iid == state["row"]:
                continue
            try:
                tree.item(iid, tags=("odd" if index % 2 == 0 else "even",))
            except tk.TclError:
                return

    def _on_motion(event: Any) -> None:
        try:
            row = tree.identify_row(event.y)
        except tk.TclError:
            return
        if row == state["row"]:
            return
        prev = state["row"]
        state["row"] = row
        if prev:
            try:
                index = tree.index(prev)
                tree.item(prev, tags=("odd" if index % 2 == 0 else "even",))
            except tk.TclError:
                pass
        if row:
            try:
                tree.item(row, tags=("hover",))
            except tk.TclError:
                pass

    def _on_leave(_event: Any = None) -> None:
        prev = state["row"]
        state["row"] = ""
        if prev:
            try:
                index = tree.index(prev)
                tree.item(prev, tags=("odd" if index % 2 == 0 else "even",))
            except tk.TclError:
                pass

    tree.bind("<Motion>", _on_motion, add="+")
    tree.bind("<Leave>", _on_leave, add="+")
    try:
        tree.after(60, _paint_rows)
    except tk.TclError:
        pass


def repaint_tree_rows(tree: ttk.Treeview) -> None:
    try:
        for index, iid in enumerate(tree.get_children("")):
            tree.item(iid, tags=("odd" if index % 2 == 0 else "even",))
    except tk.TclError:
        return


def refresh_tree_theme(tree: ttk.Treeview) -> None:
    """主题切换后刷新树表的 tag 颜色。"""
    try:
        tree.tag_configure("odd", background=C("TREE_BG"))
        tree.tag_configure("even", background=C("TREE_ODD"))
        tree.tag_configure("hover", background=C("TREE_HOVER"))
    except tk.TclError:
        pass
    repaint_tree_rows(tree)


# ---------------------------------------------------------------------------
# tk 原生控件深色/浅色化
# ---------------------------------------------------------------------------
def _text_options() -> Dict[str, Any]:
    return dict(
        background=C("LOG_BG"),
        foreground=C("LOG_FG"),
        insertbackground=C("ACCENT"),
        selectbackground=C("ACCENT_DIM"),
        selectforeground=C("TREE_SEL_FG"),
        relief="flat",
        borderwidth=0,
        highlightthickness=1,
        highlightbackground=C("BORDER"),
        highlightcolor=C("ACCENT"),
        padx=8,
        pady=6,
    )


def enable_dark_titlebar(window: tk.Misc) -> bool:
    """把 Windows 顶层窗口标题栏切换成深色（失败时静默忽略）。"""
    try:
        import sys

        if not sys.platform.startswith("win"):
            return False
        import ctypes

        hwnd = int(window.winfo_id())
        parent = int(ctypes.windll.user32.GetParent(hwnd))
        target = parent or hwnd
        enabled = ctypes.c_int(1)
        ok = False
        for attr in (20, 19):
            try:
                result = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    target,
                    attr,
                    ctypes.byref(enabled),
                    ctypes.sizeof(enabled),
                )
                if result == 0:
                    ok = True
            except Exception:
                continue
        return ok
    except Exception:
        return False


def set_titlebar_mode(window: tk.Misc, dark: bool) -> bool:
    """按当前主题切换 Windows 标题栏深浅（Win10 1809+/Win11）。"""
    try:
        import sys

        if not sys.platform.startswith("win"):
            return False
        import ctypes

        hwnd = int(window.winfo_id())
        parent = int(ctypes.windll.user32.GetParent(hwnd))
        target = parent or hwnd
        enabled = ctypes.c_int(1 if dark else 0)
        ok = False
        for attr in (20, 19):
            try:
                result = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    target, attr, ctypes.byref(enabled), ctypes.sizeof(enabled)
                )
                if result == 0:
                    ok = True
            except Exception:
                continue
        return ok
    except Exception:
        return False


def make_card(parent: tk.Misc, padding: Tuple[int, int] = (16, 12), accent: bool = False):
    """创建卡片容器（颜色动态取当前主题），返回 (卡片 frame, 内部 frame)。"""
    frame = tk.Frame(
        parent,
        background=C("PANEL"),
        highlightthickness=1,
        highlightbackground=C("ACCENT") if accent else C("BORDER"),
        highlightcolor=C("ACCENT") if accent else C("BORDER"),
        bd=0,
    )
    inner = tk.Frame(frame, background=C("PANEL"))
    inner.pack(fill="both", expand=True, padx=padding[0], pady=padding[1])
    frame._wx_card_inner = inner  # type: ignore[attr-defined]
    return frame, inner


def polish_tk_widgets(root: tk.Misc, force: bool = False) -> None:
    """把 tk 原生控件（Text/Frame/Label/Canvas/Listbox）染成当前主题色。

    force=False（首次构建）：只染「系统默认色」的控件，保留显式设置的颜色；
    force=True（主题切换）：全量重染，让所有 tk 控件跟随新主题。
    """
    BG = C("BG")
    TEXT = C("TEXT")
    try:
        stack = [root]
    except Exception:
        return
    while stack:
        widget = stack.pop()
        try:
            children = widget.winfo_children()
        except tk.TclError:
            continue
        stack.extend(children)

        cls = widget.__class__.__name__
        try:
            if cls in ("Text", "Listbox"):
                widget.configure(**_text_options())
                if isinstance(widget, tk.Text):
                    for tag, color in (
                        ("ERROR", C("ERROR")),
                        ("WARNING", C("WARN")),
                        ("INFO", C("LOG_FG")),
                        ("DEBUG", C("MUTED")),
                    ):
                        widget.tag_configure(tag, foreground=color)
            elif isinstance(widget, tk.Frame):
                bg = str(widget.cget("background") or "")
                if force or bg.lower() in ("", "systemwindowbody", "#f0f0f0", "#f2f6f8", "white", "#ffffff"):
                    widget.configure(background=BG)
            elif isinstance(widget, tk.Label):
                if force or str(widget.cget("background") or "").lower() in (
                    "",
                    "systemwindowbody",
                    "#f0f0f0",
                    "white",
                    "#ffffff",
                ):
                    parent_bg = BG
                    try:
                        parent_bg = str(widget.master.cget("background") or BG)
                    except tk.TclError:
                        pass
                    widget.configure(background=parent_bg, foreground=TEXT)
            elif isinstance(widget, tk.Canvas):
                if not isinstance(widget, ToggleSwitch):
                    widget.configure(background=BG, highlightthickness=0)
            elif isinstance(widget, tk.Toplevel):
                widget.configure(background=BG)
        except tk.TclError:
            continue

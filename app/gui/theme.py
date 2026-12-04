# -*- coding: utf-8 -*-
"""深色主题（黑底 + 橙色点缀）与丝滑交互控件。

设计目标（腾讯风格深色设计语言）：
- 近黑底色（#0E1014）+ 三级灰度层次，橙色（#FF7A1A）只用于主操作/焦点/选中；
- 控件圆润、留白克制，卡片用 1px 描边而不是大面积色块；
- 所有按钮带 90ms 颜色渐变悬停/按下反馈，树表带行悬停高亮；
- 尽量不引入第三方依赖，只用 tkinter/ttk + clam 主题。

本模块只暴露给 app.gui.settings_window 使用：
    apply_dark_theme(root, family) -> ttk.Style
    SmoothButton(parent, text, command, kind=None, ...)
    polish_tk_widgets(root)
    enhance_tree(tree)
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any, Callable, Dict, Optional, Tuple

# ---------------------------------------------------------------------------
# 调色板：黑底 + 橙色点缀
# ---------------------------------------------------------------------------
BG = "#0E1014"           # 窗口/页面底色（近黑）
BG_ELEV = "#14181E"      # 抬升表面（按钮、次级面板）
PANEL = "#11151A"        # 卡片内嵌面板
FIELD = "#0A0C10"        # 输入框/树表/日志底
BORDER = "#252B35"       # 常规描边
BORDER_HI = "#39424F"    # 悬停描边
TEXT = "#E8ECF2"         # 主文字
DIM = "#9BA5B4"          # 次级文字
MUTED = "#707A89"        # 提示文字
FAINT = "#4C5562"        # 最弱文字
ACCENT = "#FF7A1A"       # 主题橙
ACCENT_HI = "#FF9445"
ACCENT_LO = "#E86A10"
ACCENT_DIM = "#5A3413"   # 橙色半透明底（选中行/标签）
ON_ACCENT = "#1A1208"    # 橙底上的深色文字
SUCCESS = "#3DDC84"
WARN = "#FFB020"
ERROR = "#FF6B6B"
DANGER = "#FF5D5D"
DISABLED = "#5A6370"
LOG_BG = "#0B0E12"
LOG_FG = "#B9C2D0"
TREE_BG = "#0F1217"
TREE_ODD = "#11151B"
TREE_HOVER = "#1D242E"
TREE_SEL_BG = "#5A3413"
TREE_SEL_FG = "#FFE2C4"


def _hex_to_rgb(value: str) -> Tuple[int, int, int]:
    value = value.lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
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
# ttk 主题
# ---------------------------------------------------------------------------
def apply_dark_theme(root: tk.Misc, family: str = "Segoe UI") -> ttk.Style:
    """把整个 ttk 主题切成深色 + 橙色点缀，并返回 Style 实例。"""
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    base_font = (family, 9)
    bold_font = (family, 9, "bold")

    try:
        root.configure(background=BG)
    except tk.TclError:
        pass

    # ---------------- 基础容器 ----------------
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
        padding=(12, 8),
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

    # ---------------- 按钮（备用样式；主按钮走 SmoothButton） ----------------
    style.configure(
        "TButton",
        background=BG_ELEV,
        foreground=TEXT,
        bordercolor=BORDER,
        lightcolor=BG_ELEV,
        darkcolor=BG_ELEV,
        focuscolor=BG,
        relief="flat",
        padding=(12, 5),
        font=base_font,
    )
    style.map(
        "TButton",
        background=[("disabled", BG_ELEV)],
        foreground=[("disabled", DISABLED)],
        bordercolor=[("disabled", BORDER)],
    )

    # ---------------- 输入类 ----------------
    for name in ("TEntry", "TSpinbox"):
        style.configure(
            name,
            fieldbackground=FIELD,
            foreground=TEXT,
            background=BG_ELEV,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            insertcolor=ACCENT,
            arrowcolor=DIM,
            padding=(6, 3),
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
        background=BG_ELEV,
        bordercolor=BORDER,
        lightcolor=BORDER,
        darkcolor=BORDER,
        arrowcolor=DIM,
        padding=(6, 3),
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

    # ---------------- 复选/单选 ----------------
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
            indicatorbackground=[("selected", FIELD), ("active", BG_ELEV)],
            indicatorforeground=[("selected", ACCENT), ("disabled", DISABLED)],
            indicatorcolor=[("selected", ACCENT), ("active", ACCENT)],
        )

    # ---------------- Notebook 标签页 ----------------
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
        padding=(16, 7),
        font=base_font,
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", BG_ELEV), ("active", "#191D24")],
        foreground=[("selected", ACCENT), ("active", TEXT)],
        bordercolor=[("selected", BG_ELEV)],
        lightcolor=[("selected", BG_ELEV)],
        darkcolor=[("selected", BG_ELEV)],
    )

    # ---------------- 树表 ----------------
    style.configure(
        "Treeview",
        background=TREE_BG,
        fieldbackground=TREE_BG,
        foreground=TEXT,
        bordercolor=BORDER,
        lightcolor=BORDER,
        darkcolor=BORDER,
        rowheight=26,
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
        background=BG_ELEV,
        foreground=DIM,
        bordercolor=BORDER,
        lightcolor=BG_ELEV,
        darkcolor=BG_ELEV,
        relief="flat",
        padding=(8, 6),
        font=bold_font,
    )
    style.map(
        "Treeview.Heading",
        background=[("active", "#1B212A")],
        foreground=[("active", TEXT)],
    )

    # ---------------- 滚动条 ----------------
    for orient in ("Vertical", "Horizontal"):
        style.configure(
            orient + ".TScrollbar",
            background="#252B35",
            troughcolor=FIELD,
            bordercolor=FIELD,
            arrowcolor=MUTED,
            lightcolor="#252B35",
            darkcolor="#252B35",
            gripcount=0,
            arrowsize=10,
            width=10,
        )
        style.map(
            orient + ".TScrollbar",
            background=[("active", BORDER_HI), ("pressed", ACCENT)],
        )

    # ---------------- 日志文本/标签字体 ----------------
    style.configure("TLabel", background=BG, foreground=TEXT, font=base_font)
    return style


# ---------------------------------------------------------------------------
# 丝滑按钮
# ---------------------------------------------------------------------------
_KIND_COLORS: Dict[str, Dict[str, str]] = {
    "accent": {
        "bg": ACCENT,
        "fg": ON_ACCENT,
        "hover_bg": ACCENT_HI,
        "hover_fg": ON_ACCENT,
        "press_bg": ACCENT_LO,
        "press_fg": ON_ACCENT,
        "disabled_bg": "#3A2A1B",
        "disabled_fg": "#8A6A4A",
        "border": ACCENT,
    },
    "warn": {
        "bg": BG_ELEV,
        "fg": WARN,
        "hover_bg": "#2A2113",
        "hover_fg": "#FFC866",
        "press_bg": "#332915",
        "press_fg": "#FFC866",
        "disabled_bg": BG_ELEV,
        "disabled_fg": DISABLED,
        "border": "#4A3A20",
    },
    "danger": {
        "bg": BG_ELEV,
        "fg": "#FF8A8A",
        "hover_bg": "#2B1A1E",
        "hover_fg": "#FFA3A3",
        "press_bg": "#332026",
        "press_fg": "#FFA3A3",
        "disabled_bg": BG_ELEV,
        "disabled_fg": DISABLED,
        "border": "#4A2A2E",
    },
    "ghost": {
        "bg": BG_ELEV,
        "fg": "#C9D2DF",
        "hover_bg": "#1C222C",
        "hover_fg": "#FFFFFF",
        "press_bg": "#232B37",
        "press_fg": "#FFFFFF",
        "disabled_bg": BG_ELEV,
        "disabled_fg": DISABLED,
        "border": BORDER_HI,
    },
    # 顶部状态条上的工具按钮：底色比页面略亮一档，保证在 #11151A 状态条上可见
    "toolbar": {
        "bg": "#1B2129",
        "fg": "#DCE3EE",
        "hover_bg": "#252D39",
        "hover_fg": "#FFFFFF",
        "press_bg": "#2C3644",
        "press_fg": "#FFFFFF",
        "disabled_bg": "#171C23",
        "disabled_fg": DISABLED,
        "border": "#39424F",
    },
    "toolbar_warn": {
        "bg": "#1B2129",
        "fg": "#FFB020",
        "hover_bg": "#252D39",
        "hover_fg": "#FFC866",
        "press_bg": "#2C3644",
        "press_fg": "#FFD180",
        "disabled_bg": "#171C23",
        "disabled_fg": "#6B5A3A",
        "border": "#4A3A20",
    },
}

_KIND_HINTS = (
    ("accent", ("保存", "应用", "恢复自动回复", "启用自动回复", "启用待办")),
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
    """颜色渐变（ease-out），用于按钮悬停/按下反馈。"""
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
    """带颜色渐变悬停/按下反馈的按钮（黑底 + 橙色点缀）。

    kind: accent（主操作，橙色实底）/ warn / danger / ghost（默认）
    兼容 ttk.Button 常用参数（text/command/width/state/pack 等）。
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
        colors = _KIND_COLORS.get(self._kind, _KIND_COLORS["ghost"])
        self._colors = colors
        self._hovered = False
        self._pressed = False
        font = kwargs.pop("font", None)
        padx = kwargs.pop("padx", 14)
        pady = kwargs.pop("pady", 5)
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
            highlightcolor=ACCENT,
            cursor="hand2",
            padx=padx,
            pady=pady,
            takefocus=True,
        )
        if font is not None:
            options["font"] = font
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

    # ------------------------------------------------------------------ 事件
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


def smooth_tk_button(button: tk.Button, kind: str = "accent") -> tk.Button:
    """把已存在的 tk.Button（如「保存并应用」）升级为渐变主按钮。"""
    colors = _KIND_COLORS.get(kind, _KIND_COLORS["accent"])
    try:
        button.configure(
            background=colors["bg"],
            foreground=colors["fg"],
            activebackground=colors["hover_bg"],
            activeforeground=colors["hover_fg"],
            highlightbackground=colors["border"],
            highlightcolor=ACCENT,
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
# 树表增强：行悬停 + 斑马纹
# ---------------------------------------------------------------------------
def enhance_tree(tree: ttk.Treeview) -> None:
    """给 Treeview 增加行悬停高亮与斑马纹（不改变已有选择/双击行为）。"""
    try:
        tree.configure(style="Treeview")
    except tk.TclError:
        pass
    try:
        tree.tag_configure("odd", background=TREE_BG)
        tree.tag_configure("even", background=TREE_ODD)
        tree.tag_configure("hover", background=TREE_HOVER)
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
    # 首次渲染时补斑马纹；数据刷新后由调用方再次 enhance_tree 时也会补齐
    try:
        tree.after(60, _paint_rows)
    except tk.TclError:
        pass


def repaint_tree_rows(tree: ttk.Treeview) -> None:
    """数据刷新后重新补斑马纹（供 GUI 在重建树后调用）。"""
    try:
        for index, iid in enumerate(tree.get_children("")):
            tree.item(iid, tags=("odd" if index % 2 == 0 else "even",))
    except tk.TclError:
        return


# ---------------------------------------------------------------------------
# tk 原生控件深色化
# ---------------------------------------------------------------------------
_TEXT_OPTIONS = dict(
    background=LOG_BG,
    foreground=LOG_FG,
    insertbackground=ACCENT,
    selectbackground=ACCENT_DIM,
    selectforeground=TREE_SEL_FG,
    relief="flat",
    borderwidth=0,
    highlightthickness=1,
    highlightbackground=BORDER,
    highlightcolor=ACCENT,
    padx=8,
    pady=6,
)


# ---------------------------------------------------------------------------
# 深色标题栏 / 卡片容器
# ---------------------------------------------------------------------------
def enable_dark_titlebar(window: tk.Misc) -> bool:
    """把 Windows 顶层窗口的标题栏切换成深色（失败时静默忽略）。"""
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
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE：20=新版本，19=旧版本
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


def make_card(parent: tk.Misc, padding: Tuple[int, int] = (14, 10), accent: bool = False):
    """创建一个深色卡片容器，返回 (卡片 frame, 内部 frame)。"""
    frame = tk.Frame(
        parent,
        background=PANEL,
        highlightthickness=1,
        highlightbackground=ACCENT if accent else BORDER,
        highlightcolor=ACCENT if accent else BORDER,
        bd=0,
    )
    inner = tk.Frame(frame, background=PANEL)
    inner.pack(fill="both", expand=True, padx=padding[0], pady=padding[1])
    return frame, inner


def polish_tk_widgets(root: tk.Misc) -> None:
    """把 tk 原生控件（Text/Frame/Label/Canvas/Listbox）染成深色。"""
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
                widget.configure(**_TEXT_OPTIONS)
                if isinstance(widget, tk.Text):
                    for tag, color in (
                        ("ERROR", ERROR),
                        ("WARNING", WARN),
                        ("INFO", "#AEB8C6"),
                        ("DEBUG", MUTED),
                    ):
                        widget.tag_configure(tag, foreground=color)
            elif isinstance(widget, tk.Frame):
                bg = str(widget.cget("background") or "")
                if bg.lower() in ("", "systemwindowbody", "#f0f0f0", "#f2f6f8", "white"):
                    widget.configure(background=BG)
            elif isinstance(widget, tk.Label):
                if str(widget.cget("background") or "").lower() in (
                    "",
                    "systemwindowbody",
                    "#f0f0f0",
                    "white",
                ):
                    parent_bg = BG
                    try:
                        parent_bg = str(widget.master.cget("background") or BG)
                    except tk.TclError:
                        pass
                    widget.configure(background=parent_bg, foreground=TEXT)
            elif isinstance(widget, tk.Canvas):
                widget.configure(background=BG, highlightthickness=0)
            elif isinstance(widget, tk.Toplevel):
                widget.configure(background=BG)
        except tk.TclError:
            continue

# -*- coding: utf-8 -*-
"""微信自动回复 —— tkinter/ttk 设置窗口。

对外只暴露 :class:`SettingsApp`：

    controller = Controller(cfg)
    controller.start()
    app = SettingsApp(controller)          # 只创建窗口，不启动托盘/事件循环
    app.show_window()  # 或 app.start_hidden()
    app.run()                              # 进入 tkinter 主循环（托盘在后台线程）

约定（见 docs/GUI_SPEC.md）：
    - 主线程只跑 tkinter；list_friends / test_llm 等可能阻塞的 controller 调用
      一律放到后台 daemon 线程，结果用 ``root.after(0, callback)`` 回到主线程。
    - 关闭窗口 = 隐藏到托盘；只有「退出程序」/托盘「退出」才真正
      ``controller.shutdown()`` 并销毁窗口。
    - 保存配置走 ``controller.apply_config(完整 config dict)``，失败弹 messagebox。
"""
from __future__ import annotations

import copy
import logging
import os
import queue
import sys
import threading
import time
import tkinter as tk
import traceback
from tkinter import messagebox, simpledialog, ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import theme as ui_theme
from .. import paths as app_paths
from .pause_view import (
    PAUSE_KIND_ALL_ACCOUNTS,
    PAUSE_KIND_GLOBAL,
    accounts_paused_count,
    all_connected_accounts_paused,
    connected_accounts,
    pause_button_text,
    pause_kind,
)
from .theme import (
    C,
    IconButton,
    SmoothButton,
    ToggleSwitch,
    apply_theme,
    enhance_tree,
    make_card,
    polish_tk_widgets,
    repaint_tree_rows,
    set_titlebar_mode,
    switch_theme,
)

try:
    from ..config import DEFAULT_CONFIG, PERSONALITY_PRESETS
except ImportError:  # pragma: no cover - 允许以脚本方式运行/被测试目录直接导入
    import os

    _ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    from app.config import DEFAULT_CONFIG, PERSONALITY_PRESETS  # type: ignore[no-redef]

LOG = logging.getLogger(__name__)

WINDOW_TITLE = "微信自动回复 - 设置"
WINDOW_WIDTH = 940
WINDOW_HEIGHT = 780
MIN_WIDTH = 860
MIN_HEIGHT = 640

UI_REFRESH_MS = 500        # 状态/日志刷新间隔
ACTION_POLL_MS = 200       # 托盘动作轮询间隔
MAX_LOG_LINES = 400        # 日志区最多保留行数

# 状态色 / 提示色改为动态取值（跟随主题切换）
STATUS_COLOR_RUNNING = ui_theme.SUCCESS  # 兼容旧引用（主题切换后以 _c() 动态为准）


def _c(key: str) -> str:
    """动态取当前主题色（主题切换后即时生效）。"""
    return C(key)


def _status_color_running() -> str:
    return C("SUCCESS")


def _status_color_paused() -> str:
    return C("WARN")


def _status_color_disabled() -> str:
    return C("MUTED")


STATUS_COLOR_PAUSED = ui_theme.WARN
STATUS_COLOR_DISABLED = ui_theme.MUTED
HINT_COLOR = ui_theme.MUTED
ERROR_COLOR = ui_theme.ERROR
WARN_COLOR = ui_theme.WARN
OK_COLOR = ui_theme.SUCCESS

LOG_BG = ui_theme.LOG_BG
STATUS_BAR_BG = "#11151A"  # 占位；实际渲染统一走 _c("STATUS_BAR_BG")
STATUS_BAR_BORDER = ui_theme.BORDER
TEXT_SUBTLE = ui_theme.DIM

_PAUSE_REASON_LABELS = {
    "manual": "手动暂停",
    "stop_phrase": "已收到停止短语",
    "手动暂停": "手动暂停",
    "停止短语": "已收到停止短语",
    "已收到停止短语": "已收到停止短语",
}

# 待办清单表格列：(字段名, 表头, 宽度)
_TODO_COLUMNS: Tuple[Tuple[str, str, int], ...] = (
    ("status", "状态", 60),
    ("title", "内容", 250),
    ("time_text", "时间", 100),
    ("place", "地点", 110),
    ("chat_name", "来自群聊", 120),
    ("msg_time_fmt", "消息时间", 110),
    ("source", "来源", 56),
)


def _enable_dpi_awareness() -> None:
    """让当前进程对 DPI 感知（仅 Windows 有意义，幂等）。

    生产环境里 ``Controller.__init__`` 会调用 ``app.paths.bootstrap()``，其中已经
    设置过 DPI 感知，这里再设置一次不会有副作用（已设置过时调用返回失败，忽略即可）。
    独立运行/冒烟测试时提前设置很重要：进程不感知 DPI 时 tkinter 使用虚拟化后的
    逻辑坐标，而 PIL 的 ``ImageGrab`` 按物理像素截屏，两者不一致会导致截图错位。
    """
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes

        try:  # Windows 10 1703+：PER_MONITOR_AWARE_V2
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            return
        except Exception:
            pass
        try:  # Windows 8.1+：PROCESS_PER_MONITOR_DPI_AWARE
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            return
        except Exception:
            pass
        try:  # 旧系统兜底
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    except Exception:
        return


def _pick_font_family(root: tk.Tk) -> str:
    """挑一个能正常显示中文的字体。"""
    try:
        import tkinter.font as tkfont

        families = set(tkfont.families(root))
    except Exception:  # pragma: no cover - 极端环境
        families = set()
    for name in ("Microsoft YaHei UI", "Microsoft YaHei", "微软雅黑", "Segoe UI", "宋体", "SimSun"):
        if name in families:
            return name
    return "TkDefaultFont"


class _ScrollFrame(ttk.Frame):
    """可纵向滚动的容器（内容多时使用）。"""

    def __init__(self, master: Any, **kwargs: Any) -> None:
        super().__init__(master, **kwargs)
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)

        try:
            background = ttk.Style(self).lookup("TFrame", "background") or "#f0f0f0"
        except Exception:  # pragma: no cover
            background = "#f0f0f0"

        self.canvas = tk.Canvas(self, borderwidth=0, highlightthickness=0, background=background)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.vsb.grid(row=0, column=1, sticky="ns")
        self.canvas.configure(yscrollcommand=self.vsb.set)

        self.body = ttk.Frame(self.canvas, padding=(18, 12))
        self._window = self.canvas.create_window((0, 0), window=self.body, anchor="nw")

        self._wheel_bound = False
        self.body.bind("<Configure>", self._on_body_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        for widget in (self.canvas, self.body):
            widget.bind("<Enter>", self._bind_wheel, add="+")
            widget.bind("<Leave>", self._unbind_wheel, add="+")

    # ------------------------------------------------------------------ 事件
    def _on_body_configure(self, event: Any = None) -> None:
        try:
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except tk.TclError:
            pass

    def _on_canvas_configure(self, event: Any) -> None:
        try:
            self.canvas.itemconfigure(self._window, width=event.width)
        except tk.TclError:
            pass

    def _on_wheel(self, event: Any) -> str:
        delta = int(getattr(event, "delta", 0) or 0)
        if delta == 0:
            return "break"
        if abs(delta) >= 120:
            steps = -int(delta / 120)
        else:
            steps = -1 if delta > 0 else 1
        try:
            self.canvas.yview_scroll(steps, "units")
        except tk.TclError:
            pass
        return "break"

    def _pointer_inside(self) -> bool:
        try:
            x, y = self.canvas.winfo_pointerxy()
            widget = self.canvas.winfo_containing(x, y)
        except Exception:  # pragma: no cover
            return False
        while widget is not None:
            if widget is self:
                return True
            widget = getattr(widget, "master", None)
        return False

    def _bind_wheel(self, event: Any = None) -> None:
        if self._wheel_bound:
            return
        try:
            self.canvas.bind_all("<MouseWheel>", self._on_wheel)
            self._wheel_bound = True
        except tk.TclError:
            pass

    def _unbind_wheel(self, event: Any = None) -> None:
        if not self._wheel_bound:
            return
        if self._pointer_inside():
            return
        self._wheel_bound = False
        try:
            self.canvas.unbind_all("<MouseWheel>")
        except tk.TclError:
            pass


class _SwitchRow(tk.Frame):
    """「苹果开关 + 说明文字」行。

    对外暴露与开关一致的 .invoke()/.get()/.configure(state=)/.cget("state")，
    使测试里 ``app.chk_xxx.invoke()`` 的用法保持不变。内部开关在 .switch 属性。
    """

    def __init__(
        self,
        master: Any,
        variable: tk.BooleanVar,
        label: str,
        command: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(master, background=C("BG"))
        self.switch = ToggleSwitch(self, variable=variable, command=command)
        self.switch.pack(side="left")
        if label:
            self.label = tk.Label(
                self, text=label, background=C("BG"), foreground=C("TEXT"),
                anchor="w")
            self.label.pack(side="left", padx=(8, 0))

    def invoke(self) -> None:
        self.switch.invoke()

    def get(self) -> bool:
        return self.switch.get()

    def set(self, value: bool) -> None:
        self.switch.set(value)

    def cget(self, key: str) -> Any:
        if key == "state":
            return self.switch.cget("state")
        return self.switch.cget(key)

    def configure(self, cnf: Any = None, **kwargs: Any) -> Any:  # noqa: D401
        if "state" in kwargs:
            return self.switch.configure(state=kwargs["state"])
        return self.switch.configure(cnf, **kwargs)

    config = configure

    def _refresh_theme(self) -> None:
        try:
            self.configure(background=C("BG"))
            if hasattr(self, "label"):
                self.label.configure(background=C("BG"), foreground=C("TEXT"))
        except tk.TclError:
            pass


class SettingsApp:
    """微信自动回复设置窗口。

    参数:
        controller: 已实现的 Controller（不会修改它的代码，只调用接口）。
        enable_tray: 是否启动系统托盘。正式运行保持默认 True；自动化测试传 False。
    """

    def __init__(self, controller: Any, *, enable_tray: bool = True) -> None:
        self.controller = controller
        self._enable_tray = bool(enable_tray)

        # ---- 运行状态 ----
        self._alive = True
        self._quitting = False
        self._loops_started = False
        self._in_mainloop = False
        self._dirty = False
        self._loading_form = False
        self._saving = False
        self._llm_testing = False
        self._friends_loaded = False
        self._friends_loading = False
        # 默认收起日志区：把首屏空间留给「状态 + 各账号开关 + 统计 + 操作按钮」；
        # 日志仍每 0.5 秒在后台刷新，点右上角「展开日志」即可查看。
        self._log_collapsed = True
        self._centered = False

        # ---- 数据缓存 ----
        self._cfg: Dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self._status: Dict[str, Any] = {}
        self._log_seq = 0
        self._friends_all: List[Dict[str, Any]] = []
        self._friend_map: Dict[str, Dict[str, Any]] = {}
        self._white: Dict[str, Dict[str, str]] = {}

        # 待办页缓存（清单/群列表来自 Controller，不参与配置脏标记）
        self._todo_items: List[Dict[str, Any]] = []
        self._todo_total = 0
        self._todo_pending = 0
        self._todo_loading = False
        self._todo_page_loaded = False
        self._groups_all: List[Dict[str, Any]] = []
        self._group_map: Dict[str, Dict[str, Any]] = {}
        self._groups_watched: Dict[str, Dict[str, str]] = {}
        self._groups_loading = False

        # ---- 托盘 ----
        self._tray: Any = None
        self._tray_failed = False
        self._tray_error = ""
        self._tray_actions: "queue.Queue[str]" = queue.Queue()

        # ---- 后台线程 -> 主线程 ----
        self._pending_ui: "queue.Queue[Callable[[], None]]" = queue.Queue()

        # ---- 诊断 ----
        self.tk_errors: List[str] = []

        self._tick_job: Optional[str] = None
        self._action_job: Optional[str] = None

        # ---- 创建界面 ----
        # 必须在创建 tk.Tk() 之前设置，否则窗口坐标会被系统 DPI 虚拟化。
        _enable_dpi_awareness()
        self.root = tk.Tk()
        self.root.withdraw()  # 先隐藏，等 show_window() 再显示，避免闪一下
        self._font_family = _pick_font_family(self.root)
        self._setup_root()
        self._setup_style()

        # tk 变量（必须在建控件前创建）
        self._init_variables()

        self._build_ui()
        self._apply_smooth_ui()
        self._bind_form_dirty()
        self._load_form(self._read_config())
        self._refresh_title()

        self.root.protocol("WM_DELETE_WINDOW", self.hide_window)
        self.root.bind("<Destroy>", self._on_destroy, add="+")
        self.root.report_callback_exception = self._report_callback_exception

    # ==================================================================
    # 初始化
    # ==================================================================
    def _setup_root(self) -> None:
        self.root.title(WINDOW_TITLE)
        self.root.geometry("{}x{}+120+60".format(WINDOW_WIDTH, WINDOW_HEIGHT))
        self.root.minsize(MIN_WIDTH, MIN_HEIGHT)
        self.root.grid_rowconfigure(1, weight=1)
        self.root.grid_columnconfigure(0, weight=1)

    def _setup_style(self) -> None:
        # 读取初始主题偏好（config 的 app.theme，默认 dark）
        mode = "dark"
        try:
            cfg = self.controller.get_config()
            if isinstance(cfg, dict):
                app_cfg = cfg.get("app")
                if isinstance(app_cfg, dict):
                    theme = str(app_cfg.get("theme") or "").lower()
                    if theme in ("dark", "light"):
                        mode = theme
        except Exception:
            pass
        self.style = apply_theme(self.root, self._font_family, mode=mode)
        self._theme_mode = mode

    def _init_variables(self) -> None:
        # 页 3 性格与格式
        self.var_preset = tk.StringVar()
        self.var_max_chars = tk.StringVar()
        self.var_allow_emoji = tk.BooleanVar(value=True)
        self.var_max_bubbles = tk.StringVar()
        self.var_style_hint = tk.StringVar()

        # 页 4 禁语与停止规则
        self.var_max_retries = tk.StringVar()
        self.var_stop_phrase = tk.StringVar()
        self.var_resume_after = tk.StringVar()
        self.var_manual_takeover = tk.BooleanVar(value=True)
        self.var_takeover_minutes = tk.StringVar()

        # 页 5 大模型
        self.var_base_url = tk.StringVar()
        self.var_api_key = tk.StringVar()
        self.var_show_key = tk.BooleanVar(value=False)
        self.var_model = tk.StringVar()
        self.var_temperature = tk.StringVar()
        self.var_max_tokens = tk.StringVar()
        self.var_timeout = tk.StringVar()

        # 页 6 回复行为
        self.var_min_delay = tk.StringVar()
        self.var_max_delay = tk.StringVar()
        self.var_coalesce = tk.StringVar()
        self.var_per_chat_interval = tk.StringVar()
        self.var_max_per_hour = tk.StringVar()
        self.var_context_messages = tk.StringVar()
        self.var_only_text = tk.BooleanVar(value=True)
        self.var_skip_startup_backlog = tk.BooleanVar(value=True)
        self.var_test_mode = tk.BooleanVar(value=False)
        self.var_stickers_enabled = tk.BooleanVar(value=True)
        self.var_sticker_chance = tk.StringVar()

        # 页 2 白名单
        self.var_search = tk.StringVar()

        # 页 7 待办
        self.var_todo_enabled = tk.BooleanVar(value=True)
        self.var_todo_use_llm = tk.BooleanVar(value=True)
        self.var_group_search = tk.StringVar()

    # ==================================================================
    # 界面搭建
    # ==================================================================
    def _build_ui(self) -> None:
        self._build_status_bar()
        self._build_notebook()
        self._add_separator(row=2)
        self._build_log_area()
        self._add_separator(row=4)
        self._build_bottom_bar()

    def _add_separator(self, row: int) -> None:
        """1px 分隔线，让「状态条 / 内容 / 日志 / 操作栏」层次更清楚。"""
        line = tk.Frame(self.root, height=1, background=STATUS_BAR_BORDER, bd=0)
        line.grid(row=row, column=0, sticky="ew", padx=12)

    # ---------------------------------------------------------------- 深色主题收尾
    def _apply_smooth_ui(self) -> None:
        """在控件全部建好后统一做深色化 + 丝滑交互增强。"""
        polish_tk_widgets(self.root)
        for attr in (
            "tv_all",
            "tv_white",
            "tv_todos",
            "tv_groups_all",
            "tv_groups_watched",
        ):
            tree = getattr(self, attr, None)
            if tree is not None:
                enhance_tree(tree)
        # 主操作按钮（保存并应用）在构建时已是 SmoothButton(kind="accent")，
        # 这里只补一下字体加粗与更舒展的内边距。
        try:
            self.btn_save.configure(font=(self._font_family, 10, "bold"), padx=20, pady=6)
        except tk.TclError:
            pass
        # Windows 标题栏跟随主题（Win10 1809+ / Win11），失败不影响功能
        try:
            self.root.update_idletasks()
            set_titlebar_mode(self.root, dark=(self._theme_mode == "dark"))
        except tk.TclError:
            pass
        # 主题按钮初始图标：当前深色显示「月亮」，浅色显示「太阳」
        try:
            self.btn_theme.set_symbol("moon" if self._theme_mode == "dark" else "sun")
        except (tk.TclError, AttributeError):
            pass

    # ---------------------------------------------------------------- 顶部状态条
    def _build_status_bar(self) -> None:
        family = self._font_family
        bar = tk.Frame(
            self.root,
            background=_c("STATUS_BAR_BG"),
            highlightthickness=0,
        )
        bar.grid(row=0, column=0, sticky="ew")
        bar.grid_columnconfigure(0, weight=1)
        self.status_bar = bar
        self._status_bar_widgets: list = []

        # 顶部 2px 品牌描线（iOS 蓝）
        accent_line = tk.Frame(bar, background=_c("ACCENT"), height=2)
        accent_line.grid(row=0, column=0, columnspan=2, sticky="ew")
        self._accent_line = accent_line

        self.status_big_label = tk.Label(
            bar,
            text="● 正在读取状态…",
            font=(family, 16, "bold"),
            foreground=_status_color_disabled(),
            background=_c("STATUS_BAR_BG"),
            anchor="w",
        )
        self.status_big_label.grid(row=1, column=0, sticky="ew", padx=(18, 8), pady=(10, 2))
        self._status_bar_widgets.append(self.status_big_label)

        buttons = tk.Frame(bar, background=_c("STATUS_BAR_BG"))
        buttons.grid(row=1, column=1, sticky="e", padx=(0, 14), pady=(9, 2))
        # 主题切换图标按钮（太阳 / 月亮）
        self.btn_theme = IconButton(
            buttons, symbol="moon", tooltip="切换主题",
            command=self._on_toggle_theme, kind="toolbar", size=32)
        self.btn_theme.pack(side="left", padx=(0, 2))
        # 暂停 / 恢复（图标按钮）
        self.btn_toggle_pause = IconButton(
            buttons, symbol="pause", tooltip="暂停自动回复",
            command=self._on_toggle_pause, kind="toolbar_warn", size=32)
        self.btn_toggle_pause.pack(side="left", padx=(6, 0))
        # 立即检查（闪电）
        self.btn_force_check = IconButton(
            buttons, symbol="bolt", tooltip="立即检查新消息",
            command=self._on_force_check, kind="toolbar", size=32)
        self.btn_force_check.pack(side="left", padx=(6, 0))
        # 启用/停用（电源）
        self.btn_toggle_enabled = IconButton(
            buttons, symbol="power", tooltip="停用自动回复",
            command=self._on_toggle_enabled, kind="toolbar_warn", size=32)
        self.btn_toggle_enabled.pack(side="left", padx=(6, 0))

        self.status_info_label = tk.Label(
            bar,
            text="正在读取状态…",
            font=(family, 9),
            foreground=C("DIM"),
            background=_c("STATUS_BAR_BG"),
            anchor="w",
        )
        self.status_info_label.grid(row=2, column=0, columnspan=2, sticky="ew", padx=18, pady=(2, 2))
        self._status_bar_widgets.append(self.status_info_label)

        self.status_error_label = tk.Label(
            bar,
            text="",
            font=(family, 9),
            foreground=C("ERROR"),
            background=_c("STATUS_BAR_BG"),
            anchor="w",
        )
        self.status_error_label.grid(row=3, column=0, columnspan=2, sticky="ew", padx=18, pady=(0, 8))
        self.status_error_label.grid_remove()
        self._status_bar_widgets.append(self.status_error_label)

    # ---------------------------------------------------------------- Notebook
    def _build_notebook(self) -> None:
        self.notebook = ttk.Notebook(self.root)
        self.notebook.grid(row=1, column=0, sticky="nsew", padx=10, pady=(6, 4))

        self.scroll_overview = _ScrollFrame(self.notebook)
        self.page_overview = self.scroll_overview.body
        self.page_whitelist = ttk.Frame(self.notebook)
        self.scroll_persona = _ScrollFrame(self.notebook)
        self.scroll_forbidden = _ScrollFrame(self.notebook)
        self.scroll_llm = _ScrollFrame(self.notebook)
        self.scroll_reply = _ScrollFrame(self.notebook)
        self.scroll_todo = _ScrollFrame(self.notebook)

        self._build_page_overview()
        self._build_page_whitelist()
        self._build_page_persona()
        self._build_page_forbidden()
        self._build_page_llm()
        self._build_page_reply()
        self._build_page_todo()

        self.notebook.add(self.scroll_overview, text="概览")
        self.notebook.add(self.page_whitelist, text="白名单")
        self.notebook.add(self.scroll_persona, text="性格与格式")
        self.notebook.add(self.scroll_forbidden, text="禁语与停止规则")
        self.notebook.add(self.scroll_llm, text="大模型")
        self.notebook.add(self.scroll_reply, text="回复行为")
        self.notebook.add(self.scroll_todo, text="待办")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed, add="+")

    # ---------------------------------------------------------------- 页 1 概览
    def _build_page_overview(self) -> None:
        page = self.page_overview
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(6, weight=1)
        family = self._font_family

        # ---- 顶部状态卡（hero）：左侧 4px 状态色竖条 + 状态大字 + 微信信息 + 最近回复
        hero_card, hero = make_card(page, padding=(0, 0), accent=False)
        hero_card.grid(row=0, column=0, sticky="ew", padx=0, pady=(2, 6))
        hero.grid_columnconfigure(1, weight=1)

        self.ov_hero_accent = tk.Frame(hero, width=4, background=STATUS_COLOR_DISABLED)
        self.ov_hero_accent.grid(row=0, column=0, rowspan=2, sticky="ns", padx=(0, 14), pady=0)

        self.ov_big_label = tk.Label(
            hero,
            text="● 正在读取状态…",
            font=(family, 17, "bold"),
            background=ui_theme.PANEL,
            foreground=STATUS_COLOR_DISABLED,
            anchor="w",
            justify="left",
        )
        self.ov_big_label.grid(row=0, column=1, sticky="w", pady=(14, 0))
        self.ov_wechat_label = tk.Label(
            hero,
            text="微信：正在读取…",
            font=(family, 9),
            background=ui_theme.PANEL,
            foreground=ui_theme.DIM,
            anchor="w",
            justify="left",
            wraplength=520,
        )
        self.ov_wechat_label.grid(row=1, column=1, sticky="w", pady=(4, 14))

        # 右侧：最近一次自动回复摘要（不再单独占一整张卡片）
        self.ov_last_label = tk.Label(
            hero,
            text="最近一次自动回复：暂无记录",
            font=(family, 9),
            background=ui_theme.PANEL,
            foreground=ui_theme.MUTED,
            anchor="e",
            justify="right",
            wraplength=300,
        )
        self.ov_last_label.grid(row=0, column=2, rowspan=2, sticky="e", padx=(16, 16), pady=(14, 14))

        # ---- 每个微信账号单独的自动回复开关（多开时用）
        # 放在 hero 正下方：默认 940x780 窗口首屏即可看到每个账号的运行/暂停状态，
        # 不再被底部的日志区挤出可视范围（此前位于统计卡+按钮之后，账号行被裁掉）。
        accounts_frame = ttk.LabelFrame(
            page, text="各账号自动回复开关（可单独暂停某一个微信）", padding=(14, 4))
        accounts_frame.grid(row=1, column=0, sticky="ew", padx=0, pady=(0, 6))
        accounts_frame.grid_columnconfigure(0, weight=1)
        self.ov_accounts_frame = accounts_frame
        self.ov_accounts_hint = ttk.Label(
            accounts_frame, text="尚未接入微信账号", foreground=HINT_COLOR)
        self.ov_accounts_hint.grid(row=0, column=0, sticky="w")
        self.ov_accounts_notice = ttk.Label(
            accounts_frame, text="", foreground=_status_color_paused(),
            wraplength=820, justify="left")
        self.ov_accounts_notice.grid(row=0, column=0, sticky="w")
        self.ov_accounts_notice.grid_remove()
        self._account_rows: dict = {}

        # ---- 统计卡片行：白名单 / 待回复 / 监听群聊
        tiles = tk.Frame(page, background=ui_theme.BG)
        tiles.grid(row=2, column=0, sticky="ew", padx=0, pady=(0, 6))
        for col in range(3):
            tiles.grid_columnconfigure(col, weight=1, uniform="tile")

        def _tile(parent: tk.Misc, column: int, title: str, value_text: str) -> tk.Label:
            card, inner = make_card(parent, padding=(16, 10))
            card.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 10, 0))
            tk.Label(
                inner,
                text=title,
                font=(family, 9),
                background=ui_theme.PANEL,
                foreground=ui_theme.MUTED,
                anchor="w",
            ).pack(anchor="w")
            value = tk.Label(
                inner,
                text=value_text,
                font=(family, 20, "bold"),
                background=ui_theme.PANEL,
                foreground=ui_theme.TEXT,
                anchor="w",
            )
            value.pack(anchor="w", pady=(2, 0))
            return value

        self.ov_white_label = _tile(tiles, 0, "白名单好友", "0 位")
        self.ov_pending_label = _tile(tiles, 1, "待回复", "0 条")
        self.ov_todo_label = _tile(tiles, 2, "监听群聊", "0 个")

        # ---- 操作按钮行
        actions = ttk.Frame(page)
        actions.grid(row=3, column=0, sticky="w", padx=0, pady=(2, 0))
        self.ov_btn_pause = SmoothButton(actions, text="暂停自动回复", command=self._on_toggle_pause)
        self.ov_btn_pause.pack(side="left")
        self.ov_btn_check = SmoothButton(actions, text="立即检查新消息", command=self._on_force_check)
        self.ov_btn_check.pack(side="left", padx=(8, 0))
        self.ov_btn_enabled = SmoothButton(actions, text="停用自动回复", command=self._on_toggle_enabled)
        self.ov_btn_enabled.pack(side="left", padx=(8, 0))

        self.ov_error_label = ttk.Label(page, text="", foreground=ERROR_COLOR, wraplength=760, justify="left")
        self.ov_error_label.grid(row=4, column=0, sticky="w", padx=0, pady=(8, 0))
        self.ov_error_label.grid_remove()

        hint = ttk.Label(
            page,
            text="提示：关闭窗口只会隐藏到托盘，程序继续在后台运行；只有「退出程序」才会真正结束。",
            foreground=HINT_COLOR,
            wraplength=820,
            justify="left",
        )
        hint.grid(row=5, column=0, sticky="w", padx=0, pady=(6, 0))
        self.ov_hint_label = hint

    # ---------------------------------------------------------------- 页 2 白名单
    def _build_page_whitelist(self) -> None:
        page = self.page_whitelist
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(1, weight=1)
        page.grid_rowconfigure(0, weight=0)

        toolbar = ttk.Frame(page)
        toolbar.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 8))
        ttk.Label(toolbar, text="搜索：").pack(side="left")
        self.entry_search = ttk.Entry(toolbar, textvariable=self.var_search, width=26)
        self.entry_search.pack(side="left")
        ttk.Label(toolbar, text="（输入即过滤）", foreground=HINT_COLOR).pack(side="left", padx=(4, 0))
        self.btn_refresh_friends = SmoothButton(toolbar, text="刷新好友列表", command=self._on_refresh_friends)
        self.btn_refresh_friends.pack(side="left", padx=(14, 0))
        self.white_count_label = ttk.Label(toolbar, text="白名单：0 位好友", foreground=OK_COLOR)
        self.white_count_label.pack(side="right")

        tree_area = ttk.Frame(page)
        tree_area.grid(row=1, column=0, sticky="nsew", padx=14)
        tree_area.grid_rowconfigure(0, weight=1)
        tree_area.grid_columnconfigure(0, weight=3)
        tree_area.grid_columnconfigure(2, weight=2)

        left_frame = ttk.LabelFrame(tree_area, text="全部好友", padding=4)
        left_frame.grid(row=0, column=0, sticky="nsew")
        self.tv_all = self._make_friend_tree(left_frame)
        self.tv_all.bind("<Double-1>", self._on_all_double_click, add="+")

        middle = ttk.Frame(tree_area)
        middle.grid(row=0, column=1, sticky="ns", padx=6)
        middle.grid_rowconfigure(0, weight=1)
        middle.grid_rowconfigure(3, weight=1)
        self.btn_add_friend = IconButton(
            middle, symbol="arrow_right", tooltip="添加选中的好友到白名单",
            command=self._on_add_selected, kind="accent", size=34)
        self.btn_add_friend.grid(row=1, column=0, pady=(4, 6))
        self.btn_remove_friend = IconButton(
            middle, symbol="arrow_left", tooltip="从白名单移除选中的好友",
            command=self._on_remove_selected, kind="ghost", size=34)
        self.btn_remove_friend.grid(row=2, column=0, pady=(0, 4))

        right_frame = ttk.LabelFrame(tree_area, text="白名单（只回复这些人）", padding=4)
        right_frame.grid(row=0, column=2, sticky="nsew")
        self.tv_white = self._make_friend_tree(right_frame)
        self.tv_white.bind("<Double-1>", self._on_white_double_click, add="+")

        hint = ttk.Label(
            page,
            text="提示：双击左侧好友可添加、双击右侧好友可移除；点「保存并应用」后白名单才会写入配置。",
            foreground=HINT_COLOR,
        )
        hint.grid(row=2, column=0, sticky="w", padx=14, pady=(8, 10))

        self.var_search.trace_add("write", lambda *args: self._rebuild_all_tree())

    def _make_friend_tree(self, parent: Any) -> ttk.Treeview:
        parent.grid_rowconfigure(0, weight=1)
        parent.grid_columnconfigure(0, weight=1)
        tree = ttk.Treeview(
            parent,
            columns=("name", "remark", "wxid"),
            show="headings",
            selectmode="extended",
            height=15,
        )
        tree.heading("name", text="名称")
        tree.heading("remark", text="备注")
        tree.heading("wxid", text="微信号")
        tree.column("name", width=100, anchor="w", stretch=True)
        tree.column("remark", width=85, anchor="w", stretch=True)
        tree.column("wxid", width=130, anchor="w", stretch=True)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        return tree

    # ---------------------------------------------------------------- 开关辅助
    def _make_switch(
        self,
        parent: Any,
        variable: tk.BooleanVar,
        label: str,
        command: Optional[Callable[[], None]] = None,
    ) -> "_SwitchRow":
        """创建「苹果开关 + 说明文字」行，返回一个可 .invoke()/.get() 的包装。"""
        return _SwitchRow(parent, variable, label, command)

    # ---------------------------------------------------------------- 页 3 性格与格式
    def _build_page_persona(self) -> None:
        body = self.scroll_persona.body
        body.grid_columnconfigure(1, weight=1)
        family = self._font_family

        ttk.Label(body, text="性格风格：").grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.combo_preset = ttk.Combobox(
            body,
            textvariable=self.var_preset,
            values=list(PERSONALITY_PRESETS.keys()),
            state="readonly",
            width=16,
        )
        self.combo_preset.grid(row=0, column=1, sticky="w", pady=(0, 6))
        self.combo_preset.bind("<<ComboboxSelected>>", self._on_preset_changed, add="+")

        ttk.Label(body, text="补充说明（预设之外的性格细节，可留空）").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(4, 2)
        )
        text_frame = ttk.Frame(body)
        text_frame.grid(row=2, column=0, columnspan=2, sticky="ew")
        text_frame.grid_columnconfigure(0, weight=1)
        self.txt_custom = tk.Text(
            text_frame,
            height=4,
            width=70,
            wrap="word",
            font=(family, 10),
            relief="solid",
            borderwidth=1,
            highlightthickness=0,
        )
        self.txt_custom.grid(row=0, column=0, sticky="ew")
        custom_scroll = ttk.Scrollbar(text_frame, orient="vertical", command=self.txt_custom.yview)
        custom_scroll.grid(row=0, column=1, sticky="ns")
        self.txt_custom.configure(yscrollcommand=custom_scroll.set)
        ttk.Label(
            body,
            text="选择「自定义」时，这里填写完整的性格描述（保存前会校验不能为空）。",
            foreground=HINT_COLOR,
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))

        fmt = ttk.LabelFrame(body, text="消息格式", padding=(12, 8))
        fmt.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(16, 0))
        fmt.grid_columnconfigure(1, weight=1)
        ttk.Label(fmt, text="每条最多字数：").grid(row=0, column=0, sticky="w", pady=3)
        self.spin_max_chars = ttk.Spinbox(
            fmt, from_=1, to=2000, textvariable=self.var_max_chars, width=8, command=self._mark_dirty
        )
        self.spin_max_chars.grid(row=0, column=1, sticky="w", pady=3)
        ttk.Label(fmt, text="允许表情符号：").grid(row=1, column=0, sticky="w", pady=3)
        self.chk_allow_emoji = self._make_switch(
            fmt, self.var_allow_emoji, "允许在回复里使用表情符号", self._mark_dirty)
        self.chk_allow_emoji.grid(row=1, column=1, sticky="w", pady=3)
        ttk.Label(fmt, text="拆分成几条气泡：").grid(row=2, column=0, sticky="w", pady=3)
        self.spin_max_bubbles = ttk.Spinbox(
            fmt, from_=1, to=6, textvariable=self.var_max_bubbles, width=8, command=self._mark_dirty
        )
        self.spin_max_bubbles.grid(row=2, column=1, sticky="w", pady=3)
        ttk.Label(fmt, text="风格补充：").grid(row=3, column=0, sticky="w", pady=3)
        self.entry_style_hint = ttk.Entry(fmt, textvariable=self.var_style_hint, width=50)
        self.entry_style_hint.grid(row=3, column=1, sticky="ew", pady=3)

    # ---------------------------------------------------------------- 页 4 禁语与停止规则
    def _build_page_forbidden(self) -> None:
        body = self.scroll_forbidden.body
        body.grid_columnconfigure(1, weight=1)
        family = self._font_family

        forbidden = ttk.LabelFrame(body, text="禁止词句", padding=(12, 8))
        forbidden.grid(row=0, column=0, columnspan=2, sticky="ew")
        forbidden.grid_columnconfigure(0, weight=1)
        ttk.Label(forbidden, text="禁止出现的词句（每行一条）").grid(row=0, column=0, sticky="w")
        text_frame = ttk.Frame(forbidden)
        text_frame.grid(row=1, column=0, sticky="ew", pady=(4, 6))
        text_frame.grid_columnconfigure(0, weight=1)
        self.txt_forbidden = tk.Text(
            text_frame,
            height=6,
            width=60,
            wrap="none",
            font=(family, 10),
            relief="solid",
            borderwidth=1,
            highlightthickness=0,
        )
        self.txt_forbidden.grid(row=0, column=0, sticky="ew")
        forbidden_scroll = ttk.Scrollbar(text_frame, orient="vertical", command=self.txt_forbidden.yview)
        forbidden_scroll.grid(row=0, column=1, sticky="ns")
        self.txt_forbidden.configure(yscrollcommand=forbidden_scroll.set)
        retry_row = ttk.Frame(forbidden)
        retry_row.grid(row=2, column=0, sticky="w")
        ttk.Label(retry_row, text="命中后重试次数：").pack(side="left")
        self.spin_max_retries = ttk.Spinbox(
            retry_row, from_=0, to=5, textvariable=self.var_max_retries, width=8, command=self._mark_dirty
        )
        self.spin_max_retries.pack(side="left", padx=(0, 6))
        ttk.Label(retry_row, text="（生成内容命中禁语时重试几次，0 表示不重试）", foreground=HINT_COLOR).pack(side="left")

        control = ttk.LabelFrame(body, text="停止与接管规则", padding=(12, 8))
        control.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(16, 0))
        control.grid_columnconfigure(1, weight=1)
        ttk.Label(control, text="停止短语：").grid(row=0, column=0, sticky="w", pady=3)
        self.entry_stop_phrase = ttk.Entry(control, textvariable=self.var_stop_phrase, width=24)
        self.entry_stop_phrase.grid(row=0, column=1, sticky="w", pady=3)
        ttk.Label(control, text="我发消息后多少分钟无消息自动恢复：").grid(row=1, column=0, sticky="w", pady=3)
        self.spin_resume_after = ttk.Spinbox(
            control, from_=1, to=1440, textvariable=self.var_resume_after, width=8, command=self._mark_dirty
        )
        self.spin_resume_after.grid(row=1, column=1, sticky="w", pady=3)
        ttk.Label(control, text="手动回复后暂停对该好友的自动回复：").grid(row=2, column=0, sticky="w", pady=3)
        self.chk_manual_takeover = self._make_switch(
            control, self.var_manual_takeover,
            "开启（你自己回复后，插件这段时间内不接管该好友）", self._mark_dirty)
        self.chk_manual_takeover.grid(row=2, column=1, sticky="w", pady=3)
        ttk.Label(control, text="接管分钟数：").grid(row=3, column=0, sticky="w", pady=3)
        self.spin_takeover_minutes = ttk.Spinbox(
            control, from_=1, to=1440, textvariable=self.var_takeover_minutes, width=8, command=self._mark_dirty
        )
        self.spin_takeover_minutes.grid(row=3, column=1, sticky="w", pady=3)

        ttk.Label(
            body,
            text=(
                "说明：停止短语需要由你本人在微信里发给插件；收到后插件进入暂停，暂停期间不会回复任何人，"
                "但程序不会退出。手动回复后的接管同理，到时间会自动恢复。"
            ),
            foreground=HINT_COLOR,
            wraplength=760,
            justify="left",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(12, 0))

    # ---------------------------------------------------------------- 页 5 大模型
    def _build_page_llm(self) -> None:
        body = self.scroll_llm.body
        body.grid_columnconfigure(1, weight=1)

        frame = ttk.LabelFrame(body, text="大模型接口", padding=(12, 10))
        frame.grid(row=0, column=0, columnspan=2, sticky="ew")
        frame.grid_columnconfigure(1, weight=1)

        ttk.Label(frame, text="API 地址：").grid(row=0, column=0, sticky="w", pady=3)
        self.entry_base_url = ttk.Entry(frame, textvariable=self.var_base_url, width=60)
        self.entry_base_url.grid(row=0, column=1, sticky="ew", pady=3)

        ttk.Label(frame, text="API Key：").grid(row=1, column=0, sticky="w", pady=3)
        key_row = ttk.Frame(frame)
        key_row.grid(row=1, column=1, sticky="ew", pady=3)
        key_row.grid_columnconfigure(0, weight=1)
        self.entry_api_key = ttk.Entry(key_row, textvariable=self.var_api_key, width=60, show="*")
        self.entry_api_key.grid(row=0, column=0, sticky="ew")
        self.chk_show_key = self._make_switch(
            key_row, self.var_show_key, "显示", self._on_toggle_key_visible)
        self.chk_show_key.grid(row=0, column=1, sticky="w", padx=(8, 0))

        ttk.Label(frame, text="模型：").grid(row=2, column=0, sticky="w", pady=3)
        self.entry_model = ttk.Entry(frame, textvariable=self.var_model, width=30)
        self.entry_model.grid(row=2, column=1, sticky="w", pady=3)

        ttk.Label(frame, text="temperature：").grid(row=3, column=0, sticky="w", pady=3)
        self.spin_temperature = ttk.Spinbox(
            frame, from_=0, to=2, increment=0.1, textvariable=self.var_temperature, width=8,
            command=self._mark_dirty,
        )
        self.spin_temperature.grid(row=3, column=1, sticky="w", pady=3)

        ttk.Label(frame, text="max_tokens：").grid(row=4, column=0, sticky="w", pady=3)
        self.spin_max_tokens = ttk.Spinbox(
            frame, from_=16, to=4000, increment=10, textvariable=self.var_max_tokens, width=10,
            command=self._mark_dirty,
        )
        self.spin_max_tokens.grid(row=4, column=1, sticky="w", pady=3)

        ttk.Label(frame, text="超时(秒)：").grid(row=5, column=0, sticky="w", pady=3)
        self.spin_timeout = ttk.Spinbox(
            frame, from_=5, to=120, textvariable=self.var_timeout, width=8, command=self._mark_dirty
        )
        self.spin_timeout.grid(row=5, column=1, sticky="w", pady=3)

        test_row = ttk.Frame(body)
        test_row.grid(row=1, column=0, columnspan=2, sticky="w", pady=(14, 0))
        self.btn_test_llm = SmoothButton(test_row, text="测试连接", command=self._on_test_llm)
        self.btn_test_llm.pack(side="left")
        self.lbl_llm_result = ttk.Label(test_row, text="尚未测试", foreground=HINT_COLOR)
        self.lbl_llm_result.pack(side="left", padx=(12, 0))

        ttk.Label(
            body,
            text="说明：测试连接使用当前界面填写的参数（不需要先保存），结果只在本机显示。",
            foreground=HINT_COLOR,
            wraplength=760,
            justify="left",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(10, 0))

    # ---------------------------------------------------------------- 页 6 回复行为
    def _build_page_reply(self) -> None:
        body = self.scroll_reply.body
        body.grid_columnconfigure(1, weight=1)

        delay = ttk.LabelFrame(body, text="回复延迟", padding=(12, 8))
        delay.grid(row=0, column=0, columnspan=2, sticky="ew")
        delay.grid_columnconfigure(1, weight=1)
        ttk.Label(delay, text="最短延迟(秒)：").grid(row=0, column=0, sticky="w", pady=3)
        self.spin_min_delay = ttk.Spinbox(
            delay, from_=0, to=600, increment=0.5, textvariable=self.var_min_delay, width=8,
            command=self._mark_dirty,
        )
        self.spin_min_delay.grid(row=0, column=1, sticky="w", pady=3)
        ttk.Label(delay, text="最长延迟(秒)：").grid(row=1, column=0, sticky="w", pady=3)
        self.spin_max_delay = ttk.Spinbox(
            delay, from_=0, to=600, increment=0.5, textvariable=self.var_max_delay, width=8,
            command=self._mark_dirty,
        )
        self.spin_max_delay.grid(row=1, column=1, sticky="w", pady=3)

        combine = ttk.LabelFrame(body, text="消息合并与间隔", padding=(12, 8))
        combine.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        combine.grid_columnconfigure(1, weight=1)
        ttk.Label(combine, text="合并连续消息等待(秒)：").grid(row=0, column=0, sticky="w", pady=3)
        self.spin_coalesce = ttk.Spinbox(
            combine, from_=0, to=60, increment=0.1, textvariable=self.var_coalesce, width=8,
            command=self._mark_dirty,
        )
        self.spin_coalesce.grid(row=0, column=1, sticky="w", pady=3)
        ttk.Label(combine, text="同一好友两次回复间隔(秒)：").grid(row=1, column=0, sticky="w", pady=3)
        self.spin_per_chat_interval = ttk.Spinbox(
            combine, from_=0, to=3600, increment=1, textvariable=self.var_per_chat_interval, width=10,
            command=self._mark_dirty,
        )
        self.spin_per_chat_interval.grid(row=1, column=1, sticky="w", pady=3)

        limits = ttk.LabelFrame(body, text="频率与上下文", padding=(12, 8))
        limits.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        limits.grid_columnconfigure(1, weight=1)
        ttk.Label(limits, text="每小时最多回复次数：").grid(row=0, column=0, sticky="w", pady=3)
        self.spin_max_per_hour = ttk.Spinbox(
            limits, from_=1, to=1000, textvariable=self.var_max_per_hour, width=8, command=self._mark_dirty
        )
        self.spin_max_per_hour.grid(row=0, column=1, sticky="w", pady=3)
        ttk.Label(limits, text="上下文消息条数：").grid(row=1, column=0, sticky="w", pady=3)
        self.spin_context_messages = ttk.Spinbox(
            limits, from_=0, to=100, textvariable=self.var_context_messages, width=8, command=self._mark_dirty
        )
        self.spin_context_messages.grid(row=1, column=1, sticky="w", pady=3)

        stickers = ttk.LabelFrame(body, text="本地表情包（直接发图片）", padding=(12, 8))
        stickers.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        stickers.grid_columnconfigure(1, weight=1)
        self.chk_stickers = self._make_switch(
            stickers, self.var_stickers_enabled,
            "文字回复后，按语境从「表情包」文件夹搭一张图片直接发送", self._mark_dirty)
        self.chk_stickers.grid(row=0, column=0, columnspan=3, sticky="w", pady=3)
        ttk.Label(stickers, text="触发概率(%)：").grid(row=1, column=0, sticky="w", pady=3)
        self.spin_sticker_chance = ttk.Spinbox(
            stickers, from_=0, to=100, increment=10,
            textvariable=self.var_sticker_chance, width=8,
            command=self._mark_dirty,
        )
        self.spin_sticker_chance.grid(row=1, column=1, sticky="w", pady=3)
        ttk.Button(
            stickers, text="打开表情包文件夹",
            command=self._open_sticker_folder,
        ).grid(row=1, column=2, sticky="e", pady=3)
        ttk.Label(
            stickers,
            text="图片放在程序目录的「表情包」文件夹（支持 jpg/png/webp/gif）。概率命中后，"
                 "再由大模型从文件夹里挑一张最贴合语境的直接发出去（宁缺毋滥，最多一张）；"
                 "拿不准或发送失败时只保留文字回复。",
            foreground=HINT_COLOR,
            wraplength=780,
            justify="left",
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))

        options = ttk.Frame(body)
        options.grid(row=5, column=0, columnspan=2, sticky="w", pady=(12, 0))
        self.chk_only_text = self._make_switch(
            options, self.var_only_text, "只回复文本消息", self._mark_dirty)
        self.chk_only_text.pack(side="left")
        self.chk_skip_startup_backlog = self._make_switch(
            options, self.var_skip_startup_backlog, "启动时跳过历史消息", self._mark_dirty)
        self.chk_skip_startup_backlog.pack(side="left", padx=(18, 0))
        self.chk_test_mode = self._make_switch(
            options, self.var_test_mode, "测试模式", self._on_test_mode_toggled)
        self.chk_test_mode.pack(side="left", padx=(18, 0))

        self.lbl_test_mode_hint = ttk.Label(
            body,
            text="测试模式：临时解除「防止两个微信账号互刷」的保护——本机另一个已登录微信号"
                 "发来的消息也会被自动回复，两个号可能来回对话、消耗 API 额度。仅用于测试，"
                 "测试完请立刻关闭。",
            foreground=WARN_COLOR,
            wraplength=780,
            justify="left",
        )
        self.lbl_test_mode_hint.grid(row=6, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self.lbl_test_mode_hint.grid_remove()

        ttk.Label(
            body,
            text="说明：延迟值支持小数；修改后需要点「保存并应用」才会生效。",
            foreground=HINT_COLOR,
        ).grid(row=7, column=0, columnspan=2, sticky="w", pady=(12, 0))

    # ---------------------------------------------------------------- 页 7 待办
    def _build_page_todo(self) -> None:
        body = self.scroll_todo.body
        body.grid_columnconfigure(0, weight=1)

        # ---- 工具栏：启用 / 用大模型判断 / 刷新 / 计数
        toolbar = ttk.Frame(body)
        toolbar.grid(row=0, column=0, sticky="ew")
        self.chk_todo_enabled = self._make_switch(
            toolbar, self.var_todo_enabled, "启用待办提取", self._mark_dirty)
        self.chk_todo_enabled.pack(side="left")
        self.chk_todo_use_llm = self._make_switch(
            toolbar, self.var_todo_use_llm, "用大模型判断", self._mark_dirty)
        self.chk_todo_use_llm.pack(side="left", padx=(10, 0))
        ttk.Label(toolbar, text="关闭则只用本地规则判断", foreground=HINT_COLOR).pack(
            side="left", padx=(4, 0)
        )
        self.btn_refresh_todo = SmoothButton(toolbar, text="刷新", command=self._on_refresh_todo_page)
        self.btn_refresh_todo.pack(side="left", padx=(12, 0))
        self.todo_count_label = ttk.Label(toolbar, text="待办：0 条（未完成 0）", foreground=OK_COLOR)
        self.todo_count_label.pack(side="right")

        # ---- 待办清单
        todo_frame = ttk.LabelFrame(body, text="待办清单", padding=(10, 6))
        todo_frame.grid(row=1, column=0, sticky="ew", pady=(6, 8))
        todo_frame.grid_columnconfigure(0, weight=1)

        todo_holder = ttk.Frame(todo_frame)
        todo_holder.grid(row=0, column=0, sticky="ew")
        todo_holder.grid_columnconfigure(0, weight=1)
        self.tv_todos = ttk.Treeview(
            todo_holder,
            columns=tuple(name for name, _text, _width in _TODO_COLUMNS),
            show="headings",
            selectmode="extended",
            height=5,
        )
        for name, text, width in _TODO_COLUMNS:
            self.tv_todos.heading(name, text=text)
            self.tv_todos.column(
                name,
                width=width,
                minwidth=40,
                anchor="center" if name in ("status", "source", "msg_time_fmt") else "w",
                stretch=(name == "title"),
            )
        todo_scroll = ttk.Scrollbar(todo_holder, orient="vertical", command=self.tv_todos.yview)
        self.tv_todos.configure(yscrollcommand=todo_scroll.set)
        self.tv_todos.grid(row=0, column=0, sticky="ew")
        todo_scroll.grid(row=0, column=1, sticky="ns")
        self.tv_todos.bind("<Double-1>", self._on_todo_double_click, add="+")

        todo_buttons = ttk.Frame(todo_frame)
        todo_buttons.grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.btn_todo_mark_done = SmoothButton(
            todo_buttons, text="标记完成", command=lambda: self._on_todo_mark(True)
        )
        self.btn_todo_mark_done.pack(side="left")
        self.btn_todo_mark_undo = SmoothButton(
            todo_buttons, text="标记未完成", command=lambda: self._on_todo_mark(False)
        )
        self.btn_todo_mark_undo.pack(side="left", padx=(6, 0))
        self.btn_todo_delete = SmoothButton(todo_buttons, text="删除", command=self._on_todo_delete)
        self.btn_todo_delete.pack(side="left", padx=(6, 0))
        self.btn_todo_add = SmoothButton(todo_buttons, text="手动添加…", command=self._on_todo_add_manual)
        self.btn_todo_add.pack(side="left", padx=(6, 0))
        self.btn_todo_clear_done = SmoothButton(
            todo_buttons, text="清除已完成", command=self._on_todo_clear_done
        )
        self.btn_todo_clear_done.pack(side="left", padx=(6, 0))
        self.btn_todo_refresh = SmoothButton(
            todo_buttons, text="刷新清单", command=self._refresh_todo_items
        )
        self.btn_todo_refresh.pack(side="left", padx=(6, 0))

        # ---- 群聊白名单
        group_frame = ttk.LabelFrame(
            body, text="群聊白名单（只有这里列出的群才会提取待办）", padding=(10, 6)
        )
        group_frame.grid(row=2, column=0, sticky="ew")
        group_frame.grid_columnconfigure(0, weight=1)

        search_row = ttk.Frame(group_frame)
        search_row.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(search_row, text="搜索：").pack(side="left")
        self.entry_group_search = ttk.Entry(search_row, textvariable=self.var_group_search, width=20)
        self.entry_group_search.pack(side="left")
        ttk.Label(search_row, text="（输入即过滤）", foreground=HINT_COLOR).pack(side="left", padx=(4, 0))
        self.btn_refresh_groups = SmoothButton(
            search_row, text="刷新群列表", command=self._refresh_todo_groups
        )
        self.btn_refresh_groups.pack(side="left", padx=(14, 0))
        self.group_count_label = ttk.Label(search_row, text="已监听：0 个群", foreground=OK_COLOR)
        self.group_count_label.pack(side="right")

        tree_area = ttk.Frame(group_frame)
        tree_area.grid(row=1, column=0, sticky="ew")
        tree_area.grid_columnconfigure(0, weight=3)
        tree_area.grid_columnconfigure(2, weight=2)

        left_frame = ttk.LabelFrame(tree_area, text="全部群聊", padding=4)
        left_frame.grid(row=0, column=0, sticky="ew")
        left_frame.grid_columnconfigure(0, weight=1)
        self.tv_groups_all = ttk.Treeview(
            left_frame,
            columns=("name", "user", "accounts"),
            show="headings",
            selectmode="extended",
            height=4,
        )
        self.tv_groups_all.heading("name", text="群名")
        self.tv_groups_all.column("name", width=170, minwidth=70, anchor="w", stretch=True)
        self.tv_groups_all.heading("user", text="群ID")
        self.tv_groups_all.column("user", width=110, minwidth=60, anchor="w")
        self.tv_groups_all.heading("accounts", text="账号")
        self.tv_groups_all.column("accounts", width=90, minwidth=50, anchor="w")
        all_scroll = ttk.Scrollbar(left_frame, orient="vertical", command=self.tv_groups_all.yview)
        self.tv_groups_all.configure(yscrollcommand=all_scroll.set)
        self.tv_groups_all.grid(row=0, column=0, sticky="ew")
        all_scroll.grid(row=0, column=1, sticky="ns")
        self.tv_groups_all.bind("<Double-1>", self._on_group_all_double_click, add="+")

        middle_frame = ttk.Frame(tree_area)
        middle_frame.grid(row=0, column=1, sticky="ns", padx=6)
        middle_frame.grid_rowconfigure(0, weight=1)
        middle_frame.grid_rowconfigure(3, weight=1)
        self.btn_add_group = IconButton(
            middle_frame, symbol="arrow_right", tooltip="添加选中的群到监听白名单",
            command=self._on_add_group_selected, kind="accent", size=34)
        self.btn_add_group.grid(row=1, column=0, pady=(4, 6))
        self.btn_remove_group = IconButton(
            middle_frame, symbol="arrow_left", tooltip="从监听白名单移除选中的群",
            command=self._on_remove_group_selected, kind="ghost", size=34)
        self.btn_remove_group.grid(row=2, column=0, pady=(0, 4))

        right_frame = ttk.LabelFrame(tree_area, text="已监听的群", padding=4)
        right_frame.grid(row=0, column=2, sticky="ew")
        right_frame.grid_columnconfigure(0, weight=1)
        self.tv_groups_watched = ttk.Treeview(
            right_frame,
            columns=("name", "user"),
            show="headings",
            selectmode="extended",
            height=4,
        )
        self.tv_groups_watched.heading("name", text="群名")
        self.tv_groups_watched.column("name", width=170, minwidth=70, anchor="w", stretch=True)
        self.tv_groups_watched.heading("user", text="群ID")
        self.tv_groups_watched.column("user", width=110, minwidth=60, anchor="w")
        watched_scroll = ttk.Scrollbar(
            right_frame, orient="vertical", command=self.tv_groups_watched.yview
        )
        self.tv_groups_watched.configure(yscrollcommand=watched_scroll.set)
        self.tv_groups_watched.grid(row=0, column=0, sticky="ew")
        watched_scroll.grid(row=0, column=1, sticky="ns")
        self.tv_groups_watched.bind("<Double-1>", self._on_group_watched_double_click, add="+")

        ttk.Label(
            body,
            text="提示：只有「待办」页群聊白名单里的群，才会读取新消息并提取通知。",
            foreground=HINT_COLOR,
        ).grid(row=3, column=0, sticky="w", pady=(8, 0))
        self.var_group_search.trace_add("write", lambda *_args: self._rebuild_groups_all_tree())

    def _update_test_mode_hint(self) -> None:
        hint = getattr(self, "lbl_test_mode_hint", None)
        if hint is None:
            return
        try:
            if bool(self.var_test_mode.get()):
                hint.grid()
            else:
                hint.grid_remove()
        except tk.TclError:
            pass

    def _on_test_mode_toggled(self) -> None:
        self._update_test_mode_hint()
        self._mark_dirty()
        if bool(self.var_test_mode.get()):
            # 勾选时把「回复行为」页滚到底，保证用户能看到橙色警告
            try:
                self.root.after(30, self._scroll_reply_to_bottom)
            except tk.TclError:
                pass

    def _scroll_reply_to_bottom(self) -> None:
        try:
            self.scroll_reply.canvas.update_idletasks()
            self.scroll_reply.canvas.yview_moveto(1.0)
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- 底部日志
    def _build_log_area(self) -> None:
        family = self._font_family
        wrap = ttk.Frame(self.root)
        wrap.grid(row=3, column=0, sticky="ew", padx=10, pady=(2, 2))
        wrap.grid_columnconfigure(0, weight=1)
        self.log_wrap = wrap

        header = ttk.Frame(wrap)
        header.grid(row=0, column=0, sticky="ew")
        ttk.Label(header, text="运行日志", font=(family, 9, "bold")).pack(side="left")
        self.btn_toggle_log = SmoothButton(
            header, text="展开日志" if self._log_collapsed else "收起日志",
            width=9, command=self._toggle_log)
        self.btn_toggle_log.pack(side="right")
        ttk.Label(
            header,
            text="（每 0.5 秒刷新，最多保留 {} 行）".format(MAX_LOG_LINES),
            foreground=HINT_COLOR,
        ).pack(side="right", padx=(0, 8))

        body = ttk.Frame(wrap)
        body.grid(row=1, column=0, sticky="ew", pady=(2, 0))
        body.grid_columnconfigure(0, weight=1)
        self.log_body = body
        self.log_text = tk.Text(
            body,
            height=7,
            wrap="word",
            state="disabled",
            font=(family, -11),
            relief="flat",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=ui_theme.BORDER,
            highlightcolor=ui_theme.ACCENT,
            background=LOG_BG,
            foreground=ui_theme.LOG_FG,
            insertbackground=ui_theme.ACCENT,
            selectbackground=ui_theme.ACCENT_DIM,
            selectforeground=ui_theme.TREE_SEL_FG,
            padx=8,
            pady=6,
        )
        self.log_text.grid(row=0, column=0, sticky="ew")
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=self.log_text.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scrollbar.set)
        self.log_text.tag_configure("ERROR", foreground=ERROR_COLOR)
        self.log_text.tag_configure("WARNING", foreground=WARN_COLOR)
        self.log_text.tag_configure("INFO", foreground="#AEB8C6")
        if self._log_collapsed:
            self.log_body.grid_remove()

    # ---------------------------------------------------------------- 底部按钮条
    def _build_bottom_bar(self) -> None:
        family = self._font_family
        bar = ttk.Frame(self.root, padding=(10, 2, 10, 8))
        bar.grid(row=5, column=0, sticky="ew")
        bar.grid_columnconfigure(0, weight=1)
        self.bottom_bar = bar

        self.footer_label = ttk.Label(bar, text="就绪", foreground=HINT_COLOR, anchor="w")
        self.footer_label.grid(row=0, column=0, sticky="ew")

        buttons = ttk.Frame(bar)
        buttons.grid(row=0, column=1, sticky="e")

        # 次要操作图形化（图标按钮 + tooltip）
        self.btn_quit = IconButton(
            buttons, symbol="logout", tooltip="退出程序",
            command=self.quit_app, kind="danger", size=32)
        self.btn_quit.pack(side="right", padx=(8, 0))
        self.btn_open_logs = IconButton(
            buttons, symbol="doc", tooltip="打开日志文件夹",
            command=self._open_log_folder, kind="ghost", size=32)
        self.btn_open_logs.pack(side="right", padx=(4, 0))
        self.btn_open_config = IconButton(
            buttons, symbol="folder", tooltip="打开配置文件夹",
            command=self._open_config_folder, kind="ghost", size=32)
        self.btn_open_config.pack(side="right", padx=(4, 0))
        self.btn_reload = IconButton(
            buttons, symbol="refresh", tooltip="重新载入配置",
            command=self._on_reload, kind="ghost", size=32)
        self.btn_reload.pack(side="right", padx=(4, 0))
        # 主操作：保存并应用（iOS 蓝实底文字按钮）
        self.btn_save = SmoothButton(
            buttons,
            text="保存并应用",
            command=self._on_save,
            kind="accent",
            font=(family, 10, "bold"),
            padx=18,
            pady=5,
        )
        self.btn_save.pack(side="right", padx=(12, 0))

    # ==================================================================
    # 表单加载 / 收集
    # ==================================================================
    @staticmethod
    def _merged_config(cfg: Any) -> Dict[str, Any]:
        merged = copy.deepcopy(DEFAULT_CONFIG)
        if not isinstance(cfg, dict):
            return merged
        for key, value in cfg.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key].update(copy.deepcopy(value))
            else:
                merged[key] = copy.deepcopy(value)
        return merged

    def _read_config(self) -> Dict[str, Any]:
        try:
            cfg = self.controller.get_config()
        except Exception:
            LOG.exception("读取配置失败")
            return copy.deepcopy(DEFAULT_CONFIG)
        return cfg if isinstance(cfg, dict) else copy.deepcopy(DEFAULT_CONFIG)

    def _load_form(self, cfg: Any) -> None:
        self._loading_form = True
        try:
            merged = self._merged_config(cfg)
            self._cfg = copy.deepcopy(merged)

            persona = merged.get("personality") or {}
            self.var_preset.set(str(persona.get("preset") or DEFAULT_CONFIG["personality"]["preset"]))
            self._set_text_content(self.txt_custom, str(persona.get("custom") or ""))

            fmt = merged.get("format") or {}
            self.var_max_chars.set(str(fmt.get("max_chars", DEFAULT_CONFIG["format"]["max_chars"])))
            self.var_allow_emoji.set(bool(fmt.get("allow_emoji", True)))
            self.var_max_bubbles.set(str(fmt.get("max_bubbles", DEFAULT_CONFIG["format"]["max_bubbles"])))
            self.var_style_hint.set(str(fmt.get("style_hint") or ""))

            forbidden = merged.get("forbidden") or {}
            phrases = forbidden.get("phrases") or []
            if not isinstance(phrases, (list, tuple)):
                phrases = [str(phrases)]
            self._set_text_content(self.txt_forbidden, "\n".join(str(p) for p in phrases))
            self.var_max_retries.set(str(forbidden.get("max_retries", 1)))

            control = merged.get("control") or {}
            self.var_stop_phrase.set(str(control.get("stop_phrase") or DEFAULT_CONFIG["control"]["stop_phrase"]))
            self.var_resume_after.set(
                str(control.get("resume_after_minutes", DEFAULT_CONFIG["control"]["resume_after_minutes"]))
            )
            self.var_manual_takeover.set(bool(control.get("manual_takeover", True)))
            self.var_takeover_minutes.set(
                str(control.get("manual_takeover_minutes", DEFAULT_CONFIG["control"]["manual_takeover_minutes"]))
            )

            llm = merged.get("llm") or {}
            self.var_base_url.set(str(llm.get("base_url") or DEFAULT_CONFIG["llm"]["base_url"]))
            self.var_api_key.set(str(llm.get("api_key") or ""))
            self.var_model.set(str(llm.get("model") or DEFAULT_CONFIG["llm"]["model"]))
            self.var_temperature.set(str(llm.get("temperature", DEFAULT_CONFIG["llm"]["temperature"])))
            self.var_max_tokens.set(str(llm.get("max_tokens", DEFAULT_CONFIG["llm"]["max_tokens"])))
            self.var_timeout.set(str(llm.get("timeout", DEFAULT_CONFIG["llm"]["timeout"])))
            self._on_toggle_key_visible(mark_dirty=False)

            reply = merged.get("reply") or {}
            self.var_min_delay.set(str(reply.get("min_delay_seconds", 2.0)))
            self.var_max_delay.set(str(reply.get("max_delay_seconds", 8.0)))
            self.var_coalesce.set(str(reply.get("coalesce_seconds", 1.5)))
            self.var_per_chat_interval.set(str(reply.get("per_chat_min_interval_seconds", 60.0)))
            self.var_max_per_hour.set(str(reply.get("max_replies_per_hour", 20)))
            self.var_context_messages.set(str(reply.get("context_messages", 12)))
            self.var_only_text.set(bool(reply.get("only_text", True)))
            self.var_skip_startup_backlog.set(bool(reply.get("skip_startup_backlog", True)))
            self.var_test_mode.set(bool(reply.get("test_mode", False)))
            self._update_test_mode_hint()

            stickers = merged.get("stickers") or {}
            if not isinstance(stickers, dict):
                stickers = {}
            self.var_stickers_enabled.set(bool(stickers.get("enabled", True)))
            try:
                chance_percent = int(round(float(stickers.get("chance", 0.7) or 0) * 100))
            except (TypeError, ValueError):
                chance_percent = 70
            self.var_sticker_chance.set(str(max(0, min(100, chance_percent))))

            whitelist = merged.get("whitelist") or {}
            friends = whitelist.get("friends") if isinstance(whitelist, dict) else {}
            self._white = self._normalize_friends(friends)
            self._rebuild_white_tree()
            self._rebuild_all_tree()

            todo = merged.get("todo") or {}
            if not isinstance(todo, dict):
                todo = {}
            self.var_todo_enabled.set(bool(todo.get("enabled", True)))
            self.var_todo_use_llm.set(bool(todo.get("use_llm", True)))
            self._groups_watched = self._normalize_friends(todo.get("groups"))
            self._rebuild_groups_watched_tree()
            self._rebuild_groups_all_tree()
        finally:
            self._loading_form = False

    @staticmethod
    def _normalize_friends(friends: Any) -> Dict[str, Dict[str, str]]:
        white: Dict[str, Dict[str, str]] = {}
        if isinstance(friends, dict):
            for username, info in friends.items():
                username = str(username or "").strip()
                if not username:
                    continue
                info = info if isinstance(info, dict) else {}
                white[username] = {
                    "display_name": str(info.get("display_name") or ""),
                    "remark": str(info.get("remark") or ""),
                    "nick_name": str(info.get("nick_name") or ""),
                }
        elif isinstance(friends, (list, tuple)):
            for username in friends:
                username = str(username or "").strip()
                if username:
                    white[username] = {"display_name": username, "remark": "", "nick_name": ""}
        return white

    def _set_text_content(self, widget: tk.Text, text: str) -> None:
        try:
            widget.delete("1.0", "end")
            if text:
                widget.insert("1.0", text)
            widget.edit_modified(False)
        except tk.TclError:
            pass

    # ==================================================================
    # 未保存提示 / 标题
    # ==================================================================
    def _refresh_title(self) -> None:
        title = WINDOW_TITLE + (" *" if self._dirty else "")
        try:
            if self.root.title() != title:
                self.root.title(title)
        except tk.TclError:
            pass

    def _mark_dirty(self, event: Any = None) -> None:
        if self._loading_form or self._saving or self._quitting or not self._alive:
            return
        if self._dirty:
            return
        self._dirty = True
        self._refresh_title()

    def _on_text_modified(self, event: Any = None) -> None:
        widget = getattr(event, "widget", None)
        if widget is None:
            return
        try:
            modified = bool(widget.edit_modified())
        except tk.TclError:
            return
        if not modified:
            return
        try:
            widget.edit_modified(False)
        except tk.TclError:
            pass
        if self._loading_form:
            return
        self._mark_dirty()

    def _on_preset_changed(self, event: Any = None) -> None:
        self._mark_dirty()

    def _bind_form_dirty(self) -> None:
        """给所有会改配置的控件挂上“未保存修改”检测（组合框的选项事件单独绑过）。"""
        for widget in self._iter_widgets(self.root):
            if isinstance(widget, tk.Text):
                # 自定义性格、禁语两个 Text 才需要标记脏；日志 Text 不参与
                if widget in (self.txt_custom, self.txt_forbidden):
                    widget.bind("<<Modified>>", self._on_text_modified, add="+")
            elif isinstance(widget, (ttk.Entry, tk.Entry)):
                if widget is self.entry_search:
                    continue
                if widget is getattr(self, "entry_group_search", None):
                    continue
                widget.bind("<KeyRelease>", self._mark_dirty, add="+")
        # 组合框已经在创建时绑定了选项事件

    def _iter_widgets(self, widget: Any) -> Any:
        for child in widget.winfo_children():
            yield child
            yield from self._iter_widgets(child)

    # ==================================================================
    # 状态刷新
    # ==================================================================
    def _ensure_loops(self) -> None:
        if self._loops_started or not self._alive:
            return
        self._loops_started = True
        self._refresh_now()
        try:
            self._tick_job = self.root.after(UI_REFRESH_MS, self._tick)
            self._action_job = self.root.after(ACTION_POLL_MS, self._poll_actions)
        except tk.TclError:
            pass

    def _tick(self) -> None:
        self._tick_job = None
        if not self._alive or self._quitting:
            return
        try:
            self._refresh_now()
        except Exception:
            LOG.exception("刷新界面状态失败")
        if self._alive and not self._quitting:
            try:
                self._tick_job = self.root.after(UI_REFRESH_MS, self._tick)
            except tk.TclError:
                pass

    def _refresh_now(self) -> None:
        if not self._alive:
            return
        status = self._safe_status()
        if status:
            self._status = status
            self._update_status_widgets(status)
        self._pull_logs()
        self._drain_pending()

    def refresh_now(self) -> None:
        """立即刷新一次状态与日志（供测试/外部调用）。"""
        if self._alive:
            self._refresh_now()

    def _refresh_soon(self) -> None:
        if not self._alive:
            return
        try:
            self.root.after(50, self._guarded(self._refresh_now))
        except tk.TclError:
            pass

    def _safe_status(self) -> Dict[str, Any]:
        try:
            status = self.controller.get_status()
        except Exception:
            LOG.debug("获取状态失败", exc_info=True)
            return {}
        return status if isinstance(status, dict) else {}

    @staticmethod
    def _to_int(value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _format_time(timestamp: Any) -> str:
        try:
            value = float(timestamp)
        except (TypeError, ValueError):
            return ""
        if value <= 0:
            return ""
        try:
            local = time.localtime(value)
            today = time.localtime()
            if (local.tm_year, local.tm_yday) == (today.tm_year, today.tm_yday):
                return time.strftime("%H:%M:%S", local)
            return time.strftime("%m-%d %H:%M", local)
        except (OSError, ValueError):
            return ""

    def _pause_reason_text(self, status: Dict[str, Any]) -> str:
        reason = str(status.get("pause_reason") or "").strip()
        if not reason:
            return "手动暂停"
        return _PAUSE_REASON_LABELS.get(reason, reason)

    def _last_reply_summary(self, status: Dict[str, Any], short: bool) -> str:
        last_time = status.get("last_reply_time") or 0
        target = str(status.get("last_reply_target") or "").strip()
        text = str(status.get("last_reply_text") or "").replace("\r", " ").replace("\n", " ").strip()
        if not last_time:
            return "暂无自动回复记录"
        parts: List[str] = []
        when = self._format_time(last_time)
        if when:
            parts.append(when)
        if target:
            parts.append("对象：" + target)
        if text:
            limit = 18 if short else 60
            if len(text) > limit:
                text = text[:limit] + "…"
            parts.append("内容：" + text)
        return " · ".join(parts) if parts else "暂无自动回复记录"

    def _last_reply_brief(self, status: Dict[str, Any]) -> str:
        """顶部状态条用的简版「最近一次自动回复」：时间 → 对象（不含内容）。"""
        last_time = status.get("last_reply_time") or 0
        target = str(status.get("last_reply_target") or "").strip()
        if not last_time:
            return "暂无记录"
        when = self._format_time(last_time)
        if not when:
            return "暂无记录"
        return "{} → {}".format(when, target) if target else when

    @staticmethod
    def _set_text(widget: Any, text: str) -> None:
        try:
            if str(widget.cget("text")) == text:
                return
        except Exception:
            pass
        try:
            widget.configure(text=text)
        except (tk.TclError, ValueError):
            pass

    def _update_status_widgets(self, status: Dict[str, Any]) -> None:
        if not isinstance(status, dict):
            return
        global_paused = bool(status.get("paused"))
        paused = global_paused
        enabled = bool(status.get("enabled", True))
        running = bool(status.get("running", False))
        wechat_ok = bool(status.get("wechat_ok", False))
        nickname = str(status.get("self_nickname") or "").strip()
        wechat_error = str(status.get("wechat_error") or "").strip()
        reason = self._pause_reason_text(status)
        resume_seconds = self._to_int(status.get("resume_in_seconds"), 0)
        accounts_raw = status.get("accounts")
        accounts = accounts_raw if isinstance(accounts_raw, list) else []
        # 实际生效的暂停类型：全局暂停，或后台仍在跑但所有已连接账号都被单独暂停。
        kind = pause_kind(status)
        effective_paused = kind != ""

        if global_paused:
            big_text = "● 已暂停（{}）".format(reason)
            big_color = _status_color_paused()
            if resume_seconds > 0:
                if resume_seconds >= 60:
                    big_text += "，约 {} 分钟后自动恢复".format(max(1, resume_seconds // 60))
                else:
                    big_text += "，{} 秒后自动恢复".format(resume_seconds)
        elif kind == PAUSE_KIND_ALL_ACCOUNTS:
            # 后台线程仍在运行，但没有任何账号会回复：不能继续显示绿色的「运行中」。
            big_text = "● 已暂停（全部账号单独暂停）"
            big_color = _status_color_paused()
        elif not enabled:
            big_text = "● 未启用"
            big_color = _status_color_disabled()
        elif running:
            big_text = "● 运行中"
            big_color = _status_color_running()
        else:
            big_text = "● 未运行"
            big_color = _status_color_disabled()

        self._set_text(self.status_big_label, big_text)
        self._set_text(self.ov_big_label, big_text)
        for label in (self.status_big_label, self.ov_big_label):
            try:
                label.configure(foreground=big_color)
            except tk.TclError:
                pass
        try:
            self.ov_hero_accent.configure(background=big_color)
        except (tk.TclError, AttributeError):
            pass

        # 多账号（微信多开）时显示「已接入 N 个账号（昵称列表）」
        labels: List[str] = []
        for item in accounts:
            if isinstance(item, dict):
                label = str(item.get("label") or item.get("nickname") or "").strip()
                if label:
                    labels.append(label)
        account_count = self._to_int(status.get("account_count"), len(accounts))
        ready_count = self._to_int(status.get("account_ready_count"),
                                   len(labels))
        if wechat_ok and ready_count > 1:
            joined = "、".join(labels) if labels else nickname
            wechat_text = "微信：已接入 {} 个账号（{}）".format(ready_count, joined)
            wechat_short = "微信：已接入 {} 个账号".format(ready_count)
        elif wechat_ok:
            wechat_text = "微信：已连接" + ("（昵称：{}）".format(nickname) if nickname else "")
            wechat_short = "微信：已连接" + ("（{}）".format(nickname) if nickname else "")
        elif ready_count > 0:
            wechat_text = "微信：已接入 {}/{} 个账号，其余未连接{}".format(
                ready_count, account_count or ready_count,
                "（{}）".format(wechat_error) if wechat_error else "")
            wechat_short = "微信：已接入 {}/{} 个账号".format(
                ready_count, account_count or ready_count)
        else:
            wechat_text = "微信：未连接" + ("（{}）".format(wechat_error) if wechat_error else "")
            wechat_short = wechat_text

        whitelist_count = self._to_int(status.get("whitelist_count"), 0)
        pending_count = self._to_int(status.get("pending_count"), 0)
        last_short = self._last_reply_brief(status)
        last_full = self._last_reply_summary(status, short=False)

        # 顶部状态条只有一行，文案尽量短，避免在最小窗口宽度下被裁掉。
        info_parts = [wechat_short]
        paused_acc_count = accounts_paused_count(status)
        if paused_acc_count > 0 and not global_paused and enabled and running:
            # 部分账号被单独暂停时，顶部一行也要能看出来（「运行中」仍成立）。
            info_parts.append("已暂停 {} 个账号".format(paused_acc_count))
        info_parts.extend([
            "白名单 {} 人".format(whitelist_count),
            "待回复 {}".format(pending_count),
            "最近回复 " + last_short,
        ])
        info_line = "  |  ".join(info_parts)
        self._set_text(self.status_info_label, info_line)

        self._set_text(self.ov_wechat_label, wechat_text)
        self._set_text(self.ov_white_label, "{} 位".format(whitelist_count))
        self._set_text(self.ov_pending_label, "{} 条".format(pending_count))
        todo_groups = self._to_int(status.get("todo_groups"), 0)
        self._set_text(self.ov_todo_label, "{} 个".format(todo_groups))
        try:
            self.ov_pending_label.configure(
                foreground=ui_theme.ACCENT if pending_count > 0 else ui_theme.TEXT)
        except (tk.TclError, AttributeError):
            pass
        self._set_text(self.ov_last_label, "最近一次自动回复：" + last_full)

        last_error = str(status.get("last_error") or "").strip()
        if last_error:
            error_text = "最近错误：" + last_error
            self._set_text(self.status_error_label, error_text)
            self._set_text(self.ov_error_label, error_text)
            try:
                self.status_error_label.grid()
                self.ov_error_label.grid()
            except tk.TclError:
                pass
        else:
            try:
                self.status_error_label.grid_remove()
                self.ov_error_label.grid_remove()
            except tk.TclError:
                pass

        pause_text = pause_button_text(status)
        # 顶部图标按钮：切图标 + tooltip；概览页文字按钮：切文字
        try:
            self.btn_toggle_pause.set_symbol("play" if effective_paused else "pause")
            self.btn_toggle_pause.set_tooltip(pause_text)
        except (tk.TclError, AttributeError):
            self._set_text(self.btn_toggle_pause, pause_text)
        self._set_text(self.ov_btn_pause, pause_text)

        enabled_text = "停用自动回复" if enabled else "启用自动回复"
        try:
            self.btn_toggle_enabled.set_symbol("power" if enabled else "power")
            self.btn_toggle_enabled.set_tooltip(enabled_text)
        except (tk.TclError, AttributeError):
            self._set_text(self.btn_toggle_enabled, enabled_text)
        self._set_text(self.ov_btn_enabled, enabled_text)

        # 各账号单独开关（多开时每个微信一行）
        self._sync_account_switches(
            accounts, paused=global_paused, enabled=enabled,
            all_accounts_paused=(kind == PAUSE_KIND_ALL_ACCOUNTS))

    def _sync_account_switches(self, accounts: List[Dict[str, Any]],
                               paused: bool = False,
                               enabled: bool = True,
                               all_accounts_paused: bool = False) -> None:
        """按状态里的账号列表，动态生成「每个账号一行 + 暂停/恢复按钮」。"""
        frame = getattr(self, "ov_accounts_frame", None)
        if frame is None:
            return
        rows = getattr(self, "_account_rows", None)
        if rows is None:
            rows = self._account_rows = {}
        seen = set()
        # row 0 留给「全部账号单独暂停」的提示条 / 空状态提示。
        row_index = 1
        for acc in accounts or []:
            if not isinstance(acc, dict):
                continue
            account = str(acc.get("account") or "")
            if not account:
                continue
            seen.add(account)
            info = rows.get(account)
            if info is None:
                holder = ttk.Frame(frame)
                holder.grid_columnconfigure(0, weight=1)
                label = ttk.Label(holder, text="")
                label.grid(row=0, column=0, sticky="w")
                button = SmoothButton(
                    holder, text="暂停", width=10,
                    command=lambda a=account: self._on_toggle_account(a))
                button.grid(row=0, column=1, sticky="e")
                info = {"frame": holder, "label": label, "button": button}
                rows[account] = info
            info["frame"].grid(row=row_index, column=0, sticky="ew", pady=1)
            row_index += 1

            nickname = str(acc.get("nickname") or acc.get("account") or "")
            connected = bool(acc.get("connected"))
            acc_paused = bool(acc.get("paused"))
            if not connected:
                state_text = "未连接"
            elif acc_paused:
                state_text = "已单独暂停"
            elif paused:
                state_text = "全局已暂停"
            elif not enabled:
                state_text = "全局已停用"
            else:
                state_text = "自动回复中"
            text = "{}：{}".format(nickname, state_text)
            if acc.get("pending"):
                text += "，待回复 {} 条".format(self._to_int(acc.get("pending"), 0))
            self._set_text(info["label"], text)
            self._set_text(info["button"], "恢复" if acc_paused else "暂停")
            try:
                info["button"].configure(state="normal" if connected else "disabled")
            except tk.TclError:
                pass

        # 移除已不存在的账号行
        for account, info in list(rows.items()):
            if account in seen:
                continue
            try:
                info["frame"].destroy()
            except tk.TclError:
                pass
            rows.pop(account, None)

        hint = getattr(self, "ov_accounts_hint", None)
        notice = getattr(self, "ov_accounts_notice", None)
        show_all_paused_notice = bool(all_accounts_paused and not paused and seen)
        if notice is not None:
            try:
                if show_all_paused_notice:
                    connected = [a for a in (accounts or []) if isinstance(a, dict)
                                 and a.get("account") and a.get("connected", True)]
                    self._set_text(
                        notice,
                        "⚠ 已连接的 {} 个账号全部被单独暂停，自动回复不会生效；"
                        "点「恢复自动回复」一键恢复。".format(len(connected)),
                    )
                    notice.grid()
                else:
                    notice.grid_remove()
            except tk.TclError:
                pass
        # 全账号暂停提示占用一行时，暂时收起底部通用提示，避免在默认窗口高度下被日志栏裁切。
        bottom_hint = getattr(self, "ov_hint_label", None)
        if bottom_hint is not None:
            try:
                if show_all_paused_notice:
                    bottom_hint.grid_remove()
                else:
                    bottom_hint.grid()
            except tk.TclError:
                pass
        if hint is not None:
            try:
                if seen or show_all_paused_notice:
                    hint.grid_remove()
                else:
                    hint.grid()
            except tk.TclError:
                pass

    # ==================================================================
    # 日志
    # ==================================================================
    def _pull_logs(self) -> None:
        if not self._alive:
            return
        try:
            entries, latest = self.controller.get_logs(self._log_seq)
        except Exception:
            LOG.debug("读取日志失败", exc_info=True)
            return
        try:
            latest_seq = int(latest)
        except (TypeError, ValueError):
            latest_seq = self._log_seq
        if latest_seq < self._log_seq:
            self._log_seq = 0
        if latest_seq != self._log_seq:
            self._log_seq = latest_seq
        if not entries:
            return
        lines: List[str] = []
        for _seq, text in entries:
            try:
                lines.append(str(text))
            except Exception:
                continue
        if lines:
            self._append_log_lines(lines)

    def _append_log_lines(self, lines: List[str]) -> None:
        text_widget = getattr(self, "log_text", None)
        if text_widget is None:
            return
        try:
            text_widget.configure(state="normal")
        except tk.TclError:
            return
        try:
            for line in lines:
                line = line.replace("\r", "").replace("\x00", "")
                if "[ERROR]" in line or " ERROR " in line or line.startswith("ERROR"):
                    tag = "ERROR"
                elif "[WARNING]" in line or " WARNING " in line or line.startswith("WARNING"):
                    tag = "WARNING"
                else:
                    tag = "INFO"
                text_widget.insert("end", line + "\n", tag)
            total = int(text_widget.index("end-1c").split(".")[0])
            extra = total - MAX_LOG_LINES
            if extra > 0:
                text_widget.delete("1.0", "{}.0".format(extra + 1))
            text_widget.see("end")
        except tk.TclError:
            pass
        finally:
            try:
                text_widget.configure(state="disabled")
            except tk.TclError:
                pass

    def _toggle_log(self) -> None:
        self._log_collapsed = not self._log_collapsed
        try:
            if self._log_collapsed:
                self.log_body.grid_remove()
                self.btn_toggle_log.configure(text="展开日志")
            else:
                self.log_body.grid()
                self.btn_toggle_log.configure(text="收起日志")
        except tk.TclError:
            pass

    # ==================================================================
    # 后台任务 / 主线程回调
    # ==================================================================
    def _guarded(self, callback: Callable[[], None]) -> Callable[[], None]:
        def wrapper() -> None:
            if not self._alive:
                return
            try:
                callback()
            except Exception:
                self._record_ui_error("界面回调执行失败")

        return wrapper

    def _record_ui_error(self, message: str) -> None:
        text = "{}：\n{}".format(message, traceback.format_exc())
        self.tk_errors.append(text)
        print("[GUI] " + text, file=sys.stderr)

    def _ui_callback(self, callback: Callable[[], None]) -> None:
        """把回调交回 tkinter 主线程执行（root.after(0, ...)，后台线程调用）。"""
        if not self._alive:
            return
        guarded = self._guarded(callback)
        if not self._in_mainloop:
            # 主线程还没进入 mainloop（例如自动化测试用 update() 驱动事件）时，
            # 从后台线程调用 tkinter 会抛 RuntimeError（"main thread is not in main loop"），
            # 且会让后台线程白白阻塞；这种场景下直接入队，由主线程刷新时取走。
            self._pending_ui.put(guarded)
            return
        try:
            self.root.after(0, guarded)
        except (tk.TclError, RuntimeError):
            self._pending_ui.put(guarded)

    def _drain_pending(self) -> None:
        while True:
            try:
                callback = self._pending_ui.get_nowait()
            except queue.Empty:
                return
            try:
                callback()
            except Exception:
                LOG.exception("待处理界面回调失败")

    def _run_background(
        self,
        work: Callable[[], Any],
        on_done: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[BaseException], None]] = None,
    ) -> None:
        """后台 daemon 线程执行 work，完成后用 root.after(0, cb) 回主线程。"""

        def worker() -> None:
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001 - 统一上报给界面
                LOG.exception("后台任务失败")
                if on_error is not None:
                    self._ui_callback(lambda: on_error(exc))
                return
            if on_done is not None:
                self._ui_callback(lambda: on_done(result))

        threading.Thread(target=worker, name="gui-task", daemon=True).start()

    # ==================================================================
    # 顶部动作
    # ==================================================================
    def _on_toggle_pause(self) -> None:
        status = self._safe_status() or self._status
        kind = pause_kind(status)
        try:
            if kind == PAUSE_KIND_GLOBAL:
                self.controller.resume()
                # 全局暂停期间若所有已连接账号也都被单独暂停，仅清全局开关仍然不会回复；
                # 这种情况一并恢复账号，确保「恢复自动回复」真的生效。
                if all_connected_accounts_paused(status):
                    for acc in connected_accounts(status):
                        if acc.get("paused"):
                            self.controller.resume_account(acc.get("account"))
                    self._footer("已恢复自动回复（全部账号已恢复）")
                else:
                    self._footer("已恢复自动回复")
            elif kind == PAUSE_KIND_ALL_ACCOUNTS:
                # 后台线程没有全局暂停；逐个恢复被单独暂停的已连接账号。
                for acc in connected_accounts(status):
                    if acc.get("paused"):
                        self.controller.resume_account(acc.get("account"))
                self._footer("已恢复全部账号的自动回复")
            else:
                self.controller.pause("手动暂停")
                self._footer("已暂停自动回复")
        except Exception as exc:
            messagebox.showerror("操作失败", "切换暂停状态失败：{}".format(exc), parent=self.root)
            return
        self._refresh_soon()

    def _on_force_check(self) -> None:
        try:
            self.controller.force_check()
        except Exception as exc:
            messagebox.showerror("操作失败", "立即检查失败：{}".format(exc), parent=self.root)
            return
        self._footer("已请求立即检查新消息")
        self._refresh_soon()

    def _on_toggle_enabled(self) -> None:
        status = self._safe_status() or self._status
        enabled = bool(status.get("enabled", True))
        try:
            self.controller.set_enabled(not enabled)
        except Exception as exc:
            messagebox.showerror("操作失败", "切换启用状态失败：{}".format(exc), parent=self.root)
            return
        self._footer("已启用自动回复" if not enabled else "已停用自动回复")
        self._refresh_soon()

    def _on_toggle_theme(self) -> None:
        """切换深色/浅色主题，并持久化到 config 的 app.theme。"""
        new_mode = switch_theme(self.root, family=self._font_family)
        # 更新主题按钮图标（太阳=当前浅色，月亮=当前深色）
        try:
            self.btn_theme.set_symbol("sun" if new_mode == "light" else "moon")
        except (tk.TclError, AttributeError):
            pass
        # Windows 标题栏跟随主题
        try:
            set_titlebar_mode(self.root, dark=(new_mode == "dark"))
        except Exception:
            pass
        # 树表 tag 颜色刷新
        for attr in ("tv_all", "tv_white", "tv_todos", "tv_groups_all", "tv_groups_watched"):
            tree = getattr(self, attr, None)
            if tree is not None:
                try:
                    ui_theme.refresh_tree_theme(tree)
                except Exception:
                    pass
        # 状态条背景/文字跟随
        self._refresh_status_bar_theme()
        # 保存主题偏好（写回 config，重启后保持）
        try:
            cfg = self._read_config()
            app_cfg = cfg.get("app") if isinstance(cfg.get("app"), dict) else {}
            app_cfg = dict(app_cfg)
            app_cfg["theme"] = new_mode
            cfg["app"] = app_cfg
            self.controller.apply_config(cfg)
        except Exception:
            LOG.debug("保存主题偏好失败", exc_info=True)
        self._footer("已切换到{}主题".format("浅色" if new_mode == "light" else "深色"))
        self._refresh_now()

    def _refresh_status_bar_theme(self) -> None:
        """主题切换后重染状态条背景与文字色（递归处理内部 frame/label）。"""
        bg = _c("STATUS_BAR_BG")
        try:
            self.status_bar.configure(background=bg)
            # 递归把状态条内部所有 tk.Frame / tk.Label 染回状态条底色
            stack = [self.status_bar]
            while stack:
                widget = stack.pop()
                try:
                    children = widget.winfo_children()
                except tk.TclError:
                    continue
                stack.extend(children)
                try:
                    if isinstance(widget, tk.Frame):
                        widget.configure(background=bg)
                    elif isinstance(widget, tk.Label):
                        widget.configure(background=bg)
                except tk.TclError:
                    pass
            if hasattr(self, "_accent_line"):
                self._accent_line.configure(background=_c("ACCENT"))
        except tk.TclError:
            pass

    def _on_toggle_account(self, account: str) -> None:
        """单独暂停/恢复某个微信账号的自动回复。"""
        label = account
        try:
            for acc in (self._safe_status() or {}).get("accounts") or []:
                if isinstance(acc, dict) and acc.get("account") == account:
                    label = str(acc.get("nickname") or acc.get("label") or account)
                    break
        except Exception:
            pass
        try:
            now_paused = bool(self.controller.toggle_account_pause(account))
        except Exception as exc:
            messagebox.showerror(
                "操作失败", "切换「{}」自动回复失败：{}".format(label, exc),
                parent=self.root)
            return
        self._footer("已暂停「{}」".format(label) if now_paused
                     else "已恢复「{}」".format(label))
        self._refresh_soon()

    def _open_config_folder(self) -> None:
        try:
            self.controller.open_config_folder()
        except Exception as exc:
            messagebox.showerror("打开失败", "无法打开配置文件夹：{}".format(exc), parent=self.root)
            return
        self._footer("已打开配置文件夹")

    def _open_sticker_folder(self) -> None:
        try:
            folder = app_paths.STICKER_DIR
            if not folder.is_dir():
                folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("打开失败", "无法打开表情包文件夹：{}".format(exc), parent=self.root)
            return
        self._footer("已打开表情包文件夹")

    def _open_log_folder(self) -> None:
        try:
            self.controller.open_log_folder()
        except Exception as exc:
            messagebox.showerror("打开失败", "无法打开日志文件夹：{}".format(exc), parent=self.root)
            return
        self._footer("已打开日志文件夹")

    # ==================================================================
    # 白名单页
    # ==================================================================
    def _on_tab_changed(self, event: Any = None) -> None:
        try:
            selected = self.notebook.select()
            if not selected:
                return
            index = self.notebook.index(selected)
        except tk.TclError:
            return
        if index == 1 and not self._friends_loaded and not self._friends_loading:
            self._on_refresh_friends()
        if index == 6 and not self._todo_page_loaded:
            self._todo_page_loaded = True
            self._on_refresh_todo_page()

    def _friend_rows(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        seen = set()
        for friend in self._friends_all:
            if not isinstance(friend, dict):
                continue
            username = str(friend.get("username") or "").strip()
            if not username or username in seen:
                continue
            seen.add(username)
            rows.append(dict(friend))
        for username, info in self._white.items():
            if username in seen:
                continue
            seen.add(username)
            rows.append(
                {
                    "username": username,
                    "display_name": info.get("display_name") or username,
                    "remark": info.get("remark") or "",
                    "nick_name": info.get("nick_name") or "",
                    "alias": "",
                    "pinyin": "",
                }
            )
        return rows

    def _filtered_friends(self) -> List[Dict[str, Any]]:
        keyword = str(self.var_search.get() or "").strip().casefold()
        rows = self._friend_rows()
        if not keyword:
            return rows
        result = []
        for row in rows:
            haystack = " ".join(
                str(row.get(key) or "")
                for key in ("display_name", "remark", "nick_name", "alias", "pinyin", "username")
            ).casefold()
            if keyword in haystack:
                result.append(row)
        return result

    def _rebuild_all_tree(self) -> None:
        tree = getattr(self, "tv_all", None)
        if tree is None:
            return
        rows = self._filtered_friends()
        self._friend_map = {str(row.get("username")): row for row in rows}
        try:
            existing = tree.get_children()
        except tk.TclError:
            return
        try:
            if existing:
                tree.delete(*existing)
            for row in rows:
                username = str(row.get("username") or "")
                if not username:
                    continue
                display = str(row.get("display_name") or row.get("nick_name") or username)
                remark = str(row.get("remark") or "")
                wxid = str(row.get("alias") or username)
                tree.insert("", "end", iid=username, values=(display, remark, wxid))
        except tk.TclError:
            pass
        try:
            repaint_tree_rows(tree)
        except Exception:
            pass

    def _rebuild_white_tree(self) -> None:
        tree = getattr(self, "tv_white", None)
        if tree is None:
            return
        try:
            existing = tree.get_children()
            if existing:
                tree.delete(*existing)
            for username, info in self._white.items():
                display = str(info.get("display_name") or info.get("nick_name") or username)
                remark = str(info.get("remark") or "")
                tree.insert("", "end", iid=username, values=(display, remark, username))
        except tk.TclError:
            pass
        try:
            self.white_count_label.configure(text="白名单：{} 位好友".format(len(self._white)))
        except tk.TclError:
            pass
        try:
            repaint_tree_rows(tree)
        except Exception:
            pass

    def _on_refresh_friends(self) -> None:
        if self._friends_loading:
            return
        self._friends_loading = True
        try:
            self.btn_refresh_friends.configure(state="disabled", text="正在读取…")
        except tk.TclError:
            pass
        self._footer("正在读取好友列表，首次可能需要几十秒…")

        def work() -> Any:
            return self.controller.list_friends(True)

        def done(friends: Any) -> None:
            self._friends_loading = False
            try:
                self.btn_refresh_friends.configure(state="normal", text="刷新好友列表")
            except tk.TclError:
                pass
            self._friends_loaded = True
            self._friends_all = [dict(f) for f in (friends or []) if isinstance(f, dict)]
            self._rebuild_all_tree()
            self._footer("已读取 {} 位好友".format(len(self._friends_all)))

        def fail(exc: BaseException) -> None:
            self._friends_loading = False
            try:
                self.btn_refresh_friends.configure(state="normal", text="刷新好友列表")
            except tk.TclError:
                pass
            self._footer("读取好友列表失败：{}".format(exc), error=True)

        self._run_background(work, done, fail)

    def _on_add_selected(self) -> None:
        try:
            selection = self.tv_all.selection()
        except tk.TclError:
            return
        if not selection:
            self._footer("请先在左侧「全部好友」里选择好友", error=True)
            return
        added = 0
        for username in selection:
            username = str(username)
            if username in self._white:
                continue
            friend = self._friend_map.get(username) or {}
            self._white[username] = {
                "display_name": str(friend.get("display_name") or friend.get("nick_name") or username),
                "remark": str(friend.get("remark") or ""),
                "nick_name": str(friend.get("nick_name") or ""),
            }
            added += 1
        if added:
            self._rebuild_white_tree()
            self._mark_dirty()
            self._footer("已添加 {} 位好友到白名单".format(added))
        else:
            self._footer("选中的好友已经在白名单里")

    def _on_remove_selected(self) -> None:
        try:
            selection = self.tv_white.selection()
        except tk.TclError:
            return
        if not selection:
            self._footer("请先在右侧「白名单」里选择好友", error=True)
            return
        removed = 0
        for username in selection:
            if str(username) in self._white:
                del self._white[str(username)]
                removed += 1
        if removed:
            self._rebuild_white_tree()
            self._rebuild_all_tree()
            self._mark_dirty()
            self._footer("已从白名单移除 {} 位好友".format(removed))
        else:
            self._footer("没有可移除的好友")

    def _on_all_double_click(self, event: Any = None) -> None:
        self._on_add_selected()

    def _on_white_double_click(self, event: Any = None) -> None:
        self._on_remove_selected()

    # ==================================================================
    # 待办页
    # ==================================================================
    def _todo_api(self, name: str) -> Optional[Callable[..., Any]]:
        """取 Controller 上的待办接口；后端版本旧/方法缺失时返回 None。"""
        func = getattr(self.controller, name, None)
        return func if callable(func) else None

    def _todo_backend_ready(self, *names: str) -> bool:
        missing = [name for name in names if self._todo_api(name) is None]
        if not missing:
            return True
        LOG.warning("Controller 缺少待办接口：%s", ", ".join(missing))
        self._footer("当前后端版本还不支持待办功能，请稍后重试", error=True)
        return False

    def _update_todo_count_label(self) -> None:
        try:
            self.todo_count_label.configure(
                text="待办：{} 条（未完成 {}）".format(self._todo_total, self._todo_pending)
            )
        except (tk.TclError, AttributeError):
            pass

    def _rebuild_todos_tree(self) -> None:
        tree = getattr(self, "tv_todos", None)
        if tree is None:
            return
        try:
            existing = tree.get_children()
        except tk.TclError:
            return
        try:
            if existing:
                tree.delete(*existing)
            for item in self._todo_items:
                if not isinstance(item, dict):
                    continue
                todo_id = str(item.get("id") or "").strip()
                if not todo_id:
                    continue
                status = "已完成" if str(item.get("status") or "").lower() == "done" else "未完成"
                source = "手动" if str(item.get("source") or "").lower() == "manual" else "自动"
                values = (
                    status,
                    str(item.get("title") or ""),
                    str(item.get("time_text") or ""),
                    str(item.get("place") or ""),
                    str(item.get("chat_name") or item.get("chatroom") or ""),
                    self._format_time(item.get("msg_time")),
                    source,
                )
                tree.insert("", "end", iid=todo_id, values=values)
        except tk.TclError:
            pass
        self._update_todo_count_label()
        try:
            repaint_tree_rows(tree)
        except Exception:
            pass

    def _selected_todo_ids(self) -> List[str]:
        tree = getattr(self, "tv_todos", None)
        if tree is None:
            return []
        try:
            return [str(iid) for iid in tree.selection()]
        except tk.TclError:
            return []

    def _find_todo(self, todo_id: str) -> Optional[Dict[str, Any]]:
        for item in self._todo_items:
            if isinstance(item, dict) and str(item.get("id") or "") == todo_id:
                return item
        return None

    def _apply_todo_data(self, data: Any) -> None:
        items: List[Dict[str, Any]] = []
        total = 0
        pending = 0
        if isinstance(data, dict):
            raw_items = data.get("items")
            if isinstance(raw_items, (list, tuple)):
                items = [dict(item) for item in raw_items if isinstance(item, dict)]
            total = self._to_int(data.get("total"), len(items))
            pending = self._to_int(
                data.get("pending"),
                sum(1 for item in items if str(item.get("status") or "").lower() != "done"),
            )
        elif isinstance(data, (list, tuple)):
            items = [dict(item) for item in data if isinstance(item, dict)]
            total = len(items)
            pending = sum(1 for item in items if str(item.get("status") or "").lower() != "done")
        self._todo_items = items
        self._todo_total = total
        self._todo_pending = pending
        self._rebuild_todos_tree()

    def _on_refresh_todo_page(self) -> None:
        """「刷新」：同时重读待办清单和群列表。"""
        self._refresh_todo_groups()
        self._refresh_todo_items()

    def _refresh_todo_items(self) -> None:
        if self._todo_loading:
            return
        if not self._todo_backend_ready("list_todos"):
            return
        self._todo_loading = True
        try:
            self.btn_refresh_todo.configure(state="disabled")
        except (tk.TclError, AttributeError):
            pass
        self._footer("正在读取待办清单…")
        try:
            list_todos = self.controller.list_todos
        except AttributeError:
            self._todo_loading = False
            self._todo_backend_ready("list_todos")
            return

        def work() -> Any:
            return list_todos()

        def done(data: Any) -> None:
            self._todo_loading = False
            try:
                self.btn_refresh_todo.configure(state="normal")
            except (tk.TclError, AttributeError):
                pass
            self._apply_todo_data(data)
            self._footer("已读取 {} 条待办".format(len(self._todo_items)))

        def fail(exc: BaseException) -> None:
            self._todo_loading = False
            try:
                self.btn_refresh_todo.configure(state="normal")
            except (tk.TclError, AttributeError):
                pass
            self._footer("读取待办清单失败：{}".format(exc), error=True)

        self._run_background(work, done, fail)

    def _on_todo_mark(self, done: bool) -> None:
        ids = self._selected_todo_ids()
        if not ids:
            self._footer("请先在待办清单里选择一条待办", error=True)
            return
        if not self._todo_backend_ready("set_todo_done"):
            return
        set_done = self._todo_api("set_todo_done")
        changed = 0
        for todo_id in ids:
            item = self._find_todo(todo_id)
            current_done = bool(item is not None and str(item.get("status") or "").lower() == "done")
            if item is not None and current_done == done:
                continue
            if set_done is None:
                return
            try:
                ok = bool(set_done(todo_id, done))
            except Exception as exc:
                self._footer("标记待办失败：{}".format(exc), error=True)
                return
            if not ok:
                self._footer("标记待办失败：后端没有找到这条待办", error=True)
                continue
            if item is not None:
                item["status"] = "done" if done else "pending"
            changed += 1
        if not changed:
            self._footer("选中的待办已经是{}状态".format("已完成" if done else "未完成"))
            return
        if done:
            self._todo_pending = max(0, self._todo_pending - changed)
        else:
            self._todo_pending += changed
        self._rebuild_todos_tree()
        self._footer("已标记 {} 条待办为{}".format(changed, "已完成" if done else "未完成"))

    def _on_todo_double_click(self, event: Any = None) -> None:
        tree = getattr(self, "tv_todos", None)
        if tree is None:
            return
        iid = ""
        if event is not None:
            try:
                iid = str(tree.identify_row(event.y) or "")
            except tk.TclError:
                iid = ""
        if iid:
            try:
                tree.selection_set(iid)
            except tk.TclError:
                return
        ids = self._selected_todo_ids()
        if not ids:
            return
        item = self._find_todo(ids[0])
        if item is None:
            return
        done = str(item.get("status") or "").lower() == "done"
        self._on_todo_mark(not done)

    def _on_todo_delete(self) -> None:
        ids = self._selected_todo_ids()
        if not ids:
            self._footer("请先在待办清单里选择一条待办", error=True)
            return
        if not self._todo_backend_ready("delete_todo"):
            return
        delete = self._todo_api("delete_todo")
        removed = 0
        removed_pending = 0
        removed_ids = set()
        for todo_id in ids:
            if delete is None:
                return
            try:
                ok = bool(delete(todo_id))
            except Exception as exc:
                self._footer("删除待办失败：{}".format(exc), error=True)
                return
            if not ok:
                continue
            item = self._find_todo(todo_id)
            if item is not None and str(item.get("status") or "").lower() != "done":
                removed_pending += 1
            removed_ids.add(todo_id)
            removed += 1
        if not removed:
            self._footer("删除待办失败：后端没有找到这些待办", error=True)
            return
        self._todo_items = [
            item for item in self._todo_items if str(item.get("id") or "") not in removed_ids
        ]
        self._todo_total = max(0, self._todo_total - removed)
        self._todo_pending = max(0, self._todo_pending - removed_pending)
        self._rebuild_todos_tree()
        self._footer("已删除 {} 条待办".format(removed))

    def _on_todo_clear_done(self) -> None:
        if not self._todo_backend_ready("clear_done_todos"):
            return
        clear = self._todo_api("clear_done_todos")
        try:
            cleared = self._to_int(clear() if clear is not None else 0, 0)
        except Exception as exc:
            self._footer("清除已完成待办失败：{}".format(exc), error=True)
            return
        if cleared <= 0:
            self._footer("没有已完成的待办可以清除")
            return
        self._todo_items = [
            item for item in self._todo_items if str(item.get("status") or "").lower() != "done"
        ]
        self._todo_total = max(0, self._todo_total - cleared)
        self._rebuild_todos_tree()
        self._footer("已清除 {} 条已完成待办".format(cleared))

    def _on_todo_add_manual(self) -> None:
        if not self._todo_backend_ready("add_todo_manual"):
            return
        add = self._todo_api("add_todo_manual")
        text = simpledialog.askstring(
            "手动添加待办",
            "请输入待办内容（例如：周五下午3点开班会，地点：教学楼A301）：",
            parent=self.root,
        )
        if text is None:
            return
        text = str(text).strip()
        if not text:
            self._footer("待办内容不能为空", error=True)
            return
        try:
            item = add(text) if add is not None else None
        except Exception as exc:
            self._footer("添加待办失败：{}".format(exc), error=True)
            return
        if not isinstance(item, dict):
            self._footer("添加待办失败：后端没有返回待办内容", error=True)
            return
        item = dict(item)
        self._todo_items.insert(0, item)
        self._todo_total += 1
        if str(item.get("status") or "").lower() != "done":
            self._todo_pending += 1
        self._rebuild_todos_tree()
        self._footer("已添加一条待办")

    # ---------------------------------------------------------------- 待办页·群聊白名单
    def _update_group_count_label(self) -> None:
        try:
            self.group_count_label.configure(text="已监听：{} 个群".format(len(self._groups_watched)))
        except (tk.TclError, AttributeError):
            pass

    def _todo_group_rows(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        seen = set()
        for group in self._groups_all:
            if not isinstance(group, dict):
                continue
            username = str(group.get("username") or "").strip()
            if not username or username in seen:
                continue
            seen.add(username)
            rows.append(dict(group))
        for username, info in self._groups_watched.items():
            if username in seen:
                continue
            seen.add(username)
            rows.append(
                {
                    "username": username,
                    "display_name": info.get("display_name") or username,
                    "remark": info.get("remark") or "",
                    "nick_name": info.get("nick_name") or "",
                    "accounts": [],
                }
            )
        return rows

    def _filtered_todo_groups(self) -> List[Dict[str, Any]]:
        keyword = str(self.var_group_search.get() or "").strip().casefold()
        rows = self._todo_group_rows()
        if not keyword:
            return rows
        result = []
        for row in rows:
            accounts = row.get("accounts")
            if isinstance(accounts, (list, tuple)):
                accounts_text = " ".join(str(account) for account in accounts)
            else:
                accounts_text = str(accounts or "")
            haystack = " ".join(
                str(row.get(key) or "")
                for key in ("display_name", "remark", "nick_name", "username")
            )
            if keyword in (haystack + " " + accounts_text).casefold():
                result.append(row)
        return result

    @staticmethod
    def _group_display_name(row: Dict[str, Any]) -> str:
        return str(
            row.get("display_name")
            or row.get("remark")
            or row.get("nick_name")
            or row.get("username")
            or ""
        )

    @staticmethod
    def _short_group_user(username: Any) -> str:
        text = str(username or "")
        short = text[: -len("@chatroom")] if text.endswith("@chatroom") else text
        if len(short) > 18:
            short = short[:16] + "…"
        return short or text

    @staticmethod
    def _group_accounts_text(group: Dict[str, Any]) -> str:
        accounts = group.get("accounts")
        if isinstance(accounts, (list, tuple)):
            return "、".join(str(account) for account in accounts if str(account))
        return str(accounts or "")

    def _rebuild_groups_all_tree(self) -> None:
        tree = getattr(self, "tv_groups_all", None)
        if tree is None:
            return
        rows = self._filtered_todo_groups()
        self._group_map = {str(row.get("username")): row for row in rows}
        try:
            existing = tree.get_children()
        except tk.TclError:
            return
        try:
            if existing:
                tree.delete(*existing)
            for row in rows:
                username = str(row.get("username") or "")
                if not username:
                    continue
                tree.insert(
                    "",
                    "end",
                    iid=username,
                    values=(
                        self._group_display_name(row),
                        self._short_group_user(username),
                        self._group_accounts_text(row),
                    ),
                )
        except tk.TclError:
            pass
        try:
            repaint_tree_rows(tree)
        except Exception:
            pass

    def _rebuild_groups_watched_tree(self) -> None:
        tree = getattr(self, "tv_groups_watched", None)
        if tree is None:
            return
        try:
            existing = tree.get_children()
        except tk.TclError:
            return
        try:
            if existing:
                tree.delete(*existing)
            for username, info in self._groups_watched.items():
                display = str(info.get("display_name") or info.get("nick_name") or username)
                tree.insert(
                    "",
                    "end",
                    iid=username,
                    values=(display, self._short_group_user(username)),
                )
        except tk.TclError:
            pass
        self._update_group_count_label()
        try:
            repaint_tree_rows(tree)
        except Exception:
            pass

    def _refresh_todo_groups(self) -> None:
        if self._groups_loading:
            return
        if not self._todo_backend_ready("list_groups"):
            return
        self._groups_loading = True
        try:
            self.btn_refresh_groups.configure(state="disabled", text="正在读取…")
        except (tk.TclError, AttributeError):
            pass
        self._footer("正在读取群列表…")
        try:
            list_groups = self.controller.list_groups
        except AttributeError:
            self._groups_loading = False
            self._todo_backend_ready("list_groups")
            return

        def work() -> Any:
            return list_groups(True)

        def done(groups: Any) -> None:
            self._groups_loading = False
            try:
                self.btn_refresh_groups.configure(state="normal", text="刷新群列表")
            except (tk.TclError, AttributeError):
                pass
            self._groups_all = [dict(group) for group in (groups or []) if isinstance(group, dict)]
            self._rebuild_groups_all_tree()
            self._rebuild_groups_watched_tree()
            self._footer("已读取 {} 个群".format(len(self._groups_all)))

        def fail(exc: BaseException) -> None:
            self._groups_loading = False
            try:
                self.btn_refresh_groups.configure(state="normal", text="刷新群列表")
            except (tk.TclError, AttributeError):
                pass
            self._footer("读取群列表失败：{}".format(exc), error=True)

        self._run_background(work, done, fail)

    def _on_add_group_selected(self) -> None:
        try:
            selection = self.tv_groups_all.selection()
        except (tk.TclError, AttributeError):
            return
        if not selection:
            self._footer("请先在左侧「全部群聊」里选择群", error=True)
            return
        added = 0
        for username in selection:
            username = str(username)
            if username in self._groups_watched:
                continue
            group = self._group_map.get(username) or {}
            self._groups_watched[username] = {
                "display_name": self._group_display_name(group) if group else username,
                "remark": str(group.get("remark") or ""),
                "nick_name": str(group.get("nick_name") or ""),
            }
            added += 1
        if added:
            self._rebuild_groups_all_tree()
            self._rebuild_groups_watched_tree()
            self._mark_dirty()
            self._footer("已添加 {} 个群到待办白名单".format(added))
        else:
            self._footer("选中的群已经在待办白名单里")

    def _on_remove_group_selected(self) -> None:
        try:
            selection = self.tv_groups_watched.selection()
        except (tk.TclError, AttributeError):
            return
        if not selection:
            self._footer("请先在右侧「已监听的群」里选择群", error=True)
            return
        removed = 0
        for username in selection:
            username = str(username)
            if username in self._groups_watched:
                del self._groups_watched[username]
                removed += 1
        if removed:
            self._rebuild_groups_all_tree()
            self._rebuild_groups_watched_tree()
            self._mark_dirty()
            self._footer("已从待办白名单移除 {} 个群".format(removed))
        else:
            self._footer("没有可移除的群")

    def _on_group_all_double_click(self, event: Any = None) -> None:
        self._on_add_group_selected()

    def _on_group_watched_double_click(self, event: Any = None) -> None:
        self._on_remove_group_selected()

    # ==================================================================
    # 大模型页
    # ==================================================================
    def _read_float(
        self,
        var: tk.StringVar,
        label: str,
        low: float,
        high: float,
        errors: List[str],
        default: float = 0.0,
    ) -> float:
        raw = str(var.get() or "").strip()
        if not raw:
            errors.append("「{}」不能为空，需要填写 {}~{} 之间的数字。".format(label, low, high))
            return default
        try:
            value = float(raw)
        except ValueError:
            errors.append("「{}」需要填写 {}~{} 之间的数字。".format(label, low, high))
            return default
        return max(low, min(high, value))

    def _read_int(
        self,
        var: tk.StringVar,
        label: str,
        low: int,
        high: int,
        errors: List[str],
        default: int = 0,
    ) -> int:
        raw = str(var.get() or "").strip()
        if not raw:
            errors.append("「{}」不能为空，需要填写 {}~{} 的整数。".format(label, low, high))
            return default
        try:
            value = int(raw)
        except ValueError:
            try:
                value = int(float(raw))
            except (TypeError, ValueError):
                errors.append("「{}」需要填写 {}~{} 的整数。".format(label, low, high))
                return default
        return max(low, min(high, value))

    def _read_llm_fields(self, errors: List[str]) -> Dict[str, Any]:
        base_url = str(self.var_base_url.get() or "").strip()
        api_key = str(self.var_api_key.get() or "").strip()
        model = str(self.var_model.get() or "").strip()
        if not base_url:
            errors.append("「API 地址」不能为空。")
        if not model:
            errors.append("「模型」不能为空。")
        temperature = self._read_float(self.var_temperature, "temperature", 0.0, 2.0, errors, default=0.8)
        max_tokens = self._read_int(self.var_max_tokens, "max_tokens", 16, 4000, errors, default=300)
        timeout = self._read_int(self.var_timeout, "超时(秒)", 5, 120, errors, default=30)
        return {
            "base_url": base_url or str(DEFAULT_CONFIG["llm"]["base_url"]),
            "api_key": api_key,
            "model": model or str(DEFAULT_CONFIG["llm"]["model"]),
            "temperature": round(temperature, 2),
            "max_tokens": max_tokens,
            "timeout": timeout,
        }

    def _on_toggle_key_visible(self, event: Any = None, mark_dirty: bool = True) -> None:
        show = bool(self.var_show_key.get())
        try:
            self.entry_api_key.configure(show="" if show else "*")
        except (tk.TclError, AttributeError):
            pass
        if mark_dirty:
            self._mark_dirty()

    def _on_test_llm(self) -> None:
        if self._llm_testing:
            return
        errors: List[str] = []
        llm_values = self._read_llm_fields(errors)
        if errors:
            messagebox.showerror("参数有误", "请先修正以下问题：\n\n" + "\n".join("· " + e for e in errors), parent=self.root)
            return
        cfg = copy.deepcopy(self._read_config())
        llm_section = cfg.get("llm")
        if not isinstance(llm_section, dict):
            llm_section = {}
        llm_section.update(llm_values)
        cfg["llm"] = llm_section

        self._llm_testing = True
        try:
            self.btn_test_llm.configure(state="disabled", text="测试中…")
            self.lbl_llm_result.configure(text="正在测试连接…", foreground=HINT_COLOR)
        except tk.TclError:
            pass

        def done(result: Any) -> None:
            self._llm_testing = False
            try:
                self.btn_test_llm.configure(state="normal", text="测试连接")
            except tk.TclError:
                pass
            ok = False
            message = ""
            if isinstance(result, tuple) and len(result) >= 2:
                ok = bool(result[0])
                message = str(result[1] or "")
            elif isinstance(result, bool):
                ok = result
            else:
                ok = bool(result)
            if ok:
                text = "✔ 连接成功" + ("：" + message if message else "")
                color = OK_COLOR
            else:
                text = "✘ 连接失败" + ("：" + message if message else "")
                color = ERROR_COLOR
            try:
                self.lbl_llm_result.configure(text=text, foreground=color)
            except tk.TclError:
                pass
            self._footer("大模型连接测试：{}".format("成功" if ok else "失败"))

        def fail(exc: BaseException) -> None:
            self._llm_testing = False
            try:
                self.btn_test_llm.configure(state="normal", text="测试连接")
                self.lbl_llm_result.configure(text="✘ 测试出错：{}".format(exc), foreground=ERROR_COLOR)
            except tk.TclError:
                pass
            self._footer("大模型连接测试出错：{}".format(exc), error=True)

        self._run_background(lambda: self.controller.test_llm(cfg), done, fail)

    # ==================================================================
    # 保存 / 重新载入
    # ==================================================================
    def _collect_config(self) -> Tuple[Dict[str, Any], List[str]]:
        errors: List[str] = []
        cfg = copy.deepcopy(self._read_config())

        for section in (
            "llm",
            "personality",
            "format",
            "forbidden",
            "whitelist",
            "control",
            "reply",
            "stickers",
            "todo",
        ):
            if not isinstance(cfg.get(section), dict):
                cfg[section] = copy.deepcopy(DEFAULT_CONFIG[section])

        # 性格
        preset = str(self.var_preset.get() or "").strip() or str(DEFAULT_CONFIG["personality"]["preset"])
        if preset not in PERSONALITY_PRESETS:
            preset = "自定义"
        custom = self.txt_custom.get("1.0", "end-1c").strip()
        if preset == "自定义" and not custom:
            errors.append("选择「自定义」时，性格描述不能为空。")
        cfg["personality"] = {"preset": preset, "custom": custom}

        # 消息格式
        fmt = cfg["format"]
        fmt.update(
            {
                "max_chars": self._read_int(self.var_max_chars, "每条最多字数", 1, 2000, errors, default=50),
                "allow_emoji": bool(self.var_allow_emoji.get()),
                "max_bubbles": self._read_int(self.var_max_bubbles, "拆分成几条气泡", 1, 6, errors, default=1),
                "style_hint": str(self.var_style_hint.get() or "").strip(),
            }
        )
        cfg["format"] = fmt

        # 禁语
        phrases = [
            line.strip()
            for line in self.txt_forbidden.get("1.0", "end-1c").splitlines()
            if line.strip()
        ]
        cfg["forbidden"] = {
            "phrases": phrases,
            "max_retries": self._read_int(self.var_max_retries, "命中后重试次数", 0, 5, errors, default=1),
        }

        # 停止与接管
        control = cfg["control"]
        control.update(
            {
                "stop_phrase": str(self.var_stop_phrase.get() or "").strip()
                or str(DEFAULT_CONFIG["control"]["stop_phrase"]),
                "resume_after_minutes": self._read_int(
                    self.var_resume_after, "无消息自动恢复分钟数", 1, 1440, errors, default=30
                ),
                "manual_takeover": bool(self.var_manual_takeover.get()),
                "manual_takeover_minutes": self._read_int(
                    self.var_takeover_minutes, "接管分钟数", 1, 1440, errors, default=30
                ),
            }
        )
        cfg["control"] = control

        # 白名单
        whitelist = cfg["whitelist"]
        whitelist["friends"] = {
            username: {
                "display_name": str(info.get("display_name") or ""),
                "remark": str(info.get("remark") or ""),
                "nick_name": str(info.get("nick_name") or ""),
            }
            for username, info in self._white.items()
            if username
        }
        cfg["whitelist"] = whitelist

        # 待办（enabled/use_llm/groups 由本页维护，max_items/keep_days/keywords 等保留原配置）
        todo = cfg["todo"]
        todo.update(
            {
                "enabled": bool(self.var_todo_enabled.get()),
                "use_llm": bool(self.var_todo_use_llm.get()),
                "groups": {
                    username: {
                        "display_name": str(info.get("display_name") or ""),
                        "remark": str(info.get("remark") or ""),
                        "nick_name": str(info.get("nick_name") or ""),
                    }
                    for username, info in self._groups_watched.items()
                    if username
                },
            }
        )
        cfg["todo"] = todo

        # 大模型
        llm_values = self._read_llm_fields(errors)
        llm_section = cfg["llm"]
        llm_section.update(llm_values)
        cfg["llm"] = llm_section

        # 回复行为
        min_delay = self._read_float(self.var_min_delay, "最短延迟(秒)", 0.0, 600.0, errors, default=2.0)
        max_delay = self._read_float(self.var_max_delay, "最长延迟(秒)", 0.0, 600.0, errors, default=8.0)
        if min_delay > max_delay:
            errors.append("最短延迟不能大于最长延迟。")
        cfg["reply"] = {
            "min_delay_seconds": min_delay,
            "max_delay_seconds": max_delay,
            "coalesce_seconds": self._read_float(
                self.var_coalesce, "合并连续消息等待(秒)", 0.0, 60.0, errors, default=1.5
            ),
            "per_chat_min_interval_seconds": self._read_float(
                self.var_per_chat_interval, "同一好友两次回复间隔(秒)", 0.0, 3600.0, errors, default=60.0
            ),
            "max_replies_per_hour": self._read_int(
                self.var_max_per_hour, "每小时最多回复次数", 1, 1000, errors, default=20
            ),
            "context_messages": self._read_int(self.var_context_messages, "上下文消息条数", 0, 100, errors, default=12),
            "only_text": bool(self.var_only_text.get()),
            "skip_startup_backlog": bool(self.var_skip_startup_backlog.get()),
            "test_mode": bool(self.var_test_mode.get()),
        }
        sticker_chance_percent = self._read_float(
            self.var_sticker_chance, "表情包触发概率(%)", 0.0, 100.0,
            errors, default=70.0)
        cfg["stickers"] = {
            "enabled": bool(self.var_stickers_enabled.get()),
            "chance": round(sticker_chance_percent / 100.0, 4),
        }
        return cfg, errors

    def _on_save(self) -> None:
        if self._saving or self._quitting:
            return
        self._saving = True
        try:
            cfg, errors = self._collect_config()
        finally:
            self._saving = False

        if errors:
            messagebox.showerror(
                "保存失败",
                "请先修正以下问题：\n\n" + "\n".join("· " + e for e in errors),
                parent=self.root,
            )
            return

        try:
            ok, message = self.controller.apply_config(cfg)
        except Exception as exc:
            messagebox.showerror("保存失败", "保存配置时出错：{}".format(exc), parent=self.root)
            return
        if not ok:
            messagebox.showerror("保存失败", str(message or "保存配置失败。"), parent=self.root)
            return

        self._dirty = False
        self._refresh_title()
        self._footer("已保存并应用")
        try:
            fresh = self.controller.reload_config()
        except Exception:
            fresh = cfg
        self._load_form(fresh)
        self._refresh_title()
        self._refresh_soon()

    def _on_reload(self) -> None:
        if self._dirty:
            if not messagebox.askyesno(
                "重新载入",
                "当前有未保存的修改，重新载入会丢弃这些修改。\n是否继续？",
                parent=self.root,
            ):
                return
        try:
            cfg = self.controller.reload_config()
        except Exception as exc:
            messagebox.showerror("重新载入失败", "读取配置失败：{}".format(exc), parent=self.root)
            return
        self._dirty = False
        self._load_form(cfg)
        self._refresh_title()
        self._footer("已重新载入配置")
        self._refresh_soon()

    # ==================================================================
    # 显示 / 隐藏 / 退出
    # ==================================================================
    def _center_window(self) -> None:
        if self._centered:
            return
        self._centered = True
        try:
            self.root.update_idletasks()
            screen_width = self.root.winfo_screenwidth()
            screen_height = self.root.winfo_screenheight()
            x = max(0, (screen_width - WINDOW_WIDTH) // 2)
            y = max(0, (screen_height - WINDOW_HEIGHT) // 2 - 20)
            self.root.geometry("{}x{}+{}+{}".format(WINDOW_WIDTH, WINDOW_HEIGHT, x, y))
        except tk.TclError:
            pass

    def show_window(self) -> None:
        """显示设置窗口（必要时启动托盘和定时刷新）。"""
        if not self._alive:
            return
        self._ensure_tray()
        self._ensure_loops()
        self._center_window()
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            self.root.attributes("-topmost", True)
            self.root.after(300, self._drop_topmost)
        except tk.TclError:
            return
        self._refresh_now()

    def _drop_topmost(self) -> None:
        try:
            self.root.attributes("-topmost", False)
        except tk.TclError:
            pass

    def start_hidden(self) -> None:
        """启动时不显示窗口，只放托盘图标。"""
        if not self._alive:
            return
        self._ensure_tray()
        self._ensure_loops()
        if self._enable_tray and self._tray is None:
            # 托盘启动失败：不能把窗口藏起来，否则用户找不到程序
            self.show_window()
            messagebox.showwarning(
                "托盘不可用",
                "系统托盘图标启动失败，窗口将保持显示。\n请使用「退出程序」结束程序。",
                parent=self.root,
            )
            return
        try:
            self.root.withdraw()
        except tk.TclError:
            pass

    def hide_window(self) -> None:
        """关闭按钮：隐藏到托盘（不退出程序）。"""
        if not self._alive or self._quitting:
            return
        if self._enable_tray and self._tray is None:
            messagebox.showwarning(
                "无法隐藏",
                "托盘图标当前不可用，关闭窗口会隐藏到托盘后无法找回。\n请使用「退出程序」结束程序。",
                parent=self.root,
            )
            return
        try:
            self.root.withdraw()
        except tk.TclError:
            return
        self._footer("已隐藏到托盘；右键托盘图标可以重新打开设置。")

    def _window_visible(self) -> bool:
        try:
            if not self.root.winfo_exists():
                return False
            return self.root.state() not in ("withdrawn", "iconic")
        except tk.TclError:
            return False

    def quit_app(self) -> None:
        """真正退出：停止托盘 → controller.shutdown() → 销毁窗口。"""
        if self._quitting:
            return
        self._quitting = True
        try:
            self._shutdown_tray()
            try:
                self.controller.shutdown()
            except Exception:
                LOG.exception("关闭 controller 失败")
        finally:
            try:
                if self.root.winfo_exists():
                    self.root.destroy()
            except tk.TclError:
                pass

    def run(self) -> None:
        """进入 tkinter 主循环（阻塞直到窗口销毁）。"""
        self._ensure_tray()
        self._ensure_loops()
        self._in_mainloop = True
        try:
            self.root.mainloop()
        finally:
            self._in_mainloop = False
            self._shutdown_tray()
            if not self._quitting:
                self._quitting = True
                try:
                    self.controller.shutdown()
                except Exception:
                    LOG.exception("关闭 controller 失败")

    # ==================================================================
    # 托盘
    # ==================================================================
    def _ensure_tray(self) -> None:
        if not self._enable_tray or self._tray is not None or self._tray_failed:
            return
        if not self._alive:
            return
        try:
            from .tray import start_tray as _start_tray

            self._tray = _start_tray(
                status_provider=self._tray_status,
                action_sink=self._tray_actions.put,
                on_stopped=self._on_tray_exited,
            )
        except Exception as exc:
            LOG.exception("启动托盘失败")
            self._tray = None
            self._tray_failed = True
            self._tray_error = str(exc)

    def _tray_status(self) -> Dict[str, Any]:
        try:
            status = self.controller.get_status()
        except Exception:
            return {}
        return status if isinstance(status, dict) else {}

    def _on_tray_exited(self) -> None:
        try:
            self._tray_actions.put("tray_stopped")
        except Exception:  # pragma: no cover
            pass

    def _poll_actions(self) -> None:
        self._action_job = None
        if not self._alive or self._quitting:
            return
        self._drain_pending()
        while True:
            try:
                action = self._tray_actions.get_nowait()
            except queue.Empty:
                break
            try:
                self._handle_tray_action(action)
            except Exception:
                LOG.exception("处理托盘动作失败：%r", action)
            if self._quitting or not self._alive:
                return
        if self._alive and not self._quitting:
            try:
                self._action_job = self.root.after(ACTION_POLL_MS, self._poll_actions)
            except tk.TclError:
                pass

    def _handle_tray_action(self, action: str) -> None:
        if action == "show":
            self.show_window()
        elif action == "toggle":
            self._on_toggle_pause()
        elif action == "check":
            self._on_force_check()
        elif action == "quit":
            self.quit_app()
        elif action == "tray_stopped":
            self._on_tray_stopped()

    def _on_tray_stopped(self) -> None:
        if self._quitting or not self._alive:
            return
        if self._tray is None and self._tray_failed:
            # 已经处理过，避免重复
            return
        self._tray = None
        self._tray_failed = True
        self._footer("托盘图标已停止；关闭窗口将不会隐藏到托盘。", error=True)
        if not self._window_visible():
            self.show_window()

    def _shutdown_tray(self) -> None:
        tray = self._tray
        self._tray = None
        if tray is None:
            return
        try:
            tray.stop()
        except Exception:
            LOG.exception("停止托盘失败")

    # ==================================================================
    # 杂项
    # ==================================================================
    def _footer(self, text: str, error: bool = False) -> None:
        try:
            self.footer_label.configure(text=text, foreground=ERROR_COLOR if error else HINT_COLOR)
        except tk.TclError:
            pass

    def _on_destroy(self, event: Any = None) -> None:
        widget = getattr(event, "widget", None)
        if widget is not None and widget is not self.root:
            return
        self._alive = False
        for job in (self._tick_job, self._action_job):
            if not job:
                continue
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        self._tick_job = None
        self._action_job = None

    def _report_callback_exception(self, exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        self.tk_errors.append(text)
        print("[GUI] Tk 回调异常：\n" + text, file=sys.stderr)

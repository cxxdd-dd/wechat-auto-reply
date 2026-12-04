# -*- coding: utf-8 -*-
"""微信自动回复 —— 图形界面包。

对外导出：

    from app.gui import SettingsApp, start_tray, TrayHandle

    controller = Controller(cfg)
    controller.start()
    app = SettingsApp(controller)
    app.show_window()   # 或 app.start_hidden()（启动时不显示窗口，只放托盘图标）
    app.run()           # 进入 tkinter 事件循环，托盘在后台线程中运行
"""
from .settings_window import SettingsApp
from .tray import TrayHandle, start_tray

__all__ = ["SettingsApp", "TrayHandle", "start_tray"]

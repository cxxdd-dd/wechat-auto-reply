# -*- coding: utf-8 -*-
"""深色主题逐页截图工具（开发自检用）。

用 FakeController 构建设置窗口，逐页切换并截图到 tests/theme_pageN.png。
只操作 GUI，不接触真实微信、不发送消息、不写配置。

用法：
    python tools/ui_theme_shots.py
"""
from __future__ import annotations

import importlib.util
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _load_smoke_module():
    path = os.path.join(ROOT, "tests", "test_gui_smoke.py")
    spec = importlib.util.spec_from_file_location("gui_smoke_module", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def main() -> int:
    smoke = _load_smoke_module()
    from app.gui.settings_window import SettingsApp

    fake = smoke.FakeController()
    app = SettingsApp(fake, enable_tray=False)
    app.show_window()
    root = app.root
    root.geometry("940x780+40+40")
    root.update_idletasks()
    root.update()
    time.sleep(0.2)

    pages = [
        "概览",
        "白名单",
        "性格与格式",
        "禁语与停止规则",
        "大模型",
        "回复行为",
        "待办",
    ]
    out_dir = os.path.join(ROOT, "tests")
    os.makedirs(out_dir, exist_ok=True)
    saved = []
    for index, label in enumerate(pages):
        try:
            app.notebook.select(index)
        except Exception as exc:  # pragma: no cover - 仅自检工具
            print("切换标签失败：{} {}".format(label, exc))
            continue
        root.update_idletasks()
        root.update()
        time.sleep(0.35)
        path = os.path.join(out_dir, "theme_page{}.png".format(index))
        try:
            smoke.capture_window(app, path)
        except Exception as exc:  # pragma: no cover
            print("截图失败：{} {}".format(label, exc))
            continue
        saved.append(path)
        print("[{}] {} -> {}".format(index, label, path))

    try:
        app.quit_app()
    except Exception:
        try:
            root.destroy()
        except Exception:
            pass
    print("SAVED {} 张".format(len(saved)))
    return 0 if len(saved) == len(pages) else 1


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""在桌面创建「微信自动回复」快捷方式（并生成程序图标 assets/app.ico）。

用法（项目根目录）：python tools/install_shortcut.py
效果：桌面出现「微信自动回复」快捷方式，双击用 pythonw 启动 main.py 后台运行（托盘图标）。
"""
from __future__ import annotations

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

ASSETS_DIR = os.path.join(PROJECT_ROOT, "assets")
ICON_PATH = os.path.join(ASSETS_DIR, "app.ico")
MAIN_PATH = os.path.join(PROJECT_ROOT, "main.py")


def make_icon() -> str:
    """画一个绿色聊天气泡图标并保存为多尺寸 .ico。"""
    from PIL import Image, ImageDraw

    os.makedirs(ASSETS_DIR, exist_ok=True)
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # 圆角背景
    d.rounded_rectangle([8, 8, size - 8, size - 8], radius=52, fill=(46, 204, 113, 255))
    # 对话气泡
    d.rounded_rectangle([46, 62, 210, 170], radius=26, fill=(255, 255, 255, 255))
    d.polygon([(92, 168), (92, 214), (138, 170)], fill=(255, 255, 255, 255))
    # 气泡里的三个点
    for x in (92, 128, 164):
        d.ellipse([x - 9, 107, x + 9, 125], fill=(46, 204, 113, 255))
    img.save(
        ICON_PATH,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    return ICON_PATH


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    import win32com.client

    icon = make_icon()
    print("图标已生成：{}".format(icon))

    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    if not os.path.isdir(desktop):
        # 兼容 OneDrive 重定向的桌面
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                desktop = os.path.expandvars(winreg.QueryValueEx(key, "Desktop")[0])
        except Exception:
            pass
    lnk_path = os.path.join(desktop, "微信自动回复.lnk")

    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pythonw if os.path.isfile(pythonw) else sys.executable

    shell = win32com.client.Dispatch("WScript.Shell")
    shortcut = shell.CreateShortCut(lnk_path)
    shortcut.TargetPath = exe
    shortcut.Arguments = '"{}"'.format(MAIN_PATH)
    shortcut.WorkingDirectory = PROJECT_ROOT
    shortcut.IconLocation = icon
    shortcut.Description = "微信自动回复：白名单好友来消息时由大模型自动回复（托盘运行）"
    shortcut.WindowStyle = 7  # 最小化启动，配合 pythonw 完全不闪窗
    shortcut.Save()

    print("快捷方式已创建：{}".format(lnk_path))
    print("目标：{} \"{}\"".format(exe, MAIN_PATH))
    return 0


if __name__ == "__main__":
    sys.exit(main())

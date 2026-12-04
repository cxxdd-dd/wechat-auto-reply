# -*- coding: utf-8 -*-
"""按窗口标题抓取一个窗口的截图（不依赖窗口是否在前台）。

用法：
    python tools/capture_window.py "微信自动回复 - 设置" tests/running_gui.png
"""
from __future__ import annotations

import ctypes
import sys

import win32gui
import win32ui
from PIL import Image


def find_window(title: str):
    matched = []

    def _cb(hwnd, _extra):
        if not win32gui.IsWindow(hwnd):
            return
        if win32gui.GetWindowText(hwnd) == title:
            matched.append(hwnd)

    win32gui.EnumWindows(_cb, None)
    return matched


def capture(hwnd: int, path: str) -> None:
    win32gui.ShowWindow(hwnd, 9)  # SW_RESTORE：隐藏/最小化时也能抓内容
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        raise RuntimeError("窗口尺寸无效：{}".format((left, top, right, bottom)))
    hwnd_dc = win32gui.GetWindowDC(hwnd)
    try:
        src_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        mem_dc = src_dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(src_dc, width, height)
        mem_dc.SelectObject(bitmap)
        ok = ctypes.windll.user32.PrintWindow(hwnd, mem_dc.GetSafeHdc(), 2)
        if not ok:
            ctypes.windll.user32.PrintWindow(hwnd, mem_dc.GetSafeHdc(), 0)
        info = bitmap.GetInfo()
        bits = bitmap.GetBitmapBits(True)
        image = Image.frombuffer(
            "RGB", (info["bmWidth"], info["bmHeight"]), bits,
            "raw", "BGRX", 0, 1)
        image.save(path)
        win32gui.DeleteObject(bitmap.GetHandle())
        mem_dc.DeleteDC()
        src_dc.DeleteDC()
    finally:
        win32gui.ReleaseDC(hwnd, hwnd_dc)


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    title = sys.argv[1]
    path = sys.argv[2]
    hwnds = find_window(title)
    if not hwnds:
        print("没有找到标题为「{}」的窗口".format(title))
        return 1
    hwnd = hwnds[0]
    print("hwnd={} title={}".format(hwnd, win32gui.GetWindowText(hwnd)))
    capture(hwnd, path)
    print("已保存：{}".format(path))
    return 0


if __name__ == "__main__":
    sys.exit(main())

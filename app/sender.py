# -*- coding: utf-8 -*-
"""微信消息发送（Windows 键鼠级 UI 自动化；文本逐字输入，表情包按图片发送）。

技术路线（已在本机微信 4.2.1.8 实测通过）：
1. 通过 vendored UIA 驱动（只读方式热激活 Qt 无障碍开关）拿到会话列表控件；
2. 在会话列表中点击目标联系人所在行，并**严格校验**当前聊天标题；
3. 点击输入框 -> Ctrl+A/Delete 清空 -> Unicode SendInput 逐字输入（随机间隔）；
   本地表情包则是把图片以 CF_DIB 放入剪贴板 -> Ctrl+V -> 确认输入框出现图片预览；
4. 回读输入框内容/确认图片预览 -> Enter 发送；
5. 从本机数据库（只读解密）确认消息真的入库。

安全原则：
- 任何一步校验失败都中止，绝不"盲发"；
- 不注入微信进程、不发生协议封包，只模拟键鼠 + 只读数据库；
- 发送前必须确认当前聊天就是目标好友，避免把消息误发到别的会话。
"""
from __future__ import annotations

import ctypes
import logging
import os
import random
import threading
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import config as appconfig

log = logging.getLogger(__name__)

user32 = ctypes.windll.user32

# ---- Win32 SendInput 结构 -------------------------------------------------
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_WHEEL = 0x0800
SW_MINIMIZE = 6

VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_A = 0x41
VK_V = 0x56
VK_DELETE = 0x2E


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_size_t)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]


def _send_input(inp: _INPUT) -> None:
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def kb_event(vk: int = 0, scan: int = 0, flags: int = 0) -> None:
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki.wVk = vk
    inp.u.ki.wScan = scan
    inp.u.ki.dwFlags = flags
    _send_input(inp)


def wheel_event(delta: int) -> None:
    inp = _INPUT()
    inp.type = INPUT_MOUSE
    inp.u.mi.mouseData = delta & 0xFFFFFFFF
    inp.u.mi.dwFlags = MOUSEEVENTF_WHEEL
    _send_input(inp)


def _walk(ctrl, max_depth: int = 50, max_nodes: int = 4000):
    """深度优先遍历 UIA 树（防御式，异常即停）。"""
    stack = [(ctrl, 0)]
    seen = 0
    while stack:
        node, depth = stack.pop()
        yield node, depth
        seen += 1
        if depth >= max_depth or seen >= max_nodes:
            continue
        try:
            children = node.GetChildren()
        except Exception:  # noqa: BLE001
            continue
        for child in reversed(children):
            stack.append((child, depth + 1))


class SendError(RuntimeError):
    pass


@dataclass
class SendResult:
    ok: bool
    error: str = ""
    verified: bool = False
    sent_text: str = ""
    local_id: Optional[int] = None
    elapsed: float = 0.0
    image_name: str = ""


class WeChatSender:
    """把一条文本消息发送给指定好友（通过微信 UI）。

    多开微信时，一个实例绑定一个微信主窗口（hwnd）；所有发送共享一把全局锁，
    保证同一时刻只有一个微信窗口被置前并接收模拟键盘输入。
    """

    # 多账号场景下所有 WeChatSender 共用：同一时刻只允许一条消息在发送，
    # 否则两个窗口会抢前台焦点，键击可能落到错误的窗口。
    SEND_LOCK = threading.RLock()

    def __init__(self, hwnd: Optional[int] = None) -> None:
        self._ui = None  # WeChatUIA 实例
        self._hwnd = hwnd
        self._lock = threading.RLock()

    @property
    def hwnd(self) -> Optional[int]:
        return self._hwnd

    def set_window(self, hwnd: Optional[int]) -> None:
        """绑定/切换微信主窗口（微信重启后 PID/hwnd 变化时调用）。"""
        if hwnd and hwnd != self._hwnd:
            self._hwnd = hwnd
            self._ui = None

    # ------------------------------------------------------------------
    # UI 对象
    # ------------------------------------------------------------------
    def _ensure_ui(self):
        if self._ui is None:
            from wechatauto.uia_driver import WeChatUIA
            self._ui = WeChatUIA(hwnd=self._hwnd) if self._hwnd else WeChatUIA()
        if not self._ui.ensure_window():
            raise SendError("找不到微信主窗口（微信未启动或未登录）")
        if not self._ui.is_materialized():
            if not self._ui.ensure_materialized(timeout=10.0):
                raise SendError("微信 UIA 无法就绪（无障碍开关激活失败）")
        return self._ui

    def reset(self) -> None:
        self._ui = None

    def is_available(self) -> bool:
        try:
            self._ensure_ui()
            return True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------
    # 会话列表
    # ------------------------------------------------------------------
    @staticmethod
    def _session_items(win) -> List[Any]:
        items = []
        try:
            for ctrl, _depth in _walk(win):
                try:
                    aid = ctrl.AutomationId or ""
                except Exception:  # noqa: BLE001
                    continue
                if aid.startswith("session_item_"):
                    items.append(ctrl)
        except Exception as exc:  # noqa: BLE001
            log.debug("遍历会话列表异常：%s", exc)
        return items

    @staticmethod
    def _row_name(ctrl) -> str:
        try:
            name = (ctrl.Name or "").strip()
        except Exception:  # noqa: BLE001
            return ""
        return name.splitlines()[0].strip() if name else ""

    def _find_row(self, win, display_name: str, max_pages: int = 18):
        """在会话列表里找目标行；先滚到顶再逐页向下扫描。"""
        target_aids = {"session_item_" + display_name}
        try:
            sl = None
            sl = next((c for c, _d in _walk(win)
                       if (getattr(c, "AutomationId", "") or "") == "session_list"),
                      None)
        except Exception:  # noqa: BLE001
            sl = None
        if sl is None:
            raise SendError("找不到微信会话列表（窗口结构异常）")
        rc = sl.BoundingRectangle
        cx, cy = (rc.left + rc.right) // 2, (rc.top + rc.bottom) // 2

        # 滚到列表顶部（多滚几次，确保确实到头）
        user32.SetCursorPos(int(cx), int(cy))
        time.sleep(0.15)
        for _ in range(2):
            wheel_event(3600)
            time.sleep(0.6)

        seen = set()
        for page in range(max_pages):
            for item in self._session_items(win):
                try:
                    aid = item.AutomationId or ""
                except Exception:  # noqa: BLE001
                    continue
                key = aid or id(item)
                if key in seen:
                    continue
                seen.add(key)
                if aid in target_aids or self._row_name(item) == display_name:
                    return item
            # 下一页
            user32.SetCursorPos(int(cx), int(cy))
            time.sleep(0.1)
            wheel_event(-720)  # 6 notches ≈ 6 行
            time.sleep(0.7)
        return None

    # ------------------------------------------------------------------
    # 打开会话
    # ------------------------------------------------------------------
    def open_chat(self, display_name: str, ui=None) -> bool:
        ui = ui or self._ensure_ui()
        win = ui._win
        last_err = ""
        for attempt in range(2):
            row = self._find_row(win, display_name)
            if row is None:
                last_err = "会话列表中找不到「%s」（请确认好友最近有会话）" % display_name
                time.sleep(0.5)
                continue
            try:
                row.ScrollIntoView()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.2)
            if not ui._click_ctrl(row):
                last_err = "点击会话行失败"
                continue
            time.sleep(1.2)
            current = ui.current_chat()
            if current == display_name:
                return True
            last_err = "点击后当前会话是「%s」，不是「%s」" % (current, display_name)
            log.warning("打开会话校验失败（第 %d 次）：%s", attempt + 1, last_err)
            time.sleep(0.6)
        raise SendError(last_err or "打开会话失败")

    # ------------------------------------------------------------------
    # 键盘输入
    # ------------------------------------------------------------------
    def _type_unicode(self, text: str, lo: float, hi: float,
                      cancel: Optional[Callable[[], bool]] = None) -> None:
        """逐字输出（Unicode SendInput），字符间随机停顿，模拟人工打字。

        注意：SendInput 的 KEYEVENTF_UNICODE 只接受 UTF-16 码元，emoji 等
        补充平面字符要拆成代理对逐个发送，否则会被截断成错误字符。
        """
        raw = text.encode("utf-16-le", errors="ignore")
        for i in range(0, len(raw), 2):
            if cancel is not None and cancel():
                raise SendError("发送已取消")
            scan = raw[i] | (raw[i + 1] << 8)
            kb_event(scan=scan, flags=KEYEVENTF_UNICODE)
            kb_event(scan=scan, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
            time.sleep(random.uniform(lo, hi))

    @staticmethod
    def _press(vk: int) -> None:
        scan = user32.MapVirtualKeyW(vk, 0)
        kb_event(vk=vk, scan=scan)
        time.sleep(0.04)
        kb_event(vk=vk, scan=scan, flags=KEYEVENTF_KEYUP)

    def _clear_input(self, ui) -> None:
        scan_ctrl = user32.MapVirtualKeyW(VK_CONTROL, 0)
        scan_a = user32.MapVirtualKeyW(VK_A, 0)
        kb_event(vk=VK_CONTROL, scan=scan_ctrl)
        kb_event(vk=VK_A, scan=scan_a)
        kb_event(vk=VK_A, scan=scan_a, flags=KEYEVENTF_KEYUP)
        kb_event(vk=VK_CONTROL, scan=scan_ctrl, flags=KEYEVENTF_KEYUP)
        time.sleep(0.12)
        self._press(VK_DELETE)
        time.sleep(0.15)

    @staticmethod
    def _norm(text: str) -> str:
        return "".join((text or "").split())

    @staticmethod
    def _require_foreground(ui, hwnd: int) -> None:
        """确认目标微信窗口在前台，否则尝试重新置前后仍失败就取消发送。"""
        if not hwnd:
            return
        for attempt in range(2):
            try:
                if int(user32.GetForegroundWindow()) == int(hwnd):
                    return
            except Exception:  # noqa: BLE001
                return
            if attempt == 0:
                try:
                    ui.ensure_window(wake=False)
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.4)
        raise SendError("微信窗口不在前台（可能被其他窗口抢走焦点），已取消发送")

    # ------------------------------------------------------------------
    # 发送 + 校验
    # ------------------------------------------------------------------
    def send_text(self, db, username: str, display_name: str, text: str,
                  cfg: Dict[str, Any],
                  cancel: Optional[Callable[[], bool]] = None) -> SendResult:
        """发送一条文本消息。db 为 app.wechat_db.WeChatData（用于入库校验）。

        返回 SendResult：ok 表示已发送；verified 表示数据库确认入库。
        """
        t_start = time.time()
        text = (text or "").strip()
        if not text:
            return SendResult(False, "消息内容为空")
        if "\n" in text or "\r" in text:
            text = " ".join(text.splitlines())
        fmt = cfg.get("format", {})
        max_chars = int(fmt.get("max_chars") or 50)
        if len(text) > max_chars:
            text = text[:max_chars]
        wx = cfg.get("wechat", {})
        lo = float(wx.get("typing_min_interval", 0.06))
        hi = max(lo, float(wx.get("typing_max_interval", 0.18)))

        with WeChatSender.SEND_LOCK, self._lock:
            ui = None
            was_minimized = False
            hwnd = 0
            try:
                ui = self._ensure_ui()
                win = ui._win
                try:
                    hwnd = int(getattr(win, "NativeWindowHandle", 0)) or 0
                except Exception:  # noqa: BLE001
                    hwnd = 0
                if hwnd:
                    try:
                        was_minimized = bool(user32.IsIconic(hwnd))
                    except Exception:  # noqa: BLE001
                        was_minimized = False

                if hwnd and was_minimized:
                    try:
                        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                        time.sleep(0.6)
                        ui.ensure_window(wake=False)
                    except Exception:  # noqa: BLE001
                        pass

                self.open_chat(display_name, ui=ui)

                # 多开场景防护：其他微信窗口/用户操作可能抢走前台焦点，键击会
                # 落到别人窗口里。输入前必须确认目标窗口仍在前台。
                self._require_foreground(ui, hwnd)

                input_ctrl = ui._chat_input()
                if input_ctrl is None:
                    raise SendError("找不到聊天输入框（可能当前不是好友会话）")
                rc = input_ctrl.BoundingRectangle
                user32.SetCursorPos(int((rc.left + rc.right) / 2),
                                    int((rc.top + rc.bottom) / 2))
                time.sleep(0.2)
                user32.mouse_event(0x0002, 0, 0, 0, 0)
                time.sleep(0.04)
                user32.mouse_event(0x0004, 0, 0, 0, 0)
                time.sleep(0.3)

                self._clear_input(ui)

                if cancel is not None and cancel():
                    raise SendError("发送已取消")
                self._type_unicode(text, lo, hi, cancel=cancel)
                time.sleep(0.35)

                got = ""
                try:
                    got = ui._read_edit_value(input_ctrl) or ""
                except Exception as exc:  # noqa: BLE001
                    log.debug("回读输入框失败：%s", exc)
                if self._norm(got) != self._norm(text):
                    log.warning("输入框回读不一致：输入=%r 回读=%r", text, got)
                    self._clear_input(ui)
                    # 重试一次输入
                    self._type_unicode(text, lo, hi, cancel=cancel)
                    time.sleep(0.35)
                    try:
                        got = ui._read_edit_value(input_ctrl) or ""
                    except Exception:  # noqa: BLE001
                        got = ""
                    if self._norm(got) != self._norm(text):
                        raise SendError("输入框内容回读不一致，已放弃发送（未按回车）")

                # 发送前最后一道安全校验：当前聊天必须仍是目标好友
                current = ui.current_chat()
                if current != display_name:
                    raise SendError("发送前会话校验失败：当前是「%s」，不是「%s」"
                                    % (current, display_name))
                self._require_foreground(ui, hwnd)

                self._press(VK_RETURN)
                time.sleep(0.9)

                verified, local_id = self._verify_sent(db, username, text, t_start)
                elapsed = round(time.time() - t_start, 2)
                if not verified:
                    log.warning("消息已按回车，但数据库未确认入库（%s）", display_name)
                return SendResult(True, "", verified=verified, sent_text=text,
                                  local_id=local_id, elapsed=elapsed)
            except SendError as exc:
                return SendResult(False, str(exc), sent_text=text,
                                  elapsed=round(time.time() - t_start, 2))
            except Exception as exc:  # noqa: BLE001
                log.exception("发送消息异常")
                self._ui = None
                return SendResult(False, "发送异常：%s" % exc, sent_text=text,
                                  elapsed=round(time.time() - t_start, 2))
            finally:
                # 恢复微信窗口原本的最小化状态（不改变用户窗口位置）
                try:
                    if was_minimized and hwnd and cfg.get("wechat", {}).get(
                            "restore_window_state", True):
                        user32.ShowWindow(hwnd, SW_MINIMIZE)
                except Exception:  # noqa: BLE001
                    pass

    # ------------------------------------------------------------------
    # 本地图片（表情包）发送
    # ------------------------------------------------------------------
    @staticmethod
    def _copy_image_to_clipboard(image_path: str) -> None:
        """把一张本地图片以 CF_DIB 写入剪贴板（不依赖微信收藏表情面板）。"""
        try:
            import io
            import win32clipboard
            import win32con
            from PIL import Image
        except Exception as exc:  # noqa: BLE001
            raise SendError("缺少发送图片所需组件（Pillow/pywin32）：%s" % exc)
        try:
            with Image.open(image_path) as img:
                try:
                    img.seek(0)  # 动图只取第一帧
                except Exception:  # noqa: BLE001
                    pass
                rgba = img.convert("RGBA")
                # 用白底合成透明区域，避免剪贴板里变成黑色背景。
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                buf = io.BytesIO()
                bg.save(buf, "BMP")
                dib = buf.getvalue()[14:]  # 去掉 14 字节 BITMAPFILEHEADER 即 CF_DIB
        except SendError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SendError("读取表情包图片失败：%s" % exc)
        if not dib:
            raise SendError("表情包图片为空")
        opened = False
        for _ in range(8):
            try:
                win32clipboard.OpenClipboard()
                opened = True
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        if not opened:
            raise SendError("剪贴板正被其他程序占用，图片未复制")
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_DIB, dib)
        except Exception as exc:  # noqa: BLE001
            raise SendError("写入剪贴板失败：%s" % exc)
        finally:
            try:
                win32clipboard.CloseClipboard()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _paste_clipboard() -> None:
        """发送 Ctrl+V（剪贴板内容由调用方提前放好）。"""
        scan_ctrl = user32.MapVirtualKeyW(VK_CONTROL, 0)
        scan_v = user32.MapVirtualKeyW(VK_V, 0)
        kb_event(vk=VK_CONTROL, scan=scan_ctrl)
        kb_event(vk=VK_V, scan=scan_v)
        kb_event(vk=VK_V, scan=scan_v, flags=KEYEVENTF_KEYUP)
        kb_event(vk=VK_CONTROL, scan=scan_ctrl, flags=KEYEVENTF_KEYUP)

    def _latest_local_id(self, db, username: str) -> Optional[int]:
        """记录发送前最新 local_id，用于确认之后真的新增了一条图片消息。"""
        if db is None:
            return None
        try:
            msgs = db.get_messages(username, limit=12)
        except Exception:  # noqa: BLE001
            return None
        best: Optional[int] = None
        for msg in msgs or ():
            try:
                lid = int(msg.get("local_id"))
            except (TypeError, ValueError):
                continue
            if best is None or lid > best:
                best = lid
        return best

    def send_image(self, db, username: str, display_name: str, image_path: str,
                   cfg: Dict[str, Any],
                   cancel: Optional[Callable[[], bool]] = None) -> SendResult:
        """把本地图片作为普通图片消息发给好友（剪贴板粘贴 + Enter，并校验入库）。

        用于本地「表情包」文件夹自动配图：图片直接以普通图片气泡发出，不打开
        微信收藏表情面板。返回 SendResult；ok=True 表示已粘贴并按下回车，
        verified=True 表示数据库确认新增了一条自己发出的「图片」消息。
        """
        t_start = time.time()
        path = os.path.abspath(str(image_path or ""))
        name = os.path.basename(path)
        if not image_path or not os.path.isfile(path):
            return SendResult(False, "表情包图片不存在：%s" % (image_path or ""),
                              elapsed=round(time.time() - t_start, 2))
        if os.path.splitext(name)[1].lower() not in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"):
            return SendResult(False, "不支持的表情包图片格式：%s" % name,
                              elapsed=round(time.time() - t_start, 2))

        with WeChatSender.SEND_LOCK, self._lock:
            ui = None
            was_minimized = False
            hwnd = 0
            pasted = False
            sent = False
            baseline: Optional[int] = None
            try:
                ui = self._ensure_ui()
                win = ui._win
                try:
                    hwnd = int(getattr(win, "NativeWindowHandle", 0)) or 0
                except Exception:  # noqa: BLE001
                    hwnd = 0
                if hwnd:
                    try:
                        was_minimized = bool(user32.IsIconic(hwnd))
                    except Exception:  # noqa: BLE001
                        was_minimized = False
                if hwnd and was_minimized:
                    try:
                        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                        time.sleep(0.6)
                        ui.ensure_window(wake=False)
                    except Exception:  # noqa: BLE001
                        pass

                baseline = self._latest_local_id(db, username)
                self.open_chat(display_name, ui=ui)
                self._require_foreground(ui, hwnd)

                input_ctrl = ui._chat_input()
                if input_ctrl is None:
                    raise SendError("找不到聊天输入框（可能当前不是好友会话）")
                rc = input_ctrl.BoundingRectangle
                user32.SetCursorPos(int((rc.left + rc.right) / 2),
                                    int((rc.top + rc.bottom) / 2))
                time.sleep(0.2)
                user32.mouse_event(0x0002, 0, 0, 0, 0)
                time.sleep(0.04)
                user32.mouse_event(0x0004, 0, 0, 0, 0)
                time.sleep(0.3)

                # 先清空输入框里的残留草稿，再放图片；避免图片和旧文字一起被发出去。
                self._clear_input(ui)
                if cancel is not None and cancel():
                    raise SendError("发送已取消")

                self._copy_image_to_clipboard(path)
                self._paste_clipboard()

                got = ""
                for _ in range(10):
                    time.sleep(0.3)
                    try:
                        got = ui._read_edit_value(input_ctrl) or ""
                    except Exception:  # noqa: BLE001
                        got = ""
                    if "\ufffc" in got:
                        break
                if "\ufffc" not in got:
                    raise SendError("图片未成功进入输入框，已放弃发送（未按回车）")
                pasted = True

                # 发送前最后两道安全校验：当前聊天仍是目标好友 + 微信仍在前台。
                current = ui.current_chat()
                if current != display_name:
                    raise SendError("发送前会话校验失败：当前是「%s」，不是「%s」"
                                    % (current, display_name))
                self._require_foreground(ui, hwnd)
                if cancel is not None and cancel():
                    raise SendError("发送已取消")

                self._press(VK_RETURN)
                sent = True
                time.sleep(1.0)

                verified, local_id = self._verify_image_sent(
                    db, username, t_start, baseline)
                elapsed = round(time.time() - t_start, 2)
                if not verified:
                    log.warning("图片已按回车，但数据库未确认入库（%s）", display_name)
                return SendResult(True, "", verified=verified, sent_text="[表情包]",
                                  local_id=local_id, elapsed=elapsed, image_name=name)
            except SendError as exc:
                return SendResult(False, str(exc), elapsed=round(time.time() - t_start, 2),
                                  image_name=name)
            except Exception as exc:  # noqa: BLE001
                log.exception("发送图片异常")
                self._ui = None
                return SendResult(False, "发送图片异常：%s" % exc,
                                  elapsed=round(time.time() - t_start, 2), image_name=name)
            finally:
                # 已粘贴但没发出去（例如会话被切走/用户取消）：清掉输入框里的图片，
                # 不留半成品；只清理仍属于目标会话的输入框。
                if pasted and not sent and ui is not None:
                    try:
                        if ui.current_chat() == display_name:
                            self._clear_input(ui)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    if was_minimized and hwnd and cfg.get("wechat", {}).get(
                            "restore_window_state", True):
                        user32.ShowWindow(hwnd, SW_MINIMIZE)
                except Exception:  # noqa: BLE001
                    pass

    def _verify_image_sent(self, db, username: str, t_start: float,
                           baseline: Optional[int]) -> Tuple[bool, Optional[int]]:
        """从数据库确认新增了一条自己发出的「图片」消息（最多等约 6 秒）。"""
        if db is None:
            return False, None
        for attempt in range(6):
            try:
                msgs = db.get_messages(username, limit=8)
            except Exception as exc:  # noqa: BLE001
                log.debug("图片入库校验读库失败（第 %d 次）：%s", attempt + 1, exc)
                time.sleep(0.6)
                continue
            for msg in msgs or ():
                if msg.get("type") != "图片":
                    continue
                sender = msg.get("sender_username") or ""
                try:
                    is_self = sender == db.self_username
                except Exception:  # noqa: BLE001
                    is_self = False
                if not is_self:
                    continue
                try:
                    lid = int(msg.get("local_id"))
                except (TypeError, ValueError):
                    lid = -1
                if baseline is not None and lid <= baseline:
                    continue
                if baseline is None:
                    try:
                        ctime = int(msg.get("create_time") or 0)
                    except (TypeError, ValueError):
                        ctime = 0
                    if ctime and ctime < int(t_start) - 3:
                        continue
                return True, msg.get("local_id")
            time.sleep(0.6)
        return False, None

    @staticmethod
    def _loose_match(a: str, b: str) -> bool:
        na, nb = "".join(a.split()), "".join(b.split())
        if na == nb:
            return True
        if not na or not nb:
            return False
        if nb in na or na in nb:
            return True
        return SequenceMatcher(None, na, nb).ratio() >= 0.9

    def _verify_sent(self, db, username: str, text: str,
                     t_start: float) -> Tuple[bool, Optional[int]]:
        """从数据库确认消息已入库（最多等 6 秒）。"""
        if db is None:
            return False, None
        for attempt in range(6):
            try:
                msgs = db.get_messages(username, limit=6)
            except Exception as exc:  # noqa: BLE001
                log.debug("入库校验读库失败（第 %d 次）：%s", attempt + 1, exc)
                time.sleep(0.6)
                continue
            for msg in msgs:
                if msg.get("type") != "文本":
                    continue
                sender = msg.get("sender_username") or ""
                try:
                    is_self = sender == db.self_username
                except Exception:  # noqa: BLE001
                    is_self = False
                if not is_self:
                    continue
                try:
                    ctime = int(msg.get("create_time") or 0)
                except (TypeError, ValueError):
                    ctime = 0
                if ctime and ctime < int(t_start) - 120:
                    continue
                if self._loose_match(str(msg.get("content") or ""), text):
                    return True, msg.get("local_id")
            time.sleep(0.7)
        return False, None

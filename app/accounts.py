# -*- coding: utf-8 -*-
"""发现本机「当前已登录的微信账号」，支持同时登录多个微信（多开）。

微信 4.x 多开时会有多个 Weixin.exe 进程、多个标题都为「微信」的主窗口，
且账号目录（D:\\xwechat_files\\wxid_xxx_xxxx）也无法从窗口标题区分。本模块
用密码学校验建立「进程 -> 账号目录」的映射：

1. 枚举所有 Weixin 主窗口（class=Qt51514QWindowIcon，标题「微信」）得到 PID；
2. 对每个 PID 只读扫描进程内存，收集候选 SQLCipher 密钥材料（不注入、不改内存）；
3. 用候选密钥逐个尝试解密各账号目录的库文件首页（HMAC 校验），能解开的
   账号目录就是该进程当前登录的账号。

这样即使微信更新重写所有 .db 改了 mtime，也不会选错账号（db.py 里按 mtime
猜账号的启发式在多开场景会选错，所以必须显式指定账号）。
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

MAIN_WINDOW_CLASS = "Qt51514QWindowIcon"
_TITLE_KEYWORDS = ("微信", "WeChat", "Weixin")

# 进程级缓存：pid -> (hwnd, account)。微信窗口存活期间映射不会变，
# 定时重新发现账号时直接复用，避免反复扫内存（每次 2~4 秒）。
_PID_CACHE: Dict[int, Tuple[int, str]] = {}


@dataclass
class LoggedInAccount:
    """一个已登录的微信账号。"""

    account: str          # 账号目录名，例如 wxid_xxxxxxxx_07a6
    hwnd: int             # 主窗口句柄
    pid: int              # Weixin.exe 进程 PID
    wxid: str = ""        # 微信号（去掉目录末尾 4 位哈希）
    nickname: str = ""    # 本人昵称（由 Controller 连接数据库后填充）

    @property
    def label(self) -> str:
        return self.nickname or self.wxid or self.account


def _wxid_from_account(account: str) -> str:
    return re.sub(r"_\w{4}$", "", account or "")


# ---------------------------------------------------------------------------
# 窗口枚举
# ---------------------------------------------------------------------------
def _window_normal_area(hwnd: int) -> int:
    """窗口「正常」尺寸的面积（最小化时 GetWindowRect 不可靠，用 placement）。"""
    try:
        import win32gui
        placement = win32gui.GetWindowPlacement(hwnd)
        rc = placement[4] if len(placement) >= 5 else None
        if rc:
            return max(1, rc[2] - rc[0]) * max(1, rc[3] - rc[1])
    except Exception:  # noqa: BLE001
        pass
    try:
        import win32gui
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        return max(1, right - left) * max(1, bottom - top)
    except Exception:  # noqa: BLE001
        return 1


def _is_main_window_title(title: str) -> bool:
    title = (title or "").strip()
    if not title:
        return False
    if "聊天记录" in title or "的聊天" in title:
        return False
    if title in ("微信", "WeChat", "Weixin"):
        return True
    return any(k in title for k in _TITLE_KEYWORDS)


def list_wechat_windows() -> List[Tuple[int, int]]:
    """返回微信主窗口 [(hwnd, pid)]，每个 PID 只保留面积最大的那个窗口。"""
    import win32gui
    import win32process

    found: Dict[int, Tuple[int, int]] = {}
    try:
        def _cb(hwnd, _lparam):
            try:
                if win32gui.GetClassName(hwnd) != MAIN_WINDOW_CLASS:
                    return True
                title = win32gui.GetWindowText(hwnd) or ""
                if not _is_main_window_title(title):
                    return True
                _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
                if not pid:
                    return True
                area = _window_normal_area(hwnd)
                old = found.get(pid)
                if old is None or area > old[0]:
                    found[pid] = (area, hwnd)
            except Exception:  # noqa: BLE001
                pass
            return True

        win32gui.EnumWindows(_cb, None)
    except Exception as exc:  # noqa: BLE001
        log.warning("枚举微信窗口失败：%s", exc)
        return []
    return [(hwnd, pid) for pid, (_area, hwnd) in found.items()]


# ---------------------------------------------------------------------------
# 进程 -> 账号目录 映射（只读内存扫描 + 库文件首页校验）
# ---------------------------------------------------------------------------
def _match_pid_account(db_dir: str, pid: int,
                       account_dirs: List[str]) -> str:
    """判断 PID 属于哪个账号目录；判定不了返回空串。"""
    from wechatauto.db import WeChatDB  # 延迟导入（需 paths.bootstrap 后）

    probe = object.__new__(WeChatDB)
    probe.db_dir = db_dir
    try:
        cands = WeChatDB._collect_key_candidates(probe, int(pid), set())
    except Exception as exc:  # noqa: BLE001
        log.debug("扫描 PID %s 的密钥候选失败：%s", pid, exc)
        return ""
    if not cands:
        return ""

    best_account = ""
    best_score = 0
    for account in account_dirs:
        try:
            p = object.__new__(WeChatDB)
            p.db_dir = db_dir
            p.account = account
            p.account_dir = os.path.join(db_dir, account)
            p._db_files = WeChatDB._collect_db_files(p)
            if not p._db_files:
                continue
            keys = WeChatDB._keys_from_candidates(p, cands)
        except Exception as exc:  # noqa: BLE001
            log.debug("账号 %s 密钥校验失败：%s", account, exc)
            continue
        score = len(keys)
        if score > best_score:
            best_account, best_score = account, score
    if best_score <= 0:
        return ""
    log.info("PID %s 对应账号目录 %s（%d 个库可解密）", pid, best_account, best_score)
    return best_account


def _account_dirs(db_dir: str) -> List[str]:
    from wechatauto.db import _find_account_dirs
    try:
        dirs = _find_account_dirs(db_dir)
    except Exception:  # noqa: BLE001
        return []
    return [os.path.basename(d) for d in dirs]


def discover_logged_in_accounts(db_dir: Optional[str] = None
                                ) -> List[LoggedInAccount]:
    """发现当前已登录的微信账号列表（每个账号一个主窗口）。

    找不到任何窗口时返回 []，由 Controller 决定降级策略。
    """
    windows = list_wechat_windows()
    if not windows:
        return []
    from wechatauto.db import auto_detect_db_dir

    db_dir = db_dir or auto_detect_db_dir()
    if not db_dir:
        log.warning("未找到微信数据目录，无法识别微信账号")
        return []
    dirs = _account_dirs(db_dir)
    if not dirs:
        return []

    accounts: List[LoggedInAccount] = []
    seen_accounts = set()
    for hwnd, pid in windows:
        cached = _PID_CACHE.get(pid)
        account = ""
        if cached is not None and cached[0] == hwnd:
            account = cached[1]
        if not account:
            account = _match_pid_account(db_dir, pid, dirs)
            if account:
                _PID_CACHE[pid] = (hwnd, account)
        if not account:
            log.warning("无法识别 PID %s 窗口对应的微信账号（可能刚启动/权限不足）", pid)
            continue
        # 一个账号只绑定一个窗口；同名账号出现多个窗口时保留第一个
        if account in seen_accounts:
            continue
        seen_accounts.add(account)
        accounts.append(LoggedInAccount(account=account, hwnd=int(hwnd), pid=int(pid),
                                        wxid=_wxid_from_account(account)))
    # 清理已不存在进程的缓存
    alive_pids = {pid for _hwnd, pid in windows}
    for pid in list(_PID_CACHE):
        if pid not in alive_pids:
            _PID_CACHE.pop(pid, None)
    return accounts


def clear_cache() -> None:
    """清空进程映射缓存（微信重启/窗口变化排查用）。"""
    _PID_CACHE.clear()

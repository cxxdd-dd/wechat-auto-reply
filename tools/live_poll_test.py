# -*- coding: utf-8 -*-
"""真实环境冒烟：只读数据库轮询 + 控制器生命周期（不发送任何消息、不激活微信窗口）。

运行：python tools/live_poll_test.py [seconds]
安全说明：本脚本只读取微信数据库并打印状态，白名单为空，不会触发发送。
"""
from __future__ import annotations

import copy
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import paths  # noqa: E402

paths.bootstrap()
from app.logs import setup_logging  # noqa: E402

setup_logging("INFO")

from app.config import DEFAULT_CONFIG  # noqa: E402
from app.controller import Controller  # noqa: E402


def main() -> int:
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 10.0
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["enabled"] = False
    cfg["whitelist"]["friends"] = {}
    c = Controller(cfg)
    print("控制器已创建，启动后台轮询……")
    c.start()
    deadline = time.time() + seconds
    while time.time() < deadline:
        time.sleep(1.0)
        st = c.get_status()
        print("t=%.1fs running=%s wechat_ok=%s error=%s whitelist=%d pending=%d" % (
            seconds - (deadline - time.time()), st["running"], st["wechat_ok"],
            (st["wechat_error"] or "")[:60], st["whitelist_count"],
            st["pending_count"]))
    st = c.get_status()
    print("\n最终状态：", {k: st[k] for k in
                        ("running", "wechat_ok", "self_nickname", "last_error")})
    c.shutdown()
    print("已停止。")
    ok = bool(st["wechat_ok"])
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())

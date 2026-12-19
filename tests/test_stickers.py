# -*- coding: utf-8 -*-
"""本地表情包功能离线测试（不连真实微信、不调用真实大模型）。

运行：python tests/test_stickers.py
覆盖：本地「表情包」文件夹扫描/说明文件/禁用与降级、提示词与挑选结果解析、
配置归一化、控制器补发流程（启用/概率/失败降级）、本地图片发送主流程与
图片入库校验（假 UIA/假数据库），以及旧收藏表情代码已移除的守卫。
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import paths  # noqa: E402

paths.bootstrap()

_TMP = tempfile.mkdtemp(prefix="wxauto_sticker_test_")
paths.DATA_DIR = __import__("pathlib").Path(_TMP)
paths.LOG_DIR = paths.DATA_DIR / "logs"
paths.STATE_PATH = paths.DATA_DIR / "state.json"
paths.CONFIG_PATH = paths.DATA_DIR / "config.json"

from app import config as appconfig  # noqa: E402
from app import stickers as stickers_mod  # noqa: E402
from app.stickers import (  # noqa: E402
    Sticker,
    StickerLibrary,
    StickerSelector,
    build_sticker_messages,
    parse_sticker_pick,
)
from app import sender as sender_mod  # noqa: E402
from app.sender import SendError, SendResult, WeChatSender  # noqa: E402
from app import controller as controller_mod  # noqa: E402
from app.controller import (  # noqa: E402
    AccountRuntime,
    Controller,
    PendingReply,
)
from app.wechat_db import WeChatData  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ok   %s" % name)
    else:
        FAIL += 1
        print("  FAIL %s %s" % (name, detail))


class DummyClient:
    def __init__(self, response="", error=None):
        self.response = response
        self.error = error
        self.calls = []

    def chat(self, messages, max_tokens=None):
        self.calls.append((messages, max_tokens))
        if self.error is not None:
            raise self.error
        return self.response


# ---------------------------------------------------------------------------
# 1. 示例「表情包」文件夹 + 说明文件（自建临时夹具，不依赖本机个人图片）
# ---------------------------------------------------------------------------
_FIXTURE_LIB = os.path.join(_TMP, "fixture_lib")


def _write_fixture_library() -> str:
    os.makedirs(_FIXTURE_LIB, exist_ok=True)
    for name in ("a" * 32 + ".jpg", "开心.png", "安慰.jpg", "无语_尴尬.jpg"):
        with open(os.path.join(_FIXTURE_LIB, name), "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
    meta = {
        "version": 1,
        "items": {
            ("a" * 32 + ".jpg"): {
                "description": "蓝发女仆开心比耶，适合开心或打招呼时发送",
                "tags": ["开心", "日常"],
            },
            "开心.png": {"description": "开心", "tags": ["开心"]},
            "安慰.jpg": {"description": "安慰", "tags": ["安慰"], "enabled": False},
        },
    }
    with open(os.path.join(_FIXTURE_LIB, "表情说明.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False)
    return _FIXTURE_LIB


def test_real_library() -> None:
    print("[1. 示例表情包文件夹]")
    folder = pathlib.Path(_write_fixture_library())
    images = [n for n in os.listdir(folder) if n.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"))]
    check("「表情包」文件夹存在且含 4 张图片", folder.is_dir() and len(images) == 4, str(len(images)))
    check("同目录有「表情说明.json」", (folder / "表情说明.json").is_file())
    lib = StickerLibrary.load(str(folder))
    check("默认可用 3 张（1 张 enabled=false 被排除）",
          len(lib) == 3 and len(lib.skipped) == 1, "len=%d skipped=%r" % (len(lib), lib.skipped))
    check("被排除的是禁用图 安慰.jpg", lib.skipped == ("安慰.jpg",), repr(lib.skipped))
    check("每张可用图都有说明与标签",
          all(s.description and s.tags for s in lib.items))
    check("每张可用图的路径都真实存在",
          all(os.path.isfile(s.path) for s in lib.items))
    check("路径是绝对路径且文件名保留", all(os.path.isabs(s.path) and s.filename for s in lib.items))
    check("加载顺序按文件名稳定排序",
          [s.filename for s in lib.items] == sorted([s.filename for s in lib.items], key=str.lower))
    check("说明里包含按语境的用法", any("适合" in s.description for s in lib.items))
    # 以后用户往文件夹里加图：默认目录加载不应把元数据 JSON 当图片
    check("不把说明 JSON 当成图片", all(not s.filename.endswith(".json") for s in lib.items))


# ---------------------------------------------------------------------------
# 2. 扫描/说明容错
# ---------------------------------------------------------------------------
def test_library_scan() -> None:
    print("[2. 扫描与说明容错]")
    with tempfile.TemporaryDirectory(prefix="wxauto_lib_") as d:
        check("文件夹不存在 -> 空库", len(StickerLibrary.load(os.path.join(d, "nope"))) == 0)
        open(os.path.join(d, "readme.txt"), "w", encoding="utf-8").write("x")
        check("空文件夹/无图片 -> 空库", len(StickerLibrary.load(d)) == 0)

        # 有意义文件名：不需要说明也能用；标签自动取文件名分词
        open(os.path.join(d, "无语_尴尬.jpg"), "wb").write(b"x")
        open(os.path.join(d, "开心.png"), "wb").write(b"x")
        # 哈希名无说明：跳过（不能让模型乱猜）
        hash_name = "a" * 32 + ".jpg"
        open(os.path.join(d, hash_name), "wb").write(b"x")
        # 说明禁用
        open(os.path.join(d, "禁用图.jpg"), "wb").write(b"x")
        # 说明里有 description + 字符串 tags（允许逗号分隔）
        open(os.path.join(d, "b" * 32 + ".jpg"), "wb").write(b"x")
        # 说明缺少 description 且哈希名 -> 跳过；有意义文件名 -> 回退文件名
        open(os.path.join(d, "fallback-name.png"), "wb").write(b"x")
        # 零字节文件 -> 跳过
        open(os.path.join(d, "empty.jpg"), "wb").write(b"")
        meta = {
            "version": 1,
            "items": {
                "禁用图.jpg": {"description": "禁用", "enabled": False},
                ("b" * 32 + ".jpg"): {"description": "笑脸盈盈", "tags": "开心, 友好、日常"},
                "fallback-name.png": {"description": "", "tags": []},
            },
        }
        open(os.path.join(d, "表情说明.json"), "w", encoding="utf-8").write(
            json.dumps(meta, ensure_ascii=False))

        lib = StickerLibrary.load(d)
        names = [s.filename for s in lib.items]
        check("按文件名扫描出可用图片（哈希无说明/禁用/零字节被跳过）",
              names == ["b" * 32 + ".jpg", "fallback-name.png", "开心.png", "无语_尴尬.jpg"],
              repr(names))
        check("跳过的列表含哈希无名、禁用、空文件",
              set(lib.skipped) == {hash_name, "禁用图.jpg", "empty.jpg"}, repr(lib.skipped))
        by = {s.filename: s for s in lib.items}
        check("说明优先于文件名", by["b" * 32 + ".jpg"].description == "笑脸盈盈")
        check("tags 支持字符串并拆分", by["b" * 32 + ".jpg"].tags == ("开心", "友好", "日常"),
              repr(by["b" * 32 + ".jpg"].tags))
        check("说明为空且文件名有意义 -> 用文件名回退", by["fallback-name.png"].description == "fallback name")
        check("无说明的有意义文件名 -> 回退文件名/标签",
              by["无语_尴尬.jpg"].description == "无语 尴尬" and "无语" in by["无语_尴尬.jpg"].tags,
              repr(by["无语_尴尬.jpg"]))

        # 说明 JSON 损坏 -> 仍能按文件名识别，不抛异常
        open(os.path.join(d, "表情说明.json"), "w", encoding="utf-8").write("{broken json")
        lib_bad = StickerLibrary.load(d)
        check("说明 JSON 损坏时降级为按文件名识别",
              set(s.filename for s in lib_bad.items) == {"开心.png", "fallback-name.png", "无语_尴尬.jpg", "禁用图.jpg"},
              repr([s.filename for s in lib_bad.items]))
        # 显式 enabled=false 的图片即使文件名有意义也不可用
        meta2 = {"items": {"开心.png": {"description": "开心", "enabled": False}}}
        open(os.path.join(d, "表情说明.json"), "w", encoding="utf-8").write(
            json.dumps(meta2, ensure_ascii=False))
        lib2 = StickerLibrary.load(d)
        check("显式 enabled=false 时可按文件名之外的说明禁用",
              "开心.png" not in [s.filename for s in lib2.items])


# ---------------------------------------------------------------------------
# 3. 提示词
# ---------------------------------------------------------------------------
def test_prompt_and_parse() -> None:
    print("[3. 提示词与挑选结果解析]")
    a = Sticker(path=os.path.join(_TMP, "开心.jpg"), description="蓝发女仆开心比耶", tags=("开心", "日常"))
    b = Sticker(path=os.path.join(_TMP, "无语.jpg"), description="蓝发女仆无语看手机", tags=("无语", "吐槽"))
    c = Sticker(path=os.path.join(_TMP, "安慰.jpg"), description="蓝发女仆递上热茶", tags=("安慰",))
    msgs = build_sticker_messages(
        [("friend", "在吗"), ("me", "在的")],
        [("friend", "今天好累啊")],
        ["累了就歇会儿", "别硬撑"],
        [a, b, c],
    )
    check("消息含 system+user 两条", len(msgs) == 2 and msgs[0]["role"] == "system")
    sys_text = msgs[0]["content"]
    user_text = msgs[1]["content"]
    check("系统提示要求宁缺毋滥、最多一张、只输出 JSON",
          "宁缺毋滥" in sys_text and "最多一张" in sys_text
          and "只输出" in sys_text and "JSON" in sys_text)
    check("系统提示强调严肃/敏感/冲突时不发",
          "严肃" in sys_text and "道歉" in sys_text and "拿不准" in sys_text)
    check("候选从 1 开始编号并带说明/标签",
          "1. 蓝发女仆开心比耶 | 标签：开心、日常" in user_text
          and "2. 蓝发女仆无语看手机 | 标签：无语、吐槽" in user_text
          and "3. 蓝发女仆递上热茶 | 标签：安慰" in user_text)
    check("上下文含历史、对方消息和文字回复",
          "最近的聊天记录" in user_text and "对方：今天好累啊" in user_text
          and "- 累了就歇会儿" in user_text and "- 别硬撑" in user_text)
    check("旧提示中的“收藏”依赖已去掉",
          "收藏" not in user_text and "收藏" not in sys_text)

    # 解析：数字 / 字符串 / 编号 / 文件名 / 完整路径 / 代码块 / 带解释
    check("数字编号", parse_sticker_pick('{"pick": 2}', [a, b, c]) is b)
    check("字符串编号", parse_sticker_pick('{"pick": "3"}', [a, b, c]) is c)
    check("#编号 + 额外空格", parse_sticker_pick('{"pick": " #1 "}', [a, b, c]) is a)
    check("index 键兼容", parse_sticker_pick('{"index": 2}', [a, b, c]) is b)
    check("编号为 0/越界/负数 -> None",
          parse_sticker_pick('{"pick": 0}', [a, b, c]) is None
          and parse_sticker_pick('{"pick": 9}', [a, b, c]) is None
          and parse_sticker_pick('{"pick": -1}', [a, b, c]) is None)
    check("null/不选 -> None",
          parse_sticker_pick('{"pick": null}', [a, b, c]) is None
          and parse_sticker_pick('{"pick": "不发送"}', [a, b, c]) is None
          and parse_sticker_pick('{"pick": false}', [a, b, c]) is None
          and parse_sticker_pick('{"pick": ""}', [a, b, c]) is None)
    check("直接文件名/完整路径可识别",
          parse_sticker_pick("开心.jpg", [a, b]) is a
          and parse_sticker_pick(json.dumps({"pick": a.path}, ensure_ascii=False), [a, b]) is a)
    check("代码块包裹也能解析",
          parse_sticker_pick('```json\n{"pick": 3}\n```', [a, b, c]) is c)
    check("带一句解释的 JSON 也能解析",
          parse_sticker_pick('我觉得合适：{"pick": 1}', [a, b, c]) is a)
    check("纯数字容错",
          parse_sticker_pick("2", [a, b, c]) is b
          and parse_sticker_pick("哈哈，不发了", [a, b, c]) is None)
    check("空输出/乱码/候选为空 -> None",
          parse_sticker_pick("", [a, b]) is None
          and parse_sticker_pick("我不知道", [a, b]) is None
          and parse_sticker_pick('{"pick": 1}', []) is None)


# ---------------------------------------------------------------------------
# 4. StickerSelector
# ---------------------------------------------------------------------------
def test_selector() -> None:
    print("[4. StickerSelector]")
    a = Sticker(path=os.path.join(_TMP, "开心.jpg"), description="开心", tags=("开心",))
    b = Sticker(path=os.path.join(_TMP, "难过.jpg"), description="难过", tags=("难过",))
    lib = StickerLibrary([a, b], folder=_TMP)
    cfg = copy.deepcopy(appconfig.DEFAULT_CONFIG)
    client = DummyClient('{"pick": 2}')
    sel = StickerSelector(cfg, library=lib, client=client)
    picked = sel.select([("friend", "在吗")], [("friend", "在吗")], ["在的"])
    check("成功选中返回对应 Sticker", picked is b, repr(picked))
    check("调用模型一次并传 max_tokens=80", len(client.calls) == 1 and client.calls[0][1] == 80)
    check("发给模型的候选含两张图", "1. 开心" in client.calls[0][0][1]["content"]
          and "2. 难过" in client.calls[0][0][1]["content"])
    check("has_candidates 反映库是否为空", sel.has_candidates() is True)

    client2 = DummyClient('{"pick": null}')
    sel2 = StickerSelector(cfg, library=lib, client=client2)
    check("模型说不用 -> None", sel2.select([], [], ["嗯"]) is None)

    client3 = DummyClient('{"pick": 99}')
    sel3 = StickerSelector(cfg, library=lib, client=client3)
    check("模型越界 -> None", sel3.select([], [], ["嗯"]) is None)

    client4 = DummyClient(error=RuntimeError("网络挂了"))
    sel4 = StickerSelector(cfg, library=lib, client=client4)
    check("模型异常 -> None 不抛出", sel4.select([], [], ["嗯"]) is None)

    empty = StickerLibrary([], folder=_TMP)
    client5 = DummyClient('{"pick": 1}')
    sel5 = StickerSelector(cfg, library=empty, client=client5)
    check("空库不调用模型直接 None",
          sel5.select([], [], ["嗯"]) is None and len(client5.calls) == 0 and sel5.has_candidates() is False)

    # refresh：注入库不被覆盖；默认库会重新扫描真实目录
    sel.refresh()
    check("注入的库不被 refresh 覆盖", sel.library is lib)
    old_dir = paths.STICKER_DIR
    old_meta_path = paths.STICKER_META_PATH
    fixture_dir = pathlib.Path(_FIXTURE_LIB)
    paths.STICKER_DIR = fixture_dir
    paths.STICKER_META_PATH = fixture_dir / "表情说明.json"
    raw = paths.STICKER_META_PATH.read_text(encoding="utf-8")
    data = json.loads(raw)
    first = "a" * 32 + ".jpg"
    data["items"][first]["enabled"] = False
    try:
        sel6 = StickerSelector(cfg)
        n1 = len(sel6.library)
        paths.STICKER_META_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        sel6.refresh()
        check("默认选择器 refresh 会重新读取文件夹说明", len(sel6.library) == n1 - 1,
              "before=%d after=%d" % (n1, len(sel6.library)))
    finally:
        paths.STICKER_META_PATH.write_text(raw, encoding="utf-8")
        paths.STICKER_DIR = old_dir
        paths.STICKER_META_PATH = old_meta_path


# ---------------------------------------------------------------------------
# 5. 配置归一化
# ---------------------------------------------------------------------------
def test_config() -> None:
    print("[5. 配置归一化]")
    d = appconfig.normalize_config({})["stickers"]
    check("默认启用且默认概率 0.7", d == {"enabled": True, "chance": 0.7}, repr(d))
    n = appconfig.normalize_config({"stickers": {"enabled": 0, "chance": "2"}})["stickers"]
    check("enabled 布尔化、chance 上限钳到1", n["enabled"] is False and n["chance"] == 1.0, repr(n))
    check("chance 负数钳到0",
          appconfig.normalize_config({"stickers": {"chance": -3}})["stickers"]["chance"] == 0.0)
    check("chance 非法回退默认0.7",
          appconfig.normalize_config({"stickers": {"chance": "abc"}})["stickers"]["chance"] == 0.7)
    check("stickers 非字典回退默认",
          appconfig.normalize_config({"stickers": "oops"})["stickers"] == {"enabled": True, "chance": 0.7})


# ---------------------------------------------------------------------------
# 6. 控制器补发流程
# ---------------------------------------------------------------------------
class FakeDB:
    """模拟数据库：刻意不提供 list_favorite_stickers（旧收藏方案已卸载）。"""

    self_username = "wxid_self"

    def self_info(self):
        return {"username": self.self_username, "nick_name": "测试号"}

    def get_messages(self, username, limit=20, offset=0):
        return []

    def display_name(self, username, fallback=""):
        return fallback or username

    def duplicate_display_names(self):
        return {}

    def build_history(self, username, limit=12):
        return [("friend", "在吗")]


class FakeSender:
    def __init__(self):
        self.sent = []
        self.images = []
        self.reset_count = 0
        self.image_result = SendResult(True, "", verified=True, sent_text="[表情包]",
                                       local_id=9, elapsed=0.01, image_name="开心.jpg")
        self.image_error = None

    def send_text(self, db, username, display_name, text, cfg, cancel=None):
        self.sent.append((username, display_name, text))
        return SendResult(True, "", verified=True, sent_text=text,
                          local_id=1, elapsed=0.01)

    def send_image(self, db, username, display_name, image_path, cfg):
        self.images.append((username, display_name, image_path))
        if self.image_error is not None:
            raise self.image_error
        return self.image_result

    def reset(self):
        self.reset_count += 1


class FakeGen:
    def __init__(self, replies=None):
        self.replies = list(replies or [["好呀"]])

    def generate(self, history, incoming):
        return self.replies.pop(0) if self.replies else ["嗯嗯"]

    def update_config(self, cfg):
        pass


def make_cfg(stickers=None):
    cfg = copy.deepcopy(appconfig.DEFAULT_CONFIG)
    cfg["enabled"] = True
    cfg["llm"]["api_key"] = "test-key"
    cfg["reply"]["min_delay_seconds"] = 0.0
    cfg["reply"]["max_delay_seconds"] = 0.0
    cfg["reply"]["coalesce_seconds"] = 0.0
    cfg["reply"]["per_chat_min_interval_seconds"] = 0.0
    cfg["control"]["manual_takeover"] = False
    cfg["whitelist"]["friends"] = {
        "wxid_friend": {"display_name": "小明", "remark": "", "nick_name": "小明"}}
    cfg["stickers"] = {"enabled": True, "chance": 1.0}
    if stickers:
        cfg["stickers"].update(stickers)
    return cfg


STICKER_A = Sticker(path=os.path.join(_TMP, "开心.jpg"), description="开心", tags=("开心",))
STICKER_B = Sticker(path=os.path.join(_TMP, "难过.jpg"), description="难过", tags=("难过",))
for _name in ("开心.jpg", "难过.jpg"):
    open(os.path.join(_TMP, _name), "wb").write(b"fake-image-for-test")


def new_controller(cfg, client=None, library=None):
    c = Controller(cfg)
    rt = AccountRuntime(account="acc", hwnd=0, pid=0, wxid="wxid_self",
                        nickname="测试号", db=FakeDB(),
                        sender=FakeSender(), connected=True)
    c._accounts = {"acc": rt}
    c._default_account = "acc"
    c._state["paused"] = False
    c._state["pause_reason"] = ""
    c._state["last_manual_activity"] = 0.0
    c._state["takeover"] = {}
    if library is None:
        library = StickerLibrary([STICKER_A, STICKER_B], folder=_TMP)
    c.gen = FakeGen([["好呀"], ["好呀"]])
    c._sticker_selector = StickerSelector(cfg, library=library, client=client)
    return c, rt


def test_controller_sticker() -> None:
    print("[6. 控制器补发流程]")
    cfg = make_cfg()
    client = DummyClient('{"pick": 1}')
    c, rt = new_controller(cfg, client)
    ok = c._maybe_send_sticker(rt, "wxid_friend", "小明", cfg,
                               [("friend", "在吗")], [("friend", "在吗")], ["在的"])
    check("命中概率且模型选中 -> 发送本地图片并返回 True", ok is True)
    check("发送的是选中图片的本地路径（不是收藏 md5）",
          rt.sender.images == [("wxid_friend", "小明", STICKER_A.path)],
          repr(rt.sender.images))
    check("候选编号来自本地库", "1. 开心" in client.calls[0][0][1]["content"]
          and "2. 难过" in client.calls[0][0][1]["content"])

    cfg_off = make_cfg({"enabled": False})
    c, rt = new_controller(cfg_off, DummyClient('{"pick": 1}'))
    check("关闭本地表情包时不调用模型/不发送",
          c._maybe_send_sticker(rt, "wxid_friend", "小明", cfg_off, [], [], ["好"]) is False
          and not rt.sender.images and rt.sender.reset_count == 0)
    cfg_zero = make_cfg({"chance": 0.0})
    c, rt = new_controller(cfg_zero, DummyClient('{"pick": 1}'))
    check("概率为0时不调用模型/不发送",
          c._maybe_send_sticker(rt, "wxid_friend", "小明", cfg_zero, [], [], ["好"]) is False
          and not rt.sender.images)

    cfg = make_cfg({"chance": 0.7})
    c, rt = new_controller(cfg, DummyClient('{"pick": 1}'))
    with mock.patch.object(controller_mod.random, "random", return_value=0.99):
        ok = c._maybe_send_sticker(rt, "wxid_friend", "小明", cfg, [], [], ["好"])
    check("随机未命中 -> False 且不发送", ok is False and not rt.sender.images)
    with mock.patch.object(controller_mod.random, "random", return_value=0.0):
        ok = c._maybe_send_sticker(rt, "wxid_friend", "小明", cfg, [], [], ["好"])
    check("随机命中边界（0）-> 发送", ok is True and len(rt.sender.images) == 1)

    cfg = make_cfg()
    c, rt = new_controller(cfg, DummyClient('{"pick": null}'))
    check("模型说不用 -> False 且不发送",
          c._maybe_send_sticker(rt, "wxid_friend", "小明", cfg, [], [], ["好"]) is False
          and not rt.sender.images)
    c, rt = new_controller(cfg, DummyClient(error=RuntimeError("网络挂了")))
    check("模型异常 -> False 且不发送（不抛异常）",
          c._maybe_send_sticker(rt, "wxid_friend", "小明", cfg, [], [], ["好"]) is False
          and not rt.sender.images)
    c, rt = new_controller(cfg, DummyClient('{"pick": 1}'), library=StickerLibrary([], folder=_TMP))
    check("本地文件夹为空 -> 不调用模型/不发送",
          c._maybe_send_sticker(rt, "wxid_friend", "小明", cfg, [], [], ["好"]) is False
          and not rt.sender.images)

    c, rt = new_controller(cfg, DummyClient('{"pick": 1}'))
    rt.sender.image_result = SendResult(False, "图片未成功进入输入框", image_name="开心.jpg")
    ok = c._maybe_send_sticker(rt, "wxid_friend", "小明", cfg, [], [], ["好"])
    check("图片发送失败 -> 返回 False 并 reset 发送器",
          ok is False and rt.sender.reset_count == 1, "reset=%d" % rt.sender.reset_count)
    c, rt = new_controller(cfg, DummyClient('{"pick": 1}'))
    rt.sender.image_result = SendResult(True, "", verified=False, sent_text="[表情包]",
                                        local_id=None, elapsed=0.1, image_name="开心.jpg")
    check("已发出但未入库确认 -> 仍视为已发（True）且不 reset",
          c._maybe_send_sticker(rt, "wxid_friend", "小明", cfg, [], [], ["好"]) is True
          and rt.sender.reset_count == 0)
    c, rt = new_controller(cfg, DummyClient('{"pick": 1}'))
    rt.sender.image_error = RuntimeError("uia 崩了")
    check("send_image 抛异常 -> 返回 False 不向上抛",
          c._maybe_send_sticker(rt, "wxid_friend", "小明", cfg, [], [], ["好"]) is False)

    # 与 _reply_to 串联：文字照发，随后发图片，记录追加 / [表情包]
    cfg = make_cfg()
    c, rt = new_controller(cfg, DummyClient('{"pick": 1}'))
    c._reply_times = []
    c._recent_sent = []
    c._pending["wxid_friend"] = PendingReply(
        username="wxid_friend", incoming=[("friend", "在吗")], due_ts=0,
        created_ts=time.time(), trigger_ts=time.time() - 1, account="acc")
    with mock.patch.object(controller_mod.random, "random", return_value=0.0):
        c._reply_to("wxid_friend", c._pending["wxid_friend"])
    check("文字回复先照常发送", rt.sender.sent == [("wxid_friend", "小明", "好呀")],
          repr(rt.sender.sent))
    check("随后补发一张本地图片", rt.sender.images == [("wxid_friend", "小明", STICKER_A.path)])
    check("最近回复记录含 / [表情包]",
          c._last_reply_text == "好呀 / [表情包]", repr(c._last_reply_text))
    check("回复完成后清空待回复", "wxid_friend" not in c._pending)

    cfg = make_cfg()
    c, rt = new_controller(cfg, DummyClient('{"pick": 1}'))
    rt.sender.image_result = SendResult(False, "图片粘贴失败", image_name="开心.jpg")
    c._pending["wxid_friend"] = PendingReply(
        username="wxid_friend", incoming=[("friend", "在吗")], due_ts=0,
        created_ts=time.time(), trigger_ts=time.time() - 1, account="acc")
    with mock.patch.object(controller_mod.random, "random", return_value=0.0):
        c._reply_to("wxid_friend", c._pending["wxid_friend"])
    check("表情包失败时文字仍发出、记录不含 [表情包]、无异常",
          rt.sender.sent == [("wxid_friend", "小明", "好呀")]
          and c._last_reply_text == "好呀", repr(c._last_reply_text))


# ---------------------------------------------------------------------------
# 7. 旧收藏方案已彻底卸载
# ---------------------------------------------------------------------------
def test_old_feature_removed() -> None:
    print("[7. 旧收藏表情方案已移除]")
    sender_src = open(os.path.join(ROOT, "app", "sender.py"), encoding="utf-8").read()
    stickers_src = open(os.path.join(ROOT, "app", "stickers.py"), encoding="utf-8").read()
    controller_src = open(os.path.join(ROOT, "app", "controller.py"), encoding="utf-8").read()
    for token in ("EmoticonPopover", "FavEmoticonItemView", "EmoticonGridView",
                  "send_sticker", "sticker_md5"):
        check("sender.py 不再含旧收藏弹窗符号 %s" % token, token not in sender_src)
    check("stickers.py 不再含旧 StickerCatalog 收藏目录",
          "StickerCatalog" not in stickers_src and "sticker_catalog" not in stickers_src)
    check("controller 不再调用收藏列表/旧发送接口",
          "list_favorite_stickers" not in controller_src
          and ".send_sticker(" not in controller_src)
    check("WeChatData 不再提供收藏列表接口", not hasattr(WeChatData, "list_favorite_stickers"))
    check("旧 data/sticker_catalog.json 已删除",
          not os.path.exists(os.path.join(ROOT, "data", "sticker_catalog.json")))
    check("本地图片发送接口存在", hasattr(WeChatSender, "send_image"))
    check("send_image 使用剪贴板 DIB 而不是收藏面板",
          "CF_DIB" in sender_src and "_copy_image_to_clipboard" in sender_src)


# ---------------------------------------------------------------------------
# 8. send_image 主流程（假 UIA / 假 DB）与图片入库校验
# ---------------------------------------------------------------------------
class _FakeWin:
    NativeWindowHandle = 12345
    ProcessId = 999


class _FakeUser32:
    @staticmethod
    def IsIconic(hwnd):
        return False

    @staticmethod
    def SetCursorPos(x, y):
        return 1

    @staticmethod
    def mouse_event(*args):
        return None

    @staticmethod
    def ShowWindow(*args):
        return 1


class _InputCtrl:
    BoundingRectangle = SimpleNamespace(left=100, top=200, right=400, bottom=260)


class _ImageUI:
    def __init__(self):
        self._win = _FakeWin()
        self.chat = "小明"
        self.value = ""
        self.clears = 0
        self.chat_after_paste = None

    def current_chat(self):
        return self.chat

    def _chat_input(self):
        return _InputCtrl()

    def _read_edit_value(self, ctrl):
        return self.value


class _ImageDB:
    self_username = "wxid_self"

    def __init__(self):
        self.messages = [{"local_id": 100, "type": "图片", "sender_username": "wxid_self",
                          "create_time": int(time.time()) - 30, "content": "<img/>"}]
        self.queries = []

    def get_messages(self, username, limit=20, offset=0):
        self.queries.append((username, limit))
        return list(self.messages)[:limit]


def _image_sender(ui, db, *, paste_ok=True, new_id=101, switch_chat=None, cancel=False):
    s = WeChatSender()
    record = {"copied": [], "pressed": [], "cleared": []}
    s._ensure_ui = lambda: ui
    s.open_chat = lambda display, ui=None: None
    s._require_foreground = lambda u, hwnd: None

    def _clear(u):
        record["cleared"].append(1)
        u.value = ""

    def _copy(path):
        record["copied"].append(path)

    def _paste():
        if paste_ok:
            ui.value = "\ufffc"
        if switch_chat:
            ui.chat = switch_chat

    def _press(vk):
        record["pressed"].append(vk)
        if paste_ok and switch_chat is None:
            ui.messages = None
            db.messages.insert(0, {"local_id": new_id, "type": "图片",
                                   "sender_username": "wxid_self",
                                   "create_time": int(time.time()), "content": "<img/>"})
            ui.value = ""

    s._clear_input = _clear
    s._copy_image_to_clipboard = _copy
    s._paste_clipboard = _paste
    s._press = _press
    return s, record


def test_send_image_flow() -> None:
    print("[8. send_image 本地图片发送主流程（假 UIA）]")
    cfg = make_cfg()
    db = _ImageDB()
    ui = _ImageUI()
    s, rec = _image_sender(ui, db)
    with mock.patch.object(sender_mod, "user32", _FakeUser32()), \
            mock.patch.object(sender_mod.time, "sleep", lambda *a, **k: None):
        res = s.send_image(db, "wxid_friend", "小明", STICKER_A.path, cfg)
    check("成功返回 ok/verified/local_id/image_name/[表情包]",
          res.ok is True and res.verified is True and res.local_id == 101
          and res.image_name == "开心.jpg" and res.sent_text == "[表情包]", repr(res))
    check("传给剪贴板的是选中本地图片的路径", rec["copied"] == [STICKER_A.path], repr(rec["copied"]))
    check("确认图片预览后按回车", rec["pressed"] == [sender_mod.VK_RETURN])
    check("发送前先清空旧草稿", len(rec["cleared"]) == 1)
    check("发送前读取过基线消息", db.queries and db.queries[0][0] == "wxid_friend", repr(db.queries))

    # 图片不存在 / 不支持的格式：不触发任何 UI 操作
    db2 = _ImageDB()
    ui2 = _ImageUI()
    s2, rec2 = _image_sender(ui2, db2)
    with mock.patch.object(sender_mod, "user32", _FakeUser32()), \
            mock.patch.object(sender_mod.time, "sleep", lambda *a, **k: None):
        r_missing = s2.send_image(db2, "wxid_friend", "小明", os.path.join(_TMP, "不存在.jpg"), cfg)
        bad_ext = os.path.join(_TMP, "bad.txt")
        open(bad_ext, "w", encoding="utf-8").write("x")
        r_ext = s2.send_image(db2, "wxid_friend", "小明", bad_ext, cfg)
    check("图片不存在 -> ok=False 且未触发复制/按键",
          r_missing.ok is False and "不存在" in r_missing.error and not rec2["copied"] and not rec2["pressed"],
          repr(r_missing))
    check("不支持的扩展名 -> ok=False 且未触发复制/按键",
          r_ext.ok is False and "不支持" in r_ext.error and not rec2["copied"] and not rec2["pressed"],
          repr(r_ext))

    # 粘贴失败：输入框没有出现图片占位符 -> 不按回车、不留图片
    db3 = _ImageDB()
    ui3 = _ImageUI()
    s3, rec3 = _image_sender(ui3, db3, paste_ok=False)
    with mock.patch.object(sender_mod, "user32", _FakeUser32()), \
            mock.patch.object(sender_mod.time, "sleep", lambda *a, **k: None):
        r_paste = s3.send_image(db3, "wxid_friend", "小明", STICKER_A.path, cfg)
    check("图片未进入输入框 -> 报错且未按回车",
          r_paste.ok is False and "图片未成功进入输入框" in r_paste.error
          and rec3["pressed"] == [] and len(rec3["cleared"]) == 1, repr(r_paste))

    # 粘贴后会话被切走：发送前校验失败，不按回车
    db4 = _ImageDB()
    ui4 = _ImageUI()
    s4, rec4 = _image_sender(ui4, db4, switch_chat="别人")
    with mock.patch.object(sender_mod, "user32", _FakeUser32()), \
            mock.patch.object(sender_mod.time, "sleep", lambda *a, **k: None):
        r_switch = s4.send_image(db4, "wxid_friend", "小明", STICKER_A.path, cfg)
    check("粘贴后会话不一致 -> 中止且未按回车",
          r_switch.ok is False and "会话校验失败" in r_switch.error and rec4["pressed"] == [],
          repr(r_switch))

    # 取消发送：复制前取消 -> 不碰剪贴板、不发送
    db5 = _ImageDB()
    ui5 = _ImageUI()
    s5, rec5 = _image_sender(ui5, db5)
    with mock.patch.object(sender_mod, "user32", _FakeUser32()), \
            mock.patch.object(sender_mod.time, "sleep", lambda *a, **k: None):
        r_cancel = s5.send_image(db5, "wxid_friend", "小明", STICKER_A.path, cfg,
                                 cancel=lambda: True)
    check("取消发送 -> 未复制、未按回车并清理草稿",
          r_cancel.ok is False and "取消" in r_cancel.error
          and rec5["copied"] == [] and rec5["pressed"] == []
          and len(rec5["cleared"]) >= 1, repr(r_cancel))

    print("[9. 图片入库校验]")
    s6 = WeChatSender()
    now = int(time.time())
    old = {"type": "图片", "sender_username": "wxid_self", "local_id": 100, "create_time": now}
    other = {"type": "图片", "sender_username": "wxid_friend", "local_id": 102, "create_time": now}
    text_msg = {"type": "文本", "sender_username": "wxid_self", "local_id": 103, "create_time": now}
    good = {"type": "图片", "sender_username": "wxid_self", "local_id": 101, "create_time": now}
    old_recent = {"type": "图片", "sender_username": "wxid_self", "local_id": 50,
                  "create_time": now - 5}

    class VerifyDB:
        self_username = "wxid_self"

        def __init__(self, batches):
            self.batches = batches

        def get_messages(self, username, limit=8):
            return self.batches.pop(0) if self.batches else []

    with mock.patch.object(sender_mod.time, "sleep", lambda *a, **k: None):
        ok, lid = s6._verify_image_sent(VerifyDB([[old, other, text_msg, good]]),
                                        "wxid_friend", now - 1, baseline=100)
        check("校验：过滤旧 local_id/他人/文本，只认新增的自己图片",
              ok is True and lid == 101, "ok=%r lid=%r" % (ok, lid))
        ok2, lid2 = s6._verify_image_sent(VerifyDB([[old, other, text_msg]]),
                                          "wxid_friend", now - 1, baseline=100)
        check("校验：无新增图片时失败", ok2 is False and lid2 is None)
        ok3, lid3 = s6._verify_image_sent(VerifyDB([[old_recent]]),
                                          "wxid_friend", now - 1, baseline=None)
        check("校验：baseline 缺失时用时间兜底（旧图不算）", ok3 is False and lid3 is None)
        ok4, lid4 = s6._verify_image_sent(VerifyDB([[good]]),
                                          "wxid_friend", now - 1, baseline=None)
        check("校验：baseline 缺失但时间新且为本人图片 -> 认可", ok4 is True and lid4 == 101)
        check("校验：db=None 直接失败",
              s6._verify_image_sent(None, "wxid_friend", now, 100) == (False, None))


def main() -> int:
    test_real_library()
    test_library_scan()
    test_prompt_and_parse()
    test_selector()
    test_config()
    test_controller_sticker()
    test_old_feature_removed()
    test_send_image_flow()
    print("\n结果：%d 通过，%d 失败" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

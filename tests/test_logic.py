# -*- coding: utf-8 -*-
"""不需要真实微信、真实网络的核心逻辑测试。

运行：python tests/test_logic.py
覆盖：文本清洗/禁语/分条、LLM 提示词与禁语重试、控制器状态机
（白名单入队、停止短语暂停、30 分钟自动恢复、手动接管、自动回复流水线）。
"""
from __future__ import annotations

import copy
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import paths  # noqa: E402

paths.bootstrap()

# 把运行数据重定向到临时目录，避免污染真实配置/状态
_TMP = tempfile.mkdtemp(prefix="wxauto_test_")
paths.DATA_DIR = __import__("pathlib").Path(_TMP)
paths.LOG_DIR = paths.DATA_DIR / "logs"
paths.STATE_PATH = paths.DATA_DIR / "state.json"
paths.CONFIG_PATH = paths.DATA_DIR / "config.json"

from app import config as appconfig  # noqa: E402
from app import textfmt  # noqa: E402
from app import llm  # noqa: E402
from app import todo as todo_mod  # noqa: E402
from app.controller import Controller, PendingReply, AccountRuntime  # noqa: E402
from app.sender import SendResult  # noqa: E402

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


def make_cfg() -> dict:
    cfg = copy.deepcopy(appconfig.DEFAULT_CONFIG)
    cfg["enabled"] = True
    cfg["llm"]["api_key"] = "test-key"
    cfg["reply"]["min_delay_seconds"] = 0.0
    cfg["reply"]["max_delay_seconds"] = 0.0
    cfg["reply"]["coalesce_seconds"] = 0.0
    cfg["reply"]["per_chat_min_interval_seconds"] = 0.0
    cfg["control"]["manual_takeover"] = False
    cfg["whitelist"]["friends"] = {
        "wxid_friend": {"display_name": "小明", "remark": "", "nick_name": "小明"},
    }
    return cfg


# ---------------------------------------------------------------------------
# Fake 依赖
# ---------------------------------------------------------------------------
class FakeDB:
    self_username = "wxid_self"

    def __init__(self) -> None:
        self.messages = {}

    def self_info(self):
        return {"username": self.self_username, "nick_name": "测试号"}

    def list_friends(self, refresh=False):
        return [{"username": "wxid_friend", "display_name": "小明",
                 "remark": "", "nick_name": "小明", "alias": "", "pinyin": "x"}]

    def list_groups(self, refresh=False):
        return []

    def display_name(self, username, fallback=""):
        return fallback or username

    def get_sessions(self, limit=100):
        return []

    def get_messages(self, username, limit=20, offset=0):
        return list(self.messages.get(username, []))[:limit]

    def get_new_messages(self, username, since_seq=0, limit=100):
        return []

    def latest_seq(self, username):
        return 0

    def build_history(self, username, limit=12):
        return [("friend", "在吗")]


class FakeSender:
    def __init__(self) -> None:
        self.sent = []
        self.reset_count = 0

    def send_text(self, db, username, display_name, text, cfg, cancel=None):
        self.sent.append((username, display_name, text))
        return SendResult(True, "", verified=True, sent_text=text,
                          local_id=1, elapsed=0.01)

    def reset(self) -> None:
        self.reset_count += 1


class FakeGen:
    def __init__(self, replies=None) -> None:
        self.replies = list(replies or [["收到啦"]])
        self.calls = 0

    def generate(self, history, incoming):
        self.calls += 1
        return self.replies.pop(0) if self.replies else ["嗯嗯"]

    def update_config(self, cfg) -> None:
        pass


def new_controller(cfg=None) -> Controller:
    c = Controller(cfg or make_cfg())
    c.db = FakeDB()
    c.sender = FakeSender()
    c.gen = FakeGen()
    c._state["paused"] = False
    c._state["pause_reason"] = ""
    c._state["last_manual_activity"] = 0.0
    c._state["takeover"] = {}
    return c


# ---------------------------------------------------------------------------
# 1. 文本格式化
# ---------------------------------------------------------------------------
def test_textfmt() -> None:
    print("[文本格式化]")
    cfg = make_cfg()
    cfg["format"]["max_chars"] = 40
    cfg["format"]["allow_emoji"] = False
    out = textfmt.clean_reply("**好的**\n我：没问题😀", cfg)
    check("去 Markdown/表情", "**" not in out and "😀" not in out, repr(out))
    check("去掉「我：」前缀", not out.startswith("我："), repr(out))
    long_text = "这是一句特别特别长的话，" * 10
    check("超长截断", len(textfmt.clamp_length(long_text, 40)) <= 40)
    check("禁语命中（忽略标点）",
          textfmt.contains_forbidden("我，是 一个 AI", ["是一个ai"]) is not None)
    check("禁语未命中", textfmt.contains_forbidden("今天吃什么", ["机器人"]) is None)
    cfg2 = make_cfg()
    cfg2["format"]["max_bubbles"] = 3
    cfg2["format"]["max_chars"] = 20
    bubbles = textfmt.split_bubbles("今天天气不错，要不要一起出去走走？我正好有空。", cfg2)
    check("分条 1..3 条", 1 <= len(bubbles) <= 3, repr(bubbles))
    check("分条不超长", all(len(b) <= 20 for b in bubbles), repr(bubbles))


# ---------------------------------------------------------------------------
# 2. LLM 提示词与禁语重试
# ---------------------------------------------------------------------------
def test_llm() -> None:
    print("[LLM 提示词/重试]")
    cfg = make_cfg()
    cfg["format"]["max_chars"] = 25
    cfg["forbidden"]["phrases"] = ["我是机器人"]
    system = llm.build_system_prompt(cfg)
    check("提示词含字数限制", "25" in system)
    check("提示词含性格",
          appconfig.PERSONALITY_PRESETS[cfg["personality"]["preset"]][:8] in system)
    user = llm.build_user_prompt([("friend", "在吗")], [("friend", "忙不忙")])
    check("用户提示词含历史", "在吗" in user and "忙不忙" in user)
    check("用户提示词也强调简短", "尽量简短" in user)
    default_cfg = make_cfg()
    check("默认每条字数上限收短为 50", default_cfg["format"]["max_chars"] == 50,
          repr(default_cfg["format"]["max_chars"]))
    short_system = llm.build_system_prompt(default_cfg)
    check("提示词要求短回复、不写小作文",
          "不写小作文" in short_system and "10~30" in short_system
          and "不要长篇讲道理" in short_system)
    check("提示词最高原则要求说话少而短", "最高原则：说话要少、要短" in short_system)
    check("提示词声明性格设定字数说法以更短要求为准",
          "以本条更短的要求为准" in short_system)

    # 禁语重试：第一次返回命中禁语，第二次返回正常
    class StubClient:
        def __init__(self):
            self.calls = 0
            self.messages = []

        def chat(self, messages, max_tokens=None):
            self.calls += 1
            self.messages.append(messages)
            if self.calls == 1:
                return "我是机器人，不能告诉你"
            return "还行，刚忙完，你呢"

    gen = llm.ReplyGenerator(cfg)
    stub = StubClient()
    gen._client = stub
    bubbles = gen.generate([("friend", "在吗")], [("friend", "忙不忙")])
    check("禁语重试后成功", stub.calls == 2, "calls=%d" % stub.calls)
    check("重试成功内容正常", any("还行" in b for b in bubbles), repr(bubbles))
    # 第二次调用带上反馈信息
    second = stub.messages[1]
    check("重试带禁语反馈",
          any("我是机器人" in m.get("content", "") for m in second))

    # 多次命中 -> FilterError
    class AlwaysBad:
        def chat(self, messages, max_tokens=None):
            return "我是机器人"

    gen2 = llm.ReplyGenerator(cfg)
    gen2._client = AlwaysBad()
    cfg2 = cfg
    try:
        gen2.generate([], [("friend", "hi")])
        check("多次命中抛 FilterError", False)
    except llm.FilterError:
        check("多次命中抛 FilterError", True)


# ---------------------------------------------------------------------------
# 3. 控制器状态机
# ---------------------------------------------------------------------------
def test_controller() -> None:
    print("[控制器状态机]")
    cfg = make_cfg()
    c = new_controller(cfg)
    u = "wxid_friend"

    # 3.1 好友文本消息入队
    c._handle_message(u, {"type": "文本", "content": "在吗",
                          "sender_username": u, "sort_seq": 10}, cfg)
    check("好友消息入队", u in c._pending and len(c._pending[u].incoming) == 1)
    check("延迟不为负", c._pending[u].due_ts >= c._pending[u].trigger_ts - 0.01)

    # 3.2 连续消息合并
    c._handle_message(u, {"type": "文本", "content": "问你个事",
                          "sender_username": u, "sort_seq": 11}, cfg)
    check("连续消息合并", len(c._pending[u].incoming) == 2)

    # 3.3 自动回复流水线
    c._pending[u].due_ts = 0
    c._process_pending()
    check("自动回复已发送", len(c.sender.sent) == 1, repr(c.sender.sent))
    check("回复发给了正确好友", c.sender.sent[0][0] == u)
    check("回复后待回复清空", u not in c._pending)
    check("已记录最近回复", bool(c._last_reply_target))

    # 3.4 机器人自己发的消息不算手动活动
    sent_text = c.sender.sent[0][2]
    c._recent_sent.append((u, "".join(sent_text.split()), time.time()))
    before = c._state["last_manual_activity"]
    c._handle_message(u, {"type": "文本", "content": sent_text,
                          "sender_username": "wxid_self", "sort_seq": 12}, cfg)
    check("机器人消息不触发手动接管", c._state["last_manual_activity"] == before)

    # 3.5 停止短语 -> 暂停
    stop = cfg["control"]["stop_phrase"]
    c._handle_message(u, {"type": "文本", "content": stop,
                          "sender_username": "wxid_self", "sort_seq": 13}, cfg)
    check("停止短语触发暂停", c._state["paused"] is True)
    check("暂停原因", c._state["pause_reason"] == "stop_phrase")
    check("暂停后清空待回复", not c._pending)

    # 3.5b 手动文字消息取消该好友本次待回复；非文本自消息不取消（避免发视频吞掉回复）
    cfg7 = make_cfg()
    c7 = new_controller(cfg7)
    c7._handle_message(u, {"type": "文本", "content": "在吗",
                           "sender_username": u, "sort_seq": 14}, cfg7)
    c7._handle_message(u, {"type": "视频", "content": "",
                           "sender_username": "wxid_self", "sort_seq": 15}, cfg7)
    check("非文本自消息不取消待回复", u in c7._pending)
    c7._handle_message(u, {"type": "文本", "content": "我自己回",
                           "sender_username": "wxid_self", "sort_seq": 16}, cfg7)
    check("手动文字消息取消待回复", u not in c7._pending)

    # 3.5c 自己另一个微信账号发来的消息不自动回复（多开时防两个号互刷）
    cfg8 = make_cfg()
    cfg8["whitelist"]["friends"]["wxid_other"] = {
        "display_name": "另一个我", "remark": "", "nick_name": ""}
    c8 = new_controller(cfg8)
    c8._accounts = {"wxid_other": AccountRuntime(
        account="wxid_other", hwnd=0, pid=0, wxid="wxid_other",
        nickname="另一个我", db=FakeDB(), sender=FakeSender(),
        connected=True)}
    c8._handle_message("wxid_other", {"type": "文本", "content": "在吗",
                                      "sender_username": "wxid_other",
                                      "sort_seq": 20}, cfg8)
    check("自己另一个账号的消息不自动回复", not c8._pending)

    # 3.5d 测试模式：临时解除防互刷，允许回复本机另一个账号
    cfg8["reply"]["test_mode"] = True
    c8._handle_message("wxid_other", {"type": "文本", "content": "在吗",
                                      "sender_username": "wxid_other",
                                      "sort_seq": 21}, cfg8)
    check("测试模式允许回复另一个账号", "wxid_other" in c8._pending)
    cfg8["reply"]["test_mode"] = False
    c8._pending.clear()
    c8._handle_message("wxid_other", {"type": "文本", "content": "在吗",
                                      "sender_username": "wxid_other",
                                      "sort_seq": 22}, cfg8)
    check("关闭测试模式恢复防互刷", "wxid_other" not in c8._pending)
    check("测试模式默认关闭",
          appconfig.DEFAULT_CONFIG["reply"]["test_mode"] is False)
    check("测试模式配置归一化为布尔",
          appconfig.normalize_config({"reply": {"test_mode": 1}})["reply"]["test_mode"] is True)

    # 3.6 30 分钟后自动恢复
    c._state["last_manual_activity"] = time.time() - 31 * 60
    c._resume_check()
    check("30 分钟无消息自动恢复", c._state["paused"] is False)
    check("恢复后原因清空", c._state["pause_reason"] == "")

    # 3.7 手动接管
    cfg2 = make_cfg()
    cfg2["control"]["manual_takeover"] = True
    c2 = new_controller(cfg2)
    c2._handle_message(u, {"type": "文本", "content": "我自己回",
                           "sender_username": "wxid_self", "sort_seq": 20}, cfg2)
    check("手动消息记录接管", u in (c2._state.get("takeover") or {}))
    reason = c2._check_reply_allowed(u, cfg2, time.time())
    check("接管期间不允许回复", reason is not None, repr(reason))
    c2._state["takeover"][u] = time.time() - 31 * 60
    check("接管过期后允许", c2._check_reply_allowed(u, cfg2, time.time()) is None)

    # 3.8 非文本消息不回复
    c3 = new_controller(make_cfg())
    c3._handle_message(u, {"type": "图片", "content": "[图片]",
                           "sender_username": u, "sort_seq": 30}, make_cfg())
    check("图片消息不触发回复", not c3._pending)

    # 3.9 每小时上限
    cfg4 = make_cfg()
    c4 = new_controller(cfg4)
    cfg4["reply"]["max_replies_per_hour"] = 1
    c4._reply_times.append(time.time())
    check("每小时上限生效", c4._check_reply_allowed(u, cfg4, time.time()) is not None)

    # 3.10 只处理白名单：_poll_once 不会扫描非白名单好友
    c5 = new_controller(make_cfg())

    class SessionsDB(FakeDB):
        def get_sessions(self, limit=100):
            return [
                {"username": "wxid_friend", "unread": 1, "summary": "你好",
                 "last_time": 111, "last_sender": "小明"},
                {"username": "wxid_other", "unread": 1, "summary": "你好",
                 "last_time": 222, "last_sender": "路人"},
            ]

        def get_new_messages(self, username, since_seq=0, limit=100):
            self.last_scanned = getattr(self, "last_scanned", [])
            self.last_scanned.append(username)
            return []

    c5.db = SessionsDB()
    c5._poll_once()
    scanned = getattr(c5.db, "last_scanned", [])
    check("只扫描白名单好友", scanned == ["wxid_friend"], repr(scanned))

    # 3.12 重名好友护栏：会话按显示名定位，重名时不能冒险发送
    c6 = new_controller(make_cfg())

    class DupDB(FakeDB):
        def duplicate_display_names(self):
            return {"小明": ["wxid_friend", "wxid_other"]}

    c6.db = DupDB()
    c6._handle_message(u, {"type": "文本", "content": "在吗",
                           "sender_username": u, "sort_seq": 40}, make_cfg())
    c6._pending[u].due_ts = 0
    c6._process_pending()
    check("重名好友不发送消息", not c6.sender.sent, repr(c6.sender.sent))
    check("重名好友给出原因", "显示名相同" in (c6._last_error or ""),
          repr(c6._last_error))

    # 3.11 逐字输入：emoji 需要按 UTF-16 代理对发送，不能截断成乱码
    import app.sender as sender_mod

    scans = []
    orig_kb = sender_mod.kb_event
    sender_mod.kb_event = lambda vk=0, scan=0, flags=0: scans.append(scan)
    try:
        sender_mod.WeChatSender()._type_unicode("a😀中", 0.0, 0.0)
    finally:
        sender_mod.kb_event = orig_kb
    check("逐字输入 emoji 按 UTF-16 码元",
          scans[0::2] == [0x61, 0xD83D, 0xDE00, 0x4E2D] and scans[1::2] == scans[0::2],
          repr(scans))


def test_account_switches() -> None:
    """每个微信账号可单独暂停/恢复自动回复。"""
    print("[多账号单独开关]")
    cfg = make_cfg()
    c = new_controller(cfg)
    acc = c._default_account
    u = "wxid_friend"
    msg = {"type": "文本", "content": "在吗", "sender_username": u, "sort_seq": 60}

    c.pause_account(acc)
    check("账号单独暂停状态为真", c.account_paused(acc) is True)
    status = c.get_status()
    hit = [a for a in (status.get("accounts") or []) if a.get("account") == acc]
    check("状态里显示该账号已单独暂停",
          bool(hit) and hit[0].get("paused") is True, repr(hit))
    connected_count = len([a for a in (status.get("accounts") or []) if a.get("connected")])
    check("全部已连接账号单独暂停时汇总为已暂停",
          connected_count > 0 and status.get("accounts_paused_count") == connected_count
          and status.get("accounts_all_paused") is True,
          repr({k: status.get(k) for k in
                ("accounts_paused_count", "accounts_all_paused")}))

    c._handle_message(u, msg, cfg, account=acc)
    check("账号单独暂停时不入队", u not in c._pending)

    c.resume_account(acc)
    check("账号恢复后状态为假", c.account_paused(acc) is False)
    recovered = c.get_status()
    check("恢复后账号级暂停汇总清零",
          recovered.get("accounts_paused_count") == 0
          and recovered.get("accounts_all_paused") is False,
          repr({k: recovered.get(k) for k in
                ("accounts_paused_count", "accounts_all_paused")}))
    c._handle_message(u, msg, cfg, account=acc)
    check("账号恢复后正常入队", u in c._pending)

    c.pause_account(acc)
    c._process_pending()
    check("单独暂停后丢弃该账号的待回复", u not in c._pending)

    c.resume_account(acc)
    first = c.toggle_account_pause(acc)
    second = c.toggle_account_pause(acc)
    check("toggle_account_pause 可来回切换", first is True and second is False)


class TodoFakeDB(FakeDB):
    """群聊会话 + 新消息可控的假数据库。"""

    def __init__(self) -> None:
        super().__init__()
        self.sessions = []
        self.new_msgs = {}
        self.group_list = []

    def get_sessions(self, limit=100):
        return list(self.sessions)

    def list_groups(self, refresh=False):
        return list(self.group_list)

    def get_new_messages(self, username, since_seq=0, limit=100):
        out = [m for m in self.new_msgs.get(username, [])
               if int(m.get("sort_seq") or 0) > int(since_seq)]
        out.sort(key=lambda m: int(m.get("sort_seq") or 0))
        return out[:limit]

    def latest_seq(self, username):
        msgs = self.new_msgs.get(username) or []
        return max([int(m.get("sort_seq") or 0) for m in msgs] or [0])


class FakeExtractor:
    def __init__(self, result=None, error="") -> None:
        self.result = result
        self.error = error
        self.last_error = error
        self.calls = 0

    def update_config(self, cfg) -> None:
        pass

    def extract(self, raw_text, chat_name="", sender=""):
        self.calls += 1
        self.last_error = self.error
        return dict(self.result) if self.result else None


def test_todo() -> None:
    """群聊通知 -> 待办清单（启发式 / LLM / 存储 / 轮询 / 群白名单）。"""
    print("[待办]")
    # 1) 启发式
    ext = todo_mod.heuristic_extract("通知：明天下午3点在教学楼302开会，请准时参加")
    check("待办启发式提取时间地点",
          bool(ext) and ext["time_text"] and ext["place"], repr(ext))
    check("待办启发式忽略闲聊",
          todo_mod.heuristic_extract("哈哈哈哈笑死我了") is None)
    check("待办自定义关键词可放宽", bool(todo_mod.heuristic_extract(
        "周五前交材料到教务处", extra_keywords=["交材料"])))
    # 2) LLM JSON 容错
    data = todo_mod.parse_llm_json(
        '```json\n{"is_todo": true, "title": "开会"}\n```')
    check("LLM JSON 去代码块解析", bool(data) and data.get("title") == "开会",
          repr(data))
    check("LLM JSON 非法返回 None",
          todo_mod.parse_llm_json("这不是 JSON") is None)
    # 3) TodoStore CRUD
    store = todo_mod.TodoStore(os.path.join(
        tempfile.mkdtemp(prefix="wx_todo_"), "todos.json"))
    a = store.add_auto("123@chatroom", "测试群", "张三",
                       "明天下午3点在图书馆开会",
                       {"title": "开会", "time_text": "明天下午3点", "place": "图书馆"},
                       msg_time=1000, msg_seq=11)
    check("待办自动新增成功", bool(a) and a.get("status") == "pending", repr(a))
    check("待办重复消息不入库", store.add_auto(
        "123@chatroom", "测试群", "张三", "明天下午3点在图书馆开会",
        {"title": "开会", "time_text": "明天下午3点", "place": "图书馆"},
        msg_time=1000, msg_seq=11) is None)
    m = store.add_manual("给老师发邮件")
    check("待办手动添加", bool(m) and store.list()["total"] == 2)
    check("待办标记完成", store.set_done(a["id"], True) is True
          and store.list()["pending"] == 1)
    check("待办清除已完成", store.clear_done() == 1 and store.list()["total"] == 1)
    check("待办删除", store.delete(m["id"]) is True and store.list()["total"] == 0)

    # 4) Controller 群聊轮询
    cfg = make_cfg()
    cfg["todo"]["enabled"] = True
    cfg["todo"]["use_llm"] = False
    cfg["todo"]["groups"] = {"123@chatroom": {
        "display_name": "测试通知群", "remark": "", "nick_name": ""}}
    c = new_controller(cfg)
    db = TodoFakeDB()
    c.db = db
    c._todo_store = todo_mod.TodoStore(os.path.join(
        tempfile.mkdtemp(prefix="wx_todo_c_"), "todos.json"))
    c._todo_extractor = FakeExtractor()
    db.sessions = [{"username": "123@chatroom", "last_time": 100, "unread": 1}]
    db.group_list = [{"username": "123@chatroom", "display_name": "测试通知群",
                      "remark": "", "nick_name": "", "pinyin": "c"}]
    db.new_msgs["123@chatroom"] = [
        {"type": "文本", "content": "通知：明天14:30在报告厅开班会，请准时参加",
         "sender_username": "wxid_member", "sort_seq": 11, "create_time": 1795700000},
    ]
    c._poll_once()
    items = c.list_todos()["items"]
    check("群通知被提取为待办",
          len(items) == 1 and items[0]["chatroom"] == "123@chatroom", repr(items))
    check("待办记录群名与时间地点",
          bool(items) and items[0]["chat_name"] == "测试通知群"
          and items[0]["time_text"] and items[0]["place"], repr(items[:1]))
    c._poll_once()
    check("同一消息不会重复提取", c.list_todos()["total"] == 1)
    status = c.get_status()
    check("状态含待办字段",
          status.get("todo_enabled") is True and status.get("todo_groups") == 1
          and status.get("todo_total") == 1,
          repr({k: status.get(k) for k in
                ("todo_enabled", "todo_groups", "todo_total")}))
    # 非白名单群不扫描
    db.sessions.append({"username": "999@chatroom", "last_time": 100, "unread": 1})
    db.new_msgs["999@chatroom"] = [{"type": "文本",
                                    "content": "通知：3点开会，地点图书馆",
                                    "sender_username": "wxid_member", "sort_seq": 12}]
    c._poll_once()
    check("非待办白名单群不提取", c.list_todos()["total"] == 1)
    # 自己发的群消息不提取
    db.new_msgs["123@chatroom"].append(
        {"type": "文本", "content": "通知：明天的会改到周日下午4点，地点操场",
         "sender_username": "wxid_self", "sort_seq": 13, "create_time": 1795700100})
    db.sessions[0] = {"username": "123@chatroom", "last_time": 101, "unread": 1}
    c._poll_once()
    check("自己发的群消息不提取", c.list_todos()["total"] == 1)
    # LLM 判定不是待办 -> 跳过（即使启发式命中）
    db.new_msgs["123@chatroom"].append(
        {"type": "文本", "content": "通知：周五下午2点在图书馆集合，请大家参加",
         "sender_username": "wxid_member", "sort_seq": 14, "create_time": 1795700200})
    db.sessions[0] = {"username": "123@chatroom", "last_time": 102, "unread": 1}
    c.cfg["todo"]["use_llm"] = True
    c._todo_extractor = FakeExtractor(result=None, error="")
    c._poll_once()
    check("LLM 判定非待办时跳过", c.list_todos()["total"] == 1)
    # LLM 失败 -> 回退本地启发式
    db.new_msgs["123@chatroom"].append(
        {"type": "文本", "content": "通知：周六上午9点在体育馆集合，请准时参加",
         "sender_username": "wxid_member", "sort_seq": 15, "create_time": 1795700300})
    db.sessions[0] = {"username": "123@chatroom", "last_time": 103, "unread": 1}
    c._todo_extractor = FakeExtractor(result=None, error="网络错误")
    c._poll_once()
    check("LLM 失败回退本地提取", c.list_todos()["total"] == 2)
    # LLM 成功 -> 用 LLM 结果
    db.new_msgs["123@chatroom"].append(
        {"type": "文本", "content": "通知：周日晚上7点腾讯会议开部门例会",
         "sender_username": "wxid_member", "sort_seq": 16, "create_time": 1795700400})
    db.sessions[0] = {"username": "123@chatroom", "last_time": 104, "unread": 1}
    c._todo_extractor = FakeExtractor(result={
        "title": "部门例会", "time_text": "周日晚上7点", "place": "腾讯会议"})
    c._poll_once()
    got = [it for it in c.list_todos()["items"] if it["title"] == "部门例会"]
    check("LLM 成功用结构化结果",
          len(got) == 1 and got[0]["source"] == "llm", repr(got))

    # 5) 群白名单增删（apply_config 不报错）
    ok, err = c.apply_config(cfg)
    check("保存含待办群的配置成功", ok is True, err)
    cfg2 = copy.deepcopy(cfg)
    cfg2["todo"]["groups"] = {}
    ok2, err2 = c.apply_config(cfg2)
    check("删除待办群配置成功",
          ok2 is True and not c.get_config()["todo"]["groups"], err2)


def main() -> int:
    test_textfmt()
    test_llm()
    test_controller()
    test_account_switches()
    test_todo()
    print("\n结果：%d 通过，%d 失败" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

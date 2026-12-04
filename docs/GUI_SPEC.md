# GUI 开发规格（给负责界面的协作者）

项目目录：仓库根目录（即工作区根目录）。
本文件是**接口契约**：请严格按这里的 Controller 接口写界面；Controller 由另一人实现，
不要修改 `app/config.py`、`app/paths.py`、`app/controller.py` 以外的既有文件。

## 技术栈与约束
- Python 3.12，tkinter/ttk（标准库）。已安装 pystray、Pillow（Python 3.12 对应版本）。
- 只用标准库 + pystray + PIL，不要引入其它 GUI 依赖。
- 所有中文文案用 UTF-8 源文件；界面全中文。
- 主线程只跑 tkinter；任何可能阻塞的调用（`controller.list_friends()`、`controller.test_llm()`）
  必须放到 `threading.Thread(daemon=True)` 里，结果用 `root.after(0, cb)` 回主线程。
- 不要直接读写 config.json；配置一律通过 `controller` 的接口。
- 不要 import `app.sender` / `app.wechat_db` / `vendor`（界面层只依赖 controller）。

## 要写的文件（只写这些）
1. `app/gui/__init__.py`：导出 `SettingsApp`、`start_tray`。
2. `app/gui/settings_window.py`：主设置窗口 `class SettingsApp`。
3. `app/gui/tray.py`：托盘 `def start_tray(...) -> TrayHandle`。
4. `tests/test_gui_smoke.py`：用 `FakeController` 冒烟测试（创建窗口→刷新一次状态→销毁），
   必须能在无人工操作下跑完（自动 `after(1500, destroy)`）。
5. 可选 `app/gui/widgets.py`。

## Controller 接口（实现方保证存在、线程安全）

```python
class Controller:
    def get_config(self) -> dict            # 配置副本；结构见 app/config.py 的 DEFAULT_CONFIG
    def apply_config(self, cfg: dict) -> tuple[bool, str]   # 保存并生效；False 时第二个元素是错误信息
    def reload_config(self) -> dict
    def get_config_path(self) -> str

    def get_status(self) -> dict
    #  {
    #    "running": bool, "enabled": bool, "paused": bool, "pause_reason": str,
    #    "wechat_ok": bool, "wechat_error": str, "self_nickname": str,
    #    "whitelist_count": int, "pending_count": int,
    #    "last_reply_time": float, "last_reply_target": str, "last_reply_text": str,
    #    "last_error": str, "resume_in_seconds": int, "log_seq": int,
    #  }
    def get_logs(self, after_seq: int) -> tuple[list[tuple[int, str]], int]
    #   返回 ([(seq, 文本), ...], 最新seq)；文本已含时间与级别

    def set_enabled(self, enabled: bool) -> None
    def pause(self, reason: str = "手动暂停") -> None
    def resume(self) -> None
    def toggle_pause(self) -> bool          # 返回切换后的 paused
    def force_check(self) -> None           # 立即扫描一次新消息

    def list_friends(self, refresh: bool = False) -> list[dict]
    #   [{"username","display_name","remark","nick_name","alias","pinyin"}]，可能耗时(解密DB)
    def search_friends(self, keyword: str) -> list[dict]   # 内存过滤，快速
    def test_llm(self, cfg: dict | None = None) -> tuple[bool, str]  # 可能耗时(网络)

    def open_config_folder(self) -> None
    def open_log_folder(self) -> None
    def shutdown(self) -> None
```

## 窗口布局要求（单窗口，可滚动）

窗口标题：`微信自动回复 - 设置`；初始 940x780，最小 860x640；关闭按钮 = 隐藏到托盘（`root.withdraw()`），不是退出。
整体：顶部状态条（固定）→ 中间 `ttk.Notebook` 或纵向滚动区（二选一，建议 Notebook 分页）→ 底部日志区（可折叠，高约 140px）+ 底部按钮条（固定）。

### 页 1 概览/状态
- 大号状态标签：`● 运行中`（绿色）/ `● 已暂停（原因）`（橙色）/ `● 未启用`（灰色），
  以及 `微信：已接入 N 个账号（昵称列表）/ 未连接：<wechat_error>`、`白名单：N 位好友`、`待回复：N`。
- 显示最近一次自动回复：时间 + 对象 + 内容（只读）。
- 按钮：`暂停自动回复` / `恢复自动回复`（依状态二选一）、`立即检查新消息`、`仅启动/停止自动回复`（= set_enabled）。
- 每 500ms 调 `get_status()` 刷新，不要阻塞。

### 页 2 白名单好友
- 顶部：搜索框（输入即过滤，用 `controller.search_friends` 或本地过滤）+ `刷新好友列表` 按钮（后台线程调 `list_friends(True)`）。
- 左右两个 Treeview：左=全部好友（列：名称/备注/微信号），右=白名单（同列）；
  按钮 `添加 →`、`← 移除`；双击某行也可添加/移除。白名单数据来自 `get_config()["whitelist"]["friends"]`。
- 保存时把白名单写回 `whitelist.friends`：`{username: {"display_name","remark","nick_name"}}`。

### 页 3 性格与格式
- 性格：Combobox 选项 = app/config.py 的 `PERSONALITY_PRESETS`（温柔体贴/高冷寡言/幽默风趣/成熟稳重/元气活泼/自定义）；
  下方多行 Text（4 行）对应 `personality.custom`，标签写「补充说明（预设之外的性格细节，可留空）」；
  选「自定义」时 Text 即完整性格描述（此时不能为空，保存前校验提示）。
- 消息格式：`每条最多字数` Spinbox(1–2000)、`允许表情符号` Checkbutton、
  `拆分成几条气泡` Spinbox(1–6)、`风格补充` Entry（如「回复里带点方言」「喜欢用短句」）。

### 页 4 禁语与停止规则
- 禁语：多行 Text（6 行），一行一条，标签「禁止出现的词句（每行一条）」；`命中后重试次数` Spinbox(0–5)。
- 停止规则：`停止短语` Entry（默认 你可以退下了）、`我发消息后多少分钟无消息自动恢复` Spinbox(1–1440)，
  `手动回复后暂停对该好友的自动回复` Checkbutton + `接管分钟数` Spinbox(1–1440)。
- 说明文字：停止短语需由你本人在微信里发出；停留期间插件不回复任何人，但不会退出。

### 页 5 大模型
- `API 地址` Entry（默认 https://api.deepseek.com/v1）、`API Key` Entry（show="*"，旁边「显示」Checkbutton 切换）、
  `模型` Entry（deepseek-chat）、`temperature` Spinbox(0–2，0.1 步进)、`max_tokens` Spinbox(16–4000)、`超时(秒)` Spinbox(5–120)。
- `测试连接` 按钮：后台线程调 `controller.test_llm(cfg)`，结果显示在按钮旁 Label（成功绿色/失败红色）。
  注意：测试用当前界面上的配置（新建 dict 只改 llm 部分，其余用 get_config() 的副本）。

### 页 6 回复行为（可选放概览页）
- 延迟：`最短延迟(秒)` / `最长延迟(秒)`、`合并连续消息等待(秒)`、
  `同一好友两次回复间隔(秒)`、`每小时最多回复次数`、`上下文消息条数`、
  `只回复文本消息` Checkbutton、`启动时跳过历史消息` Checkbutton。

### 底部固定区
- 左侧日志 Text（只读，11px，自动滚动到底，最多显示 400 行；从 `get_logs(seq)` 增量拉取，500ms 一次）。
- 右侧/下方按钮：`保存并应用`（主色）、`重新载入`、`打开配置文件夹`、`打开日志文件夹`、`退出程序`。
- 保存流程：从表单组装完整 config dict（在 `get_config()` 副本上覆盖各字段）→ `apply_config` →
  成功：状态栏「已保存并应用」；失败：`messagebox.showerror`。表单有未保存修改时窗口标题加 `*`。
- 退出程序：`controller.shutdown()` 后 `root.destroy()`；托盘也同时停止。

## 托盘（app/gui/tray.py）

```python
def start_tray(status_provider, action_sink, on_stopped=None) -> "TrayHandle"
# status_provider() -> dict（就是 controller.get_status()）
# action_sink(action: str) -> None，action ∈ {"show","toggle","quit"}，由界面主线程轮询处理（内部 queue.Queue 即可）
# 返回对象有 .stop() 方法停止图标
```
- 托盘图标用 PIL 现画（32x32 或 64x64 圆角方块 + 白色聊天气泡/「微」字）：
  运行=绿色 #2ecc71、暂停=橙色 #f39c12、未启用/未连接=灰色 #95a5a6。
- 菜单项：`打开设置`（默认项）、`暂停自动回复`/`恢复自动回复`（依状态变文字）、`立即检查`、`退出`。
- 右键菜单文字/图标状态每 2 秒根据 status_provider() 更新（`icon.update_menu()`；在托盘线程里做）。
- 托盘线程必须 daemon；`.stop()` 调 `icon.stop()`。
- 主窗口隐藏后点托盘「打开设置」要能重新显示（`root.deiconify(); root.lift(); root.focus_force()`）。

## 主程序入口（已有人实现，不用你写）
`main.py` 会：`controller = Controller(cfg)` → `controller.start()` → `app = SettingsApp(controller)` →
若 `cfg["app"]["start_minimized"]` 则 `app.start_hidden()` 否则 `app.show_window()` → `app.run()`。
`SettingsApp` 需要提供：`__init__(controller)`、`show_window()`、`start_hidden()`、`run()`。

## 验收
- `python -m py_compile app/gui/*.py` 通过。
- `python tests/test_gui_smoke.py` 自行退出、退出码 0（用 FakeController，不启动真的 controller）。
- 不修改上面「要写的文件」之外的任何文件；不要运行真的发送/微信操作。

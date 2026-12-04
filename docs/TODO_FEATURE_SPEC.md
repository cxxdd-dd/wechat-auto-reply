# 待办（群聊通知提取）功能 - 接口与实现契约

版本目标：1.2.0
背景需求（用户原话）：在自动回复插件里单独开一页「待办」；用读取好友消息的方法读取群聊新消息，
如果是类似通知的消息（出现时间或地点），就提取出来加入清单；群聊也要单独的白名单控制系统。

本文件由 Lead 维护：**后端契约以本文件为准**；GUI 实现方（gui-dev）按第 3 节实现界面，
只允许改 `app/gui/settings_window.py` 与 `tests/test_gui_smoke.py`。

---

## 1. 配置结构（`app/config.py`）

新增顶层 `todo` 段，默认值：

```python
"todo": {
    "enabled": True,
    "use_llm": True,
    "groups": {},          # {chatroom_username: {"display_name","remark","nick_name"}}
    "max_items": 300,
    "keep_days": 30,
    "keywords": [],        # 额外关键词（可选），命中视为通知
},
```

- `todo.groups` 即「群聊白名单」：只有这里列出的群会被读取、提取待办。
- 允许值为 list（旧/简写格式）时按 `display_name=username` 归一化。
- `normalize_config` 需做类型/范围校验（同 whitelist 写法）。

## 2. 后端 Controller 新增接口（GUI 只能通过这些方法访问数据）

所有方法线程安全、不弹窗、失败返回空列表/False。

### 2.1 `list_groups(refresh: bool = False) -> List[Dict[str, Any]]`
所有已接入账号的「群聊」并集（按群 username 去重），每项：

```python
{
  "username": "123456@chatroom",
  "display_name": "示例群聊",   # remark > nick_name > username
  "remark": "…",
  "nick_name": "…",
  "accounts": ["账号A"],                # 该群出现在哪些账号里
}
```
按 display_name 排序。用于「全部群聊」列表。

### 2.2 `list_todos(include_done: bool = True) -> Dict[str, Any]`
```python
{
  "items": [
    {
      "id": "ab12cd34",             # 短 id，删除/标记用
      "title": "周五下午3点开班会，地点：教学楼A301",  # 提取出的内容
      "time_text": "周五下午3点",     # 可能为空
      "place": "教学楼A301",          # 可能为空
      "chatroom": "123456@chatroom",
      "chat_name": "示例群聊",
      "sender": "张三",              # 发消息的人（显示名）
      "msg_time": 1795700000,        # 原消息时间（epoch 秒）
      "created_at": 1795700100,      # 加入清单时间
      "status": "pending" | "done",
      "source": "auto" | "manual",
      "raw_text": "原消息文本（截断 500 字）",
    }, …
  ],
  "total": 12,
  "pending": 9,
}
```
排序：`pending` 在前、`created_at` 倒序。

### 2.3 待办 CRUD（立即生效，不需要「保存并应用」）
- `add_todo_manual(text: str) -> Optional[Dict[str, Any]]`：手动添加一条（source=manual），返回 item；空文本返回 None。
- `set_todo_done(todo_id: str, done: bool = True) -> bool`
- `delete_todo(todo_id: str) -> bool`
- `clear_done_todos() -> int`（返回删除条数）
- `refresh_todos() -> None`：可选；若实现，用于通知后端重载 store（一般不需要）。

### 2.4 `get_status()` 新增字段
```python
"todo_enabled": bool,   # 配置里 todo.enabled
"todo_groups": int,     # 监听的群数量
"todo_pending": int,    # 未完成待办数
"todo_total": int,      # 全部待办数
```

### 2.5 `apply_config` 行为
- 保存后若群白名单新增群：把该群水位初始化到当前最新（不补历史消息），日志
  `待办：开始监听群聊「群名」`；移除群时清掉水位，日志 `待办：不再监听群聊「群名」`。
- `todo.enabled` 从关到开/开→关分别打 INFO 日志。

## 3. GUI 要求（gui-dev 实现）

只改两处文件：
- `app/gui/settings_window.py`
- `tests/test_gui_smoke.py`

### 3.1 新增 Notebook 第 7 页「待办」（index 6，最后）
结构（自上而下，参考现有页风格）：

1. **工具栏**
   - `Checkbutton「启用待办提取」` → `self.var_todo_enabled = tk.BooleanVar(value=True)`，command 标记 dirty。
   - `Checkbutton「用大模型判断」` → `self.var_todo_use_llm`，command 标记 dirty；
     旁边灰色提示「关闭则只用本地规则判断」。
   - `Button「刷新」` → 重新读取待办清单与群列表（后台线程）。
   - 右侧 `Label` 计数：`待办：N 条（未完成 M）` → `self.todo_count_label`。
2. **待办清单** LabelFrame「待办清单」
   - `Treeview`（`self.tv_todos`，show="headings"，selectmode="extended"，height≈10）
     列：状态(status: "未完成"/"已完成")、内容(title, width 260)、时间(time_text, width 130)、
     地点(place, width 130)、来自群聊(chat_name, width 150)、消息时间(msg_time_fmt, width 130)、
     来源(source: "自动"/"手动", width 60)。iid 用 item id。
   - 下方按钮行：`标记完成`、`标记未完成`、`删除`、`手动添加…`、`清除已完成`、`刷新清单`。
   - 双击一行 = 切换完成状态。
3. **群聊白名单** LabelFrame「群聊白名单（只有这里列出的群才会提取待办）」
   - 上方：`Label「搜索：」` + `Entry`（`self.var_group_search`，输入即过滤）+ `Button「刷新群列表」`
     + 右侧 `Label`「已监听：N 个群」`self.group_count_label`。
   - 左右两棵树（参照白名单页）：
     - 左「全部群聊」`self.tv_groups_all`，列：群名(name)、群ID(user) 短显示、账号(accounts 逗号拼接)。
     - 中间按钮：`添加 →`（`self.btn_add_group`）、`← 移除`（`self.btn_remove_group`）。
     - 右「已监听的群」`self.tv_groups_watched`，列：群名(name)、群ID(user)。
   - 操作结果与白名单页一致：修改只改内存 + `_mark_dirty()`，点「保存并应用」才写配置；
     增删后同步两棵树和计数标签。
   - 双击左侧加、双击右侧移除。
4. **提示行**：`提示：只有「待办」页群聊白名单里的群，才会读取新消息并提取通知。`
5. 页面切换时首次进入自动后台拉取：`controller.list_groups(True)` 与 `controller.list_todos()`；
   参考白名单页的 `_on_tab_changed` 与 `_run_background` 写法。页面刷新不要卡 UI。

### 3.2 载入 / 保存
- `_load_form(cfg)`：读 `cfg["todo"]`：
  - `var_todo_enabled` ← `todo.enabled`（默认 True）
  - `var_todo_use_llm` ← `todo.use_llm`（默认 True）
  - `self._groups_watched` ← 归一化后的 `todo.groups`（结构同 whitelist friends）
  - 重建已监听树与计数。
- `_collect_config()`：
  - 确保 `cfg["todo"]` 是 dict（从当前配置深拷贝，保留 `max_items`/`keep_days`/`keywords` 等未编辑字段）。
  - 写回：`enabled`、`use_llm`、`groups`（用 `self._groups_watched`）。
  - 把 `"todo"` 加入 `_collect_config` 开头的 section 兜底列表。
- 待办清单/群列表来自 Controller，界面改动不参与 dirty；只有 `enabled`/`use_llm`/`groups` 参与脏标记。

### 3.3 FakeController（`tests/test_gui_smoke.py`）
- `get_status` 增加 `todo_enabled=True, todo_groups=2, todo_pending=2, todo_total=3`。
- 新增方法（记录调用次数即可）：
  - `list_groups(refresh=False)` → 2 个假群：`{"username":"123@chatroom","display_name":"测试群一","accounts":["账号A"]}`、
    `{"username":"456@chatroom","display_name":"测试群二","accounts":["账号A"]}`。
  - `list_todos(include_done=True)` → `{"items":[…2 条待办…],"total":3,"pending":2}`；item 字段与 §2.2 一致。
  - `add_todo_manual(text)`、`set_todo_done(id, done)`、`delete_todo(id)`、`clear_done_todos()`。
  - 应用配置断言：`applied["todo"]["groups"]` 含添加的群；`applied["todo"]["enabled"]` 与勾选一致。
- `run()` 新增断言（编号自行接续，保持输出格式）：
  1. Notebook 最后一页标题为「待办」，共 7 页；
  2. 进入待办页后清单表出现 2 条（含列值）；
  3. 点「标记完成」→ `set_todo_done_calls` 记录、树中该行状态变「已完成」；
  4. 群列表 2 行 → 选中一个 → 添加 → 已监听树 1 行、计数更新、标题带 `*`；
  5. 保存并应用 → `applied["todo"]["groups"]` 含该群 username；
  6. 不要求真实微信，不发送消息，运行 ≤ 15 秒。

### 3.4 兼容性要求
- 现有 8 个冒烟步骤必须继续通过（可以更新编号与截图）。
- 窗口默认 940x780 下待办页内容不能溢出到日志区下方（内部用 `_ScrollFrame` 或合理
  grid_rowconfigure 权重，保证清单与群白名单可见可操作）。
- 全部中文文案，与现有风格一致；不得改 `app/controller.py`、`app/config.py`、
  `app/wechat_db.py`、`app/todo.py`（这些由 Lead 提供）。

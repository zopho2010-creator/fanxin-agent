# Bot 设计与接口

繁星的核心对象是 **Bot**：日常界面只有“Bot 列表 → 对话”两层。机器、Harness、目录、凭据在创建 Bot 时选一次，以后只管聊天。群聊、转交、共享记忆都建在 Bot 之上。

本文说明概念、数据、消息格式和 HTTP 接口。所有 `/api/*` 接口都要求登录（会话 Cookie）。

- [1. 概念](#1-概念)
- [2. 数据](#2-数据)
- [3. 能力标记](#3-能力标记)
- [4. Bot 与对话接口](#4-bot-与对话接口)
- [5. 统一消息与事件](#5-统一消息与事件)
- [6. 凭据](#6-凭据)
- [7. 历史导入](#7-历史导入)
- [8. 群聊](#8-群聊)
- [9. 转交](#9-转交)
- [10. 共享记忆](#10-共享记忆)
- [11. 机器、API 和额度](#11-机器api-和额度)

## 1. 概念

### 1.1 Bot 的两种跑法

| `runtime` | 需要配置 | 说明 |
|---|---|---|
| `direct` 直接调用 | API + 模型 | Gateway 直接请求 API，只聊天 |
| `harness` 在机器上跑 | 机器 + Harness + 凭据 + 目录（可选）+ 是否给工具 | 经 HAPI 在那台机器上开 Harness 会话；不选目录或关掉工具时也可以只聊天 |

“机器”是已配对的电脑，也可以是运行繁星的服务器自己（不用配对）。

凭据 `auth_type`：

- `subscription`：Harness 自己的订阅登录（Claude Code、Codex、Antigravity）。令牌留在那台机器上，繁星只负责发起登录和读取状态。
- `api`：引用繁星里配置的一个 API，开会话时把 Key 交给 Harness（见[第 6 节](#6-凭据)）。

### 1.2 对话（thread）

对话属于一个 Bot，按来源分三种，前端用同一套接口：

| 来源 | 存储 | thread id |
|---|---|---|
| 直接调用的对话 | Gateway SQLite | `c_<conversation_id>` |
| Harness 会话 | HAPI Hub（Gateway 只存映射） | `h_<device_id>_<session_id>` |
| 群聊 | Gateway SQLite | 见[第 8 节](#8-群聊) |

对话状态：`idle` 空闲、`running` 执行中、`waiting` 等你确认、`error` 出错；另有 `unread` 标记。导入的历史会话带 `readonly: true`，能恢复的会话在发消息时自动恢复。

## 2. 数据

```sql
CREATE TABLE bots (
  id TEXT PRIMARY KEY,               -- bot_<随机>
  owner_id INTEGER NOT NULL,
  name TEXT NOT NULL,
  avatar_color TEXT NOT NULL,
  runtime TEXT NOT NULL CHECK (runtime IN ('direct','harness')),
  provider_id TEXT, model TEXT,                         -- direct
  device_id TEXT, harness TEXT, workspace_id TEXT,      -- harness
  auth_type TEXT CHECK (auth_type IN ('subscription','api')),
  auth_provider_id TEXT,                                -- auth_type='api' 时引用的 API
  tools INTEGER NOT NULL DEFAULT 1,
  default_model TEXT, default_effort TEXT, default_permission TEXT,
  sort_order INTEGER NOT NULL DEFAULT 0,
  pinned INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);

CREATE TABLE bot_threads (
  thread_id TEXT PRIMARY KEY,         -- c_… / h_…
  bot_id TEXT NOT NULL REFERENCES bots(id),
  owner_id INTEGER NOT NULL,
  title TEXT, updated_at INTEGER,     -- Harness 会话的本地标题和最后活动时间
  last_read_at INTEGER, pinned INTEGER NOT NULL DEFAULT 0
);
```

`bot_threads` 只记录归属和阅读状态，消息内容留在原处（直接调用的在 SQLite，Harness 的在 HAPI），不复制。服务器自己的订阅聊天（Antigravity、ChatGPT）用 `device_id = 'server'` 表示。

## 3. 能力标记

前端只看能力标记，不判断 Bot 是哪一类。标记由配置和 Harness 推出，随 Bot 和对话一起返回：

| 标记 | direct | harness |
|---|---|---|
| `attachments` | 是 | 是（先传到那台机器） |
| `host_uploads` | 否 | 是 |
| `citations` | 视模型 | 否 |
| `stop` | 是 | 是 |
| `steer`（执行中插话） | 否 | Claude Code、Codex |
| `approvals` | 否 | 开启工具时 |
| `git_changes` | 否 | 有工作目录时 |
| `change_model` / `change_effort` / `change_permission` | 模型 / 推理 | 按 Harness 支持的选项 |
| `import_history` | 否 | 支持导入历史的 Harness |

## 4. Bot 与对话接口

### 4.1 Bot

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/bots` | Bot 列表：能力标记、在线状态、最近对话摘要、待确认数 |
| POST | `/api/bots` | 创建 Bot |
| GET | `/api/bots/name-check?name=` | 名字是否和未归档的 Bot 重名 |
| GET | `/api/bots/options` | 创建 Bot 时可选的 API、模型、机器、Harness、目录 |
| GET / PATCH / DELETE | `/api/bots/{id}` | 详情 / 改名、头像、默认值、置顶、归档 / 删除 |
| GET | `/api/bots/{id}/options` | 这个 Bot 新对话可选的模型、推理强度、权限模式 |
| GET / POST | `/api/bots/{id}/threads` | 对话列表（分页，合并各种来源） / 新建对话，可带第一条消息 |

### 4.2 对话

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/threads/{tid}` | 对话详情和最近一页消息 |
| PATCH | `/api/threads/{tid}` | 标题、置顶、已读；会话内改模型、推理强度、权限模式 |
| GET | `/api/threads/{tid}/messages?before=` | 往前翻页 |
| POST | `/api/threads/{tid}/messages` | 发消息；执行中时排队，支持 `steer` 的 Harness 可以插话 |
| POST | `/api/threads/{tid}/queued/{local_id}/steer` | 把排队的消息改为立即插话 |
| DELETE | `/api/threads/{tid}/queued/{local_id}` | 撤回排队的消息 |
| POST | `/api/threads/{tid}/stop` | 停止 |
| POST | `/api/threads/{tid}/approvals/{aid}` | 审批：`allow_once` / `allow_thread` / `deny`；表单问题在这里提交回答 |
| GET | `/api/threads/{tid}/options` | 当前对话可改的模型、推理强度、权限模式 |
| POST | `/api/threads/{tid}/upload` | 上传附件（Harness 对话传到那台机器） |
| GET | `/api/threads/{tid}/file?path=` | 读取回复里提到的文件（预览、下载） |
| GET | `/api/threads/{tid}/changes` | 工作目录的未提交改动：分支、领先 / 落后、每个文件的状态和增删行数 |
| GET | `/api/threads/{tid}/changes/diff?path=&staged=` | 单个文件的 diff |
| GET | `/api/threads/{tid}/events` | SSE，统一事件，支持 `Last-Event-ID` 续传 |
| GET | `/api/events` | SSE，所有 Bot 和群的状态变化（侧边栏圆点、待确认提醒） |

表单问题：Claude Code 的 AskUserQuestion 和 Codex 的 request_user_input 显示为审批卡片，支持单选、多选和自己填写。

## 5. 统一消息与事件

### 5.1 消息

```json
{"id": "…", "role": "user|assistant|system", "created_at": 1764547200000,
 "parts": [
   {"type": "text", "text": "…"},
   {"type": "reasoning", "text": "…"},
   {"type": "tool", "id": "…", "name": "Bash", "input": {}, "output": "…", "status": "ok|error|running"},
   {"type": "approval", "id": "…", "title": "想运行命令", "detail": "npm test", "state": "pending|allowed|denied"},
   {"type": "attachment", "name": "a.png", "url": "…"},
   {"type": "citation", "title": "…", "url": "…"},
   {"type": "changes", "files": 1, "added": 4, "removed": 2},
   {"type": "notice", "kind": "plan|summary|error|…", "text": "…"}
 ]}
```

一轮里相邻的 Agent 记录合并成一条 assistant 消息，消息 id 取这一轮的第一条记录，增长过程中不变。

### 5.2 事件（SSE）

| 事件 | 含义 |
|---|---|
| `thread.state` | 状态变化：`idle` / `running` / `waiting` / `error` |
| `message.start` / `message.done` | 一条消息开始和结束 |
| `part.delta` | 追加文字或推理 |
| `part.replace` | 整段替换 |
| `part.add` | 新增工具步骤、附件、引用、审批 |
| `part.update` | 工具结果、审批结果 |
| `error` | 出错，或机器离线 |

- 直接调用的对话：事件 id 是 `<job id>:<seq>`；新连接只跟随正在执行的那一轮，已完成的内容在消息列表里。
- Harness 对话：事件 id 是 HAPI 最新记录的 `seq`，断线重连只补发之后的变化。有待审批时状态为 `waiting`。审批带 `fingerprint`，提交时由 Gateway 校验。

## 6. 凭据

### 6.1 订阅

Harness 在那台机器上用自己的登录（默认读 `%USERPROFILE%\.claude`、`.codex` 等）。没登录时可以在网页上发起登录，登录链接或验证码显示在页面上，令牌留在那台机器。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/hapi/devices/{id}/login` | 在这台机器上发起某个 Harness 的登录 |
| GET | `/api/hapi/devices/{id}/login/{action_id}` | 登录进度、链接或验证码 |
| POST | `/api/hapi/devices/{id}/login/{action_id}/code` | 回填授权码 |

### 6.2 API Key

Bot 使用繁星里配置的 API 时，Key 只在开会话（或恢复会话）时随请求下发到那台机器，只放行白名单里的环境变量：

| Harness | 变量 |
|---|---|
| Claude Code | `ANTHROPIC_API_KEY`、`ANTHROPIC_BASE_URL`、`ANTHROPIC_MODEL` |
| Codex | `OPENAI_API_KEY`、`OPENAI_BASE_URL` |

- Hub 不保存 Key，Runner 只作用于这次启动的子进程，日志只记变量名。
- Claude Code 读 `ANTHROPIC_*`，并清空子进程里的订阅令牌；Codex 保留电脑上原有的登录和历史，改用一个读取这个 Key 的自定义 provider。
- 需要客户端支持这项能力（管理协议 8）；不支持时直接拒绝（409），不会悄悄改用订阅。
- 每个 API 可填“Anthropic 兼容地址”；不填时，已知的提供商（如 DeepSeek）自动用正确的地址，其他的用 Base URL。
- 某台机器上某个 Harness 可用的 API：`PUT /api/admin/machines/{device_id}/apis/{harness}`。

## 7. 历史导入

在 Bot 里点“导入历史”，按这个 Bot 的机器、Harness、目录列出可导入的会话，勾选后导入，挂到这个 Bot 下。也可以选同一台机器、同一个目录下其他 Harness 的历史（例如还不能建 Bot 的 Pi），导入后作为只读历史放在当前 Bot 下。

| Harness | 读取方式 |
|---|---|
| Codex | HAPI 的 Codex 导入；压缩的 `.jsonl.zst` 和早期格式由主机客户端读取 |
| Claude Code | 主机客户端读 `projects/*.jsonl`，子 Agent 的记录按时间插入 |
| Antigravity、DeepSeek Harness、Cursor、OpenCode、GitHub Copilot、Kimi、Grok Build | ACP 标准的 `session/list` + `session/load` |
| Pi | 主机客户端读 `~/.pi/agent/sessions/` |

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/bots/{id}/history/scan` | 列出可导入的会话（可选 `harness`） |
| POST | `/api/bots/{id}/history/import` | 导入 `{session_ids, harness?}`，一次 1～100 个 |
| GET | `/api/bots/{id}/history/{action_id}` | 主机上异步任务的结果；导入完成后自动挂到 Bot 下 |

## 8. 群聊

把几个 Bot（直接调用的和在机器上跑的可以混在一起）放进一个群，一起完成一件事。

**谁来回答**

- 用户 `@` 了谁就交给谁，`@` 了几个就并行；`@所有人` 叫除自己外的全部成员。
- 没有 `@` 时：协调者 → 默认回答的 Bot → 第一个成员。
- 回复里 `@` 了别的成员就接力过去。设了协调者时，它分派的成员都回复后，协调者再收到一次消息做汇总。

**接力上限**：用户每发一条消息开始新的一轮；Bot 触发的发言超过上限（默认 10）就暂停，群里提示“继续 / 结束”。

**成员的专属对话**：每个成员第一次被叫到时，在它自己的 Bot 下开一个对话（标题“群聊：群名”）。第一次收到群介绍（成员名单和职责、规则、协调者说明、它能看到的共享记忆）和之前的群消息，以后只收到它上次发言后的新消息。工具步骤、审批和文件改动都在专属对话里，群里的回复链接过去。

**失败**：成员不可用、任务失败、超时（API 成员 30 分钟，Harness 成员 2 小时）在群里显示为这个成员的出错消息，本轮继续往下走。

**限制**：一个群最多 12 个成员；每次发给成员的群聊上下文默认最多 3 万字，超出时省略最早的消息。同一个目录里的多个 Harness 成员没有 worktree 隔离。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET / POST | `/api/groups` | 群列表 / 创建 `{name, members:[{bot_id, display_name?, role?}], coordinator_bot?, default_bot?, relay_limit?}` |
| GET / PATCH / DELETE | `/api/groups/{id}` | 详情和最近消息 / 改名、协调者、默认 Bot、上限、置顶、归档、已读 / 删除 |
| POST | `/api/groups/{id}/members` | 加成员 |
| PATCH / DELETE | `/api/groups/{id}/members/{bot_id}` | 改显示名和职责 / 移出 |
| GET / POST | `/api/groups/{id}/messages` | 往前翻页 / 发消息（本轮还在进行时返回 409） |
| POST | `/api/groups/{id}/stop` | 结束本轮，停止正在执行的成员 |
| POST | `/api/groups/{id}/continue` | 从暂停处继续 |
| GET | `/api/groups/{id}/events` | SSE：`message.upsert`（新消息或状态、内容变化）、`group.state` |

群消息用统一消息格式，多了 `speaker`（发言 Bot 的显示名和头像色）、`state`（`done` / `running` / `waiting` / `error`）、`mentions`、`member_thread`。

## 9. 转交

把一段对话交给另一个 Bot 接着做，例如方案交给 Codex 实现，再交给 Claude Code 复查。

- **方式**：把来源对话打成“上下文包”，作为目标 Bot 新对话的第一条消息（默认），或发进它已有的一个对话。所有 Bot 都能接收。
- **上下文包**（纯文本，开头是 `【繁星转交】来源 → 目标`）：留言；来源 Bot、对话和工作目录；最近的消息（只带文字，工具步骤记成“用了工具：Bash×3”）；Harness 对话的未提交改动清单；目标 Bot 能看到的共享记忆；写记忆和提议转交的约定。总长默认 2 万字（2000～9 万可调），超出时从最早的消息开始省略。
- **Agent 提议转交**：回复里写一个代码块，繁星读到对话时记录为“待确认的转交”，用户点“转交”“改一下再转”或“忽略”。

  ````
  ```fanxin-handoff
  目标：Bot 名称
  要它做的事
  ```
  ````

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/threads/{tid}/context?bot_id=&note=&include_memory=&include_changes=&max_chars=` | 预览上下文包 |
| POST | `/api/threads/{tid}/handoff` | 转交 `{bot_id, thread_id?, note, title?, include_memory, include_changes, max_chars}` |
| GET | `/api/threads/{tid}/handoffs` | 这个对话转来的、转出的（含待确认） |
| GET | `/api/handoffs?state=proposed` | 所有待确认的转交 |
| POST | `/api/handoffs/{id}/accept` | 接受（可改目标和留言） |
| POST | `/api/handoffs/{id}/dismiss` | 忽略 |

## 10. 共享记忆

**三种范围**

- `user`：关于用户的记忆，所有 Bot 共用一份（偏好、习惯、背景、做过的决定）。
- `bot`：某个 Bot 自己的记忆，只有它能看到。
- `workspace`：同一台机器、同一个目录的项目约定，在这个目录里工作的 Harness Bot 都能看到。

类型：笔记、事实、偏好、决定、转交。可以置顶，置顶的排在前面。Claude Code、Codex 在自己电脑上原有的记忆照常使用，繁星不替代。

**怎么写进来**

- 页面：Bot 名片的“记忆”页，查看、搜索、添加、置顶、删除。
- Agent：回复里写一个代码块，繁星读到对话时保存，作者记为这个 Bot，同一范围内相同内容不重复保存。

  ````
  ```fanxin-memory
  标题：一句话标题（可选）
  范围：全部 / 自己 / 本目录（可选，默认全部）
  类型：偏好（可选）
  要记住的内容
  ```
  ````

**什么时候带给 Bot**：转交时放进上下文包（默认开），群聊里成员第一次被叫到时放进群介绍。默认 4000 字以内，置顶优先，再按更新时间。普通新对话不会自动带上。

**限制**：每人最多 5000 条，单条 8000 字。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET / POST | `/api/memory` | 列表（`q`、`scope`、`bot_id` 过滤） / 添加 |
| GET / PATCH / DELETE | `/api/memory/{id}` | 详情 / 修改、置顶 / 删除 |
| POST | `/api/threads/{tid}/remember` | 把一条消息（`message_id`）或一段文字（`text`）记下来 |

## 11. 机器、API 和额度

### 11.1 机器

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/hapi/setup` | 机器页数据：各台机器、Harness 扫描结果、目录、客户端更新 |
| GET | `/api/hapi/status` | Hub 连接状态 |
| GET / POST | `/api/hapi/devices` | 机器列表 / 登记一台机器（名称、接入权限：`status` / `history` / `execute`） |
| PATCH / DELETE | `/api/hapi/devices/{id}` | 改名 / 删除 |
| GET / POST | `/api/hapi/pair/{code}` | 查看配对请求 / 核对配对码后批准 |
| GET / POST | `/api/hapi/devices/{id}/workspaces` | 授权目录列表 / 添加 |
| DELETE | `/api/hapi/devices/{id}/workspaces/{workspace_id}` | 移除目录 |
| POST | `/api/hapi/devices/{id}/folders/list`、`/folders/make` | 浏览、新建那台机器上的文件夹 |
| POST | `/api/hapi/devices/{id}/agent-actions` | 扫描 Harness、从使用记录找目录、更新客户端等 |
| POST | `/api/hapi/devices/{id}/agent-paths` | 选择 Claude Code / Codex 用哪个程序 |
| GET / POST / DELETE | `/api/admin/local-machine` | 服务器自己当一台机器：状态 / 启用 / 停用 |
| GET | `/install.ps1` | Windows 客户端安装脚本（带这台服务器的地址） |
| GET | `/downloads/fanxin/windows-x64` | Windows 客户端安装包 |

客户端和服务器之间的接口在 `/cli/*` 下（配对、上报扫描结果和订阅额度、获取客户端脚本），只给客户端用。

### 11.2 API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET / POST | `/api/providers` | API 列表 / 添加 |
| PATCH / DELETE | `/api/providers/{id}` | 修改 / 删除 |
| POST | `/api/providers/{id}/test` | 测试 |
| POST | `/api/providers/models` | 从上游获取模型列表 |
| GET | `/api/admin/resource-usage` | 每个 API、每台机器的 Harness 被哪些 Bot 使用 |

### 11.3 额度和用量

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/subscriptions` | 所有订阅（服务器上的和各台电脑上的），格式 `{machine, harness, name, login, plan, note, windows, bots}` |
| GET | `/api/balances` | API 余额 |
| GET | `/api/usage/me` | 调用次数和 Token，按模型 |
| GET | `/api/monitor` | 运行 Gateway 的这台机器的 CPU、内存、磁盘、网络 |

API 余额支持：DeepSeek 官方接口、new-api / one-api、sub2api、Claude Relay Service，以及自定义接口（和这个 API 同一主机，按路径读数字）；也可以选“不查询”。读数缓存 5 分钟，改了地址、Key 或查询方式立即重查。

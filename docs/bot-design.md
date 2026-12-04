# Bot：统一 Chat 和 Agent 的入口（设计稿）

状态：主体已实现，转交和共享记忆已有入口（第 16 节），群聊后端和页面已实现（第 14.4 节） · 2026-12-01

## 1. 目标

- 用户只面对一个入口：**Bot**。日常界面只有“Bot 列表 → 对话”两层，主机、Harness、目录、凭据都在创建 Bot 时选一次。
- Chat（直接调 API）和 Agent（在机器上跑 Harness）合并成同一种对话，前端只认一套接口。
- 现有数据和功能不丢：Chat 历史、Agent 会话、一键导入 Claude Code / Codex 等 Harness 的历史都继续可用。
- 旧的 Chat 页和 Agent 页在新页面功能补齐前继续保留。

不在本期：Chat 改走 ACP（以后只换适配层）、定时任务、多人共享 Bot。Bot 之间转交和共享记忆见第 16 节。

## 2. 概念

### 2.1 Bot 的两种跑法

| 跑法 `runtime` | 需要配置 | 说明 |
|---|---|---|
| `direct` 直接调用 | Provider + 模型 | Gateway 直接请求 API，只聊天。就是现在的 Chat |
| `harness` 在机器上跑 | 机器 + Harness + 凭据 + 目录（可选）+ 是否给工具 | 经 HAPI 在那台机器上开 Harness 会话。不选目录或关掉工具时也可以只聊天 |

“机器”是已配对的 HAPI 主机，可以是个人电脑，也可以是服务器（包括 fanxin 所在的那台）。

凭据 `auth`：

- `subscription`：Harness 自己的登录（Claude Code、Codex、Antigravity）。令牌留在那台机器上，fanxin 只负责发起登录和读取状态。
- `api`：引用 fanxin 里配置的一个 Provider，开会话时把 Key 交给 Harness（见第 6 节）。

不提供 `direct + subscription`：那等于 fanxin 自己保存订阅令牌，已决定放弃。现在服务器上的 Antigravity Chat 迁移为 `harness`：本服务器 + Antigravity + 订阅 + 不给工具。

### 2.2 对话（thread）

对话属于一个 Bot，按来源有两种，前端不区分：

| 来源 | 存储 | thread id |
|---|---|---|
| Chat 会话 | Gateway SQLite `conversations` / `jobs` / `job_events` | `c_<conversation_id>` |
| Harness 会话 | HAPI Hub（Gateway 只有 `session_index` 映射） | `h_<device_id>_<session_id>` |

对话状态只有四种：`idle` 空闲、`running` 执行中、`waiting` 等你确认、`error` 出错；另有 `unread` 标记。导入的历史会话额外带 `readonly: true`。

## 3. 数据结构

新增两张表，放在 Gateway 主库。现有表不改。

```sql
CREATE TABLE bots (
  id TEXT PRIMARY KEY,               -- bot_<随机>
  owner_id INTEGER NOT NULL REFERENCES users(id),
  name TEXT NOT NULL,
  avatar_color TEXT NOT NULL,         -- FanxinUI.avatarColors 之一
  runtime TEXT NOT NULL CHECK (runtime IN ('direct','harness')),
  -- direct
  provider_id TEXT, model TEXT,
  -- harness
  device_id TEXT, harness TEXT, workspace_id TEXT,
  auth_type TEXT CHECK (auth_type IN ('subscription','api')),
  auth_provider_id TEXT,              -- auth_type='api' 时引用的 Provider
  tools INTEGER NOT NULL DEFAULT 1,
  -- 默认值，会话里仍可临时修改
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
  last_read_at INTEGER, pinned INTEGER NOT NULL DEFAULT 0
);
```

`bot_threads` 只记录归属和阅读状态，消息内容仍在原来的地方（Chat 在 SQLite，Harness 在 HAPI），不复制。

实现补充（`gateway/bots.py`）：

- `bots.migration_key`：迁移生成的 Bot 的身份（`provider:<id>`、`server:antigravity`、`harness:<机器>:<引擎>:<目录>`、`unsorted`），`(owner_id, migration_key)` 唯一，保证重复迁移不会多建。
- `bot_threads.title`、`updated_at`：Harness 会话的本地改名和最后活动时间，机器离线时列表仍能排序显示。
- `bot_migrations`：每个用户首次进入时建一次“起步 Bot”（每个可用 Provider、本服务器上的订阅各一个），之后不再重复。
- 本服务器上的 Antigravity / ChatGPT 用 `device_id = 'server'` 表示，对话仍走 Chat jobs（`c_` 线程）。

### 3.1 现有数据自动迁移（一次性、可重入）

- 每个 Provider 生成一个 `direct` Bot（已确认：按 Provider 分）；Antigravity、ChatGPT 订阅各生成一个 `harness`（本服务器）Bot。旧 Chat 会话按它使用的模型挂到对应 Bot。
- 每个“主机 + 引擎 + workspace”组合生成一个 `harness` Bot，`session_index` 里的会话挂过去。
- 对不上的会话挂到每个用户的“未分类”Bot 下，不丢失。
- 迁移在一个事务里完成；已有 `bot_threads` 记录的不再处理。
- 实现为按用户、在读取 Bot 列表时执行（`Bots.sync`），旧页面新建的会话下次也会自动归属。普通用户即使被授权使用某台机器，也只看到自己在这台机器上开的会话；机器主人才会自动归属机器上的全部会话。

## 4. 能力标记

前端只看能力标记，不判断 Bot 是哪一类。标记由配置和 Harness 推出，经接口返回：

| 标记 | direct | harness |
|---|---|---|
| `attachments` | 是 | 是（经主机上传） |
| `host_uploads`（附件传到那台电脑） | 否 | 是 |
| `citations` | 视模型 | 否 |
| `stop` | 是 | 是 |
| `steer`（执行中插话） | 否 | 视 Harness |
| `approvals` | 否 | `tools` 开启时 |
| `git_changes` | 否 | 有目录且主机有执行权限时 |
| `change_model` / `change_effort` / `change_permission` | 模型 / 推理 | 按 Harness 现有白名单 |
| `import_history` | 否 | `HISTORY_AGENTS` 中的 Harness |

## 5. 统一接口

所有接口要求登录，只能访问自己的 Bot。旧接口全部保留。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/bots` | Bot 列表，含能力标记、在线状态、最近对话摘要、待确认数 |
| POST | `/api/bots` | 创建（向导最后一步） |
| PATCH / DELETE | `/api/bots/{id}` | 改名、换头像、改默认值、归档 |
| GET | `/api/bots/{id}/threads` | 对话列表（分页，合并 Chat 和 Harness 两种来源） |
| POST | `/api/bots/{id}/threads` | 新建对话，可带第一条消息 |
| GET | `/api/threads/{tid}` | 对话详情和最近一页消息（统一消息格式） |
| GET | `/api/threads/{tid}/messages?before=` | 往前翻页 |
| POST | `/api/threads/{tid}/messages` | 发消息；执行中且支持 `steer` 时即插话 |
| POST | `/api/threads/{tid}/stop` | 停止 |
| POST | `/api/threads/{tid}/approvals/{aid}` | `allow_once` / `allow_thread` / `deny` |
| PATCH | `/api/threads/{tid}` | 标题、置顶、已读、会话内改模型/推理/权限 |
| GET | `/api/threads/{tid}/events` | SSE，统一事件，支持 `Last-Event-ID` 续传 |
| GET | `/api/events` | SSE，所有 Bot 的状态变化（列表上的小圆点、待确认提醒） |
| POST | `/api/bots/{id}/history/scan`、`/history/import` | 历史导入（第 7 节） |

内部实现：`c_` 线程转给现有的 `jobs` 流程，`h_` 线程转给 `hapi_bridge` 的现有代理和白名单。

## 6. 统一消息与事件

### 6.1 消息

```json
{"id": "…", "role": "user|assistant|system", "created_at": 1764547200000,
 "parts": [
   {"type": "text", "text": "…"},
   {"type": "reasoning", "text": "…"},
   {"type": "tool", "id": "…", "name": "Bash", "input": {}, "output": "…", "status": "ok|error|running"},
   {"type": "approval", "id": "…", "title": "想运行命令", "detail": "npm test", "state": "pending|allowed|denied"},
   {"type": "attachment", "name": "a.png", "url": "…"},
   {"type": "citation", "title": "…", "url": "…"},
   {"type": "changes", "files": 1, "added": 4, "removed": 2}
 ]}
```

### 6.2 事件（SSE）

| 事件 | 含义 | Chat 来源 | Harness 来源 |
|---|---|---|---|
| `thread.state` | 状态变化 | `job.state` | HAPI 会话 active / thinking / 权限请求 |
| `message.start` / `message.done` | 一条消息开始和结束 | job 开始 / `done` | 一轮开始 / 结束 |
| `part.delta` | 追加文字或推理 | `delta` | agent 文本流 |
| `part.replace` | 整段替换 | `replace` | 消息更新 |
| `part.add` | 新增工具步骤、附件、引用、审批 | `message`、`input_image`、引用 | 工具调用、权限请求 |
| `part.update` | 工具结果、审批结果 | — | 工具结果、权限响应 |
| `error` | 出错 | `error` | 失败、主机离线 |

Harness 一侧的映射（`gateway/bot_events.py`，与 `agents.html` 的 `contentBlocks` 规则一致）：

| HAPI 记录 | 统一格式 |
|---|---|
| `role:user`，`{type:'text'}` | 用户消息的 `text` |
| `{type:'output', data:{type:'assistant'}}` 的 `text` / `thinking` / `tool_use` | `text` / `reasoning` / `tool`（`status:running`） |
| `{type:'output', data:{type:'user'}}` 里的 `tool_result` | 更新对应 `tool` 的 `output` 和 `status`（`ok` / `error`） |
| `{type:'codex', data:{type:'message' / 'reasoning' / 'tool-call' / 'tool-call-result'}}` | 同上；`exit_code > 0` 记为 `error` |
| `plan`、`summary`、`error`、未知事件 | `notice` 部件（`kind` 区分） |
| `token_count`、`turn_duration` 等记账事件 | 不显示 |
| `agentState.requests` | `approval` 部件，带 `fingerprint`，审批时由 Gateway 校验 |

- 相邻的 agent 记录合并成一条 assistant 消息（一轮），消息 id 取这一轮第一条记录，保证增长过程中 id 不变。
- 线程状态：有待审批 → `waiting`；`active && thinking` → `running`；否则 `idle`。
- HAPI 的事件流只表示“会话有变化”，Gateway 收到后重新读最新一页，与本连接已发出的内容做差，发出 `message.start`、`part.add`、`part.update`、`part.replace`；从 `running` 变为其他状态时补发 `message.done`。事件 id 是最新记录的 `seq`，断线重连只补发之后的变化。
- Chat 一侧的事件 id 是 `<job id>:<seq>`，只接受属于该对话的 job。新连接只跟随正在执行的 job，已完成的内容在消息列表里。

## 7. 凭据

### 7.1 订阅

沿用现状：Harness 在那台机器上用自己的登录（默认读 `%USERPROFILE%\.claude`、`.codex`，或客户端 `-IsolatedConfig` 的私有目录）。新增：在创建 Bot 的向导里显示登录状态；没登录时触发 Harness 自己的登录流程，把链接或验证码显示在网页上。

### 7.2 API Key：需要改 HAPI 补丁

已查 HAPI 0.35.0 源码（`cli/src/runner/run.ts`）：Runner 开会话时只接受一个 `token`，Codex 写进临时 `CODEX_HOME/auth.json`，Claude 设为 `CLAUDE_CODE_OAUTH_TOKEN`，**没有通用的环境变量透传**。

方案：在 `upstream.patch` 里给 spawn 增加 `env` 字段，Hub 和 Runner 两边都只放行白名单里的变量：

- Claude Code：`ANTHROPIC_API_KEY`、`ANTHROPIC_BASE_URL`、`ANTHROPIC_MODEL`
- Codex：`OPENAI_API_KEY`、`OPENAI_BASE_URL`（或写临时 `CODEX_HOME/config.toml` 的自定义 provider，沿用它现在处理 token 的方式）
- DSH 等其他 Harness：按各自文档逐个加入

安全要求：Key 只在开会话时随请求下发，经 TLS 到主机；主机不落盘（Codex 的临时目录在会话结束时删除）；HAPI 日志和 `redact.cjs` 要遮蔽这些变量；只有具备执行权限的主机能收。

已确认允许把 Key 下发到主机。退路：补丁没完成前，`api` 方式先只支持“Key 已配在那台机器的 Harness 配置里”，fanxin 只记录。

已完成（2026-12-01，HAPI 补丁 2，Hub 版本 `0.35.0+fanxin.2`）：

- Gateway：spawn 的 `env` 只接受上面白名单里的变量名（`hapi_bridge.SPAWN_ENV`），只发给报告 manager protocol 8 的主机，并且 Hub 必须是 `fanxin.2`；否则拒绝（409），不会悄悄忽略 Key 而改用订阅。操作记录只存请求指纹，不存 Key。Gateway 仍接受旧的 `fanxin.1` Hub，只是不能用 API Key。
- 恢复会话：Hub 不保存 Key，所以 API 跑法的 Bot 恢复会话时 Gateway 重新带上 `env`。
- Hub：`SpawnSessionRequestSchema` 和 `ResumeSessionRequestSchema` 增加 `env`（同一白名单），原样转给 Runner，不写数据库。
- Runner：再次校验白名单；只作用于这次启动的子进程；日志只记变量名。Claude Code 直接读 `ANTHROPIC_*`（`ANTHROPIC_BASE_URL` 去掉末尾的 `/v1`），并清空子进程里的订阅令牌。Codex 保留电脑上原有的登录和历史，改用 `-c model_provider="fanxin"` 指向一个读取 `FANXIN_CODEX_API_KEY` 的自定义 provider（`wire_api="responses"`）。
- Windows 客户端的 `Manage-Runner.ps1` 报告 protocol 8；它和打过补丁的 HAPI 程序在同一个安装包里一起更新。
- 上线需要：用新补丁重建并部署服务器 Hub 包和 Windows 客户端包（`Build-ServerPackage.ps1`、`Build-ClientPackage.ps1`），然后在管理页让各台电脑一键更新客户端。

## 8. 历史导入

### 8.1 保持现有三条路径

| Harness | 现有实现 | 保留方式 |
|---|---|---|
| Codex | HAPI 上游的 Codex Desktop 导入路由（`hub/src/web/routes/codexDesktop.ts`）加我们的补丁 | 不动，跟随上游 |
| Claude Code | `deploy/hapi/Agent-History.cjs` 直接读 `projects/*.jsonl` | 不动 |
| Antigravity、DSH、Cursor、OpenCode、Copilot、Kimi、Grok | ACP 标准的 `session/list` + `session/load` 重放 | 不动；这条路不解析任何私有格式，是最省维护的方式 |

Bot 化后的变化只在入口：在 Bot 里点“导入历史”，按这个 Bot 的主机、Harness、目录直接列出可导入的会话；勾选后导入，挂到这个 Bot 下。扫描到的历史如果属于还没有 Bot 的组合，提示“为它创建 Bot”。导入仍是只读快照，规则不变。

### 8.2 缺口和 GitHub 调研

还缺：**Pi**（Gemini CLI 已并入 Antigravity，Antigravity 的历史走 ACP）；另外 Claude Code 的子 Agent（sidechain）和 Codex 的旧格式需要更完整的处理。

调研了可直接复用的开源项目（2026-12-01）：

| 项目 | 语言 / 许可 | 覆盖 | 结论 |
|---|---|---|---|
| [qoop-si/agentparse](https://github.com/qoop-si/agentparse) | Rust · MIT | Claude Code、Codex（三种格式）、OpenCode、Gemini CLI（三种存储） | 统一模型最接近我们的需要，但很新、未发布到 crates.io；作为格式参考 |
| [ndokutovich/ai-code-history-viewer](https://github.com/ndokutovich/ai-code-history-viewer) | TS + Rust（Tauri）· MIT | 7 种以上，含 Cursor、Antigravity、Cline | 桌面应用，不是库；作为格式参考 |
| [Dicklesworthstone/coding_agent_session_search](https://github.com/Dicklesworthstone/coding_agent_session_search) | Rust · 许可未确认 | 号称 30 多种 | 搜索工具，许可未核实，暂不使用 |
| [kvsankar/agent-history](https://github.com/kvsankar/agent-history) | Python 单文件 · MIT | Claude、Codex、Gemini、Pi | 只有 Markdown/HTML 导出；Pi 格式可参考 |
| [glebmish/transcript](https://github.com/glebmish/transcript) | Python · MIT | Claude、Gemini、Codex | 只导出 Markdown |
| [ccusage](https://github.com/ryoppippi/ccusage) | TS · MIT | 20 种来源，只统计用量 | 不解析对话内容；以后做 Agent 用量统计时可参考 |

**结论：不直接引入为依赖。**原因：

1. 现有三条路径已经覆盖主流 Harness，而且 Codex 那条跟着 HAPI 上游维护。
2. 主机客户端跑在 HAPI 的 Bun 运行时里；Rust 库要为 Windows、macOS、Linux 各编一份二进制，安装包变大，构建链变复杂。
3. 候选项目都很新（星数个位到两位数）或者只是应用，接口随时会变。

做法：

- **Pi**：同样先试 ACP；不行再参考 agent-history 的读取逻辑。
- 移植任何 MIT 代码时保留版权声明，并登记到 `THIRD_PARTY_NOTICES.md`。
- 每种格式配一份脱敏的样例会话做测试夹具。

已完成（2026-12-01）。没有引入依赖，读取器都在 `deploy/hapi/Agent-History.cjs`，由主机客户端读本机文件（需要客户端协议 8）：

- **Pi**：读 `~/.pi/agent/sessions/<编码后的目录>/*.jsonl`（也认 `PI_CODING_AGENT_DIR`、`PI_CODING_AGENT_SESSION_DIR` 和 `settings.json` 的 `sessionDir`），按头部的 `cwd` 匹配项目，按 `parentId` 只取最新的分支。格式参考 agent-history。
- **Codex 旧格式**：HAPI 的导入只读以 `session_meta` 开头的 `.jsonl`。Codex 会把 7 天前的记录压缩成 `.jsonl.zst`，早期版本还写过没有外层包装的格式；这两类由主机客户端读取（zstd 用运行时自带的解压）。Bot 的导入对话框先显示 Hub 列出的会话，再追加这些“较早”的会话，一次导入一个。
- **Claude Code 子 Agent**：主记录里的 sidechain 和 `<会话>/subagents/agent-*.jsonl` 都按时间插入，标成“子 Agent 任务 / 子 Agent”，不再丢弃。
- “导入历史”可以选这台机器、这个目录下其他有历史的 Harness（例如还不能建 Bot 的 Pi），导入后作为只读历史放在当前 Bot 下。
- Gemini CLI 已并入 Antigravity：曾经加过的 Gemini CLI 读取器已删除，Antigravity 的历史仍走 ACP。

## 9. 管理页重新设计

管理页不再区分 Chat 和 Agent，只围绕 Bot 的两种资源组织：**API** 和**机器**（机器上的 Harness 及其凭据）。Bot 本身由用户在主界面创建，不放进管理页。

| 标签 | 内容 | 取代 |
|---|---|---|
| API | Provider 列表：名称、协议（OpenAI / Anthropic 兼容等）、地址、Key、模型目录、余额查询方式、状态、被几个 Bot 使用。直接调用和 Harness 用 API 都从这里选 | Chat 配置 |
| 机器 | 已配对的机器（含 fanxin 所在服务器）。每台机器列出扫描到的 Harness：版本、凭据（订阅账号 / 未登录 / 使用某个 API）、被几个 Bot 使用，以及“登录”“扫描 Harness”“管理目录”。添加机器沿用现有配对流程 | Agent 管理 |
| 用户 | 账号、角色、可用资源 | 用户 |
| 用量统计 | fanxin 自己记录的调用次数和 Token，按用户 / 按 Bot / 按模型。以后补上 Harness 会话的统计（TODO 10b） | 用量与额度中的“用量统计” |
| 服务器 | 现有监控（CPU、内存、磁盘、网络和服务状态） | 服务器 |

额度（订阅、API 余额）从管理页移到右侧额度栏（第 10 节）。

第一步已完成：管理标签改为 API / 机器 / 用户 / 用量统计 / 服务器（沿用原来的页面和地址，“管理”入口默认打开 API）；用户编辑框里“可用模型”改为“可用 API”，新增“可用机器”，可细到 Harness 和目录。API、机器两页已重做（2026-12-01，`pwa/resources.html`，只限管理员）。2026-12-04 起管理标签为 机器 / API / 用户 / 用量 / 服务器，“管理”入口默认打开机器页：订阅（各台电脑的智能体和服务器自己的 ChatGPT、Antigravity）都在 `/machines`；`/apis`（原 `/providers`，旧地址已删除）只配置 API；用量页只剩统计：

- **API**：本服务器的订阅（状态、额度窗口、被几个 Bot 使用）和每个 Provider（地址、余额、模型数、协议、余额查询方式、被几个 Bot / 几位用户使用），可以测试、编辑、停用、删除；删除前提示有几个 Bot 在用。编辑框里可以从上游获取模型列表，选余额查询方式。
- **机器**：本服务器和每台已配对的电脑：在线状态、权限、是否支持用 API 启动（客户端协议 8）、最近扫描、授权目录，以及每个 Harness 的版本、登录状态（订阅及套餐和额度 / 自己配置的 API / 未登录，读自 HAPI 的 `agent-quotas`）、被几个 Bot 使用。可以扫描 Harness、刷新登录状态、一键更新客户端、添加机器（安装命令 + 核对配对码，安装脚本打开的 `/machines?pair=…` 直接弹出这一步）、管理目录（手动添加，或从某个 Harness 的使用记录里勾选）、选择 Claude Code / Codex 用哪一个程序、删除机器；离线的机器显示重连用的安装命令。
- 新接口：`GET /api/admin/resource-usage`（各 API、各机器 Harness 被哪些 Bot 使用）。各机器的订阅登录 12-04 起并入 `GET /api/subscriptions`。Provider 新增 `balance_method`、`balance_config`。
- 没登录的 Harness 目前只显示在那台电脑上该运行的命令，还不能从网页触发登录。

### 9.1 用户权限改为按资源授权

现在的权限是 `allowed_model_ids`（Chat 可用模型）加“Agent 只限管理员”。改为：

- `allowed_apis`：可用的 Provider，可再细到模型（沿用现有模型白名单的格式和数据）。
- `allowed_machines`：可用的机器，以及每台机器上可用的 Harness 和目录。
- 用户创建 Bot 时，向导只列出被授权的资源；授权收回后，相关 Bot 显示“不可用”，不删除。
- 管理员不受限制。现有用户迁移：`allowed_model_ids` 原样转为 `allowed_apis`，机器权限默认为空（与现在“Agent 只限管理员”一致）。
- 实现：`allowed_apis` 直接沿用 `users.allowed_model_ids` 列（格式相同，避免两份数据不一致）；新增 `users.allowed_machines`，格式 `{"<机器 id>": {"harnesses": [..] | null, "workspaces": [..] | null}}`，`null` 表示不限。接口 `GET/PUT /api/admin/users/{id}/resources`。

## 10. 额度栏

- **形态**：全局右侧栏，由外壳（`ui/shell.js`）提供，任何页面都能打开。桌面宽 320px，打开后固定在右边、正文变窄；是否打开记在本机。手机上是从右侧滑出的面板。入口是顶栏的“额度”按钮。
- **订阅**：每个订阅账号一张卡片，显示套餐、各个额度窗口（如 5 小时、每周、各模型池）的已用比例和重置时间，以及登录在哪几台机器上。同一账号在多台机器上只显示一次（沿用现在按用量和重置时间去重的规则）。
- **API 余额**：每个 Provider 一行，显示余额；查不到时显示“不支持查询”，Key 失效显示“Key 无效”。查询方式按 TODO 10a：DeepSeek 官方 `GET /user/balance` → new-api / one-api 计费接口 → sub2api / CRS → 都不行则“不支持查询”；可在 API 设置里手动指定方式或填自定义接口模板。Key 只留在 Gateway。
- **刷新**：Gateway 统一缓存，每个来源 5–10 分钟最多查一次；手动刷新不等慢的主机，新读数到了再替换。
- **可见范围**：管理员看到全部；普通用户只看到自己被授权使用的订阅和 API，不显示账号邮箱。
- **已实现的余额查询**（每个 Provider 可选，默认“自动识别”按下面顺序尝试）：
  - DeepSeek 官方 `GET /user/balance`（只在 deepseek.com 上尝试）。
  - new-api / one-api：`/v1/dashboard/billing/subscription` 与 `usage`。
  - sub2api：`GET /v1/usage`，读 `remaining` 和 `unit`（已核对 Wei-Shaw/sub2api 源码 `gateway_handler.go`）。
  - CRS（Claude Relay Service）：`POST /apiStats/api/user-stats` `{apiKey}`，余额 = 总费用上限 − 已用；没有总上限时按每日上限（已核对 `src/routes/apiStats.js`）。
  - 自定义接口：GET 一个地址（必须和这个 API 同一主机，Key 作为 Bearer），按 `data.balance` 这样的路径读数字。
  - 也可以选“不查询”。手动指定的方式查不到时显示“查询失败”，而不是“不支持查询”。
  - 缓存 5 分钟，改了地址、Key 或查询方式立即重查；管理员手动刷新只重查 1 分钟以前的读数。
- **接口**（2026-12-04 统一）：`GET /api/subscriptions` 是唯一的订阅接口。不管背后是服务器上的 ChatGPT、Antigravity，还是各台电脑上的 Claude Code、Codex，都返回同一种格式：`{machine, harness, name, login: signed_in|signed_out|unknown, plan, note, windows, bots}`。订阅在哪儿就由哪儿读：服务器的由服务器自己读，电脑上的由那台电脑的客户端读：Claude Code 由繁星客户端每 5 分钟用 `Claude-Usage.cjs` 读它自己的用量页，报给 `/cli/fanxin/subscriptions`（存在 `subscription_readings`）；其他智能体用 HAPI agent-quotas。服务器把电脑的读数保留 5 分钟，过期后在后台重读；页面打开直接显示上次的读数，管理员 `?refresh=1` 时等新读数。`GET /api/balances` 只给 API 余额。原来的 `/api/quota`、`/api/admin/machines/{id}/logins`、`/api/usage/subscription`、`/api/usage/antigravity`、`claude-usage` 接口和 `claude_usage` 表都已删除。

## 11. 前端

按已确认的草图做新的单页 `/bots`：左侧 Bot 列表（头像状态、待确认小圆点），右侧对话；手机两屏切换。创建 Bot 用向导。只调用第 5 节接口。（当时旧 `/` 和 `/agents` 保留；现已删除，见下文。）

2026-12-01 起导航不再区分 Chat 和 Agent，也不再有单独的 Bot 入口：Bot 页就是首页，其他页面在用户名菜单里。旧地址由外壳转到 Bot 页：`/` → `/bots`，`/?conversation=<id>` → 对应的 `c_` 对话，`/agents?view=workspace&device=…&session=…` → 对应的 `h_` 对话。这些跳转在服务器上完成。

2026-12-01 删掉了旧 Chat 页（`pwa/index.html`，含模型设置和个人中心）和旧 Agent 页（`pwa/agents.html`）：
- `/` → `/bots`（`?conversation=<id>` 转到对应的 `c_` 对话）；`/agents` → `/machines`（保留 `pair`、`device`），`/agents?view=workspace&device=…&session=…` → 对应的 `h_` 对话。旧客户端打印的配对链接 `/agents?pair=…` 因此仍然可用，新的安装流程直接给 `/machines?pair=…`。
- 修改密码改成用户名菜单里的弹窗（外壳 `host.js`），在每个页面都能用。
- 订阅的“新建 Chat 默认模型”随旧 Chat 一起去掉（Bot 自己选模型）；（12-04 起订阅只在机器页显示。）聊天随机状态文案只有旧 Chat 用，已连同接口一起删除。
- 旧 Chat 的 HTTP 接口（`/api/conversations*`、`/api/jobs*`）已删除。直连 Bot 的对话仍存在 conversations / messages / jobs 表里，`bots.py` 直接调用 `create_conversation`、`update_conversation`、`create_job`、`cancel_job` 和 `read_job_events`。“重新生成”“重试”和旧 Agent 模式的分支一并去掉；Gateway 重启时中断的任务标记为失败，提示重新发送。

第一版已完成（`pwa/bots.html`，导航栏“Bot”）：

- Bot 主页：头像、跑法说明、状态标记、对话列表，底部直接输入即新建对话。
- 对话：统一消息渲染（Markdown、思考过程、工具步骤及结果、附件、提示），实时事件流，审批卡片（允许 / 本对话内都允许 / 拒绝），停止，重命名，翻页。只读历史显示提示；可恢复的会话发送时自动恢复。
- 三步向导：跑法 → API 和模型，或机器、Harness、目录、凭据、工具开关 → 名称和头像颜色。
- Bot 设置（名称、颜色、置顶、删除/归档），导入历史对话框（扫描、勾选、导入，异步任务自动轮询）。
- 额度栏已移进外壳（`ui/host.js`）：入口是 Bot 页右上角的按钮（`FanxinUI.toggleQuota()`）；桌面固定在右侧、页面变窄，开关记在本机；手机从右侧滑出。页面可调用 `FanxinUI.toggleQuota()`。打开时每 5 分钟刷新一次。
- 输入框：附件（Chat 对话图片和文件写进消息，与 Chat 页相同；Harness 对话先传到那台机器再随消息发送，可粘贴、拖放）、模型、推理强度、权限模式（Harness 且允许工具时）。新对话按选择的模型和推理强度创建；已有对话改动即时生效。接口：`GET /api/bots/{id}/options`、`GET /api/threads/{tid}/options`、`POST /api/threads/{tid}/upload`。
- 导航：所有页面共用外壳的侧边栏，里面是 Bot 列表（状态、待确认数、未读）、新建按钮和账户菜单（管理、修改密码、退出登录）。左上角的标志打开或收起它：桌面上展开为 280px 列表，收起时是一列 Bot 头像，开关记在本机；手机上是抽屉。点 Bot 打开 `/bots?bot=<id>`，新建打开 `/bots?new=1`。Bot 页本身只有对话区，改动 Bot 后调用 `FanxinUI.botsChanged()` 让侧边栏刷新。额度按钮固定在 Bot 页右上角。
- Antigravity 可以在电脑上建 Bot（2026-12-01）：加入 `hapi_bridge.AGENTS`（会话 ID 字段 `agySessionId`），用它自己的登录；新会话默认“每步确认”（`request-review`），“不运行工具”时用 `plan`；模型列表读 HAPI 的 `agy-models`；审批支持“本对话内都允许”。还不能用 fanxin 的 API 启动。Antigravity 和 DSH 这类 ACP Harness 的消息（文字、思考、工具调用及其进度和结果）现在按普通消息显示，以前会显示成“事件”。
- 文件改动：Harness 对话的标题栏有“文件改动”按钮，列出这台机器上工作目录的未提交改动（分支、领先 / 落后、每个文件的状态和增删行数），点文件看带颜色的 diff；未加入 Git 的新文件只标出来。接口 `GET /api/threads/{tid}/changes`、`GET /api/threads/{tid}/changes/diff?path=&staged=`，经主机读取 `git status --porcelain=v2`、`git diff --numstat` 和单个文件的 diff，只读。
- 表单问题：Claude Code 的 AskUserQuestion 和 Codex 的 request_user_input 在审批卡片里直接回答（单选 / 多选、选项说明、自己填写），回答按 HAPI 的格式发回（Claude 按题目序号，Codex 按题目 id，自填内容写成 `user_note:`）。卡片随事件重绘时保留已选和已填的内容。Gateway 校验回答格式。

## 12. 实施步骤

1. **对照事件格式**：补全第 6.2 节 Harness 一侧映射，写成测试夹具。（已完成）
2. **后端**（已完成，`gateway/bots.py`、`bot_events.py`、`quota.py`，测试 `test_bots.py`）：`bots`、`bot_threads` 表和迁移；`/api/bots`、`/api/threads`；两个适配器（jobs、HAPI）；能力标记；统一 SSE。测试覆盖迁移可重入、权限隔离、两种来源的消息和事件转换。
3. **历史导入接入 Bot**：扫描、导入接口，归属到 Bot。（已完成：Codex 直接列出并导入；其他 Harness 经主机客户端异步执行，`GET /api/bots/{id}/history/{action_id}` 查结果，完成后自动归属）
4. **前端新页面**：列表、对话、审批卡片、向导、头像状态。（第一版已完成，见第 11 节）
4a. **管理页和额度栏**：按资源授权的迁移和接口、新的 API / 机器标签、`/api/quota` 和 API 余额查询、外壳里的额度栏。（已完成）
5. **HAPI 补丁**：spawn 的 `env` 白名单，打开 `harness + api`。（已完成，待重建安装包并部署）
6. **补 Pi 历史导入**。（已完成，见 8.2）
7. 真机验收（手机、已安装的 PWA、真实主机），再把新页面设为默认。

第 2、3 步不依赖第 5 步，可以先上线。

## 13. 已确认（2026-12-01）

1. 旧 Chat 会话按 Provider 分成几个 Bot。
2. 允许在开会话时把 API Key 下发到主机。
3. 管理页按 API / 机器重新组织，额度做成全局右侧栏，按订阅和 API 余额分组。

## 14. 群聊：多个 Bot 协作（2026-12-01 已确认方向；后端第 ①②③ 步已实现，见 14.4）

用户可以拉一个群，把几个 Bot（API 跑法和 Harness 跑法可以混在一起）放进去，一起完成一件事。

### 14.1 调研结论

| 方式 | 代表项目 | 说明 |
|---|---|---|
| @提及驱动 | OpenSwarm、Hivemind、MindRoom、AgentRoom、open-tag | @ 谁谁回答，Agent 之间也能互相 @；OpenSwarm 用每条消息的提及上限防止停不下来 |
| 协调者 | LobeHub 群聊（v2.0）、CrewAI 层级模式、LangGraph supervisor、AutoGen SelectorGroupChat / MagenticOne | 协调者拆任务、派活、并行独立子任务、最后总结 |
| 交接 | LangGraph swarm、AutoGen Swarm | 当前 Agent 自己把控制权交给下一个 |
| 固定流程 | CrewAI sequential、MetaGPT、agtx | 预先排好顺序，产出逐级传递 |
| 编码协作 | Composio Agent Orchestrator、agtx、SwarmGit、Orchestra、Claude Code Agent Teams | 一个任务一个分支一个 worktree 一个会话；Claude Code Agent Teams 用共享任务列表和互发消息 |

### 14.2 已确认的设计

1. **发言方式：@提及 + 可选协调者。** 默认像普通群聊：用户 @ 谁谁回答，不 @ 时由协调者（如果设置了）或群里的默认 Bot 接话。Bot 的回复里 @ 了别的成员就接力给它。群可以指定一个协调者 Bot，负责拆任务、指定成员（独立子任务可并行）、收集结果并总结。
2. **上下文：全部群聊 + 自动摘要。** 每个成员收到完整群聊；超过长度阈值时，较早部分换成摘要（由协调者或群里的一个 API Bot 生成，摘要本身也存进群记录，可查看）。
3. **编码成员：各自独立 worktree，最后由用户确认合并。** 同一个目录里的 Harness 成员各开一个 git worktree 和分支（`fanxin/<群>/<成员>`）；完成后在群里显示每个成员的改动，用户选择合并哪些。需要主机客户端新增“创建 / 删除 worktree”动作和对应的 HAPI spawn 目录授权。
4. **停止规则：每轮最多 N 次接力（默认 10），到了就暂停等用户。** 用户每发一条消息开始新的一轮；Bot 之间的接力次数达到上限就停下，并在群里提示“继续 / 结束”。审批照常：任何成员要运行命令或改文件，都在群里弹出审批卡片。

### 14.3 实现草案

- **数据**：`groups`（id、owner、name、头像、协调者 Bot、默认 Bot、接力上限、摘要阈值）、`group_members`（group、bot、显示名、角色说明）、`group_messages`（发言人：用户或某个 Bot，内容，引用的成员线程和消息）。群聊线程 id `g_<group_id>`，与 `c_`、`h_` 并列，前端照常用统一消息和事件。
- **执行**：轮到某个成员时，把群聊上下文（必要时含摘要）作为一条消息发进它在本群的专属成员线程（Chat 成员走 jobs，Harness 成员走 HAPI 会话），把它的回复写回群记录并解析 @。成员线程归属到对应 Bot，可单独打开查看细节。
- **调度**：Gateway 里的群调度器按“用户消息 → 被 @ 的成员或协调者 → 回复中的 @ → …”推进，记录本轮接力次数；协调者的派活用结构化输出（指定成员和子任务，可多个并行）。
- **界面**：侧边栏里群和 Bot 一起列出（群头像由成员头像拼成）；群里每条回复显示发言 Bot 的头像和名字；输入框支持 @ 补全；成员的审批卡片和改动摘要直接出现在群里。
- **实施顺序**：① 数据、群调度、@提及、API 成员；② 协调者；③ Harness 成员与审批；④ worktree 隔离与合并；⑤ 摘要。

### 14.4 后端实现（2026-12-01，`gateway/groups.py`）

已实现实施顺序里的 ① 数据、调度、@提及、API 成员，② 协调者，③ Harness 成员与审批。④ worktree 隔离和 ⑤ 摘要还没做；页面也还没做。

- **数据**：`groups`（名称、头像、协调者、默认 Bot、接力上限默认 10、单次上下文字数默认 3 万、置顶、归档、已读位置）、`group_members`（显示名、职责说明、成员在本群的专属对话 `thread_id`、它已看到的最后一条群消息 `seen_id`）、`group_rounds`（每条用户消息开一轮：状态、已接力次数、上限、暂停时待接手的成员）、`group_messages`（发言人是用户、某个 Bot 或系统；状态 `done / running / waiting / error`；成员回复时链接到它的专属对话）。
- **成员的专属对话**：每个成员第一次被叫到时，在它自己的 Bot 下开一个普通对话（标题“群聊：群名”），之后一直用它。第一次发群介绍（成员名单和职责、规则、协调者说明、共享记忆）和到目前为止的群消息；以后只发它上次发言后的新消息。工具步骤、审批、文件改动都在专属对话里，群里的回复链接过去；Harness 成员等待审批时，群里那条消息显示 `waiting`。
- **谁发言**：用户 @ 了谁就交给谁（多个同时进行）；没 @ 时交给协调者，其次默认 Bot，再其次第一个成员。回复里 @ 了别的成员就接力过去（`@所有人` 叫除自己外的全部成员）。协调者分派的成员都回复后，协调者再收到一次消息做汇总。
- **接力上限**：Bot 触发的发言次数超过上限就暂停，群里提示；`continue` 从暂停处接着来（重新计数），也可以直接发新消息开始新一轮。`stop` 结束本轮并停止正在执行的成员。Gateway 重启时进行中的一轮记为中断。
- **失败**：成员不可用、任务失败、超时（API 成员 30 分钟，Harness 成员 2 小时）都在群里显示为这个成员的出错消息，本轮继续往下走。
- **记忆**：成员在群里的回复同样会保存它写的 `fanxin-memory`。
- **接口**：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET / POST | `/api/groups` | 群列表（含状态、未读、最后一条、当前一轮） / 创建 `{name, members:[{bot_id, display_name?, role?}], coordinator_bot?, default_bot?, relay_limit?}` |
| GET / PATCH / DELETE | `/api/groups/{id}` | 详情和最近消息 / 改名、协调者、默认 Bot、上限、置顶、归档、已读 / 删除 |
| POST / PATCH / DELETE | `/api/groups/{id}/members[/{bot_id}]` | 加成员 / 改显示名和职责 / 移出 |
| GET / POST | `/api/groups/{id}/messages` | 往前翻页 / 发消息（本轮还在进行时返回 409） |
| POST | `/api/groups/{id}/stop`、`/continue` | 停止 / 从暂停处继续 |
| GET | `/api/groups/{id}/events` | SSE：`message.upsert`（新消息或状态、内容变化）、`group.state`（`idle / running / waiting` 和当前一轮） |

群消息用统一消息格式（第 6 节），多了 `speaker`（发言 Bot 的显示名和头像色）、`state`、`mentions`、`member_thread`。

还没做：worktree 隔离；长历史用模型摘要（现在按字数省略最早的消息）；协调者用结构化输出派活（现在靠 @）；后台没人打开时成员写的转交提议要等读到对话才记录。

## 15. 服务器：任何机器都能当服务器，服务器自己也能跑 Agent（2026-12-01 已确认；第 1 步已完成）

### 15.1 概念

- **服务器**：装了繁星（Gateway + HAPI Hub）的那台机器。可以是 VPS，也可以是自己的电脑（用手机经 Tailscale / Cloudflare Tunnel 访问）。
- **本服务器的 Agent**：服务器自己也是一台机器，不用配对码就能接入，跑 Claude Code、Codex 等 Harness，和其他已配对的电脑一样建 Bot。原来“本服务器”只提供 ChatGPT / Antigravity 订阅聊天，这部分保留。
- **其他机器**：仍按配对码接入。Windows 之外加 Linux（`curl … | bash`），macOS 以后再做。

### 15.2 运行身份（参考 HAPI、OpenHands、Anthropic 的做法）

同类项目的规律：装在自己电脑上就用本人身份（HAPI、Claude Code 远程都是这样，Agent 直接用你的登录和代码）；装在共用服务器上就用单独的低权限用户或容器（OpenHands 默认 Docker；Anthropic 建议不要用 root 跑 Claude Code）。繁星提供两种：

| 方式 | 适合 | 做法 |
|---|---|---|
| 和繁星同一个用户 | 自己的电脑 | Gateway 直接启动并看管客户端进程；Agent 用这台电脑现有的登录和配置 |
| 单独的系统用户 | VPS（Linux 默认） | Gateway 生成凭据文件和 systemd 服务文件，管理员照页面上的几条命令装好；Agent 读不到繁星的数据目录和配置 |

Docker 隔离以后视需要再加。

### 15.3 跨平台客户端核心

现在的 Windows 客户端是约 660 行 PowerShell（Start-Runner / Manage-Runner / Scan-Agents / Find-AgentWorkspaces）。改写成一个 JavaScript 文件 `deploy/hapi/fanxin-client.cjs`，用 HAPI 程序自带的 Bun 运行时执行（`BUN_BE_BUN=1`），在 Windows、Linux、macOS 上都能跑：

- 启动 HAPI Runner：编译版客户端直接运行 `hapi`；服务器上没有编译版，就用 HAPI 运行时跑源码（`<hapi> --cwd <源码> cli/src/index.ts runner start-sync`，HAPI 启动会话时也按这种方式调用自己）。
- 管理循环：和 Manage-Runner 相同的协议（管理协议 8）：扫描 Harness、从使用记录找目录、读取 / 导入历史、Claude 额度、目录或程序路径变了就在空闲时重启 Runner。
- 连接地址必须是 HTTPS；只有本机回环地址（127.0.0.1 / ::1 / localhost）允许 HTTP，供服务器自己用。

第 1 步用它实现“本服务器的 Agent”；第 2 步给 Linux 机器加安装脚本和配对，复用同一份代码；Windows 客户端以后也可以换成它。

### 15.4 接口与数据

- `devices.local = 1` 标记本服务器的设备（每个繁星最多一台），名称默认“本服务器”。
- `GET /api/admin/local-machine`：是否已启用、运行方式、进程状态、连接状态、单独用户方式的安装命令。
- `POST /api/admin/local-machine {mode}`：启用（创建设备与凭据，写入 `DATA/local-agent/enrollment.json`，权限仅本用户可读）；同一用户方式立即启动客户端。
- `DELETE /api/admin/local-machine`：停用（停止进程，删除设备，和删除机器相同）。
- Gateway 启动时，若已启用同一用户方式，自动拉起客户端；进程退出后按退避重启。
- 运行环境：`FANXIN_LOCAL_HAPI`（HAPI 程序）、`FANXIN_LOCAL_HAPI_SOURCE`（源码目录，可选）、`FANXIN_LOCAL_URL`（客户端连 Gateway 用的回环地址，默认 `http://127.0.0.1:8080`）。
- 路径校验从“只认 Windows 盘符路径”改为同时接受 POSIX 绝对路径（目录、程序路径、目录候选）。

### 15.5 页面

- 机器页“本服务器”卡片：未启用时显示“在这台服务器上运行 Agent”，选运行方式后启用；启用后和其他机器一样显示 Harness、登录状态、目录、扫描，订阅仍列在同一张卡片里。
- 新建 Bot 时，本服务器的 Agent 以“本服务器”出现；订阅聊天那一项改名“本服务器 · 订阅”。

### 15.6 实施顺序

1. 本服务器的 Agent（本节；含跨平台客户端核心）。
2. Linux 客户端：`install.sh`、配对、systemd 用户服务，复用 `fanxin-client.cjs`。
3. 单机安装：在自己电脑上一键装好整套繁星，首次启动设置管理员，给出手机访问指引。

### 15.7 第 1 步完成情况（2026-12-01）

已实现并在 Windows 上做了端到端验证：本机 Hub（源码运行）+ 预览 Gateway + 页面上启用“本服务器的 Agent” → 客户端连上、扫描出 Codex / Claude Code / DSH → 加目录并自动生效 → 建 Codex Bot 并启动会话 → 读取 Git 状态 → 停用后不留进程。

实施中发现并已处理的问题：

- **长连接超时**：客户端直连 uvicorn 时，HAPI 会在空闲 5 秒以上后复用连接，而 uvicorn 默认 5 秒就关闭空闲连接，会话注册会被重置（ECONNRESET）。要么启动 Gateway 时加 `--timeout-keep-alive 75`，要么把 `FANXIN_LOCAL_URL` 设为繁星的 HTTPS 地址（经 Caddy）。`FANXIN_LOCAL_URL` 因此也接受 HTTPS 地址。
- **源码方式启动会话慢**：Bun 每次启动都现场编译，会话从拉起到回报约 35 秒，超过 HAPI Runner 的等待时间，返回“启动未确认”。Gateway 现在会继续等它回报（最多 90 秒）再照常建好对话；等待期间刷新 Bot 列表，也会把这个会话归到发起它的 Bot，而不是自动新建一个 Bot（普通启动也有这个竞态）。
- **目录按 Harness 授权**：旧 Agent 页留下的 `agent_workspaces` 让新机器页添加的目录哪个 Harness 都用不了。现在机器页添加（手动或从使用记录找）的目录对这台机器上所有 Harness 授权；旧数据不变。
- **每次启用用独立的私有目录**：HAPI 的机器身份和已应用目录记在私有目录里，停用后再启用若沿用旧目录，新设备的目录永远不会生效。私有目录按设备 ID 命名，停用时删除。
- **停用时结束会话**：停掉 Runner 不会结束它启动的会话（重启 Runner 应用目录时需要这样），停用本服务器时连同会话一起结束。
- **上一个 Gateway 留下的客户端**：Gateway 被强行结束时客户端可能留着，新 Gateway 启动时先请它正常退出再接手。

还没在 Linux / VPS 上实测：单独用户方式（systemd 服务）、VPS 上 HAPI 源码目录里 CLI 依赖是否齐全。2026-12-01 决定：Agent 目前只部署在 Windows 上，第 2 步（Linux 客户端）和 Linux 上的验证以后再说；第 3 步单机安装先做 Windows。

## 16. Bot 之间转交、上下文传递和共享记忆（2026-12-01 已实现入口，细节待定）

目标：用户在一个 Bot 里谈好的事，能交给另一个 Bot 接着做（API Bot 出方案 → Codex 改代码 → Claude Code 复查），对方拿到足够的上下文；用户的偏好、决定和项目约定所有 Bot 都能看到。群聊（第 14 节）以后建在这套机制上。

### 16.1 转交（`gateway/handoff.py`）

- **方式**：把来源对话打成一个“上下文包”，作为目标 Bot 新对话的第一条消息（默认），或发进目标 Bot 已有的一个对话（交回原对话也是这样）。所有 Bot 都能接收，不论 API 还是哪台机器上的 Harness。
- **上下文包**（纯文本，开头是 `【繁星转交】来源 → 目标`）：留言；来源 Bot、对话和工作目录（同一台机器同一个目录时告诉对方可以直接看文件，否则说明看不到）；最近的消息（只带文字，工具步骤记成“用了工具：Bash×3”，单条超过 4000 字保留首尾）；Harness 对话的未提交改动清单；目标 Bot 能看到的共享记忆；写记忆和提议转交的约定，以及可以转交的 Bot 名单。总长默认 2 万字（2000～9 万可调），超出时从最早的消息开始省略。
- **Agent 提议转交**：回复里写一个代码块即可，繁星读到对话时记录为“待确认的转交”，用户在对话里点“转交”“改一下再转”或“忽略”。目标名字对不上时由用户选 Bot。还没有自动接力，接力上限等群聊时一起做（第 14.2 节第 4 条）。

  ````
  ```fanxin-handoff
  目标：Bot 名称
  要它做的事
  ```
  ````
- **数据**：`handoffs`（状态 `proposed / running / done / dismissed`，来源和目标的对话与 Bot、留言、提议者、来源消息、内容哈希防重复）。
- **接口**：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/threads/{tid}/context?bot_id=&note=&include_memory=&include_changes=&max_chars=` | 预览上下文包 |
| POST | `/api/threads/{tid}/handoff` | `{bot_id, thread_id?, note, title?, include_memory, include_changes, max_chars}` 转交 |
| GET | `/api/threads/{tid}/handoffs` | 这个对话转来的、转出的（含待确认） |
| GET | `/api/handoffs?state=proposed` | 所有待确认的转交 |
| POST | `/api/handoffs/{id}/accept`、`/dismiss` | 接受（可改目标和留言）、忽略 |

### 16.2 共享记忆（`gateway/memory.py`）

- **两种记忆**（2026-12-01 明确）：`user` 是**关于用户的记忆，所有 Bot 共用一份**（偏好、习惯、背景、做过的决定），一个 Bot 知道了，其他 Bot 也都知道；`bot` 是**每个 Bot 自己的记忆**，只有它自己能看到。另有 `workspace`：同一台机器同一个目录的项目约定，在这个目录里工作的 Harness Bot 都能看到。Claude Code、Codex 等在自己电脑上原有的记忆照常使用，繁星不替代。Bot 收到的记忆分成“关于用户 / 你自己的记忆 / 这个目录的记忆”三段。Agent 写记忆默认记到关于用户的那份，写“范围：自己”记给自己。类型：笔记、事实、偏好、决定、转交。可置顶，置顶的排在前面。
- **入口**：
  - 页面：Bot 名片（点头像打开）的“记忆”页：查看、搜索、添加、置顶、删除。“记到共享记忆”接口（`/api/threads/{tid}/remember`）已有，页面里还没有对应的按钮。
  - Agent：回复里写一个代码块，繁星读到对话时保存（打开对话、对话开着时一轮结束、转交前），作者记为这个 Bot，同一范围内相同内容不重复保存。

    ````
    ```fanxin-memory
    标题：一句话标题（可选）
    范围：全部 / 本 Bot / 本目录（可选，默认全部）
    类型：偏好（可选）
    要记住的内容
    ```
    ````
  - 转交：上下文包里带上目标 Bot 能看到的记忆（默认 4000 字以内，置顶优先，再按更新时间）。
- **接口**：`GET/POST /api/memory`（`q`、`scope`、`bot_id` 过滤）、`GET/PATCH/DELETE /api/memory/{id}`、`GET /api/bots/{id}/memory/context`（这个 Bot 会收到的记忆）、`POST /api/threads/{tid}/remember`（`message_id` 或 `text`）。每个用户最多 5000 条，单条 8000 字。

### 16.3 以后再定的细节

1. 新对话是否自动带上记忆（现在只有转交时带；带的话放在哪里，不想每次都显示在第一条消息里）。
2. Bot 自己写的记忆要不要先经用户确认：Agent 读到的网页或文件可能诱导它写入错误记忆，再带给别的 Bot。现在只标明是哪个 Bot 记的。
3. 检索：现在是按范围、置顶和时间取，关键字用 LIKE 搜索；条目多了以后考虑全文检索或向量检索，按当前任务挑相关的。
4. Harness 读取记忆的方式：除了写在消息里，也可以考虑写到工作目录的约定文件或通过 MCP 提供。
5. 自动接力和接力上限、同目录多个 Harness 的 worktree 隔离（和群聊一起做）。
6. 后台没人打开对话时，Agent 写的记忆和转交提议要等下次读到对话才会记录。

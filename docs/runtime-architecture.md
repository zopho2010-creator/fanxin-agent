# Runtime 架构：一个 Bot，一个接口

Bot 是用户看到的一个对象，背后可以是直接调用的 API、服务器上的订阅，也可以是某台电脑上的 Claude Code、Codex。这篇说明 Gateway 怎么把它们统一成一个接口。代码在 `gateway/drivers.py`、`thread_log.py`、`thread_queue.py`、`acp_driver.py`；Bot 的概念和 HTTP 接口见 [Bot 设计与接口](bot-design.md)。

## 原则

1. **Bot 是档案，不是后端。** 名称、头像、名片、默认设置、记忆，与它怎么运行无关。
2. **Runtime = 适配器 × 通道。** 适配器决定怎么和智能体说话（直接调 API、ACP、Claude 原生、Codex 原生）；通道决定它在哪、怎么连过去（Gateway 本机进程、经客户端转发）。两个轴独立。
3. **上层只认一个接口。** 群聊、转交、记忆、通知不知道 Bot 背后是什么。
4. **能力靠声明，不靠分叉。** 驱动用 `capabilities` 说明自己能做什么，做不到的功能在界面上置灰；与后端无关的功能（排队、已读、群聊、转交）在驱动之上做一次，所有 Bot 都有。
5. **Hub 是外部后端。** Hub 是 HAPI 自带的组件（上游 `tiann/hapi`，繁星打了一个小补丁），协议不由繁星决定。繁星对上只有自己的接口，Hub 经 `hapi_bridge.py` 和 `bot_events.py` 翻译进来；上游升级只影响翻译层。

```
Bot（名片、默认设置、记忆）
  └─ 绑定 Runtime = 适配器 + 通道 + 凭据 + 模型
Thread（会话）
  └─ 驱动接口 ── 统一事件 ── 页面 / 群聊 / 通知 / 转交 / 记忆
        ├─ JobsDriver   适配器：直接 API、服务器上的订阅聊天     通道：Gateway 本机
        ├─ AcpDriver    适配器：ACP（服务器上的 Antigravity）    通道：Gateway 本机
        └─ HubDriver    适配器：Claude Code、Codex 等（经 HAPI）  通道：电脑上的客户端
```

## 驱动接口（`drivers.py`）

每个驱动实现：

| 方法 | 作用 |
|---|---|
| `capabilities(bot, device)` | 能做什么：工具、确认、插队、续接、模型和强度、附件、文件改动 |
| `list_items / detail / messages` | 会话列表、详情、历史 |
| `options` | 可选模型、强度、权限，以及当前值 |
| `events` | 统一事件流（SSE） |
| `create_thread / send / stop / update` | 新建、发送（含排队和插队）、停止、改名改模型 |
| `run_turn` | 让 Bot 完成一轮并返回回复，群聊和转交用 |
| `approve / upload / git_changes / git_diff / queued_action` | 可选能力，不支持时返回统一的错误 |

调用方只用 `bots.driver(kind)` 或 `bots.driver_for_bot(bot)`；`Bots` 的公开方法（`send`、`stop`、`thread_detail`…）内部转给驱动。合同测试在 `test_drivers.py`：接口完整、能力项一致、缺失功能的错误码。

## 统一事件日志（`thread_log.py`）

- 只追加的 `thread_events` 表，每条带原生游标（`native`）和轮次（`turn`）。页面的 SSE 只读这张表，事件编号是 `L<行号>`。
- 各驱动的事件由“泵”写进日志：有人在看某个会话时，每个会话只有一个泵，不管开了几个页面；泵重启时从日志里最后的原生游标接着写，不重发也不漏。记忆、转交的观察者每轮只跑一次。
- 新打开的页面：正在进行的那一轮从日志里重放；Hub 会话先收到最近的状态。
- 日志保留 7 天，每个会话最多 5000 条，启动时清理。
- 会话属于哪个驱动、在那边叫什么，由 `bot_threads` 的 `driver`、`native`、`device_id` 三列决定，编号本身不被解析。直接调用和 Hub 的会话沿用 `c_`、`h_` 编号（发现外部会话时靠它们去重），ACP 会话用 `t_<随机>`。

## 排队（`thread_queue.py`）

- 后端没有原生排队的驱动（直接调用、ACP），回复进行中发来的消息由 Gateway 存进 `thread_queue`，每个会话一个派发任务，空闲后按顺序发出；“插队”把消息挪到最前并停止当前回复。Gateway 重启后继续派发。Hub 会话用它自己的队列。
- 排队中的消息出现在会话详情里（`queued`、`local_id`），撤回和插队走同一组接口。会话详情带上该会话自己的 `capabilities`。
- 群聊的排队在页面里完成。

## 服务器上的 Antigravity（`acp_driver.py`）

- **是否按完整 Harness 运行由部署决定。** 服务器资源够时（比如直接部署在 Windows 电脑上），设置 `FANXIN_SERVER_HARNESSES=antigravity`，服务器上的 Antigravity 新对话走 ACP 驱动。不设置时（默认）只聊天、走 JobsDriver，适合内存小的 VPS：完整 Harness 每个对话要常驻一个智能体会话。
- 启用后，每个会话在智能体进程存活期间保持一个 ACP 会话；文字、思考、工具调用、计划、权限请求实时写进日志，页面显示和 Hub 会话一样的任务卡片和确认框。消息存在 `acp_messages`，会话在 `acp_threads`。
- 工具默认关闭：权限请求一律拒绝，并让它只用文字回答。在名片里打开工具后，每个会话在智能体账号下它自己的文件夹（`<agy home>/threads/<会话>`）里工作，agy 自带沙箱，每个权限请求等用户选“允许 / 这次对话都允许 / 拒绝”。
- 回复进行中的消息由上面的队列处理；插队和停止都先取消当前这一轮（`session/cancel`）。
- 测试：`test_acp_driver.py` 用一个按脚本回应的假 ACP 智能体，覆盖流式写日志、会话复用、工具卡片、确认、排队、停止、群聊取回复。

## 约束

- Agent 客户端目前只有 Windows 版。统一的是接口，不是运行位置。
- HAPI 为 AGPL-3.0，对 Hub 的补丁和版本说明在 `THIRD_PARTY_NOTICES.md` 和 `deploy/hapi/`。

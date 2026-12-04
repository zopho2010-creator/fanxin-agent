# Runtime 架构：一个 Bot，一个接口

状态：第 1 到第 4 阶段已实现并于 2026-12-02 上线（VPS 不启用 Antigravity Harness），第 5 阶段为计划。代码在 `gateway/drivers.py`、`thread_log.py`、`thread_queue.py`、`acp_driver.py`，Bot 本身的设计在 `docs/bot-design.md`。

## 问题

Bot 是用户看到的一个对象，但后端曾经有两条互不相干的路：

- 聊天任务（`c_` 会话）：直接调 API，或者 Gateway 自己驱动服务器上的订阅（Antigravity 走 ACP，ChatGPT 走订阅）。
- Hub（`h_` 会话）：通过 HAPI Hub 驱动 Windows 上的 Claude Code、Codex。

`bots.py`、`groups.py`、`memory.py` 里到处是"如果是 c 就怎样，如果是 h 就怎样"。新功能（排队、插队、确认、通知）要做两遍，排查问题要看两套日志，Antigravity 明明是个 Harness 却被当成聊天模型，没有工具和确认。

## 原则

1. **Bot 是档案，不是后端。** 名称、头像、名片、默认设置、记忆、权限策略，与它怎么运行无关。
2. **Runtime = 适配器 × 通道。** 适配器决定怎么和智能体说话（直接调 API、ACP、Claude 原生、Codex 原生）；通道决定它在哪、怎么连过去（Gateway 本机进程、经 Windows 客户端转发）。两个轴独立。
3. **上层只认一个接口。** 群聊、转交、记忆、通知不知道 Bot 背后是什么。
4. **能力靠声明，不靠分叉。** 驱动用 `capabilities` 说明自己能做什么，做不到的功能在界面上置灰；与后端无关的功能（排队、已读、推送、群聊、转交）在驱动之上做一次，所有 Bot 都有。
5. **Hub 是外部后端。** Hub 是 HAPI 自带的组件（上游 `tiann/hapi`，我们打了补丁），它的协议不是我们定的。繁星对上只有自己的接口，Hub 通过 `hapi_bridge.py` 和 `bot_events.py` 翻译进来。上游升级或以后改走 ACP，影响面只在翻译层。

```
Bot（名片、默认设置、记忆、权限策略）
  └─ 绑定 Runtime = 适配器 + 通道 + 凭据 + 模型
Thread（会话）
  └─ 驱动接口 ── 统一事件 ── 页面 / 群聊 / 通知 / 转交 / 记忆
        ├─ JobsDriver   适配器：直接 API、ChatGPT 订阅（以及旧的 Antigravity 对话）   通道：Gateway 本机
        ├─ AcpDriver    适配器：ACP（Antigravity）                                  通道：Gateway 本机
        └─ HubDriver    适配器：Claude、Codex 原生（经 HAPI）                       通道：Windows 客户端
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
| `approve / upload / git_changes / git_diff / queued_action` | 可选能力，没有就返回与之前相同的错误 |

调用方只用 `bots.driver(kind)` 或 `bots.driver_for_bot(bot)`。Bots 仍保留原有的公开方法（`send`、`stop`、`thread_detail`…），内部只是转给驱动，所以路由、群聊、转交、测试都不用改。

## 已实现

**第 1 阶段：驱动接口**
- `drivers.py`：`Driver` 基类、`JobsDriver`、`HubDriver`、`Ref`。`bots.py` 里的 c/h 分叉全部收进驱动；群聊的 `deliver` 和记忆的“按编号找消息”也只调接口。
- `test_drivers.py`：合同测试（接口完整、能力项一致、缺失功能的错误码）。

**第 2 阶段：统一事件日志、会话登记表**
- `thread_log.py`：只追加的 `thread_events` 表，每条带原生游标（`native`）和轮次（`turn`）。页面的 SSE 只读这张表，事件编号是 `L<行号>`。
- 聊天任务和 Hub 的事件由“泵”写进日志：有人在看某个会话时，每个会话只有一个泵，不管开了几个页面；泵重启时从日志里最后的原生游标接着写，不重发也不漏。记忆、转交的观察者每轮只跑一次。
- 新打开的页面：正在进行的那一轮从日志里重放（聊天任务和 ACP 的回复在结束前没有存在别处）；Hub 会话先收到最近的状态。旧页面带来的旧游标当作新连接处理。
- 日志保留 7 天，每个会话最多 5000 条，启动时清理。
- `bot_threads` 新增 `driver`、`native`、`device_id` 三列，会话属于哪个驱动、在那边叫什么由登记表决定，编号本身不再被解析。已有会话按旧编号补齐登记；聊天任务和 Hub 仍沿用 `c_`、`h_` 编号（发现外部会话要靠它们去重），新的 ACP 会话用 `t_<随机>`。

**第 3 阶段：排队统一**
- `thread_queue.py`：后端没有原生排队的驱动（聊天任务、ACP），回复进行中发来的消息由 Gateway 存进 `thread_queue`，每个会话一个派发任务，空闲后按顺序发出；“插队”把消息挪到最前并停止当前回复。Gateway 重启后继续派发。Hub 仍用它自己的队列。
- 排队中的消息出现在会话详情里（`queued`、`local_id`），取消和插队走同一组接口。会话详情带上该会话自己的 `capabilities`（一个 Bot 的旧对话可能还在旧驱动上）。
- 前端不再在页面里给单个 Bot 的对话排队，全部交给服务器；群聊仍在页面里排队。

**第 4 阶段：Antigravity 成为真正的 Harness**
- **是否启用由部署决定**：Antigravity 本来就是 Harness。繁星的服务端装在资源够的机器上（比如直接部署在 Windows 电脑上）时，设置 `FANXIN_SERVER_HARNESSES=antigravity`，它就按完整的 Harness 运行。不设置时（默认）仍然只聊天、走聊天任务驱动，这是给 1 GB 内存的 VPS 用的降级方式：Harness 每个对话要常驻一个智能体会话，VPS 撑不住。现在线上的 VPS 不设置这一项。
- `acp_driver.py`：启用后，服务器上的 Antigravity 新对话走 ACP 驱动。每个会话在智能体进程存活期间保持一个 ACP 会话；文字、思考、工具调用、计划、权限请求实时写进日志，页面显示和 Hub 会话一样的任务卡片和确认框。消息存在 `acp_messages`，会话在 `acp_threads`。
- 工具默认关闭：权限请求一律拒绝，并告诉它只用文字回答（和以前一样）。在名片里打开工具后，每个会话在智能体账号下它自己的文件夹（`<agy home>/threads/<会话>`）里工作，agy 自带沙箱，每个权限请求等用户在确认框里选“允许 / 这次对话都允许 / 拒绝”。
- 回复进行中的消息由第 3 阶段的队列处理；“插队”和停止都是先取消当前这一轮（`session/cancel`）。
- 旧的 Antigravity 对话留在聊天任务驱动上，照常可读可续。
- 测试：`test_acp_driver.py` 用一个按脚本回应的假 ACP 智能体，覆盖流式写日志、会话复用、工具卡片、确认、排队、停止、群聊取回复。**还没对服务器上真实的 agy 跑过**，部署后要用测试账号实测。

## 计划

**第 5 阶段：通道独立**
- 适配器与通道拆开：同一个 ACP 适配器既能走 Gateway 本机，也能走 Windows 客户端。
- 在 Windows 客户端里试接 Claude Code 和 Codex 的 ACP 适配器；表现不输 Hub 的才切换，Hub 的会话持久化和历史导入继续保留。
- 之后可以考虑把 Hub 消息的镜像也完全放进日志，让聊天任务的回复存成带分段的消息，彻底去掉 `c_`、`h_` 编号格式的特殊地位。

## 约束

- Claude Code 和 Codex 仍只在 Windows 上运行，统一的是接口，不是运行位置。
- HAPI 为 AGPL-3.0，对 Hub 的补丁和版本说明继续放在 `THIRD_PARTY_NOTICES.md` 和 `deploy/hapi/`。
- 每个阶段都要能单独上线、单独回退，并带驱动合同测试。

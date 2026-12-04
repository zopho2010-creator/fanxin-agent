# 繁星 Windows 客户端

适用 Windows x64。HAPI 0.35.0 + Fanxin patch 1；原 HAPI 二进制、源码包及许可证保持不变。

## 连接这台电脑

在目标电脑打开 PowerShell，执行繁星管理页提供的安装命令，例如：

```powershell
irm 'https://<你的繁星地址>/install.ps1' | iex
```

安装器下载固定客户端并验证 SHA-256，安装到当前用户的 `%LOCALAPPDATA%\FanxinAgent`。
在打开的繁星页面登录，核对终端和网页上的短码，确认主机名称与权限。
凭据由发起配对的电脑领取并保存在受限的本地文件中，无须下载、复制 JSON 或向 AI 提供密钥。
配对十分钟过期；重新执行安装入口可重试。

首次接入可选择是否登录后后台运行。选择后台运行时，仅创建当前用户的 `FanxinAgent-<主机ID>` 计划任务；不需要替换系统服务。
Windows 注销、休眠或关机会断开连接；锁屏可以继续，电脑仍需保持唤醒。
遇到组织策略限制时停止并联系管理员，不修改全局执行策略、防火墙或代理。

## Workspace

主机可没有 workspace。连接后，在普通 Agent 侧边栏选择这台电脑，再添加一个具体目录；管理页面不再提供 workspace 操作。
客户端验证目录并在任务空闲时应用白名单；运行任务期间显示等待。
拒绝整个磁盘、学习系统、符号链接或 junction。未生效的目录不可远程执行。
文件目录、原生 Agent 配置和登录都留在执行电脑，不上传到繁星；配置目录的选择见下文「使用本机现有的 Claude 和 Codex 配置」。

## Agent

管理页面分为“主机列表”和“Agent 管理”。前者管理主机接入、状态、接入指南和删除；后者先选择主机，再查看扫描结果表格。
“扫描本机 Agent”要求支持扫描的新版客户端在线，并且主机具有执行权限；有任务时等待空闲。
本轮扫描十种已知 CLI：Codex、Claude Code、Antigravity、DeepSeek Harness、Cursor Agent、OpenCode、GitHub Copilot、Kimi、Grok 和 Pi。
客户端只检查 PATH 和当前用户常见安装目录中的已知文件名，再调用 `--version`；每个版本探测最多等待三秒，超时停止该探测进程。
扫描不遍历项目或全盘，不安装、不登录，不进行 ACP 握手或模型调用。回传程序路径、版本及检测状态，不回传原始命令输出。
扫描失败或主机离线时保留上次成功结果，页面提示其缓存状态；发现程序不代表它已认证或能正常调用模型。
接入类型来自已知程序目录映射。Codex 和 Claude Code 扫描完成后可点击「添加」，由当前主机从本地会话元数据读取近期工作目录。勾选并确认后，所选目录进入待验证状态。确认后可在普通 Agent 侧栏看到已添加的 Agent，目录生效后可新建会话。

目录扫描只回传候选路径。未勾选的路径不会注册为 workspace，扫描不会导入会话或上传项目文件。引擎认证和配置目录见下文「使用本机现有的 Claude 和 Codex 配置」。
DeepSeek Harness（DSH）使用官方 CLI 的 ACP 配置。在要执行任务的 Windows 主机上安装 Node.js 24.9 或更高版本及 `npm install -g @deepseek-ai/dsh@0.2.2-rc.5`，在该主机为 DSH 配置模型凭据。Fanxin 的管理页选择该主机，扫描后点 DeepSeek Harness 的「添加」，勾选已生效的工作目录；尚无目录时可先添加 Agent，再为它添加目录。在 Agent 工作区选择 DSH 和目录即可新建会话，模型列表来自该主机。已有的 DSH 插件按主机上的 ACP profile 加载。参考 [DSH 官方 CLI 文档](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/cli-help.md)。
自定义 ACP 引擎、自动安装、API 配置和账号订阅管理尚未实现，相应前端入口禁用。
Workspace 限制繁星发起任务和浏览目录的项目范围，不构成操作系统沙箱；Agent 自身的工具权限仍由其本机配置决定。

## 历史会话

新建会话对话框里的「历史会话来源」列出这台主机上扫描到、并支持读取历史的 Agent：Codex、Claude Code，以及通过 ACP 接入的 Antigravity、DeepSeek Harness、Cursor、OpenCode、GitHub Copilot、Kimi 和 Grok。选择来源和已授权目录后点「读取历史会话」，主机客户端读取并列出该目录下的会话（标题、更新时间），点「导入历史」把选中的会话以只读快照写入繁星。已导入的会话显示「打开」，导入后在侧栏的对应 Agent 下可见。

- 需要支持历史功能的新版客户端（管理协议 4）；旧客户端只保留 Codex 的原有流程。
- Claude Code 直接读取本机 `projects` 目录下的会话文件；ACP Agent 由客户端临时启动该程序，只调用标准的 `session/list` 和 `session/load` 重放历史，不发起对话，不授予它任何文件或权限请求。
- 只能读取已授权 workspace 内的项目；会话里记录的目录必须在该项目之内，学习系统目录始终拒绝。
- 导入的是不可变快照：同一会话再次导入会直接打开已有记录；本机会话之后又有新内容时，需要重新选择导入，不会自动覆盖。导入后的会话只读，不能发送、中止或接管。
- 列表标题来自会话的第一条用户消息（ACP 为 Agent 自己提供的标题），会回传给繁星；会话内容仅在导入时回传。
- 本机的 ACP Agent 实现未必都支持 `session/list`，不支持时读取会提示失败原因。

## 使用本机现有的 Claude 和 Codex 配置

新配对、具有执行权限的主机默认直接使用它自己（运行客户端的那台电脑）上现有的 Claude Code 和 Codex 配置，每台主机各用各的：登录状态、`settings`、hooks、MCP 和历史会话都沿用，不再另建一套。客户端使用 `CLAUDE_CONFIG_DIR` 和 `CODEX_HOME` 环境变量指定的目录，没有设置时使用 `%USERPROFILE%\.claude` 和 `%USERPROFILE%\.codex`。配对批准页面会说明这一点。

- 由繁星发起的会话会运行你的全局 hooks 和 MCP，会话也会写进你自己的 Claude、Codex 历史目录，和你平时在终端里用的混在一起。繁星的 workspace 和学习系统路径限制仍然生效，但不再靠独立目录隔离 hooks；你全局配置里的 hooks 能做什么，繁星会话就能做什么。
- 需要隔离时，启动客户端加 `-IsolatedConfig`，回到各自独立的私有目录（此时需要在该目录里单独登录，用 `Start-Runner.ps1 -Action LoginClaude` 或 `-Action LoginCodex`）。
- 只想让一台已配对的旧主机使用现有配置时，加 `-UseExistingConfig`（Claude 和 Codex）或 `-UseExistingClaude`（仅 Claude）。主机的引擎配置目录绑定在设备身份上，已经绑定到独立目录的旧主机更换目录会被拒绝（409）；删除该主机后重新配对即可，重新配对的主机默认就使用现有配置。
- 仅历史权限的主机不受影响，仍按原来的 `-CodexHistoryHome`、`-ClaudeHistoryHome` 显式指定目录。
- 其他 ACP Agent 本来就使用它们自己的目录，不由繁星重定向；它们目前只支持读取历史，尚不能由繁星新建会话。

## 状态、停止与移除后台启动

在安装版本目录运行：

```powershell
.\Control-Fanxin.ps1 -Action Status
.\Control-Fanxin.ps1 -Action Stop
.\Control-Fanxin.ps1 -Action Start
.\Control-Fanxin.ps1 -Action Uninstall
```

Stop 请求管理进程正常退出，只停止它自己启动的 Runner 连接进程。
Uninstall 移除本客户端计划任务，保留本地配置和项目文件。
重新运行网页上的安装入口可修复启动或更新安装。安装器校验并复用本机已有文件，仅下载新版中缺少或有变化的文件；初装或完整 ZIP 更小时下载完整包。新版本校验完毕后才进入可启动目录，有运行任务时不自动切换版本。

## 删除

侧边栏删除 workspace 后，繁星不再展示它的会话记录；重新添加目录须重新授权。
删除主机使旧凭据和连接失效并清除繁星关联记录。
这两种操作都不删除电脑上的项目文件、Git 仓库或 Agent 原生记录。
运行任务或待审批请求必须先处理；删除不代替原生任务终止。

## Claude 用量

管理页「用量与额度」里，Claude Code 的「当前会话（5 小时）」和「每周限额」来自这台电脑上的 Claude Code 自己的用量报告（和它的「套餐用量」页面一致）。客户端（管理协议 6）通过 Claude Code 的本地控制接口读取，只读取百分比和重置时间：不发送提示词、不调用模型，不上传账号、令牌或路径。旧版客户端读不到当前会话，更新客户端后即可。

## 更新客户端

新版客户端（管理协议 5）会向服务器报告自己的版本，以及是否以后台任务运行。管理页的主机列表和主机详情里：

- 「客户端已是最新版本」：无需处理。
- 「更新客户端」按钮：这台主机有新版本，并且以后台任务运行。点击后会等所有任务结束，再由主机自己下载新版本、逐个校验 SHA-256、替换并重新连接；设备身份、凭据和工作区授权保持不变。失败时按钮旁会显示原因，日志在 FanxinAgent 安装目录下 private 里的 update 文件夹（update.log）。
- 「请在那台电脑上重新运行安装命令」：旧版客户端（协议低于 5）、没有以后台任务运行的主机，都要手动运行一次安装命令；之后才能一键更新。

更新只接受服务器当前发布的那一个版本，主机会核对版本哈希，不接受任意地址或脚本。

以上是 PowerShell 客户端（`Manage-Runner.ps1`）的更新方式。Node 客户端（`fanxin-client.cjs`）从管理协议 12 起这样更新：

- 客户端报告自己 5 个脚本（`fanxin-client.cjs`、`redact.cjs`、`Agent-History.cjs`、`Claude-Usage.cjs`、`Import-ClaudeHistory.cjs`）的版本，也就是各文件 SHA-256 的哈希。服务器用自己 `deploy/hapi` 里同样的文件算出最新版本，不一样时机器页显示“客户端可更新”。
- 点“更新客户端”后，客户端等所有任务结束，从 `GET /cli/fanxin/client-scripts`（只认这台机器自己的凭据）取文件。每个文件的哈希、整组的版本都对得上，并且每个脚本都能编译通过，才会替换；原来的文件留作 `.old`。
- 替换后客户端停掉 Runner，用同样的参数启动新版本作为自己的子进程，自己只留着转交退出码。计划任务结束一次运行时会结束它的所有进程，所以不能另起一个进程再退出。下次登录时又是一层。
- 协议 9–11 的 Node 客户端还不会自己更新，要在那台电脑上手动更新一次。

旧版手动维护仍可使用 `Start-Runner.ps1` 的 Doctor、Stop、LoginCodex、LoginClaude 和只读导入入口。
不要把 enrollment.json、private、数据库或日志放进仓库，也不要将它们粘贴给 AI。

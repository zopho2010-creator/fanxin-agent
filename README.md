<div align="center">

# 繁星 Fanxin

**散落的 Agent，汇成一片繁星。**
Claude Code、Codex 像星星一样散落在你的各台电脑上。繁星把它们聚到一起：同一个群里 `@` 一声就开工，做完顺手交给下一位。
轻巧的 PWA，打开即用；自己部署，随心定制。

**简体中文** · [English](README.en.md)

![License](https://img.shields.io/badge/license-MIT-blue)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Platform](https://img.shields.io/badge/agent%20client-Windows-lightgrey)

[功能介绍](https://zopho2010-creator.github.io/fanxin-agent/intro/) ·
[部署指南](https://zopho2010-creator.github.io/fanxin-agent/intro/setup.html) ·
[功能详解](docs/features.md) ·
[客户端安装包](https://github.com/zopho2010-creator/fanxin-agent/releases)

<img src="docs/images/chat.png" alt="繁星的 Bot 对话界面" width="900">

</div>

## 特色

- **群聊协作**：`@` 谁，谁就开工；几个 Agent 并行干活，还会互相点名接力，协调者最后收尾。
- **转交**：Codex 写完，交给 Claude Code 复查。留言、最近的消息、未提交的改动和共享记忆，一并带过去。
- **跨机器、跨 Harness**：每个 Bot 绑定一台电脑、一种 Harness、一个目录。代码和原生配置留在原地，不上传。
- **轻巧的 PWA**：不用装 App，浏览器打开就行；放到手机主屏幕，出门在外也能看进度、批准命令。
- **自己部署，随心定制**：Python 加 SQLite，Windows 上一条命令装好；MIT 许可，想怎么改就怎么改。
- **快捷登录订阅**：Claude Code、Codex、Antigravity 的订阅在页面里点一下就能登录，不用回命令行；令牌留在那台电脑上。
- **随心配 API**：填上地址和 Key 就能用，一键测试、查余额；DeepSeek 这类提供商自动换上 Anthropic 兼容地址，Claude Code 直接能接。同一个 Harness，订阅和 API 可以并用。
- **过程看得见**：工具调用和思考收进一张任务卡片，点开才展开，不打扰阅读。
- **共享记忆**：偏好和决定只说一次，转交和群聊时带给 Bot。
- **接上旧会话**：电脑上各个 Harness 以前的会话，导入到 Bot 下；能恢复的会话，发消息就接着聊。

各项功能的细节，包括现在能做和还没做的，见[功能详解](docs/features.md)。

## 支持的 Harness

| Harness | 作为 Bot 运行 | 页面里登录订阅 | 用你配置的 API | 导入旧会话 |
| --- | :---: | :---: | :---: | :---: |
| Claude Code | ✓ | ✓ | ✓ | ✓ |
| Codex | ✓ | ✓ | ✓ | ✓ |
| Antigravity | ✓ | ✓ | | ✓ |
| DeepSeek Harness | ✓ | | | ✓ |
| Cursor、OpenCode、GitHub Copilot、Kimi、Grok Build、Pi | 能识别，暂不能运行 | | | ✓ |

客户端会扫描电脑上装了哪些 Harness。识别到程序，不代表它已经登录、能调用模型。

## 看它怎么干活

下面是演示动画：界面按繁星的真实页面重画，用的是示例数据。[功能介绍页](https://zopho2010-creator.github.io/fanxin-agent/intro/#demo)里有清晰的视频版。

**订阅和 API 一起干活**：同一个 Claude Code，一个用订阅登录想方案，一个用 API 批量改代码，放在一个群里。

<img src="docs/videos/subscription-api.gif" alt="群聊里订阅登录的 Claude Code 定方案，API 版 Claude Code 按方案改代码" width="900">

**Claude Code 做前端，Codex 做后端**：`@` 点名，两个 Agent 在各自的目录里同时干活，还能互相 `@` 对接口。

<img src="docs/videos/frontend-backend.gif" alt="群聊里 Claude Code 和 Codex 并行开工并互相接力" width="900">

**转交**：方案交给 Codex 实现，再交给 Claude Code 复查；留言、最近的消息、未提交的改动和共享记忆一起带过去。

<img src="docs/videos/handoff.gif" alt="把方案对话转交给 Codex 实现，再转交给 Claude Code 复查" width="900">

**用手机远程干活**：在手机上发消息、批准命令，改代码和跑测试都在家里那台电脑上。

<img src="docs/videos/phone.gif" alt="手机上发消息并批准命令，家里的电脑改代码、跑测试" width="900">

## 快速开始

需要 Python 3.11 或更高版本。

```bash
git clone https://github.com/zopho2010-creator/fanxin-agent.git
cd fanxin-agent/gateway
pip install -r requirements.txt

export FANXIN_ADMIN_PASSWORD='换成你自己的密码'   # Windows PowerShell：$env:FANXIN_ADMIN_PASSWORD='...'
uvicorn app:app --host 127.0.0.1 --port 8000
```

打开 <http://127.0.0.1:8000>，输入密码。不设 `FANXIN_ADMIN_PASSWORD` 也可以：第一次启动会生成随机密码，保存在数据目录的 `admin-password.txt`，启动日志里会告诉你位置。

然后：

1. 在“API”页添加一个 API 地址和 Key，点“测试”。
2. 点“新建 Bot”，选“直接调用 API”，起个名字，发第一条消息。
3. 想让 Agent 在电脑上干活，需要 HAPI Hub 和客户端，见下面的部署方式。

**Windows 一条命令装好 Gateway 和 Hub**（需要 Git 和 Python 3.11+）：

```powershell
powershell -ExecutionPolicy Bypass -File deploy\server\Install-FanxinServer.ps1
```

默认只在本机访问。加 `-Tailscale` 发布到你的 tailnet，或 `-PublicUrl https://你的域名` 配合自己的反向代理或隧道；先加 `-Plan` 可以只看要做什么、不动系统。

## 截图

下面的截图用的是演示数据。

<table>
  <tr>
    <td width="50%"><img src="docs/images/group.png" alt="群聊"><br><sub><b>群聊</b>：<code>@</code> 点名，成员各自回复，还能接着 <code>@</code> 别人</sub></td>
    <td width="50%"><img src="docs/images/new-bot.png" alt="新建 Bot"><br><sub><b>新建 Bot</b>：直接调用 API，或在机器上运行 Agent</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/images/memory-card.png" alt="共享记忆"><br><sub><b>共享记忆</b>：在 Bot 名片里查看、添加、置顶</sub></td>
    <td width="50%"><img src="docs/images/apis.png" alt="API 管理"><br><sub><b>API</b>：添加自己的地址和 Key，测试、查余额</sub></td>
  </tr>
</table>

## 它是怎么工作的

```
浏览器 / 手机 ──HTTPS──▶ Gateway（Python / FastAPI）──▶ HAPI Hub ◀── 你的电脑上的客户端
                          │                                         └─ Claude Code / Codex / …
                          └─ 直接调用你配置的 API
```

- **Gateway**：登录、Bot、对话索引、共享记忆、API 配置，数据在 SQLite 里，默认放在仓库根目录的 `data/`。
- **HAPI Hub**：连接各台电脑的中转，用的是 [HAPI](https://github.com/tiann/hapi) 0.35.0 加一个很小的补丁（`deploy/hapi/upstream.patch`）。
- **客户端**：装在你要用来跑 Agent 的 Windows 电脑上，发现本机的 Agent，经配对后接入。

项目文件、Agent 的配置和订阅登录状态留在执行任务的电脑上；繁星服务保存 Bot、对话索引和共享记忆。使用 API 的 Bot 会把对话内容发给你配置的 API 服务商。

## 部署方式

不一定要 Tailscale，选一种让你的设备能访问到服务的就行：

| 方式 | 适合 | 说明 |
| --- | --- | --- |
| 只在本机 | 先试一试 | 只有这台电脑能打开。 |
| Tailscale | 自己的几台设备 | 把服务发布到 tailnet，自带 HTTPS 证书。 |
| VPS + 域名 + 反向代理 | 随处访问 | Caddy / Nginx 终止 HTTPS，把请求转给 Gateway。 |
| 隧道（Cloudflare Tunnel 等） | 家里有电脑、没有公网 IP | 把本机服务暴露成一个 HTTPS 地址。 |

手机和“其他电脑接入”需要一个它们能打开的 **HTTPS** 地址。每种方式的步骤，包括 Linux VPS 的 systemd 单元和 Caddy 配置，见[部署指南](https://zopho2010-creator.github.io/fanxin-agent/intro/setup.html)；环境变量见[配置](docs/configuration.md)。

要让其他电脑接入，还需要 Windows 客户端安装包，它比较大，在 [Releases 页](https://github.com/zopho2010-creator/fanxin-agent/releases)下载，用法见[配置](docs/configuration.md#客户端安装包)。

## 目前的限制

- Agent 客户端只有 Windows 版。Linux 和 macOS 的电脑可以作为服务器，也可以只用“直接调用 API”的 Bot。
- 共享记忆目前只在转交和群聊时带给 Bot，**普通新对话不会自动带上**。
- 同一个目录里有多个 Agent 成员的群，还没有 git worktree 隔离，别让它们同时改同一个目录。
- 没有网页推送：页面开着时 Agent 等你确认会弹出提醒，页面关着不会。

完整的“已经有 / 还没有”清单见[功能详解](docs/features.md)。

## 常见问题

**只有我一个人能用吗？** 是的，一个账号、一个密码。需要多人使用请各自部署实例。

**我的代码和密钥会被上传吗？** 项目文件、Agent 配置和订阅登录状态留在执行任务的电脑上。用 API 的 Bot 会把对话内容发给你配置的 API 服务商；配置给 Agent 的 Key 只在开会话时临时交给它，不在日志里记录。

**配对命令跑不起来？** 先确认是 Windows x64 和当前用户的 PowerShell。遇到组织策略或杀毒软件拦截时，请停下来联系管理员，不要修改系统的执行策略或防火墙。配对十分钟过期，重新运行命令即可重试。

**机器显示离线？** 客户端只在电脑唤醒、已登录且在运行时在线。Windows 注销、休眠或关机会断开连接，锁屏不影响。

**支持哪些 Agent？** 能作为 Bot 运行的是 Claude Code、Codex、Antigravity、DeepSeek Harness；Cursor、OpenCode、GitHub Copilot、Kimi、Grok Build、Pi 能识别、能读取旧会话，暂不能运行。详见上面的[支持的 Harness](#支持的-harness)。

## 文档

- [功能介绍](https://zopho2010-creator.github.io/fanxin-agent/intro/)和[部署指南](https://zopho2010-creator.github.io/fanxin-agent/intro/setup.html)（GitHub Pages）
- [功能详解](docs/features.md) · [配置](docs/configuration.md) · [开发](docs/development.md)
- [Bot 设计与接口](docs/bot-design.md) · [运行时架构](docs/runtime-architecture.md) · [新用户上手流程](docs/onboarding.md)

## 许可证

本项目按 [MIT 许可证](LICENSE)发布。

`deploy/hapi/upstream.patch` 是对 [HAPI](https://github.com/tiann/hapi)（AGPL-3.0）的补丁，按 HAPI 的许可证（AGPL-3.0）提供；安装脚本在运行时从上游下载 HAPI，仓库里不含它的源码。第三方组件的许可见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 致谢

繁星的 Agent 接入建立在 [HAPI](https://github.com/tiann/hapi) 之上，感谢原项目。

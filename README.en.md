<div align="center">

# Fanxin 繁星

**Scattered agents, gathered into one starry sky.**
Claude Code and Codex are scattered across your machines like stars. Fanxin brings them together: `@` one in a group chat and it gets to work, then hands off to the next when it's done.
A lightweight PWA that opens anywhere. Self-hosted, and yours to customize.

[简体中文](README.md) · **English**

![License](https://img.shields.io/badge/license-MIT-blue)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Platform](https://img.shields.io/badge/agent%20client-Windows-lightgrey)

[Overview](https://zopho2010-creator.github.io/fanxin-agent/intro/) ·
[Deployment guide](https://zopho2010-creator.github.io/fanxin-agent/intro/setup.html) ·
[Feature details](docs/features.md) ·
[Client package](https://github.com/zopho2010-creator/fanxin-agent/releases)

<img src="docs/images/chat.png" alt="Fanxin Bot chat view" width="900">

</div>

> The interface and the documentation are in Chinese for now. This page is an English overview; the linked docs are in Chinese.

## Highlights

- **Group chat for agents**: `@` an agent and it starts. Several agents work in parallel, `@` each other to pass work along, and an optional coordinator wraps up.
- **Handoff**: Codex writes it, Claude Code reviews it. Your note, the recent messages, uncommitted changes and shared memory travel with the handoff.
- **Across machines and Harnesses**: each Bot is bound to one machine, one Harness and one folder. Code and native configuration stay where they are and are never uploaded.
- **A lightweight PWA**: no app to install, just open it in a browser. Add it to your phone's home screen to follow progress and approve commands while you're out.
- **Self-hosted, easy to customize**: Python plus SQLite, one command to install on Windows. MIT-licensed, so change whatever you like.
- **One-click subscription login**: sign in to your Claude Code, Codex or Antigravity subscription from the web page, no terminal needed. Tokens stay on that machine.
- **Bring your own API**: add a base URL and key, test it and check the balance in one click. Providers such as DeepSeek get their Anthropic-compatible endpoint automatically, so Claude Code can use them right away. The same Harness can run on a subscription and on an API side by side.
- **See what the agent is doing**: tool calls and reasoning fold into one task card that expands on click.
- **Shared memory**: state a preference or decision once; it is passed to Bots on handoff and in group chats.
- **Pick up old sessions**: import past sessions from each Harness on your machine into a Bot; resumable sessions continue when you send a message.

## Supported Harnesses

| Harness | Runs as a Bot | Subscription login in the page | Uses your API | Import past sessions |
| --- | :---: | :---: | :---: | :---: |
| Claude Code | ✓ | ✓ | ✓ | ✓ |
| Codex | ✓ | ✓ | ✓ | ✓ |
| Antigravity | ✓ | ✓ | | ✓ |
| DeepSeek Harness | ✓ | | | ✓ |
| Cursor, OpenCode, GitHub Copilot, Kimi, Grok Build, Pi | Detected, can't run yet | | | ✓ |

The client scans each machine for installed Harnesses. Detecting a program doesn't mean it's signed in or able to call a model.

## See it at work

These are demo animations: the interface is redrawn from Fanxin's real pages, with sample data. Sharper video versions are on the [overview page](https://zopho2010-creator.github.io/fanxin-agent/intro/#demo).

**Subscription and API, working together**: two Claude Code Bots in one group. One signed in with a subscription drafts the plan; one on an API makes the bulk edits.

<img src="docs/videos/subscription-api.gif" alt="A subscription Claude Code drafts the plan and an API Claude Code implements it in a group chat" width="900">

**Claude Code on the frontend, Codex on the backend**: one `@` message starts both, each in its own folder, and they `@` each other to agree on the interface.

<img src="docs/videos/frontend-backend.gif" alt="Claude Code and Codex working in parallel in a group chat and passing work to each other" width="900">

**Handoff**: a plan goes to Codex to implement, then to Claude Code to review, with the note, recent messages, uncommitted changes and shared memory carried along.

<img src="docs/videos/handoff.gif" alt="Handing a plan to Codex to implement, then to Claude Code to review" width="900">

**Work from your phone**: send a message and approve commands from your phone; the code changes and tests run on the computer at home.

<img src="docs/videos/phone.gif" alt="Sending a message and approving a command on the phone while the home computer edits code and runs tests" width="900">

## Quick start

Requires Python 3.11 or later.

```bash
git clone https://github.com/zopho2010-creator/fanxin-agent.git
cd fanxin-agent/gateway
pip install -r requirements.txt

export FANXIN_ADMIN_PASSWORD='choose-your-own-password'   # Windows PowerShell: $env:FANXIN_ADMIN_PASSWORD='...'
uvicorn app:app --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000> and enter the password. If you leave `FANXIN_ADMIN_PASSWORD` unset, the first start generates a random password and saves it to `admin-password.txt` in the data folder; the startup log tells you where.

Then:

1. On the API page, add an API base URL and key, and click Test.
2. Click New Bot, choose direct API calls, give it a name and send the first message.
3. To have agents work on your machines, you need the HAPI Hub and the client; see Deployment below.

**Install the Gateway and Hub on Windows with one command** (requires Git and Python 3.11+):

```powershell
powershell -ExecutionPolicy Bypass -File deploy\server\Install-FanxinServer.ps1
```

By default it is reachable only from this machine. Add `-Tailscale` to publish it on your tailnet, or `-PublicUrl https://your-domain` to use your own reverse proxy or tunnel. Add `-Plan` first to see what it would do without changing anything.

## How it works

```
Browser / phone ──HTTPS──▶ Gateway (Python / FastAPI) ──▶ HAPI Hub ◀── client on your machines
                            │                                          └─ Claude Code / Codex / …
                            └─ calls the APIs you configure directly
```

- **Gateway**: sign-in, Bots, conversation index, shared memory and API settings, stored in SQLite (by default in `data/` at the repository root).
- **HAPI Hub**: the relay between your machines, based on [HAPI](https://github.com/tiann/hapi) 0.35.0 with a small patch (`deploy/hapi/upstream.patch`).
- **Client**: installed on each Windows machine that runs agents. It discovers the local agents and joins after pairing.

Project files, agent configuration and subscription logins stay on the machine doing the work; the Fanxin service stores Bots, the conversation index and shared memory. Bots that use an API send the conversation to the API provider you configured.

## Deployment

Tailscale isn't required; pick any way your devices can reach the service:

| Option | Good for | Notes |
| --- | --- | --- |
| This machine only | Trying it out | Only this computer can open it. |
| Tailscale | Your own devices | Publishes the service on your tailnet, with HTTPS certificates included. |
| VPS + domain + reverse proxy | Access from anywhere | Caddy / Nginx terminates HTTPS and forwards to the Gateway. |
| Tunnel (Cloudflare Tunnel, etc.) | A home computer without a public IP | Exposes the local service as an HTTPS address. |

Phones and other machines joining need an **HTTPS** address they can open. Step-by-step instructions for each option, including a systemd unit and Caddy config for a Linux VPS, are in the [deployment guide](https://zopho2010-creator.github.io/fanxin-agent/intro/setup.html); environment variables are in [configuration](docs/configuration.md).

For other machines to join, the server also needs the Windows client package. It's large, so download it from the [Releases page](https://github.com/zopho2010-creator/fanxin-agent/releases); usage is in [configuration](docs/configuration.md#客户端安装包).

## Current limitations

- The agent client is Windows-only. Linux and macOS machines can host the server, or use Bots that call an API directly.
- Shared memory is only passed to Bots on handoff and in group chats; **ordinary new chats don't receive it automatically**.
- Groups with several agent members in the same folder have no git worktree isolation yet, so don't let them edit the same folder at once.
- No web push: when an agent waits for your approval you get an in-page alert while the page is open, but nothing when it's closed.

The full "done / not yet" list is in [feature details](docs/features.md) (Chinese).

## FAQ

**Can several people use one instance?** No. There is one account with one password; each person should run their own instance.

**Are my code and keys uploaded?** Project files, agent configuration and subscription logins stay on the machine doing the work. Bots that use an API send the conversation to the provider you configured; keys given to an agent are passed to it only when a session starts and are not logged.

**The pairing command won't run?** Check that the machine is Windows x64 and you're using the current user's PowerShell. If an organization policy or antivirus blocks it, stop and contact your administrator rather than changing the execution policy or firewall. A pairing expires after ten minutes; run the command again to retry.

**A machine shows offline?** The client is online only while the computer is awake, signed in and running. Signing out of Windows, sleep or shutdown disconnects it; locking the screen doesn't.

**Which agents are supported?** Claude Code, Codex, Antigravity and DeepSeek Harness run as Bots. Cursor, OpenCode, GitHub Copilot, Kimi, Grok Build and Pi are detected and their past sessions can be imported, but they can't run yet. See [Supported Harnesses](#supported-harnesses).

## Documentation (Chinese)

- [Overview](https://zopho2010-creator.github.io/fanxin-agent/intro/) and [deployment guide](https://zopho2010-creator.github.io/fanxin-agent/intro/setup.html) (GitHub Pages)
- [Feature details](docs/features.md) · [Configuration](docs/configuration.md) · [Development](docs/development.md)
- [Bot design and API](docs/bot-design.md) · [Runtime architecture](docs/runtime-architecture.md) · [Onboarding flow](docs/onboarding.md)

## License

Released under the [MIT License](LICENSE).

`deploy/hapi/upstream.patch` is a patch to [HAPI](https://github.com/tiann/hapi) (AGPL-3.0) and is provided under HAPI's license (AGPL-3.0). The install scripts download HAPI from upstream at run time; this repository does not contain its source. Third-party licenses are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Acknowledgements

Fanxin's agent integration is built on [HAPI](https://github.com/tiann/hapi). Thanks to the original project.

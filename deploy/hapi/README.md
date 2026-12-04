# Fanxin native Agent deployment / client package

Current host pairing and managed Windows client instructions are in [CLIENT.md](CLIENT.md).
The default onboarding is installation → browser approval → host connection → workspace.
`hapi_setup.py`, the public installer/package routes, and `deploy/hapi/Install-Fanxin.ps1`
must be included when releasing this flow. The remaining manual deployment notes below
describe the original HAPI installation and compatibility tools, not the primary onboarding UI.
Keep code rollback copies locally; check databases on the server without exporting credentials
or device/session data unless separately authorized. Do not roll back workspace authorization blindly.

Pinned HAPI: **0.35.0 + Fanxin patch 2**, commit **06d9e51f5c6a3812ddf84bfdb4782596b392fbf1**,
AGPL-3.0-only. The verified Linux runtime and original Windows build input come from
https://github.com/tiann/hapi/releases/tag/v0.35.0 . Upstream source and license:
https://github.com/tiann/hapi/tree/06d9e51f5c6a3812ddf84bfdb4782596b392fbf1 .
No HAPI component is copied into the learning system. No global engine config,
hooks, MCP, login state, service, scheduled task or Windows Agent is replaced.
The Hub runs the fixed source plus `upstream.patch`. The Windows client compiles
the original HAPI CLI with a startup redaction import using official Bun 1.4.4;
it remains HAPI's Runner, including its native child-process management.
The patch also enables namespace-owned explicit-machine history import and
durable CLI snapshot acknowledgements using HAPI's existing imported-message
store. Snapshot records preserve native timestamps and reject changed content
under the same ID.
Patch 2 adds per-session provider variables: a spawn or resume may carry `env`
with only `ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_MODEL`, `OPENAI_API_KEY`
and `OPENAI_BASE_URL`. The Hub forwards them to the Runner without storing them; the
Runner applies them to that child only and logs names, never values. Claude Code reads
them directly (a host subscription token is blanked for that child); Codex keeps the host
login and history and uses a dedicated `fanxin` model provider through `-c` overrides.
Windows clients that ship this build report manager protocol 8. `/health` identifies this build as `0.35.0+fanxin.2`;
Gateway refuses unidentified Hub builds before issuing management credentials
(it still accepts `0.35.0+fanxin.1`, without per-session API keys).
Both packages include `source-offer.tar.gz` with the modified Hub/CLI/shared
source, patch, build inputs and AGPL license. Install it at the package root;
the admin Agent page prominently offers it through the role-protected
`/api/hapi/source` endpoint. The archive excludes runtime state and secrets.

## Agent scanning

Management has separate host and Agent tables; workspaces are managed only in the Agent sidebar. The managed Windows client reports known CLI paths and bounded `--version` results. Discovery does not enable new execution engines or verify authentication. Custom ACP, installation, API and account editing are deferred. See [CLIENT.md](CLIENT.md).

## Services and trust

Gateway -> private loopback HAPI REST/SSE. CLI/Runner -> Fanxin HTTPS origin,
`/cli/*` plus `/socket.io/` WebSocket only. Caddy continues forwarding the Fanxin
origin to Gateway; no new proxy/firewall/learning route is required. Browser
cookies cannot authorize device ingress. Native REST/SSE requires an enabled
Fanxin admin account and owner-matched device. Browser terminal sockets are
deliberately unavailable. Device credentials are hashed in the bridge database.
The private server enrollment file holds a delivery copy. Its owning admin can
download it as an attachment before machine binding. Do not print it, place it
in Git, put it in a URL, or attach it to diagnostic reports or AI conversations.

Each device has an immutable first-registered machine ID and server-selected
namespace. Credential translation is server-side. Only `/cli` Socket.IO connects
are allowed; other namespaces and binary packets fail closed. Revocation checks
run every second and on every inbound packet. Already running native processes
are **not** assumed canceled when a connection is revoked.
Device scopes are server-enforced: `status` (no session content), `history`
(read and explicitly persist selected snapshots, no execution), and `execute`.
Enrollment uses a stable UUID request ID; revocation is an idempotent state
change on the immutable device ID. Engine config directories reported by the
device launcher are retained alongside the owner/machine/native-session mapping.

HAPI uses its own `/var/lib/fanxin-hapi` database and `fanxinhapi` identity;
Hub files are `/opt/fanxin-hapi/0.35.0`, secrets `/etc/fanxin-hapi`. It cannot
write `/opt`, `/var/lib` or protected learning paths. It has no Runner and
no Codex/Claude model credentials on the server. Server execution requires a
separate explicitly scoped Runner account/project, not the Hub service account.

Bridge index: `<Fanxin data>/hapi-bridge.sqlite3` (additive separate database).
Original Fanxin tables/messages/backend strings are untouched. The bridge stores
device/owner/machine/project/native-ID mappings and operation acknowledgements,
not another editable conversation transcript. HAPI is the native history
authority. Hub persists history it receives; "online read" does not mean the
content never leaves the host. No transparent full-home history synchronization.

## Windows package and isolated native configuration

Build the server source package first, then run
`Build-ClientPackage.ps1 -SourceOffer <server-package/source-offer.tar.gz> -BunArchive <bun-windows-x64.zip> -OutputDirectory <new-location>`.
The Bun archive is pinned to `bun-v1.4.4` from
https://github.com/oven-sh/bun/releases/tag/bun-v1.4.4, SHA-256
`cd2c0fccc78f3ede1f50ca827a15f063eda13d4d150a3d0674f4f6e323d864a5`.
The builder checks source/archive hashes, compiles with the fixed lockfile,
embeds the executable hash and produces a credential-free package. Its build
workspace remains beside, outside, the deliverable directory. The launcher requires the
exact binary. It does not install services or alter company network settings.
Use only on hosts where the operator has allowed the installation and outbound
HTTPS/WebSocket traffic. Fanxin webpage access alone is insufficient evidence.

An admin registers a machine at `/agents`, without entering project paths. The host
overview provides the Windows client, a credential attachment, manual commands
and an engine-specific AI setup prompt. Each computer needs a separate identity.
The client is currently Windows x64 only, not ARM, macOS or Linux.

Install the reviewed ZIP in `/opt/fanxin-hapi/clients` (override with
`FANXIN_HAPI_CLIENT_DIRECTORY`). The fixed name, size and SHA-256 in
`gateway/hapi_bridge.py` are verified before the installer may download it from
`/downloads/fanxin/windows-x64`. A machine joins through `install.ps1` and a pairing code
approved on `/machines`; the credentials go only to the machine that asked. (The older
manual flow — client download, enrollment-file download and setup prompt — was removed
on 2026-12-04.) No credentials are added to the page or the generic ZIP.

The credential is delivered through the authenticated browser into the target
computer, where the user/AI moves the file into a private ACL-controlled install
directory without printing its contents. The AI prompt identifies the exact
device, scope, package hash and commands, requires interactive auth handoff
when needed, and does not install autostart or claim connection from Doctor alone.
Keep the enrollment JSON out of Git, AI chat and diagnostic reports. After
binding, reconnect using the original directory and existing local credential;
use a new device for a different computer or engine context.

### Host first, then workspaces

After the Runner has registered successfully, add named workspaces on that host
using `POST /api/hapi/devices/<id>/workspaces` (`name`, `path`, stable
`X-Request-ID`). Workspace paths are distinct from host credentials and are
unique per host after normalization. Status-only hosts cannot add workspaces.
Host enrollment rejects project roots. An empty host is a supported state.

The client fetches its own desired configuration from `/cli/fanxin/workspaces`
using its device credential, verifies each actual local directory, refuses
junctions/symlinks, protected learning paths and drive roots, then posts one
boolean result for every workspace with the configuration revision. Successful
validation means `validated`, not active. Only a successful HAPI machine
registration reporting exactly the validated roots activates them. A new-scoping
client without explicit roots is refused; with zero valid workspaces the
launcher always supplies the private `.fanxin-empty-workspaces` directory.
Gateway still denies all project access when no active workspace matches.

HAPI 0.35.0 roots are startup configuration. Changes display as pending until
the next explicit Runner start. The launcher refuses to apply over an existing
live Runner; finish existing work, explicitly Stop, then Start in the original
install directory. Stop verifies the recorded process has exited; if HAPI cannot
confirm process identity, finish work and use Ctrl+C in the original foreground
Runner window. It does not auto-restart tasks or require another identity,
credential download or login. Offline or missing paths never become active.

Workspace removal archives the registration and immediately blocks new file
access, messages, discovery and resume. Stored native history and IDs remain
readable, and managed active turns can still be explicitly aborted. No project
files or native transcripts are deleted. Re-adding the same host/path restores
the same workspace identity, pending fresh validation. Longest matching path
determines a session's workspace, including nested and archived workspaces.

The bridge adds a separate `workspaces` table and workspace references in the
session index. Legacy device roots migrate once to stable host/path UUIDs and
preserve native session mappings. Repeated initialization does not duplicate
workspaces or overwrite newer state. `devices.roots` is only a compatibility
projection; workspace records enforce project authorization.

Example (no secret on the command line):

```powershell
.\Start-Runner.ps1 -EnrollmentFile <private-file> -FanxinUrl https://<Fanxin-origin> -Action Doctor
.\Start-Runner.ps1 -EnrollmentFile <private-file> -FanxinUrl https://<Fanxin-origin> -Action LoginCodex
# Or -Action LoginClaude; login actions require execute access and isolated homes.
.\Start-Runner.ps1 -EnrollmentFile <private-file> -FanxinUrl https://<Fanxin-origin>
```

The launcher uses process-local HAPI_HOME, CODEX_HOME and CLAUDE_CONFIG_DIR under
the device package's private directory. Configure native login/provider settings
in those isolated homes before Start. For Codex, use the actual installed
Codex CLI >=0.154.0; Python SDK versions are irrelevant. For Claude, configure
the actual Claude Code executable. Preserve global login files; do not copy an
entire home, inject/remove global hooks, or mount the learning system.
Use actual project/configuration directories; junction/symlink paths are refused
until native realpath validation is added. A device's reported engine contexts
are immutable: enroll a new identity when selecting a different engine home.

Existing native history remains in its original location. To discover existing
Codex history, register a **history-only** device, then start its Runner with
`-CodexHistoryHome <existing-CODEX_HOME>`. The server prevents this identity from
spawning/resuming engines. Only the explicit project roots are discoverable;
the source config/hooks are never rewritten or loaded by an engine. Select a
native Codex history in Fanxin to persist it in the Hub.

For existing Claude history, start the history-only Runner once, then run:

```powershell
.\Start-Runner.ps1 -EnrollmentFile <private-file> -FanxinUrl https://<Fanxin-origin> -Action ImportClaude -ClaudeHistoryHome <existing-Claude-config-directory> -Project <approved-project>
.\Start-Runner.ps1 -EnrollmentFile <private-file> -FanxinUrl https://<Fanxin-origin> -Action ImportClaude -ClaudeHistoryHome <existing-Claude-config-directory> -Project <approved-project> -NativeSessionId <chosen-native-id>
```

The first command discovers local IDs without sending transcript content; the
second imports that immutable snapshot with durable acknowledgements. It does
not start Claude or execute a prompt. Imported sessions appear in Fanxin and
remain read-only. Changed snapshots require native HAPI wrapping for live sync;
the importer refuses automatic replacement. It is a one-shot importer, not a
second engine runner, task queue or host control protocol.

Never present an empty isolated store as all existing history. Managed HAPI
sessions retain same-ID cold resume. **Taking over arbitrary external sessions
and same-ID continuation across distinct config homes is not implemented.**
Active external sessions remain read-only unless HAPI explicitly advertises
concurrent Codex clients. No test prompt is sent into an unrelated old session.

No automatic startup is installed. Closing the supervised launcher can end
the Runner; operating-system sleep/logout and process continuation require
target-device testing. `-Action Stop` uses HAPI's own Runner control.
Doctor reports versions and selected roots, not environment dumps, tokens or
complete `hapi doctor` output (upstream diagnostics may contain sensitive paths).
The compiled CLI startup import and the Hub/importer's explicit Bun preload
redact device/Hub tokens, configured environment
secrets and bearer values from HAPI logs/console. It runs a mandatory self-test
before allowing the fixed-source binary; missing redaction fails closed. The
official compiled executable ignores `BUN_OPTIONS`; that variable is never
relied on for redaction. Original HAPI children re-execute the same patched CLI.
The launcher disables
upstream remote debug logging for this process and restores caller environment
variables when the script exits. It never changes global Bun/Codex/Claude config.

## Delivery semantics

Stable UUID `X-Request-ID` is persisted before a write. A message uses the same
UUID as native HAPI `localId`. Repeating an acknowledged request returns its
record; repeating an unknown request never dispatches it again. Transport ACK,
native acceptance (`invokedAt` / queued-state), and successful execution are
different states. Check pending IDs using queued-state and native history.
Approval fingerprints bind the current native permission/question, not just a
session. Cancel invokes native abort and retains the persistent session.

Hub SSE IDs are opaque `{epoch}:{seq}:{namespace-tag}` and are separate from
Fanxin job_events. Page cursors are `(seq,at)` with per-session message epochs.
On a replay gap or invalidation the page refetches metadata and catches up
history, then refreshes the latest page. No uncertain message is replayed.

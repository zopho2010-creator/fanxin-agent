param(
    [Parameter(Mandatory=$true)][string]$EnrollmentFile,
    [Parameter(Mandatory=$true)][string]$FanxinUrl,
    [string]$CodexHistoryHome,
    [string]$ClaudeHistoryHome,
    [string]$Project,
    [string]$NativeSessionId,
    [string]$PrivateDirectory,
    [switch]$Managed,
    [switch]$UseExistingClaude,
    [switch]$UseExistingConfig,
    [switch]$IsolatedConfig,
    [ValidateSet('Start','Doctor','Stop','ImportClaude','LoginCodex','LoginClaude')][string]$Action = 'Start'
)
$ErrorActionPreference = 'Stop'
function Resolve-PlainDirectory([string]$Value) {
    $item = Get-Item -LiteralPath (Resolve-Path -LiteralPath $Value).Path -Force
    if (-not $item.PSIsContainer) { throw 'Choose a directory.' }
    $ancestor = $item
    # shortcut: junction/symlink paths are refused; add native realpath validation before allowing them.
    while ($ancestor) {
        if ($ancestor.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Choose the actual directory instead of a junction/symlink path.' }
        $ancestor = $ancestor.Parent
    }
    return $item.FullName.TrimEnd('\','/')
}
function Resolve-ExistingHome([string]$Path) {
    $full = [IO.Path]::GetFullPath($Path).TrimEnd('\','/')
    if (Test-Path -LiteralPath $full) { return Resolve-PlainDirectory $full }
    return $full
}
$packageRoot = $PSScriptRoot
$hapiExe = Join-Path $packageRoot 'hapi.exe'
if (-not (Test-Path -LiteralPath $hapiExe)) { throw 'Place the verified HAPI 0.35.0 hapi.exe beside this script.' }
if ((Get-FileHash -LiteralPath $hapiExe -Algorithm SHA256).Hash.ToLowerInvariant() -ne 'HAPI_EXE_SHA256') {
    throw 'HAPI executable hash mismatch. Use Build-ClientPackage.ps1 to create the verified package.'
}
$config = Get-Content -LiteralPath $EnrollmentFile -Raw | ConvertFrom-Json
try { $deviceGuid = [guid]([string]$config.device_id) } catch { throw 'Invalid enrollment device ID.' }
if ([string]$config.credential -notmatch '^[A-Za-z0-9_-]{43}$' -or $config.access -notin @('status','history','execute')) { throw 'Invalid enrollment credential or scope.' }
$uri = [uri]$FanxinUrl
if ($uri.Scheme -ne 'https' -or $uri.AbsolutePath -ne '/' -or $uri.Query -or $uri.UserInfo) { throw 'Use the HTTPS Fanxin origin without a path, query or credentials.' }
$private = if ($PrivateDirectory) { [IO.Path]::GetFullPath($PrivateDirectory) } else { Join-Path $packageRoot ('private-' + [string]$config.device_id) }
$private = [IO.Path]::GetFullPath($private).TrimEnd('\','/')
$protected = '*:\fanxin-no-protected-folder'
if ($private -eq [IO.Path]::GetPathRoot($private).TrimEnd('\','/') -or $private -eq $protected -or $private.StartsWith($protected+'\',[StringComparison]::OrdinalIgnoreCase) -or $protected.StartsWith($private+'\',[StringComparison]::OrdinalIgnoreCase)) { throw 'Choose an isolated private configuration directory.' }
$ancestorPath=$private
while ($ancestorPath) {
    if ((Test-Path -LiteralPath $ancestorPath) -and ((Get-Item -LiteralPath $ancestorPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Private configuration cannot use a junction or symlink.' }
    $ancestorPath=Split-Path -Parent $ancestorPath
}
New-Item -ItemType Directory -Path $private -Force | Out-Null
& icacls $private /inheritance:r /grant:r "$([System.Security.Principal.WindowsIdentity]::GetCurrent().Name):(OI)(CI)F" | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Cannot restrict private directory permissions.' }
$projects = @()
# Process-local environment only. Independent native homes never inherit learning hooks.
$environmentNames = @('HAPI_HOME','CODEX_HOME','CLAUDE_CONFIG_DIR','HAPI_API_URL','CLI_API_TOKEN','HAPI_EXTRA_HEADERS_JSON','HAPI_DISABLE_PEER_TOOLS','HAPI_DISABLE_VERSION_HANDOFF','BUN_OPTIONS','BUN_BE_BUN','DEBUG','DANGEROUSLY_LOG_TO_SERVER_FOR_AI_AUTO_DEBUGGING','FANXIN_HAPI_REDACTION_SELFTEST','FANXIN_HAPI_ENROLLMENT','FANXIN_HAPI_WORKSPACE_ROOTS')
$previousEnvironment = @{}
foreach ($name in $environmentNames) { $previousEnvironment[$name] = [Environment]::GetEnvironmentVariable($name,'Process') }
try {
$env:HAPI_HOME = Join-Path $private 'hapi'
$env:CODEX_HOME = Join-Path $private 'codex'
if ($CodexHistoryHome) {
    if ($config.access -ne 'history') { throw 'Existing native stores may only be opened by a server-enforced history-only device.' }
    $env:CODEX_HOME = Resolve-PlainDirectory $CodexHistoryHome
}
$env:CLAUDE_CONFIG_DIR = Join-Path $private 'claude'
# Execute devices paired after this default was introduced use the computer's own Claude Code and Codex
# configuration (login, hooks, MCP, history). -IsolatedConfig restores the separate private homes.
$wantExisting = [bool]($UseExistingConfig -or $UseExistingClaude)
$existingMode = ($wantExisting -or [string]$config.config_mode -eq 'existing') -and -not $IsolatedConfig
if ($existingMode) {
    $plainStart = $config.access -eq 'execute' -and -not $ClaudeHistoryHome -and -not $CodexHistoryHome -and $Action -notin @('ImportClaude','LoginCodex','LoginClaude')
    if (-not $plainStart) {
        if ($wantExisting) { throw 'Using the existing engine configuration requires an execute device and a normal Start.' }
    } else {
        $env:CLAUDE_CONFIG_DIR = Resolve-ExistingHome $(if ($previousEnvironment.CLAUDE_CONFIG_DIR) { $previousEnvironment.CLAUDE_CONFIG_DIR } else { Join-Path $env:USERPROFILE '.claude' })
        if ($UseExistingConfig -or [string]$config.config_mode -eq 'existing') {
            $env:CODEX_HOME = Resolve-ExistingHome $(if ($previousEnvironment.CODEX_HOME) { $previousEnvironment.CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' })
        }
        foreach ($existingHome in @($env:CLAUDE_CONFIG_DIR,$env:CODEX_HOME)) {
        }
    }
}
if ($Action -eq 'ImportClaude') {
    if ($config.access -ne 'history' -or -not $ClaudeHistoryHome -or -not $Project) { throw 'Claude snapshot import requires a history-only device, native config directory and project.' }
    $env:CLAUDE_CONFIG_DIR = Resolve-PlainDirectory $ClaudeHistoryHome
}
$env:HAPI_API_URL = $uri.GetLeftPart([UriPartial]::Authority)
$env:CLI_API_TOKEN = [string]$config.credential
$headers = @{ 'X-Fanxin-Device' = [string]$config.credential }
if ($config.access -eq 'execute' -or $CodexHistoryHome) { $headers['X-Fanxin-Codex-Home'] = $env:CODEX_HOME }
if ($config.access -eq 'execute' -or $Action -eq 'ImportClaude') { $headers['X-Fanxin-Claude-Home'] = $env:CLAUDE_CONFIG_DIR }
$env:HAPI_EXTRA_HEADERS_JSON = $headers | ConvertTo-Json -Compress
$env:HAPI_DISABLE_PEER_TOOLS = '1'
$env:HAPI_DISABLE_VERSION_HANDOFF = '1'
Remove-Item Env:BUN_OPTIONS -ErrorAction SilentlyContinue
Remove-Item Env:DEBUG,Env:DANGEROUSLY_LOG_TO_SERVER_FOR_AI_AUTO_DEBUGGING,Env:BUN_BE_BUN -ErrorAction SilentlyContinue
foreach ($folder in @($env:HAPI_HOME,$env:CODEX_HOME,$env:CLAUDE_CONFIG_DIR)) { New-Item -ItemType Directory -Path $folder -Force | Out-Null }
$env:FANXIN_HAPI_REDACTION_SELFTEST = '1'
$probe = & $hapiExe --version
Remove-Item Env:FANXIN_HAPI_REDACTION_SELFTEST -ErrorAction SilentlyContinue
if ($LASTEXITCODE -ne 0 -or $probe -notcontains 'FANXIN_HAPI_REDACTION_OK') { throw 'Pinned HAPI failed the mandatory log-redaction preload check.' }
if ($Action -eq 'Doctor') {
    $version = & $hapiExe --version
    $codexVersion = if (Get-Command codex -ErrorAction SilentlyContinue) { & codex --version } else { 'Not installed' }
    $claudeVersion = if (Get-Command claude -ErrorAction SilentlyContinue) { & claude --version } else { 'Not installed' }
    [pscustomobject]@{ Hapi=$version; Codex=$codexVersion; Claude=$claudeVersion; Hub=$env:HAPI_API_URL; Workspaces='Fetched and validated on explicit Start; inspect applied state in Fanxin'; NativeHomes='Process-local; history overrides require explicit selection'; CompanyWebSocket='Not proven by HTTPS access' } | ConvertTo-Json
    exit
}
if ($Action -in @('LoginCodex','LoginClaude')) {
    if ($config.access -ne 'execute' -or $CodexHistoryHome -or $ClaudeHistoryHome) { throw 'Native login requires execute access with the isolated engine home.' }
    if ($Action -eq 'LoginCodex') { & codex login } else { & claude auth login }
    exit $LASTEXITCODE
}
if ($Action -eq 'Stop') {
    & $hapiExe runner stop
    $stopExit = $LASTEXITCODE
    $runnerState = Join-Path $env:HAPI_HOME 'runner.state.json'
    if (Test-Path -LiteralPath $runnerState) {
        $state = Get-Content -LiteralPath $runnerState -Raw | ConvertFrom-Json
        if ($state.pid -and (Get-Process -Id $state.pid -ErrorAction SilentlyContinue)) {
            throw 'Stop was not confirmed. Finish active work, then use Ctrl+C in the original Runner window before applying workspace changes.'
        }
    }
    exit $stopExit
}
if ($Action -eq 'Start') {
    $runnerState = Join-Path $env:HAPI_HOME 'runner.state.json'
    if (Test-Path -LiteralPath $runnerState) {
        $state = Get-Content -LiteralPath $runnerState -Raw | ConvertFrom-Json
        if ($state.pid -and (Get-Process -Id $state.pid -ErrorAction SilentlyContinue)) {
            throw 'This Runner is already running. Apply workspace changes only after explicitly stopping the old Runner when it is idle.'
        }
    }
}
function Get-RunnerConfiguration {
$projects = @()
$authorization = @{ Authorization = 'Bearer ' + [string]$config.credential }
$endpoint = $env:HAPI_API_URL + '/cli/fanxin/workspaces'
$manifest = Invoke-RestMethod -Uri $endpoint -Headers $authorization -Method Get -TimeoutSec 20
if ([string]$manifest.revision -notmatch '^[a-f0-9]{64}$' -or @($manifest.workspaces).Count -gt 16) { throw 'Invalid workspace configuration from Fanxin.' }
$results = @()
foreach ($workspace in $manifest.workspaces) {
    try { $workspaceGuid = [guid]([string]$workspace.id) } catch { throw 'Invalid workspace identity.' }
    $valid = $false
    try {
        $project = Resolve-PlainDirectory ([string]$workspace.path)
        $protected = '*:\fanxin-no-protected-folder'
        if ($project -eq [IO.Path]::GetPathRoot($project).TrimEnd('\','/') -or $project -eq $protected -or $project.StartsWith($protected + '\',[StringComparison]::OrdinalIgnoreCase) -or $protected.StartsWith($project + '\',[StringComparison]::OrdinalIgnoreCase)) { throw 'Protected or whole-drive workspace.' }
        $valid = $true
        if ($Action -eq 'Start' -or $workspace.state -eq 'active') { $projects += $project }
    } catch { Write-Warning ('Workspace ' + [string]$workspace.id + ': directory unavailable or refused; project access remains blocked.') }
    $results += @{ id = [string]$workspace.id; valid = $valid }
}
if ($Action -eq 'Start') {
    $body = @{ revision = [string]$manifest.revision; results = @($results) } | ConvertTo-Json -Depth 4
    $ack = Invoke-RestMethod -Uri $endpoint -Headers $authorization -Method Post -Body $body -ContentType 'application/json' -TimeoutSec 20
    if ($ack.validated -ne $true) { throw 'Workspace validation was not acknowledged.' }
}
$env:FANXIN_HAPI_WORKSPACE_ROOTS = ConvertTo-Json -InputObject @($projects) -Compress
$script:appliedRevision = [string]$manifest.revision
$launch = @('runner','start-sync')
if ($projects.Count -eq 0) {
    $empty = Join-Path $private '.fanxin-empty-workspaces'
    New-Item -ItemType Directory -Path $empty -Force | Out-Null
    $projects = @(Resolve-PlainDirectory $empty)
}
foreach ($project in $projects) { $launch += @('--workspace-root',$project) }
return $launch
}
$arguments = @(Get-RunnerConfiguration)
if ($Action -eq 'ImportClaude') {
    $env:BUN_BE_BUN = '1'
    $env:FANXIN_HAPI_ENROLLMENT = (Resolve-Path -LiteralPath $EnrollmentFile).Path
    Push-Location -LiteralPath $packageRoot
    try { & $hapiExe --no-env-file --preload (Join-Path $packageRoot 'redact.cjs') './Import-ClaudeHistory.cjs' $Project $NativeSessionId; exit $LASTEXITCODE }
    finally { Pop-Location }
}
if ($Managed) {
    $manager = Join-Path $packageRoot 'Manage-Runner.ps1'
    $nativeHomes = @{}
    if (Test-Path -LiteralPath (Join-Path $packageRoot 'Find-AgentWorkspaces.ps1')) {
        $nativeHomes = @{CodexHome=$previousEnvironment.CODEX_HOME;ClaudeHome=$previousEnvironment.CLAUDE_CONFIG_DIR}
    }
    & $manager -EnrollmentFile $EnrollmentFile -FanxinUrl $FanxinUrl -PrivateDirectory $private -LaunchArguments $arguments -InitialRevision $script:appliedRevision @nativeHomes
} else { & $hapiExe @arguments }
exit $LASTEXITCODE
} finally {
    foreach ($name in $environmentNames) { [Environment]::SetEnvironmentVariable($name,$previousEnvironment[$name],'Process') }
}

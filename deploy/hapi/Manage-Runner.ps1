param([string]$EnrollmentFile,[string]$FanxinUrl,[string]$PrivateDirectory,[string[]]$LaunchArguments,[string]$InitialRevision,[string]$CodexHome,[string]$ClaudeHome)
$ErrorActionPreference = 'Stop'
$config = Get-Content -LiteralPath $EnrollmentFile -Raw | ConvertFrom-Json
$authorization = @{Authorization='Bearer ' + $config.credential; 'X-Fanxin-Manager-Protocol'='8'}
# The package directory is named after its SHA-256 release; report it, and whether this client is a sign-in task,
# so the management page can offer a one-click update only where it can complete.
$clientRelease = (Split-Path -Leaf $PSScriptRoot).ToLowerInvariant()
$taskName = 'FanxinAgent-' + ([guid]$config.device_id).ToString()
# Background means this very process was started by the sign-in task, not just that the task exists.
$background = [bool](Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue | Where-Object { $_.State -eq 'Running' })
if ($clientRelease -match '^[a-f0-9]{64}$') { $authorization['X-Fanxin-Client-Release'] = $clientRelease; if ($background) { $authorization['X-Fanxin-Client-Background'] = '1' } }
$statusFile = Join-Path $PrivateDirectory 'manager-status.json'
$lockFile = Join-Path $PrivateDirectory 'manager.lock'
try { $lock = [IO.File]::Open($lockFile,'OpenOrCreate','ReadWrite','None') } catch { throw 'Fanxin manager is already running.' }
$runner = $null
$revision = $InitialRevision
function Save-Status([string]$State) { @{state=$State;at=(Get-Date).ToString('o')}|ConvertTo-Json|Set-Content -LiteralPath $statusFile -Encoding UTF8 }
$historyCommands = [ordered]@{claude='claude';agy='agy';dsh='dsh';cursor='agent';opencode='opencode';copilot='copilot';kimi='kimi';grok='grok'}
# Read from their own files by Agent-History.cjs; no program is started for them.
$fileHistory = @('claude','codex','pi')
# Which installed copy of Codex / Claude Code the person chose on the management page (empty = whatever a plain command starts).
$script:agentPaths = @{}
$pathsRevision = ''
function Get-ValidAgentPath([string]$Agent, $Path) {
    # Only a Codex / Claude Code program on a local drive: never a network path, another program, or the protected learning system.
    if ($Agent -notin @('codex','claude') -or -not $Path) { return $null }
    $candidate = [string]$Path
    if ($candidate -match '^\\\\' -or $candidate -notmatch '^[A-Za-z]:\\') { return $null }
    if ([IO.Path]::GetFileName($candidate) -notmatch ('^' + $Agent + '\.(exe|cmd|bat)$')) { return $null }
    if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $null }
    $full = (Resolve-Path -LiteralPath $candidate).ProviderPath
    $protected = '*:\fanxin-no-protected-folder'
    if ($full.StartsWith($protected + '\', [StringComparison]::OrdinalIgnoreCase)) { return $null }
    return $full
}
function Set-AgentPaths($State) {
    $chosen = @{}
    if ($State -and $State.agent_paths) {
        foreach ($property in $State.agent_paths.PSObject.Properties) {
            $valid = Get-ValidAgentPath $property.Name $property.Value
            if ($valid) { $chosen[$property.Name] = $valid }
        }
    }
    $script:agentPaths = $chosen
}
function Resolve-AgentCommand([string]$Agent) {
    # Same lookup as Scan-Agents.ps1: PATH first, then the user's usual install directories.
    if (-not $historyCommands.Contains($Agent)) { throw 'This Agent has no readable history.' }
    if ($script:agentPaths.ContainsKey($Agent)) { return $script:agentPaths[$Agent] }
    $name = $historyCommands[$Agent]
    $command = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) { return $command.Source }
    foreach ($bin in @((Join-Path $env:USERPROFILE '.local\bin'),(Join-Path $env:APPDATA 'npm'),(Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'))) {
        foreach ($extension in @('.exe','.cmd','.bat')) {
            $candidate = Join-Path $bin ($name + $extension)
            if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
        }
    }
    throw 'The Agent program was not found on this host.'
}
function Invoke-AgentHistory($Action) {
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = Join-Path $PSScriptRoot 'hapi.exe'
    $mode = if ($Action.action -eq 'import-history') { 'import' } else { 'list' }
    $arguments = @('--no-env-file','--preload',(Join-Path $PSScriptRoot 'redact.cjs'),'./Agent-History.cjs',$mode,[string]$Action.agent,[string]$Action.project)
    if ($mode -eq 'import') { $arguments += [string]$Action.session }
    $info.Arguments = ($arguments | ForEach-Object { if ($_ -match '[\s"]') { '"' + $_.Replace('"','\"') + '"' } else { $_ } }) -join ' '
    $info.WorkingDirectory = $PSScriptRoot
    $info.UseShellExecute = $false; $info.CreateNoWindow = $true; $info.WindowStyle = 'Hidden'
    $info.RedirectStandardOutput = $true; $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [Text.Encoding]::UTF8; $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    $info.EnvironmentVariables['BUN_BE_BUN'] = '1'
    $info.EnvironmentVariables['FANXIN_HAPI_ENROLLMENT'] = (Resolve-Path -LiteralPath $EnrollmentFile).Path
    if ($fileHistory -notcontains [string]$Action.agent) { $info.EnvironmentVariables['FANXIN_AGENT_COMMAND'] = Resolve-AgentCommand ([string]$Action.agent) }
    if ($Action.title) { $info.EnvironmentVariables['FANXIN_HISTORY_TITLE'] = [string]$Action.title }
    $process = [Diagnostics.Process]::Start($info)
    try {
        $output = $process.StandardOutput.ReadToEndAsync(); $errors = $process.StandardError.ReadToEndAsync()
        $limit = if ($mode -eq 'import') { 150000 } else { 45000 }
        if (-not $process.WaitForExit($limit)) {
            & taskkill.exe /T /F /PID $process.Id 2>&1 | Out-Null
            throw 'Reading history timed out.'
        }
        $null = $output.Wait(2000); $null = $errors.Wait(2000)
        if ($process.ExitCode -ne 0) { throw ([string]$errors.Result).Trim() }
        $last = @(([string]$output.Result) -split '\r?\n' | Where-Object { $_.Trim() })[-1]
        if (-not $last) { throw 'The history reader returned nothing.' }
        # The reader's own JSON is posted as-is: Windows PowerShell 5.1 re-serializes arrays inconsistently.
        return $last
    } finally { $process.Dispose() }
}
function Invoke-ClaudeUsage {
    # Asks the local Claude Code for what its own usage page shows (5-hour session, weekly limits).
    # No prompt is sent and no model is called; only utilisation percentages and reset times come back.
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = Join-Path $PSScriptRoot 'hapi.exe'
    $arguments = @('--no-env-file','--preload',(Join-Path $PSScriptRoot 'redact.cjs'),'./Claude-Usage.cjs')
    $info.Arguments = ($arguments | ForEach-Object { if ($_ -match '[\s"]') { '"' + $_.Replace('"','\"') + '"' } else { $_ } }) -join ' '
    $info.WorkingDirectory = $PSScriptRoot
    $info.UseShellExecute = $false; $info.CreateNoWindow = $true; $info.WindowStyle = 'Hidden'
    $info.RedirectStandardOutput = $true; $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [Text.Encoding]::UTF8; $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    $info.EnvironmentVariables['BUN_BE_BUN'] = '1'
    $info.EnvironmentVariables['FANXIN_AGENT_COMMAND'] = Resolve-AgentCommand 'claude'
    $process = [Diagnostics.Process]::Start($info)
    try {
        $output = $process.StandardOutput.ReadToEndAsync(); $errors = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit(40000)) {
            & taskkill.exe /T /F /PID $process.Id 2>&1 | Out-Null
            throw 'Reading Claude usage timed out.'
        }
        $null = $output.Wait(2000); $null = $errors.Wait(2000)
        if ($process.ExitCode -ne 0) { throw ([string]$errors.Result).Trim() }
        $last = @(([string]$output.Result) -split '\r?\n' | Where-Object { $_.Trim() })[-1]
        if (-not $last) { throw 'Claude Code returned no usage.' }
        # Posted as the reader's own JSON, like history: Windows PowerShell 5.1 re-serialises arrays inconsistently.
        return $last
    } finally { $process.Dispose() }
}
function Start-ClientUpdate($Action) {
    # Runs the served installer from a one-shot sign-in task after this manager exits, so Windows does not end it
    # together with this task. The installer verifies every file's SHA-256 and keeps the identity and settings.
    if (-not $background) { throw 'This client does not run as a background task; run the installer on this computer.' }
    if ([string]$Action.release -notmatch '^[a-f0-9]{64}$') { throw 'The update request has no valid release.' }
    if ($Action.release -eq $clientRelease) { throw 'This client is already up to date.' }
    $setup = Invoke-RestMethod "$FanxinUrl/api/hapi/setup" -TimeoutSec 30
    if (-not $setup.client.available -or $setup.client.sha256 -ne $Action.release) { throw 'The served client changed; retry the update.' }
    $updateDirectory = Join-Path $PrivateDirectory 'update'
    New-Item -ItemType Directory -Path $updateDirectory -Force | Out-Null
    $installer = Join-Path $updateDirectory 'Install-Fanxin.ps1'
    $text = Invoke-RestMethod "$FanxinUrl/install.ps1" -TimeoutSec 30
    if ($text -isnot [string] -or $text.Length -lt 1000 -or $text -notmatch 'FanxinAgent') { throw 'The served installer is not valid.' }
    Set-Content -LiteralPath $installer -Value $text -Encoding UTF8
    $log = Join-Path $updateDirectory 'update.log'
    $updateTask = 'FanxinAgentUpdate-' + ([guid]$config.device_id).ToString()
    $quote = { param($value) "'" + ([string]$value).Replace("'","''") + "'" }
    # Single quotes throughout: nothing here may expand before the one-shot task runs it.
    # A Task Scheduler PowerShell has no console, so every stream goes to the log file (see Install-Fanxin.ps1).
    $command = 'try { $deadline = (Get-Date).AddSeconds(90); while ((Get-Date) -lt $deadline) { try { [IO.File]::Open(' + (& $quote $lockFile) + ', ''Open'', ''Read'', ''None'').Dispose(); break } catch { Start-Sleep -Seconds 1 } }; & ' +
        (& $quote $installer) + ' -FanxinUrl ' + (& $quote $FanxinUrl) + ' -Background *>&1 | Out-File -LiteralPath ' + (& $quote $log) + ' } catch { ''ERR '' + $_.Exception.Message | Out-File -LiteralPath ' + (& $quote $log) + ' -Append } finally { Unregister-ScheduledTask -TaskName ' + (& $quote $updateTask) + ' -Confirm:$false -ErrorAction SilentlyContinue }'
    $owner = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -Command "' + $command + '"')
    $principal = New-ScheduledTaskPrincipal -UserId $owner -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $updateTask -Action $action -Principal $principal -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName $updateTask
}
function Start-OwnedRunner([string[]]$Arguments) {
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = Join-Path $PSScriptRoot 'hapi.exe'
    # HAPI recognises its Runner by an unquoted `runner start-sync` command line; quote only when required.
    $info.Arguments = ($Arguments | ForEach-Object { if ($_ -match '[\s"]') { '"' + $_.Replace('"','\"') + '"' } else { $_ } }) -join ' '
    $info.UseShellExecute = $false; $info.CreateNoWindow = $true; $info.WindowStyle = 'Hidden'
    # HAPI reads these to find the programs for every session it starts; unset means the plain command.
    if ($script:agentPaths.ContainsKey('claude')) { $info.EnvironmentVariables['HAPI_CLAUDE_PATH'] = $script:agentPaths['claude'] }
    if ($script:agentPaths.ContainsKey('codex')) { $info.EnvironmentVariables['HAPI_CODEX_APP_SERVER_BIN'] = $script:agentPaths['codex'] }
    return [Diagnostics.Process]::Start($info)
}
function Stop-OwnedRunner {
    # This handle was created here. Never find or kill an unrelated process by PID or name.
    $owned = $script:runner
    if (-not $owned) { return }
    $script:runner = $null
    try {
        if (-not $owned.HasExited) {
            try { $owned.Kill() }
            catch { if (-not $owned.HasExited) { throw } }
            if (-not $owned.WaitForExit(10000)) { throw 'The previous Runner did not exit.' }
        }
    } finally {
        $owned.Dispose()
    }
}
try {
    try { $first = Invoke-RestMethod "$FanxinUrl/cli/fanxin/manager" -Headers $authorization -TimeoutSec 20; Set-AgentPaths $first; $pathsRevision = [string]$first.agent_paths_revision } catch { }
    $runner = Start-OwnedRunner $LaunchArguments
    Save-Status 'connecting'
    try { $initial = Invoke-RestMethod "$FanxinUrl/cli/fanxin/manager" -Headers $authorization -TimeoutSec 20 } catch { $initial = @{actions=@()} }
    foreach ($orphan in @($initial.actions | Where-Object {$_.state -eq 'running'})) {
        Invoke-RestMethod "$FanxinUrl/cli/fanxin/manager" -Method Post -Headers $authorization -ContentType 'application/json' -Body (@{id=$orphan.id;state='failed'}|ConvertTo-Json) -TimeoutSec 20 | Out-Null
    }
    while ($true) {
        Start-Sleep -Seconds 5
        if (Test-Path -LiteralPath (Join-Path $PrivateDirectory 'stop-request')) { Remove-Item -LiteralPath (Join-Path $PrivateDirectory 'stop-request'); break }
        try { $state = Invoke-RestMethod "$FanxinUrl/cli/fanxin/manager" -Headers $authorization -TimeoutSec 20 }
        catch {
            Save-Status 'disconnected'
            $httpStatus = $_.Exception.Response.StatusCode
            if ([int]$httpStatus -in @(401,403,404)) { break }
            continue
        }
        $update = @($state.actions | Where-Object {$_.state -eq 'pending' -and $_.action -eq 'update-client'}) | Select-Object -First 1
        if ($update -and -not $state.busy) {
            # Only start once no native task is running; the manager then leaves so the installer can replace it.
            try {
                Invoke-RestMethod "$FanxinUrl/cli/fanxin/manager" -Method Post -Headers $authorization -ContentType 'application/json' -Body (@{id=$update.id;state='running'}|ConvertTo-Json) -TimeoutSec 20 | Out-Null
                Start-ClientUpdate $update
                Invoke-RestMethod "$FanxinUrl/cli/fanxin/manager" -Method Post -Headers $authorization -ContentType 'application/json' -Body (@{id=$update.id;state='completed'}|ConvertTo-Json) -TimeoutSec 20 | Out-Null
                Save-Status 'updating'
                break
            } catch {
                $reason = ([string]$_.Exception.Message) -replace '[\x00-\x1f]',' '
                $failure = @{id=$update.id;state='failed';error=$reason.Substring(0,[Math]::Min(180,$reason.Length)).Trim()}
                try { Invoke-RestMethod "$FanxinUrl/cli/fanxin/manager" -Method Post -Headers $authorization -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes(($failure|ConvertTo-Json -Compress))) -TimeoutSec 20 | Out-Null } catch {}
            }
        }
        $next = @($state.actions | Where-Object {$_.state -eq 'pending' -and $_.action -in @('scan','find-workspaces','list-history','import-history','claude-usage')}) | Select-Object -First 1
        if ($next -and -not $state.busy) {
            try {
                Invoke-RestMethod "$FanxinUrl/cli/fanxin/manager" -Method Post -Headers $authorization -ContentType 'application/json' -Body (@{id=$next.id;state='running'}|ConvertTo-Json) -TimeoutSec 20 | Out-Null
                if ($next.action -eq 'find-workspaces') {
                    $entries = @(& (Join-Path $PSScriptRoot 'Find-AgentWorkspaces.ps1') -Agent $next.agent -CodexHome $CodexHome -ClaudeHome $ClaudeHome -PrivateDirectory $PrivateDirectory)
                } elseif ($next.action -in @('list-history','import-history')) {
                    $historyJson = Invoke-AgentHistory $next
                } elseif ($next.action -eq 'claude-usage') {
                    $historyJson = Invoke-ClaudeUsage
                } else {
                    $entries = @(& (Join-Path $PSScriptRoot 'Scan-Agents.ps1'))
                }
                if ($next.action -in @('list-history','import-history','claude-usage')) {
                    $body = '{"id":' + (ConvertTo-Json -InputObject ([string]$next.id) -Compress) + ',"state":"completed","result":' + $historyJson + '}'
                } else {
                    $body = @{id=$next.id;state='completed';result=$entries}|ConvertTo-Json -Depth 6 -Compress
                }
                Invoke-RestMethod "$FanxinUrl/cli/fanxin/manager" -Method Post -Headers $authorization -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body)) -TimeoutSec 20 | Out-Null
            } catch {
                $failure = @{id=$next.id;state='failed'}
                if ($next.action -in @('list-history','import-history','claude-usage')) {
                    $reason = ([string]$_.Exception.Message) -replace '[\x00-\x1f]',' '
                    $failure.error = $reason.Substring(0,[Math]::Min(180,$reason.Length)).Trim()
                }
                try { Invoke-RestMethod "$FanxinUrl/cli/fanxin/manager" -Method Post -Headers $authorization -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes(($failure|ConvertTo-Json -Compress))) -TimeoutSec 20 | Out-Null } catch { Save-Status 'disconnected' }
            }
        }
        $changed = ($revision -ne $state.revision) -or ($pathsRevision -ne [string]$state.agent_paths_revision)
        if (($changed -or $runner.HasExited) -and -not $state.busy) {
            # The server holds new execution while this owned Runner applies its roots.
            try { Invoke-RestMethod "$FanxinUrl/cli/fanxin/apply" -Method Post -Headers $authorization -ContentType 'application/json' -Body '{}' -TimeoutSec 20 | Out-Null }
            catch { Save-Status 'waiting-for-idle'; continue }
            Stop-OwnedRunner
            Set-AgentPaths $state
            $launch = @(Get-RunnerConfiguration)
            $runner = Start-OwnedRunner $launch
            $revision = [string]$state.revision
            $pathsRevision = [string]$state.agent_paths_revision
            Save-Status 'applying'
        } elseif ($changed) { Save-Status 'waiting-for-idle' }
        else { Save-Status 'connected' }
    }
} finally {
    # Closing a manager stops its transport only; native Agent sessions are not forcibly killed.
    try {
        Stop-OwnedRunner
        Save-Status 'stopped'
    } catch {
        Write-Warning ('Fanxin cleanup failed: ' + $_.Exception.Message)
    } finally {
        $lock.Dispose()
    }
}

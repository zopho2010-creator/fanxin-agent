param([string]$FanxinUrl = '__FANXIN_URL__', [switch]$Background)
$ErrorActionPreference = 'Stop'
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT -or -not [Environment]::Is64BitOperatingSystem) {
    throw 'This package requires 64-bit Windows.'
}
# Win32_Processor reports the platform architecture even from 32-bit PowerShell.
$architecture = Get-CimInstance -ClassName Win32_Processor -Property Architecture | Select-Object -First 1 -ExpandProperty Architecture
if ($architecture -ne 9) {
    if ($null -eq $architecture) { throw 'Windows did not report the processor architecture.' }
    throw "This package requires Windows x64. Windows reported processor architecture $architecture (9 = x64, 12 = ARM64)."
}
if ($FanxinUrl -eq ('__FANXIN' + '_URL__')) { throw 'Run the install command shown on your Fanxin machines page, or pass -FanxinUrl with its https address.' }
$origin = [uri]$FanxinUrl
if ($origin.Scheme -ne 'https' -or $origin.AbsolutePath -ne '/' -or $origin.Query -or $origin.UserInfo) { throw 'Use the HTTPS Fanxin origin.' }
$FanxinUrl = $origin.GetLeftPart([UriPartial]::Authority)
$setup = Invoke-RestMethod "$FanxinUrl/api/hapi/setup" -TimeoutSec 30
if (-not $setup.client.available -or $setup.client.sha256 -notmatch '^[a-f0-9]{64}$' -or $setup.client.url -ne '/downloads/fanxin/windows-x64') { throw 'The verified Windows package is unavailable.' }
$homeDir = Join-Path $env:LOCALAPPDATA 'FanxinAgent'
$ancestorPath=$homeDir
while ($ancestorPath) {
    if ((Test-Path -LiteralPath $ancestorPath) -and ((Get-Item -LiteralPath $ancestorPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Choose a local user installation without junctions or symlinks.' }
    $ancestorPath=Split-Path -Parent $ancestorPath
}
New-Item -ItemType Directory -Path $homeDir -Force | Out-Null
$settings = Join-Path $homeDir 'settings.json'
$oldSettings = if (Test-Path -LiteralPath $settings) { Get-Content -LiteralPath $settings -Raw | ConvertFrom-Json } else { $null }
if ($oldSettings -and $oldSettings.FanxinUrl -ne $FanxinUrl) { throw 'This installation belongs to another Fanxin origin. Credentials were not sent. Use its original installer.' }
$owner = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
& icacls $homeDir /inheritance:r /grant:r "${owner}:(OI)(CI)F" | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Cannot protect the local installation.' }
$configFile = Join-Path $homeDir 'enrollment.json'
if (Test-Path -LiteralPath $configFile) {
    $savedConfig = Get-Content -LiteralPath $configFile -Raw | ConvertFrom-Json
    try { Invoke-RestMethod "$FanxinUrl/cli/fanxin/workspaces" -Headers @{Authorization='Bearer '+$savedConfig.credential} -TimeoutSec 20 | Out-Null }
    catch {
        if ([int]$_.Exception.Response.StatusCode -ne 401) { throw 'Cannot verify the existing identity. Retry when Fanxin is reachable; local credentials were preserved.' }
        $oldName = 'FanxinAgent-' + ([guid]$savedConfig.device_id).ToString()
        $oldTask = Get-ScheduledTask -TaskName $oldName -ErrorAction SilentlyContinue
        if ($oldTask -and $oldTask.State -eq 'Running') {
            & (Join-Path $oldSettings.Package 'Control-Fanxin.ps1') -Action Stop
        }
        if ($oldTask) { Unregister-ScheduledTask -TaskName $oldName -Confirm:$false }
        Remove-Item -LiteralPath $configFile
        Write-Output 'The previous host identity is no longer valid. Pair this computer again; native configurations are preserved.'
    }
}
$versions = Join-Path $homeDir 'versions'
New-Item -ItemType Directory -Path $versions -Force | Out-Null
if ((Get-Item -LiteralPath $versions -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Client versions cannot use a junction or symlink.' }
$packageDir = Join-Path $versions $setup.client.sha256
if (-not (Test-Path -LiteralPath $packageDir)) {
    $stage = Join-Path $homeDir ([guid]::NewGuid().ToString())
    $extract = Join-Path $stage 'package'
    New-Item -ItemType Directory -Path $stage | Out-Null
    try {
        $cachedVersions = @(Get-ChildItem -LiteralPath $versions -Directory -Force | Where-Object {
            $_.Name -match '^[a-f0-9]{64}$' -and -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)
        } | Sort-Object LastWriteTimeUtc -Descending)
        $base = $cachedVersions | Where-Object { $_.FullName -eq $oldSettings.Package } | Select-Object -First 1
        if (-not $base) { $base = $cachedVersions | Select-Object -First 1 }
        $reuse = @{}
        $changedCount = 0
        $downloadBytes = 0L
        if ($base -and $setup.client.files) {
            $names = @{}
            foreach ($file in $setup.client.files) {
                if ($file.name -notmatch '^[a-zA-Z0-9][a-zA-Z0-9._-]{0,100}$' -or $file.name.EndsWith('.') -or
                    $file.sha256 -notmatch '^[a-f0-9]{64}$' -or $file.bytes -lt 0 -or $names.ContainsKey($file.name)) {
                    throw 'Invalid client update manifest.'
                }
                $names[$file.name] = $true
                $path = Join-Path $base.FullName $file.name
                $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
                if ($item -and -not $item.PSIsContainer -and -not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -and
                    $item.Length -eq $file.bytes -and (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -eq $file.sha256) {
                    $reuse[$file.name] = $path
                } else {
                    $changedCount++
                    $downloadBytes += $file.bytes
                }
            }
        }
        if ($reuse.Count -and $downloadBytes -lt $setup.client.bytes) {
            Write-Output ("Updating Fanxin: downloading {0} changed files ({1} bytes)." -f $changedCount, $downloadBytes)
            New-Item -ItemType Directory -Path $extract | Out-Null
            foreach ($file in $setup.client.files) {
                $target = Join-Path $extract $file.name
                if ($reuse.ContainsKey($file.name)) {
                    Copy-Item -LiteralPath $reuse[$file.name] -Destination $target
                } else {
                    $name = [uri]::EscapeDataString($file.name)
                    Invoke-WebRequest "$FanxinUrl$($setup.client.url)?release=$($setup.client.sha256)&file=$name" -OutFile $target -UseBasicParsing
                }
                if ((Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -ne $file.sha256) {
                    throw "Update file hash mismatch: $($file.name). The installed version was preserved."
                }
            }
        } else {
            $archive = Join-Path $stage 'client.zip'
            Write-Output 'Downloading and verifying the full Fanxin package...'
            Invoke-WebRequest "$FanxinUrl$($setup.client.url)" -OutFile $archive -UseBasicParsing
            if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $setup.client.sha256) { throw 'Package hash mismatch. Installation stopped.' }
            Expand-Archive -LiteralPath $archive -DestinationPath $extract
        }
        if (-not (Test-Path -LiteralPath (Join-Path $extract 'Start-Runner.ps1') -PathType Leaf)) { throw 'Invalid client package.' }
        [IO.Directory]::Move($extract, $packageDir)
    } finally {
        [IO.Directory]::Delete($stage, $true)
    }
}
if ((Get-Item -LiteralPath $packageDir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'The client version cannot use a junction or symlink.' }
$launcher = Join-Path $packageDir 'Start-Runner.ps1'
if ((Get-Item -LiteralPath $launcher -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'The Runner launcher cannot use a junction or symlink.' }
if (-not (Test-Path -LiteralPath $configFile)) {
    $pair = Invoke-RestMethod "$FanxinUrl/cli/fanxin/pair" -Method Post -ContentType 'application/json' -Body (@{name=$env:COMPUTERNAME}|ConvertTo-Json)
    $verify = [uri]$pair.verification_uri
    if ($verify.GetLeftPart([UriPartial]::Authority) -ne $FanxinUrl -or $verify.AbsolutePath -ne '/machines') { throw 'Unexpected pairing destination.' }
    Write-Output ('Open Fanxin and confirm the matching code: ' + $pair.user_code)
    Write-Output $pair.verification_uri
    Start-Process $pair.verification_uri
    $deadline = (Get-Date).AddSeconds([Math]::Min(600,[int]$pair.expires_in))
    do {
        Start-Sleep -Seconds 5
        $reply = Invoke-RestMethod "$FanxinUrl/cli/fanxin/pair/poll" -Method Post -ContentType 'application/json' -Body (@{device_code=$pair.device_code}|ConvertTo-Json) -TimeoutSec 20
        if ($reply.state -eq 'approved') {
            if ($reply.enrollment.credential -notmatch '^[A-Za-z0-9_-]{43}$') { throw 'Invalid enrollment response.' }
            $reply.enrollment | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $configFile -Encoding UTF8
            break
        }
    } while ((Get-Date) -lt $deadline)
    if (-not (Test-Path -LiteralPath $configFile)) { throw 'Pairing expired. Run the installer again.' }
    $pair = $null; $reply = $null
}
# Keep identity/config independent of runtime versions, including after a repair or update.
$config = Get-Content -LiteralPath $configFile -Raw | ConvertFrom-Json
$deviceId = ([guid]$config.device_id).ToString()
$taskName = 'FanxinAgent-' + $deviceId
$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing -and $existing.State -eq 'Running') {
    if ($oldSettings.Package -eq $packageDir) { Write-Output 'Fanxin is already running. Return to the management page.'; return }
    $state = Invoke-RestMethod "$FanxinUrl/cli/fanxin/manager" -Headers @{Authorization='Bearer ' + $config.credential} -TimeoutSec 20
    if ($state.busy) { throw 'Finish active tasks before updating this client. The existing client was left running.' }
    New-Item -ItemType File -Path (Join-Path $homeDir 'private/stop-request') -Force | Out-Null
    $deadline = (Get-Date).AddSeconds(40)
    do {
        Start-Sleep -Seconds 1
        $status = Get-Content -LiteralPath (Join-Path $homeDir 'private/manager-status.json') -Raw | ConvertFrom-Json
    } while ($status.state -ne 'stopped' -and (Get-Date) -lt $deadline)
    if ($status.state -ne 'stopped') { throw 'Existing manager stop was not confirmed. Update stopped.' }
} elseif ($oldSettings.Package -and $oldSettings.Package -ne $packageDir) {
    $lockFile = Join-Path $homeDir 'private/manager.lock'
    if (Test-Path -LiteralPath $lockFile) {
        try { [IO.File]::Open($lockFile, 'Open', 'Read', 'None').Dispose() }
        catch [IO.IOException] { throw 'Update downloaded. Finish active tasks, stop Fanxin in its original window, and run the installer again.' }
    }
}
@{FanxinUrl=$FanxinUrl;Package=$packageDir;Enrollment=$configFile}|ConvertTo-Json|Set-Content -LiteralPath $settings -Encoding UTF8
function Remove-OldClientVersions([string]$VersionsDirectory, [string[]]$Keep) {
    # Keep the new release and the one that was running before it (for rollback); remove older release folders.
    # Never touch a folder that still has a running hapi.exe, contains a link, or is not a release-hash name.
    $running = @(Get-Process -Name hapi -ErrorAction SilentlyContinue | ForEach-Object { try { $_.Path } catch { $null } } | Where-Object { $_ })
    $keepPaths = @($Keep | Where-Object { $_ } | ForEach-Object { [IO.Path]::GetFullPath($_).TrimEnd('\') })
    foreach ($folder in @(Get-ChildItem -LiteralPath $VersionsDirectory -Directory -Force -ErrorAction SilentlyContinue)) {
        if ($folder.Name -notmatch '^[a-f0-9]{64}$' -or ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint)) { continue }
        if ($keepPaths -contains $folder.FullName.TrimEnd('\')) { continue }
        if ($running | Where-Object { $_ -like ($folder.FullName + '\*') }) { continue }
        if (Get-ChildItem -LiteralPath $folder.FullName -Recurse -Force -ErrorAction SilentlyContinue | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint }) { continue }
        try { Remove-Item -LiteralPath $folder.FullName -Recurse -Force -ErrorAction Stop }
        catch { Write-Warning ('Could not remove the old client version ' + $folder.Name.Substring(0,12) + ': ' + $_.Exception.Message) }
    }
}
Remove-OldClientVersions -VersionsDirectory $versions -Keep @($packageDir, $oldSettings.Package)
$common = "& '" + $launcher.Replace("'","''") + "' -EnrollmentFile '" + $configFile.Replace("'","''") + "' -FanxinUrl '" + $FanxinUrl.Replace("'","''") + "' -PrivateDirectory '" + (Join-Path $homeDir 'private').Replace("'","''") + "' -Managed"
if (-not $PSBoundParameters.ContainsKey('Background')) { $Background = if ($existing) {$true} else {(Read-Host 'Run in the background when you sign in? [y/N]') -eq 'y'} }
if ($Background) {
    $taskName = 'FanxinAgent-' + $deviceId
    # A Task Scheduler PowerShell has no console: anything the manager writes there ends it at once (exit -1),
    # and -EncodedCommand tasks failed the same way. Send every stream to a log file instead.
    New-Item -ItemType Directory -Path (Join-Path $homeDir 'private') -Force | Out-Null
    $managerLog = (Join-Path $homeDir 'private\manager.log').Replace("'","''")
    $taskCommand = "try { $common *>&1 | Out-File -LiteralPath '$managerLog' } catch { 'ERR ' + `$_.Exception.Message | Out-File -LiteralPath '$managerLog' -Append }"
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -Command "' + $taskCommand + '"')
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $owner
    $principal = New-ScheduledTaskPrincipal -UserId $owner -LogonType Interactive -RunLevel Limited
    $taskSettings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    try {
        Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $taskSettings -Force | Out-Null
    } catch {
        Write-Warning ("Windows could not register the sign-in task: " + $_.Exception.Message)
        Write-Warning 'Starting Fanxin in this window. Keep it open to stay connected.'
        $Background = $false
    }
    if ($Background) {
        Start-ScheduledTask -TaskName $taskName
        Write-Output ('Background task started: ' + $taskName + '. Lock the PC rather than signing out; keep it awake.')
        return
    }
} elseif ($existing) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
}
& $launcher -EnrollmentFile $configFile -FanxinUrl $FanxinUrl -PrivateDirectory (Join-Path $homeDir 'private') -Managed

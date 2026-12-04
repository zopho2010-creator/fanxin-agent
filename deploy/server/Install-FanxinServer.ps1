<#
.SYNOPSIS
  Installs the Fanxin server (Gateway + HAPI Hub) on this Windows PC.

.DESCRIPTION
  Run it from a checkout of this repository:  powershell -ExecutionPolicy Bypass -File deploy\server\Install-FanxinServer.ps1
  It
    1. checks Git and Python 3.11+ (and, with -Tailscale, that Tailscale is connected with HTTPS certificates on);
    2. creates a Python environment and installs the Gateway's requirements;
    3. downloads the pinned HAPI 0.35.0 release and source, verifies the release hash, applies the Fanxin patch and
       installs the Hub's dependencies;
    4. writes start-fanxin.ps1 and registers a per-user logon task that keeps the Hub and the Gateway running;
    5. with -Tailscale, runs `tailscale serve` so the Gateway has an HTTPS address that only your tailnet can reach;
    6. prints the address and the generated login password.
  Nothing is installed system-wide and nothing needs administrator rights. How other computers and phones reach the
  server is your choice (see docs/intro/setup.html): only this PC (default), your tailnet (-Tailscale), or your own
  HTTPS address in front of the Gateway (-PublicUrl, for example a reverse proxy or a tunnel). The Gateway always
  listens on 127.0.0.1 only; whatever publishes it must forward to that port.

  Other computers join afterwards: open the server's HTTPS address, go to Machines > Add machine and run the command
  shown there.

.PARAMETER Root        Where the server's data, environment and HAPI files live. Default: %LOCALAPPDATA%\Fanxin\server
.PARAMETER Port        The Gateway's local port. Default 8000.
.PARAMETER HubPort     The Hub's local port. Default 3906.
.PARAMETER ClientPackage  A Windows client package (.zip file or https URL) to hand to the computers that join. Without it
                       the server still runs, but other computers cannot be added until a package is placed in <Root>\clients.
.PARAMETER ClientPackageSha256  Required with a custom -ClientPackage that is not the pinned official release.
.PARAMETER Tailscale   Publish the Gateway to your tailnet: requires Tailscale connected with HTTPS certificates; runs
                       `tailscale serve --bg <Port>` (undo with `tailscale serve reset`).
.PARAMETER PublicUrl   The https address that reaches the Gateway through your own reverse proxy or tunnel, for example
                       https://fanxin.example.com. Fanxin uses it in the install command for other computers.
                       Without -Tailscale and -PublicUrl the server is only usable at http://localhost:<Port>.
.PARAMETER NoStart     Install but do not start, and do not register the logon task.
.PARAMETER Plan        Print what would be done and stop. Changes nothing.
#>
param(
    [string]$Root = (Join-Path $env:LOCALAPPDATA 'Fanxin\server'),
    [int]$Port = 8000,
    [int]$HubPort = 3906,
    [string]$ClientPackage,
    [string]$ClientPackageSha256,
    [switch]$Tailscale,
    [string]$PublicUrl,
    [switch]$NoStart,
    [switch]$Plan
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# ---- pinned inputs (same as deploy/hapi/README.md) ----
$HapiVersion = '0.35.0'
$HapiCommit = '06d9e51f5c6a3812ddf84bfdb4782596b392fbf1'
$HapiZipUrl = "https://github.com/tiann/hapi/releases/download/v$HapiVersion/hapi-win32-x64.zip"
$HapiZipSha256 = '7856afb690066f5f193f272544e4e49d1a3ab2c9f3f6879667aa406aceba9a17'
$HapiSourceUrl = "https://github.com/tiann/hapi/archive/$HapiCommit.tar.gz"
$PinnedClient = @{ filename = 'Fanxin-HAPI-Windows-0.35.0-fanxin1-open1.zip'; sha256 = '66850c21c42617afc05a6faea94109d3abb9adc00082b0a697cc8335004100e4' }

$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
function Say($text) { Write-Host ('==> ' + $text) -ForegroundColor Cyan }
function Fail($text) { Write-Host ('xx  ' + $text) -ForegroundColor Red; exit 1 }
function Step($text, [scriptblock]$action) { Say $text; if (-not $Plan) { & $action } }
function Hash($path) { (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() }
function Download($url, $target) { Invoke-WebRequest -Uri $url -OutFile $target -UseBasicParsing }

if (-not (Test-Path (Join-Path $repo 'gateway\app.py'))) { Fail "Run this script from a Fanxin checkout (gateway\app.py not found next to deploy\)." }
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT -or -not [Environment]::Is64BitOperatingSystem) { Fail 'This installer needs 64-bit Windows.' }
if ($Port -eq $HubPort -or $Port -lt 1 -or $Port -gt 65535 -or $HubPort -lt 1 -or $HubPort -gt 65535) { Fail 'Choose two different ports between 1 and 65535.' }

# ---- 1. prerequisites ----
Say 'Checking prerequisites'
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Fail 'Git is missing. Install it:  winget install --id Git.Git' }
# Windows' own bsdtar; a GNU tar from Git's PATH reads C:\... as a remote host.
$tar = Join-Path $env:SystemRoot 'System32\tar.exe'
if (-not (Test-Path $tar)) { Fail 'tar.exe is missing (it ships with Windows 10 1803 and later).' }
$python = $null
foreach ($candidate in @(@('py', '-3.13'), @('py', '-3.12'), @('py', '-3.11'), @('python'), @('python3'))) {
    if (-not (Get-Command $candidate[0] -ErrorAction SilentlyContinue)) { continue }
    try {
        $arguments = @($candidate | Select-Object -Skip 1) + @('-c', 'import sys;print(sys.version_info[0]*100+sys.version_info[1])')
        $version = [int](& $candidate[0] @arguments 2>$null | Select-Object -First 1)
        if ($version -ge 311) { $python = $candidate; break }
    } catch { }
}
if (-not $python) { Fail 'Python 3.11 or newer is missing. Install it:  winget install --id Python.Python.3.12' }
Write-Host ('    Python: ' + ($python -join ' '))

$tsExe = $null
$address = "http://localhost:$Port"
if ($PublicUrl) {
    if ($Tailscale) { Fail 'Choose either -Tailscale or -PublicUrl.' }
    $uri = [uri]$PublicUrl
    if ($uri.Scheme -ne 'https' -or $uri.AbsolutePath -ne '/' -or $uri.Query -or $uri.UserInfo) { Fail 'Give -PublicUrl as an https origin without a path, for example https://fanxin.example.com' }
    $address = $uri.GetLeftPart([UriPartial]::Authority)
}
if ($Tailscale) {
    $tsExe = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
    if (-not $tsExe) { foreach ($p in @("$env:ProgramFiles\Tailscale\tailscale.exe", "${env:ProgramFiles(x86)}\Tailscale\tailscale.exe")) { if (Test-Path $p) { $tsExe = $p; break } } }
    if (-not $tsExe) { Fail 'Tailscale is missing. Install it from https://tailscale.com/download (or:  winget install --id Tailscale.Tailscale), sign in, then run this script again. To use Fanxin only on this PC, pass -SkipNetwork.' }
    try { $status = (& $tsExe status --json) -join "`n" | ConvertFrom-Json } catch { Fail 'Cannot read Tailscale status. Open Tailscale and sign in, then run this script again.' }
    if ($status.BackendState -ne 'Running') { Fail ('Tailscale is not connected (state: ' + $status.BackendState + '). Open Tailscale, sign in and connect, then run this script again.') }
    $dns = ([string]$status.Self.DNSName).TrimEnd('.')
    if (-not $dns) { Fail 'This device has no MagicDNS name. Turn on MagicDNS at https://login.tailscale.com/admin/dns' }
    if (-not $status.CertDomains -or $status.CertDomains.Count -eq 0) { Fail 'HTTPS certificates are off for your tailnet. Turn on "HTTPS Certificates" at https://login.tailscale.com/admin/dns, then run this script again. (The login cookie needs HTTPS.)' }
    $address = "https://$dns"
    Write-Host "    Address: $address"
}

$paths = @{
    venv = Join-Path $Root 'venv'; hapi = Join-Path $Root 'hapi'; source = Join-Path $Root 'hapi\source'; base = Join-Path $Root 'base'
    clients = Join-Path $Root 'clients'; logs = Join-Path $Root 'logs'; secrets = Join-Path $Root 'secrets'
}
if ($Plan) {
    Say 'Plan (nothing is changed):'
    @("create $Root with venv, hapi, base, clients, logs, secrets",
      "pip install -r gateway\requirements.txt",
      "download $HapiZipUrl (sha256 $HapiZipSha256) and $HapiSourceUrl, apply deploy\hapi\upstream.patch, install the Hub's dependencies",
      "write $Root\start-fanxin.ps1 and register the per-user task FanxinServer",
      $(if ($Tailscale) { "tailscale serve --bg $Port  ->  $address" } elseif ($PublicUrl) { "no network changes; your reverse proxy or tunnel must forward $address to http://127.0.0.1:$Port" } else { 'no network changes; only http://localhost:' + $Port }),
      $(if ($ClientPackage) { "client package: $ClientPackage" } else { "client package: none given; place $($PinnedClient.filename) in $Root\clients" })) | ForEach-Object { Write-Host ('    - ' + $_) }
    exit 0
}

# ---- 2. folders and Python environment ----
Say 'Creating folders and the Python environment'
foreach ($p in $paths.Values) { New-Item -ItemType Directory -Force -Path $p | Out-Null }
if (-not (Test-Path (Join-Path $paths.venv 'Scripts\python.exe'))) {
    $arguments = @($python | Select-Object -Skip 1) + @('-m', 'venv', $paths.venv)
    & $python[0] @arguments
    if ($LASTEXITCODE -ne 0) { Fail 'Cannot create the Python environment.' }
}
$venvPython = Join-Path $paths.venv 'Scripts\python.exe'
& $venvPython -m pip install --quiet --disable-pip-version-check -r (Join-Path $repo 'gateway\requirements.txt')
if ($LASTEXITCODE -ne 0) { Fail 'Cannot install the Gateway requirements.' }

# ---- 3. HAPI ----
$hapiExe = Join-Path $paths.hapi 'hapi.exe'
if (-not (Test-Path $hapiExe)) {
    Say "Downloading HAPI $HapiVersion"
    $zip = Join-Path $paths.hapi 'hapi-win32-x64.zip'
    Download $HapiZipUrl $zip
    if ((Hash $zip) -ne $HapiZipSha256) { Remove-Item $zip -Force; Fail 'The downloaded HAPI release does not match the pinned hash. Nothing was installed.' }
    Expand-Archive -LiteralPath $zip -DestinationPath $paths.hapi -Force
    Remove-Item $zip -Force
    if (-not (Test-Path $hapiExe)) { Fail 'hapi.exe was not found in the HAPI release archive.' }
}
if (-not (Test-Path (Join-Path $paths.source 'hub\src\index.ts'))) {
    Say 'Downloading and patching the HAPI source'
    $tarball = Join-Path $paths.hapi 'source.tar.gz'
    $staging = Join-Path $paths.hapi 'source-staging'
    if (Test-Path $staging) { Remove-Item $staging -Recurse -Force }
    New-Item -ItemType Directory -Path $staging | Out-Null
    Download $HapiSourceUrl $tarball
    # cli/.cursorrules is a symlink, which an ordinary Windows user cannot create; nothing here uses it.
    & $tar -xzf $tarball -C $staging --strip-components 1 --exclude '*/.cursorrules'
    if ($LASTEXITCODE -ne 0) { Fail 'Cannot unpack the HAPI source.' }
    Remove-Item $tarball -Force
    $patch = Join-Path $repo 'deploy\hapi\upstream.patch'
    Push-Location $staging
    try {
        & git apply --check $patch
        if ($LASTEXITCODE -ne 0) { Fail 'The Fanxin patch does not apply to the downloaded HAPI source.' }
        & git apply $patch
        if ($LASTEXITCODE -ne 0) { Fail 'Cannot apply the Fanxin patch.' }
    } finally { Pop-Location }
    if (Test-Path $paths.source) { Remove-Item $paths.source -Recurse -Force }
    Move-Item $staging $paths.source
}
Say 'Installing the Hub dependencies (this takes a minute)'
$env:BUN_BE_BUN = '1'
Push-Location $paths.source
try {
    & $hapiExe install --frozen-lockfile --filter hapi-hub --filter '@hapi/protocol' 2>&1 | Out-Host
    if ($LASTEXITCODE -ne 0) { Fail 'Cannot install the Hub dependencies.' }
} finally { Pop-Location; Remove-Item Env:BUN_BE_BUN -ErrorAction SilentlyContinue }

# ---- 4. secrets, pages, client package ----
$hubTokenFile = Join-Path $paths.secrets 'hub-token.txt'
if (-not (Test-Path $hubTokenFile)) {
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_') | Set-Content -LiteralPath $hubTokenFile -Encoding ascii -NoNewline
    & icacls $hubTokenFile /inheritance:r /grant:r ($env:USERNAME + ':F') | Out-Null
}
# The Gateway serves its pages from <base>\pwa; link them to this checkout so updating the checkout updates the pages.
$pwaLink = Join-Path $paths.base 'pwa'
if (-not (Test-Path $pwaLink)) { New-Item -ItemType Junction -Path $pwaLink -Target (Join-Path $repo 'pwa') | Out-Null }

$clientState = 'none'
if ($ClientPackage) {
    Say 'Installing the client package'
    $name = if ($ClientPackage -match '^https://') { [IO.Path]::GetFileName(([uri]$ClientPackage).AbsolutePath) } else { [IO.Path]::GetFileName($ClientPackage) }
    if ($name -notmatch '^[A-Za-z0-9._-]+\.zip$') { Fail 'The client package must be a .zip file with a plain name.' }
    $target = Join-Path $paths.clients $name
    if ($ClientPackage -match '^https://') { Download $ClientPackage $target } else { Copy-Item -LiteralPath $ClientPackage -Destination $target -Force }
    $actual = Hash $target
    $expected = if ($ClientPackageSha256) { $ClientPackageSha256.ToLowerInvariant() } elseif ($name -eq $PinnedClient.filename) { $PinnedClient.sha256 } else { '' }
    if (-not $expected) { Remove-Item $target -Force; Fail 'Give -ClientPackageSha256 for a client package that is not the pinned official release.' }
    if ($actual -ne $expected) { Remove-Item $target -Force; Fail 'The client package does not match its SHA-256. It was removed.' }
    @{ filename = $name; bytes = (Get-Item $target).Length; sha256 = $actual; version = 'custom' } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $paths.clients 'client.json') -Encoding utf8
    $clientState = $name
}

# ---- 5. start script and logon task ----
$start = Join-Path $Root 'start-fanxin.ps1'
$template = @'
# Generated by Install-FanxinServer.ps1. Keeps the Hub and the Gateway running; stop it with Stop-ScheduledTask FanxinServer.
$ErrorActionPreference = 'Continue'
$root = '__ROOT__'
$token = (Get-Content -LiteralPath (Join-Path $root 'secrets\hub-token.txt') -Raw).Trim()
function Start-Part($name, $file, $arguments, $directory, $environment) {
    $log = Join-Path $root ('logs\' + $name + '.log')
    $saved = @{}
    foreach ($key in $environment.Keys) { $saved[$key] = [Environment]::GetEnvironmentVariable($key, 'Process'); [Environment]::SetEnvironmentVariable($key, $environment[$key], 'Process') }
    try { Start-Process -FilePath $file -ArgumentList $arguments -WorkingDirectory $directory -WindowStyle Hidden -PassThru -RedirectStandardOutput $log -RedirectStandardError ($log + '.err') }
    finally { foreach ($key in $saved.Keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key], 'Process') } }
}
$hubEnv = @{ BUN_BE_BUN = '1'; CLI_API_TOKEN = $token; HAPI_HOME = (Join-Path $root 'hapi\home'); HAPI_LISTEN_HOST = '127.0.0.1'
             HAPI_LISTEN_PORT = '__HUBPORT__'; HAPI_ANDROID_PUSH = 'off'; HAPI_IOS_PUSH = 'off'; TELEGRAM_NOTIFICATION = 'false' }
New-Item -ItemType Directory -Force -Path $hubEnv.HAPI_HOME | Out-Null
$gatewayEnv = @{ FANXIN_BASE = (Join-Path $root 'base'); FANXIN_HAPI_URL = 'http://127.0.0.1:__HUBPORT__'; FANXIN_HAPI_TOKEN = $token
                 FANXIN_HAPI_CLIENT_DIRECTORY = (Join-Path $root 'clients'); FANXIN_PUBLIC_URL = '__PUBLICURL__'; FANXIN_PORT = '__PORT__' }
$parts = @{
    hub = @{ file = (Join-Path $root 'hapi\hapi.exe'); arguments = '--no-env-file ./hub/src/index.ts'; directory = (Join-Path $root 'hapi\source'); environment = $hubEnv }
    gateway = @{ file = (Join-Path $root 'venv\Scripts\python.exe'); arguments = '-m uvicorn app:app --host 127.0.0.1 --port __PORT__ --proxy-headers --forwarded-allow-ips 127.0.0.1 --timeout-keep-alive 130'
                 directory = '__REPO__\gateway'; environment = $gatewayEnv }
}
$running = @{}
while ($true) {
    foreach ($name in 'hub', 'gateway') {
        if (-not $running[$name] -or $running[$name].HasExited) {
            $part = $parts[$name]
            $running[$name] = Start-Part $name $part.file $part.arguments $part.directory $part.environment
            Start-Sleep -Seconds 2
        }
    }
    Start-Sleep -Seconds 5
}
'@
$template = $template.Replace('__ROOT__', $Root.Replace("'", "''")).Replace('__REPO__', $repo.Replace("'", "''")).Replace('__PORT__', [string]$Port).Replace('__HUBPORT__', [string]$HubPort).Replace('__PUBLICURL__', $address)
Set-Content -LiteralPath $start -Value $template -Encoding utf8

if ($NoStart) {
    Say "Installed. Start it with:  powershell -File '$start'"
} else {
    Say 'Registering the logon task and starting the server'
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $start + '"')
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName 'FanxinServer' -Action $action -Trigger $trigger -Settings $settings -Description 'Fanxin Gateway and Hub' -Force | Out-Null
    Stop-ScheduledTask -TaskName 'FanxinServer' -ErrorAction SilentlyContinue
    Start-ScheduledTask -TaskName 'FanxinServer'
    $passwordFile = Join-Path $paths.base 'data\admin-password.txt'
    $ready = $false
    for ($i = 0; $i -lt 60; $i++) {
        try { Invoke-WebRequest -Uri "http://127.0.0.1:$Port/login" -UseBasicParsing -TimeoutSec 3 | Out-Null; $ready = $true; break } catch { Start-Sleep -Seconds 2 }
    }
    if (-not $ready) { Fail "The Gateway did not answer on port $Port. See the logs in $($paths.logs)." }
    if ($tsExe) {
        Say 'Publishing the Gateway to your tailnet'
        & $tsExe serve --bg $Port
        if ($LASTEXITCODE -ne 0) { Write-Host "    tailscale serve failed. Run it yourself:  tailscale serve --bg $Port" -ForegroundColor Yellow }
    }
}

Write-Host ''
Write-Host 'Fanxin server is installed.' -ForegroundColor Green
Write-Host "  Address : $address"
$passwordFile = Join-Path $paths.base 'data\admin-password.txt'
if (Test-Path $passwordFile) {
    Write-Host ('  Password: ' + (Get-Content -LiteralPath $passwordFile -Raw).Trim() + '   (change it in the account menu, then delete ' + $passwordFile + ')')
} else { Write-Host ('  Password: it is created the first time the server starts; read it from ' + $passwordFile) }
if ($clientState -eq 'none') {
    Write-Host "  Client  : no client package yet. Other computers cannot join until you put $($PinnedClient.filename) in $($paths.clients)" -ForegroundColor Yellow
    Write-Host '            and re-run this script with -ClientPackage <file or https URL>.'
} else { Write-Host "  Client  : $clientState" }
Write-Host ''
if ($address -like 'http://localhost*') {
    Write-Host 'This address only works on this PC. To reach it from other computers or a phone, see docs/intro/setup.html'
    Write-Host '(re-run with -Tailscale or -PublicUrl).'
} else {
    Write-Host 'To add another computer: open the address above in its browser, go to Machines > Add machine'
    Write-Host 'and run the PowerShell command shown.'
}

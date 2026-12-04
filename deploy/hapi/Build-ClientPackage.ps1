param(
    [Parameter(Mandatory=$true)][string]$SourceOffer,
    [Parameter(Mandatory=$true)][string]$BunArchive,
    [Parameter(Mandatory=$true)][string]$OutputDirectory
)
$ErrorActionPreference = 'Stop'
if (Test-Path -LiteralPath $OutputDirectory) { throw 'Choose a new output directory; existing packages are never overwritten.' }
if ((Get-FileHash -LiteralPath $BunArchive).Hash.ToLowerInvariant() -ne 'cd2c0fccc78f3ede1f50ca827a15f063eda13d4d150a3d0674f4f6e323d864a5') { throw 'Wrong Bun 1.4.4 Windows x64 build archive.' }
$sourceManifest = Get-Content -LiteralPath (Join-Path (Split-Path $SourceOffer) 'manifest.json') -Raw | ConvertFrom-Json
$expected = @($sourceManifest | Where-Object { $_.File -eq 'source-offer.tar.gz' })
if ($expected.Count -ne 1 -or (Get-FileHash -LiteralPath $SourceOffer).Hash -ne $expected[0].Hash) { throw 'Corresponding source archive hash mismatch.' }
New-Item -ItemType Directory -Path $OutputDirectory | Out-Null
$output = (Resolve-Path -LiteralPath $OutputDirectory).Path
$build = $output + '.build'
if (Test-Path -LiteralPath $build) { throw 'Build workspace already exists.' }
New-Item -ItemType Directory -Path $build | Out-Null
& tar -xf $SourceOffer -C $build
if ($LASTEXITCODE -ne 0) { throw 'Cannot extract fixed patched source.' }
$version = Get-Content -LiteralPath (Join-Path $build 'version.json') -Raw | ConvertFrom-Json
if ($version.Commit -ne '06d9e51f5c6a3812ddf84bfdb4782596b392fbf1') { throw 'Wrong source commit.' }
if ((Get-Content -LiteralPath (Join-Path $build 'source/cli/src/fanxinRedact.cjs') -Raw).Replace("`r`n","`n") -ne (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'redact.cjs') -Raw).Replace("`r`n","`n")) { throw 'Compiled redaction source mismatch.' }
Expand-Archive -LiteralPath $BunArchive -DestinationPath $build
$bun = Join-Path $build 'bun-windows-x64/bun.exe'
Push-Location -LiteralPath (Join-Path $build 'source')
try {
    & $bun install --frozen-lockfile --filter '@twsxtd/hapi' --filter hapi-hub --filter '@hapi/protocol'
    if ($LASTEXITCODE -ne 0) { throw 'Cannot install fixed build dependencies.' }
    Set-Location cli
    & $bun './scripts/build-executable.ts' --target bun-windows-x64 --outdir (Join-Path $build 'compiled')
    if ($LASTEXITCODE -ne 0) { throw 'Cannot compile patched original HAPI Runner.' }
} finally { Pop-Location }
$exe = Join-Path $OutputDirectory 'hapi.exe'
Copy-Item -LiteralPath (Join-Path $build 'compiled/bun-windows-x64/hapi.exe') -Destination $exe
$saved = @{}
foreach ($name in @('HAPI_HOME','CLI_API_TOKEN','FANXIN_HAPI_REDACTION_SELFTEST','BUN_BE_BUN')) { $saved[$name] = [Environment]::GetEnvironmentVariable($name,'Process') }
try {
    $env:HAPI_HOME = Join-Path $build 'probe'
    $env:CLI_API_TOKEN = 'disposable-build-redaction-probe'
    $env:FANXIN_HAPI_REDACTION_SELFTEST = '1'
    Remove-Item Env:BUN_BE_BUN -ErrorAction SilentlyContinue
    $probe = & $exe --version
    if ($LASTEXITCODE -ne 0 -or $probe -notcontains 'FANXIN_HAPI_REDACTION_OK') { throw 'Compiled CLI redaction self-test failed.' }
} finally { foreach ($name in $saved.Keys) { [Environment]::SetEnvironmentVariable($name,$saved[$name],'Process') } }
$script = (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'Start-Runner.ps1') -Raw).Replace('HAPI_EXE_SHA256',(Get-FileHash -LiteralPath $exe).Hash.ToLowerInvariant())
Set-Content -LiteralPath (Join-Path $OutputDirectory 'Start-Runner.ps1') -Value $script -Encoding utf8
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'CLIENT.md') -Destination (Join-Path $OutputDirectory 'README.md')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'redact.cjs') -Destination $OutputDirectory
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Import-ClaudeHistory.cjs') -Destination $OutputDirectory
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Agent-History.cjs') -Destination $OutputDirectory
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Claude-Usage.cjs') -Destination $OutputDirectory
foreach ($file in @('Manage-Runner.ps1','Scan-Agents.ps1','Find-AgentWorkspaces.ps1','Control-Fanxin.ps1','Install-Fanxin.ps1')) { Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $OutputDirectory }
Copy-Item -LiteralPath (Join-Path $build 'source/LICENSE') -Destination (Join-Path $OutputDirectory 'HAPI-LICENSE')
Copy-Item -LiteralPath $SourceOffer -Destination (Join-Path $OutputDirectory 'source-offer.tar.gz')
Get-ChildItem -LiteralPath $OutputDirectory -File | Get-FileHash -Algorithm SHA256 | Select-Object @{Name='File';Expression={Split-Path $_.Path -Leaf}},Hash | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $OutputDirectory 'manifest.json')
Write-Output 'Fixed-source HAPI client package created. Enrollment credentials are provisioned separately. Build workspace retained outside the package.'

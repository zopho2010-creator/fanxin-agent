param(
    [Parameter(Mandatory=$true)][string]$UpstreamCheckout,
    [Parameter(Mandatory=$true)][string]$LinuxArchive,
    [Parameter(Mandatory=$true)][string]$TunwgBinary,
    [Parameter(Mandatory=$true)][string]$OutputDirectory
)
$ErrorActionPreference = 'Stop'
if (Test-Path -LiteralPath $OutputDirectory) { throw 'Choose a new output directory; packages are never overwritten.' }
$commit = & git -C $UpstreamCheckout rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $commit -ne '06d9e51f5c6a3812ddf84bfdb4782596b392fbf1') { throw 'Wrong HAPI source commit.' }
if ((Get-FileHash -LiteralPath $LinuxArchive).Hash.ToLowerInvariant() -ne '60db88b70fcaf4b13ef01a85f1ddb38f8bfd99664c3cc0976a89b010367dd9be') { throw 'Wrong HAPI Linux archive.' }
if ((Get-FileHash -LiteralPath $TunwgBinary).Hash.ToLowerInvariant() -ne 'abb6538ee38a23353fe5e5a4ba74a9d597ef1ebacdbf147df2e19325ccb8c7e8') { throw 'Wrong tunwg input extracted from pinned HAPI Windows runtime.' }
New-Item -ItemType Directory -Path $OutputDirectory | Out-Null
$source = Join-Path $OutputDirectory 'source'
New-Item -ItemType Directory -Path $source | Out-Null
$archive = Join-Path $OutputDirectory 'hapi-source.tar'
& git -C $UpstreamCheckout archive --format=tar --output=$archive $commit -- hub shared package.json bun.lock tsconfig.base.json LICENSE AGENTS.md cli/src cli/scripts cli/tools cli/bin cli/package.json cli/tsconfig.json cli/bunfig.toml cli/NOTICE cli/LICENSE web/package.json website/package.json docs/package.json relay/package.json
if ($LASTEXITCODE -ne 0) { throw 'Cannot archive pinned source.' }
& tar -xf $archive -C $source
if ($LASTEXITCODE -ne 0) { throw 'Cannot extract pinned source.' }
& git -C $source apply --check (Join-Path $PSScriptRoot 'upstream.patch')
if ($LASTEXITCODE -ne 0) { throw 'Upstream patch does not match pinned source.' }
& git -C $source apply (Join-Path $PSScriptRoot 'upstream.patch')
if ($LASTEXITCODE -ne 0) { throw 'Cannot apply upstream patch.' }
Copy-Item -LiteralPath $TunwgBinary -Destination (Join-Path $source 'shared/tools/tunwg/tunwg-x64-win32.exe')
Remove-Item -LiteralPath $archive
& tar -xf $LinuxArchive -C $OutputDirectory
if ($LASTEXITCODE -ne 0) { throw 'Cannot extract pinned Linux binary.' }
foreach ($name in @('redact.cjs','upstream.patch','fanxin-hapi.service','gateway-hapi.conf','README.md','Build-ClientPackage.ps1','Build-ServerPackage.ps1','Start-Runner.ps1','Import-ClaudeHistory.cjs','Agent-History.cjs')) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $OutputDirectory
}
@{Release='0.35.0+fanxin.2';Commit=$commit;Runtime='Bun 1.4.4 from verified HAPI binary';DependencyInstall='BUN_BE_BUN=1 ../hapi install --frozen-lockfile --filter hapi-hub --filter @hapi/protocol';RawListener='127.0.0.1:3006'} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $OutputDirectory 'version.json')
& tar -czf (Join-Path $OutputDirectory 'source-offer.tar.gz') -C $OutputDirectory source upstream.patch redact.cjs README.md fanxin-hapi.service gateway-hapi.conf version.json Build-ClientPackage.ps1 Build-ServerPackage.ps1 Start-Runner.ps1 Import-ClaudeHistory.cjs Agent-History.cjs
if ($LASTEXITCODE -ne 0) { throw 'Cannot package the HAPI corresponding source and license.' }
$base = (Resolve-Path -LiteralPath $OutputDirectory).Path
Get-ChildItem -LiteralPath $base -Recurse -File | Get-FileHash -Algorithm SHA256 | Select-Object @{Name='File';Expression={[IO.Path]::GetRelativePath($base,$_.Path)}},Hash | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath (Join-Path $OutputDirectory 'manifest.json')
Write-Output 'Pinned server source package created; no credentials included.'

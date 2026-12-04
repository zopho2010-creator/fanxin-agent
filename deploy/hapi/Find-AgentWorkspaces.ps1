param(
    [Parameter(Mandatory=$true)][ValidateSet('codex','claude')][string]$Agent,
    [string]$CodexHome,
    [string]$ClaudeHome,
    [Parameter(Mandatory=$true)][string]$PrivateDirectory
)
$ErrorActionPreference = 'Stop'

function Get-LocalDirectory([string]$Path) {
    if ($Path -notmatch '^[A-Za-z]:[\\/]' -or $Path.Length -gt 4096 -or $Path -match '[\x00-\x1f]') { return }
    try {
        $full = [IO.Path]::GetFullPath($Path).TrimEnd('\','/')
        if ($full -match '^[A-Za-z]:$' -or [IO.DriveInfo]::new($full.Substring(0,3)).DriveType -ne [IO.DriveType]::Fixed) { return }
        $entry = Get-Item -LiteralPath $full -Force -ErrorAction Stop
        if (-not $entry.PSIsContainer) { return }
        for ($parent = $entry; $parent; $parent = $parent.Parent) {
            if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) { return }
        }
        $entry.FullName
    } catch { return }
}

$nativeHome = if ($Agent -eq 'codex') { $CodexHome } else { $ClaudeHome }
if (-not $nativeHome) { $nativeHome = Join-Path $env:USERPROFILE ('.' + $Agent) }
$privateHome = Join-Path $PrivateDirectory $Agent
$privatePrefix = $PrivateDirectory.TrimEnd('\','/') + '\'
$subdir = if ($Agent -eq 'codex') { 'sessions' } else { 'projects' }
$folderDepth = if ($Agent -eq 'codex') { 3 } else { 1 }
$folderFilter = if ($Agent -eq 'codex') { '^[0-9]{2,4}$' } else { '.' }
$fileFilter = if ($Agent -eq 'codex') { 'rollout-*.jsonl' } else { '*.jsonl' }
$seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
$clock = [Diagnostics.Stopwatch]::StartNew()
$read = 0
foreach ($homePath in @($nativeHome, $privateHome) | Select-Object -Unique) {
    $root = Get-LocalDirectory (Join-Path $homePath $subdir)
    if (-not $root) { continue }
    $pending = [Collections.Generic.Stack[object]]::new()
    $pending.Push(@{Path=$root; Depth=0})
    while ($pending.Count -and $seen.Count -lt 64 -and $read -lt 250 -and $clock.Elapsed.TotalSeconds -lt 20) {
        $folder = $pending.Pop()
        if ($folder.Depth -lt $folderDepth) {
            $children = Get-ChildItem -LiteralPath $folder.Path -Directory -Force -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -match $folderFilter -and -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) } |
                Sort-Object LastWriteTimeUtc | Select-Object -Last 64
            foreach ($child in $children) { $pending.Push(@{Path=$child.FullName; Depth=$folder.Depth+1}) }
            continue
        }
        $files = Get-ChildItem -LiteralPath $folder.Path -Filter $fileFilter -File -Force -ErrorAction SilentlyContinue |
            Where-Object { -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) } |
            Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 64
        foreach ($file in $files) {
            if ($seen.Count -ge 64 -or $read -ge 250 -or $clock.Elapsed.TotalSeconds -ge 20) { break }
            $read++
            $stream = $null
            try {
                # Read only a bounded prefix to find the cwd field, never return session content.
                $stream = [IO.File]::Open($file.FullName, 'Open', 'Read', 'ReadWrite')
                $reader = [IO.StreamReader]::new($stream)
                $buffer = New-Object char[] 131072
                $length = $reader.ReadBlock($buffer, 0, $buffer.Length)
                $lines = [string]::new($buffer, 0, $length) -split '\r?\n'
                foreach ($line in $lines | Select-Object -First 32) {
                    try { $record = ConvertFrom-Json -InputObject $line -ErrorAction Stop } catch { continue }
                    $cwd = if ($Agent -eq 'claude') { $record.cwd } elseif ($record.type -eq 'session_meta') { $record.payload.cwd }
                    if ($cwd -isnot [string]) { continue }
                    $project = Get-LocalDirectory $cwd
                    if ($project -and $project -ne $env:USERPROFILE -and $project -ne $PrivateDirectory -and
                        -not $project.StartsWith($privatePrefix,[StringComparison]::OrdinalIgnoreCase) -and
                        $seen.Add($project)) { $project }
                    break
                }
            } catch { continue }
            finally { if ($stream) { $stream.Dispose() } }
        }
    }
}

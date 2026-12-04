# Read executable metadata only. No install, login, ACP session or project scan.
# A private job contains only probes started here; closing it kills their descendants too.
if (-not ('FanxinProbeJob' -as [type])) {
    Add-Type -TypeDefinition @"
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
public sealed class FanxinProbeJob : IDisposable {
    [StructLayout(LayoutKind.Sequential)] struct BasicLimits {
        public long ProcessTime, JobTime;
        public uint Flags;
        public UIntPtr MinimumWorkingSet, MaximumWorkingSet;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint Priority, Scheduling;
    }
    [StructLayout(LayoutKind.Sequential)] struct IoCounters { public ulong A,B,C,D,E,F; }
    [StructLayout(LayoutKind.Sequential)] struct ExtendedLimits {
        public BasicLimits Basic; public IoCounters Io;
        public UIntPtr ProcessMemory, JobMemory, PeakProcessMemory, PeakJobMemory;
    }
    [DllImport("kernel32.dll", SetLastError=true)] static extern IntPtr CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool SetInformationJobObject(IntPtr job, int kind, ref ExtendedLimits limits, int size);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    IntPtr handle;
    public FanxinProbeJob() {
        handle=CreateJobObject(IntPtr.Zero,null);
        if(handle==IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
        var limits=new ExtendedLimits(); limits.Basic.Flags=0x2000;
        if(!SetInformationJobObject(handle,9,ref limits,Marshal.SizeOf(limits))) {
            int error=Marshal.GetLastWin32Error(); Dispose(); throw new Win32Exception(error);
        }
    }
    public void Add(Process process) {
        if(!AssignProcessToJobObject(handle,process.Handle)) throw new Win32Exception(Marshal.GetLastWin32Error());
    }
    public void Dispose() { if(handle!=IntPtr.Zero) { CloseHandle(handle); handle=IntPtr.Zero; } }
}
"@
}
$commands = [ordered]@{codex='codex';claude='claude';agy='agy';dsh='dsh';cursor='agent';opencode='opencode';copilot='copilot';kimi='kimi';grok='grok';pi='pi'}
$protected = '*:\fanxin-no-protected-folder'
# Only Codex and Claude Code are offered as a choice when several copies are installed.
$choosable = @('codex','claude')

function Add-Candidate($list, [string]$path) {
    if (-not $path -or $path -notmatch '\.(exe|cmd|bat)$') { return }
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return }
    $full = (Resolve-Path -LiteralPath $path).ProviderPath
    if ($full.StartsWith($protected + '\', [StringComparison]::OrdinalIgnoreCase)) { return }
    foreach ($known in $list) { if ($known -ieq $full) { return } }
    $list.Add($full)
}

# Every copy a person may have installed, the one a plain "codex" / "claude" would start first.
function Get-AgentCandidates([string]$agent, [string]$name) {
    $list = New-Object 'System.Collections.Generic.List[string]'
    foreach ($command in @(Get-Command $name -All -CommandType Application -ErrorAction SilentlyContinue)) { Add-Candidate $list $command.Source }
    foreach ($bin in @((Join-Path $env:USERPROFILE '.local\bin'),(Join-Path $env:APPDATA 'npm'),(Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'),(Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links'))) {
        foreach ($extension in @('.exe','.cmd','.bat')) { Add-Candidate $list (Join-Path $bin ($name + $extension)) }
    }
    if ($agent -eq 'claude') {
        foreach ($pattern in @((Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages\Anthropic.ClaudeCode*\claude.exe'),(Join-Path $env:APPDATA 'Claude\claude-code\*\claude.exe'))) {
            foreach ($item in @(Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue)) { Add-Candidate $list $item.FullName }
        }
    }
    if ($agent -eq 'codex') {
        foreach ($pattern in @((Join-Path $env:USERPROFILE '.vscode\extensions\openai.chatgpt-*\bin\*\codex.exe'),'C:\Program Files\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe')) {
            foreach ($item in @(Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue)) { Add-Candidate $list $item.FullName }
        }
    }
    return ,$list
}

# Runs "<exe> --version" in a private job so nothing it starts outlives the probe.
function Get-ExecutableVersion([string]$path) {
    $result = @{version='';status='failed'}
    $probe = $null; $job = $null
    $gate = Join-Path ([IO.Path]::GetTempPath()) ('fanxin-probe-'+[guid]::NewGuid().ToString('N')+'.ready')
    try {
        $job = New-Object FanxinProbeJob
        $info = New-Object Diagnostics.ProcessStartInfo
        $info.FileName = Join-Path $env:SystemRoot 'System32\cmd.exe'
        # Wait for job assignment before starting the actual executable.
        $info.Arguments = '/d /v:off /q /c for /L %i in (1,0,2) do @if exist "%FANXIN_PROBE_GATE%" ("%FANXIN_PROBE_EXE%" --version & exit)'
        $info.EnvironmentVariables['FANXIN_PROBE_GATE']=$gate
        $info.EnvironmentVariables['FANXIN_PROBE_EXE']=$path
        $info.UseShellExecute=$false; $info.CreateNoWindow=$true; $info.WindowStyle='Hidden'
        $info.RedirectStandardOutput=$true; $info.RedirectStandardError=$true
        foreach ($key in @($info.EnvironmentVariables.Keys)) {
            if ($key -match '(?i)(TOKEN|API_KEY|SECRET|PASSWORD|AUTHORIZATION|HAPI_EXTRA_HEADERS)') { $info.EnvironmentVariables.Remove($key) }
        }
        $probe = [Diagnostics.Process]::Start($info)
        $job.Add($probe)
        $output = $probe.StandardOutput.ReadToEndAsync(); $errors = $probe.StandardError.ReadToEndAsync()
        [IO.File]::WriteAllText($gate,'')
        if (-not $probe.WaitForExit(3000)) { $result.status='timeout' }
        elseif ($probe.ExitCode -ne 0) { $result.status='failed' }
        elseif ($output.Wait(500)) {
            $match=[regex]::Match($output.Result,'(?<![\d.])\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.-]+)?')
            $result.version=if($match.Success -and $match.Value.Length -le 64){$match.Value}else{''}
            $result.status=if($result.version){'ok'}else{'unknown'}
        } else { $result.status='unknown' }
    } catch { $result.status='failed' }
    finally {
        if($job){$job.Dispose()}
        if($probe){
            # Assignment failure can leave only the owned wrapper waiting for its gate.
            if(-not $probe.HasExited){$probe.Kill();$null=$probe.WaitForExit(1000)}
            $probe.Dispose()
        }
        Remove-Item -LiteralPath $gate -ErrorAction SilentlyContinue
    }
    return $result
}

foreach ($agent in $commands.Keys) {
    $paths = @(Get-AgentCandidates $agent $commands[$agent] | Where-Object { $_ })
    $entry = @{agent=$agent;found=($paths.Count -gt 0);path='';version='';version_status='missing'}
    if ($paths.Count) {
        $limit = if ($choosable -contains $agent) { 6 } else { 1 }
        $probed = @()
        foreach ($path in ($paths | Select-Object -First $limit)) {
            $version = Get-ExecutableVersion $path
            $probed += @{path=$path;version=$version.version;version_status=$version.status}
        }
        $entry.path = $probed[0].path; $entry.version = $probed[0].version; $entry.version_status = $probed[0].version_status
        # Several copies: report all of them (the first is what a plain command starts) so the person can choose.
        if ($probed.Count -gt 1) { $entry.candidates = $probed }
    }
    $entry
}

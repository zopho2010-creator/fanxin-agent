param([ValidateSet('Status','Stop','Start','Uninstall')][string]$Action='Status')
$ErrorActionPreference='Stop'
$homeDir=Join-Path $env:LOCALAPPDATA 'FanxinAgent'
$config=Get-Content -LiteralPath (Join-Path $homeDir 'enrollment.json') -Raw|ConvertFrom-Json
$name='FanxinAgent-'+([guid]$config.device_id).ToString()
function Stop-Manager {
    $marker=Join-Path $homeDir 'private/stop-request'
    New-Item -ItemType File -Path $marker -Force | Out-Null
    $deadline=(Get-Date).AddSeconds(40)
    do {
        Start-Sleep -Seconds 1
        $state=Get-Content -LiteralPath (Join-Path $homeDir 'private/manager-status.json') -Raw|ConvertFrom-Json
        if($state.state -eq 'stopped'){return}
    } while((Get-Date) -lt $deadline)
    throw 'Stop was not confirmed; background startup was left unchanged. Check the client before retrying.'
}
switch ($Action) {
    Status { Get-ScheduledTask -TaskName $name; Get-Content -LiteralPath (Join-Path $homeDir 'private/manager-status.json') }
    Stop { Stop-Manager }
    Start { Start-ScheduledTask -TaskName $name }
    Uninstall { Stop-Manager; Unregister-ScheduledTask -TaskName $name -Confirm:$false; Write-Output 'Background startup removed. Local configuration and project files are preserved.' }
}

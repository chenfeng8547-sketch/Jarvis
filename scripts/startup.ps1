param([switch]$Remove, [switch]$Installed)

$root = Split-Path -Parent $PSScriptRoot
$taskName = 'JarvisPublic'
if ($Remove) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    return
}
if ($Installed) {
    $executable = Join-Path $env:LOCALAPPDATA 'Programs\JarvisPublic\Jarvis.exe'
    if (!(Test-Path -LiteralPath $executable)) { throw '找不到已安装的 Jarvis，请先运行本仓库生成的安装包。' }
    $action = New-ScheduledTaskAction -Execute $executable -Argument '--tray' -WorkingDirectory $root
} else {
    $python = Join-Path $root '.venv\Scripts\pythonw.exe'
    $app = Join-Path $root 'app/jarvis.py'
    if (-not (Test-Path -LiteralPath $python)) { throw 'Create .venv and install requirements first.' }
    $action = New-ScheduledTaskAction -Execute $python -Argument ('"{0}" --tray' -f $app) -WorkingDirectory $root
}
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$trigger.Delay = 'PT10S'
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force

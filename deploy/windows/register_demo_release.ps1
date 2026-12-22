param(
    [Parameter(Mandatory)]
    [ValidatePattern('^AnalyticAgent-Demo-[A-Za-z0-9-]+$')]
    [string] $TaskName,
    [Parameter(Mandatory)]
    [string] $ExecutablePath,
    [Parameter(Mandatory)]
    [string] $ConfigPath,
    [Parameter(Mandatory)]
    [datetime] $RunAt,
    [Nullable[datetimeoffset]] $AsOf,
    [ValidateRange(0, 1440)]
    [int] $RepeatForMinutes = 0
)

$ErrorActionPreference = 'Stop'
$executable = Get-Item -LiteralPath $ExecutablePath
$config = Get-Item -LiteralPath $ConfigPath
if ($executable.PSIsContainer -or $config.PSIsContainer -or $RunAt -le (Get-Date)) {
    throw 'Укажите файлы команды и конфигурации, а также будущее время запуска.'
}

$arguments = '--config "{0}"' -f $config.FullName
if ($null -ne $AsOf) {
    $arguments += ' --as-of "{0}"' -f $AsOf.ToString('o')
}
$action = New-ScheduledTaskAction -Execute $executable.FullName -Argument $arguments -WorkingDirectory $config.Directory.FullName
$triggerOptions = @{ Once = $true; At = $RunAt }
if ($RepeatForMinutes -gt 0) {
    $triggerOptions.RepetitionInterval = New-TimeSpan -Minutes 1
    $triggerOptions.RepetitionDuration = New-TimeSpan -Minutes $RepeatForMinutes
}
$trigger = New-ScheduledTaskTrigger @triggerOptions
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'Локальная проверка синтетического отчёта'

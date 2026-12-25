# Статическая проверка и административная распаковка без регистрации продукта.
param([Parameter(Mandatory)][string]$Msi, [switch]$CheckChat, [switch]$PaidChat, [switch]$PaidDialogue, [string]$PreviousMsi, [string]$PilotSeries)
if ($PilotSeries -and (-not $PaidDialogue -or $PilotSeries -cnotmatch "^pilot09-msi-[a-z0-9-]{1,40}$")) { throw "Invalid pilot series" }
if ($PaidChat -and $PaidDialogue) { throw "Select one paid protocol" }
$ErrorActionPreference = 'Stop'
$package = (Resolve-Path -LiteralPath $Msi).Path
$parent = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path
$name = "svodka-verify-" + [guid]::NewGuid().ToString("N")
$folder = Join-Path $parent $name
$local = $env:LOCALAPPDATA
$banner = $env:PYDANTIC_AI_NO_BANNER
$null = New-Item -ItemType Directory -Path $folder
try {
    $installer = New-Object -ComObject WindowsInstaller.Installer
    $db = $installer.OpenDatabase($package, 0)
    $view = $db.OpenView("SELECT Directory_, Target FROM Shortcut")
    $view.Execute()
    $targets = @{}
    while ($null -ne ($row = $view.Fetch())) { $targets[$row.StringData(1)] = $row.StringData(2) }
    foreach ($shortcut in @("DesktopFolder", "ProgramMenuFolder")) {
        if ($targets[$shortcut] -ne "[TARGETDIR]Svodka.exe") { throw "Shortcut $shortcut" }
    }
    $view = $db.OpenView("SELECT UpgradeCode FROM Upgrade")
    $view.Execute()
    if ($view.Fetch().StringData(1) -ne "{45E3ED27-4F69-4F77-8165-C1EC87CC5229}") { throw "UpgradeCode" }
    $process = Start-Process msiexec.exe -ArgumentList "/a ""$package"" /qn TARGETDIR=""$folder"" /norestart" -WindowStyle Hidden -PassThru -Wait
    if ($process.ExitCode) { throw "msiexec $($process.ExitCode)" }
    $files = Get-ChildItem -LiteralPath $folder -Recurse -File
    foreach ($file in $files) {
        if ($file.Name -match '^\.env$|\.(dpapi|sqlite3?|db|log|xls[xm]|pdf|rdp)$' -or
            $file.FullName -match '\\lib\\(streamlit|plotly|fastapi|uvicorn|fastmcp|mcp|src\\(ui|mcp|integrations\\wildberries))\\') { throw "Unexpected file $($file.Name)" }
    }
    foreach ($component in @("Svodka.exe", "Svodka-cli.exe", "lib\PySide6\plugins\platforms\qwindows.dll", "renderer\weasyprint.exe", "licenses\lgpl-3.0.txt", "lib\skills\owner_reporting")) {
        if (-not (Test-Path -LiteralPath (Join-Path $folder $component))) { throw "Missing $component" }
    }
    $env:LOCALAPPDATA = Join-Path $folder "isolated"
    $legacy = Join-Path $env:LOCALAPPDATA "Svodka"
    $null = New-Item -ItemType Directory -Path "$legacy/inputs" -Force
    Set-Content -LiteralPath "$legacy/inputs/sentinel.txt" -Value "legacy" -Encoding ASCII
    $env:PYDANTIC_AI_NO_BANNER = "1"
    & "$folder\Svodka-cli.exe" self-test
    if ($LASTEXITCODE) { throw "Self-test failed" }
    if ($PreviousMsi) {
        $old = (Resolve-Path -LiteralPath $PreviousMsi).Path
        $prev = Join-Path $folder "previous"
        $process = Start-Process msiexec.exe -ArgumentList "/a ""$old"" /qn TARGETDIR=""$prev"" /norestart" -WindowStyle Hidden -PassThru -Wait
        if ($process.ExitCode) { throw "previous msiexec $($process.ExitCode)" }
        $test = "$PSScriptRoot/../../scripts/check_packaged_chat.py"
        & python -I -S $test $prev --migration create
        if ($LASTEXITCODE) { throw "Creating isolated archive failed" }
        & python -I -S $test $folder --migration reopen
        if ($LASTEXITCODE) { throw "Reopening isolated archive failed" }
    }
    if ($CheckChat -or $PaidChat -or $PaidDialogue) {
        $checks = @()
        if ($PaidDialogue) { $checks = @("--paid-dialogue") }
        if ($PilotSeries) { $checks += @("--pilot-series",$PilotSeries) }
        if ($PaidChat) { $checks = @("--paid","--cases","1","12","13","14","17","21","22","23") }
        & python -I -S "$PSScriptRoot/../../scripts/check_packaged_chat.py" $folder --release ([IO.Path]::GetFileNameWithoutExtension($package)) @checks
        if ($LASTEXITCODE) { throw "Packaged chat failed" }
    }
    if ((Get-Content -LiteralPath "$folder/inputs/sentinel.txt") -ne "legacy") { throw "Profile migration" }
    Set-Content -LiteralPath "$folder/inputs/sentinel.txt" -Value "local" -Encoding ASCII
    & "$folder/Svodka-cli.exe" schedule --working --execute --use-profile
    if ($LASTEXITCODE -or (Test-Path -LiteralPath "$folder/data/last-release.txt")) { throw "Schedule must be disabled" }
    if ((Get-Content -LiteralPath "$folder/inputs/sentinel.txt") -ne "local") { throw "Existing profile changed" }
    [pscustomobject]@{
        bytes = ($files | Measure-Object Length -Sum).Sum
        package = (Get-Item -LiteralPath $package).Length
        sha256 = (Get-FileHash -LiteralPath $package).Hash
    } | ConvertTo-Json
} finally {
    $env:LOCALAPPDATA = $local
    $env:PYDANTIC_AI_NO_BANNER = $banner
    $target = Get-Item -LiteralPath $folder
    if ($target.FullName -ne (Join-Path $parent $name) -or
        ($target.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        (Get-ChildItem -LiteralPath $folder -Recurse -Force -Attributes ReparsePoint)) {
        throw "Unexpected temporary directory"
    }
    Remove-Item -LiteralPath $target.FullName -Force -Recurse
}

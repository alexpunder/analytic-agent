# Статическая проверка и административная распаковка без регистрации продукта.
param([Parameter(Mandatory)][string]$Msi)
$ErrorActionPreference = 'Stop'
$package = (Resolve-Path -LiteralPath $Msi).Path
$folder = Join-Path (Resolve-Path "$PSScriptRoot/../../data").Path ("verify-" + [guid]::NewGuid().ToString("N"))
$installer = New-Object -ComObject WindowsInstaller.Installer
$db = $installer.OpenDatabase($package, 0)
$view = $db.OpenView("SELECT Directory_, Target FROM Shortcut")
$view.Execute()
$targets = @{}
while ($null -ne ($row = $view.Fetch())) { $targets[$row.StringData(1)] = $row.StringData(2) }
foreach ($name in @("DesktopFolder", "ProgramMenuFolder")) {
    if ($targets[$name] -ne "[TARGETDIR]Svodka.exe") { throw "Shortcut $name" }
}
$process = Start-Process msiexec.exe -ArgumentList "/a ""$package"" /qn TARGETDIR=""$folder"" /norestart" -WindowStyle Hidden -PassThru -Wait
if ($process.ExitCode) { throw "msiexec $($process.ExitCode)" }
$files = Get-ChildItem -LiteralPath $folder -Recurse -File
foreach ($file in $files) {
    if ($file.Name -match '^\.env$|\.(dpapi|sqlite3?|db|log|xls[xm]|pdf|rdp)$' -or
        $file.FullName -match '\\lib\\(streamlit|plotly|fastapi|src\\ui)\\') { throw "Unexpected file $($file.Name)" }
}
foreach ($component in @("Svodka.exe", "Svodka-cli.exe", "lib\PySide6\plugins\platforms\qwindows.dll", "renderer\weasyprint.exe", "licenses\lgpl-3.0.txt", "lib\skills\owner_reporting")) {
    if (-not (Test-Path -LiteralPath (Join-Path $folder $component))) { throw "Missing $component" }
}
$env:LOCALAPPDATA = Join-Path $folder "isolated"
$env:PYDANTIC_AI_NO_BANNER = "1"
& "$folder\Svodka-cli.exe" self-test
if ($LASTEXITCODE) { throw "Self-test failed" }
[pscustomobject]@{
    extraction = $folder
    bytes = ($files | Measure-Object Length -Sum).Sum
    package = (Get-Item -LiteralPath $package).Length
    sha256 = (Get-FileHash -LiteralPath $package).Hash
} | ConvertTo-Json

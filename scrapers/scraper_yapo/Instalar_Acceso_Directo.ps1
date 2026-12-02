$ErrorActionPreference = "Stop"
$launcher = Join-Path $PSScriptRoot "Abrir_Scraper_Yapo.cmd"
if (-not (Test-Path -LiteralPath $launcher)) { throw "No se encontro el lanzador local." }
$desktop = [Environment]::GetFolderPath("DesktopDirectory")
$link = Join-Path $desktop "PROCASA - Scraper Yapo.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
$shortcut.TargetPath = $launcher
$shortcut.WorkingDirectory = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$shortcut.Description = "Abrir el panel web local de captacion PROCASA"
$shortcut.Save()
Write-Host "Acceso directo creado: $link"

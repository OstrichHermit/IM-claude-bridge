# install_autostart.ps1 - Start IM Claude Bridge automatically on logon (Windows).
#
# Creates a shortcut in the CURRENT USER's Startup folder:
#   IM-Claude-Bridge.lnk -> <project>\start.bat  (minimized window)
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
#
# start.bat launches all bridge services (discord bot, claude bridge, manager,
# web server, mcp server, and the weixin bot if enabled in config\config.yaml).
# Each service already has its own daemon/guard logic, so no code changes are needed.
#
# To undo, run scripts\uninstall_autostart.ps1.

$ErrorActionPreference = 'Stop'

# Project root = scripts\..  (resolved to an absolute path)
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$targetBat   = Join-Path $projectRoot 'start.bat'

if (-not (Test-Path -LiteralPath $targetBat -PathType Leaf)) {
    Write-Host "[ERROR] Target script not found: $targetBat" -ForegroundColor Red
    exit 1
}

$startupDir   = [Environment]::GetFolderPath('Startup')
$shortcutPath = Join-Path $startupDir 'IM-Claude-Bridge.lnk'

$shell    = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath       = $targetBat
$shortcut.WorkingDirectory = $projectRoot
$shortcut.WindowStyle      = 7   # 7 = Minimized window
$shortcut.Description      = 'IM Claude Bridge (autostart)'
$shortcut.Save()

Write-Host "Startup shortcut created: $shortcutPath"
Write-Host "  Target      : $targetBat"
Write-Host "  Working dir : $projectRoot"

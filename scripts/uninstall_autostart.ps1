# uninstall_autostart.ps1 - Remove the IM Claude Bridge Startup shortcut.
#
# Deletes IM-Claude-Bridge.lnk from the CURRENT USER's Startup folder
# (the shortcut created by install_autostart.ps1).
# Does nothing if the shortcut is not installed.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\uninstall_autostart.ps1

$startupDir   = [Environment]::GetFolderPath('Startup')
$shortcutPath = Join-Path $startupDir 'IM-Claude-Bridge.lnk'

if (Test-Path -LiteralPath $shortcutPath -PathType Leaf) {
    Remove-Item -LiteralPath $shortcutPath -Force
    Write-Host "Startup shortcut removed: $shortcutPath"
} else {
    Write-Host "Startup shortcut not found (autostart is not installed): $shortcutPath"
}

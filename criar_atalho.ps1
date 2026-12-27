<#
.SYNOPSIS
    Cria o atalho 1-clique "Pokemon TCG Helper.lnk" na Área de Trabalho do usuário.
#>

$ErrorActionPreference = "Stop"
$RepoRoot = $PSScriptRoot
$LauncherPath = Join-Path $RepoRoot "iniciar_ui.ps1"

if (-not (Test-Path $LauncherPath)) {
    throw "Launcher não encontrado em: $LauncherPath"
}

$DesktopDir = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $DesktopDir "Pokemon TCG Helper.lnk"

$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = "powershell.exe"
$Shortcut.Arguments = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$LauncherPath`""
$Shortcut.WorkingDirectory = $RepoRoot
$Shortcut.Description = "Inicia a interface web do Pokemon TCG Helper"
$Shortcut.Save()

Write-Host "[OK] Atalho criado em: $ShortcutPath" -ForegroundColor Green

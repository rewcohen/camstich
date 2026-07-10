# CamStich installer.
#   install.bat            - install everything (prompts UAC once for the virtual camera)
#   install.ps1 -Startup   - also start CamStich automatically at login
#   install.ps1 -Uninstall - remove the virtual camera and shortcuts
param(
    [switch]$Startup,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$repo = $PSScriptRoot
$startMenu = [Environment]::GetFolderPath("Programs")
$startupDir = [Environment]::GetFolderPath("Startup")
$shortcut = Join-Path $startMenu "CamStich Camera.lnk"
$startupShortcut = Join-Path $startupDir "CamStich Camera.lnk"

function New-CamStichShortcut($path) {
    $pythonw = (Get-Command pythonw.exe).Source
    $ws = New-Object -ComObject WScript.Shell
    $lnk = $ws.CreateShortcut($path)
    $lnk.TargetPath = $pythonw
    $lnk.Arguments = "`"$repo\camstich.py`" run --tray"
    $lnk.WorkingDirectory = $repo
    $lnk.IconLocation = "$repo\camstich.ico"
    $lnk.Description = "CamStich stitched virtual camera"
    $lnk.Save()
}

if ($Uninstall) {
    Write-Host "Removing virtual camera (UAC prompt)..."
    Start-Process -Verb RunAs -Wait "$repo\dist\vcamctl.exe" -ArgumentList "uninstall"
    Remove-Item $shortcut, $startupShortcut -ErrorAction SilentlyContinue
    Write-Host "Uninstalled. Python packages were left in place."
    exit 0
}

Write-Host "1/4 Checking Python..."
$python = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $python) {
    Write-Host "Python not found. Install Python 3.10+ from https://python.org (check 'Add to PATH'), then re-run." -ForegroundColor Red
    exit 1
}
Write-Host ("    " + (& python --version))

Write-Host "2/4 Installing Python packages..."
& python -m pip install --quiet -r (Join-Path $repo "requirements.txt")

Write-Host "3/4 Installing the virtual camera driver (UAC prompt)..."
Start-Process -Verb RunAs -Wait "$repo\dist\vcamctl.exe" -ArgumentList "install"

Write-Host "4/4 Creating Start Menu shortcut..."
New-CamStichShortcut $shortcut
if ($Startup) {
    New-CamStichShortcut $startupShortcut
    Write-Host "    Also added to Startup (runs at login)."
}

Write-Host ""
Write-Host "Done. Next steps:" -ForegroundColor Green
Write-Host "  1. python camstich.py calibrate   (once, with textured material on the bed)"
Write-Host "  2. Start Menu > CamStich Camera   (tray icon shows while running)"
Write-Host "  3. Select 'CamStich Camera' in LightBurn / any app."

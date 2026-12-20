# CamStich installer.  (Keep this file pure ASCII: Windows PowerShell 5.1 misreads UTF-8.)
#
#   install.bat              install everything (one UAC prompt for the virtual camera)
#   install.bat -Startup     ...and start CamStich automatically at login
#   install.bat -Check       verify an existing install, change nothing
#   install.bat -Uninstall   remove the virtual camera and shortcuts
#   install.bat -Python C:\path\to\python.exe    use a specific Python
#
# Safe to re-run: every step is idempotent, and a re-install replaces the driver
# even while the Windows camera service has it loaded.
param(
    [switch]$Startup,
    [switch]$Uninstall,
    [switch]$Check,
    [string]$Python,
    # internal: the elevated half of the script (do not use directly)
    [ValidateSet("", "install", "uninstall")][string]$ElevatedStep = "",
    [string]$LogFile
)

Set-StrictMode -Version 2
$ErrorActionPreference = "Stop"

$repo        = $PSScriptRoot
$vcamctl     = Join-Path $repo "dist\vcamctl.exe"
$distDll     = Join-Path $repo "dist\CamStichVCam.dll"
$installDir  = Join-Path $env:ProgramFiles "CamStich"
$installedDll = Join-Path $installDir "CamStichVCam.dll"
$dataDir     = Join-Path $env:ProgramData "CamStich"
$clsidKey    = "HKLM:\SOFTWARE\Classes\CLSID\{6898b972-691e-46b6-86b6-300198109985}"
$shortcutName = "CamStich Camera.lnk"
$shortcut        = Join-Path ([Environment]::GetFolderPath("Programs")) $shortcutName
$startupShortcut = Join-Path ([Environment]::GetFolderPath("Startup"))  $shortcutName
$minPython   = [version]"3.10"
$minBuild    = 22000   # MFCreateVirtualCamera exists on Windows 11 only

function Write-Step($text) { Write-Host $text -ForegroundColor Cyan }
function Write-Ok($text)   { Write-Host "    ok    $text" -ForegroundColor Green }
function Write-Bad($text)  { Write-Host "    FAIL  $text" -ForegroundColor Red }
function Write-Note($text) { Write-Host "    note  $text" -ForegroundColor Yellow }
function Stop-Install($text) {
    Write-Host ""
    Write-Host "ERROR: $text" -ForegroundColor Red
    exit 1
}

# Run a native program without letting its stderr trip $ErrorActionPreference.
# Returns @{ Code; Output } with stdout+stderr as text lines.
function Invoke-Native($exe, [string[]]$arguments) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $global:LASTEXITCODE = 0
    try {
        $out = @(& $exe @arguments 2>&1 | ForEach-Object { "$_" })
        $code = $LASTEXITCODE
    } catch {
        $out = @("$_")
        $code = -1
    } finally {
        $ErrorActionPreference = $old
    }
    return @{ Code = $code; Output = $out }
}

function Stop-FrameServer {
    # The camera service keeps CamStichVCam.dll loaded (and locked) after any app
    # has used a camera. Both services are demand-start and come back by themselves.
    foreach ($name in "FrameServerMonitor", "FrameServer") {
        try { Stop-Service -Name $name -Force -ErrorAction Stop } catch { }
    }
    for ($i = 0; $i -lt 20; $i++) {
        $running = @(Get-Service FrameServerMonitor, FrameServer -ErrorAction SilentlyContinue |
                     Where-Object { $_.Status -ne "Stopped" })
        if ($running.Count -eq 0) { return }
        Start-Sleep -Milliseconds 250
    }
}

# ------------------------------------------------------------------ elevated half
# Re-entered through UAC by Invoke-Elevated. Has no visible window, so everything
# it has to say goes to $LogFile and the exit code.
if ($ElevatedStep) {
    $code = 1
    $lines = @()
    try {
        if ($ElevatedStep -eq "install") {
            if (Test-Path $installedDll) {
                $lines += "stopping camera services to release the old driver"
                Stop-FrameServer
            }
            $r = Invoke-Native $vcamctl @("install")
            if ($r.Code -ne 0 -and (Test-Path $installedDll)) {
                $lines += $r.Output
                $lines += "retrying after stopping camera services"
                Stop-FrameServer
                Start-Sleep -Seconds 1
                $r = Invoke-Native $vcamctl @("install")
            }
            $lines += $r.Output
            $code = $r.Code
        } else {
            $r = Invoke-Native $vcamctl @("uninstall")
            $lines += $r.Output
            if (Test-Path $installDir) {   # DLL was locked: unload it and finish the job
                $lines += "driver file still present, stopping camera services"
                Stop-FrameServer
                Remove-Item $installDir -Recurse -Force -ErrorAction SilentlyContinue
            }
            Remove-Item $dataDir -Recurse -Force -ErrorAction SilentlyContinue
            if (Test-Path $installedDll) {
                $lines += "could not delete $installedDll (close camera apps and retry)"
                $code = 1
            } else {
                $code = 0
            }
        }
    } catch {
        $lines += "installer error: $_"
        $code = 1
    }
    if ($LogFile) {
        try { $lines | Set-Content -Path $LogFile -Encoding UTF8 } catch { }
    }
    exit $code
}

function Invoke-Elevated($step) {
    $log = Join-Path $env:TEMP "camstich-install.log"
    Remove-Item $log -ErrorAction SilentlyContinue
    $argLine = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" " +
               "-ElevatedStep $step -LogFile `"$log`""
    try {
        $p = Start-Process powershell.exe -Verb RunAs -ArgumentList $argLine `
                 -Wait -PassThru -WindowStyle Hidden
    } catch {
        Stop-Install "Administrator approval was declined or unavailable ($($_.Exception.Message)). Re-run and accept the prompt."
    }
    if (Test-Path $log) {
        Get-Content $log | ForEach-Object { Write-Host "    | $_" -ForegroundColor DarkGray }
    }
    return $p.ExitCode
}

# ------------------------------------------------------------------ python

# Returns @{ Exe; Pythonw; Version } for the first usable interpreter, or $null.
function Find-Python {
    $candidates = @()
    if ($Python) {
        $candidates += $Python
    } else {
        $candidates += @(Get-Command python.exe -All -ErrorAction SilentlyContinue |
                         ForEach-Object { $_.Source })
        $py = Get-Command py.exe -ErrorAction SilentlyContinue
        if ($py) {   # python.org launcher: finds installs that are not on PATH
            $r = Invoke-Native $py.Source @("-3", "-c", "import sys; print(sys.executable)")
            if ($r.Code -eq 0 -and $r.Output.Count -gt 0) { $candidates += $r.Output[-1].Trim() }
        }
    }
    $probe = "import sys; print('%d.%d.%d|%s' % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))"
    foreach ($exe in $candidates) {
        if (-not $exe -or -not (Test-Path $exe)) { continue }
        # the Microsoft Store placeholder "python.exe" opens the Store instead of running
        $r = Invoke-Native $exe @("-c", $probe)
        if ($r.Code -ne 0 -or $r.Output.Count -eq 0) { continue }
        $parts = $r.Output[-1].Trim().Split("|")
        if ($parts.Count -ne 2) { continue }
        $ver = [version]$parts[0]
        if ($ver -lt $minPython) {
            Write-Note "skipping Python $ver at $($parts[1]) (need $minPython+)"
            continue
        }
        $real = $parts[1]
        $pyw = Join-Path (Split-Path $real) "pythonw.exe"
        if (-not (Test-Path $pyw)) { $pyw = $null }
        return @{ Exe = $real; Pythonw = $pyw; Version = $ver }
    }
    return $null
}

function Test-PythonPackages($py) {
    $r = Invoke-Native $py.Exe @("-c", "import cv2, numpy; print('opencv ' + cv2.__version__ + ', numpy ' + numpy.__version__)")
    return @{ Ok = ($r.Code -eq 0); Text = ($r.Output -join " ") }
}

# ------------------------------------------------------------------ shortcuts

function New-CamStichShortcut($path, $py) {
    $target = $py.Pythonw
    if (-not $target) {
        Write-Note "pythonw.exe not found next to python.exe; the shortcut will show a console window"
        $target = $py.Exe
    }
    $dir = Split-Path $path
    if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    $ws = New-Object -ComObject WScript.Shell
    $lnk = $ws.CreateShortcut($path)
    $lnk.TargetPath = $target
    $lnk.Arguments = "`"$repo\camstich.py`" run --tray"
    $lnk.WorkingDirectory = $repo
    $ico = Join-Path $repo "camstich.ico"
    if (Test-Path $ico) { $lnk.IconLocation = $ico }
    $lnk.Description = "CamStich stitched virtual camera"
    $lnk.Save()
}

function Get-ShortcutProblem($path) {
    if (-not (Test-Path $path)) { return "missing" }
    $lnk = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
    if (-not (Test-Path $lnk.TargetPath)) { return "points at a Python that no longer exists ($($lnk.TargetPath))" }
    if ($lnk.Arguments -notlike "*$repo\camstich.py*") { return "points at a different CamStich folder" }
    return $null
}

# ------------------------------------------------------------------ driver state

function Get-RunningStitchers {
    @(Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue |
      Where-Object { $_.CommandLine -and $_.CommandLine -match 'camstich\.py"?\s+run' })
}

# Returns a list of problems; empty = the virtual camera is installed correctly.
function Get-DriverProblems {
    $problems = @()
    if (-not (Test-Path $installedDll)) {
        return @("driver not installed ($installedDll missing)")
    }
    if ((Get-FileHash $installedDll).Hash -ne (Get-FileHash $distDll).Hash) {
        $problems += "installed driver differs from dist\CamStichVCam.dll (re-run install.bat to update)"
    }
    if (-not (Test-Path $clsidKey)) {
        $problems += "driver COM class is not registered"
    }
    if (-not (Test-Path $dataDir)) {
        $problems += "$dataDir is missing"
    } else {
        $probe = Join-Path $dataDir ("write-test-" + [guid]::NewGuid().ToString("N") + ".tmp")
        try {
            Set-Content -Path $probe -Value "x"
            Remove-Item $probe
        } catch {
            $problems += "$dataDir is not writable by this user (the stitcher writes vcam.json there)"
        }
    }
    $dev = @(Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue |
             Where-Object { $_.InstanceId -like "SWD\VCAMDEVAPI\*" })
    if ($dev.Count -eq 0) {
        $problems += "no Windows virtual camera device is present"
    }
    return $problems
}

function Test-Prerequisites {
    $os = [Environment]::OSVersion.Version
    if ($os.Build -lt $minBuild) {
        Stop-Install "Windows 11 is required (this is build $($os.Build)). The native virtual camera API does not exist on Windows 10."
    }
    if (-not [Environment]::Is64BitOperatingSystem) {
        Stop-Install "64-bit Windows is required."
    }
    foreach ($f in $vcamctl, $distDll, (Join-Path $repo "camstich.py"), (Join-Path $repo "requirements.txt")) {
        if (-not (Test-Path $f)) {
            Stop-Install "$f is missing. Download or clone the complete CamStich folder."
        }
    }
}

# ================================================================== -Check

if ($Check) {
    $bad = 0
    Write-Step "Checking CamStich install in $repo"
    $os = [Environment]::OSVersion.Version
    if ($os.Build -ge $minBuild) { Write-Ok "Windows build $($os.Build)" } else { Write-Bad "Windows 11 required (build $($os.Build))"; $bad++ }
    foreach ($f in $vcamctl, $distDll) {
        if (-not (Test-Path $f)) { Write-Bad "$f missing"; $bad++ }
    }
    $py = Find-Python
    if ($py) {
        Write-Ok "Python $($py.Version) at $($py.Exe)"
        $pk = Test-PythonPackages $py
        if ($pk.Ok) { Write-Ok $pk.Text } else { Write-Bad "Python packages missing: run install.bat"; $bad++ }
    } else {
        Write-Bad "no Python $minPython+ found"; $bad++
    }
    if (Test-Path $distDll) {
        $problems = @(Get-DriverProblems)
        if ($problems.Count -eq 0) { Write-Ok "virtual camera driver installed and registered" }
        foreach ($p in $problems) { Write-Bad $p; $bad++ }
    }
    $sp = Get-ShortcutProblem $shortcut
    if ($sp) { Write-Bad "Start Menu shortcut $sp"; $bad++ } else { Write-Ok "Start Menu shortcut" }
    if (Test-Path $startupShortcut) {
        $sp = Get-ShortcutProblem $startupShortcut
        if ($sp) { Write-Bad "Startup shortcut $sp"; $bad++ } else { Write-Ok "starts at login" }
    } else {
        Write-Note "not set to start at login (install.bat -Startup to enable)"
    }
    if (Test-Path (Join-Path $repo "calibration.json")) { Write-Ok "calibration.json present" }
    else { Write-Note "not calibrated yet (the tray app calibrates on first start)" }
    $n = @(Get-RunningStitchers).Count
    if ($n -gt 0) { Write-Ok "stitcher is running" } else { Write-Note "stitcher is not running (Start Menu > CamStich Camera)" }
    Write-Host ""
    if ($bad -gt 0) {
        Write-Host "$bad problem(s) found. Re-run install.bat to repair." -ForegroundColor Red
        exit 1
    }
    Write-Host "All good." -ForegroundColor Green
    exit 0
}

# ================================================================== -Uninstall

if ($Uninstall) {
    Write-Step "1/3 Stopping CamStich..."
    $procs = @(Get-RunningStitchers)
    foreach ($p in $procs) {
        try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch { Write-Note "could not stop process $($p.ProcessId)" }
    }
    Write-Ok "$($procs.Count) running instance(s) stopped"

    Write-Step "2/3 Removing the virtual camera (approve the administrator prompt)..."
    if ((Test-Path $installedDll) -or (Test-Path $clsidKey) -or (Test-Path $dataDir)) {
        if (-not (Test-Path $vcamctl)) { Stop-Install "$vcamctl is missing; cannot remove the camera." }
        $code = Invoke-Elevated "uninstall"
        if ($code -ne 0 -or (Test-Path $installedDll)) {
            Stop-Install "The virtual camera could not be fully removed. Close every app that uses a camera and run the uninstall again."
        }
        Write-Ok "virtual camera removed"
    } else {
        Write-Ok "virtual camera was not installed"
    }

    Write-Step "3/3 Removing shortcuts..."
    foreach ($s in $shortcut, $startupShortcut) {
        if (Test-Path $s) { Remove-Item $s -Force }
    }
    Write-Ok "shortcuts removed"
    Write-Host ""
    Write-Host "Uninstalled." -ForegroundColor Green
    Write-Host "Left in place: this folder (config.json, calibration.json, camstich.log) and the Python packages."
    exit 0
}

# ================================================================== install

Write-Step "1/5 Checking system..."
Test-Prerequisites
# files from a downloaded zip carry a "blocked" mark that makes Windows refuse or nag
Get-ChildItem $repo -Recurse -File -Include *.exe, *.dll, *.ps1, *.bat, *.py -ErrorAction SilentlyContinue |
    Where-Object { $_.FullName -notlike "*\vcam\*" } |
    Unblock-File -ErrorAction SilentlyContinue
Write-Ok "Windows build $([Environment]::OSVersion.Version.Build), driver files present"

Write-Step "2/5 Finding Python..."
$py = Find-Python
if (-not $py) {
    if ($Python) { Stop-Install "'$Python' is not a working Python $minPython+." }
    Stop-Install "Python $minPython or newer was not found. Install it from https://python.org (tick 'Add python.exe to PATH'), then run install.bat again."
}
Write-Ok "Python $($py.Version) at $($py.Exe)"

Write-Step "3/5 Installing Python packages..."
$r = Invoke-Native $py.Exe @("-m", "pip", "--version")
if ($r.Code -ne 0) {
    Write-Note "pip is missing, bootstrapping it"
    $r = Invoke-Native $py.Exe @("-m", "ensurepip", "--upgrade")
    if ($r.Code -ne 0) { Stop-Install "This Python has no pip and ensurepip failed:`n$($r.Output -join "`n")" }
}
$req = Join-Path $repo "requirements.txt"
$r = Invoke-Native $py.Exe @("-m", "pip", "install", "--disable-pip-version-check", "--quiet", "-r", $req)
if ($r.Code -ne 0) {
    Write-Note "retrying as a per-user install"
    $r = Invoke-Native $py.Exe @("-m", "pip", "install", "--disable-pip-version-check", "--quiet", "--user", "-r", $req)
}
if ($r.Code -ne 0) {
    $r.Output | Select-Object -Last 15 | ForEach-Object { Write-Host "    | $_" -ForegroundColor DarkGray }
    Stop-Install "pip could not install the packages (see above). Check the internet connection, then run install.bat again."
}
$pk = Test-PythonPackages $py
if (-not $pk.Ok) {
    Stop-Install "Packages installed but do not import: $($pk.Text)"
}
Write-Ok $pk.Text

Write-Step "4/5 Installing the virtual camera driver..."
$before = @(Get-DriverProblems)
if ($before.Count -eq 0) {
    Write-Ok "already installed and up to date (no administrator prompt needed)"
} else {
    Write-Host "    Approve the administrator prompt. The driver is self-built and unsigned, so"
    Write-Host "    SmartScreen/Defender may warn - that is expected."
    $code = Invoke-Elevated "install"
    $after = @(Get-DriverProblems)
    if ($code -ne 0 -or $after.Count -gt 0) {
        foreach ($p in $after) { Write-Bad $p }
        Stop-Install "The virtual camera driver did not install (vcamctl exit code $code). Close every app that uses a camera and run install.bat again."
    }
    Write-Ok "'CamStich Camera' installed (persists across reboots)"
}

Write-Step "5/5 Creating shortcuts..."
New-CamStichShortcut $shortcut $py
Write-Ok "Start Menu > CamStich Camera"
if ($Startup) {
    New-CamStichShortcut $startupShortcut $py
    Write-Ok "starts automatically at login"
} elseif (Test-Path $startupShortcut) {
    New-CamStichShortcut $startupShortcut $py   # keep an existing one pointing at the right Python
    Write-Ok "login shortcut refreshed"
}

Write-Host ""
Write-Host "Done. Next steps:" -ForegroundColor Green
Write-Host "  1. Put textured material on the laser bed (a grid cutting mat works)."
Write-Host "  2. Start Menu > CamStich Camera. It calibrates itself on first start;"
Write-Host "     the tray icon tooltip shows the state. Right-click > Recalibrate now to redo."
Write-Host "  3. Select 'CamStich Camera' in LightBurn or any other app."
if (@(Get-RunningStitchers).Count -gt 0) {
    Write-Host "  (CamStich is already running; quit it from the tray and start it again to pick up changes.)"
}
exit 0

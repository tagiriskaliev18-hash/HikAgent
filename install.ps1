# Zero-Dependency One-Line Installer for HikAgent (works on ANY Windows 10/11 PC, including corporate AppLocker & TLS proxy)
# One-line remote install:
#   irm https://raw.githubusercontent.com/tagiriskaliev18-hash/HikAgent/main/install.ps1 | iex
param(
  [string]$InstallDir = "",
  [string]$RepoUrl = "https://github.com/tagiriskaliev18-hash/HikAgent.git",
  [string]$ZipUrl = "https://github.com/tagiriskaliev18-hash/HikAgent/archive/refs/heads/main.zip",
  [switch]$SkipSetup,
  [switch]$NoShortcut
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# Fix broken 8.3 short-path TEMP/TMP on profiles with dots in username (e.g. C:\Users\t.iskaliev -> T2FE9~1.ISK)
$longTemp = Join-Path $env:USERPROFILE "AppData\Local\Temp"
if (-not (Test-Path -LiteralPath $longTemp)) {
  New-Item -ItemType Directory -Force -Path $longTemp | Out-Null
}
if (($env:TEMP -like "*~*") -or (-not (Test-Path -LiteralPath $env:TEMP))) {
  $env:TEMP = $longTemp
  $env:TMP  = $longTemp
}

$scriptPath = $MyInvocation.MyCommand.Path
$scriptDir = if ($scriptPath) { Split-Path -Parent $scriptPath } else { "" }

# 1. Pick target installation directory
if (-not $InstallDir) {
  if ($scriptDir -and (Test-Path -LiteralPath (Join-Path $scriptDir "hikagent\cli.py"))) {
    $InstallDir = $scriptDir
  } elseif (Test-Path -LiteralPath "D:\") {
    $InstallDir = "D:\HikAgent"
  } else {
    $InstallDir = Join-Path $env:USERPROFILE "HikAgent"
  }
}

Write-Host "=== HikAgent Installer (Zero-Dependency Mode) ===" -ForegroundColor Cyan
Write-Host "Target directory: $InstallDir"

# Stop any previously running old HikAgent server on port 8787 so upgraded UI loads immediately
try {
  $oldConns = Get-NetTCPConnection -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue
  foreach ($c in $oldConns) {
    if ($c.OwningProcess -gt 0) {
      Write-Host "Stopping old HikAgent process (PID $($c.OwningProcess)) on port 8787..." -ForegroundColor Yellow
      Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
    }
  }
} catch {}
try {
  Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*HikAgent*" -or $_.CommandLine -like "*hikagent*" } |
    ForEach-Object {
      Write-Host "Stopping old HikAgent background process (PID $($_.ProcessId))..." -ForegroundColor Yellow
      Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
} catch {}
Start-Sleep -Milliseconds 400

function Test-ExeWorks([string]$ExePath, [string[]]$TestArgs) {
  if (-not $ExePath -or -not (Test-Path -LiteralPath $ExePath)) { return $false }
  $prevEap = $ErrorActionPreference
  $ErrorActionPreference = "Continue"
  try {
    $null = & $ExePath @TestArgs 2>$null
    return ($LASTEXITCODE -eq 0)
  } catch {
    return $false
  } finally {
    $ErrorActionPreference = $prevEap
  }
}

# 2. Fetch or refresh project files (preserving existing config.json, snapshots, .venv, deps)
$hasLocalSource = $scriptDir -and (Test-Path -LiteralPath (Join-Path $scriptDir "hikagent\cli.py"))
$preserve = @("config.json", "snapshots", ".venv", "deps", "alerts.log", ".git", ".pytest_cache", "hikagent.egg-info")

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

if ($hasLocalSource -and ($scriptDir -ne $InstallDir)) {
  Get-ChildItem -LiteralPath $scriptDir -Force | Where-Object { $_.Name -notin $preserve } | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $InstallDir -Recurse -Force
  }
} elseif (-not $hasLocalSource) {
  $gitCmd = Get-Command git -ErrorAction SilentlyContinue
  $gitOk = $gitCmd -and (Test-ExeWorks $gitCmd.Source @("--version"))
  if ($gitOk -and (Test-Path -LiteralPath (Join-Path $InstallDir ".git"))) {
    Write-Host "Updating existing git clone in $InstallDir ..." -ForegroundColor Cyan
    & $gitCmd.Source -C $InstallDir pull --ff-only 2>$null
  } elseif ($gitOk -and ((Get-ChildItem -LiteralPath $InstallDir -Force | Measure-Object).Count -eq 0)) {
    Write-Host "Cloning $RepoUrl -> $InstallDir ..." -ForegroundColor Cyan
    & $gitCmd.Source clone --depth 1 $RepoUrl $InstallDir
    if ($LASTEXITCODE -ne 0) { throw "git clone failed with exit $LASTEXITCODE" }
  } else {
    Write-Host "Downloading latest archive from GitHub..." -ForegroundColor Cyan
    $tmpRoot = Join-Path $InstallDir ("_tmp_dl_" + [Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $tmpRoot | Out-Null
    $tmpZip = Join-Path $tmpRoot "hikagent.zip"
    $tmpExt = Join-Path $tmpRoot "extracted"
    try {
      Invoke-WebRequest -Uri $ZipUrl -OutFile $tmpZip -UseBasicParsing -TimeoutSec 60
      Add-Type -AssemblyName System.IO.Compression.FileSystem
      [IO.Compression.ZipFile]::ExtractToDirectory($tmpZip, $tmpExt)
      $extracted = Get-ChildItem -LiteralPath $tmpExt -Directory | Select-Object -First 1
      if (-not $extracted) { throw "Empty GitHub archive" }
      Get-ChildItem -LiteralPath $extracted.FullName -Force | Where-Object { $_.Name -notin $preserve } | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $InstallDir -Recurse -Force
      }
    } finally {
      try { if (Test-Path -LiteralPath $tmpRoot) { Remove-Item -LiteralPath $tmpRoot -Recurse -Force } } catch {}
    }
  }
}

$runnerPy = Join-Path $InstallDir "run.py"
if (-not (Test-Path -LiteralPath $runnerPy)) {
  throw "run.py not found in '$InstallDir' after download."
}

# 3. Find an allowed Python 3.10+ interpreter (prefer existing working .venv, then Program Files Python)
function Find-AllowedPython {
  $cands = @()
  $existingVenvPy = Join-Path $InstallDir ".venv\Scripts\python.exe"
  if (Test-Path -LiteralPath $existingVenvPy) { $cands += $existingVenvPy }

  foreach ($glob in @(
    "C:\Program Files\Python3*\python.exe",
    "C:\Python3*\python.exe",
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python3*\python.exe"),
    (Join-Path $env:APPDATA "uv\python\cpython-3.1*\python.exe")
  )) {
    foreach ($m in (Get-ChildItem -Path $glob -ErrorAction SilentlyContinue | Sort-Object FullName -Descending)) {
      $cands += $m.FullName
    }
  }
  $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
  if ($pyLauncher -and (Test-ExeWorks $pyLauncher.Source @("-3", "--version"))) {
    try {
      $lp = (& $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
      if ($lp -and (Test-Path -LiteralPath $lp.Trim())) { $cands += $lp.Trim() }
    } catch {}
  }
  foreach ($cmd in @(Get-Command python, python3 -All -ErrorAction SilentlyContinue)) {
    if ($cmd.Source -and $cmd.Source -notlike "*WindowsApps*") { $cands += $cmd.Source }
  }
  foreach ($py in ($cands | Select-Object -Unique)) {
    if ((Test-Path -LiteralPath $py) -and ($py -notlike "*WindowsApps*")) {
      $prevEap = $ErrorActionPreference
      $ErrorActionPreference = "Continue"
      try {
        $ok = & $py -c "import sys; print(int(sys.version_info >= (3, 10)))" 2>$null
        if ($LASTEXITCODE -eq 0 -and $ok -and $ok.Trim() -eq "1") { return $py }
      } catch {} finally {
        $ErrorActionPreference = $prevEap
      }
    }
  }
  return $null
}

$activePython = Find-AllowedPython
if (-not $activePython) {
  Write-Host "Python 3.10+ not found - trying winget Python 3.11..." -ForegroundColor Yellow
  $wg = Get-Command winget -ErrorAction SilentlyContinue
  if ($wg) {
    try {
      & $wg.Source install -e --id Python.Python.3.11 --source winget --silent --accept-package-agreements --accept-source-agreements
      $activePython = Find-AllowedPython
    } catch {}
  }
  if (-not $activePython) {
    throw "Python 3.10+ not found. Please install Python 3.11+ (e.g. into C:\Program Files\Python311) and re-run."
  }
}

Write-Host "Using Python: $activePython (zero pip/PyPI dependencies required!)" -ForegroundColor Green

# Clean up any half-broken empty .venv or deps left from earlier attempts if not using them
$staleVenv = Join-Path $InstallDir ".venv"
if (($activePython -notlike "$staleVenv*") -and (Test-Path -LiteralPath $staleVenv)) {
  try { Remove-Item -LiteralPath $staleVenv -Recurse -Force } catch {}
}
$staleDeps = Join-Path $InstallDir "deps"
if (Test-Path -LiteralPath $staleDeps) {
  try {
    if ((Get-ChildItem -LiteralPath $staleDeps -Force | Measure-Object).Count -eq 0) {
      Remove-Item -LiteralPath $staleDeps -Recurse -Force
    }
  } catch {}
}

# Verify HikAgent runs cleanly with $activePython + run.py
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
  & $activePython $runnerPy --help | Out-Null
  $rc = $LASTEXITCODE
} finally {
  $ErrorActionPreference = $prevEap
}
if ($rc -ne 0) { throw "Verification failed: cannot run $runnerPy with $activePython (exit $rc)" }

# Check optional Pillow availability (pure-Python JPEG/frozen fallback works without it)
$hasPil = Test-ExeWorks $activePython @("-c", "import PIL.Image")
Write-Host ("Pillow : " + $(if ($hasPil) { "INSTALLED (full pixel luma/std/diff analysis)" } else { "OPTIONAL (using built-in stdlib JPEG & frozen-frame detector)" }))

# 4. Write portable 1-script launcher hik-agent.cmd
$cmdPath = Join-Path $InstallDir "hik-agent.cmd"
$cmdBody = "@echo off`r`nchcp 65001 >nul`r`n`"$activePython`" `"%~dp0run.py`" %*`r`n"
[IO.File]::WriteAllText($cmdPath, $cmdBody, [Text.Encoding]::ASCII)
Write-Host "Created launcher -> $cmdPath" -ForegroundColor Green

# 5. Add InstallDir to User PATH
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath -notlike "*$InstallDir*") {
  $newPath = if ($userPath) { $userPath.TrimEnd(";") + ";" + $InstallDir } else { $InstallDir }
  [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
  $env:Path = $env:Path.TrimEnd(";") + ";" + $InstallDir
  Write-Host "Added to User PATH -> $InstallDir" -ForegroundColor Green
}

# 6. Create Desktop shortcuts pointing DIRECTLY to pythonw.exe / python.exe (AppLocker-safe, zero console flash for UI)
if (-not $NoShortcut) {
  $desktopDir = [Environment]::GetFolderPath("Desktop")
  $sh = New-Object -ComObject WScript.Shell
  $iconFile = Join-Path $InstallDir "web\icon.ico"

  $pyDir = Split-Path -Parent $activePython
  $pythonw = Join-Path $pyDir "pythonw.exe"
  $uiTarget = if (Test-Path -LiteralPath $pythonw) { $pythonw } else { $activePython }

  $uiLnk = Join-Path $desktopDir "Hikvision Monitor.lnk"
  $sc = $sh.CreateShortcut($uiLnk)
  $sc.TargetPath = $uiTarget
  $sc.Arguments = "`"$runnerPy`" ui"
  $sc.WorkingDirectory = $InstallDir
  $sc.Description = "Hikvision Monitor - Live Camera Dashboard & AI Assistant"
  if (Test-Path -LiteralPath $iconFile) { $sc.IconLocation = "$iconFile,0" }
  $sc.Save()
  Write-Host "Desktop shortcut -> $uiLnk (Target: $uiTarget)" -ForegroundColor Green

  $cliLnk = Join-Path $desktopDir "Hikvision CLI Chat.lnk"
  $sc2 = $sh.CreateShortcut($cliLnk)
  $sc2.TargetPath = $activePython
  $sc2.Arguments = "`"$runnerPy`" cli"
  $sc2.WorkingDirectory = $InstallDir
  $sc2.Description = "Hikvision CLI Chat - Local AI Engineer"
  if (Test-Path -LiteralPath $iconFile) { $sc2.IconLocation = "$iconFile,0" }
  $sc2.Save()
  Write-Host "Desktop shortcut -> $cliLnk" -ForegroundColor Green
}

# 7. Environment summary (Ollama & ffmpeg)
$ff = Get-Command ffmpeg -ErrorAction SilentlyContinue
Write-Host ("ffmpeg : " + $(if ($ff) { $ff.Source } else { "NOT FOUND (optional; HTTP ISAPI live video & snapshots work without it)" }))
try {
  $tags = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 2
  $names = ($tags.models | ForEach-Object { $_.name }) -join ", "
  Write-Host "Ollama : ONLINE ($names)" -ForegroundColor Cyan
} catch {
  Write-Host "Ollama : OFFLINE (live video, snapshots, dashboard & Windows alerts work without Ollama)" -ForegroundColor Yellow
}

$cfgFile = Join-Path $InstallDir "config.json"
$hasExistingCfg = Test-Path -LiteralPath $cfgFile

Write-Host "`nInstalled cleanly! Double-click 'Hikvision Monitor' on your Desktop to open the dashboard." -ForegroundColor Green
if ($hasExistingCfg) {
  Write-Host "Existing config.json preserved -> $cfgFile" -ForegroundColor Cyan
}

if (-not $SkipSetup -and -not $hasExistingCfg) {
  & $activePython $runnerPy setup
}

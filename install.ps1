# One-Line / One-Script Installer for HikAgent (works on ANY Windows 10/11 PC)
# One-line remote install (works even without Git, without uv, and under corporate AppLocker):
#   irm https://raw.githubusercontent.com/tagiriskaliev18-hash/HikAgent/main/install.ps1 | iex
# Local install inside cloned/copied folder:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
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

Write-Host "=== HikAgent Installer ===" -ForegroundColor Cyan
Write-Host "Target directory: $InstallDir"

function Test-ExeWorks([string]$ExePath, [string[]]$TestArgs) {
  if (-not $ExePath -or -not (Test-Path -LiteralPath $ExePath)) { return $false }
  try {
    $null = & $ExePath @TestArgs 2>$null
    return ($LASTEXITCODE -eq 0)
  } catch {
    return $false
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

if (-not (Test-Path -LiteralPath (Join-Path $InstallDir "run.py"))) {
  throw "run.py not found in '$InstallDir' after download."
}

# 3. Detect usable uv (skip if blocked by corporate Group Policy / AppLocker)
$uvPath = $null
foreach ($candUv in @(
  (Get-Command uv -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
  (Join-Path $env:USERPROFILE ".local\bin\uv.exe")
)) {
  if ($candUv -and (Test-ExeWorks $candUv @("--version"))) {
    $uvPath = $candUv
    break
  }
}

# 4. Find a real, allowed Python 3.10+ executable (skip WindowsApps Store stub & blocked binaries)
function Find-RealPython {
  $cands = @()
  # Prefer Program Files / system installations first (allowed by corporate AppLocker)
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
  if ($uvPath) {
    try {
      $found = (& $uvPath python find 2>$null | Select-Object -First 1)
      if ($found -and (Test-Path -LiteralPath $found.Trim())) { $cands += $found.Trim() }
    } catch {}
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
      try {
        $ok = & $py -c "import sys; print(int(sys.version_info >= (3, 10)))" 2>$null
        if ($LASTEXITCODE -eq 0 -and $ok -and $ok.Trim() -eq "1") { return $py }
      } catch {}
    }
  }
  return $null
}

$realPy = Find-RealPython
if (-not $realPy) {
  Write-Host "Python 3.10+ not found - trying winget Python 3.11..." -ForegroundColor Yellow
  $wg = Get-Command winget -ErrorAction SilentlyContinue
  if ($wg) {
    try {
      & $wg.Source install -e --id Python.Python.3.11 --silent --accept-package-agreements --accept-source-agreements
      $realPy = Find-RealPython
    } catch {}
  }
  if (-not $realPy) {
    throw "Python 3.10+ not found. Please install Python 3.11+ (e.g. into C:\Program Files\Python311) and re-run."
  }
}
Write-Host "Using Python: $realPy" -ForegroundColor Cyan

# 5. Prepare isolated dependencies:
#    Prefer .venv if allowed; if Group Policy blocks executing .venv\Scripts\python.exe under C:\Users,
#    automatically install packages into $InstallDir\deps and execute using the allowed system Python!
$venvDir = Join-Path $InstallDir ".venv"
$venvPy = Join-Path $venvDir "Scripts\python.exe"
$depsDir = Join-Path $InstallDir "deps"
$activePython = $null

$useVenv = $false
if (Test-ExeWorks $venvPy @("--version")) {
  $useVenv = $true
} elseif (-not (Test-Path -LiteralPath $depsDir)) {
  $prevEap = $ErrorActionPreference
  $ErrorActionPreference = "Continue"
  try {
    if ($uvPath) {
      Write-Host "Creating .venv via uv..." -ForegroundColor Cyan
      & $uvPath venv $venvDir --python $realPy
    } else {
      Write-Host "Creating .venv via python -m venv..." -ForegroundColor Cyan
      & $realPy -m venv $venvDir
    }
    if ($LASTEXITCODE -eq 0 -and (Test-ExeWorks $venvPy @("--version"))) {
      $useVenv = $true
    } else {
      Write-Host "Group Policy restricts running .venv python.exe - switching to portable deps/ mode..." -ForegroundColor Yellow
      try { if (Test-Path -LiteralPath $venvDir) { Remove-Item -LiteralPath $venvDir -Recurse -Force } } catch {}
    }
  } catch {
    Write-Host "Switching to portable deps/ mode with system Python..." -ForegroundColor Yellow
    try { if (Test-Path -LiteralPath $venvDir) { Remove-Item -LiteralPath $venvDir -Recurse -Force } } catch {}
  } finally {
    $ErrorActionPreference = $prevEap
  }
}

$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
  if ($useVenv) {
    Write-Host "Installing dependencies into .venv..." -ForegroundColor Cyan
    if ($uvPath) {
      & $uvPath pip install --python $venvPy requests
      if ($LASTEXITCODE -ne 0) { throw "uv pip install requests failed" }
      & $uvPath pip install --python $venvPy pillow
      & $uvPath pip install --python $venvPy --no-deps -e $InstallDir
    } else {
      & $venvPy -m pip install --disable-pip-version-check -q requests
      if ($LASTEXITCODE -ne 0) { throw "pip install requests into .venv failed" }
      & $venvPy -m pip install --disable-pip-version-check -q pillow
      & $venvPy -m pip install --disable-pip-version-check -q --no-deps -e $InstallDir
    }
    $activePython = $venvPy
  } else {
    Write-Host "Installing dependencies into $depsDir (using system Python)..." -ForegroundColor Cyan
    New-Item -ItemType Directory -Force -Path $depsDir | Out-Null
    $env:PIP_USER = "0"
    & $realPy -m pip install --disable-pip-version-check --no-warn-script-location --upgrade --target $depsDir requests
    if ($LASTEXITCODE -ne 0) {
      # Check if requests is already available globally (e.g. offline corporate PC)
      & $realPy -c "import requests" 2>$null
      if ($LASTEXITCODE -ne 0) { throw "pip install --target deps requests failed (exit $LASTEXITCODE)" }
      Write-Host "Using pre-installed global requests package." -ForegroundColor Yellow
    }
    & $realPy -m pip install --disable-pip-version-check --no-warn-script-location --upgrade --target $depsDir pillow
    if ($LASTEXITCODE -ne 0) {
      Write-Host "Warning: Pillow could not be installed; basic JPEG/frozen-frame checks remain active." -ForegroundColor Yellow
    }
    $activePython = $realPy
  }
} finally {
  $ErrorActionPreference = $prevEap
}

# Verify import works cleanly with $activePython + run.py
$runnerPy = Join-Path $InstallDir "run.py"
& $activePython $runnerPy --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Verification failed: cannot run $runnerPy with $activePython" }

# 6. Write portable 1-script launcher hik-agent.cmd
$cmdPath = Join-Path $InstallDir "hik-agent.cmd"
$cmdBody = "@echo off`r`nchcp 65001 >nul`r`n`"$activePython`" `"%~dp0run.py`" %*`r`n"
[IO.File]::WriteAllText($cmdPath, $cmdBody, [Text.Encoding]::ASCII)
Write-Host "Created launcher -> $cmdPath" -ForegroundColor Green

# 7. Add InstallDir to User PATH
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath -notlike "*$InstallDir*") {
  $newPath = if ($userPath) { $userPath.TrimEnd(";") + ";" + $InstallDir } else { $InstallDir }
  [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
  $env:Path = $env:Path.TrimEnd(";") + ";" + $InstallDir
  Write-Host "Added to User PATH -> $InstallDir" -ForegroundColor Green
}

# 8. Create Desktop shortcut pointing DIRECTLY to $activePython (avoids AppLocker blocking .cmd in C:\Users)
if (-not $NoShortcut) {
  $desktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "Hikvision Monitor.lnk"
  $sh = New-Object -ComObject WScript.Shell
  $sc = $sh.CreateShortcut($desktopLnk)
  $sc.TargetPath = $activePython
  $sc.Arguments = "`"$runnerPy`" ui"
  $sc.WorkingDirectory = $InstallDir
  $sc.Description = "Hikvision Monitor - Dashboard & AI Agent"
  $sc.Save()
  Write-Host "Desktop shortcut -> $desktopLnk" -ForegroundColor Green
}

# 9. Environment summary (Ollama & ffmpeg)
$ff = Get-Command ffmpeg -ErrorAction SilentlyContinue
Write-Host ("ffmpeg : " + $(if ($ff) { $ff.Source } else { "NOT FOUND (optional RTSP fallback; HTTP ISAPI snapshots work without it)" }))
try {
  $tags = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 3
  $names = ($tags.models | ForEach-Object { $_.name }) -join ", "
  Write-Host "Ollama : ONLINE ($names)" -ForegroundColor Cyan
} catch {
  Write-Host "Ollama : OFFLINE (for local AI chat install Ollama and pull e.g. 'ollama pull qwen3:8b')" -ForegroundColor Yellow
}

Write-Host "`nDone! Launch dashboard anytime via Desktop shortcut 'Hikvision Monitor' or run 'hik-agent'." -ForegroundColor Green

if (-not $SkipSetup) {
  & $activePython $runnerPy setup
}

# One-Line / One-Script Installer for HikAgent (works on ANY Windows 10/11 PC)
# One-line remote install (no Git or Python required beforehand):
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

# 2. Fetch or update project files (without touching existing config.json / snapshots / .venv)
$hasLocalSource = $scriptDir -and (Test-Path -LiteralPath (Join-Path $scriptDir "hikagent\cli.py"))
$alreadyInstalled = Test-Path -LiteralPath (Join-Path $InstallDir "hikagent\cli.py")

if (-not $alreadyInstalled) {
  New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
  if ($hasLocalSource -and ($scriptDir -ne $InstallDir)) {
    Get-ChildItem -LiteralPath $scriptDir -Force | Where-Object {
      $_.Name -notin @(".venv", "snapshots", "config.json", "alerts.log", ".git", ".pytest_cache", "hikagent.egg-info")
    } | ForEach-Object {
      Copy-Item -LiteralPath $_.FullName -Destination $InstallDir -Recurse -Force
    }
  } elseif (Get-Command git -ErrorAction SilentlyContinue) {
    Write-Host "Cloning $RepoUrl -> $InstallDir ..." -ForegroundColor Cyan
    if ((Get-ChildItem -LiteralPath $InstallDir -Force | Measure-Object).Count -gt 0) {
      $tmpClone = Join-Path $InstallDir ("_tmp_clone_" + [Guid]::NewGuid().ToString("N"))
      try {
        & git clone --depth 1 $RepoUrl $tmpClone
        if ($LASTEXITCODE -ne 0) { throw "git clone failed with exit $LASTEXITCODE" }
        Get-ChildItem -LiteralPath $tmpClone -Force | Where-Object {
          $_.Name -notin @("config.json", "snapshots", ".venv")
        } | ForEach-Object {
          Copy-Item -LiteralPath $_.FullName -Destination $InstallDir -Recurse -Force
        }
      } finally {
        try { if (Test-Path -LiteralPath $tmpClone) { Remove-Item -LiteralPath $tmpClone -Recurse -Force } } catch {}
      }
    } else {
      & git clone --depth 1 $RepoUrl $InstallDir
      if ($LASTEXITCODE -ne 0) { throw "git clone failed with exit $LASTEXITCODE" }
    }
  } else {
    Write-Host "Git not found - downloading archive from GitHub..." -ForegroundColor Cyan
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
      Get-ChildItem -LiteralPath $extracted.FullName -Force | Where-Object {
        $_.Name -notin @("config.json", "snapshots", ".venv")
      } | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $InstallDir -Recurse -Force
      }
    } finally {
      try { if (Test-Path -LiteralPath $tmpRoot) { Remove-Item -LiteralPath $tmpRoot -Recurse -Force } } catch {}
    }
  }
} elseif (-not $hasLocalSource -and (Test-Path -LiteralPath (Join-Path $InstallDir ".git")) -and (Get-Command git -ErrorAction SilentlyContinue)) {
  Write-Host "Updating existing git clone in $InstallDir ..." -ForegroundColor Cyan
  & git -C $InstallDir pull --ff-only 2>$null
}

if (-not (Test-Path -LiteralPath (Join-Path $InstallDir "hikagent\cli.py"))) {
  throw "hikagent\cli.py not found in '$InstallDir' after download."
}

# 3. Find a real Python 3.10+ executable (skip WindowsApps Store stub)
function Find-RealPython {
  $cands = @()
  $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
  if (-not $uvCmd -and (Test-Path (Join-Path $env:USERPROFILE ".local\bin\uv.exe"))) {
    $uvCmd = Get-Item (Join-Path $env:USERPROFILE ".local\bin\uv.exe")
  }
  if ($uvCmd) {
    $uvPath = if ($uvCmd.PSObject.Properties["Source"]) { $uvCmd.Source } else { $uvCmd.FullName }
    try {
      $found = (& $uvPath python find 2>$null | Select-Object -First 1)
      if ($found -and (Test-Path $found)) { $cands += $found.Trim() }
    } catch {}
  }
  foreach ($glob in @(
    (Join-Path $env:APPDATA "uv\python\cpython-3.1*\python.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python3*\python.exe"),
    "C:\Python3*\python.exe",
    "C:\Program Files\Python3*\python.exe"
  )) {
    foreach ($m in (Get-ChildItem -Path $glob -ErrorAction SilentlyContinue | Sort-Object FullName -Descending)) {
      $cands += $m.FullName
    }
  }
  $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
  if ($pyLauncher) {
    try {
      $lp = (& $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
      if ($lp -and (Test-Path $lp.Trim())) { $cands += $lp.Trim() }
    } catch {}
  }
  foreach ($cmd in @(Get-Command python, python3 -All -ErrorAction SilentlyContinue)) {
    if ($cmd.Source -and $cmd.Source -notlike "*WindowsApps*") { $cands += $cmd.Source }
  }
  foreach ($py in ($cands | Select-Object -Unique)) {
    if ((Test-Path $py) -and ($py -notlike "*WindowsApps*")) {
      try {
        $ok = & $py -c "import sys; print(int(sys.version_info >= (3, 10)))" 2>$null
        if ($ok -and $ok.Trim() -eq "1") { return $py }
      } catch {}
    }
  }
  return $null
}

$venvPy = Join-Path $InstallDir ".venv\Scripts\python.exe"
$uvExe = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uvExe -and (Test-Path (Join-Path $env:USERPROFILE ".local\bin\uv.exe"))) {
  $uvExe = Get-Item (Join-Path $env:USERPROFILE ".local\bin\uv.exe")
}

if (-not (Test-Path $venvPy)) {
  $realPy = Find-RealPython
  if (-not $realPy) {
    Write-Host "Python 3.10+ not found - installing lightweight uv + Python 3.11 automatically..." -ForegroundColor Yellow
    if (-not $uvExe) {
      Invoke-RestMethod "https://astral.sh/uv/install.ps1" | Invoke-Expression
      $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
      if (Test-Path (Join-Path $env:USERPROFILE ".local\bin\uv.exe")) {
        $uvExe = Get-Item (Join-Path $env:USERPROFILE ".local\bin\uv.exe")
      }
    }
    if ($uvExe) {
      $uvPath = if ($uvExe.PSObject.Properties["Source"]) { $uvExe.Source } else { $uvExe.FullName }
      & $uvPath python install 3.11
      $realPy = Find-RealPython
    }
    if (-not $realPy -and (Get-Command winget -ErrorAction SilentlyContinue)) {
      & winget install -e --id Python.Python.3.11 --silent --accept-package-agreements --accept-source-agreements
      $realPy = Find-RealPython
    }
    if (-not $realPy) {
      throw "Could not install Python 3.10+ automatically. Please install Python 3.11 from python.org and re-run."
    }
  }

  Write-Host "Creating .venv using $realPy ..." -ForegroundColor Cyan
  if ($uvExe) {
    $uvPath = if ($uvExe.PSObject.Properties["Source"]) { $uvExe.Source } else { $uvExe.FullName }
    & $uvPath venv (Join-Path $InstallDir ".venv") --python $realPy
    if ($LASTEXITCODE -ne 0) { throw "uv venv failed" }
    & $uvPath pip install --python $venvPy requests pillow
    if ($LASTEXITCODE -ne 0) { throw "uv pip install failed" }
    & $uvPath pip install --python $venvPy --no-deps -e $InstallDir
  } else {
    & $realPy -m venv (Join-Path $InstallDir ".venv")
    if ($LASTEXITCODE -ne 0) { throw "python -m venv failed" }
    & $venvPy -m pip install --upgrade pip -q
    & $venvPy -m pip install requests pillow
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
    & $venvPy -m pip install --no-deps -e $InstallDir
  }
  if ($LASTEXITCODE -ne 0) { throw "Package setup failed" }
} else {
  Write-Host "Using existing .venv -> $venvPy" -ForegroundColor Green
  if ($uvExe) {
    $uvPath = if ($uvExe.PSObject.Properties["Source"]) { $uvExe.Source } else { $uvExe.FullName }
    & $uvPath pip install --python $venvPy requests pillow | Out-Null
    & $uvPath pip install --python $venvPy --no-deps -e $InstallDir | Out-Null
  } else {
    & $venvPy -m pip install -q requests pillow
    & $venvPy -m pip install -q --no-deps -e $InstallDir
  }
}

# 4. Write portable 1-script launcher hik-agent.cmd
$cmdPath = Join-Path $InstallDir "hik-agent.cmd"
$cmdBody = "@echo off`r`nchcp 65001 >nul`r`nset `"PYTHONPATH=%~dp0`"`r`n`"%~dp0.venv\Scripts\python.exe`" -m hikagent %*`r`n"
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

# 6. Create Desktop shortcut
if (-not $NoShortcut) {
  $desktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "Hikvision Monitor.lnk"
  $sh = New-Object -ComObject WScript.Shell
  $sc = $sh.CreateShortcut($desktopLnk)
  $sc.TargetPath = $cmdPath
  $sc.Arguments = "ui"
  $sc.WorkingDirectory = $InstallDir
  $sc.Description = "Hikvision Monitor - Dashboard & AI Agent"
  $sc.Save()
  Write-Host "Desktop shortcut -> $desktopLnk" -ForegroundColor Green
}

# 7. Environment summary (Ollama & ffmpeg)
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
  & $venvPy -m hikagent setup
}

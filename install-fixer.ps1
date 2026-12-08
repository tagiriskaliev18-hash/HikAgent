# Standalone Zero-Dependency Installer for Hikvision AI Fixer
# Connects any fast LLM API (DeepSeek / OpenRouter / Gemini / OpenAI / Claude / Groq / Custom)
# directly to your local HikAgent folder on Windows (AppLocker & corporate proxy safe).
param(
  [string]$InstallDir = "",
  [string]$FixerUrl = "https://raw.githubusercontent.com/tagiriskaliev18-hash/HikAgent/main/hik_ai_fixer.py",
  [switch]$NoLaunch,
  [switch]$NoShortcut
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# Fix broken 8.3 short-path TEMP/TMP on profiles with dots in username
$longTemp = Join-Path $env:USERPROFILE "AppData\Local\Temp"
if (-not (Test-Path -LiteralPath $longTemp)) {
  New-Item -ItemType Directory -Force -Path $longTemp | Out-Null
}
if (($env:TEMP -like "*~*") -or (-not (Test-Path -LiteralPath $env:TEMP))) {
  $env:TEMP = $longTemp
  $env:TMP  = $longTemp
}

# 1. Locate existing HikAgent directory
if (-not $InstallDir) {
  $candDirs = @()
  if (Test-Path -LiteralPath "D:\") { $candDirs += "D:\HikAgent" }
  $candDirs += (Join-Path $env:USERPROFILE "HikAgent")
  $candDirs += (Get-Location).Path
  foreach ($cand in $candDirs) {
    if ($cand -and (Test-Path -LiteralPath $cand) -and (Test-Path -LiteralPath ([IO.Path]::Combine($cand, "hikagent\hikvision.py")))) {
      $InstallDir = $cand
      break
    }
  }
  if (-not $InstallDir) {
    if (Test-Path -LiteralPath "D:\") {
      $InstallDir = "D:\HikAgent"
    } else {
      $InstallDir = Join-Path $env:USERPROFILE "HikAgent"
    }
  }
}

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
Write-Host "=== Hikvision AI Fixer Installer ===" -ForegroundColor Cyan
Write-Host "Target directory: $InstallDir"

# 2. Download standalone hik_ai_fixer.py (preserves config.json, fixer_config.json, snapshots)
$fixerPy = Join-Path $InstallDir "hik_ai_fixer.py"
$scriptPath = $MyInvocation.MyCommand.Path
$scriptDir = if ($scriptPath) { Split-Path -Parent $scriptPath } else { "" }
$localSrc = if ($scriptDir) { Join-Path $scriptDir "hik_ai_fixer.py" } else { "" }

if ($localSrc -and (Test-Path -LiteralPath $localSrc) -and ($localSrc -ne $fixerPy)) {
  Copy-Item -LiteralPath $localSrc -Destination $fixerPy -Force
} elseif (-not ($localSrc -and ($localSrc -eq $fixerPy))) {
  Write-Host "Downloading hik_ai_fixer.py ..." -ForegroundColor Cyan
  Invoke-WebRequest -Uri $FixerUrl -OutFile $fixerPy -UseBasicParsing -TimeoutSec 45
}

if (-not (Test-Path -LiteralPath $fixerPy)) {
  throw "Failed to install hik_ai_fixer.py into $InstallDir"
}

# 3. Find AppLocker-safe Python 3.10+ interpreter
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
  throw "Python 3.10+ not found. Please install Python 3.11+ (e.g. C:\Program Files\Python311) and re-run."
}
Write-Host "Using Python: $activePython (zero pip dependencies required)" -ForegroundColor Green

# 4. Write hik-fixer.cmd launcher
$cmdPath = Join-Path $InstallDir "hik-fixer.cmd"
$cmdBody = "@echo off`r`nchcp 65001 >nul`r`n`"$activePython`" `"%~dp0hik_ai_fixer.py`" %*`r`n"
[IO.File]::WriteAllText($cmdPath, $cmdBody, [Text.Encoding]::ASCII)
Write-Host "Created launcher -> $cmdPath" -ForegroundColor Green

# 5. Create Desktop shortcut pointing directly to python.exe (AppLocker-safe)
if (-not $NoShortcut) {
  $desktopDir = [Environment]::GetFolderPath("Desktop")
  $sh = New-Object -ComObject WScript.Shell
  $iconFile = Join-Path $InstallDir "web\icon.ico"
  $lnkPath = Join-Path $desktopDir "Hikvision AI Fixer.lnk"
  $sc = $sh.CreateShortcut($lnkPath)
  $sc.TargetPath = $activePython
  $sc.Arguments = "`"$fixerPy`""
  $sc.WorkingDirectory = $InstallDir
  $sc.Description = "Hikvision AI Fixer - Autonomous API Engineer"
  if (Test-Path -LiteralPath $iconFile) { $sc.IconLocation = "$iconFile,0" }
  $sc.Save()
  Write-Host "Desktop shortcut -> $lnkPath" -ForegroundColor Green
}

Write-Host "`nReady! Starting Hikvision AI Fixer..." -ForegroundColor Cyan
if (-not $NoLaunch) {
  $launchArgs = @($fixerPy, "--dir", $InstallDir)
  if ($env:HIK_FIXER_AUTO -eq "1") { $launchArgs += "--auto" }
  & $activePython @launchArgs
}

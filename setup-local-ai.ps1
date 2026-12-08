# Zero-Cloud Local AI Setup for HikAgent on Windows (Ollama + Auto Hardware Sizing)
# Installs/starts local Ollama, picks the smartest model for this PC's RAM/GPU,
# wires BOTH Hikvision Monitor (config.json) and Hikvision AI Fixer (fixer_config.json)
# to 100% local inference (16k context, think=false), and launches the local AI engineer.
param(
  [string]$InstallDir = "",
  [string]$Model = "",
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

Write-Host "=== HikAgent Local AI Setup (100% Local Ollama) ===" -ForegroundColor Cyan

# 1. Locate HikAgent folder safely (never throws if D: does not exist)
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
    $InstallDir = if (Test-Path -LiteralPath "D:\") { "D:\HikAgent" } else { Join-Path $env:USERPROFILE "HikAgent" }
  }
}
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
Write-Host "HikAgent folder : $InstallDir"

# 2. Hardware check (CPU, RAM, GPU, free disk) -> auto-pick smartest fitting model
$cpuInfo = Get-CimInstance Win32_Processor -ErrorAction SilentlyContinue | Select-Object -First 1
$osInfo  = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue
$gpus    = @(Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue)
$totalRamGb = if ($osInfo) { [Math]::Round($osInfo.TotalVisibleMemorySize / 1MB, 1) } else { 8.0 }
$freeRamGb  = if ($osInfo) { [Math]::Round($osInfo.FreePhysicalMemory / 1MB, 1) } else { 4.0 }

$maxVramGb = 0.0
$gpuNames = @()
foreach ($g in $gpus) {
  if ($g.Name) { $gpuNames += $g.Name }
  if ($g.AdapterRAM -and ($g.Name -notmatch "Basic|Microsoft|Virtual|Remote")) {
    $vgb = [Math]::Round([double]$g.AdapterRAM / 1GB, 1)
    if ($vgb -gt $maxVramGb) { $maxVramGb = $vgb }
  }
}
# Check nvidia-smi for exact VRAM > 4GB (WMI AdapterRAM caps at 4GB)
$nvsmi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($nvsmi) {
  try {
    $vraw = (& $nvsmi.Source --query-gpu=memory.total --format=csv,noheader,nounits 2>$null | Select-Object -First 1)
    if ($vraw -and ($vraw.Trim() -match "^\d+$")) {
      $nvGb = [Math]::Round([double]$vraw.Trim() / 1024.0, 1)
      if ($nvGb -gt $maxVramGb) { $maxVramGb = $nvGb }
    }
  } catch {}
}

$sysDrive = (Split-Path -Qualifier $env:USERPROFILE).TrimEnd(":")
$diskInfo = Get-PSDrive -Name $sysDrive -ErrorAction SilentlyContinue
$freeDiskGb = if ($diskInfo) { [Math]::Round($diskInfo.Free / 1GB, 1) } else { 20.0 }

Write-Host ("CPU             : " + $(if ($cpuInfo) { "$($cpuInfo.Name) ($($cpuInfo.NumberOfLogicalProcessors) threads)" } else { "Unknown" }))
Write-Host ("RAM             : $totalRamGb GB total ($freeRamGb GB free)")
Write-Host ("GPU             : " + $(if ($gpuNames.Count -gt 0) { ($gpuNames -join ", ") + " (max VRAM ~$maxVramGb GB)" } else { "Integrated / None" }))
Write-Host ("Free disk (${sysDrive}:)  : $freeDiskGb GB")

$recModel = "qwen3:4b"
if (($maxVramGb -ge 10.0) -or ($totalRamGb -ge 28.0 -and $freeDiskGb -ge 18.0)) {
  $recModel = "qwen3:14b"
} elseif (($maxVramGb -ge 6.0) -or ($totalRamGb -ge 14.0 -and $freeDiskGb -ge 12.0)) {
  $recModel = "qwen3:8b"
} elseif ($totalRamGb -ge 7.5 -and $freeDiskGb -ge 6.0) {
  $recModel = "qwen3:4b"
} else {
  $recModel = "qwen3:1.7b"
}

if (-not $Model) {
  Write-Host "`nRecommended local model for this PC: $recModel (native tool calling + Russian)" -ForegroundColor Green
  Write-Host "Options: qwen3:4b (~2.6 GB, fast CPU), qwen3:8b (~5.2 GB, smart), qwen2.5-coder:7b (~4.7 GB), qwen3:14b (~9.3 GB)" -ForegroundColor DarkGray
  $chosen = (Read-Host "Model to use [Enter = $recModel]").Trim()
  $Model = if ($chosen) { $chosen } else { $recModel }
}
Write-Host "Selected model  : $Model" -ForegroundColor Cyan

# 3. Find or install official signed Ollama
function Find-OllamaExe {
  $cands = @(
    "C:\Program Files\Ollama\ollama.exe",
    (Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe")
  )
  $cmd = Get-Command ollama -ErrorAction SilentlyContinue
  if ($cmd -and $cmd.Source) { $cands += $cmd.Source }
  foreach ($p in ($cands | Select-Object -Unique)) {
    if ($p -and (Test-Path -LiteralPath $p)) { return $p }
  }
  return $null
}

function Test-OllamaRunnable([string]$ExePath) {
  if (-not $ExePath -or -not (Test-Path -LiteralPath $ExePath)) { return $false }
  $prevEap = $ErrorActionPreference
  $ErrorActionPreference = "Continue"
  try {
    $out = & $ExePath --version 2>&1
    return ($LASTEXITCODE -eq 0)
  } catch {
    return $false
  } finally {
    $ErrorActionPreference = $prevEap
  }
}

function Test-OllamaApi {
  try {
    $r = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 2
    return $true
  } catch {
    return $false
  }
}

$ollamaExe = Find-OllamaExe
if (-not $ollamaExe) {
  Write-Host "`nOllama not found. Installing official signed Ollama..." -ForegroundColor Yellow
  $installed = $false
  $wg = Get-Command winget -ErrorAction SilentlyContinue
  if ($wg) {
    Write-Host "Trying winget install Ollama.Ollama ..." -ForegroundColor Cyan
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
      & $wg.Source install -e --id Ollama.Ollama --silent --accept-package-agreements --accept-source-agreements
      if ($LASTEXITCODE -eq 0) { $installed = $true }
    } catch {} finally {
      $ErrorActionPreference = $prevEap
    }
    $ollamaExe = Find-OllamaExe
  }
  if (-not $ollamaExe) {
    $setupUrl = "https://ollama.com/download/OllamaSetup.exe"
    $setupPath = Join-Path $env:TEMP "OllamaSetup.exe"
    Write-Host "Downloading official installer from $setupUrl ..." -ForegroundColor Cyan
    try {
      Invoke-WebRequest -Uri $setupUrl -OutFile $setupPath -UseBasicParsing -TimeoutSec 180
      Write-Host "Running OllamaSetup.exe /VERYSILENT /NORESTART (wait ~20-40 sec)..." -ForegroundColor Cyan
      $p = Start-Process -FilePath $setupPath -ArgumentList "/VERYSILENT","/NORESTART" -Wait -PassThru
      Start-Sleep -Seconds 2
      $ollamaExe = Find-OllamaExe
    } catch {
      Write-Host "[ERROR] Could not download or run OllamaSetup.exe: $($_.Exception.Message)" -ForegroundColor Red
    }
  }
}

if (-not $ollamaExe) {
  throw "Ollama could not be installed automatically (check network access to ollama.com or corporate AppLocker policy)."
}

Write-Host "Ollama binary   : $ollamaExe" -ForegroundColor Green
if (-not (Test-OllamaRunnable $ollamaExe)) {
  Write-Host "`n[BLOCKED] Windows AppLocker blocked running '$ollamaExe'." -ForegroundColor Red
  Write-Host "Sanctioned options:" -ForegroundColor Yellow
  Write-Host "  1) Ask IT/admin to install Ollama into C:\Program Files\Ollama (allowed path), OR" -ForegroundColor Yellow
  Write-Host "  2) Connect Hikvision Monitor Settings -> LLM to your RTX 3070/4060 PC BigMoeOnEdge in LAN." -ForegroundColor Yellow
  exit 1
}

# 4. Ensure Ollama server is running with 16k context window
$env:OLLAMA_HOST = "127.0.0.1:11434"
$env:OLLAMA_CONTEXT_LENGTH = "16384"
try { [Environment]::SetEnvironmentVariable("OLLAMA_CONTEXT_LENGTH", "16384", "User") } catch {}

if (-not (Test-OllamaApi)) {
  Write-Host "Starting local Ollama service (127.0.0.1:11434, 16k context)..." -ForegroundColor Cyan
  Start-Process -FilePath $ollamaExe -ArgumentList "serve" -WindowStyle Hidden
  $ready = $false
  for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 700
    if (Test-OllamaApi) { $ready = $true; break }
  }
  if (-not $ready) {
    throw "Ollama server did not respond on http://127.0.0.1:11434 within 20 seconds."
  }
}
Write-Host "Ollama API      : ONLINE (http://127.0.0.1:11434)" -ForegroundColor Green

# 5. Pull selected model if not already present
$tags = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 5
$haveModel = $false
foreach ($m in @($tags.models)) {
  if ($m.name -eq $Model -or $m.name -eq "${Model}:latest") { $haveModel = $true; break }
}
if (-not $haveModel) {
  Write-Host "`nDownloading local model '$Model' (one-time download)..." -ForegroundColor Cyan
  & $ollamaExe pull $Model
  if ($LASTEXITCODE -ne 0) {
    throw "ollama pull $Model failed with exit code $LASTEXITCODE"
  }
} else {
  Write-Host "Model '$Model' is already downloaded locally." -ForegroundColor Green
}

# 6. Warmup & speed check
Write-Host "Warming up '$Model' locally..." -ForegroundColor Cyan
$warmPayload = @{
  model = $Model
  messages = @(@{ role = "user"; content = "Reply with one word: OK" })
  stream = $false
  think = $false
  options = @{ num_ctx = 16384; temperature = 0.2 }
} | ConvertTo-Json -Depth 8 -Compress
$warmBytes = [Text.Encoding]::UTF8.GetBytes($warmPayload)
try {
  $wreq = [Net.HttpWebRequest]::Create("http://127.0.0.1:11434/api/chat")
  $wreq.Method = "POST"
  $wreq.ContentType = "application/json; charset=utf-8"
  $wreq.Proxy = $null
  $wreq.Timeout = 180000
  $wreq.ContentLength = $warmBytes.Length
  $ws = $wreq.GetRequestStream(); $ws.Write($warmBytes, 0, $warmBytes.Length); $ws.Close()
  $wresp = $wreq.GetResponse()
  $wsr = New-Object IO.StreamReader($wresp.GetResponseStream(), [Text.Encoding]::UTF8)
  $wjson = $wsr.ReadToEnd() | ConvertFrom-Json
  $wsr.Close(); $wresp.Close()
  $tps = if ($wjson.eval_duration -and $wjson.eval_count) {
    [Math]::Round(($wjson.eval_count / ($wjson.eval_duration / 1e9)), 1)
  } else { 0 }
  Write-Host "Local warmup OK : speed ~$tps tok/s" -ForegroundColor Green
} catch {
  Write-Host "[WARN] Warmup check failed: $($_.Exception.Message)" -ForegroundColor Yellow
}

# 7. Find AppLocker-safe Python 3.10+ for HikAgent & hik_ai_fixer.py
function Find-AllowedPython {
  $cands = @()
  $venvPy = Join-Path $InstallDir ".venv\Scripts\python.exe"
  if (Test-Path -LiteralPath $venvPy) { $cands += $venvPy }
  foreach ($glob in @(
    "C:\Program Files\Python3*\python.exe",
    "C:\Python3*\python.exe",
    (Join-Path $env:LOCALAPPDATA "Programs\Python\Python3*\python.exe")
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
  throw "Python 3.10+ not found. Please install Python 3.11+ into C:\Program Files\Python311."
}

# 8. Download/refresh hik_ai_fixer.py (supports native Ollama 16k tool calling)
$fixerPy = Join-Path $InstallDir "hik_ai_fixer.py"
$scriptPath = $MyInvocation.MyCommand.Path
$scriptDir = if ($scriptPath) { Split-Path -Parent $scriptPath } else { "" }
$localFixer = if ($scriptDir) { Join-Path $scriptDir "hik_ai_fixer.py" } else { "" }
if ($localFixer -and (Test-Path -LiteralPath $localFixer) -and ($localFixer -ne $fixerPy)) {
  Copy-Item -LiteralPath $localFixer -Destination $fixerPy -Force
} elseif (-not ($localFixer -and ($localFixer -eq $fixerPy))) {
  try {
    Invoke-WebRequest -Uri $FixerUrl -OutFile $fixerPy -UseBasicParsing -TimeoutSec 45
  } catch {
    if (-not (Test-Path -LiteralPath $fixerPy)) { throw }
    Write-Host "[WARN] Could not refresh hik_ai_fixer.py from GitHub; using existing local copy." -ForegroundColor Yellow
  }
}

# 9. Wire BOTH config.json (Hikvision Monitor app) AND fixer_config.json (local AI engineer) via Python UTF-8
$wirePy = Join-Path $InstallDir "_tmp_wire_local_ai.py"
$wireScript = @'
import json, shutil, sys
from pathlib import Path

work_dir = Path(sys.argv[1])
model = sys.argv[2]

cfg_path = work_dir / "config.json"
if cfg_path.is_file():
    shutil.copy2(cfg_path, work_dir / "config.json.bak")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
else:
    cfg = {}

llm = cfg.setdefault("llm", {})
llm["provider"] = "ollama"
llm["ollama_url"] = "http://127.0.0.1:11434"
llm["model"] = model
llm["think"] = False
llm["temperature"] = 0.2
cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

fcfg_path = work_dir / "fixer_config.json"
fcfg = {
    "provider": "ollama",
    "protocol": "ollama",
    "api_base": "http://127.0.0.1:11434",
    "model": model,
    "api_key": "",
    "num_ctx": 16384,
    "think": False,
    "temperature": 0.2,
    "insecure_ssl": False,
}
fcfg_path.write_text(json.dumps(fcfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print("WIRED_OK", model)
'@
try {
  [IO.File]::WriteAllText($wirePy, $wireScript, [Text.Encoding]::ASCII)
  & $activePython $wirePy $InstallDir $Model
  if ($LASTEXITCODE -ne 0) { throw "Failed to write local model configuration." }
} finally {
  if (Test-Path -LiteralPath $wirePy) { Remove-Item -LiteralPath $wirePy -Force -ErrorAction SilentlyContinue }
}

# 10. Create hik-fixer.cmd launcher & Desktop shortcut
$cmdPath = Join-Path $InstallDir "hik-fixer.cmd"
$cmdBody = "@echo off`r`nchcp 65001 >nul`r`n`"$activePython`" `"%~dp0hik_ai_fixer.py`" %*`r`n"
[IO.File]::WriteAllText($cmdPath, $cmdBody, [Text.Encoding]::ASCII)

if (-not $NoShortcut) {
  $desktopDir = [Environment]::GetFolderPath("Desktop")
  $sh = New-Object -ComObject WScript.Shell
  $iconFile = Join-Path $InstallDir "web\icon.ico"
  $lnkPath = Join-Path $desktopDir "Hikvision Local AI.lnk"
  $sc = $sh.CreateShortcut($lnkPath)
  $sc.TargetPath = $activePython
  $sc.Arguments = "`"$fixerPy`" --chat"
  $sc.WorkingDirectory = $InstallDir
  $sc.Description = "Hikvision Local AI Engineer (100% Offline Ollama)"
  if (Test-Path -LiteralPath $iconFile) { $sc.IconLocation = "$iconFile,0" }
  $sc.Save()
  Write-Host "Desktop shortcut -> $lnkPath" -ForegroundColor Green
}

# 11. Restart Hikvision Monitor UI on port 8787 so it picks up the local model immediately
$runPy = Join-Path $InstallDir "run.py"
if (Test-Path -LiteralPath $runPy) {
  try {
    Get-NetTCPConnection -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue |
      ForEach-Object { if ($_.OwningProcess -gt 0) { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue } }
  } catch {}
  Start-Sleep -Milliseconds 400
  $pyDir = Split-Path -Parent $activePython
  $pythonw = Join-Path $pyDir "pythonw.exe"
  $uiExe = if (Test-Path -LiteralPath $pythonw) { $pythonw } else { $activePython }
  Start-Process -FilePath $uiExe -ArgumentList "`"$runPy`"","ui","--no-browser" -WorkingDirectory $InstallDir -WindowStyle Hidden
  Write-Host "Hikvision Monitor UI restarted -> http://127.0.0.1:8787/?v=2.1 (Model: $Model)" -ForegroundColor Green
}

Write-Host "`n=== Local AI Ready! Opening direct chat with $Model (100% local, zero cloud)... ===" -ForegroundColor Cyan
if (-not $NoLaunch) {
  & $activePython $fixerPy --dir $InstallDir --chat
}

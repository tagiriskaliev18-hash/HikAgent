# One-Line Fleet Deployer for HikAgent v3.0 (Zero Secrets in Repo, Corporate Windows Safe)
# Example:
#   & ([scriptblock]::Create((irm https://raw.githubusercontent.com/tagiriskaliev18-hash/HikAgent/main/deploy.ps1))) `
#     -Clean -Nvrs "Main|192.168.1.64","Warehouse|192.168.1.65" -User "admin" -Pass "Secret" -GeminiKey "AIza..."
param(
  [string[]]$Nvrs = @(),
  [string]$User = "admin",
  [string]$Pass = "",
  [string]$GeminiKey = "",
  [string]$GeminiModel = "gemini-3.5-flash-lite",
  [string]$Morning = "08:30",
  [string]$Evening = "20:30",
  [string]$CommitSha = "main",
  [string]$InstallDir = "",
  [switch]$Clean,
  [switch]$NoCapture,
  [switch]$NoBrowser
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

$desk = [Environment]::GetFolderPath("Desktop")
if (-not $InstallDir) {
  $InstallDir = Join-Path $env:USERPROFILE "HikAgent"
}

Write-Host "=== HikAgent v3.0 Fleet Deployer ===" -ForegroundColor Cyan
Write-Host "Target PC      : $env:COMPUTERNAME ($env:USERNAME)"
Write-Host "Install folder : $InstallDir"

# 1. Optional clean slate (stops old processes, removes old tasks, shortcuts & folder)
if ($Clean) {
  Write-Host "`n[1/4] Cleaning previous HikAgent installation..." -ForegroundColor Yellow
  $prevEap = $ErrorActionPreference
  $ErrorActionPreference = "SilentlyContinue"
  try {
    Get-NetTCPConnection -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue | ForEach-Object {
      if ($_.OwningProcess -gt 0) { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }
    }
    Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
      Where-Object { $_.CommandLine -like "*HikAgent*" -or $_.CommandLine -like "*hikagent*" -or $_.CommandLine -like "*hik_ai_fixer*" } |
      ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    Start-Sleep -Milliseconds 500

    foreach ($tn in @("HikAgent_Morning","HikAgent_Evening","HikvisionMonitor_Morning","HikvisionMonitor_Evening")) {
      schtasks /Delete /TN $tn /F 2>$null | Out-Null
    }
    Get-ScheduledTask | Where-Object { $_.TaskName -like "HikAgent*" -or $_.TaskName -like "Hikvision*" } |
      ForEach-Object { Unregister-ScheduledTask -TaskName $_.TaskName -Confirm:$false }

    Get-ChildItem -LiteralPath $desk -Filter "*Hik*.lnk" | Remove-Item -Force
    foreach ($f in @("claude-chat.ps1",".xero_key.txt","_apply_v22.py","_apply_v23.py","_install_v232.py","_setup_all.py","_setup_v30.py")) {
      $fp = Join-Path $env:USERPROFILE $f
      if (Test-Path -LiteralPath $fp) { Remove-Item -LiteralPath $fp -Force }
    }
    if (Test-Path -LiteralPath $InstallDir) {
      Remove-Item -LiteralPath $InstallDir -Recurse -Force
    }
  } finally {
    $ErrorActionPreference = $prevEap
  }
}

# 2. Install/update HikAgent via install.ps1 (resolve latest main SHA automatically to bypass CDN cache)
$resolvedSha = $CommitSha
if ($CommitSha -eq "main") {
  try {
    $apiResp = Invoke-RestMethod -Uri "https://api.github.com/repos/tagiriskaliev18-hash/HikAgent/commits/main" -Headers @{ "User-Agent" = "HikAgent-Deployer" } -TimeoutSec 15
    if ($apiResp -and $apiResp.sha) { $resolvedSha = [string]$apiResp.sha }
  } catch {}
}
Write-Host "`n[2/4] Installing HikAgent v3.3 ($resolvedSha)..." -ForegroundColor Cyan
$refPath = if ($resolvedSha -eq "main") { "refs/heads/main" } else { $resolvedSha }
$installUrl = "https://raw.githubusercontent.com/tagiriskaliev18-hash/HikAgent/$resolvedSha/install.ps1"
$zipUrl = "https://github.com/tagiriskaliev18-hash/HikAgent/archive/$refPath.zip"

& ([scriptblock]::Create((Invoke-WebRequest -Uri $installUrl -UseBasicParsing -TimeoutSec 45).Content)) `
  -InstallDir $InstallDir `
  -ZipUrl $zipUrl `
  -SkipSetup

# 3. Locate the exact allowed Python 3.10+ interpreter
$py = $null
foreach ($glob in @(
  (Join-Path $InstallDir ".venv\Scripts\python.exe"),
  "C:\Program Files\Python3*\python.exe",
  "C:\Python3*\python.exe",
  (Join-Path $env:LOCALAPPDATA "Programs\Python\Python3*\python.exe")
)) {
  foreach ($m in (Get-ChildItem -Path $glob -ErrorAction SilentlyContinue | Sort-Object FullName -Descending)) {
    if ($m.FullName -notlike "*WindowsApps*") { $py = $m.FullName; break }
  }
  if ($py) { break }
}
if (-not $py) {
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { $py = $cmd.Source }
}
if (-not $py) {
  throw "Python 3.10+ not found on this PC. Install Python 3.11+ into C:\Program Files\Python311 and re-run."
}

# Prompt for shared password only if NVRs were specified without embedded passwords and -Pass is empty
if ($Nvrs.Count -gt 0 -and (-not $Pass)) {
  $needsPass = $false
  foreach ($item in $Nvrs) {
    $parts = $item -split "\|"
    if ($parts.Count -lt 4 -or (-not $parts[3])) { $needsPass = $true; break }
  }
  if ($needsPass) {
    $sec = Read-Host "Enter NVR password (hidden)" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try { $Pass = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
  }
}

# 4. Configure pure-JPG Desktop snapshots folder, NVRs, Gemini AI, scheduler, capture & start UI
Write-Host "`n[3/4] Configuring NVRs, pure-JPG Desktop folder & AI..." -ForegroundColor Cyan
$cfgHelper = Join-Path $InstallDir "_tmp_fleet_cfg.py"
$pyBody = @'
import json, os, subprocess, sys, time, urllib.request, webbrowser
from pathlib import Path

work_dir = Path(sys.argv[1])
desk_dir = Path(sys.argv[2])
sys.path.insert(0, str(work_dir))

from hikagent.agent import HikvisionAgent
from hikagent.capture import run_capture
from hikagent.config import cfg_for_nvr, load_config, normalize_nvr, save_config
from hikagent.hikvision import HikvisionClient
from hikagent.scheduler import install_tasks

raw_nvrs = json.loads(os.environ.get("HIK_DEPLOY_NVRS", "[]"))
def_user = os.environ.get("HIK_DEPLOY_USER", "admin")
def_pass = os.environ.get("HIK_DEPLOY_PASS", "")
gkey = os.environ.get("HIK_DEPLOY_GKEY", "").strip()
gmodel = os.environ.get("HIK_DEPLOY_GMODEL", "gemini-3.5-flash-lite").strip()
morning = os.environ.get("HIK_DEPLOY_MORNING", "08:30").strip()
evening = os.environ.get("HIK_DEPLOY_EVENING", "20:30").strip()
do_capture = os.environ.get("HIK_DEPLOY_CAPTURE", "1") == "1"
do_browser = os.environ.get("HIK_DEPLOY_BROWSER", "1") == "1"

snap_dir = desk_dir / "Hikvision \u0421\u043d\u0438\u043c\u043a\u0438"
meta_dir = work_dir / ".meta"
snap_dir.mkdir(parents=True, exist_ok=True)
meta_dir.mkdir(parents=True, exist_ok=True)

for old_f in list(snap_dir.rglob("*")):
    if old_f.is_file() and old_f.suffix.lower() != ".jpg":
        try:
            old_f.unlink()
        except Exception:
            pass

cfg_path = work_dir / "config.json"
cfg = load_config(cfg_path)
cfg["storage"]["snapshots_dir"] = str(snap_dir)
cfg["storage"]["meta_dir"] = str(meta_dir)
cfg["schedule"] = {"morning": morning, "evening": evening}

if gkey:
    cfg["llm"] = {
        "provider": "openai",
        "ollama_url": "http://127.0.0.1:11434",
        "api_base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_key": gkey,
        "model": gmodel,
        "temperature": 0.25,
        "think": False,
    }

if raw_nvrs:
    nvrs, used = [], set()
    for idx, spec in enumerate(raw_nvrs, 1):
        parts = [p.strip() for p in str(spec).split("|")]
        if len(parts) == 1:
            name, host, u, pw = f"NVR {idx}", parts[0], def_user, def_pass
        else:
            name = parts[0] or f"NVR {idx}"
            host = parts[1]
            u = parts[2] if len(parts) >= 3 and parts[2] else def_user
            pw = parts[3] if len(parts) >= 4 and parts[3] else def_pass
        if not host:
            continue
        n = normalize_nvr({
            "name": name, "host": host, "port": 80, "rtsp_port": 554,
            "use_https": False, "username": u, "password": pw,
        }, index=idx, existing_ids=used)
        used.add(n["id"])
        nvrs.append(n)
    cfg["nvrs"] = nvrs

save_config(cfg, cfg_path)

for n in cfg.get("nvrs", []):
    hv = HikvisionClient(cfg_for_nvr(cfg, n))
    dev = hv.get_device_info(timeout=6)
    ch = hv.list_channels(timeout=8)
    ok = bool(dev.get("ok") or ch.get("ok"))
    print(f"[{'OK' if ok else 'WARN'}] {n['name']} ({n['host']}, user={n['username']}): channels={len(ch.get('channels', []))}")

sched = install_tasks(morning, evening)
print(f"Scheduler ({morning} / {evening}):", "OK" if sched.get("ok") else sched)

if do_capture and cfg.get("nvrs"):
    rep = run_capture(cfg, slot=None, notify=False)
    s = rep.get("summary") or {}
    print(f"Snapshots (JPG only) -> {snap_dir} | total={s.get('total', 0)} OK={s.get('ok', 0)} WARN={s.get('warning', 0)} OFF={s.get('offline', 0)}")

if gkey:
    ans = HikvisionAgent(cfg).chat("Reply with one word: Ready")
    print(f"AI ({ans.get('model')}): {str(ans.get('reply', ''))[:90]}")

pyw = Path(sys.executable).parent / "pythonw.exe"
exe = str(pyw if pyw.is_file() else Path(sys.executable))
flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
subprocess.Popen([exe, str(work_dir / "run.py"), "ui", "--no-browser"], cwd=str(work_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
for _ in range(20):
    time.sleep(0.4)
    try:
        with opener.open("http://127.0.0.1:8787/api/config", timeout=1.5) as r:
            if r.status == 200:
                break
    except Exception:
        pass

url = "http://127.0.0.1:8787/?v=3.3"
print(f"Dashboard LIVE -> {url}")
if do_browser:
    webbrowser.open(url)
'@

$env:HIK_DEPLOY_NVRS    = ConvertTo-Json -InputObject @($Nvrs) -Compress
$env:HIK_DEPLOY_USER    = $User
$env:HIK_DEPLOY_PASS    = $Pass
$env:HIK_DEPLOY_GKEY    = $GeminiKey
$env:HIK_DEPLOY_GMODEL  = $GeminiModel
$env:HIK_DEPLOY_MORNING = $Morning
$env:HIK_DEPLOY_EVENING = $Evening
$env:HIK_DEPLOY_CAPTURE = if ($NoCapture) { "0" } else { "1" }
$env:HIK_DEPLOY_BROWSER = if ($NoBrowser) { "0" } else { "1" }

try {
  [IO.File]::WriteAllText($cfgHelper, $pyBody, (New-Object Text.UTF8Encoding($false)))
  & $py $cfgHelper $InstallDir $desk
  if ($LASTEXITCODE -ne 0) { throw "Configuration helper failed with exit code $LASTEXITCODE" }
} finally {
  Remove-Item Env:\HIK_DEPLOY_* -ErrorAction SilentlyContinue
  if (Test-Path -LiteralPath $cfgHelper) { Remove-Item -LiteralPath $cfgHelper -Force -ErrorAction SilentlyContinue }
}

Write-Host "`n[4/4] Deployment complete!" -ForegroundColor Green

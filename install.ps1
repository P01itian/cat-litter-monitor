# Cat litter-box monitor - Windows one-click installer
# Usage (PowerShell, in this folder):
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
# Idempotent: safe to re-run. Auto-installs Python 3.12 via winget if needed,
# recreates an outdated venv, uses a PyPI mirror, verifies imports at the end.
$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root
$Mirror = "https://pypi.tuna.tsinghua.edu.cn/simple"

Write-Host "== Cat monitor install in $Root =="

function Refresh-Path {
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                [Environment]::GetEnvironmentVariable("Path", "User")
}

function Test-PythonOk([string]$Exe, [string[]]$Prefix) {
    if (-not $Exe) { return $false }
    try {
        & $Exe @Prefix -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

function Find-Python {
    # Prefer py launcher 3.12, then any python >= 3.10 on PATH
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py -and (Test-PythonOk $py.Source @("-3.12"))) {
        return @{ Exe = $py.Source; Prefix = @("-3.12") }
    }
    $python = Get-Command python -ErrorAction SilentlyContinue
    if ($python -and (Test-PythonOk $python.Source @())) {
        return @{ Exe = $python.Source; Prefix = @() }
    }
    # Common install locations (PATH may be stale in this shell)
    foreach ($candidate in @(
        "$env:LocalAppData\Programs\Python\Python312\python.exe",
        "$env:ProgramFiles\Python312\python.exe",
        "C:\Python312\python.exe"
    )) {
        if ((Test-Path $candidate) -and (Test-PythonOk $candidate @())) {
            return @{ Exe = $candidate; Prefix = @() }
        }
    }
    return $null
}

# 1. Python >= 3.10 (auto-install 3.12 via winget if missing)
$found = Find-Python
if (-not $found) {
    Write-Host "Python 3.10+ not found, installing Python 3.12 via winget..."
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if (-not $winget) {
        throw "winget not available. Install Python 3.12 manually from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then re-run this script."
    }
    & winget install --id Python.Python.3.12 -e --silent --accept-package-agreements --accept-source-agreements
    Refresh-Path
    $found = Find-Python
    if (-not $found) {
        throw "Python 3.12 installed but not visible in this shell. Close PowerShell, open a new one in this folder, and re-run install.ps1."
    }
}
$PyExe = $found.Exe
$PyPrefix = $found.Prefix
Write-Host "Using Python:"
& $PyExe @PyPrefix --version

# 2. venv (recreate if it was built with an old Python)
if (Test-Path ".\venv\Scripts\python.exe") {
    if (-not (Test-PythonOk ".\venv\Scripts\python.exe" @())) {
        Write-Host "Existing venv uses an old Python, recreating it..."
        Remove-Item ".\venv" -Recurse -Force
    }
}
if (-not (Test-Path ".\venv\Scripts\python.exe")) {
    & $PyExe @PyPrefix -m venv venv
    if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
}
$VenvPy = ".\venv\Scripts\python.exe"

& $VenvPy -m pip install --upgrade pip -i $Mirror
if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed - check network/proxy and re-run" }
& $VenvPy -m pip install -r requirements.txt -i $Mirror
if ($LASTEXITCODE -ne 0) { throw "dependency install failed - check network/proxy and re-run" }

# Verify the imports the detector actually needs
& $VenvPy -c "import cv2, numpy, onnxruntime, requests; print('imports OK: cv2', cv2.__version__, '| numpy', numpy.__version__, '| onnxruntime', onnxruntime.__version__); print('onnx providers:', onnxruntime.get_available_providers())"
if ($LASTEXITCODE -ne 0) { throw "dependency import check failed" }

# 3. YOLO11n ONNX model (official Ultralytics release asset)
New-Item -ItemType Directory -Force models | Out-Null
$model = "models\yolo11n.onnx"
if (-not (Test-Path $model)) {
    $modelUrl = "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n.onnx"
    Write-Host "Downloading YOLO11n ONNX from $modelUrl"
    Invoke-WebRequest -Uri $modelUrl -OutFile $model
}
if (-not (Test-Path $model) -or (Get-Item $model).Length -lt 1MB) {
    throw "Model download looks wrong: $model"
}
Write-Host "Model OK: $model ($([math]::Round((Get-Item $model).Length/1MB,1)) MB)"
Get-FileHash $model -Algorithm SHA256 | Format-List Hash

# 4. ffmpeg (gyan.dev release essentials build, linked from ffmpeg.org)
$ffmpegExe = "tools\ffmpeg\bin\ffmpeg.exe"
if (-not (Test-Path $ffmpegExe)) {
    New-Item -ItemType Directory -Force tools | Out-Null
    $zip = "tools\ffmpeg-release-essentials.zip"
    $ffmpegUrl = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
    Write-Host "Downloading ffmpeg from $ffmpegUrl"
    Invoke-WebRequest -Uri $ffmpegUrl -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath "tools\ffmpeg-extract" -Force
    $extracted = Get-ChildItem "tools\ffmpeg-extract" -Directory | Select-Object -First 1
    if (-not $extracted) { throw "ffmpeg archive layout unexpected" }
    if (Test-Path "tools\ffmpeg") { Remove-Item "tools\ffmpeg" -Recurse -Force }
    Move-Item $extracted.FullName "tools\ffmpeg"
    Remove-Item "tools\ffmpeg-extract" -Recurse -Force
    Remove-Item $zip -Force
}
if (-not (Test-Path $ffmpegExe)) { throw "ffmpeg.exe not found after install" }
& $ffmpegExe -version | Select-Object -First 1

# 5. config.json from example (never overwrite an existing one)
if (-not (Test-Path "config.json")) {
    Copy-Item "config.example.json" "config.json"
    Write-Host "Created config.json - push.url/token can stay empty for local trial; events queue locally."
} else {
    Write-Host "config.json already exists, left untouched."
}

# 6. Self-test
& $VenvPy -m py_compile detector.py stats.py test_state_machine.py
& $VenvPy -m unittest test_state_machine -v
if ($LASTEXITCODE -ne 0) { throw "state machine self-test failed" }

# 7. Probe go2rtc streams if it is running (non-fatal)
Write-Host ""
Write-Host "Probing go2rtc streams (go2rtc must be running)..."
foreach ($stream in @("dadu_litter_sd", "dadu_litter_hd")) {
    $url = "rtsp://127.0.0.1:8554/$stream"
    $probe = & "tools\ffmpeg\bin\ffprobe.exe" -v error -rtsp_transport tcp -select_streams v:0 `
        -show_entries stream=codec_name,width,height,r_frame_rate -of csv=p=0 $url 2>$null
    if ($LASTEXITCODE -eq 0 -and $probe) {
        Write-Host "  $stream : $probe"
    } else {
        Write-Host "  $stream : not reachable yet (start go2rtc, then re-run install.ps1 to re-check)"
    }
}

Write-Host ""
Write-Host "Install done. Next:"
Write-Host "  1. Make sure go2rtc is running with dadu_litter_sd / dadu_litter_hd streams."
Write-Host "  2. Foreground trial run: .\run.bat"
Write-Host "  3. Stats page: http://127.0.0.1:8766/"
Write-Host "  4. Notifications (push.url/token) can be filled in later; events queue locally meanwhile."

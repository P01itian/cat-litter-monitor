# NSSM service template (alternative to WinSW).
# 1. Download NSSM from https://nssm.cc/download and put nssm.exe on PATH
#    or set $Nssm to its full path.
# 2. Edit $Root to the real install folder.
# 3. Run in an elevated (admin) PowerShell.
$ErrorActionPreference = "Stop"
$Root = "C:\CatMonitor\cat-monitor-windows"
$Nssm = "nssm.exe"
$Service = "cat-monitor"

& $Nssm install $Service "$Root\venv\Scripts\python.exe" "detector.py --config config.json"
& $Nssm set $Service AppDirectory $Root
& $Nssm set $Service DisplayName "Cat Litter Monitor"
& $Nssm set $Service Description "Detects cat litter-box visits via go2rtc and pushes events to Muse."
& $Nssm set $Service Start SERVICE_DELAYED_AUTO_START
& $Nssm set $Service AppExit Default Restart
& $Nssm set $Service AppRestartDelay 10000
& $Nssm set $Service AppThrottle 60000
& $Nssm set $Service AppStdout "$Root\data\service-stdout.log"
& $Nssm set $Service AppStderr "$Root\data\service-stderr.log"
& $Nssm set $Service AppRotateFiles 1
& $Nssm set $Service AppRotateBytes 5242880
& $Nssm start $Service
Write-Host "Service '$Service' installed and started."

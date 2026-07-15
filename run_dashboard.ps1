# Starts the MCXBot web dashboard if it isn't already running (port 8502 check).
# Registered as the "MCXBot Web Dashboard" scheduled task (logon trigger), and
# runnable on demand from the win-task-dashboard site (http://127.0.0.1:8787/).
# Port 8502 - deliberately distinct from the StockBot dashboard (8501) so both
# can run side by side.
#
# Streamlit is launched DETACHED (Start-Process) so this script returns
# immediately and the task goes back to Ready. Running streamlit in the
# foreground makes the task sit "Running" forever; when streamlit later dies the
# instance hangs, and MultipleInstances=IgnoreNew then silently swallows every
# restart (manual OR logon). Detached launch = clean restart + reliable boot.

$ErrorActionPreference = "SilentlyContinue"
$root = "C:\Users\srava\mcx-short-term"

# Already serving? don't double-start.
if (Get-NetTCPConnection -LocalPort 8502 -State Listen) { exit 0 }

$logDir = Join-Path $root "data\logs"
New-Item -ItemType Directory -Force $logDir | Out-Null
$stamp = Get-Date -Format yyyyMMdd
$out = Join-Path $logDir "dashboard_$stamp.log"
$err = Join-Path $logDir "dashboard_$stamp.err"

# Keep only the newest 14 days of dashboard logs.
Get-ChildItem $logDir -Filter "dashboard_*.log" | Sort-Object Name -Descending |
    Select-Object -Skip 14 | Remove-Item -Force

Start-Process -FilePath (Join-Path $root ".venv\Scripts\python.exe") `
    -ArgumentList "-m", "streamlit", "run", "dashboard_web.py", `
        "--server.headless", "true", "--server.port", "8502" `
    -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput $out -RedirectStandardError $err

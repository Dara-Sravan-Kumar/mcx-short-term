# Starts the MCXBot web dashboard if it isn't already running (port 8502 check).
# Port 8502 - deliberately distinct from the StockBot dashboard on 8501 so both
# can run side by side. Mirrors stocks-short-term\run_dashboard.ps1 (register as
# an "MCXBot Web Dashboard" at-logon scheduled task the same way).

$listening = Get-NetTCPConnection -LocalPort 8502 -State Listen -ErrorAction SilentlyContinue
if ($listening) { exit 0 }

Set-Location "C:\Users\srava\mcx-short-term"
$logDir = "C:\Users\srava\mcx-short-term\data\logs"
New-Item -ItemType Directory -Force $logDir | Out-Null
$log = Join-Path $logDir ("dashboard_" + (Get-Date -Format yyyyMMdd) + ".log")

# keep only the newest 14 dashboard logs
Get-ChildItem $logDir -Filter "dashboard_*.log" | Sort-Object Name -Descending |
    Select-Object -Skip 14 | Remove-Item -Force -ErrorAction SilentlyContinue

& .venv\Scripts\python.exe -m streamlit run dashboard_web.py --server.headless true --server.port 8502 2>&1 |
    Out-File $log -Append -Encoding utf8

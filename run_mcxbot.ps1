# MCXBot scheduled runner — invoked by Windows Task Scheduler.
# Logs each run to data\logs\run_<timestamp>.log and keeps the last 120 logs
# (up to ~29 runs/day at 30-min cadence).
#
# Two scheduled tasks call this script:
#   "MCXBot Anchor Run"       — 09:00, 17:00, 21:00 IST Mon-Fri, no switch
#                               (fresh news + LLM sentiment + macro digest)
#   "MCXBot Half-Hourly Scan" — every 30 min 09:00-23:30 IST Mon-Fri,
#                               -SkipNews (cached sentiment; Discord stays
#                               quiet unless something actually happened)
# run_daily.py itself skips outside MCX market hours, so an over-eager
# schedule is harmless.

param(
    [switch]$SkipNews
)

Set-Location "C:\Users\srava\mcx-short-term"
New-Item -ItemType Directory -Force -Path "data\logs" | Out-Null

$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$log = "data\logs\run_$stamp.log"

$pyArgs = @("run_daily.py")
if ($SkipNews) { $pyArgs += "--skip-news" }

"[$(Get-Date -Format o)] MCXBot run starting$(if ($SkipNews) { ' (--skip-news)' })" |
    Out-File $log -Encoding utf8
& ".\.venv\Scripts\python.exe" @pyArgs 2>&1 | Out-File $log -Append -Encoding utf8
"[$(Get-Date -Format o)] MCXBot run finished (exit $LASTEXITCODE)" |
    Out-File $log -Append -Encoding utf8

# Keep only the newest 120 logs
Get-ChildItem "data\logs\run_*.log" | Sort-Object Name -Descending |
    Select-Object -Skip 120 | Remove-Item -Force -ErrorAction SilentlyContinue

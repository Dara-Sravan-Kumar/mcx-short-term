@echo off
REM One-click daily Fyers login for MCXBot. Double-click each trading morning.
cd /d "C:\Users\srava\mcx-short-term"
".venv\Scripts\python.exe" fyers_login.py
echo.
echo ------------------------------------------------------------
echo Done. You can close this window.
pause

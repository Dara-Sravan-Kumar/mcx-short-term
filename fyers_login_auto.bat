@echo off
REM Auto daily Fyers login (scheduled/logon). Skips if today's token exists;
REM opens the browser + auto-captures the redirect; exits cleanly on timeout.
cd /d "C:\Users\srava\mcx-short-term"
".venv\Scripts\python.exe" fyers_login.py --auto

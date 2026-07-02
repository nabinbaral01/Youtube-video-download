@echo off
REM ============================================================
REM  4K Video Downloader - start backend + Cloudflare tunnel
REM  Double-click this file to run. Keep the two windows open.
REM ============================================================
cd /d "%~dp0"

echo Starting backend (python server.py)...
start "4K Downloader Backend" cmd /k python server.py

timeout /t 3 >nul

echo Starting Cloudflare tunnel...
start "Cloudflare Tunnel" "C:\Program Files (x86)\cloudflared\cloudflared.exe" tunnel --url http://localhost:8000

echo.
echo ============================================================
echo  Two windows opened:
echo   1) Backend   - runs the downloader on this PC
echo   2) Tunnel    - shows your public https://...trycloudflare.com URL
echo.
echo  Local / same Wi-Fi:  http://localhost:8000
echo  Keep BOTH windows open. Close them to stop the site.
echo ============================================================
pause

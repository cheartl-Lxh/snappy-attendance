@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist "snappy-attendance.exe" (
    echo [ERROR] snappy-attendance.exe not found. Run: go build -o snappy-attendance.exe ./cmd/server
    pause
    exit /b 1
)
set APP_MODE=local
set PORT=8080
echo Starting Snappy Attendance Go v2.0 at http://127.0.0.1:8080 ...
start "" "http://127.0.0.1:8080/"
"snappy-attendance.exe"
pause

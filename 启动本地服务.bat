@echo off
chcp 65001 >nul 2>&1
setlocal

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
set "VENV_PY=%ROOT_DIR%\venv\Scripts\python.exe"

echo ==================================================
echo   Snappy Attendance 学生签到计费系统 - 本地启动
echo ==================================================

if not exist "%VENV_PY%" (
    echo [1/3] 未检测到虚拟环境，正在创建 venv...
    python -m venv "%ROOT_DIR%\venv"
    if errorlevel 1 (
        echo 错误：创建虚拟环境失败，请先安装 Python 3.10+ 并加入 PATH。
        pause
        exit /b 1
    )
    echo [2/3] 正在安装依赖包...
    "%VENV_PY%" -m pip install -r "%ROOT_DIR%\mysite\requirements.txt"
    if errorlevel 1 (
        echo 错误：依赖安装失败。
        pause
        exit /b 1
    )
) else (
    echo [1/2] 已检测到虚拟环境：%VENV_PY%
)

echo [启动] 正在运行数据库迁移并启动服务（将自动打开浏览器）...
"%VENV_PY%" "%ROOT_DIR%\mysite\run_app.py"

pause

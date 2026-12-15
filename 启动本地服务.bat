@echo off
chcp 65001 >nul 2>&1
setlocal EnableExtensions
pushd "%~dp0"

set "ROOT_DIR=%CD%"
set "VENV_PY=%ROOT_DIR%\venv\Scripts\python.exe"
set "REQ_FILE=%ROOT_DIR%\mysite\requirements.txt"
set "RUN_SCRIPT=%ROOT_DIR%\mysite\run_app.py"

echo ==================================================
echo   Snappy Attendance - 本地服务启动
echo ==================================================

if exist "%VENV_PY%" goto :check_deps

echo [1/3] 未检测到虚拟环境，正在创建 venv...
where python >nul 2>&1
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先安装 Python 3.10+ 并勾选 Add Python to PATH。
    popd
    pause
    exit /b 1
)
python -m venv "%ROOT_DIR%\venv"
if errorlevel 1 (
    echo [错误] 创建虚拟环境失败。
    popd
    pause
    exit /b 1
)

echo [2/3] 正在安装运行依赖...
"%VENV_PY%" -m pip install -r "%REQ_FILE%"
if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络连接。
    popd
    pause
    exit /b 1
)
goto :launch

:check_deps
echo [1/2] 已检测到虚拟环境，检查核心依赖...
"%VENV_PY%" -c "import django, waitress, openpyxl" >nul 2>&1
if errorlevel 1 (
    echo [补充] 正在补全缺失依赖...
    "%VENV_PY%" -m pip install -r "%REQ_FILE%"
    if errorlevel 1 (
        echo [错误] 依赖安装失败。
        popd
        pause
        exit /b 1
    )
)

:launch
echo [启动] 正在迁移数据库并启动本地服务（默认 http://127.0.0.1:8000）...
"%VENV_PY%" "%RUN_SCRIPT%"
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [提示] 服务异常退出（退出码 %EXIT_CODE%），请检查上方报错信息。
)
popd
pause
exit /b %EXIT_CODE%

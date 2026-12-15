@echo off
chcp 65001 >nul 2>&1
setlocal EnableExtensions
pushd "%~dp0"

set "ROOT_DIR=%CD%"
set "VENV_PY=%ROOT_DIR%\venv\Scripts\python.exe"
set "REQ_FILE=%ROOT_DIR%\mysite\requirements.txt"
set "BUILD_SCRIPT=%ROOT_DIR%\build_windows_exe.py"

echo ==================================================
echo   Snappy Attendance - 桌面免安装版打包工具
echo ==================================================

if exist "%VENV_PY%" goto :check_pyinstaller

echo [1/3] 未检测到虚拟环境，正在创建 venv...
where python >nul 2>&1
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先安装 Python 3.10+。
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
"%VENV_PY%" -m pip install -r "%REQ_FILE%"
if errorlevel 1 (
    echo [错误] 依赖安装失败。
    popd
    pause
    exit /b 1
)

:check_pyinstaller
"%VENV_PY%" -c "import PyInstaller" >nul 2>&1
if errorlevel 1 (
    echo [准备] 正在安装 PyInstaller...
    "%VENV_PY%" -m pip install pyinstaller
    if errorlevel 1 (
        echo [错误] PyInstaller 安装失败。
        popd
        pause
        exit /b 1
    )
)

echo [打包] 正在收集静态资源并构建 Windows 独立程序...
"%VENV_PY%" "%BUILD_SCRIPT%"
if errorlevel 1 (
    echo [错误] 打包失败，请查看上方日志。
    popd
    pause
    exit /b 1
)

echo.
echo [完成] 输出目录: %ROOT_DIR%\dist\SnappyAttendance\SnappyAttendance.exe
echo 可将整个 dist\SnappyAttendance 文件夹压缩发给老师，双击 exe 即可使用。
popd
pause

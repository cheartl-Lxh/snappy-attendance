@echo off
:: 解决中文乱码
chcp 65001 >nul 2>&1
echo ======================================
echo 正在启动Snappy Attendance服务...
echo 虚拟环境路径：E:\github_xiangmu\snappy-attendance\venv
echo 项目目录路径：E:\github_xiangmu\snappy-attendance\mysite
echo ======================================

:: 1. 切换到manage.py所在的项目目录（必须精准）
cd /d "E:\github_xiangmu\snappy-attendance\mysite"
if errorlevel 1 (
    echo ❌ 错误：找不到项目目录！请核对路径：E:\github_xiangmu\snappy-attendance\mysite
    pause
    exit /b 1
)

:: 2. 检查虚拟环境激活脚本是否存在（用绝对路径）
set VENV_ACTIVATE_PATH="E:\github_xiangmu\snappy-attendance\venv\Scripts\activate.bat"
if not exist %VENV_ACTIVATE_PATH% (
    echo ❌ 错误：虚拟环境激活脚本不存在！请核对路径：%VENV_ACTIVATE_PATH%
    pause
    exit /b 1
)

:: 3. 激活虚拟环境（用绝对路径调用，关键！）
call %VENV_ACTIVATE_PATH%
if errorlevel 1 (
    echo ❌ 错误：虚拟环境激活失败！
    pause
    exit /b 1
)
echo ✅ 虚拟环境激活成功！当前使用的Python路径：
where python

:: 4. 启动Django服务（指定IP和端口）
echo ✅ 正在启动Django开发服务器...
python manage.py runserver 127.0.0.1:8000

:: 5. 服务停止后停留窗口，方便查看报错
pause
:: 退出虚拟环境（可选，关闭窗口也会自动退出）
deactivate
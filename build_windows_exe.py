"""Windows 桌面免安装版打包脚本（使用 PyInstaller）。

用法（在已安装 pyinstaller 的虚拟环境中执行）:
    venv\\Scripts\\python.exe build_windows_exe.py
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MYSITE = ROOT / 'mysite'


def main():
    python_exe = sys.executable
    # 1. 确保静态文件收集到位
    subprocess.check_call([python_exe, str(MYSITE / 'manage.py'), 'collectstatic', '--noinput'])

    # 2. 检查 PyInstaller 是否已安装
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("正在安装 PyInstaller...")
        subprocess.check_call([python_exe, '-m', 'pip', 'install', 'pyinstaller'])

    # 3. 执行打包
    sep = ';' if os.name == 'nt' else ':'
    cmd = [
        python_exe, '-m', 'PyInstaller',
        '--noconfirm',
        '--clean',
        '--name', 'SnappyAttendance',
        '--paths', str(MYSITE),
        '--add-data', f'{MYSITE}{sep}mysite',
        '--collect-all', 'captcha',
        '--collect-all', 'simpleui',
        '--collect-all', 'crispy_bootstrap5',
        '--collect-all', 'whitenoise',
        '--hidden-import', 'pymysql',
        '--hidden-import', 'waitress',
        '--hidden-import', 'openpyxl',
        str(MYSITE / 'run_app.py'),
    ]
    subprocess.check_call(cmd, cwd=str(ROOT))
    print("\n打包完成！可将 dist\\SnappyAttendance 文件夹压缩发给老师，双击 SnappyAttendance.exe 即可使用。")


if __name__ == '__main__':
    main()

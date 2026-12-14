import argparse
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path


def _resolve_paths():
    """解析源码路径与数据目录（兼容源码运行与 PyInstaller 打包运行）。"""
    if getattr(sys, 'frozen', False):
        app_root = Path(sys._MEIPASS) / 'mysite'
        data_dir = Path(sys.executable).resolve().parent / 'data'
    else:
        app_root = Path(__file__).resolve().parent
        data_dir = Path(os.getenv('SNAPPY_DATA_DIR') or app_root)
    return app_root, data_dir


def _ensure_initial_admin():
    """空库首次启动时自动创建初始管理员账号，避免普通老师无法登录。"""
    from django.contrib.auth.models import User

    if User.objects.exists():
        return
    username = os.getenv('INIT_ADMIN_USER', 'admin').strip() or 'admin'
    password = os.getenv('INIT_ADMIN_PASS', 'admin123456').strip() or 'admin123456'
    User.objects.create_superuser(username=username, email='', password=password)
    print(f"[初始化] 已创建默认管理员账号: {username} / {password}（请登录后立即修改密码）")


def main():
    parser = argparse.ArgumentParser(description='Snappy Attendance 本地启动入口')
    parser.add_argument('--host', default=os.getenv('HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=int(os.getenv('PORT', '8000')))
    parser.add_argument('--no-browser', action='store_true', help='启动后不自动打开浏览器')
    args = parser.parse_args()

    app_root, data_dir = _resolve_paths()
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault('SNAPPY_DATA_DIR', str(data_dir))
    os.environ.setdefault('APP_MODE', 'local')
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mysite.settings')

    if str(app_root) not in sys.path:
        sys.path.insert(0, str(app_root))

    import django
    django.setup()

    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application
    from waitress import serve

    call_command('migrate', interactive=False)
    _ensure_initial_admin()

    url = f"http://{args.host}:{args.port}/"
    print(f"Snappy Attendance 服务已启动: {url}")
    print(f"数据目录: {data_dir}")
    print("按 Ctrl+C 停止服务。")

    open_browser = (not args.no_browser) and os.getenv('SNAPPY_OPEN_BROWSER', '1') == '1'
    if open_browser:
        def _open():
            time.sleep(1.2)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    application = get_wsgi_application()
    serve(application, host=args.host, port=args.port, threads=8)


if __name__ == '__main__':
    main()

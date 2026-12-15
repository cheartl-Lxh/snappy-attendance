
import os
import warnings
from pathlib import Path
from dotenv import load_dotenv

# Build paths inside the project like this: os.path.join(BASE_DIR, ...)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(BASE_DIR)

# Load environment variables from repo root or mysite/.env
load_dotenv(os.path.join(REPO_ROOT, '.env'))
load_dotenv(os.path.join(BASE_DIR, '.env'))

# Data directory for SQLite / persistent local files (supports packaged desktop mode)
DATA_DIR = Path(os.getenv('SNAPPY_DATA_DIR') or BASE_DIR)
DATA_DIR.mkdir(parents=True, exist_ok=True)

# Runtime mode: 'local' (default for desktop/dev) or 'cloud'
APP_MODE = os.getenv('APP_MODE', 'local').strip().lower()

# Used for a default title
APP_NAME = os.getenv('APP_NAME', '学生签到计费管理系统')

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv('SECRET_KEY') or 'django-insecure-local-dev-key-change-in-production'
if APP_MODE == 'cloud' and SECRET_KEY.startswith('django-insecure-'):
    warnings.warn("APP_MODE=cloud 检测到默认不安全 SECRET_KEY，请在环境变量中配置强随机密钥。", RuntimeWarning)

# SECURITY WARNING: don't run with debug turned on in production!
_debug_env = os.getenv('DEBUG')
if _debug_env is not None:
    DEBUG = _debug_env.strip().lower() == 'true'
else:
    DEBUG = APP_MODE != 'cloud'

# Hosts allowed to serve the app
ALLOWED_HOSTS = ['localhost', '127.0.0.1', '[::1]']
for _env_key in ('ALLOWED_HOST', 'ALLOWED_HOSTS'):
    _raw_hosts = os.getenv(_env_key, '')
    for _h in _raw_hosts.split(','):
        _h = _h.strip()
        if _h and _h not in ALLOWED_HOSTS:
            ALLOWED_HOSTS.append(_h)
if os.getenv('ALLOW_ALL_HOSTS', '').strip().lower() == 'true':
    ALLOWED_HOSTS.append('*')

# Application definition
INSTALLED_APPS = [
    'mysite',
    'captcha',
    'simpleui',
    #'django.contrib.admin',
    'home.adminsite.Adminconfg',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',

    # Extensions - installed with requirements.txt
    'django_extensions',
    'crispy_forms',
    'crispy_bootstrap5',
    'rest_framework',
    'social_django',
    'taggit',
    'home.apps.HomeConfig',
]

CRISPY_ALLOWED_TEMPLATE_PACKS = "bootstrap5"
CRISPY_TEMPLATE_PACK = "bootstrap5"

TAGGIT_CASE_INSENSITIVE = True


MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',   # Add
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'social_django.middleware.SocialAuthExceptionMiddleware',   # Add
]

ROOT_URLCONF = 'mysite.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, 'templates')],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'home.context_processors.settings',      # Add
                'social_django.context_processors.backends',  # Add
                'social_django.context_processors.login_redirect', # Add
            ],
        },
    },
]

WSGI_APPLICATION = 'mysite.wsgi.application'


# Database: defaults to SQLite in DATA_DIR for zero-config local use;
# set DB_ENGINE=mysql or DB_ENGINE=postgresql in cloud/Docker environments.
DB_ENGINE = os.getenv('DB_ENGINE', 'sqlite').strip().lower()

if DB_ENGINE == 'mysql':
    try:
        import MySQLdb  # noqa: F401
    except ImportError:
        import pymysql
        pymysql.install_as_MySQLdb()

    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.mysql',
            'NAME': os.getenv('DB_NAME', 'qiandao'),
            'USER': os.getenv('DB_USER', 'root'),
            'PASSWORD': os.getenv('DB_PASSWORD', ''),
            'HOST': os.getenv('DB_HOST', 'localhost'),
            'PORT': os.getenv('DB_PORT', '3306'),
            'OPTIONS': {'charset': 'utf8mb4'},
        }
    }
elif DB_ENGINE in ('postgres', 'postgresql'):
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('DB_NAME', 'snappy_attendance'),
            'USER': os.getenv('DB_USER', 'postgres'),
            'PASSWORD': os.getenv('DB_PASSWORD', ''),
            'HOST': os.getenv('DB_HOST', 'localhost'),
            'PORT': os.getenv('DB_PORT', '5432'),
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': str(DATA_DIR / 'db.sqlite3'),
        }
    }


# Password validation
# https://docs.djangoproject.com/en/4.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/4.2/topics/i18n/

LANGUAGE_CODE = 'zh-hans'

TIME_ZONE = 'Asia/Shanghai'

USE_I18N = True

USE_L10N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/4.2/howto/static-files/

STATIC_URL = '/static/'
STATICFILES_DIRS = []

STATICFILES_STORAGE = 'whitenoise.storage.CompressedStaticFilesStorage'
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')


REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework.authentication.BasicAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    )
}

# Optional social login (only enabled when credentials are provided)
SOCIAL_AUTH_GITHUB_KEY = os.getenv('SOCIAL_AUTH_GITHUB_KEY')
SOCIAL_AUTH_GITHUB_SECRET = os.getenv('SOCIAL_AUTH_GITHUB_SECRET')

AUTHENTICATION_BACKENDS = (
    ('social_core.backends.github.GithubOAuth2',)
    if (SOCIAL_AUTH_GITHUB_KEY and SOCIAL_AUTH_GITHUB_SECRET)
    else ()
) + (
    'django.contrib.auth.backends.ModelBackend',
)

LOGIN_URL = '/login/'
LOGOUT_REDIRECT_URL = '/login/'
LOGIN_REDIRECT_URL = '/'

# 字母验证码
CAPTCHA_IMAGE_SIZE = (80, 45)
CAPTCHA_LENGTH = 4
CAPTCHA_TIMEOUT = 5

# Needed for 3.2 and later
# https://stackoverflow.com/questions/67783120/warning-auto-created-primary-key-used-when-not-defining-a-primary-key-type-by
DEFAULT_AUTO_FIELD = 'django.db.models.AutoField'

# https://coderwall.com/p/uzhyca/quickly-setup-sql-query-logging-django
# https://stackoverflow.com/questions/12027545/determine-if-django-is-running-under-the-development-server

'''  # Leave off for now
import sys
if (len(sys.argv) >= 2 and sys.argv[1] == 'runserver'):
    print('Running locally')
    LOGGING = {
        'version': 1,
        'disable_existing_loggers': False,
        'handlers': {
            'console': {
                'level': 'DEBUG',
                'class': 'logging.StreamHandler',
            }
        },
        'loggers': {
            'django.db.backends': {
                'handlers': ['console'],
                'level': 'DEBUG',
            },
        }
    }
'''

# REMOVE '#' BELOW BEFORE DEPLOYING

CSRF_COOKIE_DOMAIN = os.getenv('CSRF_COOKIE_DOMAIN') or None
CSRF_TRUSTED_ORIGINS = ['http://localhost:8000', 'http://127.0.0.1:8000']
if extra_origins := os.getenv('CSRF_TRUSTED_ORIGINS'):
    CSRF_TRUSTED_ORIGINS.extend([o.strip() for o in extra_origins.split(',') if o.strip()])

SESSION_COOKIE_SECURE = os.getenv('SESSION_COOKIE_SECURE', 'False').strip().lower() == 'true'
CSRF_COOKIE_SECURE = os.getenv('CSRF_COOKIE_SECURE', 'False').strip().lower() == 'true'
CSRF_COOKIE_SAMESITE = os.getenv('CSRF_COOKIE_SAMESITE', 'Lax')
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'SAMEORIGIN'

if os.getenv('USE_X_FORWARDED_PROTO', 'False').strip().lower() == 'true':
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    USE_X_FORWARDED_HOST = True

SIMPLEUI_LOGO = '/static/images/班徽透明底.png'
SIMPLEUI_DEFAULT_THEME = 'academy.css'
SIMPLEUI_INDEX = '/'
SIMPLEUI_HOME_INFO = False
SIMPLEUI_ANALYSIS = False
SIMPLEUI_HOME_QUICK = True
SIMPLEUI_HOME_ACTION = True
SIMPLEUI_CONFIG = {
    'system_keep': False,
    'menu_display': ['前台工作台', '教务与报名', '签到与计费', '账号与权限'],
    'dynamic': True,
    'menus': [
        {
            'name': '前台工作台',
            'icon': 'fas fa-compass',
            'models': [
                {'name': '返回系统首页', 'icon': 'fas fa-home', 'url': '/'},
                {'name': '运营总览', 'icon': 'fas fa-chart-line', 'url': '/admin-dashboard/'},
                {'name': '账号与课程分配', 'icon': 'fas fa-users-cog', 'url': '/users/'},
                {'name': '单价规则配置', 'icon': 'fas fa-tags', 'url': '/rate-rules/'},
                {'name': '月度账单汇总', 'icon': 'fas fa-file-invoice-dollar', 'url': '/monthly-bills/'},
            ],
        },
        {
            'app': 'home',
            'name': '教务与报名',
            'icon': 'fas fa-school',
            'models': [
                {'name': '课程列表', 'icon': 'fas fa-book-open', 'url': 'home/course/'},
                {'name': '教师列表', 'icon': 'fas fa-chalkboard-teacher', 'url': 'home/professor/'},
                {'name': '学生列表', 'icon': 'fas fa-user-graduate', 'url': 'home/student/'},
                {'name': '课程报名', 'icon': 'fas fa-id-card', 'url': 'home/courseenrollment/'},
            ],
        },
        {
            'app': 'home',
            'name': '签到与计费',
            'icon': 'fas fa-calculator',
            'models': [
                {'name': '课次列表', 'icon': 'fas fa-calendar-alt', 'url': 'home/session/'},
                {'name': '考勤记录', 'icon': 'fas fa-clipboard-check', 'url': 'home/attendance/'},
                {'name': '课次计费快照', 'icon': 'fas fa-yen-sign', 'url': 'home/sessionfee/'},
                {'name': '人数-单价规则', 'icon': 'fas fa-layer-group', 'url': 'home/attendanceraterule/'},
                {'name': '课程时间段', 'icon': 'fas fa-clock', 'url': 'home/coursetimeslot/'},
            ],
        },
        {
            'app': 'auth',
            'name': '账号与权限',
            'icon': 'fas fa-user-shield',
            'models': [
                {'name': '系统用户', 'icon': 'fas fa-user', 'url': 'auth/user/'},
                {'name': '权限组', 'icon': 'fas fa-users', 'url': 'auth/group/'},
            ],
        },
    ],
}
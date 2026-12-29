import os
from pathlib import Path
from celery.schedules import crontab
from decouple import Csv, config

BASE_DIR = Path(__file__).resolve().parent.parent.parent

SECRET_KEY = config('SECRET_KEY')

# WayForPay
WAYFORPAY_MERCHANT = config('WAYFORPAY_MERCHANT', default='')
WAYFORPAY_SECRET = config('WAYFORPAY_SECRET', default='')

# Email
EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
EMAIL_HOST = config('EMAIL_HOST', default='localhost')
EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')
EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default='Kizuna CRM <crm@kizuna.com.ua>')

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    # third party
    'django_htmx',
    'django_celery_beat',
    'axes',
    # apps
    'apps.clinic',
    'apps.help',
    'apps.accounts',
    'apps.clients',
    'apps.inventory',
    'apps.services',
    'apps.billing',
    'apps.tg',
    'apps.appointments',
    'apps.analytics',
    'apps.finance',
    'apps.dashboard_builder',
    'apps.carddav',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'config.middleware.SessionProlongMiddleware',  # вхід живе 14 днів від останньої роботи, не від входу
    'apps.clients.audit.AuditMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'django_htmx.middleware.HtmxMiddleware',
    'config.middleware.TenantMiddleware',
    'apps.accounts.menu_access.MenuAccessMiddleware',  # закриті в «Доступі до меню» розділи — і за посиланням
    'apps.clinic.demo_guard.DemoProfanityMiddleware',
    # django-axes — має бути ОСТАННІМ
    'axes.middleware.AxesMiddleware',
]

AUTHENTICATION_BACKENDS = [
    'axes.backends.AxesStandaloneBackend',
    # ⚠️ModelBackend не прибирати: шлях бекенда записаний у кожній живій сесії,
    # без нього рядка викине всіх, хто зараз у системі.
    'django.contrib.auth.backends.ModelBackend',
    # 16.11.2026: вхід за email або логіном без огляду на регістр. Лише те, чого
    # не впізнав ModelBackend (apps/accounts/backends.py).
    'apps.accounts.backends.LoginOrEmailBackend',
]

# django-axes: brute-force protection на login
# 2026-07-16: підняли ліміт і скоротили блокування (юзер держветклініки Ірпінь
# отримав too-many-attempts після кількох невдалих паролів на новому акаунті).
AXES_FAILURE_LIMIT = 10
AXES_COOLOFF_TIME = 0.33  # годин (~20 хв)
AXES_LOCKOUT_PARAMETERS = ['ip_address', 'username']
AXES_RESET_ON_SUCCESS = True
AXES_ENABLE_ADMIN = False  # не показуємо у Django admin
# 05.12.2026 (ANVAR) — усе в apps/accounts/lockout.py:
# - замість голого англійського «Account locked…» сторінка українською з часом, коли вхід
#   відкриється; новий пароль (лист чи адмін) знімає блокування акаунта;
# - вікно фіксоване: спроба під блоком його не продовжує (людина, що перевіряла щокілька
#   хвилин, не потрапляла всередину ніколи);
# - успішний вхід чистить лише власні спроби з цієї адреси — стандартний обробник стирав усі
#   спроби адреси, і свій акаунт давав необмежений перебір чужого пароля (Ревізор 05.12).
AXES_LOCKOUT_CALLABLE = 'apps.accounts.lockout.vidpovid_blokuvannia'
AXES_RESET_COOL_OFF_ON_FAILURE_DURING_LOCKOUT = False
AXES_HANDLER = 'apps.accounts.lockout.AxesHandler'
# Лічильник за логіном — без огляду на регістр (№991; лише ПІСЛЯ унікальності Lower(username)).
AXES_USERNAME_CALLABLE = 'apps.accounts.lockout.nyzhnii_rehistr'

# Історія невдалих входів. Без цього обидва журнали порожні і розслідувати
# скарги «не можу зайти» нічим: `axes_accessattempt` чиститься при успішному
# вході (AXES_RESET_ON_SUCCESS), а `axes_accessfailurelog` за замовчуванням
# вимкнений. Спіймано 05.10 на скарзі клієнта.
AXES_ENABLE_ACCESS_FAILURE_LOG = True

# Django стоїть за nginx, тому REMOTE_ADDR — це завжди докер-шлюз 172.21.0.1,
# і в журналі ВСІ клієнти виглядали як одна адреса. nginx передає реальну в
# X-Forwarded-For — вчимо axes брати саме її (один проксі перед застосунком).
# ⚠️AXES_IPWARE_* НЕ ДІЮТЬ без пакета django-ipware — axes мовчки падає на
# REMOTE_ADDR. У нас пакета нема, тому віддаємо axes власну функцію.
from config.client_ip import client_ip_from_proxy  # noqa: E402
AXES_CLIENT_IP_CALLABLE = client_ip_from_proxy

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'apps.clinic.context_processors.clinic',
                'apps.inventory.context_processors.expiry_alerts',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': config('DB_NAME', default='kizuna'),
        'USER': config('DB_USER', default='kizuna'),
        'PASSWORD': config('DB_PASSWORD', default='kizuna'),
        'HOST': config('DB_HOST', default='db'),
        'PORT': config('DB_PORT', default='5432'),
        'CONN_MAX_AGE': 60,
    }
}

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': os.getenv('REDIS_URL', 'redis://redis:6379/1'),
    }
}
SESSION_ENGINE = 'django.contrib.sessions.backends.cached_db'

AUTH_USER_MODEL = 'accounts.User'

LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/dashboard/'
LOGOUT_REDIRECT_URL = '/login/'

# Базовий домен платформи. Якщо вказано — субдомени розпізнаються як тенанти.
# Приклад: "crm.kizuna.com.ua" → "kizuna.crm.kizuna.com.ua" буде тенантом з slug="kizuna"
MAIN_DOMAIN = config('MAIN_DOMAIN', default='')

# Базова URL-адреса сайту — використовується WeasyPrint для генерації PDF через Telegram-бот.
# Якщо не вказано — береться з MAIN_DOMAIN або 'http://localhost' як fallback.
SITE_URL = config('SITE_URL', default='')

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'uk'
TIME_ZONE = 'Europe/Kyiv'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage'},
}

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Celery
CELERY_BROKER_URL = config('REDIS_URL', default='redis://redis:6379/0')
CELERY_RESULT_BACKEND = config('REDIS_URL', default='redis://redis:6379/0')
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_TASK_DEFAULT_QUEUE = 'default'
CELERY_TIMEZONE = 'Europe/Kyiv'
CELERY_BEAT_SCHEDULER = 'django_celery_beat.schedulers:DatabaseScheduler'
CELERY_BEAT_SCHEDULE = {
    'send-vaccine-reminders-daily': {
        'task': 'apps.clients.tasks.send_vaccine_reminders',
        'schedule': 60 * 60 * 24,  # раз на добу
        'options': {'expires': 3600},
    },
    'send-appointment-reminders': {
        'task': 'apps.clients.tasks.send_appointment_reminders',
        'schedule': 60 * 30,  # кожні 30 хв
        'options': {'expires': 1800},
    },
    'send-followup-reminders': {
        'task': 'apps.clients.tasks.send_followup_reminders',
        'schedule': 60 * 60 * 24,  # раз на добу
        'options': {'expires': 3600},
    },
    'send-health-checks': {
        'task': 'apps.clients.tasks.send_health_checks',
        'schedule': 60 * 60 * 24,  # раз на добу
        'options': {'expires': 3600},
    },
    # Листи супроводу тріалу — раз на день о 10:00, коли люди читають пошту.
    'send-trial-emails': {
        'task': 'apps.clinic.tasks.send_trial_emails',
        'schedule': crontab(hour=10, minute=0),
        'options': {'expires': 3600},
    },
    # Відповіді клінік на листи — раз на 30 хв, щоб не тримати людину в очікуванні.
    'check-clinic-mail': {
        'task': 'apps.clinic.tasks.check_clinic_mail',
        'schedule': crontab(minute='*/30'),
        'options': {'expires': 1500},
    },
    # Звіт по зверненнях і лідах — двічі на день, у обід і ввечері.
    'send-lead-report': {
        'task': 'apps.tg.lead_report_tasks.send_lead_report',
        'schedule': crontab(hour='12,19', minute=0),
        'options': {'expires': 3600},
    },
    # Неробочий час (Олег 19.11.2026): що клієнти написали вночі — персоналу зранку (вікно — Organization.quiet_*).
    'tg-night-messages': {
        'task': 'apps.tg.broadcast_tasks.deliver_night_messages',
        'schedule': crontab(minute='*/10'),
        'options': {'expires': 540},
    },
}

# Листи супроводу тріалу. Поки False — задача робить сухий прогін і лише пише в лог.
# Вмикати після вичитки текстів: TRIAL_EMAILS_ENABLED=1 у .env + up -d web celery-beat.
TRIAL_EMAILS_ENABLED = config('TRIAL_EMAILS_ENABLED', default=False, cast=bool)

TELEGRAM_BOT_TOKEN = config('TELEGRAM_BOT_TOKEN', default='')

# «Чат Kizuna» в апці Чорномур (apps/tg/chornomur_api.py): SHA-256 ключа (самого ключа CRM не знає) і адреси, з яких
# пускаємо, через кому. Чогось із двох нема — API закрито.
CHORNOMUR_CHAT_KEY_SHA256 = config('CHORNOMUR_CHAT_KEY_SHA256', default='').strip().lower()
CHORNOMUR_CHAT_ADRESY = config('CHORNOMUR_CHAT_ADRESY', default='', cast=Csv())

# Автодіалог з незареєстрованими в Telegram.
# Детермінований сценарій працює завжди; LLM-шар (жива відповідь на вільний
# текст) вмикається лише коли є і прапорець, і ключ — інакше тихо відкат.
TG_AUTODIALOG_LLM = config('TG_AUTODIALOG_LLM', default=True, cast=bool)
TG_AUTODIALOG_MODEL = config('TG_AUTODIALOG_MODEL', default='claude-haiku-4-5')
ANTHROPIC_API_KEY = config('ANTHROPIC_API_KEY', default='') or config('KIZUNA_CHAT_API_KEY', default='')

CHECKBOX_API_URL = config('CHECKBOX_API_URL', default='https://api.checkbox.in.ua/api/v1')
CHECKBOX_LICENSE_KEY = config('CHECKBOX_LICENSE_KEY', default='')
CHECKBOX_PIN = config('CHECKBOX_PIN', default='')

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{asctime} {levelname} {name} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'WARNING',
            'propagate': False,
        },
        'apps': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}

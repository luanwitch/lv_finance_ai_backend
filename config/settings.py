import os
import sys
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")

# ---------------------------------------------------------------------------
# Security
# ---------------------------------------------------------------------------

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    raise ValueError("DJANGO_SECRET_KEY environment variable is required")

DEBUG = os.getenv("DJANGO_DEBUG", "False").lower() == "true"

ALLOWED_HOSTS = [
    h.strip()
    for h in os.getenv(
        "ALLOWED_HOSTS",
        "localhost,127.0.0.1",
    ).split(",")
    if h.strip()
]

_render_hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME", "")
if _render_hostname and _render_hostname not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(_render_hostname)

# ---------------------------------------------------------------------------
# Application definition
# ---------------------------------------------------------------------------

INSTALLED_APPS = [
    "corsheaders",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "django_filters",
    "accounts",
    "categories",
    "transactions",
    "goals",
    "ai",
    "gamification",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# ---------------------------------------------------------------------------
# Database
#
# REGRA DE OURO: TESTE AUTOMATIZADO ≠ DESENVOLVIMENTO MANUAL
#
# - Desenvolvimento manual (navegador, celular, demonstrações):
#     -> dev.sqlite3 (PERSISTENTE - NUNCA apagar automaticamente)
#        O .env local NÃO contém DATABASE_URL (vazio); qualquer comando
#        local cai neste SQLite isolado. O accounts.W001 avisa se alguém
#        definir uma DATABASE_URL remota com DJANGO_DEBUG=True.
# - Testes automatizados (`manage.py test`):
#     -> SQLite EM MEMÓRIA, sempre. Nunca toca dev.sqlite3 e nunca
#        cria bancos de teste no PostgreSQL/Neon, mesmo que DATABASE_URL
#        esteja definida no ambiente.
# - Produção (Render etc.): DATABASE_URL apontando para o Postgres/Neon,
#     configurada como env var do painel do Render (nunca no .env).
# ---------------------------------------------------------------------------

DATABASE_URL = os.getenv("DATABASE_URL")

RUNNING_TESTS = "test" in sys.argv

if RUNNING_TESTS:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": ":memory:",
        }
    }
elif DATABASE_URL:
    import dj_database_url

    DATABASES = {
        "default": dj_database_url.config(
            default=DATABASE_URL,
            conn_max_age=600,
            conn_health_checks=True,
        )
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "dev.sqlite3",
        }
    }

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ---------------------------------------------------------------------------
# i18n
# ---------------------------------------------------------------------------

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# ---------------------------------------------------------------------------
# Static files
# ---------------------------------------------------------------------------

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------

CORS_ALLOWED_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "CORS_ALLOWED_ORIGINS",
        "http://localhost:5173,"
        "http://127.0.0.1:5173,"
        "http://localhost:8080,"
        "http://127.0.0.1:8080,"
        "http://localhost:8081",
    ).split(",")
    if o.strip()
]
CORS_ALLOWED_ORIGIN_REGEXES = [
    r"^https://lv-finance-.*\.vercel\.app$",
]

CORS_ALLOW_CREDENTIALS = True

CORS_ALLOW_HEADERS = [
    "accept",
    "accept-encoding",
    "authorization",
    "content-type",
    "dnt",
    "origin",
    "user-agent",
    "x-csrftoken",
    "x-requested-with",
]

CORS_ALLOW_METHODS = [
    "DELETE",
    "GET",
    "OPTIONS",
    "PATCH",
    "POST",
    "PUT",
]

CORS_EXPOSE_HEADERS = [
    "Retry-After",
]

CSRF_TRUSTED_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "CSRF_TRUSTED_ORIGINS",
        "http://localhost:5173,http://localhost:8080",
    ).split(",")
    if o.strip()
]

# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

EMAIL_BACKEND = os.getenv(
    "EMAIL_BACKEND",
    "django.core.mail.backends.console.EmailBackend",
)
EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "True").lower() == "true"
DEFAULT_FROM_EMAIL = os.getenv(
    "DEFAULT_FROM_EMAIL",
    "LV Finance AI <no-reply@lvfinance.com>",
)

# Envio transacional via API HTTP (Resend). Se vazio, o backend Django
# configurado acima (SMTP/console/locmem) continua sendo usado, preservando
# o desenvolvimento local e a suite de testes.
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")

# Modo de TESTE TEMPORARIO do Resend (apenas enquanto a conta estiver em modo
# de teste do provedor e ainda nao houver dominio verificado). DESATIVADO por
# padrao. Quando ativo (True) e com RESEND_TEST_EMAIL preenchido, o
# destinatario do e-mail e redirecionado para esse endereco (autorizado pelo
# Resend) somente para testes; o token e o link continuam pertencendo ao
# usuario real. O fluxo normal, sem essa flag, SEMPRE usa o e-mail real do
# usuario (to=user.email). Remover/desativar assim que um dominio for verificado.
RESEND_TEST_MODE = os.getenv("RESEND_TEST_MODE", "False").lower() == "true"
RESEND_TEST_EMAIL = os.getenv("RESEND_TEST_EMAIL", "")

FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:5173")

EMAIL_VERIFICATION_TOKEN_LIFETIME_HOURS = int(
    os.getenv("EMAIL_VERIFICATION_TOKEN_LIFETIME_HOURS", "24")
)
EMAIL_VERIFICATION_TOKEN_LIFETIME = timedelta(
    hours=EMAIL_VERIFICATION_TOKEN_LIFETIME_HOURS
)

PASSWORD_RESET_TOKEN_LIFETIME_HOURS = int(
    os.getenv("PASSWORD_RESET_TOKEN_LIFETIME_HOURS", "1")
)
PASSWORD_RESET_TOKEN_LIFETIME = timedelta(
    hours=PASSWORD_RESET_TOKEN_LIFETIME_HOURS
)

# ---------------------------------------------------------------------------
# REST Framework
# ---------------------------------------------------------------------------

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    "DEFAULT_FILTER_BACKENDS": (
        "django_filters.rest_framework.DjangoFilterBackend",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
    "DEFAULT_THROTTLE_RATES": {
        "register": "10/hour",
        "resend_verification": "5/hour",
        "password_reset": "5/hour",
        "ai_chat": "20/minute",
        "receipt_import_burst": os.getenv("RECEIPT_IMPORT_BURST_RATE", "90/minute"),
        "receipt_import": os.getenv("RECEIPT_IMPORT_THROTTLE_RATE", "360/hour"),
    },
    "EXCEPTION_HANDLER": "config.exceptions.custom_exception_handler",
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=30),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": False,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "[{asctime}] {levelname} {name} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": os.getenv("LOG_LEVEL", "WARNING"),
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": os.getenv("DJANGO_LOG_LEVEL", "INFO"),
            "propagate": False,
        },
        "accounts": {
            "handlers": ["console"],
            "level": "DEBUG",
            "propagate": False,
        },
    },
}

# ---------------------------------------------------------------------------
# AI Configuration
# ---------------------------------------------------------------------------

AI_PROVIDER = (os.getenv("AI_PROVIDER", "ollama") or "ollama").strip().lower()
AI_MODEL = (os.getenv("AI_MODEL", "") or "").strip()
NFCE_AI_PROVIDER = (os.getenv("NFCE_AI_PROVIDER", "") or "").strip().lower()
NFCE_VISION_MODEL = (os.getenv("NFCE_VISION_MODEL", "") or "").strip()
GROQ_VISION_MODEL = (os.getenv("GROQ_VISION_MODEL", "") or "").strip()
GROQ_TEXT_MODEL = (os.getenv("GROQ_TEXT_MODEL", "") or os.getenv("GROQ_MODEL", "") or "").strip()
OPENROUTER_VISION_MODEL = (os.getenv("OPENROUTER_VISION_MODEL", "") or "").strip()
AUTHENTICATION_API_KEY = (os.getenv("AUTHENTICATION_API_KEY", "") or "").strip()
GEMINI_API_KEY = (
    os.getenv("GEMINI_API_KEY")
    or os.getenv("GOOGLE_API_KEY")
    or os.getenv("GOOGLE_GEMINI_API_KEY")
    or os.getenv("GEMINI_KEY")
    or ""
).strip()
OPENAI_API_KEY = (os.getenv("OPENAI_API_KEY", "") or "").strip()
GROQ_API_KEY = (os.getenv("GROQ_API_KEY", "") or "").strip()
OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY", "") or "").strip()
LOVABLE_API_KEY = (os.getenv("LOVABLE_API_KEY", "") or "").strip()

# ---------------------------------------------------------------------------
# HTTPS / Security (production only)
#
# Durante `manage.py test` o bloco é ignorado: sem isso o
# SecurityMiddleware redireciona (301) todas as requisições http:// do
# cliente de testes para https://, quebrando a suíte inteira.
# ---------------------------------------------------------------------------

if not DEBUG and not RUNNING_TESTS:
    SECURE_SSL_REDIRECT = os.getenv("SECURE_SSL_REDIRECT", "True").lower() == "true"
    SECURE_HSTS_SECONDS = int(os.getenv("SECURE_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = "DENY"
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
else:
    SECURE_SSL_REDIRECT = False
    SESSION_COOKIE_SECURE = False
    CSRF_COOKIE_SECURE = False

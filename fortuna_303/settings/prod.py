from os import environ

from .base import *
from .secrets import read_secrets


FORTUNA_SECRETS = read_secrets(Path(environ.get("FORTUNA_SECRET_FILE", BASE_DIR / "secret.json")))
SECRET_KEY = FORTUNA_SECRETS["SECRET_KEY"]
EMAIL_HOST = "smtp.gmail.com"
EMAIL_PORT = 587
EMAIL_USE_TLS = True
EMAIL_HOST_USER = FORTUNA_SECRETS["EMAIL"]
EMAIL_HOST_PASSWORD = FORTUNA_SECRETS["PASS_EMAIL"]
RECAPTCHA_PUBLIC_KEY = FORTUNA_SECRETS["RECAPTCHA_PUBLIC_KEY"]
RECAPTCHA_PRIVATE_KEY = FORTUNA_SECRETS["RECAPTCHA_PRIVATE_KEY"]

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = False

# HTTPS settings
SECURE_SSL_REDIRECT = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

# HSTS settings
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True

ALLOWED_HOSTS = ['fortuna303.com']

# Database
# https://docs.djangoproject.com/en/4.0/ref/settings/#databases

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': FORTUNA_SECRETS["DB_NAME"],
        'USER': FORTUNA_SECRETS["USER"],
        'PASSWORD': FORTUNA_SECRETS["PASSWORD"],
        'HOST': FORTUNA_SECRETS["HOST"],
        'PORT': FORTUNA_SECRETS["PORT"],
    }
}

PAYMENTS_LIVE_MODE = True
WEEKLY_TRADING_CLOSE = environ.get("WEEKLY_TRADING_CLOSE")

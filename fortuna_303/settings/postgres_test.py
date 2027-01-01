
from django.core.management.utils import get_random_secret_key

from .base import *


SECRET_KEY = get_random_secret_key()
ALLOWED_HOSTS = ["testserver"]
FORTUNA_SECRETS = {
    "EMAIL": "fortuna@example.invalid",
    "PAYPAL_SANDBOX_CLIENT_ID": "",
    "PAYPAL_SANDBOX_CLIENT_SECRET": "",
    "METAAPI_TOKEN": "",
}
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
SILENCED_SYSTEM_CHECKS = ["django_recaptcha.recaptcha_test_key_error"]
DATABASES = {"default": {"ENGINE": "django.db.backends.postgresql", "NAME": ""}}
TEST_RUNNER = "fortuna_303.postgres_runner.FortunaPostgresRunner"

PAYMENTS_LIVE_MODE = False
PAYMENT_ENVIRONMENT = "simulated"
TRADING_BACKEND = "test"

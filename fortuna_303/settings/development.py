
from django.core.management.utils import get_random_secret_key

from .base import *
from .secrets import local_postgres


DEBUG = True
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
SECRET_KEY = get_random_secret_key()
FORTUNA_SECRETS = {
    "EMAIL": "fortuna@example.invalid",
    "STRIPE_PRIVATE_KEY": "",
    "STRIPE_ENDPOINT_SECRET": "",
    "PAYPAL_CLIENT_ID": "",
    "PAYPAL_CLIENT_SECRET": "",
    "METAAPI_TOKEN": "",
}
EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
MIDDLEWARE = ["fortuna_303.preview.LocalPreviewMiddleware", *MIDDLEWARE]
DATABASES = {"default": local_postgres(BASE_DIR / "secret.json")}
DATABASES["default"]["NAME"] = "fortuna_local"
DATABASES["default"]["OPTIONS"]["options"] = "-c default_transaction_read_only=on"
SILENCED_SYSTEM_CHECKS = ["django_recaptcha.recaptcha_test_key_error"]

PAYMENTS_LIVE_MODE = False

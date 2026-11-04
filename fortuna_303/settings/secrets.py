
import json

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


def read_secrets(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise ImproperlyConfigured("No se pudo leer la configuración privada.") from None


def get_secret(name):
    try:
        return settings.FORTUNA_SECRETS[name]
    except KeyError:
        raise ImproperlyConfigured(f"Falta la clave de configuración {name}.") from None


def local_postgres(path):
    values = read_secrets(path)
    if (
        values.get("DB_NAME") != "fortuna_local"
        or values.get("HOST") not in {"localhost", "127.0.0.1", "::1"}
        or str(values.get("PORT")) != "5432"
        or not values.get("USER")
        or not values.get("PASSWORD")
    ):
        raise ImproperlyConfigured("Se requieren credenciales explícitas de fortuna_local en localhost:5432.")

    host = values["HOST"]
    return {
        "ENGINE": "django.db.backends.postgresql",
        "USER": values["USER"],
        "PASSWORD": values["PASSWORD"],
        "HOST": host,
        "PORT": "5432",
        "OPTIONS": {"hostaddr": "::1" if host in {"localhost", "::1"} else host, "connect_timeout": 5},
    }

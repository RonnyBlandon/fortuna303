import importlib
import logging
import os
from pathlib import Path
import sys


def run_job(module, function):
    if not os.environ.get("DJANGO_SETTINGS_MODULE"):
        print("Seleccione explícitamente el perfil Django operativo de Fortuna303.", file=sys.stderr)
        return 2

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import django
    from django.conf import settings

    try:
        database = settings.DATABASES["default"]
        if (settings.SETTINGS_MODULE != "fortuna_303.settings.prod" or settings.PAYMENT_ENVIRONMENT != "live"
                or settings.MANUAL_SANDBOX
                or database["ENGINE"] != "django.db.backends.postgresql"):
            print("El perfil no corresponde a una base operativa autorizada.", file=sys.stderr)
            return 2
        django.setup()
        from django.db import connection
        connection.ensure_connection()
        logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
        job = getattr(importlib.import_module(f"scripts_de_fortuna303.{module}"), function)
        failures = job()
        return int(failures != 0)
    except Exception:
        print("No se pudo ejecutar el job de Fortuna303. Revise el perfil y la base operativa.", file=sys.stderr)
        return 1

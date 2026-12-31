#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""
import os
import sys


def main():
    """Run administrative tasks."""
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fortuna_303.settings.development')
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        test_profile = "fortuna_303.settings.postgres_test"
        configured = os.environ["DJANGO_SETTINGS_MODULE"]
        if configured not in {"fortuna_303.settings.development", test_profile}:
            raise SystemExit("Las pruebas requieren el perfil PostgreSQL protegido.")
        for index, arg in enumerate(sys.argv[2:], 2):
            if arg == "--settings" and (index + 1 == len(sys.argv) or sys.argv[index + 1] != test_profile):
                raise SystemExit("Usa python manage.py test sin seleccionar otro perfil.")
            if arg.startswith("--settings=") and arg.split("=", 1)[1] != test_profile:
                raise SystemExit("Usa python manage.py test sin seleccionar otro perfil.")
        os.environ["DJANGO_SETTINGS_MODULE"] = test_profile
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc
    execute_from_command_line(sys.argv)


if __name__ == '__main__':
    main()

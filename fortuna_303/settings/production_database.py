from ipaddress import ip_address
from os import environ
from pathlib import Path
from re import fullmatch

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from . import secrets


ROUTING_VARIABLES = {
    "PGDATABASE", "PGHOST", "PGHOSTADDR", "PGLOADBALANCEHOSTS", "PGOPTIONS",
    "PGPORT", "PGSERVICE", "PGSERVICEFILE", "PGTARGETSESSIONATTRS", "PGUSER",
}
PROTECTED_DATABASES = {
    "fortuna_local", "fortuna303_migracion", "fortuna_manual", "test_fortuna303", "postgres", "template0", "template1",
}


def production_secrets(base_dir):
    filename = environ.get("FORTUNA_SECRET_FILE", "").strip()
    if not filename:
        raise ImproperlyConfigured("Producción requiere FORTUNA_SECRET_FILE explícito.")
    path = Path(filename).resolve()
    if path == (base_dir / "secret.json").resolve():
        raise ImproperlyConfigured("El archivo privado local no está autorizado para producción.")
    values = secrets.read_secrets(path)
    if not isinstance(values, dict) or values.get("FORTUNA_ENVIRONMENT") != "production":
        raise ImproperlyConfigured("La configuración privada debe declarar FORTUNA_ENVIRONMENT=production.")
    if values.get("PAYMENTS_LIVE_MODE", True) is not True or values.get("MANUAL_SANDBOX", False) is not False:
        raise ImproperlyConfigured("El modo de pagos no coincide con el perfil productivo.")
    for suffix in ("CLIENT_ID", "CLIENT_SECRET", "MERCHANT_ID", "WEBHOOK_ID"):
        live = values.get("PAYPAL_WEBHOOK_ID" if suffix == "WEBHOOK_ID" else f"PAYPAL_LIVE_{suffix}")
        if live and live == values.get(f"PAYPAL_SANDBOX_{suffix}"):
            raise ImproperlyConfigured("La configuración productiva contiene una coincidencia con PayPal Sandbox.")
    return values


def production_database(values):
    transport = ("DB_NAME", "HOST", "PORT", "USER", "PASSWORD")
    if any(not isinstance(values.get(key), (str, int)) or isinstance(values.get(key), bool) for key in transport):
        raise ImproperlyConfigured("Declara de forma explícita la conexión PostgreSQL de producción.")
    name, host, port, user = (str(values[key]) for key in transport[:4])
    if (
        not fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,62}", name)
        or name.casefold() in PROTECTED_DATABASES or name.casefold().startswith(("katyshop", "test_katyshop"))
        or not fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]{0,62}", user)
        or not fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535
        or not isinstance(values["PASSWORD"], str) or not values["PASSWORD"]
    ):
        raise ImproperlyConfigured("La identidad PostgreSQL solicitada no está autorizada para producción.")
    try:
        ip_address(host)
    except ValueError:
        if not fullmatch(r"(?=.{1,253}\.?$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.?", host):
            raise ImproperlyConfigured("Producción requiere un único servidor PostgreSQL explícito.") from None
    if ROUTING_VARIABLES & environ.keys():
        raise ImproperlyConfigured("Producción requiere una conexión sin variables libpq de enrutamiento.")
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": name, "HOST": host, "PORT": str(int(port)), "USER": user, "PASSWORD": values["PASSWORD"],
        "OPTIONS": {"connect_timeout": 5, "options": ""},
    }


def verify_production_connection(sender, connection, **kwargs):
    try:
        name, host, port, user = settings.PRODUCTION_DATABASE_IDENTITY
        if connection.alias != "default" or connection.vendor != "postgresql":
            raise ImproperlyConfigured("La conexión debe usar PostgreSQL productivo.")
        info = connection.connection.info
        if (info.dbname, info.host, int(info.port), info.user) != (name, host, int(port), user):
            raise ImproperlyConfigured("Los parámetros efectivos de PostgreSQL no coinciden con producción.")
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT current_database(), host(inet_server_addr()), inet_server_port(), current_user, session_user,
                       pg_is_in_recovery()
            """)
            database, server, server_port, role, session_role, standby = cursor.fetchone()
        if (
            (database, server_port, role, session_role, standby) != (name, int(port), user, user, False)
            or not info.hostaddr or ip_address(info.hostaddr) != ip_address(server)
        ):
            raise ImproperlyConfigured("La identidad del servidor PostgreSQL no coincide con producción.")
    except Exception:
        connection.close()
        raise

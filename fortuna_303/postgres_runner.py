
import os
import socket
from contextlib import contextmanager
from contextvars import ContextVar
from unittest.mock import patch

import psycopg
from psycopg import sql
from django.conf import settings
from django.core.management import call_command
from django.db import connections
from django.test.runner import DiscoverRunner

from .settings.secrets import local_postgres


TEST_DB = "test_fortuna303"
VERSION = 180007
LOCK_ID = 174930303


def deny_network(*args, **kwargs):
    raise AssertionError("La red de Python está bloqueada durante las pruebas de Fortuna303.")


@contextmanager
def isolated_network():
    original_pair = socket.socketpair
    original_connect = socket.socket.connect
    creating_pair = ContextVar("creating_local_socketpair", default=False)

    def local_pair(*args, **kwargs):
        # Windows implementa socketpair con un listener efímero de loopback.
        token = creating_pair.set(True)
        try:
            return original_pair(*args, **kwargs)
        finally:
            creating_pair.reset(token)

    def connect_in_pair(client, address):
        if creating_pair.get() and address[0] in {"127.0.0.1", "::1"}:
            return original_connect(client, address)
        return deny_network()

    with (
        patch.object(socket, "socketpair", local_pair),
        patch.object(socket, "getaddrinfo", deny_network),
        patch.object(socket.socket, "connect", connect_in_pair),
        patch.object(socket.socket, "connect_ex", deny_network),
    ):
        yield


@contextmanager
def temporary_database(config):
    options = config["OPTIONS"]
    with psycopg.connect(
        dbname="postgres", user=config["USER"], password=config["PASSWORD"],
        host=config["HOST"], hostaddr=options["hostaddr"], port=config["PORT"],
        connect_timeout=options["connect_timeout"], autocommit=True,
    ) as maintenance:
        def verify_server():
            identity = maintenance.execute("""
                SELECT current_database(), current_user, session_user,
                       host(inet_server_addr()), host(inet_client_addr()), inet_server_port(),
                       current_setting('server_version_num')::integer,
                       (rolcreatedb OR rolsuper)
                  FROM pg_roles WHERE rolname = current_user
            """).fetchone()
            expected = ("postgres", config["USER"], config["USER"], options["hostaddr"],
                        options["hostaddr"], 5432, VERSION, True)
            if identity != expected:
                raise RuntimeError("Identidad o permisos inesperados en PostgreSQL de mantenimiento.")

        def database_identity():
            return maintenance.execute(
                "SELECT oid, pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s",
                (TEST_DB,),
            ).fetchone()

        verify_server()
        if not maintenance.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_ID,)).fetchone()[0]:
            raise RuntimeError("Ya hay un ejecutor PostgreSQL de Fortuna303 activo.")
        if database_identity() is not None:
            raise RuntimeError("test_fortuna303 ya existe. Se rechazó la ejecución.")
        template = maintenance.execute(
            "SELECT datistemplate, datallowconn FROM pg_database WHERE datname = 'template0'"
        ).fetchone()
        if template != (True, False):
            raise RuntimeError("template0 no cumple las condiciones del ejecutor.")
        identifier = sql.Identifier(TEST_DB)
        maintenance.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(identifier))
        created = database_identity()
        if created is None or created[1] != config["USER"]:
            raise RuntimeError("No se pudo verificar la base recién creada. Revísela manualmente.")
        try:
            yield created
        finally:
            verify_server()
            if database_identity() != created:
                raise RuntimeError("Cambió la identidad de test_fortuna303. Se rechazó su eliminación.")
            maintenance.execute(sql.SQL("DROP DATABASE {}").format(identifier))


class FortunaPostgresRunner(DiscoverRunner):
    def __init__(self, *args, keepdb=False, parallel=0, **kwargs):
        if keepdb or parallel not in (0, 1):
            raise RuntimeError("Las pruebas de Fortuna303 requieren una base nueva y ejecución en serie.")
        super().__init__(*args, keepdb=False, parallel=1, **kwargs)

    def setup_databases(self, **kwargs):
        connection = connections["default"]
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT current_database(), current_user, session_user,
                       host(inet_server_addr()), inet_server_port(),
                       current_setting('server_version_num')::integer, oid, pg_get_userbyid(datdba)
                  FROM pg_database WHERE datname = current_database()
            """)
            expected = (TEST_DB, self.config["USER"], self.config["USER"],
                        self.config["OPTIONS"]["hostaddr"], 5432, VERSION, *self.created)
            if cursor.fetchone() != expected:
                raise RuntimeError("La conexión Django no corresponde a la base temporal verificada.")
        call_command("migrate", run_syncdb=True, interactive=False, verbosity=self.verbosity)

    def teardown_databases(self, old_config, **kwargs):
        connections.close_all()

    def run_tests(self, test_labels, **kwargs):
        if (
            settings.SETTINGS_MODULE != "fortuna_303.settings.postgres_test"
            or set(connections) != {"default"}
            or connections["default"].settings_dict["NAME"]
        ):
            raise RuntimeError("El ejecutor requiere exclusivamente settings.postgres_test.")
        self.config = local_postgres(settings.BASE_DIR / "secret.json")
        self.config["HOST"] = "127.0.0.1"
        self.config["OPTIONS"]["hostaddr"] = "127.0.0.1"
        connection = connections["default"]
        original = connection.settings_dict.copy()
        with (
            patch.dict(os.environ),
            patch("applications.vps.mother_history.metaapi_client", side_effect=deny_network),
            isolated_network(),
        ):
            for name in tuple(os.environ):
                if name.startswith("PG"):
                    del os.environ[name]
            with temporary_database(self.config) as self.created:
                connection.settings_dict.update(self.config, NAME=TEST_DB)
                try:
                    return super().run_tests(test_labels, **kwargs)
                finally:
                    connections.close_all()
                    connection.settings_dict.clear()
                    connection.settings_dict.update(original)

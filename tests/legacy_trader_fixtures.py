from contextlib import contextmanager
from importlib import import_module
from os import environ

from django.db import connection, transaction

from fortuna_303.postgres_runner import TEST_DB


@contextmanager
def legacy_trader_ownership():
    """Seed pre-F-07D records inside a rollback-only Django TestCase database."""
    if (
        environ.get("DJANGO_SETTINGS_MODULE") != "fortuna_303.settings.postgres_test"
        or connection.settings_dict["NAME"] != TEST_DB
        or not connection.in_atomic_block
    ):
        raise RuntimeError("Los fixtures históricos requieren el ejecutor protegido de Fortuna303.")

    migration = import_module("applications.payments.migrations.0005_trader_payment_ownership")
    operation = migration.Migration.operations[0]
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT current_database()")
        if cursor.fetchone() != (TEST_DB,):
            raise RuntimeError("La conexión no corresponde a la base temporal de Fortuna303.")
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cursor.execute(operation.reverse_sql)
        yield
        cursor.execute(operation.sql)
        cursor.execute("SET CONSTRAINTS ALL DEFERRED")

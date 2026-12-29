
import socket
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import django
import psycopg
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.core import mail
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import resolve, reverse

from applications.payments.models import ForexPlanPayment, PaymentAttempt, StockPlanPayment
from applications.users.models import Level


class CompatibilityTests(SimpleTestCase):
    def test_versions_and_urls(self):
        self.assertEqual(django.get_version(), "6.1.3")
        self.assertEqual(psycopg.pq.__impl__, "binary")
        for name in ("home_app:home", "users_app:user_login", "payments_app:payments", "vps_app:panel_user"):
            with self.subTest(name=name):
                self.assertEqual(resolve(reverse(name)).view_name, name)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_public_pages_allow_local_forms_and_private_pages_require_login(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/contact/").status_code, 200)
        self.assertEqual(self.client.post("/contact/", {}).status_code, 200)
        self.assertEqual(self.client.get("/payments/").status_code, 302)

    def test_network_and_mail_are_isolated(self):
        with self.assertRaisesRegex(AssertionError, "red de Python"):
            socket.getaddrinfo("example.invalid", 443)
        with socket.socket() as client:
            with self.assertRaisesRegex(AssertionError, "red de Python"):
                client.connect(("192.0.2.1", 443))
        mail.send_mail("Prueba", "Mensaje", "sender@example.invalid", ["recipient@example.invalid"])
        self.assertEqual(len(mail.outbox), 1)

class PostgreSQLTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        level = Level.objects.create(account_level="Sintético", min_balance=0, max_balance=1000, price=10)
        cls.user = get_user_model().objects.create_user(
            "Usuario", "Prueba", "user@example.invalid", level, "synthetic-password-123"
        )
        cls.user.is_active = True
        cls.user.save(update_fields=["is_active"])

    def test_authentication_with_synthetic_password(self):
        self.assertEqual(authenticate(email=self.user.email, password="synthetic-password-123"), self.user)
        self.assertIsNone(authenticate(email=self.user.email, password="incorrecta"))

    def test_migration_graph_and_payment_tables(self):
        migration = ("payments", "0003_stockplanpayment_forexplanpayment")
        executor = MigrationExecutor(connection)
        leaf, = executor.loader.graph.leaf_nodes("payments")
        self.assertIn(migration, executor.loader.graph.forwards_plan(leaf))
        self.assertIn(migration, executor.loader.applied_migrations)
        self.assertEqual(executor.migration_plan(executor.loader.graph.leaf_nodes()), [])
        with connection.cursor() as cursor:
            tables = connection.introspection.table_names(cursor)
            for model in (ForexPlanPayment, StockPlanPayment):
                with self.subTest(model=model):
                    self.assertIn(model._meta.db_table, tables)
                    constraints = connection.introspection.get_constraints(cursor, model._meta.db_table)
                    self.assertTrue(any(
                        item["foreign_key"] == ("users_user", "id") and item["columns"] == ["id_user_id"]
                        for item in constraints.values()
                    ))

    def test_payment_models_and_referential_integrity(self):
        values = {"created_date": date(2026, 1, 1), "expiration": date(2026, 2, 1),
                  "total": Decimal("15.25"), "status": "Pagar"}
        for model, extra in ((ForexPlanPayment, {"plan_type": "inicio"}), (StockPlanPayment, {})):
            with self.subTest(model=model):
                payment = model.objects.create(id_user=self.user, **values, **extra)
                payment.refresh_from_db()
                self.assertEqual(payment.total, values["total"])
                self.assertEqual(payment.id_user, self.user)
                with self.assertRaises(IntegrityError), transaction.atomic():
                    model.objects.create(id_user_id=-1, **values, **extra)
                    with connection.cursor() as cursor:
                        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


import json
import socket
from datetime import date
from decimal import Decimal
from unittest.mock import Mock, patch

import django
import psycopg
import stripe
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.core import mail
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import resolve, reverse
from urllib.parse import parse_qs

from applications.payments.checkout import start_checkout
from applications.payments.models import ForexPlanPayment, PaymentAttempt, StockPlanPayment
from applications.payments.stripe import STRIPE_API_VERSION
from applications.users.models import Level


class CompatibilityTests(SimpleTestCase):
    def test_versions_and_urls(self):
        self.assertEqual(django.get_version(), "6.1.3")
        self.assertEqual(psycopg.pq.__impl__, "binary")
        for name in ("home_app:home", "users_app:user_login", "payments_app:payments", "vps_app:panel_user"):
            with self.subTest(name=name):
                self.assertEqual(resolve(reverse(name)).view_name, name)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_preview_blocks_provider_routes(self):
        with override_settings(MIDDLEWARE=["fortuna_303.preview.LocalPreviewMiddleware", *settings.MIDDLEWARE]):
            self.assertEqual(self.client.get("/").status_code, 200)
            self.assertEqual(self.client.get("/payments/?token=synthetic").status_code, 403)
            self.assertEqual(self.client.post("/contact/").status_code, 403)

    def test_network_and_mail_are_isolated(self):
        with self.assertRaisesRegex(AssertionError, "red de Python"):
            socket.getaddrinfo("example.invalid", 443)
        with socket.socket() as client:
            with self.assertRaisesRegex(AssertionError, "red de Python"):
                client.connect(("192.0.2.1", 443))
        mail.send_mail("Prueba", "Mensaje", "sender@example.invalid", ["recipient@example.invalid"])
        self.assertEqual(len(mail.outbox), 1)

    def test_stripe_signature_exception_with_no_provider_call(self):
        with (
            patch.dict(settings.FORTUNA_SECRETS, {"STRIPE_ENDPOINT_SECRET": "synthetic-signature"}),
            patch.object(stripe.Webhook, "construct_event",
                         side_effect=stripe.SignatureVerificationError("synthetic", "synthetic")) as verify,
        ):
            response = self.client.post(reverse("payments_app:webhook_stripe"), data=b"{}",
                                        content_type="application/json", HTTP_STRIPE_SIGNATURE="synthetic")
        self.assertEqual(response.status_code, 400)
        verify.assert_called_once()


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

    def test_stripe_checkout_with_synthetic_http_responses(self):
        transport = Mock()
        transport.name = "synthetic"

        def http(method, url, headers, post_data, **kwargs):
            self.assertEqual(headers["Stripe-Version"], STRIPE_API_VERSION)
            self.assertEqual(STRIPE_API_VERSION, "2026-10-28.endive")
            if url.endswith("/v1/customers"):
                self.assertEqual(method, "post")
                data = {"object": "customer", "id": "cus_synthetic", "email": self.user.email, "livemode": False}
            else:
                attempt = PaymentAttempt.objects.get(user=self.user)
                data = {
                    "object": "checkout.session", "id": "cs_synthetic", "url": "https://checkout.stripe.com/synthetic",
                    "livemode": False, "mode": "payment", "amount_total": 123, "currency": "usd",
                    "metadata": {"payment_ref": attempt.reference}, "client_reference_id": attempt.reference,
                    "customer": "cus_synthetic", "status": "open", "payment_status": "unpaid",
                }
                if method == "post":
                    self.assertTrue(url.endswith("/v1/checkout/sessions"))
                    self.assertEqual(headers["Idempotency-Key"], attempt.reference)
                    params = parse_qs(post_data)
                    self.assertEqual(params["line_items[0][price_data][unit_amount]"], ["123"])
                    self.assertEqual(params["metadata[payment_ref]"], [attempt.reference])
                    self.assertEqual(params["customer"], ["cus_synthetic"])
                else:
                    self.assertEqual(method, "get")
                    self.assertTrue(url.endswith("/v1/checkout/sessions/cs_synthetic"))
            return json.dumps(data).encode(), 200, {}

        transport.request_with_retries.side_effect = http
        self.user.level.price = Decimal("1.23")
        self.user.level.save(update_fields=["price"])
        with (
            patch.object(stripe, "default_http_client", transport),
            patch.object(stripe, "api_key", "synthetic"),
            patch.object(stripe, "enable_telemetry", False),
        ):
            result = start_checkout(self.user.pk, "first-payment", "", None, "stripe")
            retry = start_checkout(self.user.pk, "first-payment", "", None, "stripe")
        self.assertEqual(result, ("open", "https://checkout.stripe.com/synthetic"))
        self.assertEqual(retry, result)
        self.assertEqual(transport.request_with_retries.call_count, 3)
        self.user.refresh_from_db()
        self.assertEqual(self.user.id_customer_stripe, "cus_synthetic")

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

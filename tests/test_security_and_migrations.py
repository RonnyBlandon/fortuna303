from datetime import date, datetime
import runpy
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.hashers import make_password
from django.core.exceptions import DisallowedHost
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, RequestFactory, SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse

from applications.payments.models import TraderPayment, VpsPayment
from applications.users.models import User, VerificationCode
from applications.vps.functions import decrypt_password
from applications.vps.models import AccountMt5, AccountOperation


class ProductionSecurityTests(SimpleTestCase):
    def test_production_accepts_only_canonical_domain_and_enforces_https(self):
        synthetic = dict.fromkeys(
            ("EMAIL", "PASS_EMAIL", "RECAPTCHA_PUBLIC_KEY", "RECAPTCHA_PRIVATE_KEY",
             "DB_NAME", "USER", "PASSWORD", "HOST", "PORT"), "synthetic",
        )
        synthetic["SECRET_KEY"] = "synthetic-value-for-production-configuration-test-only-17!"
        synthetic.update(FORTUNA_ENVIRONMENT="production", DB_NAME="fortuna_operativa", HOST="127.0.0.1", PORT="5432")
        with (
            patch.dict("os.environ", {"FORTUNA_SECRET_FILE": "fortuna-prod-synthetic.json"}, clear=True),
            patch("fortuna_303.settings.secrets.read_secrets", return_value=synthetic),
            patch("django.db.backends.signals.connection_created.connect"),
        ):
            prod = runpy.run_module("fortuna_303.settings.prod")
        self.assertEqual(prod["ALLOWED_HOSTS"], ["fortuna303.com"])
        self.assertIsNone(prod.get("SECURE_PROXY_SSL_HEADER"))
        self.assertTrue(prod["SESSION_COOKIE_SECURE"] and prod["CSRF_COOKIE_SECURE"])
        self.assertTrue(prod["SECURE_HSTS_INCLUDE_SUBDOMAINS"] and prod["SECURE_HSTS_PRELOAD"])
        with override_settings(
            ALLOWED_HOSTS=prod["ALLOWED_HOSTS"], SECURE_SSL_REDIRECT=prod["SECURE_SSL_REDIRECT"],
            SECURE_HSTS_SECONDS=prod["SECURE_HSTS_SECONDS"],
        ):
            self.assertEqual(RequestFactory().get("/", HTTP_HOST="fortuna303.com").get_host(), "fortuna303.com")
            with self.assertRaises(DisallowedHost):
                RequestFactory().get("/", HTTP_HOST="invalid.example").get_host()
            client = Client()
            self.assertEqual(client.get("/", secure=True, HTTP_HOST="invalid.example").status_code, 400)
            self.assertRedirects(client.get("/", HTTP_HOST="fortuna303.com"), "https://fortuna303.com/",
                                 status_code=301, fetch_redirect_response=False)
            self.assertEqual(client.get("/", secure=True, HTTP_HOST="fortuna303.com")["Strict-Transport-Security"],
                             f"max-age={prod['SECURE_HSTS_SECONDS']}")


class HistoricalSecurityMigrationTests(TransactionTestCase):
    def test_migrate_old_schema_preserving_users_passwords_trading_and_payments(self):
        old = [
            ("users", "0002_secure_payment_references"),
            ("vps", "0001_initial"),
            ("payments", "0004_secure_payment_references"),
        ]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        executor.migrate(old)
        old_apps = MigrationExecutor(connection).loader.project_state(old).apps
        key = Fernet.generate_key()
        historical_mt5 = repr(Fernet(key).encrypt(b"synthetic-legacy-mt5"))
        historical_password = make_password("Legacy synthetic password")
        try:
            level = old_apps.get_model("users", "Level").objects.create(
                account_level="0", min_balance=0, max_balance=1000, price=10,
            )
            user_model = old_apps.get_model("users", "User")
            user_values = {
                "name": "Histórica", "last_name": "Sintética", "password": historical_password,
                "subscriber": True, "due_payments": False, "level": level,
                "validation_code": "LEG123", "id_customer_stripe": "cus_synthetic_historical",
            }
            active = user_model.objects.create(email="Historical@Example.Invalid", is_active=True, **user_values)
            inactive = user_model.objects.create(email="inactive-history@example.invalid", is_active=False, **user_values)
            account = old_apps.get_model("vps", "AccountMt5").objects.create(
                login="123", server="Legacy-Demo", id_client_metaapi="synthetic-historical",
                status="0", reconnect=True, id_user=active, password=historical_mt5,
            )
            trade = old_apps.get_model("vps", "AccountOperation").objects.create(
                id_account_mt5=account, open_time=datetime(2026, 1, 1), close_time=datetime(2026, 1, 2),
                open_price=1, close_price="2", symbol="EURUSD", type="Compra", volume=1,
                commission=0, swap=0, profit=10,
            )
            start = date(2026, 1, 1)
            end = date(2026, 2, 1)
            management = old_apps.get_model("vps", "AccountManagement").objects.create(
                id_user=active, start_date=start, end_date=end, start_balance=100, end_balance=110,
            )
            payment_values = {
                "created_date": start, "expiration": end, "id_user": active, "status": "Pagado",
                "total": 10, "payment_method": "Stripe", "transaction_id": "synthetic-payment",
            }
            vps = old_apps.get_model("payments", "VpsPayment").objects.create(**payment_values)
            trader = old_apps.get_model("payments", "TraderPayment").objects.create(
                id_management=management, **payment_values,
            )
        finally:
            MigrationExecutor(connection).migrate(latest)

        restored = User.objects.get(pk=active.pk)
        self.assertEqual(restored.password, historical_password)
        self.assertTrue(restored.subscriber and restored.is_active)
        self.assertEqual(restored.level_id, level.pk)
        self.assertEqual(restored.id_customer_stripe, "cus_synthetic_historical")
        self.assertEqual(authenticate(email=active.email, password="Legacy synthetic password"), restored)
        self.assertFalse(User.objects.get(pk=inactive.pk).is_active)
        self.assertFalse(VerificationCode.objects.exists())
        client = Client()
        self.assertEqual(client.post(reverse("users_app:user_verification", args=[inactive.pk]), {
            "validation_code": "LEG123",
        }).status_code, 200)
        self.assertFalse(User.objects.get(pk=inactive.pk).is_active)

        migrated_account = AccountMt5.objects.get(pk=account.pk)
        self.assertEqual((migrated_account.id_user_id, migrated_account.password, migrated_account.status),
                         (active.pk, historical_mt5, "0"))
        with patch.dict(settings.FORTUNA_SECRETS, {"KEY_TO_ENCRYPT_AND_DECRYPT": key}):
            self.assertEqual(decrypt_password(migrated_account.password), "synthetic-legacy-mt5")
        self.assertEqual(AccountOperation.objects.get(pk=trade.pk).id_account_mt5_id, account.pk)
        self.assertEqual(VpsPayment.objects.get(pk=vps.pk).transaction_id, "synthetic-payment")
        self.assertEqual(TraderPayment.objects.get(pk=trader.pk).id_management_id, management.pk)
        call_command("makemigrations", check=True, dry_run=True, interactive=False, verbosity=1)

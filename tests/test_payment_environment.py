import os
import runpy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from applications.payments.checkout import ENVIRONMENT_REVIEW, pending_status_url, record_result, start_checkout
from applications.payments.environment import PaymentEnvironment
from applications.payments.models import ForexPlanPayment, PaymentAttempt, VpsPayment
from applications.payments.paypal import PayPalOrders
from applications.payments.products import operational_subscription, pending_payments
from applications.payments.protocol import InvalidPayment
from applications.payments.recovery import recover_attempt
from applications.payments.tests import INVOICE, TEST_SECRETS, make_attempt, make_user, oauth, paypal_order, post_paypal, response
from applications.users.models import Level, User
from applications.users.tests import NEW_PASSWORD
from applications.vps.metaapi import provision_mt5
from applications.vps.models import AccountMt5, Mt5Action
from fortuna_303.settings.production_database import verify_production_connection
from scripts_de_fortuna303.bootstrap import run_job
from scripts_de_fortuna303.funtions_payment import add_renewals


PRODUCTION = {
    "FORTUNA_ENVIRONMENT": "production",
    "SECRET_KEY": "synthetic-prod-check-only-09WLYzRth3NDnGt8KXFS6T2prQ",
    "EMAIL": "sender@example.invalid", "PASS_EMAIL": "synthetic-mail",
    "RECAPTCHA_PUBLIC_KEY": "synthetic-site", "RECAPTCHA_PRIVATE_KEY": "synthetic-captcha",
    "DB_NAME": "fortuna_operativa", "HOST": "127.0.0.1", "PORT": "5432",
    "USER": "fortuna_synthetic", "PASSWORD": "synthetic-db",
}
LIVE = {"PAYMENT_ENVIRONMENT": "live", "PAYMENTS_LIVE_MODE": True, "MANUAL_SANDBOX": False}
SANDBOX = {"PAYMENT_ENVIRONMENT": "sandbox", "PAYMENTS_LIVE_MODE": False, "MANUAL_SANDBOX": True}
BUYER_EMAIL = "comprador-ka1@example.invalid"


def attempt_url(name, attempt):
    return reverse(f"payments_app:{name}", args=[attempt.pk])


def load_production(values=PRODUCTION, *, variables=None):
    environment = {"FORTUNA_SECRET_FILE": "fortuna-prod-synthetic.json"} if variables is None else variables
    with (
        patch.dict(os.environ, environment, clear=True),
        patch("fortuna_303.settings.secrets.read_secrets", return_value=values),
        patch("django.db.backends.signals.connection_created.connect"),
    ):
        return runpy.run_module("fortuna_303.settings.prod")


class ProductionIsolationTests(SimpleTestCase):
    def test_prod_rejects_fortuna_local_before_a_connection(self):
        with self.assertRaises(ImproperlyConfigured):
            load_production({**PRODUCTION, "DB_NAME": "fortuna_local"})

    def test_prod_rejects_historical_test_maintenance_and_katyshop_databases(self):
        for name in (
            "fortuna303_migracion", "test_fortuna303", "postgres", "template0", "template1",
            "katyshop303_local", "katyshop303_migracion", "test_katyshop303",
        ):
            with self.subTest(database=name), self.assertRaises(ImproperlyConfigured):
                load_production({**PRODUCTION, "DB_NAME": name})

    def test_prod_requires_an_explicit_private_file_and_rejects_the_local_file(self):
        for variables in ({}, {"FORTUNA_SECRET_FILE": "secret.json"}):
            with self.subTest(variables=variables), self.assertRaises(ImproperlyConfigured):
                load_production(variables=variables)

    def test_prod_requires_a_positive_declaration_and_rejects_incompatible_paypal_mode(self):
        for changes in (
            {"FORTUNA_ENVIRONMENT": "development"}, {"FORTUNA_ENVIRONMENT": None},
            {"PAYMENTS_LIVE_MODE": False}, {"MANUAL_SANDBOX": True},
            {"PAYPAL_LIVE_CLIENT_ID": "synthetic-same", "PAYPAL_SANDBOX_CLIENT_ID": "synthetic-same"},
        ):
            with self.subTest(keys=list(changes)), self.assertRaises(ImproperlyConfigured):
                load_production({**PRODUCTION, **changes})

    def test_live_paypal_reads_explicit_production_names(self):
        config = load_production({**PRODUCTION, **{
            "PAYPAL_LIVE_CLIENT_ID": "synthetic-live-client",
            "PAYPAL_LIVE_CLIENT_SECRET": "synthetic-live-secret",
            "PAYPAL_LIVE_MERCHANT_ID": "LVEABCDE23456",
            "PAYPAL_SANDBOX_CLIENT_ID": "synthetic-sandbox-client",
            "PAYPAL_SANDBOX_CLIENT_SECRET": "synthetic-sandbox-secret",
            "PAYPAL_SANDBOX_MERCHANT_ID": "SYNTHETC23456",
        }})["FORTUNA_SECRETS"]
        with override_settings(**LIVE, FORTUNA_SECRETS=config), patch(
            "requests.Session.request", return_value=oauth()
        ) as api:
            with PayPalOrders() as paypal:
                self.assertEqual(paypal.merchant, "LVEABCDE23456")
                paypal.authenticate()
            self.assertEqual(api.call_args.args[1], "https://api-m.paypal.com/v1/oauth2/token")
            self.assertEqual(api.call_args.kwargs["auth"], ("synthetic-live-client", "synthetic-live-secret"))

    def test_prod_refuses_dsn_multiple_hosts_and_effective_libpq_overrides(self):
        for changes in (
            {"DB_NAME": "dbname=fortuna_local"}, {"HOST": "127.0.0.1,other.invalid"},
            {"HOST": "postgresql://invalid.example/fortuna_local"}, {"PORT": "5432,5433"},
            {"USER": "role user=other"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ImproperlyConfigured):
                load_production({**PRODUCTION, **changes})
        for key in ("PGHOSTADDR", "PGSERVICE", "PGOPTIONS", "PGPORT", "PGDATABASE"):
            with self.subTest(variable=key), self.assertRaises(ImproperlyConfigured):
                load_production(variables={"FORTUNA_SECRET_FILE": "prod-synthetic.json", key: "synthetic"})

    def test_prod_accepts_a_declared_loopback_server_without_connecting(self):
        with patch("psycopg.connect", side_effect=AssertionError("Solo configuración sintética")) as provider:
            profile = load_production()
        provider.assert_not_called()
        self.assertEqual(profile["PRODUCTION_DATABASE_IDENTITY"], ("fortuna_operativa", "127.0.0.1", "5432", "fortuna_synthetic"))
        self.assertEqual(profile["PAYMENT_ENVIRONMENT"], "live")
        self.assertIs(profile["PAYMENTS_LIVE_MODE"], True)

    @override_settings(PRODUCTION_DATABASE_IDENTITY=("fortuna_operativa", "127.0.0.1", "5432", "fortuna_synthetic"))
    def test_production_connection_verifies_driver_and_server_identity(self):
        identity = ("fortuna_operativa", "127.0.0.1", 5432, "fortuna_synthetic", "fortuna_synthetic", False)
        for changed, valid in (({}, True), ({"database": "fortuna_local"}, False),
                               ({"role": "other"}, False), ({"server": "127.0.0.2"}, False),
                               ({"standby": True}, False), ({"driver_host": "remote.invalid"}, False)):
            with self.subTest(changed=changed):
                db = MagicMock(alias="default", vendor="postgresql")
                db.connection.info = SimpleNamespace(
                    dbname=identity[0], host=changed.get("driver_host", identity[1]),
                    hostaddr=identity[1], port=identity[2], user=identity[3],
                )
                row = dict(zip(("database", "server", "port", "role", "session", "standby"), identity))
                row.update(changed)
                db.cursor.return_value.__enter__.return_value.fetchone.return_value = tuple(row[key] for key in (
                    "database", "server", "port", "role", "session", "standby",
                ))
                if valid:
                    verify_production_connection(None, db)
                    db.close.assert_not_called()
                else:
                    with self.assertRaises(ImproperlyConfigured):
                        verify_production_connection(None, db)
                    db.close.assert_called_once()
                if "driver_host" in changed:
                    db.cursor.assert_not_called()

    @override_settings(SETTINGS_MODULE="fortuna_303.settings.development")
    def test_jobs_refuse_alternative_settings_before_loading_the_job(self):
        with (
            patch.dict(os.environ, {"DJANGO_SETTINGS_MODULE": "fortuna_303.settings.development"}),
            patch("scripts_de_fortuna303.bootstrap.importlib.import_module") as load,
        ):
            self.assertEqual(run_job("synthetic_job", "run"), 2)
        load.assert_not_called()


@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class HistoricalPaymentIsolationTests(TestCase):
    def test_open_historical_paypal_attempt_cannot_query_the_provider(self):
        buyer = make_user("ka1-historical")
        attempt = PaymentAttempt.objects.create(
            user=buyer, service="first-payment", provider="paypal", provider_order="ORDERHISTORICA",
            amount=Decimal("20.00"), description="Intento sintético previo al aislamiento",
        )
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt))]) as provider:
            self.assertEqual(recover_attempt(attempt), ENVIRONMENT_REVIEW)
            self.assertEqual(start_checkout(buyer.pk, "first-payment", "", None), ("open", pending_status_url(attempt)))
        provider.assert_not_called()
        attempt.refresh_from_db()
        self.assertEqual((attempt.status, attempt.provider_order), ("open", "ORDERHISTORICA"))
        self.assertIsNone(attempt.recovery_checked_at)
        self.assertEqual(attempt.environment, PaymentEnvironment.UNKNOWN)

    def test_marked_unknown_attempt_is_visible_to_owner_and_admin_without_remote_access(self):
        buyer = make_user("ka1-read-only")
        attempt = make_attempt(buyer, "paypal")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(environment=PaymentEnvironment.UNKNOWN)
        self.client.force_login(buyer)
        with patch("requests.Session.request") as provider:
            page = self.client.get(pending_status_url(attempt))
            self.assertContains(page, "Desconocido")
            self.assertContains(page, "requiere revisión")
            self.assertNotContains(page, "payment-reconciliation")
            for name in ("payment_resume", "payment_cancel", "payment_status", "paypal_finalize"):
                self.client.post(attempt_url(name, attempt))
            staff = make_user("ka1-operator")
            User.objects.filter(pk=staff.pk).update(is_staff=True, is_superuser=True)
            staff.refresh_from_db()
            self.client.force_login(staff)
            admin = reverse("admin:payments_paymentattempt_changelist")
            self.assertContains(self.client.get(admin, {"financial_review": "required"}), attempt.reference)
            self.assertContains(self.client.post(admin, {
                "action": "reconcile_with_provider", "_selected_action": str(attempt.pk),
                "reconcile": "1", "original_id": "OTHERORDER",
            }, follow=True), "requiere revisión local")
        provider.assert_not_called()
        self.assertFalse(VpsPayment.objects.exists())

    def test_cross_environment_capture_recovery_and_webhook_are_rejected_locally(self):
        for source, target in ((PaymentEnvironment.SANDBOX, LIVE), (PaymentEnvironment.LIVE, SANDBOX)):
            with self.subTest(source=source):
                buyer = make_user(f"ka1-{source}")
                attempt = make_attempt(buyer, "paypal", suffix=source)
                PaymentAttempt.objects.filter(pk=attempt.pk).update(
                    environment=source, return_cycles=3, return_outcome="resume_checkout",
                )
                attempt.refresh_from_db()
                if source == PaymentEnvironment.LIVE:
                    buyer.email = BUYER_EMAIL
                    buyer.sandbox_buyer = True
                    buyer.save(update_fields=["email", "sandbox_buyer"])
                    target = {**target, "SANDBOX_BUYER_EMAILS": frozenset({BUYER_EMAIL})}
                self.client.force_login(buyer)
                with override_settings(**target), patch("requests.Session.request") as provider:
                    with PayPalOrders() as paypal:
                        for operation in (paypal.create_order, paypal.order, paypal.capture):
                            with self.assertRaises(InvalidPayment):
                                operation(attempt)
                    with self.assertRaises(InvalidPayment):
                        record_result(attempt, "paid", "OTHER_CAPTURE")
                    for name in ("payment_resume", "payment_status", "paypal_finalize", "payment_cancel"):
                        self.client.post(attempt_url(name, attempt), {"manual": "1"})
                    self.assertEqual(recover_attempt(attempt, attempt.provider_order), ENVIRONMENT_REVIEW)
                    self.assertEqual(post_paypal(Client(), attempt).status_code, 400)
                    provider.assert_not_called()
                attempt.refresh_from_db()
                self.assertEqual((attempt.status, attempt.return_cycles, attempt.environment), ("open", 3, source))
                self.assertIsNone(attempt.recovery_checked_at)
        self.assertFalse(VpsPayment.objects.exists())

    def test_simulated_checkout_and_invoice_keep_non_live_provenance(self):
        buyer = make_user("ka1-simulated")
        attempt = make_attempt(buyer, "paypal")
        self.assertEqual(attempt.environment, PaymentEnvironment.SIMULATED)
        self.assertEqual(record_result(attempt, "paid", "CAPTURE_SIMULATION"), "paid")
        self.assertEqual(record_result(attempt, "paid", "CAPTURE_SIMULATION"), "paid")
        invoice = VpsPayment.objects.get(id_user=buyer)
        self.assertEqual(invoice.transaction_environment, PaymentEnvironment.SIMULATED)
        self.assertEqual(VpsPayment.objects.count(), 1)

    @override_settings(**LIVE)
    def test_sandbox_data_cannot_activate_real_services_or_mask_live_debt(self):
        buyer = make_user("ka1-copied")
        buyer.subscriber = True
        buyer.save(update_fields=["subscriber"])
        VpsPayment.objects.create(id_user=buyer, **{
            **INVOICE, "status": "Pagado", "payment_method": "Paypal", "transaction_id": "CAPTURE_SANDBOX",
            "transaction_environment": PaymentEnvironment.SANDBOX,
        })
        self.assertFalse(operational_subscription(buyer))
        request = SimpleNamespace(user=buyer)
        with (
            patch("applications.vps.metaapi.create_server_mt5") as metaapi,
            patch("applications.vps.metaapi.configure_copyfactory") as factory,
            patch("scripts_de_fortuna303.funtions_payment.bill_notice") as notify,
        ):
            self.assertFalse(provision_mt5(buyer, "123", "synthetic", "synthetic.invalid", request))
            add_renewals(buyer.pk, VpsPayment, date(2027, 1, 1))
        for operation in (metaapi, factory, notify):
            operation.assert_not_called()
        self.assertFalse(Mt5Action.objects.exists())
        self.assertFalse(AccountMt5.objects.exists())
        self.assertEqual(VpsPayment.objects.count(), 1)
        pending = VpsPayment.objects.create(id_user=buyer, **INVOICE)
        self.assertTrue(pending_payments(VpsPayment, buyer).filter(pk=pending.pk).exists())
        VpsPayment.objects.filter(transaction_id="CAPTURE_SANDBOX").update(
            transaction_id="CAPTURE_LIVE_FIXTURE", transaction_environment=PaymentEnvironment.LIVE,
        )
        self.assertTrue(operational_subscription(buyer))
        self.assertFalse(pending_payments(VpsPayment, buyer).filter(pk=pending.pk).exists())


@override_settings(**SANDBOX, SANDBOX_BUYER_EMAILS=frozenset({BUYER_EMAIL}), FORTUNA_SECRETS=TEST_SECRETS,
                   RECAPTCHA_LOCAL_FALLBACK=True)
class ManualSandboxIsolationTests(TestCase):
    def test_allowlist_does_not_enable_historical_users_or_their_invoices(self):
        buyer = make_user("ka1-existing")
        buyer.email = BUYER_EMAIL
        buyer.save(update_fields=["email"])
        invoice = VpsPayment.objects.create(id_user=buyer, **INVOICE)
        self.client.force_login(buyer)
        with patch("requests.Session.request") as provider:
            for service, target in (("stock-plan", None), ("renewal-vps", invoice.pk)):
                with self.assertRaises(InvalidPayment):
                    start_checkout(buyer.pk, service, "", target)
            self.client.post(reverse("payments_app:checkout_session"), {
                "type": "stock-plan", "terms-and-conditions": "True", "sandbox_buyer": True, "environment": "live",
            })
        provider.assert_not_called()
        self.assertFalse(PaymentAttempt.objects.exists())
        self.assertFalse(User.objects.get(pk=buyer.pk).sandbox_buyer)

    def test_sandbox_order_for_an_ineligible_buyer_cannot_be_reconciled(self):
        buyer = make_user("ka1-old-sandbox")
        attempt = PaymentAttempt.objects.create(
            user=buyer, provider="paypal", environment=PaymentEnvironment.SANDBOX,
            service="first-payment", provider_order="ORDERKA1UNAUTHORIZED",
            amount=Decimal("20.00"), description="Copia sintética",
        )
        with patch("requests.Session.request") as provider:
            self.assertEqual(recover_attempt(attempt), ENVIRONMENT_REVIEW)
            self.assertEqual(post_paypal(Client(), attempt).status_code, 400)
        provider.assert_not_called()
        self.assertFalse(buyer.sandbox_buyer)

    @override_settings(FORTUNA_SECRETS={**TEST_SECRETS, "PAYPAL_WEBHOOK_ID": ""})
    def test_synthetic_registration_and_independent_checkout_use_only_sandbox_endpoints(self):
        Level.objects.create(account_level="0", min_balance=0, max_balance=100, price=20)
        result = self.client.post(reverse("users_app:user_register"), {
            "name": "Prueba", "last_name": "Sandbox", "email": BUYER_EMAIL,
            "password1": NEW_PASSWORD, "password2": NEW_PASSWORD, "captcha": "on", "sandbox_buyer": "",
        })
        self.assertEqual(result.status_code, 302)
        buyer = User.objects.get(email=BUYER_EMAIL)
        self.assertTrue(buyer.sandbox_buyer)
        User.objects.filter(pk=buyer.pk).update(is_active=True)

        def provider(method, url, **kwargs):
            self.assertTrue(url.startswith("https://api-m.sandbox.paypal.com/"))
            if url.endswith("/token"):
                return oauth()
            attempt = PaymentAttempt.objects.get(user=buyer, status="open", provider_order__isnull=True)
            order = paypal_order(attempt, "CREATED")
            order["id"] = "ORDERSANDBOXKA1" + attempt.pk.hex
            return response(order, 201)

        with patch("requests.Session.request", side_effect=provider) as api:
            for service in ("first-payment", "stock-plan"):
                state, link = start_checkout(buyer.pk, service, "", None)
                self.assertEqual((state, link), ("open", "https://www.sandbox.paypal.com/checkoutnow"))
            first = PaymentAttempt.objects.get(user=buyer, service="first-payment")
            self.assertEqual(start_checkout(buyer.pk, "first-payment", "", None), ("open", pending_status_url(first)))
        self.assertEqual(api.call_count, 4)
        self.assertEqual(set(PaymentAttempt.objects.values_list("environment", flat=True)), {PaymentEnvironment.SANDBOX})
        self.assertEqual(set(PaymentAttempt.objects.values_list("provider_customer", flat=True)), {"SYNTHETC23456"})
        with override_settings(**LIVE), patch("requests.Session.request") as api:
            with self.assertRaises(InvalidPayment):
                start_checkout(buyer.pk, "forex-plan", "inicio", None)
        api.assert_not_called()

    def test_sandbox_renewal_stamps_transaction_only_after_authentic_capture(self):
        buyer = make_user("ka1-renewal")
        buyer.email = BUYER_EMAIL
        buyer.sandbox_buyer = True
        buyer.save(update_fields=["email", "sandbox_buyer"])
        invoice = VpsPayment.objects.create(id_user=buyer, **INVOICE)
        self.assertEqual(invoice.transaction_environment, PaymentEnvironment.UNKNOWN)
        attempt = make_attempt(buyer, "paypal", "renewal-vps", invoice.pk)
        self.client.force_login(buyer)
        account = AccountMt5.objects.create(id_user=buyer, status="0", reconnect=False)
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(attempt)), response({}, 201),
            response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]) as transport:
            self.assertContains(self.client.get(attempt_url("payment_status", attempt)), "Sandbox")
            transport.assert_not_called()
            paid = self.client.post(attempt_url("payment_status", attempt), HTTP_ACCEPT="application/json").json()
            self.assertEqual(paid["outcome"], "paid")
        invoice.refresh_from_db()
        account.refresh_from_db()
        self.assertEqual((invoice.status, invoice.total, invoice.transaction_environment),
                         ("Pagado", INVOICE["total"], PaymentEnvironment.SANDBOX))
        self.assertFalse(account.reconnect)
        self.assertTrue(all(call.args[1].startswith("https://api-m.sandbox.paypal.com/") for call in transport.call_args_list))


class EnvironmentMigrationTests(TransactionTestCase):
    def test_open_paypal_and_paid_stripe_survive_migration_with_unknown_environment(self):
        runner = MigrationExecutor(connection)
        latest = runner.loader.graph.leaf_nodes()
        previous_names = {"payments": "0009_paypal_capture_tracking", "users": "0003_verification_code"}
        previous = [(app, previous_names.get(app, name)) for app, name in latest]
        runner.migrate(previous)
        try:
            historical_apps = MigrationExecutor(connection).loader.project_state(previous).apps
            user = make_user("ka1-migration", historical_apps)
            attempt = historical_apps.get_model("payments", "PaymentAttempt").objects.create(
                user=user, provider="paypal", service="first-payment", amount=Decimal("20.00"),
                description="Abierto sintético", return_cycles=1, provider_order="ORDERKA1OLD",
            )
            model = historical_apps.get_model("payments", "VpsPayment")
            invoice = model.objects.create(id_user=user, **{
                **INVOICE, "status": "Pagado", "payment_method": "Stripe", "transaction_id": "pi_ka1historico",
            })
            before = model.objects.filter(pk=invoice.pk).values().get()
        finally:
            MigrationExecutor(connection).migrate(latest)
        self.assertFalse(User.objects.get(pk=user.pk).sandbox_buyer)
        migrated = PaymentAttempt.objects.get(pk=attempt.pk)
        self.assertEqual((migrated.environment, migrated.status, migrated.return_cycles, migrated.provider_order),
                         (PaymentEnvironment.UNKNOWN, "open", 1, attempt.provider_order))
        self.assertTrue(migrated.financial_review)
        self.assertEqual(VpsPayment.objects.filter(pk=invoice.pk).values().get(),
                         {**before, "transaction_environment": PaymentEnvironment.UNKNOWN})

from asyncio import run
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.core.management import CommandError, call_command
from django.db import connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import resolve, reverse

from applications.payments.models import ForexPlanPayment, PaymentAttempt, StockPlanPayment, TraderPayment, VpsPayment
from applications.payments.products import operational_subscription
from applications.payments.tests import INVOICE, make_user
from applications.vps.forms import CreateAccountMt5Form
from applications.vps.functions import trading_history
from applications.vps.metaapi import delete_server_mt5, metaapi_client, remote_account_absent
from applications.vps.models import ARCHIVED, AccountManagement, AccountMt5, AccountOperation, Mt5Action
from applications.vps.service_environment import account_remote_allowed
from fortuna_303.manual import ManualSandboxMiddleware
from scripts_de_fortuna303.funtions_panel_user import history_and_profit
from scripts_de_fortuna303.funtions_payment import run_friday, run_twice_daily


EMAIL = "comprador-ka2@example.invalid"
OTHER = "otro-ka2@example.invalid"
SANDBOX = {
    "PAYMENT_ENVIRONMENT": "sandbox", "PAYMENTS_LIVE_MODE": False, "MANUAL_SANDBOX": True,
    "SANDBOX_BUYER_EMAILS": frozenset({EMAIL, OTHER}), "TRADING_BACKEND": "simulated",
    "SANDBOX_BALANCE": Decimal("70"), "WEEKLY_TRADING_CLOSE": "15:00",
}
OFFLINE = {**SANDBOX, "PAYMENT_ENVIRONMENT": "simulated", "SIMULATED_PAYPAL": True}
LIVE = {
    "MANUAL_SANDBOX": False, "PAYMENT_ENVIRONMENT": "live", "PAYMENTS_LIVE_MODE": True,
    "TRADING_BACKEND": "live", "SIMULATED_PAYPAL": False,
}
DEMO = {"login": "303101", "server": "Fortuna-Demo", "password": "fortuna-demo"}
START = datetime.fromisoformat("2026-12-06T22:30:00-06:00")


def sandbox_user(email=EMAIL):
    user = make_user(email.split("@")[0])
    user.sandbox_buyer = True
    user.save(update_fields=["sandbox_buyer"])
    return user


def paid_vps(user, environment="simulated"):
    user.subscriber = True
    user.save(update_fields=["subscriber"])
    return VpsPayment.objects.save_payment_vps(
        id_user=user, total=Decimal("29"), payment_method="paypal",
        transaction_id=f"synthetic-{environment}-{user.pk}", environment=environment,
    )


def service_url(name, *args):
    return reverse("vps_app:" + name, args=args)


def pay(client, service="first-payment", *, target=None):
    fields = {"type": service, "terms-and-conditions": "True"}
    if target is not None:
        fields["id-payment"] = target
    approval = client.post(reverse("payments_app:checkout_session"), fields)
    returned = client.post(approval.url, {"decision": "approve"})
    result = client.post(returned.url.split("?")[0], {"token": returned.url.split("=")[-1]}, HTTP_ACCEPT="application/json")
    return result


@override_settings(**SANDBOX)
class SandboxAvailabilityTests(TestCase):
    def setUp(self):
        self.user = make_user("f08ka2")
        self.user.email = EMAIL
        self.user.sandbox_buyer = True
        self.user.subscriber = True
        self.user.save(update_fields=["email", "sandbox_buyer", "subscriber"])
        VpsPayment.objects.save_payment_vps(
            id_user=self.user, total=Decimal("29"), payment_method="paypal",
            transaction_id="synthetic-ka2", environment="sandbox",
        )

    @override_settings(ALLOWED_HOSTS=["localhost"])
    def test_middleware_allows_existing_service_routes(self):
        for route, args in (("add_account_mt5", []), ("delete_account_mt5", [1]),
                            ("reconnect_account_mt5_by_id", [1]), ("unsubscribe", [])):
            with self.subTest(route=route):
                request = RequestFactory().post(reverse(f"vps_app:{route}", args=args))
                request.resolver_match = resolve(request.path)
                request.user = self.user
                sentinel = object()
                with patch("fortuna_303.manual.ensure_manual_database"):
                    middleware = ManualSandboxMiddleware(lambda request: sentinel)
                request.META["HTTP_HOST"] = "localhost"
                process_view = getattr(middleware, "process_view", lambda *args: None)
                self.assertIsNone(process_view(request, request.resolver_match.func, (), {}))
                self.assertIs(middleware(request), sentinel)

    def test_credited_sandbox_subscription_is_operational(self):
        self.assertTrue(operational_subscription(self.user))

    def test_panel_displays_service_actions(self):
        html = render_to_string("vps/panel-user.html", {
            "user": self.user, "manual_sandbox": True, "can_operate_mt5": True, "can_unsubscribe": True,
            "form_mt5": CreateAccountMt5Form(),
        })
        self.assertIn("Vincular cuenta", html)
        self.assertIn("Solicitar baja", html)

    def test_trading_dependencies_have_local_adapters(self):
        history = trading_history()
        self.assertIsInstance(history, list)
        self.assertIsNotNone(metaapi_client().metatrader_account_api)

    def test_subscription_requires_matching_provenance_and_an_authorized_buyer(self):
        for incompatible in ("unknown", "live", "simulated"):
            with self.subTest(environment=incompatible):
                VpsPayment.objects.filter(id_user=self.user).update(transaction_environment=incompatible)
                self.assertFalse(operational_subscription(self.user))
        VpsPayment.objects.filter(id_user=self.user).update(transaction_environment="sandbox")
        with override_settings(SANDBOX_BUYER_EMAILS=set()):
            self.assertFalse(operational_subscription(self.user))
        with override_settings(**LIVE):
            self.assertFalse(operational_subscription(self.user))


@override_settings(**OFFLINE, SANDBOX_NOW=START)
class SandboxLifecycleTests(TransactionTestCase):
    def setUp(self):
        self.buyer = sandbox_user()
        self.client.force_login(self.buyer)

    def link(self, fields=DEMO):
        self.assertEqual(self.client.post(service_url("add_account_mt5"), fields).status_code, 302)
        return AccountMt5.objects.filter(id_user=self.buyer, status="1").first()

    def test_purchase_history_renewal_disconnect_reconnect_archive_cancel_and_repurchase(self):
        with patch("requests.Session.request", side_effect=AssertionError("network")) as api:
            result = pay(self.client)
            self.assertEqual(result.json()["outcome"], "paid")
            api.assert_not_called()
        initial = VpsPayment.objects.get(id_user=self.buyer)
        self.assertEqual((initial.transaction_environment, initial.created_date), ("simulated", START.date()))
        self.assertContains(self.client.get(result.json()["url"]), "Factura pagada")
        account = self.link()
        self.assertEqual((account.login, account.status), (DEMO["login"], "1"))
        created = account.id_client_metaapi
        self.assertTrue(account_remote_allowed(account))
        self.assertTrue(Mt5Action.objects.get(remote_id=created).simulated_resource["subscriber"])

        self.assertEqual(history_and_profit(buyer_id=self.buyer.pk), 0)
        self.assertEqual(AccountOperation.objects.get(id_account_mt5=account).symbol, "EURUSD")
        self.assertEqual(AccountManagement.objects.get(source_account=account).net_profit, Decimal("48"))
        with override_settings(SANDBOX_NOW=datetime.fromisoformat("2026-12-11T16:00:00-06:00")):
            self.assertEqual(history_and_profit(buyer_id=self.buyer.pk), 0)
            self.assertEqual(run_friday(buyer_id=self.buyer.pk), 0)
            self.assertEqual(run_friday(buyer_id=self.buyer.pk), 0)
        management_due = TraderPayment.objects.get(id_user=self.buyer)
        self.assertEqual(management_due.total, Decimal("24"))
        self.assertEqual(pay(self.client, "renewal-trader", target=management_due.pk).json()["outcome"], "paid")

        with override_settings(SANDBOX_NOW=datetime.fromisoformat("2027-01-06T16:00:00-06:00")):
            self.assertEqual(run_twice_daily(buyer_id=self.buyer.pk), 0)
            account.refresh_from_db()
            self.assertEqual(account.status, "1")
        with override_settings(SANDBOX_NOW=datetime.fromisoformat("2027-01-11T14:00:00-06:00")):
            self.assertEqual(run_twice_daily(buyer_id=self.buyer.pk), 0)
            account.refresh_from_db()
            self.assertEqual(account.status, "1")
        with override_settings(SANDBOX_NOW=datetime.fromisoformat("2027-01-12T14:00:00-06:00")):
            self.assertEqual(run_twice_daily(buyer_id=self.buyer.pk), 0)
            self.assertEqual(run_twice_daily(buyer_id=self.buyer.pk), 0)
            account.refresh_from_db()
            self.assertEqual((account.status, account.reconnect), ("0", False))
            self.assertTrue(run(remote_account_absent(created)))
            due = VpsPayment.objects.get(id_user=self.buyer, status="Pagar")
            self.assertEqual(pay(self.client, "renewal-vps", target=due.pk).json()["outcome"], "paid")
            account.refresh_from_db()
            self.assertTrue(account.reconnect)
            self.assertEqual(self.client.post(service_url("reconnect_account_mt5_by_id", account.pk)).status_code, 302)
            account.refresh_from_db()
            self.assertEqual(account.status, "1")
            self.assertNotEqual(account.id_client_metaapi, created)
            self.assertEqual(self.client.post(service_url("delete_account_mt5", account.pk)).status_code, 302)
            account.refresh_from_db()
            self.assertEqual(account.status, "1")

        with override_settings(SANDBOX_NOW=datetime.fromisoformat("2027-01-16T16:00:00-06:00")):
            self.assertEqual(self.client.post(service_url("delete_account_mt5", account.pk)).status_code, 302)
            account.refresh_from_db()
            self.assertEqual(account.status, ARCHIVED)
            self.assertTrue(AccountOperation.objects.filter(id_account_mt5=account).exists())
            self.assertEqual(self.client.post(service_url("unsubscribe")).status_code, 302)
            self.buyer.refresh_from_db()
            self.assertFalse(self.buyer.subscriber)
            self.assertEqual(pay(self.client).json()["outcome"], "paid")
            self.buyer.refresh_from_db()
            self.assertTrue(self.buyer.subscriber)

    def test_copy_failure_replays_same_action_and_removal_failure_is_recoverable(self):
        paid_vps(self.buyer)
        with override_settings(SANDBOX_TRADING_FAULT="copy"):
            self.assertIsNone(self.link())
        action = Mt5Action.objects.get(user=self.buyer)
        self.assertIsNone(action.finished_at)
        self.assertIsNone(action.simulated_resource["subscriber"])
        account = self.link()
        action.refresh_from_db()
        self.assertEqual(action.remote_id, account.id_client_metaapi)
        self.assertIsNotNone(action.finished_at)
        self.assertEqual(Mt5Action.objects.count(), 1)
        with override_settings(SANDBOX_TRADING_FAULT="remove"):
            self.client.post(service_url("unsubscribe"))
            self.buyer.refresh_from_db()
            self.assertTrue(self.buyer.subscriber)
        self.client.post(service_url("unsubscribe"))
        self.buyer.refresh_from_db()
        self.assertFalse(self.buyer.subscriber)
        self.assertTrue(run(remote_account_absent(account.id_client_metaapi)))

    def test_cancel_after_vps_suspension_clears_cancelled_debt_and_allows_new_link(self):
        paid_vps(self.buyer)
        account = self.link()
        with override_settings(SANDBOX_NOW=datetime.fromisoformat("2027-02-12T16:00:00-06:00")):
            self.assertEqual(run_twice_daily(buyer_id=self.buyer.pk), 0)
            self.buyer.refresh_from_db()
            self.assertTrue(self.buyer.due_payments)
            self.assertEqual(self.client.post(service_url("unsubscribe")).status_code, 302)
            self.buyer.refresh_from_db()
            account.refresh_from_db()
            self.assertEqual((self.buyer.due_payments, account.status), (False, ARCHIVED))
            self.assertEqual(VpsPayment.objects.filter(id_user=self.buyer, status="Cancelado").count(), 1)
            self.assertEqual(pay(self.client).json()["outcome"], "paid")
            self.assertNotEqual(self.link().pk, account.pk)

    def test_balance_credentials_connection_and_history_errors_preserve_business_state(self):
        paid_vps(self.buyer)
        self.assertIsNone(self.link({**DEMO, "server": "External-Live"}))
        self.assertFalse(Mt5Action.objects.exists())
        with override_settings(SANDBOX_BALANCE=101):
            self.assertIsNone(self.link())
        with override_settings(SANDBOX_TRADING_FAULT="connection"):
            self.assertIsNone(self.link())
        account = self.link()
        self.assertEqual(Mt5Action.objects.filter(user=self.buyer).count(), 1)
        with override_settings(SANDBOX_TRADING_FAULT="history"):
            self.assertEqual(history_and_profit(buyer_id=self.buyer.pk), 1)
        self.assertFalse(AccountOperation.objects.exists())
        self.assertEqual(history_and_profit(buyer_id=self.buyer.pk), 0)
        self.assertEqual(AccountOperation.objects.filter(id_account_mt5=account).count(), 1)

    def test_offline_order_requires_owner_csrf_and_post_and_cannot_be_credited_twice(self):
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.buyer)
        self.client.get(reverse("payments_app:payment_form", args=["first-payment"]))
        csrf = self.client.cookies["csrftoken"].value
        headers = {"HTTP_X_CSRFTOKEN": csrf}
        started = self.client.post(reverse("payments_app:checkout_session"), {
            "type": "first-payment", "terms-and-conditions": "True",
        }, **headers)
        approval = started.url
        attempt = PaymentAttempt.objects.get(user=self.buyer)
        self.assertEqual(self.client.get(approval).status_code, 200)
        self.assertEqual(self.client.post(approval, {"decision": "approve"}).status_code, 403)
        other = Client()
        other.force_login(sandbox_user(OTHER))
        self.assertEqual(other.post(approval, {"decision": "approve"}).status_code, 404)
        attempt.refresh_from_db()
        self.assertEqual(attempt.simulated_order_status, "CREATED")
        returned = self.client.post(approval, {"decision": "approve"}, **headers).url
        self.assertEqual(self.client.get(returned).status_code, 200)
        self.assertFalse(VpsPayment.objects.exists())
        self.client.post(returned.split("?")[0], {"token": attempt.provider_order}, **headers)
        self.client.post(returned.split("?")[0], {"token": attempt.provider_order}, **headers)
        self.assertEqual(VpsPayment.objects.count(), 1)
        attempt.refresh_from_db()
        self.assertEqual((attempt.status, attempt.simulated_order_status), ("paid", "COMPLETED"))
        with override_settings(**{**SANDBOX, "SIMULATED_PAYPAL": False}):
            self.assertEqual(self.client.get(approval).status_code, 404)

    def test_mixed_records_cannot_provision_or_contact_live_sdk(self):
        historical = make_user("ka2-historical")
        paid_vps(historical, "sandbox")
        historical_account = AccountMt5.objects.create(
            id_user=historical, login="303209", password="not-used", server="Historic", id_client_metaapi="legacy-live",
            status="1", reconnect=False,
        )
        historical_client = Client()
        historical_client.force_login(historical)
        with override_settings(SANDBOX_BUYER_EMAILS={historical.email, EMAIL}):
            historical_client.post(service_url("unsubscribe"))
            historical_client.post(service_url("add_account_mt5"), DEMO)
            self.assertFalse(Mt5Action.objects.filter(user=historical).exists())
        historical_account.refresh_from_db()
        self.assertEqual(historical_account.status, "1")
        paid_vps(self.buyer)
        account = self.link()
        copy = AccountMt5.objects.create(
            id_user=historical, login=account.login, password=account.password, server=account.server,
            id_client_metaapi=account.id_client_metaapi, status="1", reconnect=False,
        )
        with override_settings(**LIVE), patch("applications.vps.metaapi.MetaApi") as sdk:
            self.assertFalse(account_remote_allowed(copy))
            self.assertFalse(operational_subscription(self.buyer))
            with self.assertRaises(PermissionDenied):
                run(delete_server_mt5(copy.id_client_metaapi, login=copy.login, server=copy.server))
            self.client.post(service_url("unsubscribe"))
            sdk.assert_not_called()

    def test_jobs_scope_renewals_to_one_buyer_and_keep_historical_plans(self):
        other = sandbox_user(OTHER)
        for model in (ForexPlanPayment, StockPlanPayment):
            extra = {"plan_type": "inicio"} if model is ForexPlanPayment else {}
            for buyer in (self.buyer, other):
                model.objects.create(id_user=buyer, **extra, **{
                    **INVOICE, "transaction_id": "provider-plan-" + str(buyer.pk), "payment_method": "paypal",
                    "transaction_environment": "simulated", "status": "Pagado",
                })
        for job in (history_and_profit, run_twice_daily, run_friday):
            with self.subTest(job=job), self.assertRaises(ValueError):
                job()
        self.assertEqual(run_twice_daily(buyer_id=self.buyer.pk), 0)
        self.assertEqual(run_twice_daily(buyer_id=self.buyer.pk), 0)
        for model in (ForexPlanPayment, StockPlanPayment):
            self.assertEqual(model.objects.filter(id_user=self.buyer, status="Pagar").count(), 1)
            self.assertFalse(model.objects.filter(id_user=other, status="Pagar").exists())
        with override_settings(**LIVE), self.assertRaises(CommandError):
            call_command("sandbox_service", "renewals", buyer=self.buyer.email)


@override_settings(**OFFLINE, SANDBOX_NOW=START)
class SandboxConcurrencyTests(TransactionTestCase):
    def test_concurrent_buyers_cannot_claim_same_mt5_login(self):
        clients = [Client(), Client()]
        for client, buyer in zip(clients, [sandbox_user(), sandbox_user(OTHER)], strict=True):
            paid_vps(buyer)
            client.force_login(buyer)
        rendezvous = Barrier(2)

        def provision(client):
            try:
                rendezvous.wait(timeout=5)
                return client.post(service_url("add_account_mt5"), DEMO).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(list(workers.map(provision, clients)), [302, 302])
        self.assertEqual(AccountMt5.objects.filter(login=DEMO["login"]).count(), 1)
        self.assertEqual(Mt5Action.objects.filter(finished_at__isnull=False).count(), 1)


class SandboxMigrationTests(TransactionTestCase):
    def test_new_fields_leave_previous_payment_and_trading_action_intact(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        previous_names = {"payments": "0010_payment_environment", "vps": "0003_job_history_and_mt5_actions"}
        previous = [(app, previous_names.get(app, name)) for app, name in latest]
        executor.migrate(previous)
        try:
            apps = MigrationExecutor(connection).loader.project_state(previous).apps
            buyer = make_user("ka2-migration", apps)
            attempt = apps.get_model("payments", "PaymentAttempt").objects.create(
                user=buyer, provider="paypal", service="first-payment", amount=20, environment="unknown",
                description="Sintético", provider_order="OLD-ORDER",
            )
            action = apps.get_model("vps", "Mt5Action").objects.create(
                user=buyer, kind="create", login="404", server="Old-Demo", remote_id="OLD-REMOTE",
            )
        finally:
            MigrationExecutor(connection).migrate(latest)
        payment = PaymentAttempt.objects.get(pk=attempt.pk)
        self.assertEqual((payment.simulated_order_status, payment.provider_order, payment.status),
                         ("", "OLD-ORDER", "open"))
        action = Mt5Action.objects.get(pk=action.pk)
        self.assertEqual((action.simulated_resource, action.remote_id, action.finished_at), ({}, "OLD-REMOTE", None))


import hashlib
import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier
from unittest.mock import Mock, patch

import requests
from django.conf import settings
from django.core import mail
from django.core.management import call_command
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from applications.users.models import Level, User
from applications.vps.models import AccountManagement, AccountMt5
from fortuna_303.legacy_trader_fixtures import legacy_trader_ownership

from .checkout import bind_order, record_result, reserve, start_checkout
from .models import ForexPlanPayment, PaymentAttempt, StockPlanPayment, TraderPayment, VpsPayment
from .protocol import InvalidPayment, parse_reference
from .stripe import stripe_customer
from stripe import StripeObject


TEST_SECRETS = {
    **settings.FORTUNA_SECRETS, "STRIPE_ENDPOINT_SECRET": "synthetic-signature-key",
    "PAYPAL_CLIENT_ID": "synthetic-client", "PAYPAL_CLIENT_SECRET": "synthetic-secret",
    "PAYPAL_MERCHANT_ID": "SYNTHETC23456", "PAYPAL_WEBHOOK_ID": "SYNTHETICWEBHOOK",
}
PAYPAL_HEADERS = {
    "HTTP_PAYPAL_AUTH_ALGO": "SHA256withRSA", "HTTP_PAYPAL_CERT_URL": "https://example.invalid/cert",
    "HTTP_PAYPAL_TRANSMISSION_ID": "SYNTHETIC", "HTTP_PAYPAL_TRANSMISSION_SIG": "synthetic-signature",
    "HTTP_PAYPAL_TRANSMISSION_TIME": "2026-11-04T00:00:00Z",
}
INVOICE = {
    "created_date": date(2026, 1, 1), "expiration": date(2026, 2, 1),
    "total": Decimal("20.00"), "status": "Pagar",
}


def make_user(name, apps=None):
    user_model = apps.get_model("users", "User") if apps else User
    level_model = apps.get_model("users", "Level") if apps else Level
    level = level_model.objects.create(account_level="Prueba", min_balance=0, max_balance=100, price=20)
    return user_model.objects.create(
        name="Prueba", last_name=name, email=f"{name}@example.invalid", level=level,
        subscriber=False, due_payments=False, is_active=True,
    )


def management(user, model=AccountManagement):
    return model.objects.create(id_user=user, start_date=INVOICE["created_date"],
                                end_date=INVOICE["expiration"], start_balance=100)


def make_attempt(user, provider, service="first-payment", payment_id=None, plan="inicio", suffix="a"):
    attempt = reserve(user.pk, service, plan, payment_id, provider)
    if provider == "stripe":
        attempt.provider_customer = f"cus_{suffix}"
        attempt.save(update_fields=["provider_customer"])
    bind_order(attempt, f"cs_{suffix}" if provider == "stripe" else f"ORDER{suffix.upper()}")
    return attempt


def paypal_order(attempt, status="APPROVED", capture=None):
    unit = {
        "reference_id": attempt.reference, "custom_id": attempt.reference,
        "payee": {"merchant_id": "SYNTHETC23456"},
        "amount": {"currency_code": "USD", "value": f"{attempt.amount:.2f}"},
    }
    if capture:
        unit["payments"] = {"captures": [{
            "id": "CAPTURESYNTHETIC", "status": capture, "final_capture": True,
            "amount": dict(unit["amount"]),
        }]}
    return {
        "id": attempt.provider_order, "status": status, "intent": "CAPTURE",
        "purchase_units": [unit],
        "links": [{"rel": "payer-action", "href": "https://www.sandbox.paypal.com/checkoutnow"}],
    }


def response(data, status=200):
    return Mock(status_code=status, **{"json.return_value": data})


def oauth():
    return response({"access_token": "synthetic-bearer", "token_type": "Bearer"})


def stripe_session(attempt, **overrides):
    return {
        "object": "checkout.session", "id": attempt.provider_order, "livemode": False, "mode": "payment",
        "metadata": {"payment_ref": attempt.reference}, "client_reference_id": attempt.reference,
        "customer": attempt.provider_customer, "currency": "usd", "amount_total": int(attempt.amount * 100),
        "status": "complete", "payment_status": "paid", "payment_intent": "pi_synthetic",
        **overrides,
    }


def stripe_event(attempt, event_type="checkout.session.completed", event_id="evt_synthetic", **fields):
    return {
        "object": "event", "id": event_id, "livemode": False, "type": event_type,
        "api_version": "2025-09-30.clover",
        "data": {"object": stripe_session(attempt)},
        **fields,
    }


def post_stripe(client, event, secret=TEST_SECRETS["STRIPE_ENDPOINT_SECRET"]):
    payload = json.dumps(event).encode()
    timestamp = int(time.time())
    digest = hmac.new(secret.encode(), str(timestamp).encode() + b"." + payload, hashlib.sha256).hexdigest()
    return client.post(reverse("payments_app:webhook_stripe"), data=payload, content_type="application/json",
                       HTTP_STRIPE_SIGNATURE=f"t={timestamp},v1={digest}")


class PaymentBoundaryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = make_user("buyer")
        cls.other = make_user("other")

    def test_paypal_browser_get_does_not_capture_or_interpret_custom_id(self):
        self.client.force_login(self.buyer)
        with patch("requests.sessions.Session.request") as remote:
            self.client.get(reverse("payments_app:payments"), {"token": "SYNTHETIC"})
        remote.assert_not_called()
        self.assertFalse(VpsPayment.objects.exists())
        for payload in ("first_payment", "{'vps': 12}", "sum([1, 2])", "fp3_" + "A" * 32):
            with self.subTest(payload=payload), self.assertRaises(InvalidPayment):
                parse_reference(payload)

    def test_other_users_renewal_is_not_displayed_or_created(self):
        invoice = VpsPayment.objects.create(id_user=self.other, **INVOICE)
        self.client.force_login(self.buyer)
        result = self.client.get(reverse("payments_app:payment_renewal", args=["renewal-vps", invoice.pk]))
        self.assertEqual(result.status_code, 404)
        with patch("requests.sessions.Session.request") as remote:
            self.client.post(reverse("payments_app:checkout_session"), {
                "type": "renewal-vps", "id-payment": invoice.pk, "payment-method": "paypal",
                "terms-and-conditions": "True",
            })
        remote.assert_not_called()
        self.assertFalse(PaymentAttempt.objects.exists())

    def test_paypal_confirmation_requires_owner_and_csrf_and_get_only_displays(self):
        attempt = make_attempt(self.buyer, "paypal")
        url = reverse("payments_app:paypal_confirmation")
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.other)
        with patch("requests.sessions.Session.request") as remote:
            self.assertEqual(client.get(url, {"token": attempt.provider_order}).status_code, 404)
            client.force_login(self.buyer)
            self.assertEqual(client.get(url, {"token": attempt.provider_order}).status_code, 200)
            self.assertEqual(client.post(url, {"token": attempt.provider_order}).status_code, 403)
        remote.assert_not_called()

    def test_invalid_service_forex_plan_renewal_id_and_terms(self):
        self.client.force_login(self.buyer)
        base = {"type": "forex-plan", "plan-type": "elevate",
                "payment-method": "paypal", "terms-and-conditions": "True"}
        with patch("requests.sessions.Session.request") as remote:
            for wrong in ({"type": "unknown"}, {"plan-type": "other"}, {"id-payment": "1"},
                          {"terms-and-conditions": "False"}, {"type": "renewal-vps", "id-payment": "invalid"}):
                self.client.post(reverse("payments_app:checkout_session"), {**base, **wrong})
        remote.assert_not_called()
        self.assertFalse(PaymentAttempt.objects.exists())


@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class PayPalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = make_user("buyer")

    def setUp(self):
        self.client.force_login(self.buyer)

    def test_order_is_reserved_before_oauth_and_paypal_request_with_idempotency(self):
        def api(method, url, **kwargs):
            attempt = PaymentAttempt.objects.get(user=self.buyer)
            if url.endswith("/v1/oauth2/token"):
                self.assertEqual(kwargs["auth"], ("synthetic-client", "synthetic-secret"))
                self.assertEqual(kwargs["data"], {"grant_type": "client_credentials"})
                return oauth()
            self.assertEqual(url, "https://api-m.sandbox.paypal.com/v2/checkout/orders")
            self.assertNotIn("auth", kwargs)
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer synthetic-bearer")
            self.assertEqual(kwargs["headers"]["PayPal-Request-Id"], str(attempt.pk))
            body = kwargs["json"]
            self.assertEqual(body["intent"], "CAPTURE")
            self.assertEqual(body["purchase_units"][0]["amount"], {"currency_code": "USD", "value": "97.00"})
            self.assertEqual(body["purchase_units"][0]["custom_id"], attempt.reference)
            self.assertEqual(body["purchase_units"][0]["payee"], {"merchant_id": "SYNTHETC23456"})
            attempt.provider_order = "ORDERCREATED"
            return response(paypal_order(attempt, "PAYER_ACTION_REQUIRED"), 201)

        with patch("requests.sessions.Session.request", side_effect=api) as request:
            result = self.client.post(reverse("payments_app:checkout_session"), {
                "type": "forex-plan", "plan-type": "elevate", "payment-method": "paypal",
                "terms-and-conditions": "True",
            })
        self.assertEqual(request.call_count, 2)
        self.assertEqual(result.url, "https://www.sandbox.paypal.com/checkoutnow")
        self.assertEqual(PaymentAttempt.objects.get().provider_order, "ORDERCREATED")
        self.assertFalse(ForexPlanPayment.objects.exists())

    def test_capture_after_approval_and_repeated_post_once(self):
        attempt = make_attempt(self.buyer, "paypal")
        approved = paypal_order(attempt)
        paid = paypal_order(attempt, "COMPLETED", "COMPLETED")
        url = reverse("payments_app:paypal_confirmation")
        with (
            patch("requests.sessions.Session.request", side_effect=[
                oauth(), response(approved), response({"id": attempt.provider_order}, 201), response(paid),
            ]) as api,
            self.captureOnCommitCallbacks(execute=True) as callbacks,
        ):
            self.client.post(url, {"token": attempt.provider_order})
            self.client.post(url, {"token": attempt.provider_order})
        self.assertEqual(api.call_count, 4)
        capture = api.call_args_list[2]
        self.assertTrue(capture.args[1].endswith(f"/{attempt.provider_order}/capture"))
        self.assertNotEqual(capture.kwargs["headers"]["PayPal-Request-Id"], str(attempt.pk))
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(VpsPayment.objects.get().transaction_id, "CAPTURESYNTHETIC")
        self.buyer.refresh_from_db()
        self.assertTrue(self.buyer.subscriber)

    def test_capture_timeout_retry_uses_same_id_and_rechecks_order(self):
        attempt = make_attempt(self.buyer, "paypal")
        approved = response(paypal_order(attempt))
        paid = response(paypal_order(attempt, "COMPLETED", "COMPLETED"))
        with patch("requests.sessions.Session.request", side_effect=[
            oauth(), approved, requests.Timeout(), approved,
            oauth(), approved, requests.Timeout(), paid,
        ]) as api:
            url = reverse("payments_app:paypal_confirmation")
            self.client.post(url, {"token": attempt.provider_order})
            self.assertFalse(VpsPayment.objects.exists())
            self.client.post(url, {"token": attempt.provider_order})
        headers = [api.call_args_list[index].kwargs["headers"] for index in (2, 6)]
        self.assertEqual(headers[0]["PayPal-Request-Id"], headers[1]["PayPal-Request-Id"])
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_manipulated_order_is_rejected_before_capture(self):
        attempt = make_attempt(self.buyer, "paypal")
        for field, bad in (
            ("custom_id", "sum([1, 2])"), ("custom_id", "{'vps': 999}"),
            ("payee", {"merchant_id": "WRONG"}), ("amount", {"currency_code": "EUR", "value": "20.00"}),
            ("amount", {"currency_code": "USD", "value": "21.00"}),
        ):
            order = paypal_order(attempt)
            order["purchase_units"][0][field] = bad
            with (
                self.subTest(field=field),
                patch("requests.sessions.Session.request", side_effect=[oauth(), response(order)]) as api,
            ):
                self.client.post(reverse("payments_app:paypal_confirmation"), {"token": attempt.provider_order})
                self.assertEqual(api.call_count, 2)
        self.assertFalse(VpsPayment.objects.exists())

    def test_incomplete_and_pending_capture_then_terminal_decline(self):
        attempt = make_attempt(self.buyer, "paypal")
        url = reverse("payments_app:paypal_confirmation")
        incomplete = paypal_order(attempt, "COMPLETED", "COMPLETED")
        incomplete["purchase_units"][0]["payments"]["captures"][0]["final_capture"] = False
        for order, state in (
            (incomplete, "open"), (paypal_order(attempt, "COMPLETED", "PENDING"), "open"),
            (paypal_order(attempt, "COMPLETED", "DECLINED"), "closed"),
        ):
            with patch("requests.sessions.Session.request", side_effect=[oauth(), response(order)]):
                self.client.post(url, {"token": attempt.provider_order})
            attempt.refresh_from_db()
            self.assertEqual(attempt.status, state)
            self.assertFalse(VpsPayment.objects.exists())

    def test_browser_cancel_keeps_attempt_until_paypal_confirms_void(self):
        attempt = make_attempt(self.buyer, "paypal")
        with patch("requests.sessions.Session.request") as api:
            self.client.get(reverse("payments_app:payments"), {"cancel": "1"})
        api.assert_not_called()
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "open")

        def remote(method, url, **kwargs):
            if url.endswith("/v1/oauth2/token"):
                return oauth()
            if method == "GET":
                return response(paypal_order(attempt, "VOIDED"))
            new = PaymentAttempt.objects.get(status="open")
            new.provider_order = "ORDERNEW"
            return response(paypal_order(new, "PAYER_ACTION_REQUIRED"), 201)

        with patch("requests.sessions.Session.request", side_effect=remote):
            state, link = start_checkout(self.buyer.pk, "first-payment", "inicio", None, "paypal")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "closed")
        self.assertEqual((state, link), ("open", "https://www.sandbox.paypal.com/checkoutnow"))
        self.assertEqual(PaymentAttempt.objects.get(status="open").provider_order, "ORDERNEW")
        self.assertFalse(VpsPayment.objects.exists())

    def test_signed_paypal_webhook_confirms_delayed_capture(self):
        attempt = make_attempt(self.buyer, "paypal")
        event = {
            "id": "WH-SYNTHETIC", "event_type": "PAYMENT.CAPTURE.COMPLETED",
            "resource": {"id": "CAPTURESYNTHETIC",
                         "supplementary_data": {"related_ids": {"order_id": attempt.provider_order}}},
        }
        url = reverse("payments_app:webhook_paypal")
        with patch("requests.sessions.Session.request") as api:
            self.assertEqual(self.client.post(url, event, content_type="application/json").status_code, 400)
        api.assert_not_called()
        with patch("requests.sessions.Session.request", side_effect=[oauth(), response({"verification_status": "FAILURE"})]):
            rejected = self.client.post(url, event, content_type="application/json", **PAYPAL_HEADERS)
        self.assertEqual(rejected.status_code, 400)
        self.assertFalse(VpsPayment.objects.exists())
        paid = paypal_order(attempt, "COMPLETED", "COMPLETED")
        with patch("requests.sessions.Session.request", side_effect=[
            oauth(), response({"verification_status": "SUCCESS"}), response(paid),
        ]) as api:
            confirmed = self.client.post(url, event, content_type="application/json", **PAYPAL_HEADERS)
        self.assertEqual(confirmed.status_code, 200)
        verify = api.call_args_list[1]
        self.assertTrue(verify.args[1].endswith("/verify-webhook-signature"))
        self.assertEqual(verify.kwargs["json"]["webhook_event"], event)
        self.assertEqual(verify.kwargs["json"]["webhook_id"], "SYNTHETICWEBHOOK")
        self.assertEqual(VpsPayment.objects.get().transaction_id, "CAPTURESYNTHETIC")


@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class StripeWebhookTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = make_user("buyer")

    def setUp(self):
        self.attempt = make_attempt(self.buyer, "stripe")

    def test_stripe_signature_missing_invalid_and_valid_duplicate_events(self):
        attempt = self.attempt
        event = stripe_event(attempt)
        url = reverse("payments_app:webhook_stripe")
        with (
            patch("applications.payments.views.retrieve_session", return_value=stripe_session(attempt)) as retrieve,
            self.captureOnCommitCallbacks(execute=True) as callbacks,
        ):
            self.assertEqual(self.client.post(url, event, content_type="application/json").status_code, 400)
            self.assertEqual(post_stripe(self.client, event, secret="wrong").status_code, 400)
            retrieve.assert_not_called()
            for webhook in (event, event, stripe_event(attempt, event_id="evt_other")):
                self.assertEqual(post_stripe(self.client, webhook).status_code, 200)
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(VpsPayment.objects.get().transaction_id, "pi_synthetic")

    def test_signed_payload_requires_bound_order_and_matching_current_session(self):
        attempt = self.attempt
        event = stripe_event(attempt)
        for data in (
            {"customer": "cus_wrong"}, {"amount_total": 1999}, {"currency": "eur"},
            {"livemode": True}, {"mode": "subscription"}, {"client_reference_id": "wrong"},
            {"metadata": {"payment_ref": "wrong"}}, {"payment_intent": None}, {"id": "cs_wrong"},
        ):
            with (
                self.subTest(data=data),
                patch("applications.payments.views.retrieve_session", return_value=stripe_session(attempt, **data)),
            ):
                self.assertEqual(post_stripe(self.client, event).status_code, 400)
        for fields in ({"livemode": True}, {"account": "acct_connect"}):
            with patch("applications.payments.views.retrieve_session") as retrieve:
                self.assertEqual(post_stripe(self.client, stripe_event(attempt, **fields)).status_code, 400)
            retrieve.assert_not_called()
        self.assertFalse(VpsPayment.objects.exists())

    def test_unpaid_session_then_delayed_confirmation(self):
        attempt = self.attempt
        unpaid = stripe_session(attempt, payment_status="unpaid")
        event = stripe_event(attempt, data={"object": unpaid})
        with patch("applications.payments.views.retrieve_session", return_value=unpaid):
            self.assertEqual(post_stripe(self.client, event).status_code, 200)
            stale = stripe_event(attempt, "checkout.session.async_payment_succeeded")
            self.assertEqual(post_stripe(self.client, stale).status_code, 503)
        self.assertFalse(VpsPayment.objects.exists())
        with patch("applications.payments.views.retrieve_session", return_value=stripe_session(attempt)):
            succeeded = stripe_event(attempt, "checkout.session.async_payment_succeeded")
            self.assertEqual(post_stripe(self.client, succeeded).status_code, 200)
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_expired_or_failed_attempt_frees_slot_without_credit(self):
        first = self.attempt
        for index, (event_type, status) in enumerate((("checkout.session.expired", "expired"),
                                                      ("checkout.session.async_payment_failed", "complete"))):
            attempt = first if index == 0 else make_attempt(self.buyer, "stripe", suffix="failed")
            if index == 1:
                self.assertNotEqual(attempt.pk, first.pk)
            expired = stripe_session(attempt, payment_status="unpaid", status=status, payment_intent=None)
            with patch("applications.payments.views.retrieve_session", return_value=expired):
                self.assertEqual(post_stripe(self.client, stripe_event(attempt, event_type)).status_code, 200)
            attempt.refresh_from_db()
            self.assertEqual(attempt.status, "closed")
        self.assertFalse(VpsPayment.objects.exists())

    def test_stripe_customer_reference_with_wrong_owner_is_rejected(self):
        self.buyer.id_customer_stripe = "cus_legacy"
        self.buyer.save(update_fields=["id_customer_stripe"])
        remote = StripeObject.construct_from({
            "object": "customer", "id": "cus_legacy", "email": self.buyer.email, "livemode": False,
            "metadata": {"fortuna_user": "999999"},
        }, None)
        with patch("stripe.Customer.retrieve", return_value=remote) as retrieve:
            with self.assertRaises(InvalidPayment):
                stripe_customer(self.buyer.pk)
        retrieve.assert_called_once_with("cus_legacy")
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.id_customer_stripe, "cus_legacy")

    def test_legacy_payload_has_no_local_authorization(self):
        event = stripe_event(self.attempt)
        event["data"]["object"]["metadata"] = {"custom_id": "first_payment", "id_user": str(self.buyer.pk)}
        with patch("applications.payments.views.retrieve_session") as retrieve:
            self.assertEqual(post_stripe(self.client, event).status_code, 200)
        retrieve.assert_not_called()
        self.assertFalse(VpsPayment.objects.exists())


class AccreditationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.buyer = make_user("buyer")
        cls.other = make_user("other")

    def test_all_initial_products_and_calendar_expiration(self):
        cases = [
            ("first-payment", VpsPayment, "inicio", "20.00", date(2026, 2, 28)),
            ("forex-plan", ForexPlanPayment, "inicio", "87.00", date(2026, 2, 28)),
            ("forex-plan", ForexPlanPayment, "elevate", "97.00", date(2026, 2, 28)),
            ("stock-plan", StockPlanPayment, "inicio", "797.00", date(2027, 1, 31)),
        ]
        with patch("applications.payments.managers.date") as calendar:
            calendar.today.return_value = date(2026, 1, 31)
            for index, (service, model, plan, amount, expiration) in enumerate(cases):
                with self.subTest(service=service, plan=plan):
                    attempt = make_attempt(self.buyer, "paypal", service, plan=plan, suffix=str(index))
                    self.assertEqual(attempt.amount, Decimal(amount))
                    record_result(attempt, "paid", f"CAPTURE{index}")
                    payment = model.objects.get(transaction_id=f"CAPTURE{index}")
                    self.assertEqual((payment.total, payment.expiration), (Decimal(amount), expiration))
                    if service == "forex-plan":
                        self.assertEqual(payment.plan_type, plan)
                    with self.assertRaises(InvalidPayment):
                        reserve(self.buyer.pk, service, plan, None, "stripe")

    def test_all_renewals_keep_amount_dates_and_enable_reconnection_after_last_debt(self):
        account = AccountMt5.objects.create(id_user=self.buyer, status="0", reconnect=False)
        invoices = [
            ("renewal-vps", VpsPayment.objects.create(id_user=self.buyer, **INVOICE)),
            ("renewal-trader", TraderPayment.objects.create(id_user=self.buyer, id_management=management(self.buyer), **INVOICE)),
            ("renewal-forex", ForexPlanPayment.objects.create(id_user=self.buyer, plan_type="elevate", **INVOICE)),
            ("renewal-stock", StockPlanPayment.objects.create(id_user=self.buyer, **INVOICE)),
        ]
        for index, (service, invoice) in enumerate(invoices):
            with self.subTest(service=service):
                attempt = make_attempt(self.buyer, "stripe", service, invoice.pk, suffix=str(index))
                reference = f"pi_synthetic_{index}_" + "x" * 45
                self.assertEqual(record_result(attempt, "paid", reference), "paid")
                self.assertEqual(record_result(attempt, "paid", reference), "paid")
                invoice.refresh_from_db()
                self.assertEqual((invoice.status, invoice.total, invoice.created_date, invoice.expiration,
                                  invoice.transaction_id),
                                 ("Pagado", INVOICE["total"], INVOICE["created_date"], INVOICE["expiration"], reference))
                account.refresh_from_db()
                self.assertEqual(account.reconnect, index >= 1)

    def test_historical_management_owner_mismatch_and_expired_subscriber_are_preserved(self):
        with legacy_trader_ownership():
            invoice = TraderPayment.objects.create(id_user=self.buyer, id_management=management(self.other), **INVOICE)
        with self.assertRaises(InvalidPayment):
            reserve(self.buyer.pk, "renewal-trader", "inicio", invoice.pk, "stripe")
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "Pagar")

        self.buyer.subscriber = True
        self.buyer.save(update_fields=["subscriber"])
        legacy = VpsPayment.objects.create(id_user=self.buyer, **{**INVOICE, "status": "Pagado"})
        with self.assertRaises(InvalidPayment):
            reserve(self.buyer.pk, "first-payment", "inicio", None, "paypal")
        with self.assertRaises(InvalidPayment):
            reserve(self.buyer.pk, "renewal-vps", "inicio", legacy.pk, "paypal")
        legacy.refresh_from_db()
        self.assertEqual((legacy.status, legacy.payment_method, legacy.transaction_id), ("Pagado", "", ""))
        self.assertFalse(PaymentAttempt.objects.exists())

    def test_changed_owner_management_amount_or_status_prevents_credit(self):
        target = TraderPayment.objects.create(id_user=self.buyer, id_management=management(self.buyer), **INVOICE)
        attempt = make_attempt(self.buyer, "stripe", "renewal-trader", target.pk)
        mutations = (
            ({"total": 21}, {"total": 20}),
            ({"status": "Cancelado"}, {"status": "Pagar"}),
            ({"expiration": date(2026, 3, 1)}, {"expiration": INVOICE["expiration"]}),
        )
        for change, restore in mutations:
            TraderPayment.objects.filter(pk=target.pk).update(**change)
            with self.assertRaises(InvalidPayment):
                record_result(attempt, "paid", "pi_synthetic")
            TraderPayment.objects.filter(pk=target.pk).update(**restore)
        with legacy_trader_ownership():
            TraderPayment.objects.filter(pk=target.pk).update(id_user=self.other)
        with self.assertRaises(InvalidPayment):
            record_result(attempt, "paid", "pi_synthetic")
        with legacy_trader_ownership():
            TraderPayment.objects.filter(pk=target.pk).update(id_user=self.buyer)
            AccountManagement.objects.filter(pk=target.id_management_id).update(id_user=self.other)
        with self.assertRaises(InvalidPayment):
            record_result(attempt, "paid", "pi_synthetic")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "open")

    def test_unique_references_and_open_slots_include_cross_provider_retries(self):
        first = make_attempt(self.buyer, "stripe")
        same = reserve(self.buyer.pk, "first-payment", "inicio", None, "paypal")
        self.assertEqual(first.pk, same.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PaymentAttempt.objects.create(user=self.buyer, service="first-payment", provider="paypal",
                                          amount=20, description="duplicado")
        second = reserve(self.other.pk, "first-payment", "inicio", None, "stripe")
        with self.assertRaises(InvalidPayment):
            bind_order(second, first.provider_order)
        bind_order(second, "cs_other")
        record_result(first, "paid", "pi_synthetic")
        with self.assertRaises(InvalidPayment):
            record_result(second, "paid", "pi_synthetic")
        self.assertFalse(VpsPayment.objects.filter(id_user=self.other).exists())

    def test_reassigned_invoice_cannot_start_second_checkout(self):
        invoice = VpsPayment.objects.create(id_user=self.buyer, **INVOICE)
        attempt = make_attempt(self.buyer, "stripe", "renewal-vps", invoice.pk)
        VpsPayment.objects.filter(pk=invoice.pk).update(id_user=self.other)
        with self.assertRaises(InvalidPayment):
            reserve(self.other.pk, "renewal-vps", "inicio", invoice.pk, "paypal")
        with self.assertRaises(InvalidPayment):
            record_result(attempt, "paid", "pi_synthetic")
        self.assertEqual(PaymentAttempt.objects.count(), 1)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "Pagar")

    def test_legacy_transaction_reference_is_not_recredited(self):
        VpsPayment.objects.create(id_user=self.other, payment_method="Paypal", transaction_id="CAPTURELEGACY",
                                  **{**INVOICE, "status": "Pagado"})
        attempt = make_attempt(self.buyer, "paypal")
        with self.assertRaises(InvalidPayment):
            record_result(attempt, "paid", "CAPTURELEGACY")
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_email_failure_does_not_rollback_credit_or_repeat_notices(self):
        attempt = make_attempt(self.buyer, "stripe")
        invoice = Mock()
        invoice.send.side_effect = OSError("synthetic")
        with (
            patch("applications.payments.notifications.invoice_mail", return_value=("VPS", invoice)),
            patch("applications.payments.notifications.notification_admin_by_mail") as admin,
            self.captureOnCommitCallbacks(execute=True) as callbacks,
        ):
            record_result(attempt, "paid", "pi_synthetic")
            record_result(attempt, "paid", "pi_synthetic")
        self.assertEqual(len(callbacks), 1)
        invoice.send.assert_called_once()
        admin.assert_called_once()
        self.assertEqual(VpsPayment.objects.count(), 1)


@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class ConcurrentWebhooksTests(TransactionTestCase):
    def test_concurrent_stripe_events_use_independent_postgresql_connections(self):
        buyer = make_user("parallel")
        attempt = make_attempt(buyer, "stripe")
        barrier = Barrier(2)

        def fetch(order_id):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend = cursor.fetchone()[0]
            barrier.wait(timeout=8)
            return {**stripe_session(attempt), "synthetic_backend": backend}

        def deliver(event):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    backend = cursor.fetchone()[0]
                result = post_stripe(Client(), event)
                return result.status_code, backend
            finally:
                connections.close_all()

        with (
            patch("applications.payments.views.retrieve_session", side_effect=fetch),
            patch("applications.payments.checkout.notify_payment") as notify,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            event = stripe_event(attempt)
            first = pool.submit(deliver, event)
            second = pool.submit(deliver, event)
            results = [future.result(timeout=20) for future in (first, second)]
        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(len({backend for _, backend in results}), 2)
        self.assertEqual(VpsPayment.objects.count(), 1)
        notify.assert_called_once()
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "paid")

    def test_concurrent_distinct_orders_with_one_reference_roll_back_the_duplicate(self):
        first = make_attempt(make_user("first"), "stripe", suffix="first")
        second = make_attempt(make_user("second"), "stripe", suffix="second")
        barrier = Barrier(2)
        save = VpsPayment.objects.save_payment_vps

        def save_simultaneously(*args):
            barrier.wait(timeout=8)
            return save(*args)

        def deliver(attempt):
            try:
                return post_stripe(Client(), stripe_event(attempt, event_id=f"evt_{attempt.provider_order}")).status_code
            finally:
                connections.close_all()

        sessions = {attempt.provider_order: stripe_session(attempt) for attempt in (first, second)}
        with (
            patch("applications.payments.views.retrieve_session", side_effect=sessions.__getitem__),
            patch.object(VpsPayment.objects, "save_payment_vps", side_effect=save_simultaneously),
            patch("applications.payments.checkout.notify_payment") as notify,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [pool.submit(deliver, attempt) for attempt in (first, second)]
            results = [future.result(timeout=20) for future in futures]
        self.assertCountEqual(results, [200, 400])
        self.assertEqual(VpsPayment.objects.count(), 1)
        self.assertEqual(PaymentAttempt.objects.filter(status="paid").count(), 1)
        self.assertEqual(User.objects.filter(subscriber=True).count(), 1)
        notify.assert_called_once()


class HistoricalMigrationTests(TransactionTestCase):
    def test_forward_migrations_keep_synthetic_historical_rows(self):
        old = [("payments", "0003_stockplanpayment_forexplanpayment"), ("users", "0001_initial")]
        graph = MigrationExecutor(connection)
        latest = graph.loader.graph.leaf_nodes()
        graph.migrate(old)
        try:
            old_apps = MigrationExecutor(connection).loader.project_state(old).apps
            buyer = make_user("historic", old_apps)
            other = make_user("other", old_apps)
            account = management(other, old_apps.get_model("vps", "AccountManagement"))
            old_vps = old_apps.get_model("payments", "VpsPayment")
            for _ in range(2):
                old_vps.objects.create(id_user=buyer, **{**INVOICE, "status": "Pagado"})
            old_trader = old_apps.get_model("payments", "TraderPayment")
            for _ in range(2):
                old_trader.objects.create(id_user=buyer, id_management=account, **INVOICE)
            historical_payments = list(old_trader.objects.filter(id_user=buyer).order_by("pk").values())
            buyer.subscriber = True
            buyer.save(update_fields=["subscriber"])
            pk = buyer.pk
        finally:
            MigrationExecutor(connection).migrate(latest)
        self.assertTrue(User.objects.get(pk=pk).subscriber)
        self.assertEqual(VpsPayment.objects.filter(id_user_id=pk, status="Pagado", payment_method="",
                                                  transaction_id="").count(), 2)
        self.assertEqual(TraderPayment.objects.filter(id_user_id=pk, status="Pagar",
                                                     id_management__id_user_id=other.pk).count(), 2)
        self.assertEqual(
            list(TraderPayment.objects.filter(id_user_id=pk).order_by("pk").values()), historical_payments,
        )
        self.assertFalse(PaymentAttempt.objects.exists())
        call_command("makemigrations", check=True, dry_run=True, interactive=False, verbosity=0)

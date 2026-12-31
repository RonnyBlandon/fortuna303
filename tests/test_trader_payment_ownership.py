from contextlib import nullcontext
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from applications.payments.models import PaymentAttempt, TraderPayment
from applications.payments.notifications import notify_payment
from applications.users.models import User
from applications.vps.models import AccountManagement, Mt5Action
from scripts_de_fortuna303 import funtions_payment as billing

from .legacy_trader_fixtures import legacy_trader_ownership
from .test_trading_history_and_billing import CLOSE_SETTING, END, FRIDAY, START, management, owner, pay


@override_settings(WEEKLY_TRADING_CLOSE=CLOSE_SETTING)
class TraderPaymentOwnershipTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user, cls.account = owner()
        cls.other, _ = owner("other", "22")
        cls.staff, _ = owner("admin", "33")
        cls.staff.is_staff = cls.staff.is_superuser = True
        cls.staff.subscriber = False
        cls.staff.save(update_fields=["is_staff", "is_superuser", "subscriber"])

    def invoice(self, user, summary, **fields):
        with legacy_trader_ownership() if user.pk != summary.id_user_id else nullcontext():
            return pay(TraderPayment, user, id_management=summary,
                       **({"created_date": summary.start_date, "expiration": summary.end_date,
                           "status": "Pagar"} | fields))

    def resend(self, *invoices):
        self.client.force_login(self.staff)
        return self.client.post(reverse("admin:payments_traderpayment_changelist"), {
            "action": "resend_invoice_email",
            "_selected_action": [invoice.pk for invoice in invoices],
        }, follow=True)

    def close_week(self):
        with patch.object(billing, "business_now", return_value=END.astimezone(START.tzinfo)):
            return billing.run_friday()

    def ready_management(self, user, account):
        account.history_synced_at = END.replace(tzinfo=None)
        account.save(update_fields=["history_synced_at"])
        return AccountManagement.objects.create(
            id_user=user, source_account=account, start_date=START.date(), end_date=FRIDAY,
            start_balance=100, net_profit=40,
        )

    def test_listing_and_pagination_only_expose_consistent_trader_payments(self):
        valid = self.invoice(self.user, management(self.user))
        crossed = self.invoice(self.user, management(self.other))
        self.client.force_login(self.user)
        listing = reverse("payments_app:payments")
        response = self.client.get(listing)
        for invoice, visible in ((valid, True), (crossed, False)):
            url = reverse("payments_app:payment_renewal", args=["renewal-trader", invoice.pk])
            (self.assertContains if visible else self.assertNotContains)(response, url)
            self.assertEqual(self.client.get(url).status_code, 200 if visible else 404)
        page = self.client.get(listing, {"page2": 1}).json()
        self.assertEqual([row["id"] for row in page["trader_payments"]], [valid.pk])
        self.assertNotIn("id_management_id", page["trader_payments"][0])
        self.assertTrue(TraderPayment.objects.filter(pk=crossed.pk).exists())

    def test_crossed_invoice_does_not_trigger_panel_debt_notice(self):
        self.invoice(self.user, management(self.other))
        self.client.force_login(self.user)
        self.assertNotContains(self.client.get(reverse("vps_app:panel_user")),
                               "Tienes importes que pagar")
        self.invoice(self.user, management(self.user))
        self.assertContains(self.client.get(reverse("vps_app:panel_user")), "Tienes importes que pagar")

    def test_admin_rejects_crossed_invoice_and_resends_consistent_selection(self):
        valid = self.invoice(self.user, management(self.user))
        crossed = self.invoice(self.user, management(self.other))
        before = list(TraderPayment.objects.order_by("pk").values())
        response = self.resend(crossed)
        self.assertEqual(len(mail.outbox), 0)
        self.assertContains(response, "titularidad inconsistente")
        response = self.resend(valid, crossed)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        self.assertContains(response, "titularidad inconsistente")
        self.assertEqual(list(TraderPayment.objects.order_by("pk").values()), before)

    def test_confirmed_notification_rechecks_ownership_even_with_cached_related_object(self):
        summary = management(self.user)
        invoice = self.invoice(self.user, summary, status="Pagado", payment_method="Stripe",
                               transaction_id="pi_synthetic_owner_check")
        with legacy_trader_ownership():
            AccountManagement.objects.filter(pk=summary.pk).update(id_user=self.other)
        before = TraderPayment.objects.values().get(pk=invoice.pk)
        with patch("applications.payments.notifications.notification_admin_by_mail") as notify_admin:
            notify_payment(invoice)
        self.assertEqual(len(mail.outbox), 0)
        notify_admin.assert_not_called()
        self.assertEqual(TraderPayment.objects.values().get(pk=invoice.pk), before)

    def test_weekly_job_reports_conflict_on_both_sides_on_every_retry(self):
        summary = self.ready_management(self.user, self.account)
        crossed = self.invoice(self.other, summary, status="Pagado", payment_method="Paypal",
                               transaction_id="synthetic_weekly_reference")
        before = TraderPayment.objects.values().get(pk=crossed.pk)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            for _ in range(2):
                with self.assertLogs(billing.logger, level="ERROR") as logs:
                    self.assertEqual(self.close_week(), 2)
                for user in (self.user, self.other):
                    self.assertTrue(any(f"usuario={user.pk} " in line and f"pago={crossed.pk} " in line
                                        and f"gestión={summary.pk} " in line and str(FRIDAY) in line
                                        for line in logs.output))
                self.assertNotIn(self.user.email, str(logs.output))
        self.assertEqual(callbacks, [])
        self.assertEqual(TraderPayment.objects.count(), 1)
        self.assertEqual(TraderPayment.objects.values().get(pk=crossed.pk), before)
        self.assertFalse(PaymentAttempt.objects.exists())

    def test_weekly_conflict_prevents_new_or_pending_suspension(self):
        summary = self.ready_management(self.user, self.account)
        crossed = self.invoice(self.other, summary)
        for weeks in (1, 2):
            self.invoice(self.user, management(self.user, FRIDAY - timedelta(weeks=weeks)))
        with patch.object(billing, "confirm_removal", return_value=True) as remove:
            with self.assertLogs(billing.logger, level="ERROR"):
                self.assertEqual(self.close_week(), 2)
            remove.assert_not_called()
            self.assertFalse(Mt5Action.objects.exists())
            pending = Mt5Action.objects.create(
                kind=Mt5Action.Kind.TRADER, user=self.user, account=self.account,
                login=self.account.login, server=self.account.server, previous_status=self.account.status,
                previous_remote_id=self.account.id_client_metaapi,
            )
            with self.assertLogs(billing.logger, level="ERROR"):
                self.assertEqual(self.close_week(), 2)
            remove.assert_not_called()
        pending.refresh_from_db()
        self.account.refresh_from_db()
        self.user.refresh_from_db()
        crossed.refresh_from_db()
        self.assertIsNone(pending.finished_at)
        self.assertEqual((self.account.status, self.account.reconnect), ("1", False))
        self.assertTrue(self.user.subscriber)
        self.assertFalse(self.user.due_payments)
        self.assertEqual(crossed.status, "Pagar")
        self.assertEqual(TraderPayment.objects.count(), 3)
        self.assertEqual(len(mail.outbox), 0)

    def test_weekly_valid_period_emits_once_and_preserves_record_on_retry(self):
        summary = self.ready_management(self.user, self.account)
        User.objects.filter(pk=self.other.pk).update(is_active=False)
        old = self.invoice(self.other, management(self.user, FRIDAY - timedelta(weeks=1)))
        old_values = TraderPayment.objects.values().get(pk=old.pk)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.close_week(), 0)
        before = TraderPayment.objects.values().get(id_management=summary)
        self.assertEqual((before["total"], before["status"], before["transaction_id"]),
                         (Decimal("20.00"), "Pagar", ""))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.close_week(), 0)
        self.assertEqual(TraderPayment.objects.values().get(id_management=summary), before)
        self.assertEqual(TraderPayment.objects.values().get(pk=old.pk), old_values)
        self.assertEqual(TraderPayment.objects.count(), 2)
        self.assertEqual(len(mail.outbox), 1)

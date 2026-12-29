"""Test branded payment email rendering with synthetic in-memory objects."""
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch
from django.core import mail
from django.test import SimpleTestCase, override_settings
from applications.payments.models import VpsPayment
from applications.payments.notifications import invoice_mail, payment_context
from applications.users.function import notification_admin_by_mail
from applications.users.models import User
from fortuna_303.manual import development_mail


class ReceiptDesignTests(SimpleTestCase):
    def test_render_both_mail_roles(self):
        sender, buyer = 'sender@example.invalid', 'buyer@example.invalid'
        mailers, _, allowed = development_mail({'EMAIL': sender, 'PASS_EMAIL': 'synthetic'}, 'smtp', buyer)
        user = User(id=1,email=buyer,name='Demo',last_name='Buyer')
        payment = VpsPayment(id=42,id_user=user,total=Decimal('70.00'),
                             status='Pagado',created_date=date(2026,12,29),expiration=date(2027,1,29),
                             payment_method='Paypal',transaction_environment='sandbox',transaction_id='demo-reference')
        with override_settings(MAILERS=mailers, MANUAL_SANDBOX=True, PAYMENT_ENVIRONMENT='sandbox',
                               MANUAL_SMTP_USER=sender, MANUAL_SMTP_RECIPIENTS=allowed,
                               FORTUNA_SECRETS={'EMAIL':sender}, PAYMENT_RETURN_ORIGIN='http://127.0.0.1:8017'):
            service, receipt=invoice_mail(payment,confirmed_at=datetime(2026,12,29,12))
            self.assertEqual(receipt.to,[buyer])
            self.assertIn('70.00 USD',receipt.body)
            self.assertIn('http://127.0.0.1:8017/payments/',receipt.body)
            with patch('django.core.mail.backends.smtp.EmailBackend.send_messages',side_effect=len) as smtp:
                self.assertEqual(notification_admin_by_mail('Nuevo pago','Importe 70 USD',payment_buyer=buyer,
                                 payment_context=payment_context(payment,admin=True)[1]),1)
                admin=smtp.call_args.args[0][0]
            for msg in (receipt,admin):
                html=msg.alternatives[0].content
                self.assertIn('No constituye una factura fiscal',html)
                self.assertIn('demo-reference',html)
                self.assertIn('cid:fortuna-logo',html)
                self.assertIn('Content-ID: <fortuna-logo>',msg.message().as_string())
                self.assertIn('max-width:600px',html)
            self.assertEqual(admin.to,[sender])
            self.assertIn('/admin/payments/vpspayment/42/change/',admin.alternatives[0].content)

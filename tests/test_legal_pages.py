from unittest.mock import patch
from django.test import SimpleTestCase, override_settings
from django.urls import reverse


@override_settings(ALLOWED_HOSTS=["testserver", "127.0.0.1"])
class LegalPagesTests(SimpleTestCase):
    def setUp(self):
        guard=patch("fortuna_303.manual.ensure_manual_database")
        guard.start()
        self.addCleanup(guard.stop)
        self.client.defaults["HTTP_HOST"]="127.0.0.1:8000"

    def test_terms_match_checkout_and_cancellation_rules(self):
        response = self.client.get(reverse("home_app:terms"))
        self.assertEqual(response.status_code, 200)
        for phrase in ("PayPal es el único proveedor", "cinco días completos", "último día del período pagado",
                       "50 % del beneficio neto positivo", "PayPal Sandbox", "no constituye una factura fiscal"):
            self.assertContains(response, phrase)
        self.assertNotContains(response, "autoriza a cargar en su tarjeta")
        self.assertContains(response, reverse("home_app:privacy_policy"))

    def test_privacy_matches_processed_data_and_cookie_notice(self):
        response = self.client.get(reverse("home_app:privacy_policy"))
        self.assertEqual(response.status_code, 200)
        for phrase in ("MetaTrader 5", "contraseña MT5 se almacena de forma cifrada", "PayPal",
                       "reCAPTCHA", "cookies técnicas", "almacenamiento local", "YouTube", "copias de seguridad"):
            self.assertContains(response, phrase)
        self.assertContains(response, reverse("home_app:terms"))
        self.assertContains(response, "Algunos servicios de terceros pueden utilizar sus propias cookies.")

    def test_home_has_no_unimplemented_enrolment_fee(self):
        response = self.client.get(reverse("home_app:home"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Inscripción:</strong> $97")
        self.assertNotContains(response, "50% utilidades mensuales")

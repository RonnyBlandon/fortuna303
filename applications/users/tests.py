import re
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock, patch

from django.contrib.auth import SESSION_KEY, authenticate
from django.contrib.auth.models import Permission
from django.core import mail
from django.db import connections, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .codes import ACTIVATE, CODE_TTL, MAX_FAILURES, RESEND_DELAY, issue_code
from .models import Level, User, VerificationCode


PASSWORD = "Synthetic-Qz47!"
NEW_PASSWORD = "Revised-Tm82!"
CAPTCHA = {"captcha": "synthetic-captcha"}


def make_user(level, email, active=True):
    user = User.objects.create_user("Cuenta", "Sintética", email, level, PASSWORD)
    user.is_active = active
    user.save(update_fields=["is_active"])
    return user


def url(name, **kwargs):
    return reverse(f"users_app:{name}", kwargs=kwargs)


class UserSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.level = Level.objects.create(account_level="0", min_balance=0, max_balance=1000, price=10)
        cls.user = make_user(cls.level, "active@example.invalid")
        cls.other = make_user(cls.level, "other@example.invalid")
        cls.inactive = make_user(cls.level, "inactive@example.invalid", active=False)

    def setUp(self):
        verifier = patch("django_recaptcha.fields.client.submit", return_value=Mock(
            is_valid=True, action="login", extra_data={"score": 1},
        ))
        self.captcha = verifier.start()
        self.addCleanup(verifier.stop)

    def register(self, **overrides):
        self.captcha.return_value.action = "register"
        return self.client.post(url("user_register"), {
            **CAPTCHA, "name": "Nuevo", "last_name": "Usuario", "email": "New@Example.Invalid",
            "password1": PASSWORD, "password2": PASSWORD, **overrides,
        })

    def recover(self, email, client=None):
        self.captcha.return_value.action = "recover"
        return (client or self.client).post(url("user_email_password"), {**CAPTCHA, "email": email})

    def latest_code(self):
        html = mail.outbox[-1].alternatives[0].content
        return re.search(r"<h2>([A-Z0-9]{6})</h2>", html)[1]

    def reset(self, code, client=None, target=None, password=NEW_PASSWORD):
        path = url("user_change_password") if target is None else url("legacy_change_password", pk=target)
        return (client or self.client).post(path, {
            "validation_code": code, "password1": password, "password2": password,
        })

    def test_registration_activates_only_the_owner_and_only_once(self):
        response = self.register()
        user = User.objects.get(email="new@example.invalid")
        self.assertRedirects(response, url("user_verification", pk=user.pk), fetch_redirect_response=False)
        self.assertFalse(user.is_active)
        self.assertTrue(user.check_password(PASSWORD))
        html = mail.outbox[0].alternatives[0].content
        code = re.search(r"<h2>([A-Z0-9]{6})</h2>", html)[1]
        self.assertNotIn(code, VerificationCode.objects.get(user=user).digest)
        self.assertEqual(self.client.post(url("user_verification", pk=self.inactive.pk), {
            "validation_code": code,
        }).status_code, 200)
        activation_url = url("user_verification", pk=user.pk)
        self.assertEqual(self.client.post(activation_url, {"validation_code": code}).status_code, 302)
        self.assertEqual(self.client.post(activation_url, {"validation_code": code}).status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertFalse(VerificationCode.objects.filter(user=user).exists())
        self.assertEqual(authenticate(email="New@Example.Invalid", password=PASSWORD), user)

    def test_registration_validates_email_password_and_duplicate(self):
        for invalid in (
            {"email": "bad-address"}, {"email": self.user.email.upper()},
            {"password1": "Password123", "password2": "Password123"},
            {"password1": "Weak1", "password2": "Weak1"}, {"password2": "Mismatched48"},
            {"password1": " " + PASSWORD, "password2": " " + PASSWORD},
            {"password1": "", "password2": ""},
        ):
            with self.subTest(fields=tuple(invalid)):
                self.assertEqual(self.register(**invalid).status_code, 200)
        self.assertEqual(User.objects.count(), 3)
        self.assertEqual(len(mail.outbox), 0)

    def test_login_requires_captcha_and_active_user_and_logout_is_post_only(self):
        path = url("user_login")
        for email, password in ((self.inactive.email, PASSWORD), (self.user.email, "bad"), ("", "")):
            self.assertEqual(self.client.post(path, {
                **CAPTCHA, "email": email, "password": password,
            }).status_code, 200)
        self.captcha.return_value = Mock(is_valid=False, error_codes=["synthetic"])
        self.assertEqual(self.client.post(path, {
            **CAPTCHA, "email": self.user.email, "password": PASSWORD,
        }).status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.captcha.return_value = Mock(is_valid=True, action="login", extra_data={"score": 1})
        self.assertEqual(self.client.post(path, {
            **CAPTCHA, "email": self.user.email, "password": PASSWORD,
        }).status_code, 302)
        self.assertEqual(self.client.get(url("user_logout")).status_code, 405)
        self.assertIn(SESSION_KEY, self.client.session)
        self.assertEqual(self.client.post(url("user_logout")).status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_inactive_session_loses_access_and_non_staff_cannot_enter_admin(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 302)
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.client.get(url("update_password")).status_code, 302)
        self.assertEqual(self.client.get(reverse("vps_app:panel_user")).status_code, 302)

    def test_staff_with_change_user_permission_cannot_escalate(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.user.user_permissions.add(Permission.objects.get(codename="change_user"))
        self.client.force_login(self.user)
        change = reverse("admin:users_user_change", args=[self.user.pk])
        self.assertEqual(self.client.post(change, {"is_superuser": "on"}).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:users_user_add")).status_code, 403)
        self.assertFalse(User.objects.get(pk=self.user.pk).is_superuser)

    def test_superuser_creation_uses_hash_and_admin_password_widget(self):
        root = User.objects.create_superuser(
            "Admin", "Sintético", "root@example.invalid", level=self.level.pk, password=PASSWORD,
        )
        self.client.force_login(root)
        self.assertEqual(self.client.get(reverse("admin:users_user_add")).status_code, 200)
        response = self.client.get(reverse("admin:users_user_change", args=[root.pk]))
        self.assertContains(response, 'href="../password/"')
        self.assertNotContains(response, root.password)
        self.assertEqual(self.client.get(reverse("admin:users_user_delete", args=[self.other.pk])).status_code, 403)

    def test_recovery_response_is_generic_and_excludes_inactive_users(self):
        locations = [
            self.recover(address)["Location"]
            for address in (self.user.email, self.inactive.email, "missing@example.invalid")
        ]
        self.assertEqual(locations, [url("user_change_password")] * 3)
        self.assertEqual(len(mail.outbox), 1)
        self.assertFalse(VerificationCode.objects.filter(user=self.inactive).exists())

    def test_reset_requires_issuing_session_correct_user_and_single_use(self):
        old_session = Client()
        old_session.force_login(self.user)
        self.recover(self.user.email)
        code = self.latest_code()
        self.assertEqual(self.reset(code, client=Client()).status_code, 200)
        self.assertEqual(self.reset(code, target=self.other.pk).status_code, 200)
        self.assertEqual(self.reset(code).status_code, 302)
        self.assertEqual(self.reset(code).status_code, 200)
        self.assertIsNone(authenticate(email=self.user.email, password=PASSWORD))
        self.assertEqual(authenticate(email=self.user.email, password=NEW_PASSWORD), self.user)
        self.assertTrue(User.objects.get(pk=self.other.pk).check_password(PASSWORD))
        self.assertEqual(old_session.get(url("update_password")).status_code, 302)

    def test_reissue_throttles_and_invalidates_prior_code_and_session(self):
        self.recover(self.user.email)
        old_code = self.latest_code()
        self.recover(self.user.email)
        self.assertEqual(len(mail.outbox), 1)
        VerificationCode.objects.filter(user=self.user).update(issued_at=timezone.now() - RESEND_DELAY)
        new_client = Client()
        self.recover(self.user.email, new_client)
        new_code = self.latest_code()
        self.assertNotEqual(old_code, new_code)
        self.assertEqual(self.reset(new_code).status_code, 200)
        self.assertEqual(self.reset(old_code, new_client).status_code, 200)
        self.assertEqual(self.reset(new_code, new_client).status_code, 302)

    def test_expired_activation_can_be_reissued_and_cannot_reset_password(self):
        with transaction.atomic():
            code, _ = issue_code(self.inactive, ACTIVATE)
        VerificationCode.objects.filter(user=self.inactive).update(issued_at=timezone.now() - CODE_TTL)
        path = url("user_verification", pk=self.inactive.pk)
        self.assertEqual(self.client.post(path, {"validation_code": code}).status_code, 200)
        self.recover(self.inactive.email)
        activation_code = self.latest_code()
        self.assertEqual(self.reset(activation_code).status_code, 200)
        self.assertEqual(self.client.post(path, {"validation_code": activation_code}).status_code, 302)
        self.recover(self.inactive.email)
        self.assertEqual(self.reset(activation_code).status_code, 200)
        self.assertEqual(self.reset(self.latest_code()).status_code, 302)

    def test_expired_recovery_and_exhausted_attempts_cannot_change_password(self):
        self.recover(self.user.email)
        code = self.latest_code()
        VerificationCode.objects.filter(user=self.user).update(issued_at=timezone.now() - CODE_TTL)
        self.assertEqual(self.reset(code).status_code, 200)
        self.recover(self.user.email)
        code = self.latest_code()
        for _ in range(MAX_FAILURES):
            self.assertEqual(self.reset("!!!!!!").status_code, 200)
        self.assertEqual(VerificationCode.objects.get(user=self.user).failures, MAX_FAILURES)
        self.assertEqual(self.reset(code).status_code, 200)
        self.assertTrue(User.objects.get(pk=self.user.pk).check_password(PASSWORD))

    def test_authenticated_change_requires_current_password_and_revokes_reset(self):
        self.recover(self.user.email)
        code = self.latest_code()
        self.client.force_login(self.user)
        path = url("update_password")
        data = {"password1": NEW_PASSWORD, "password2": NEW_PASSWORD, "password3": "bad"}
        self.assertEqual(self.client.post(path, data).status_code, 200)
        self.assertEqual(self.client.post(path, {**data, "password3": PASSWORD}).status_code, 302)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertFalse(VerificationCode.objects.filter(user=self.user).exists())
        self.assertEqual(self.reset(code).status_code, 200)
        self.assertEqual(authenticate(email=self.user.email, password=NEW_PASSWORD), self.user)

    def test_sensitive_posts_require_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        for name in ("user_logout", "update_password", "user_email_password", "user_change_password"):
            self.assertEqual(client.post(url(name)).status_code, 403)


class CodeConcurrencyTests(TransactionTestCase):
    def test_two_concurrent_posts_consume_activation_once(self):
        level = Level.objects.create(account_level="0", min_balance=0, max_balance=1000, price=10)
        user = make_user(level, "race@example.invalid", active=False)
        with transaction.atomic():
            code, _ = issue_code(user, ACTIVATE)
        path = url("user_verification", pk=user.pk)
        barrier = Barrier(2)

        def activate():
            try:
                barrier.wait(timeout=10)
                return Client().post(path, {"validation_code": code}).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: activate(), range(2)))
        self.assertCountEqual(results, [200, 302])
        self.assertTrue(User.objects.get(pk=user.pk).is_active)
        self.assertFalse(VerificationCode.objects.filter(user=user).exists())

import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.hashers import check_password
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import RedirectURLMixin
from django.db import IntegrityError, transaction
from django.shortcuts import redirect
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic import View
from django.views.generic.edit import FormView

from applications.payments.environment import PaymentEnvironment, payment_environment

from .codes import ACTIVATE, RESET, issue_code, verify_code
from .forms import (
    ChangePasswordForm, EmailPasswordForm, UpdatePasswordForm, UserLoginForm,
    UserRegisterForm, VerificationForm, validate_new_password,
)
from .function import create_mail, notification_admin_by_mail, send_notice
from .models import Level, User, VerificationCode


RESET_SESSION = "fortuna_password_reset"
LOGIN_URL = reverse_lazy("users_app:user_login")
INVALID_CODE = "El código no es válido o ha caducado. Solicite uno nuevo."
CODE_DELIVERY_FAILED = "No pudimos enviar el código. Espera un minuto y vuelve a solicitarlo."
logger = logging.getLogger(__name__)


def notify_admin(subject, user):
    send_notice(notification_admin_by_mail, subject, f"ID de usuario: {user.pk}")


def send_code(user, purpose, code):
    if purpose == ACTIVATE:
        subject = "CÓDIGO DE VERIFICACIÓN"
        context = {
            "message_context": "Necesitas este código para verificar el correo electrónico.",
            "activation_path": reverse("users_app:user_verification", kwargs={"pk": user.pk}),
            "site_origin": settings.PAYMENT_RETURN_ORIGIN,
        }
    else:
        subject = "RECUPERACIÓN DE CUENTA"
        context = {"message_context": "Necesitas este código para cambiar la contraseña."}
    mail = create_mail(user.email, subject, "users/send-verification.html", {
        **context, "validation_code": code,
    })
    return send_notice(mail.send)


@method_decorator([sensitive_post_parameters(), never_cache], name="dispatch")
class AccountFormView(FormView):
    success_url = LOGIN_URL


class UserRegisterView(AccountFormView):
    template_name = "users/register.html"
    form_class = UserRegisterForm

    def form_valid(self, form):
        data = form.cleaned_data
        try:
            with transaction.atomic():
                user = User.objects.create_user(
                    data["name"], data["last_name"], data["email"],
                    Level.objects.get(account_level="0"), data["password1"],
                    sandbox_buyer=settings.MANUAL_SANDBOX and payment_environment() in {
                        PaymentEnvironment.SANDBOX, PaymentEnvironment.SIMULATED,
                    }
                    and (settings.SANDBOX_BUYER_EMAILS is None
                         or data["email"].casefold() in settings.SANDBOX_BUYER_EMAILS),
                )
                code, _ = issue_code(user, ACTIVATE)
        except (Level.DoesNotExist, Level.MultipleObjectsReturned):
            logger.error("El registro requiere exactamente un nivel inicial de usuario.")
            form.add_error(None, "El registro no está disponible temporalmente.")
            return self.form_invalid(form)
        except IntegrityError:
            if not User.objects.filter(email=data["email"]).exists():
                raise
            form.add_error("email", "Ya existe una cuenta con este correo electrónico.")
            return self.form_invalid(form)

        if not send_code(user, ACTIVATE, code):
            messages.error(self.request, CODE_DELIVERY_FAILED)
        notify_admin("NUEVA CUENTA DE USUARIO", user)
        return redirect("users_app:user_verification", pk=user.pk)


class UserLoginView(RedirectURLMixin, AccountFormView):
    template_name = "users/login.html"
    form_class = UserLoginForm
    success_url = reverse_lazy("vps_app:panel_user")

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "request": self.request}

    def get_context_data(self, **kwargs):
        return super().get_context_data(next=self.get_redirect_url(), **kwargs)

    def get_success_url(self):
        return self.get_redirect_url() or str(self.success_url)

    def form_valid(self, form):
        login(self.request, form.user)
        return super().form_valid(form)


class LogoutView(View):
    def post(self, request, *args, **kwargs):
        logout(request)
        return redirect(LOGIN_URL)


class UpdatePasswordView(LoginRequiredMixin, AccountFormView):
    template_name = "users/update-password.html"
    form_class = UpdatePasswordForm
    login_url = LOGIN_URL

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "user": self.request.user}

    def form_valid(self, form):
        with transaction.atomic():
            user = User.objects.select_for_update().filter(pk=self.request.user.pk, is_active=True).first()
            if user is None or not check_password(form.cleaned_data["password3"], user.password):
                form.add_error("password3", "La contraseña anterior no es correcta.")
                return self.form_invalid(form)
            user.set_password(form.cleaned_data["password1"])
            user.save(update_fields=["password"])
            VerificationCode.objects.filter(user=user, purpose=RESET).delete()

        logout(self.request)
        messages.success(self.request, "Se ha cambiado la contraseña, inicie sesión.")
        notify_admin("USUARIO HA CAMBIADO SU CONTRASEÑA", user)
        return super().form_valid(form)


class CodeVerificationView(AccountFormView):
    template_name = "users/code-verification.html"
    form_class = VerificationForm

    def form_valid(self, form):
        with transaction.atomic():
            user = User.objects.select_for_update().filter(pk=self.kwargs["pk"]).first()
            challenge = verify_code(user, ACTIVATE, form.cleaned_data["validation_code"])
            if challenge is None:
                form.add_error("validation_code", INVALID_CODE)
                return self.form_invalid(form)
            user.is_active = True
            user.save(update_fields=["is_active"])
            challenge.delete()

        messages.success(self.request, "Se ha verificado el correo electrónico, ya puede iniciar sesión.")
        notify_admin("SE HA VERIFICADO UNA CUENTA DE USUARIO", user)
        return super().form_valid(form)


class RecoverAccountView(AccountFormView):
    template_name = "users/forgot-password.html"
    form_class = EmailPasswordForm
    success_url = reverse_lazy("users_app:user_change_password")

    def form_valid(self, form):
        email = form.cleaned_data["email"]
        issued = None
        session = None
        with transaction.atomic():
            users = User.objects.select_for_update()
            user = users.filter(email=email).first() or users.filter(email=email.lower()).first()
            if user is not None:
                current = VerificationCode.objects.filter(user=user).first()
                purpose = RESET if user.is_active else ACTIVATE
                eligible = user.has_usable_password() and (
                    user.is_active or (current is not None and current.purpose == ACTIVATE)
                )
                if eligible:
                    issued = issue_code(user, purpose, current)
                    previous = self.request.session.get(RESET_SESSION)
                    if purpose == RESET:
                        if issued:
                            session = [user.pk, issued[1]]
                        elif previous == [user.pk, str(current.request_id)]:
                            session = previous

        self.request.session[RESET_SESSION] = session
        if issued:
            sent = send_code(user, purpose, issued[0])
            if (
                settings.MANUAL_SANDBOX and user.email.isascii()
                and user.email.lower() in settings.MANUAL_SMTP_RECIPIENTS
            ):
                if sent:
                    messages.success(self.request, "Se envió un código al correo autorizado.")
                else:
                    messages.error(self.request, CODE_DELIVERY_FAILED)
        return super().form_valid(form)


class ChangePasswordView(AccountFormView):
    template_name = "users/change-password.html"
    form_class = ChangePasswordForm

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "user": None}

    def form_valid(self, form):
        target = self.request.session.get(RESET_SESSION)
        with transaction.atomic():
            user = None
            if target and self.kwargs.get("pk", target[0]) == target[0]:
                user = User.objects.select_for_update().filter(pk=target[0]).first()
            challenge = verify_code(
                user, RESET, form.cleaned_data["validation_code"], target[1] if target else None,
            )
            if challenge is None:
                form.add_error("validation_code", INVALID_CODE)
                return self.form_invalid(form)
            validate_new_password(form, user)
            if form.errors:
                return self.form_invalid(form)
            user.set_password(form.cleaned_data["password1"])
            user.save(update_fields=["password"])
            challenge.delete()

        self.request.session.pop(RESET_SESSION, None)
        messages.success(self.request, "Se ha cambiado la contraseña, inicie sesión.")
        notify_admin("USUARIO HA CAMBIADO SU CONTRASEÑA", user)
        return super().form_valid(form)

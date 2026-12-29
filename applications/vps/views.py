from datetime import timedelta
from django.conf import settings
from django.views.generic import View, TemplateView, DeleteView, FormView
# importar formularios
from .forms import CreateAccountMt5Form
#
from django.http import JsonResponse
from django.contrib.auth.mixins import LoginRequiredMixin
from django.urls import reverse_lazy
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from django.core.paginator import Paginator
from django.contrib import messages
#  importar modelos
from applications.vps.models import ARCHIVED, AccountMt5, AccountManagement, AccountOperation
from applications.users.models import User
from applications.payments.models import PaymentAttempt, VpsPayment, TraderPayment
from applications.payments.environment import service_transactions
from applications.payments.products import operational_subscription, outstanding_mt5
from applications.payments.additional_plans import PLAN_NAMES, cancel_additional_plan, plan_summary
from applications.payments.protocol import InvalidPayment
from fortuna_303.business_time import business_date
# imortar funciones
from .functions import trading_history, active_buttons_time
from .metaapi import archive_mt5_account, pending_actions, provision_mt5, reconnect_mt5_account
from .service_environment import account_remote_allowed, service_user_allowed, trading_backend
from .notifications import notify_subscription_cancelled

# Create your views here.

class PanelUserView(LoginRequiredMixin, TemplateView):
    template_name = 'vps/panel-user.html'
    login_url = reverse_lazy('users_app:user_login')

    def get_context_data(self, **kwargs):
        id_user = self.request.user.id

        context = super(PanelUserView, self).get_context_data(**kwargs)
        context['form_mt5'] = CreateAccountMt5Form()
        context['accounts'] = AccountMt5.objects.get_account_mt5(id_user)
        context["pending_vps_checkout"] = PaymentAttempt.objects.filter(
            user_id=id_user, service="first-payment", target_payment_id=0, status=PaymentAttempt.Status.OPEN,
        ).first()

        # Mostramos mensajes avisando de nuevos importes en el panel de usuario
        trader_payment = TraderPayment.objects.unpaid_trader_payments(self.request.user.id)
        vps_payment = VpsPayment.objects.unpaid_vps_payments(self.request.user.id)
        if vps_payment or trader_payment:
            messages.add_message(request=self.request, level=messages.WARNING, message='Tienes importes que pagar en la página de pagos.')
            # Usamos un for para que no siga agregando el mismo mensaje cada vez que envie una solicitud por fecth
            # No se como funciona que un for pare esto pero lo importante es que funciona.
            for message in messages.get_messages(self.request):  
                pass
            
        # Agregamos el estado de copytrading a la pagina de panel de control
        context['copytrading'] = False
        context['vps'] = False
        mode = trading_backend()
        permitted = service_user_allowed(self.request.user)
        subscribed = permitted and operational_subscription(self.request.user)
        can_unsubscribe = can_cancel_subscription(self.request.user)
        context["can_unsubscribe"] = can_unsubscribe
        context["can_operate_mt5"] = subscribed
        context["simulated_trading"] = mode == "simulated" and permitted
        for account in context["accounts"]:
            account.can_manage = can_unsubscribe and account_remote_allowed(account)
        if context['accounts'] and subscribed:
            account = context['accounts'][0]
            if account.status == '1' and account.can_manage:
                context['copytrading'] = True
        # Agregamos el estado de vps a la pagina de panel de control
        paid_vps = service_transactions(VpsPayment.objects.filter(status="Pagado", id_user=id_user)).order_by("-pk").first()
        if paid_vps and subscribed:
            disconnection_date = paid_vps.expiration + timedelta(days=5)
            today = business_date()
            if today <= disconnection_date:
                context['vps'] = True
        

        # Verificando la fecha y hora que deben estar habilitados los boton de borrar cuenta mt5
        context['active'] = active_buttons_time()

        # Paginando los registros de la tabla ganancias semanales
        list_manamegent = AccountManagement.objects.get_account_management(id_user)
        paginator1 = Paginator(list_manamegent, 10)
        page = self.request.GET.get('page') or self.request.GET.get('profits_page')
        context['profits'] = paginator1.get_page(page)
        context['profits_pages'] = paginator1.num_pages
        
        # Paginando los trades de la cuenta madre
        history = trading_history() if mode == "test" or subscribed else None
        context["mother_history_available"] = isinstance(history, list)
        paginator2 = Paginator(history if isinstance(history, list) else [], 10)
        context['operations'] = paginator2.get_page(self.request.GET.get('page2') or self.request.GET.get('mother_page'))
        context['operations_pages'] = paginator2.num_pages

        operations = AccountOperation.objects.filter(
            id_account_mt5__id_user_id=id_user,
        ).order_by("-id")
        paginator3 = Paginator(operations, 10)
        context["operations2"] = paginator3.get_page(self.request.GET.get("page3") or self.request.GET.get("operations_page"))
        context["operations2_pages"] = paginator3.num_pages

        return context

    # Enviamos los datos a cambiar con fecth
    def render_to_response(self, context, **response_kwargs):
        if self.request.GET.get('page'):
            data = list(context['profits'].object_list.values())
            for register in data:
                register.pop('id_user_id') # borrando dato innecesario
            return JsonResponse({'profits': data, 'total_pages': context['profits_pages']})

        elif self.request.GET.get('page2'):
            data = list(context['operations'])
            return JsonResponse({'operations': data, 'total_pages': context['operations_pages']})

        elif self.request.GET.get('page3'):
            data = list(context['operations2'].object_list.values())
            for register in data:
                register.pop('id_account_mt5_id') # borrando dato innecesario
                register.pop('id') # borrando dato innecesario
            return JsonResponse({'operations2': data, 'total_pages': context['operations2_pages']})
        
        else:
            response_kwargs.setdefault('content_type', self.content_type)
            return self.response_class(
                request=self.request,
                template=self.get_template_names(),
                context=context,
                using=self.template_engine,
                **response_kwargs
            )


class AdditionalPlansView(LoginRequiredMixin, TemplateView):
    template_name = 'vps/additional-plans.html'
    login_url = reverse_lazy('users_app:user_login')

    def get_context_data(self, **kwargs):
        attempts = PaymentAttempt.objects.filter(
            user=self.request.user, target_payment_id=0, status=PaymentAttempt.Status.OPEN,
            service__in=["forex-plan", "stock-plan"],
        )
        pending = {attempt.plan or "stock": attempt for attempt in attempts}
        return super().get_context_data(pending_plans=pending, **kwargs)



class AdditionalPlanCancellationView(LoginRequiredMixin, View):
    login_url = reverse_lazy("users_app:user_login")

    def get(self, request, plan):
        if plan not in PLAN_NAMES:
            raise Http404
        summary = plan_summary(request.user, plan)
        if not summary or not summary["can_cancel"]:
            return redirect("vps_app:additional_plans")
        from django.shortcuts import render
        return render(request, "vps/confirmation-plan-cancellation.html", {"plan": summary})

    def post(self, request, plan):
        if plan not in PLAN_NAMES:
            raise Http404
        try:
            changed = cancel_additional_plan(request.user.pk, plan)
        except InvalidPayment as error:
            messages.error(request, str(error))
        else:
            if changed:
                messages.success(request, "Tu plan no se renovará. Conservas el acceso hasta terminar el período pagado.")
        return redirect("vps_app:additional_plans")


PANEL_URL = reverse_lazy("vps_app:panel_user")
LOGIN_URL = reverse_lazy("users_app:user_login")


def lock_active_user(request):
    return get_object_or_404(User.objects.select_for_update(), pk=request.user.pk, is_active=True)


def can_cancel_subscription(user):
    return service_user_allowed(user) and user.subscriber and (
        not settings.MANUAL_SANDBOX or operational_subscription(user)
    )


@method_decorator(sensitive_post_parameters(), name="dispatch")
class CreateAccounMt5View(LoginRequiredMixin, FormView):
    form_class = CreateAccountMt5Form
    success_url = PANEL_URL
    login_url = LOGIN_URL
    http_method_names = ["post", "options"]

    def form_invalid(self, form):
        messages.error(self.request, "Revise los datos de la cuenta MT5.")
        return redirect(PANEL_URL)

    def form_valid(self, form):
        user = self.request.user
        data = form.cleaned_data
        if provision_mt5(user, data["login"], data["password"], data["server"], self.request):
            messages.success(self.request, "La cuenta ha sido creada y conectada con éxito.")
        else:
            messages.error(self.request, "La cuenta no se pudo crear.")
        return super().form_valid(form)


class DeleteAccountMt5View(LoginRequiredMixin, DeleteView):
    template_name = "vps/delete-account-mt5.html"
    model = AccountMt5
    success_url = PANEL_URL
    login_url = LOGIN_URL
    http_method_names = ["get", "head", "post", "options"]

    def get_queryset(self):
        return AccountMt5.objects.get_account_mt5(self.request.user.pk)

    def post(self, request, *args, **kwargs):
        account = self.get_object()
        if archive_mt5_account(
            account, request.user, check=lambda user: not user.due_payments and active_buttons_time(),
        ):
            messages.success(request, "La cuenta se ha desvinculado con éxito.")
        else:
            messages.error(request, "No se pudo confirmar la desvinculación de la cuenta MT5.")
        return redirect(PANEL_URL)


class ReconnectMt5Account(LoginRequiredMixin, View):
    login_url = LOGIN_URL

    def post(self, request, pk=None):
        user = request.user
        accounts = AccountMt5.objects.get_account_mt5(user.pk)
        if pk is None:
            eligible = list(accounts.filter(status="0", reconnect=True)[:2])
            if len(eligible) != 1:
                raise Http404
            account, = eligible
        else:
            account = get_object_or_404(accounts, pk=pk)

        if reconnect_mt5_account(account, user, request):
            messages.success(request, "La cuenta se ha reconectado con éxito.")
        else:
            messages.error(request, "No se pudo reconectar la cuenta MT5.")
        return redirect(PANEL_URL)


class ConfirmationUnsubscribeView(LoginRequiredMixin, TemplateView):
    template_name = "vps/confirmation-unsubscribe.html"
    login_url = LOGIN_URL


class UnsubscriberView(LoginRequiredMixin, View):
    login_url = LOGIN_URL

    def post(self, request):
        user = request.user
        if not can_cancel_subscription(user):
            return redirect(PANEL_URL)
        for account in list(AccountMt5.objects.get_account_mt5(user.pk)):
            if not archive_mt5_account(account, user):
                messages.error(request, "No se pudo completar la baja. Puede volver a intentarlo.")
                return redirect(PANEL_URL)

        with transaction.atomic():
            user = lock_active_user(request)
            if (not can_cancel_subscription(user) or pending_actions(user).exists()
                    or AccountMt5.objects.get_account_mt5(user.pk).exists()):
                return redirect(PANEL_URL)

            VpsPayment.objects.vps_payments_by_status("Pagar", user.pk).update(status="Cancelado")
            user.subscriber = False
            user.due_payments = outstanding_mt5(user)
            user.save(update_fields=["subscriber", "due_payments"])
            transaction.on_commit(lambda: notify_subscription_cancelled(user, "VPS + Copytrading"))

        messages.success(request, "Se ha dado de baja con éxito.")
        return redirect(PANEL_URL)

from datetime import date, timedelta
from django.views.generic import View, TemplateView, DeleteView, FormView
# importar formularios
from .forms import CreateAccountMt5Form
#
from django.http import JsonResponse
from django.contrib.auth.mixins import LoginRequiredMixin
from django.urls import reverse_lazy
from django.db import connection, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from django.core.paginator import Paginator
from django.contrib import messages
#  importar modelos
from applications.vps.models import ARCHIVED, AccountMt5, AccountManagement, AccountOperation
from applications.users.models import User
from applications.payments.models import VpsPayment, TraderPayment
# imortar funciones
from .functions import trading_history, active_buttons_time
from .metaapi import archive_mt5_account, provision_mt5, reconnect_mt5_account
from applications.users.function import notification_admin_by_mail, create_mail, send_notice

# Create your views here.

class PanelUserView(LoginRequiredMixin, TemplateView):
    template_name = 'vps/panel-user.html'
    login_url = reverse_lazy('users_app:user_login')

    def get_context_data(self, **kwargs):
        id_user = self.request.user.id

        context = super(PanelUserView, self).get_context_data(**kwargs)
        context['form_mt5'] = CreateAccountMt5Form
        context['accounts'] = AccountMt5.objects.get_account_mt5(id_user)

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
        if context['accounts'] and self.request.user.subscriber == True:
            status = context['accounts'][0].status
            if status == '1':
                context['copytrading'] = True
        # Agregamos el estado de vps a la pagina de panel de control
        unpaid_payment_vps = VpsPayment.objects.vps_payments_by_status(status="Pagado", id_user=id_user).order_by('-id')
        if unpaid_payment_vps and self.request.user.subscriber == True:
            disconnection_date = unpaid_payment_vps[0].expiration + timedelta(days=5)
            today = date.today()
            if today <= disconnection_date:
                context['vps'] = True
        

        # Verificando la fecha y hora que deben estar habilitados los boton de borrar cuenta mt5
        context['active'] = active_buttons_time()

        # Paginando los registros de la tabla ganancias semanales
        list_manamegent = AccountManagement.objects.get_account_management(id_user)
        paginator1 = Paginator(list_manamegent, 10)
        page = self.request.GET.get('page')
        context['profits'] = paginator1.get_page(page)
        context['profits_pages'] = paginator1.num_pages
        
        # Paginando los trades de la cuenta madre
        data = trading_history()
        if data == None:
            context['operations'] = []
        else:
            list_trades = data
            paginator2 = Paginator(list_trades, 10)
            page2 = self.request.GET.get('page2')
            context['operations'] = paginator2.get_page(page2)
            context['operations_pages'] = paginator2.num_pages

        operations = AccountOperation.objects.filter(
            id_account_mt5__id_user_id=id_user,
        ).order_by("-id")
        paginator3 = Paginator(operations, 10)
        context["operations2"] = paginator3.get_page(self.request.GET.get("page3"))
        context["operations2_pages"] = paginator3.num_pages

        # Agregamos un range para que se muestre una cantidad especifica de botones en el paginador en html.
        context['range'] = range(1, 9)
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



PANEL_URL = reverse_lazy("vps_app:panel_user")
LOGIN_URL = reverse_lazy("users_app:user_login")


def lock_active_user(request):
    return get_object_or_404(User.objects.select_for_update(), pk=request.user.pk, is_active=True)


@method_decorator(sensitive_post_parameters(), name="dispatch")
class CreateAccounMt5View(LoginRequiredMixin, FormView):
    form_class = CreateAccountMt5Form
    success_url = PANEL_URL
    login_url = LOGIN_URL
    http_method_names = ["post", "options"]

    def form_invalid(self, form):
        messages.error(self.request, "Revise los datos de la cuenta MT5.")
        return redirect(PANEL_URL)

    @transaction.atomic
    def form_valid(self, form):
        user = lock_active_user(self.request)
        if not user.subscriber or user.due_payments or AccountMt5.objects.get_account_mt5(user.pk).exists():
            messages.error(self.request, "No puede agregar una cuenta MT5 en este momento.")
            return redirect(PANEL_URL)

        data = form.cleaned_data
        # Serialize new claims for the same trading login across different owners.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                [f'fortuna303.mt5.login:{data["login"]}'],
            )
        if AccountMt5.objects.filter(
            login__regex=f'^0*{data["login"]}$', server__iexact=data["server"],
        ).exclude(status=ARCHIVED).exists():
            messages.error(self.request, "No se pudo agregar la cuenta MT5.")
            return redirect(PANEL_URL)

        remote_id = provision_mt5(user, data["login"], data["password"], data["server"], self.request)
        if remote_id:
            AccountMt5.objects.create_account_mt5(
                data["login"], data["password"], data["server"], remote_id, "1", False, user,
            )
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

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        user = lock_active_user(request)
        account = self.get_object(self.get_queryset().select_for_update())
        if not user.subscriber or user.due_payments or not active_buttons_time():
            messages.error(request, "No puede eliminar la cuenta MT5 en este momento.")
        elif archive_mt5_account(account, user):
            messages.success(request, "La cuenta se ha desvinculado con éxito.")
        else:
            messages.error(request, "No se pudo confirmar la desvinculación de la cuenta MT5.")
        return redirect(PANEL_URL)


class ReconnectMt5Account(LoginRequiredMixin, View):
    login_url = LOGIN_URL

    @transaction.atomic
    def post(self, request, pk=None):
        user = lock_active_user(request)
        accounts = AccountMt5.objects.get_account_mt5(user.pk).select_for_update()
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
        with transaction.atomic():
            user = lock_active_user(request)
            if not user.subscriber:
                return redirect(PANEL_URL)

            accounts = AccountMt5.objects.get_account_mt5(user.pk).select_for_update()
            for account in accounts:
                if not archive_mt5_account(account, user):
                    messages.error(request, "No se pudo completar la baja. Puede volver a intentarlo.")
                    return redirect(PANEL_URL)

            user.subscriber = False
            user.save(update_fields=["subscriber"])
            VpsPayment.objects.vps_payments_by_status("Pagar", user.pk).update(status="Cancelado")

        messages.success(request, "Se ha dado de baja con éxito.")
        mail = create_mail(user.email, "SE HA DADO DE BAJA DE VPS+COPYTRADING", "vps/notify-unsubscribe.html", {})
        send_notice(mail.send)
        send_notice(notification_admin_by_mail, "UN USUARIO SE DIO DE BAJA", f"ID de usuario: {user.pk}")
        return redirect(PANEL_URL)

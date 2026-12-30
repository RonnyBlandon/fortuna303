from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import logging
import re

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.urls import reverse

from applications.payments.functions import expiration_vps
from applications.payments.additional_plans import period_cancellation
from applications.payments.environment import buyer_allowed, can_use_transaction, payment_environment
from applications.payments.models import ForexPlanPayment, StockPlanPayment, TraderPayment, VpsPayment
from applications.payments.products import FOREX, operational_subscription, outstanding_mt5, pending_payments
from applications.payments.protocol import TraderPaymentOwnershipConflict
from applications.users.models import User
from applications.vps.metaapi import (
    confirm_removal, finish_action, pending_actions, report_pending, reserve_action,
    same_account, unique_remote_reference,
)
from applications.vps.models import ARCHIVED, AccountManagement, AccountMt5, Mt5Action
from applications.vps.service_environment import account_remote_allowed, service_user_allowed, trading_backend
from fortuna_303.business_time import business_now
from fortuna_303.settings.secrets import get_secret

from .funtions_panel_user import LOCAL_ZONE, trading_week


logger = logging.getLogger(__name__)
SERVICES = {
    VpsPayment: "VPS + COPYTRADING",
    TraderPayment: "GESTIÓN DE CUENTAS MT5",
    ForexPlanPayment: "FOREX PLAN",
    StockPlanPayment: "STOCK PLAN - PAQUETE ANUAL",
}
SUSPENSIONS = {Mt5Action.Kind.VPS, Mt5Action.Kind.TRADER}


def weekly_close(period_end):
    value = settings.WEEKLY_TRADING_CLOSE
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("Configure WEEKLY_TRADING_CLOSE con la hora autorizada del viernes (HH:MM de Honduras).")
    return datetime.combine(period_end, time.fromisoformat(value), LOCAL_ZONE)


def notify(user, subject, body):
    try:
        payments_url = settings.PAYMENT_RETURN_ORIGIN + reverse("payments_app:payments")
        if not send_mail(
            subject, f"Hola {user.get_full_name()}\n\n{body}\n\n{payments_url}",
            get_secret("EMAIL"), [user.email],
        ):
            logger.warning("No se entregó un aviso del job de pagos.")
    except Exception:
        logger.error("Falló un aviso del job de pagos. Usuario local %s.", user.pk)


def bill_notice(user, model, plan):
    service = SERVICES[model]
    if model is ForexPlanPayment:
        service += " - " + dict(ForexPlanPayment._meta.get_field("plan_type").choices)[plan]
    body = f"Ya puede realizar el pago de {service}."
    if model is VpsPayment:
        body += " La cuenta MT5 se desconecta al sexto día después de vencer el período ya pagado si la renovación sigue pendiente."
    if model is TraderPayment:
        body += " La cuenta MT5 se desconecta si se acumulan dos pagos de gestión pendientes."
    transaction.on_commit(lambda: notify(user, f"PAGO DE {service}", body))


@transaction.atomic
def add_renewals(user_id, model, today):
    user = User.objects.select_for_update().get(pk=user_id)
    if (not user.is_active or not buyer_allowed(user, payment_environment())
            or (model is VpsPayment and not operational_subscription(user))):
        return
    payments = model.objects.filter(id_user=user)
    plans = FOREX if model is ForexPlanPayment else ("",)
    for plan in plans:
        history = payments.filter(plan_type=plan) if plan else payments
        previous = history.order_by("-pk").first()
        if not previous or previous.status != "Pagado" or not can_use_transaction(previous) or previous.expiration > today:
            continue
        if model in (ForexPlanPayment, StockPlanPayment) and period_cancellation(user, plan or "stock", previous):
            continue
        if history.filter(status="Pagar").exists():
            continue
        expiration = expiration_vps(previous.expiration)
        extra = {}
        if model is VpsPayment:
            total = user.level.price
        elif model is ForexPlanPayment:
            total = FOREX[plan][0]
            extra["plan_type"] = plan
        else:
            total = 797
            expiration = previous.expiration + relativedelta(years=1)
        if history.filter(created_date=previous.expiration, expiration=expiration).exists():
            continue
        model.objects.create(
            id_user=user, created_date=previous.expiration, expiration=expiration, total=total,
            status="Pagar", **extra,
        )
        bill_notice(user, model, plan)


@transaction.atomic
def add_trader_payment(user_id, now, cutoff):
    week = trading_week(now)
    period_end = week.date() + timedelta(days=5)
    if now <= cutoff or cutoff.date() != period_end:
        return
    user = User.objects.select_for_update().get(pk=user_id)
    if not service_user_allowed(user):
        return
    conflicts = list(TraderPayment.objects.with_conflicting_owner().filter(
        Q(id_user=user, expiration=period_end) |
        Q(id_management__id_user=user, id_management__end_date=period_end),
    ).values_list("pk", "id_management_id"))
    if conflicts:
        for payment_id, management_id in conflicts:
            logger.error(
                "Titularidad inconsistente en cierre semanal. usuario=%s pago=%s gestión=%s período=%s",
                user.pk, payment_id, management_id, period_end,
            )
        raise TraderPaymentOwnershipConflict()
    if (not operational_subscription(user)
            or not AccountMt5.objects.filter(id_user=user).exclude(status=ARCHIVED).exists()):
        return
    if TraderPayment.objects.filter(id_user=user, expiration=period_end).exists():
        return
    summaries = list(
        AccountManagement.objects.select_for_update().filter(id_user=user, end_date=period_end).order_by("pk")[:2]
    )
    if len(summaries) != 1:
        logger.warning("Gestión ausente o ambigua. Usuario local %s, período %s.", user.pk, period_end)
        return False
    management = summaries[0]
    if TraderPayment.objects.filter(id_management=management).exists():
        return
    accounts = list(AccountMt5.objects.select_for_update().filter(id_user=user, status="1")[:2])
    account = accounts[0] if len(accounts) == 1 else None
    synced = account.history_synced_at.replace(tzinfo=UTC) if account and account.history_synced_at else None
    if (account is None or management.source_account_id != account.pk or management.start_date != week.date()
            or not synced or not cutoff < synced <= now or trading_week(synced) != week
            or not account_remote_allowed(account)
            or not unique_remote_reference(account.id_client_metaapi, account.pk)
            or pending_actions(user).exists()
            or Mt5Action.objects.filter(
                account=account, kind=Mt5Action.Kind.RECONNECT, finished_at__gt=account.history_synced_at,
            ).exists()):
        logger.warning("Gestión pendiente de sincronización final o revisión. Usuario local %s, período %s.",
                       user.pk, period_end)
        return False
    total = management.net_profit / 2 if management.net_profit > Decimal("0.01") else Decimal(0)
    TraderPayment.objects.create(
        id_user=user, id_management=management, created_date=management.start_date,
        expiration=management.end_date, total=total, status="Pagar" if total else "Pagado",
    )
    bill_notice(user, TraderPayment, "")


def has_overdue_debt(user, kind, today):
    if kind == Mt5Action.Kind.VPS:
        # La renovación comienza en el vencimiento del período previamente pagado.
        # Los cinco días de gracia no se cuentan desde el final del nuevo período.
        return pending_payments(VpsPayment, user).filter(created_date__lt=today - timedelta(days=5)).exists()
    periods = pending_payments(TraderPayment, user).filter(
        id_management__end_date__lte=today, expiration=F("id_management__end_date"),
        created_date=F("id_management__start_date"),
    ).order_by().values("id_management__end_date").distinct()
    return len(list(periods[:2])) == 2


def suspend_user(user_id, kind, today, *, reconcile_only=False):
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user_id)
        if not service_user_allowed(user):
            return True
        action = pending_actions(user).first()
        new = action is None
        if new:
            from applications.payments.refund_service import refund_disconnect_due
            refund_suspension = kind == Mt5Action.Kind.VPS and refund_disconnect_due(user)
            if reconcile_only or (not refund_suspension and
                    (not operational_subscription(user) or not has_overdue_debt(user, kind, today))):
                return True
            accounts = list(AccountMt5.objects.select_for_update().filter(id_user=user, status="1")[:2])
            if not accounts:
                return True
            if (len(accounts) != 1 or not account_remote_allowed(accounts[0])
                    or not unique_remote_reference(accounts[0].id_client_metaapi, accounts[0].pk)):
                logger.error("Suspensión MT5 omitida por vínculos ambiguos. Usuario local %s.", user.pk)
                return False
            action = reserve_action(user, kind, account=accounts[0])
        elif action.kind in SUSPENSIONS:
            account = AccountMt5.objects.select_for_update().filter(pk=action.account_id).first()
            if not same_account(action, account):
                report_pending(action)
                return False
        else:
            return True

    if not confirm_removal(action, new=new):
        return False

    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user_id)
        action = Mt5Action.objects.select_for_update().get(pk=action.pk)
        if action.finished_at:
            return True
        account = AccountMt5.objects.select_for_update().filter(pk=action.account_id).first()
        if not same_account(action, account):
            report_pending(action)
            return False
        due = outstanding_mt5(user)
        account.status = "0"
        account.reconnect = operational_subscription(user) and not due
        account.save(update_fields=["status", "reconnect"])
        user.due_payments = due
        user.save(update_fields=["due_payments"])
        finish_action(action)
        service = SERVICES[VpsPayment if action.kind == Mt5Action.Kind.VPS else TraderPayment]
        from applications.payments.refund_service import refund_disconnect_due
        if action.kind == Mt5Action.Kind.VPS and refund_disconnect_due(user):
            body = "Se desconectó su cuenta MT5 tras finalizar el período de servicio reembolsado."
        else:
            body = f"Se desconectó su cuenta MT5 por falta de pago de {service}. "
            body += "Puede solicitar la reconexión en el panel cuando sus pagos estén al día."
        transaction.on_commit(lambda: notify(user, "CUENTA METATRADER 5 DESCONECTADA", body))
    return True


def run_for_users(users, handler, *args):
    failed = 0
    for user_id in users.order_by("pk").values_list("pk", flat=True).iterator(chunk_size=100):
        try:
            if handler(user_id, *args) is False:
                failed += 1
        except Exception:
            failed += 1
            logger.error("Falló %s. Usuario local %s.", handler.__name__, user_id)
    return failed


def job_users(buyer_id):
    users = User.objects.all()
    if buyer_id is not None:
        return users.filter(pk=buyer_id)
    if trading_backend() == "simulated":
        raise ValueError("Indica el comprador Sandbox para ejecutar el proceso.")
    return users


def run_twice_daily(*, buyer_id=None):
    today = business_now().date()
    users = job_users(buyer_id)
    subscribers = users.filter(is_active=True, subscriber=True)
    failed = run_for_users(subscribers, add_renewals, VpsPayment, today)
    failed += run_for_users(suspension_candidates(users, subscribers), suspend_user, Mt5Action.Kind.VPS, today)
    for model in (ForexPlanPayment, StockPlanPayment):
        customers = users.filter(is_active=True).filter(Exists(model.objects.filter(id_user=OuterRef("pk"))))
        failed += run_for_users(customers, add_renewals, model, today)
    return failed


def suspension_candidates(users, subscribers):
    connected = AccountMt5.objects.filter(id_user=OuterRef("pk"), status="1")
    pending = Mt5Action.objects.filter(
        user=OuterRef("pk"), finished_at__isnull=True, kind__in=SUSPENSIONS,
    )
    from applications.payments.models import PaymentRefund
    refunds = PaymentRefund.objects.filter(attempt__user_id=OuterRef("pk"),
        attempt__service__in=("first-payment", "renewal-vps"), status="completed",
        attempt__environment=payment_environment())
    return (subscribers.filter(Exists(connected)) | users.filter(Exists(pending))
            | users.filter(subscriber=False).filter(Exists(connected), Exists(refunds)))


def run_friday(*, buyer_id=None):
    users = job_users(buyer_id)
    now = business_now()
    today = now.date()
    period_end = trading_week(now).date() + timedelta(days=5)
    try:
        cutoff = weekly_close(period_end)
    except ValueError as error:
        logger.error("%s", error)
        return 1
    if now <= cutoff:
        return 0
    subscribers = users.filter(is_active=True, subscriber=True)
    candidates = suspension_candidates(users, subscribers)
    return run_for_users(subscribers | candidates, close_week_for_user, now, cutoff)


def close_week_for_user(user_id, now, cutoff):
    try:
        result = add_trader_payment(user_id, now, cutoff)
    except TraderPaymentOwnershipConflict:
        return False
    if result is False:
        # Conservar acceso al historial hasta el cierre. Los retiros ya iniciados se concilian por lectura.
        suspend_user(user_id, Mt5Action.Kind.TRADER, now.date(), reconcile_only=True)
        return False
    return suspend_user(user_id, Mt5Action.Kind.TRADER, now.date())

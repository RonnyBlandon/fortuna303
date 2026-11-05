from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import logging
import re

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q

from applications.payments.functions import expiration_vps
from applications.payments.models import ForexPlanPayment, StockPlanPayment, TraderPayment, VpsPayment
from applications.payments.products import FOREX, outstanding_mt5, pending_payments
from applications.payments.protocol import TraderPaymentOwnershipConflict
from applications.users.models import User
from applications.vps.metaapi import (
    confirm_removal, finish_action, pending_actions, report_pending, reserve_action,
    same_account, unique_remote_reference,
)
from applications.vps.models import ARCHIVED, AccountManagement, AccountMt5, Mt5Action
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


def business_now():
    return datetime.now(LOCAL_ZONE)


def weekly_close(period_end):
    value = settings.WEEKLY_TRADING_CLOSE
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("Configure WEEKLY_TRADING_CLOSE con la hora autorizada del viernes (HH:MM de Honduras).")
    return datetime.combine(period_end, time.fromisoformat(value), LOCAL_ZONE)


def notify(user, subject, body):
    try:
        send_mail(
            subject, f"Hola {user.get_full_name()}\n\n{body}\n\nhttps://fortuna303.com/payments/",
            get_secret("EMAIL"), [user.email],
        )
    except Exception:
        logger.error("Falló un aviso del job de pagos. Usuario local %s.", user.pk)


def bill_notice(user, model, plan):
    service = SERVICES[model]
    if model is ForexPlanPayment:
        service += " - " + dict(ForexPlanPayment._meta.get_field("plan_type").choices)[plan]
    body = f"Ya puede realizar el pago de {service}."
    if model is VpsPayment:
        body += " La cuenta MT5 se desconecta si pasan más de 5 días tras el vencimiento con el importe pendiente."
    if model is TraderPayment:
        body += " La cuenta MT5 se desconecta si se acumulan dos pagos de gestión pendientes."
    transaction.on_commit(lambda: notify(user, f"PAGO DE {service}", body))


@transaction.atomic
def add_renewals(user_id, model, today):
    user = User.objects.select_for_update().get(pk=user_id)
    if not user.is_active or (model is VpsPayment and not user.subscriber):
        return
    payments = model.objects.filter(id_user=user)
    plans = FOREX if model is ForexPlanPayment else ("",)
    for plan in plans:
        history = payments.filter(plan_type=plan) if plan else payments
        previous = history.order_by("-pk").first()
        if not previous or previous.status != "Pagado" or previous.expiration > today:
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
    if (not user.is_active or not user.subscriber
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
        return pending_payments(VpsPayment, user).filter(expiration__lt=today - timedelta(days=5)).exists()
    periods = pending_payments(TraderPayment, user).filter(
        id_management__end_date__lte=today, expiration=F("id_management__end_date"),
        created_date=F("id_management__start_date"),
    ).order_by().values("id_management__end_date").distinct()
    return len(list(periods[:2])) == 2


def suspend_user(user_id, kind, today, *, reconcile_only=False):
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user_id)
        action = pending_actions(user).first()
        new = action is None
        if new:
            if reconcile_only or not user.is_active or not user.subscriber or not has_overdue_debt(user, kind, today):
                return True
            accounts = list(AccountMt5.objects.select_for_update().filter(id_user=user, status="1")[:2])
            if not accounts:
                return True
            if len(accounts) != 1 or not unique_remote_reference(accounts[0].id_client_metaapi, accounts[0].pk):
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
        account.reconnect = user.is_active and user.subscriber and not due
        account.save(update_fields=["status", "reconnect"])
        user.due_payments = due
        user.save(update_fields=["due_payments"])
        finish_action(action)
        service = SERVICES[VpsPayment if action.kind == Mt5Action.Kind.VPS else TraderPayment]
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


def run_twice_daily():
    today = business_now().date()
    subscribers = User.objects.filter(is_active=True, subscriber=True)
    failed = run_for_users(subscribers, add_renewals, VpsPayment, today)
    failed += run_for_users(suspension_candidates(subscribers), suspend_user, Mt5Action.Kind.VPS, today)
    for model in (ForexPlanPayment, StockPlanPayment):
        users = User.objects.filter(is_active=True).filter(Exists(model.objects.filter(id_user=OuterRef("pk"))))
        failed += run_for_users(users, add_renewals, model, today)
    return failed


def suspension_candidates(subscribers):
    connected = AccountMt5.objects.filter(id_user=OuterRef("pk"), status="1")
    pending = Mt5Action.objects.filter(
        user=OuterRef("pk"), finished_at__isnull=True, kind__in=SUSPENSIONS,
    )
    return subscribers.filter(Exists(connected)) | User.objects.filter(Exists(pending))


def run_friday():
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
    subscribers = User.objects.filter(is_active=True, subscriber=True)
    candidates = suspension_candidates(subscribers)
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

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from applications.users.models import User
from applications.vps.service_environment import service_user_allowed, trading_backend
from fortuna_303.manual import check_manual_identity
from scripts_de_fortuna303.funtions_panel_user import history_and_profit
from scripts_de_fortuna303.funtions_payment import run_friday, run_twice_daily


JOBS = {"history": history_and_profit, "renewals": run_twice_daily, "weekly": run_friday}


class Command(BaseCommand):
    help = "Ejecuta un proceso programado para un comprador autorizado de development."

    def add_arguments(self, parser):
        parser.add_argument("job", choices=JOBS)
        parser.add_argument("--buyer", required=True)

    def handle(self, *args, **options):
        if trading_backend() != "simulated":
            raise CommandError("Este comando requiere el Sandbox de development.")
        check_manual_identity(connection)
        email = options["buyer"].strip().casefold()
        try:
            buyer = User.objects.get(email__iexact=email)
        except (User.DoesNotExist, User.MultipleObjectsReturned):
            raise CommandError("Se requiere una única cuenta autorizada.") from None
        if buyer.email.casefold() != email or not service_user_allowed(buyer):
            raise CommandError("El comprador no está autorizado.")
        if JOBS[options["job"]](buyer_id=buyer.pk):
            raise CommandError("El proceso dejó errores o acciones pendientes de revisión.")
        self.stdout.write(self.style.SUCCESS("Proceso Sandbox completado."))

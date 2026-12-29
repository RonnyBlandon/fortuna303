from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from applications.users.models import User
from applications.vps.service_environment import trading_backend
from fortuna_303.manual import check_manual_identity


class Command(BaseCommand):
    help = "Habilita una cuenta existente y autorizada para compras y trading simulado en development."

    def add_arguments(self, parser):
        parser.add_argument("--buyer", required=True)

    def handle(self, *args, **options):
        if trading_backend() != "simulated":
            raise CommandError("Este comando requiere el Sandbox de development.")
        email = options["buyer"].strip().casefold()
        if settings.SANDBOX_BUYER_EMAILS is not None and email not in settings.SANDBOX_BUYER_EMAILS:
            raise CommandError("La cuenta debe figurar en FORTUNA_SANDBOX_BUYERS.")
        check_manual_identity(connection)

        with transaction.atomic():
            try:
                buyer = User.objects.select_for_update().get(email__iexact=email)
            except (User.DoesNotExist, User.MultipleObjectsReturned):
                raise CommandError("Se requiere una única cuenta existente para el correo autorizado.") from None
            if buyer.email.casefold() != email or buyer.is_staff or buyer.is_superuser or not buyer.has_usable_password():
                raise CommandError("Se requiere una cuenta de comprador con contraseña utilizable.")
            if not buyer.sandbox_buyer:
                buyer.sandbox_buyer = True
                buyer.save(update_fields=["sandbox_buyer"])

        self.stdout.write(self.style.SUCCESS("Cuenta existente habilitada para Sandbox."))
        if not buyer.is_active:
            self.stdout.write("Solicita un código en Recuperar cuenta y completa la activación por correo.")

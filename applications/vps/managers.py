from django.db import models
from .functions import encrypt_password

class AccountMt5Manager(models.Manager):
   """ Procedimientos para cuentas mt5 """

   def create_account_mt5(self, login, password, server, id_client_metaapi, status, reconnect, id_user):
      encrypted = encrypt_password(password=password)

      account = self.model(
         login=login,
         password=encrypted.decode("ascii"),
         server=server,
         id_client_metaapi=id_client_metaapi,
         status=status,
         reconnect=reconnect,
         id_user=id_user
      )
      account.save(using=self.db)
      return account

   def update_status_account_mt5(self, id: int, status: str, id_client_metaapi: str, reconnect: bool):
      account = self.filter(id=id)
      account.update(status=status, id_client_metaapi=id_client_metaapi, reconnect=reconnect)
      return account

   def get_account_mt5(self, id):
      from .models import ARCHIVED

      return self.filter(id_user=id).exclude(status=ARCHIVED).order_by("pk")


class AccountManagementManager(models.Manager):
   """ Procedimientos para AccountManagement """

   def get_account_management(self, id_user):
      management = self.filter(id_user=id_user).order_by('-id')
      return management

   def last_management_by_user(self, id_user):
      management = self.filter(id_user=id_user).last()
      if management:
         return management[0]
      else:
         return None

class AccountOperationManager(models.Manager):
   """ Procedimientos para AccountManagement """

   def get_account_operations(self, id):
      operations = self.filter(id_account_mt5=id).order_by('-id')
      return operations

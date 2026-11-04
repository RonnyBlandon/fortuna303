from django.db import models
from django.contrib.auth.models import BaseUserManager
# import models

class UserManager(BaseUserManager, models.Manager):

    def get_by_natural_key(self, username):
        try:
            return super().get_by_natural_key(username)
        except self.model.DoesNotExist:
            return super().get_by_natural_key(username.lower())

    def _create_user(self, name, last_name, email, account_level, password, is_staff, is_superuser, is_active, **extra_fields):
        user = self.model(
            name=name,
            last_name=last_name,
            email=email,
            level=account_level,
            subscriber=False,
            due_payments=False,
            is_staff=is_staff,
            is_superuser=is_superuser,
            is_active=is_active,
            **extra_fields
        )
        user.set_password(password)
        user.save(using=self.db)
        return user


    def create_user(self, name, last_name, email, account_level, password, **extra_fields):
        return self._create_user(name, last_name, email, account_level, password, False, False, False, **extra_fields)


    def create_superuser(self, name, last_name, email, account_level=None, password=None, *, level=None, **extra_fields):
        from .models import Level

        if account_level is None:
            account_level = Level.objects.using(self.db).get(pk=level)
        return self._create_user(name, last_name, email, account_level, password, True, True, True, **extra_fields)


    def get_level_user(self, id):
        user = self.get(id=id)
        level = user.level
        return level


    def update_user_due_payments(self, id_user: int, due_payments: bool):
        user = self.filter(id=id_user)
        user.update(due_payments=due_payments)
        return user


    def get_id_customer_stripe(self, id_user: int):
        user = self.get(id=id_user)
        id_customer = user.id_customer_stripe
        if id_customer:
            return id_customer

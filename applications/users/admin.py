from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import AdminUserCreationForm, UserChangeForm

from .models import Level, User, VerificationCode


class FortunaUserCreationForm(AdminUserCreationForm):
    class Meta(AdminUserCreationForm.Meta):
        model = User
        fields = ("email", "name", "last_name", "level")


class FortunaUserChangeForm(UserChangeForm):
    class Meta(UserChangeForm.Meta):
        model = User
        fields = "__all__"


class SuperuserWriteMixin:
    def has_add_permission(self, request):
        return request.user.is_superuser and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(User)
class FortunaUserAdmin(SuperuserWriteMixin, UserAdmin):
    form = FortunaUserChangeForm
    add_form = FortunaUserCreationForm
    list_display = ("id", "get_full_name", "email", "is_active", "subscriber", "due_payments")
    search_fields = ("name", "last_name", "email")
    list_filter = ("is_active", "subscriber", "due_payments")
    ordering = ("email",)
    readonly_fields = ("id_customer_stripe", "sandbox_buyer")
    fieldsets = (
        (None, {"fields": ("email", "password", "name", "last_name")}),
        ("Servicio", {"fields": ("level", "subscriber", "due_payments", "id_customer_stripe", "sandbox_buyer")}),
        ("Permisos", {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")}),
    )
    add_fieldsets = (
        (None, {"fields": ("email", "name", "last_name", "level", "usable_password", "password1", "password2")}),
    )

    def save_model(self, request, obj, form, change):
        if not change:
            obj.subscriber = False
            obj.due_payments = False
        super().save_model(request, obj, form, change)
        if change and "is_active" in form.changed_data:
            VerificationCode.objects.filter(user=obj).delete()


@admin.register(Level)
class LevelAdmin(SuperuserWriteMixin, admin.ModelAdmin):
    pass

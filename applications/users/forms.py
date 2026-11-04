from django import forms
from django.contrib.auth import authenticate, password_validation
from django.core.exceptions import ValidationError
from django_recaptcha.fields import ReCaptchaField
from django_recaptcha.widgets import ReCaptchaV3

from .models import User


def widget(widget_type, placeholder):
    return widget_type(attrs={"class": "form-register__input", "placeholder": placeholder})


def password_field(placeholder):
    return forms.CharField(strip=False, max_length=128, widget=widget(forms.PasswordInput, placeholder))


def validate_new_password(form, user):
    password = form.cleaned_data.get("password1")
    confirmation = form.cleaned_data.get("password2")
    if password is None or confirmation is None:
        return

    if password != confirmation:
        form.add_error("password2", "Las contraseñas no coinciden.")
        return

    if (
        any(char.isspace() for char in password)
        or not any(char.islower() for char in password)
        or not any(char.isupper() for char in password)
        or not any(char.isnumeric() for char in password)
    ):
        form.add_error("password2", "Use mayúsculas, minúsculas y números, sin espacios.")
    try:
        password_validation.validate_password(password, user)
    except ValidationError as error:
        form.add_error("password2", error)


class UserRegisterForm(forms.ModelForm):
    password1 = password_field("Contraseña")
    password2 = password_field("Repetir contraseña")
    captcha = ReCaptchaField(widget=ReCaptchaV3(action="register"))

    class Meta:
        model = User
        fields = ("name", "last_name", "email")
        widgets = {
            "name": widget(forms.TextInput, "Nombre"),
            "last_name": widget(forms.TextInput, "Apellido"),
            "email": widget(forms.EmailInput, "Correo electrónico"),
        }

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("Ya existe una cuenta con este correo electrónico.")
        return email

    def clean(self):
        data = super().clean()
        validate_new_password(self, User(
            name=data.get("name", ""),
            last_name=data.get("last_name", ""),
            email=data.get("email", ""),
        ))
        return data


class UserLoginForm(forms.Form):
    email = forms.CharField(max_length=60, widget=widget(forms.EmailInput, "Correo electrónico"))
    password = forms.CharField(strip=False, widget=widget(forms.PasswordInput, "Contraseña"))
    captcha = ReCaptchaField(widget=ReCaptchaV3(action="login"))

    def __init__(self, *args, request, **kwargs):
        self.request = request
        super().__init__(*args, **kwargs)

    def clean(self):
        data = super().clean()
        if not self.errors:
            self.user = authenticate(self.request, email=data["email"], password=data["password"])
            if self.user is None:
                raise forms.ValidationError("Los datos de usuario no son correctos.")
        return data


class NewPasswordForm(forms.Form):
    password1 = password_field("Contraseña nueva")
    password2 = password_field("Repetir contraseña nueva")

    def __init__(self, *args, user, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean(self):
        data = super().clean()
        validate_new_password(self, self.user)
        return data


class UpdatePasswordForm(NewPasswordForm):
    password3 = forms.CharField(strip=False, widget=widget(forms.PasswordInput, "Contraseña anterior"))


class VerificationForm(forms.Form):
    validation_code = forms.CharField(
        min_length=6, max_length=6, widget=widget(forms.TextInput, "Código de verificación"),
    )


class EmailPasswordForm(forms.Form):
    email = forms.EmailField(max_length=60, widget=widget(forms.EmailInput, "Correo electrónico"))
    captcha = ReCaptchaField(widget=ReCaptchaV3(action="recover"))


class ChangePasswordForm(NewPasswordForm, VerificationForm):
    pass

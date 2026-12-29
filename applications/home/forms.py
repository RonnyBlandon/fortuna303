from fortuna_303.manual import LocalCaptchaFormMixin
from django import forms
from django_recaptcha.fields import ReCaptchaField
from django_recaptcha.widgets import ReCaptchaV3


class ContactForm(LocalCaptchaFormMixin, forms.Form):
    # Campos de las contraseña para el formulario de registro de usuario
    name = forms.CharField(
        label="Nombre",
        required = True,
        widget = forms.TextInput(
            attrs= {
                'class': 'form__input--size',
                'placeholder': 'Nombre'
            }
        )
    )
    last_name = forms.CharField(
        label="Apellido",
        required = True,
        widget = forms.TextInput(
            attrs= {
                'class': 'form__input--size',
                'placeholder': 'Apellido'
            }
        )
    )
    email = forms.CharField(
        label="Correo electrónico",
        required = True,
        widget = forms.EmailInput(
            attrs= {
                'class': 'form__input',
                'placeholder': 'Correo Electrónico'
            }
        )
    )
    affair = forms.CharField(
        label="Asunto",
        required = True,
        widget = forms.TextInput(
            attrs= {
                'class': 'form__input',
                'placeholder': 'Asunto'
            }
        )
    )
    message = forms.CharField(
        label="Mensaje",
        required = True,
        widget = forms.Textarea(
            attrs= {
                'class': 'form__input',
                'placeholder': 'Mensaje'
            }
        )
    )
    captcha = ReCaptchaField(widget=ReCaptchaV3)


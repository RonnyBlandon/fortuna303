from django import forms

# models
from .models import AccountMt5

class CreateAccountMt5Form(forms.ModelForm):
    login = forms.RegexField(
        r"\A[0-9]{1,20}\Z",
        label="Usuario MT5",
        widget=forms.NumberInput(attrs={'class': 'form-register__input', 'placeholder': 'Usuario'}),
    )
    password = forms.CharField(
        label="Contraseña MT5",
        max_length=128, strip=False,
        widget=forms.PasswordInput(attrs={'class': 'form-register__input', 'placeholder': 'Contraseña'}),
    )

    class Meta:
        model = AccountMt5
        fields = ('login', 'password', 'server')
        widgets = {
            'server': forms.TextInput(
                attrs={'class': 'form-register__input', 'placeholder': 'Servidor'}
            )
        }

    def clean_login(self):
        login = self.cleaned_data["login"].lstrip("0")
        if not login:
            raise forms.ValidationError("Ingrese un usuario MT5 válido.")
        return login

from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.db import models
from .models import Usuario, Presente, Grupo, GrupoMembro


def _url_assume_https(campo, **kwargs):
    """Links digitados sem esquema viram https:// (padrao do Django 6)."""
    if isinstance(campo, models.URLField):
        kwargs.setdefault('assume_scheme', 'https')
    return campo.formfield(**kwargs)


def _username_livre(email):
    """Nome de usuário interno a partir do e-mail (o login é pelo e-mail)."""
    import re
    base = re.sub(r'[^\w.@+-]', '', (email or '').split('@')[0])[:120] or 'usuario'
    nome, n = base, 1
    while Usuario.objects.filter(username__iexact=nome).exists():
        n += 1
        nome = f'{base}{n}'
    return nome


class UsuarioRegistroForm(UserCreationForm):
    email = forms.EmailField(required=True, widget=forms.EmailInput(attrs={
        'class': 'form-control',
        'placeholder': 'seu@email.com',
        'autocomplete': 'email',
    }))
    first_name = forms.CharField(required=True, widget=forms.TextInput(attrs={
        'class': 'form-control',
        'placeholder': 'Seu nome',
        'autocomplete': 'given-name',
    }))
    last_name = forms.CharField(required=True, widget=forms.TextInput(attrs={
        'class': 'form-control',
        'placeholder': 'Seu sobrenome',
        'autocomplete': 'family-name',
    }))
    avatar = forms.CharField(required=False, widget=forms.HiddenInput(attrs={
        'id': 'avatar-input'
    }))
    foto = forms.ImageField(required=False, widget=forms.FileInput(attrs={
        'class': 'hidden',
        'id': 'foto-input',
        'accept': 'image/*'
    }))

    class Meta:
        model = Usuario
        # Sem "nome de usuário": o login é pelo e-mail e o username é gerado
        fields = ('email', 'first_name', 'last_name', 'password1', 'password2', 'avatar')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['password1'].widget.attrs.update({'class': 'form-control', 'autocomplete': 'new-password'})
        self.fields['password2'].widget.attrs.update({'class': 'form-control', 'autocomplete': 'new-password'})

    def save(self, commit=True):
        usuario = super().save(commit=False)
        if not usuario.username:
            usuario.username = _username_livre(self.cleaned_data.get('email'))
        if commit:
            usuario.save()
            self.save_m2m()
        return usuario


class EditarPerfilForm(forms.ModelForm):
    """Form para edição do perfil do usuário (sem alteração de senha)."""
    first_name = forms.CharField(required=True, label='Nome', widget=forms.TextInput(attrs={
        'class': 'form-control', 'placeholder': 'Seu nome', 'autocomplete': 'given-name'
    }))
    last_name = forms.CharField(required=True, label='Sobrenome', widget=forms.TextInput(attrs={
        'class': 'form-control', 'placeholder': 'Seu sobrenome', 'autocomplete': 'family-name'
    }))
    email = forms.EmailField(required=True, widget=forms.EmailInput(attrs={
        'class': 'form-control', 'placeholder': 'seu@email.com', 'autocomplete': 'email'
    }))
    telefone = forms.CharField(required=False, label='Telefone', widget=forms.TextInput(attrs={
        'class': 'form-control', 'placeholder': '(00) 00000-0000', 'type': 'tel',
        'inputmode': 'tel', 'autocomplete': 'tel'
    }))
    avatar = forms.CharField(required=False, widget=forms.HiddenInput(attrs={'id': 'avatar-input'}))
    foto = forms.ImageField(required=False, widget=forms.FileInput(attrs={
        'class': 'hidden', 'id': 'foto-input', 'accept': 'image/*'
    }))
    remover_foto = forms.BooleanField(required=False, widget=forms.HiddenInput(attrs={'id': 'remover-foto-input'}))

    class Meta:
        model = Usuario
        fields = ('first_name', 'last_name', 'email', 'telefone', 'username', 'avatar')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['username'].widget.attrs.update({'class': 'form-control'})

    def clean_email(self):
        email = self.cleaned_data['email']
        qs = Usuario.objects.filter(email__iexact=email).exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError('Este email já está em uso por outra conta.')
        return email

    def clean_username(self):
        username = self.cleaned_data['username']
        qs = Usuario.objects.filter(username__iexact=username).exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError('Este nome de usuário já está em uso.')
        return username


class LoginForm(forms.Form):
    email = forms.EmailField(widget=forms.EmailInput(attrs={
        'class': 'form-control',
        'placeholder': 'seu@email.com',
        'autocomplete': 'email',
    }))
    password = forms.CharField(widget=forms.PasswordInput(attrs={
        'class': 'form-control',
        'placeholder': 'Senha',
        'autocomplete': 'current-password',
    }))

class CampoPreco(forms.DecimalField):
    """Aceita o preço como as pessoas digitam: '59,90', 'R$ 1.299,90' ou '59.90'."""

    def to_python(self, value):
        if isinstance(value, str):
            texto = value.replace('R$', '').replace(' ', '').strip()
            if ',' in texto:
                texto = texto.replace('.', '').replace(',', '.')
            value = texto
        return super().to_python(value)


class PresenteForm(forms.ModelForm):
    url_imagem = forms.URLField(
        required=False,
        assume_scheme='https',
        label='URL da Imagem',
        widget=forms.URLInput(attrs={
            'class': 'input input-bordered w-full flex-1 min-w-0 rounded-xl',
            'placeholder': 'https://exemplo.com/imagem.jpg',
            'id': 'url-imagem-input'
        })
    )

    class Meta:
        model = Presente
        fields = ['descricao', 'url', 'preco', 'imagem']
        formfield_callback = _url_assume_https
        field_classes = {'preco': CampoPreco}
        widgets = {
            'descricao': forms.Textarea(attrs={
                'class': 'textarea textarea-bordered w-full rounded-xl text-base',
                'rows': 3,
                'placeholder': 'Descreva o presente...'
            }),
            'url': forms.URLInput(attrs={
                'class': 'input input-bordered w-full flex-1 min-w-0 rounded-xl',
                'placeholder': 'Cole aqui o link do produto'
            }),
            # Texto com teclado numérico: aceita vírgula, como no Brasil
            'preco': forms.TextInput(attrs={
                'class': 'input input-bordered w-full rounded-xl',
                'placeholder': '0,00',
                'inputmode': 'decimal',
                'autocomplete': 'off',
            }),
            'imagem': forms.FileInput(attrs={
                'class': 'form-control',
                'style': 'display: none;'
            })
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Garantir que URL não seja obrigatória
        self.fields['url'].required = False
        # Descricao e preco sao obrigatorios; a imagem e opcional. Se a busca
        # pelo link nao trouxer os dados, a pessoa preenche a mao.
        self.fields['descricao'].required = True
        self.fields['descricao'].error_messages['required'] = 'Informe a descrição do presente.'
        self.fields['preco'].required = True
        self.fields['preco'].error_messages['required'] = (
            'Informe o preço. Se a busca pelo link não trouxe, digite um valor aproximado.'
        )
        self.fields['preco'].widget.attrs.update({'min': '0.01', 'required': True})
        # Reordenar campos
        self.order_fields(['descricao', 'url_imagem', 'imagem', 'url', 'preco'])

    def clean_preco(self):
        preco = self.cleaned_data.get('preco')
        if preco is not None and preco <= 0:
            raise forms.ValidationError('O preço deve ser maior que zero.')
        return preco


class GrupoForm(forms.ModelForm):
    """Form para criacao e edicao de grupos"""
    url_imagem = forms.URLField(
        required=False,
        assume_scheme='https',
        label='URL da Imagem do Grupo',
        widget=forms.URLInput(attrs={
            'class': 'form-control',
            'placeholder': 'https://exemplo.com/logo-grupo.jpg',
            'id': 'grupo-url-imagem-input'
        })
    )

    class Meta:
        model = Grupo
        fields = ['nome', 'descricao']
        widgets = {
            'nome': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'Nome do grupo',
                'maxlength': 200
            }),
            'descricao': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 3,
                'placeholder': 'Descricao do grupo (opcional)'
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['descricao'].required = False
        self.order_fields(['nome', 'descricao', 'url_imagem'])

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


# DDDs em uso no Brasil (Anatel)
DDDS_VALIDOS = {
    11, 12, 13, 14, 15, 16, 17, 18, 19, 21, 22, 24, 27, 28,
    31, 32, 33, 34, 35, 37, 38, 41, 42, 43, 44, 45, 46, 47, 48, 49,
    51, 53, 54, 55, 61, 62, 63, 64, 65, 66, 67, 68, 69,
    71, 73, 74, 75, 77, 79, 81, 82, 83, 84, 85, 86, 87, 88, 89,
    91, 92, 93, 94, 95, 96, 97, 98, 99,
}

ERRO_TELEFONE = 'Informe o telefone com DDD, ex.: (31) 99999-9999.'


def normalizar_telefone(valor):
    """
    Telefone brasileiro no formato '(31) 99999-9999' (celular) ou
    '(31) 3333-4444' (fixo). Aceita como as pessoas digitam: com ou sem
    +55, zero do DDD, espaços, traços e parênteses.
    Lança ValidationError se o número não for um telefone válido.
    """
    import re
    digitos = re.sub(r'\D', '', valor or '')
    if len(digitos) in (12, 13) and digitos.startswith('55'):
        digitos = digitos[2:]
    if len(digitos) in (11, 12) and digitos.startswith('0'):
        digitos = digitos[1:]
    if len(digitos) not in (10, 11) or int(digitos[:2]) not in DDDS_VALIDOS:
        raise forms.ValidationError(ERRO_TELEFONE)
    ddd, numero = digitos[:2], digitos[2:]
    if len(numero) == 9 and numero[0] != '9':
        raise forms.ValidationError('Celular começa com 9 depois do DDD, ex.: (31) 99999-9999.')
    if len(numero) == 8 and numero[0] not in '2345':
        # 8 digitos comecando por 6-9: celular sem o 9 da frente
        raise forms.ValidationError('Celular tem 9 dígitos depois do DDD, ex.: (31) 99999-9999.')
    if len(set(numero)) == 1:
        raise forms.ValidationError(ERRO_TELEFONE)
    return f'({ddd}) {numero[:-4]}-{numero[-4:]}'


def separar_nome(nome_completo):
    """'Ana Maria Silva' -> ('Ana', 'Maria Silva'); 'Ana' -> ('Ana', '')"""
    partes = (nome_completo or '').split()
    if not partes:
        return '', ''
    return partes[0][:150], ' '.join(partes[1:])[:150]


class NomeETelefoneMixin(forms.Form):
    """Um campo só para o nome; telefone opcional, com o formato conferido quando preenchido."""
    nome = forms.CharField(required=True, max_length=300, label='Nome', widget=forms.TextInput(attrs={
        'class': 'form-control', 'placeholder': 'Ex.: Ana Silva', 'autocomplete': 'name',
        'autocapitalize': 'words',
    }))
    telefone = forms.CharField(required=False, max_length=20, label='Telefone', widget=forms.TextInput(attrs={
        'class': 'form-control', 'placeholder': '(31) 99999-9999', 'type': 'tel',
        'inputmode': 'tel', 'autocomplete': 'tel', 'data-mascara-telefone': '',
    }))

    def clean_nome(self):
        nome = ' '.join(self.cleaned_data['nome'].split())
        if not nome:
            raise forms.ValidationError('Informe seu nome.')
        return nome

    def clean_telefone(self):
        telefone = (self.cleaned_data.get('telefone') or '').strip()
        return normalizar_telefone(telefone) if telefone else ''

    def _aplicar_nome(self, usuario):
        usuario.first_name, usuario.last_name = separar_nome(self.cleaned_data.get('nome'))


class UsuarioRegistroForm(NomeETelefoneMixin, UserCreationForm):
    email = forms.EmailField(required=True, widget=forms.EmailInput(attrs={
        'class': 'form-control',
        'placeholder': 'seu@email.com',
        'autocomplete': 'email',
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
        # Sem "nome de usuário": o login é pelo e-mail e o username é gerado.
        # O nome vem num campo só e é separado em first_name/last_name.
        fields = ('email', 'telefone', 'password1', 'password2', 'avatar')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['password1'].widget.attrs.update({'class': 'form-control', 'autocomplete': 'new-password'})
        self.fields['password2'].widget.attrs.update({'class': 'form-control', 'autocomplete': 'new-password'})

    def _post_clean(self):
        # O nome entra antes da validação da senha (a senha não pode
        # parecer com o nome da pessoa)
        if 'nome' in self.cleaned_data:
            self._aplicar_nome(self.instance)
        super()._post_clean()

    def save(self, commit=True):
        usuario = super().save(commit=False)
        self._aplicar_nome(usuario)
        if not usuario.username:
            usuario.username = _username_livre(self.cleaned_data.get('email'))
        if commit:
            usuario.save()
            self.save_m2m()
        return usuario


class EditarPerfilForm(NomeETelefoneMixin, forms.ModelForm):
    """Form para edição do perfil do usuário (sem alteração de senha)."""
    email = forms.EmailField(required=True, widget=forms.EmailInput(attrs={
        'class': 'form-control', 'placeholder': 'seu@email.com', 'autocomplete': 'email'
    }))
    avatar = forms.CharField(required=False, widget=forms.HiddenInput(attrs={'id': 'avatar-input'}))
    foto = forms.ImageField(required=False, widget=forms.FileInput(attrs={
        'class': 'hidden', 'id': 'foto-input', 'accept': 'image/*'
    }))
    remover_foto = forms.BooleanField(required=False, widget=forms.HiddenInput(attrs={'id': 'remover-foto-input'}))

    class Meta:
        model = Usuario
        fields = ('email', 'telefone', 'avatar')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and not self.is_bound:
            self.initial['nome'] = self.instance.get_full_name()
            if self.instance.telefone:
                # Telefone salvo antes da validação: mostra já formatado, se der
                try:
                    self.initial['telefone'] = normalizar_telefone(self.instance.telefone)
                except forms.ValidationError:
                    pass

    def clean_email(self):
        email = self.cleaned_data['email']
        qs = Usuario.objects.filter(email__iexact=email).exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError('Este email já está em uso por outra conta.')
        return email

    def save(self, commit=True):
        usuario = super().save(commit=False)
        self._aplicar_nome(usuario)
        if commit:
            usuario.save()
        return usuario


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

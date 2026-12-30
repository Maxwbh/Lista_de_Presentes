from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout, authenticate
from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.utils.http import url_has_allowed_host_and_scheme
from django.contrib import messages
from django.db.models import Count, Prefetch, Q
from django.db import transaction
from django.http import JsonResponse, HttpResponse, HttpResponseForbidden, HttpResponseRedirect
from django.urls import reverse
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.conf import settings
from django.utils import timezone
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from .models import Usuario, Presente, Compra, Notificacao, SugestaoCompra, Grupo, GrupoMembro, PrecoHistorico, PesquisaPrecoLog, PushSubscription
from .forms import UsuarioRegistroForm, PresenteForm, LoginForm, GrupoForm, EditarPerfilForm
from .services import IAService
from .github_helper import criar_issue_falha_imagem
from . import rede
from .rede import EXTENSOES
from .imagens import otimizar_imagem, TAMANHO_MAXIMO_ENTRADA
import base64
import hmac
import re
import logging
import secrets
from datetime import timedelta
from urllib.parse import urlparse
from functools import wraps

logger = logging.getLogger(__name__)

# Colunas com a imagem em base64: as listagens so precisam da versao
CAMPOS_PESADOS_PRESENTE = ('imagem_base64', 'usuario__foto_base64')

def requer_superusuario(view_func):
    """
    Restringe a view a superusuarios. Sem login vai para a tela de login;
    logado sem ser superusuario recebe 403.
    """
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            from django.contrib.auth.views import redirect_to_login
            return redirect_to_login(request.get_full_path())
        if not request.user.is_superuser:
            return HttpResponseForbidden('Apenas administradores.')
        return view_func(request, *args, **kwargs)
    return _wrapped


def requer_grupo_ativo(view_func):
    """
    Decorator que verifica se o usuario tem um grupo ativo.
    Se nao tiver, redireciona para a pagina de selecao de grupo.
    """
    @wraps(view_func)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not request.user.grupo_ativo:
            messages.warning(request, 'Selecione ou crie um grupo para continuar.')
            return redirect('grupos_lista')
        return view_func(request, *args, **kwargs)
    return wrapper

def _nome_com_extensao(nome, content_type):
    """Troca a extensao do nome do arquivo pela do formato gravado."""
    base = (nome or '').rsplit('/', 1)[-1].split('?')[0]
    base = base.rsplit('.', 1)[0] if '.' in base else base
    return f"{(base or 'imagem')[:200]}.{EXTENSOES[content_type]}"


def converter_imagem_para_base64(imagem_file):
    """Converte um arquivo de imagem para base64, ja reduzida.

    O tipo vem do conteudo do arquivo (Pillow), nunca do que o navegador
    declarou; formatos fora da lista (ex.: SVG) sao recusados. A imagem e
    redimensionada e regravada (ver imagens.otimizar_imagem).
    """
    try:
        imagem_data = imagem_file.read(TAMANHO_MAXIMO_ENTRADA + 1)
        imagem_data, content_type = otimizar_imagem(imagem_data)
        if not content_type:
            logger.warning("Upload recusado: arquivo nao e uma imagem aceita")
            return None, None, None
        imagem_base64 = base64.b64encode(imagem_data).decode('utf-8')
        nome_arquivo = _nome_com_extensao(imagem_file.name, content_type)
        return imagem_base64, nome_arquivo, content_type
    except Exception as e:
        logger.error(f"Erro ao converter imagem para base64: {str(e)}")
        return None, None, None

def baixar_imagem_da_url(url):
    """Baixa uma imagem de uma URL e converte para base64"""
    import requests
    from urllib.parse import urlparse

    try:
        if not url or not url.strip():
            return None, None, None

        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'image/webp,image/apng,image/*,*/*;q=0.8',
        }

        response = rede.obter(url, headers=headers, timeout=15)
        response.raise_for_status()

        imagem_data = response.content
        if len(imagem_data) > TAMANHO_MAXIMO_ENTRADA:
            logger.warning("Imagem muito grande (> 15MB)")
            return None, None, None

        # O tipo vem do conteudo; o content-type informado pelo site nao vale.
        # A imagem e reduzida antes de ir para o banco.
        imagem_data, content_type = otimizar_imagem(imagem_data)
        if not content_type:
            logger.warning(f"URL nao devolveu uma imagem aceita: {url}")
            return None, None, None

        imagem_base64 = base64.b64encode(imagem_data).decode('utf-8')
        nome_arquivo = _nome_com_extensao(urlparse(url).path, content_type)

        logger.info(f"Imagem baixada da URL: {nome_arquivo} ({content_type})")
        return imagem_base64, nome_arquivo, content_type

    except requests.exceptions.RequestException as e:
        logger.error(f"Erro ao baixar imagem da URL {url}: {str(e)}")
        return None, None, None
    except Exception as e:
        logger.error(f"Erro inesperado ao baixar imagem: {str(e)}")
        return None, None, None

def health_check(request):
    """Health check endpoint para Render.com e outros serviços"""
    return HttpResponse("OK", status=200)

def registro_view(request):
    if request.method == 'POST':
        form = UsuarioRegistroForm(request.POST, request.FILES)
        if form.is_valid():
            usuario = form.save()
            # Processar foto se enviada
            if 'foto' in request.FILES:
                foto_data, _, foto_tipo = converter_imagem_para_base64(request.FILES['foto'])
                if foto_data:
                    usuario.foto_base64 = foto_data
                    usuario.foto_tipo = foto_tipo
                    usuario.save(update_fields=['foto_base64', 'foto_tipo'])
            # Ha dois backends em AUTHENTICATION_BACKENDS (ModelBackend e allauth),
            # entao o backend precisa ser explicito: sem ele o login() levanta
            # ValueError e o cadastro morre em erro 500.
            login(request, usuario, backend='django.contrib.auth.backends.ModelBackend')
            from .emails import agendar_boas_vindas
            agendar_boas_vindas(usuario)
            messages.success(request, 'Cadastro realizado com sucesso!')
            # Respeitar ?next= (ex.: convite de grupo aberto por quem ainda nao tem conta)
            from django.utils.http import url_has_allowed_host_and_scheme
            next_url = request.POST.get('next') or request.GET.get('next')
            if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
                return redirect(next_url)
            return redirect('dashboard')
    else:
        form = UsuarioRegistroForm()
    return render(request, 'presentes/registro.html', {'form': form})

@login_required
def editar_perfil_view(request):
    """Permite ao usuário editar seu perfil: dados, avatar e foto."""
    if request.method == 'POST':
        form = EditarPerfilForm(request.POST, request.FILES, instance=request.user)
        if form.is_valid():
            usuario = form.save()
            # Remover foto (volta a usar avatar emoji)
            if form.cleaned_data.get('remover_foto'):
                usuario.save(update_fields=usuario.limpar_imagem('foto_base64'))
            # Nova foto enviada
            elif 'foto' in request.FILES:
                foto_data, _, foto_tipo = converter_imagem_para_base64(request.FILES['foto'])
                if foto_data:
                    usuario.foto_base64 = foto_data
                    usuario.foto_tipo = foto_tipo
                    usuario.save(update_fields=['foto_base64', 'foto_tipo'])
            messages.success(request, 'Perfil atualizado com sucesso!')
            return redirect('editar_perfil')
    else:
        form = EditarPerfilForm(instance=request.user)
    return render(request, 'presentes/editar_perfil.html', {'form': form})

def login_view(request):
    if request.method == 'POST':
        form = LoginForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data['email']
            password = form.cleaned_data['password']
            usuario = authenticate(request, username=email, password=password)
            if usuario:
                login(request, usuario)
                if not request.POST.get('remember'):
                    # Sem "Lembrar-me" o login termina ao fechar o navegador
                    request.session.set_expiry(0)
                # Respeitar ?next= (ex.: links de convite de grupo abertos deslogado)
                from django.utils.http import url_has_allowed_host_and_scheme
                next_url = request.POST.get('next') or request.GET.get('next')
                if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
                    return redirect(next_url)
                return redirect('dashboard')
            else:
                messages.error(request, 'Email ou senha inválidos')
    else:
        form = LoginForm()
    return render(request, 'presentes/login.html', {'form': form})

@login_required
def logout_view(request):
    logout(request)
    return redirect('login')

def esqueceu_senha_view(request):
    """View para solicitar recuperação de senha"""
    from .emails import email_redefinicao_senha
    from .senha import email_configurado, link_redefinicao

    if not email_configurado():
        # Sem e-mail configurado o link nunca chegaria: orienta a pedir ao administrador
        return render(request, 'presentes/esqueceu_senha.html', {'email_indisponivel': True})

    if request.method == 'POST':
        email = request.POST.get('email', '').strip().lower()

        if not email:
            return render(request, 'presentes/esqueceu_senha.html', {
                'erro': 'Por favor, informe seu email.'
            })

        mensagem_sucesso = (f'Se o email {email} estiver cadastrado, você receberá as instruções de '
                            f'recuperação em breve. Verifique também sua caixa de spam.')
        usuario = Usuario.objects.filter(email=email).first()
        if not usuario:
            # Não revelar se o email existe ou não (segurança)
            logger.info(f"Tentativa de recuperação para email não cadastrado: {email}")
            return render(request, 'presentes/esqueceu_senha.html', {'mensagem_sucesso': mensagem_sucesso})

        reset_url = link_redefinicao(usuario, base_url=request.build_absolute_uri('/'))
        # Mesmo se o envio falhar, a mensagem e generica para nao revelar se o email existe
        email_redefinicao_senha(usuario, reset_url)

        return render(request, 'presentes/esqueceu_senha.html', {'mensagem_sucesso': mensagem_sucesso})

    return render(request, 'presentes/esqueceu_senha.html')

def redefinir_senha_view(request, token):
    """View para redefinir senha com token (link do e-mail ou gerado pelo administrador)"""
    from .senha import usuario_do_token

    usuario = usuario_do_token(token)
    if not usuario:
        return render(request, 'presentes/redefinir_senha.html', {
            'token_valido': False
        })

    if request.method == 'POST':
        nova_senha = request.POST.get('nova_senha', '')
        confirmar_senha = request.POST.get('confirmar_senha', '')

        # Validações
        if not nova_senha or not confirmar_senha:
            return render(request, 'presentes/redefinir_senha.html', {
                'token_valido': True,
                'erro': 'Por favor, preencha todos os campos.'
            })

        if nova_senha != confirmar_senha:
            return render(request, 'presentes/redefinir_senha.html', {
                'token_valido': True,
                'erro': 'As senhas não conferem.'
            })

        try:
            validate_password(nova_senha, user=usuario)
        except ValidationError as e:
            return render(request, 'presentes/redefinir_senha.html', {
                'token_valido': True,
                'erro': ' '.join(e.messages)
            })

        # Trocar a senha invalida o token: o link não pode ser usado de novo
        usuario.set_password(nova_senha)
        usuario.save()

        messages.success(request, 'Senha redefinida com sucesso! Faça login com sua nova senha.')
        logger.info(f"Senha redefinida para usuário {usuario.email}")
        return redirect('login')

    return render(request, 'presentes/redefinir_senha.html', {
        'token_valido': True
    })

@requer_grupo_ativo
def dashboard_view(request):
    grupo_ativo = request.user.grupo_ativo

    # Total de usuários do grupo
    total_usuarios = GrupoMembro.objects.filter(grupo=grupo_ativo).count()

    # Meus presentes ativos no grupo
    meus_presentes_ativos = Presente.objects.filter(
        grupo=grupo_ativo,
        usuario=request.user,
        status='ATIVO'
    ).count()

    # Total de presentes não comprados no grupo (todos os usuários)
    presentes_nao_comprados = Presente.objects.filter(
        grupo=grupo_ativo,
        status='ATIVO'
    ).count()

    # Notificações não lidas do grupo
    notificacoes_nao_lidas = Notificacao.objects.filter(
        grupo=grupo_ativo,
        usuario=request.user,
        lida=False
    ).count()

    # Presentes dos outros membros. Os do próprio usuário ficam de fora de
    # propósito: mostrar o que foi comprado para ele estragaria a surpresa.
    dos_outros = (Presente.objects.filter(grupo=grupo_ativo, status='ATIVO', usuario__ativo=True)
                  .exclude(usuario=request.user)
                  .select_related('usuario').defer(*CAMPOS_PESADOS_PRESENTE))

    limite_novidades = timezone.now() - timedelta(days=14)
    novidades = list(dos_outros.filter(data_cadastro__gte=limite_novidades).order_by('-data_cadastro')[:6])

    precos_em_queda = []
    for presente in dos_outros.prefetch_related('historico_precos')[:200]:
        temperatura = presente.temperatura()
        if temperatura['codigo'] == 'quente':
            presente.temperatura_atual = temperatura
            precos_em_queda.append(presente)
    precos_em_queda.sort(key=lambda p: p.temperatura_atual['variacao'])
    precos_em_queda = precos_em_queda[:6]

    # Membros com lista e nenhum presente comprado ainda (o próprio usuário não entra)
    no_grupo = Q(presentes__grupo=grupo_ativo)
    sem_presente = (Usuario.objects.filter(grupos_membro__grupo=grupo_ativo, ativo=True)
                    .exclude(pk=request.user.pk)
                    .annotate(total=Count('presentes', filter=no_grupo, distinct=True),
                              comprados=Count('presentes', filter=no_grupo & Q(presentes__status='COMPRADO'),
                                              distinct=True))
                    .filter(total__gt=0, comprados=0)
                    .defer('foto_base64')
                    .order_by('first_name')[:8])

    context = {
        'grupo': grupo_ativo,
        'total_usuarios': total_usuarios,
        'meus_presentes_ativos': meus_presentes_ativos,
        'presentes_nao_comprados': presentes_nao_comprados,
        'notificacoes_nao_lidas': notificacoes_nao_lidas,
        'novidades': novidades,
        'precos_em_queda': precos_em_queda,
        'sem_presente': sem_presente,
        'tem_presentes': Presente.objects.filter(grupo=grupo_ativo, usuario=request.user).exists(),
    }
    return render(request, 'presentes/dashboard.html', context)

@requer_grupo_ativo
def meus_presentes_view(request):
    grupo_ativo = request.user.grupo_ativo

    # Otimizar query com select_related para evitar N+1 - FILTRADO POR GRUPO
    presentes_list = Presente.objects.filter(
        grupo=grupo_ativo,
        usuario=request.user
    ).select_related('usuario').defer(*CAMPOS_PESADOS_PRESENTE).prefetch_related('sugestoes', 'historico_precos')

    # Estatísticas
    total_presentes = presentes_list.count()
    presentes_ativos = presentes_list.filter(status='ATIVO').count()
    presentes_comprados = presentes_list.filter(status='COMPRADO').count()

    # Paginação (40 presentes por página)
    paginator = Paginator(presentes_list, 40)
    page = request.GET.get('page', 1)

    try:
        presentes = paginator.page(page)
    except PageNotAnInteger:
        presentes = paginator.page(1)
    except EmptyPage:
        presentes = paginator.page(paginator.num_pages)

    context = {
        'presentes': presentes,
        'total_presentes': total_presentes,
        'presentes_ativos': presentes_ativos,
        'presentes_comprados': presentes_comprados,
    }

    return render(request, 'presentes/meus_presentes.html', context)

@requer_grupo_ativo
def adicionar_presente_view(request):
    if request.method == 'POST':
        form = PresenteForm(request.POST, request.FILES)
        if form.is_valid():
            presente = form.save(commit=False)
            presente.usuario = request.user
            presente.grupo = request.user.grupo_ativo  # Definir grupo automaticamente

            # Converter imagem para base64 se foi enviada via upload
            if 'imagem' in request.FILES:
                imagem_file = request.FILES['imagem']
                imagem_base64, nome_arquivo, content_type = converter_imagem_para_base64(imagem_file)

                if imagem_base64:
                    presente.imagem_base64 = imagem_base64
                    presente.imagem_nome = nome_arquivo
                    presente.imagem_tipo = content_type
                    # Limpar o campo antigo para economizar espaço
                    presente.imagem = None
                    logger.info(f"Imagem convertida para base64: {nome_arquivo}")

            # Se não houver imagem via upload, tentar baixar da URL (campo url_imagem do formulário)
            elif not presente.imagem_base64:
                url_imagem = request.POST.get('url_imagem', '').strip()
                if url_imagem:
                    logger.info(f"Tentando baixar imagem da URL: {url_imagem}")
                    imagem_base64, nome_arquivo, content_type = baixar_imagem_da_url(url_imagem)

                    if imagem_base64:
                        presente.imagem_base64 = imagem_base64
                        presente.imagem_nome = nome_arquivo
                        presente.imagem_tipo = content_type
                        presente.imagem = None
                        logger.info(f"Imagem baixada e convertida para base64: {nome_arquivo}")
                    else:
                        # Falha ao baixar imagem - marcar para criar issue no GitHub depois
                        logger.warning(f"Não foi possível baixar imagem da URL: {url_imagem}")
                        # Guardar info para criar issue depois (após salvar presente)
                        falha_imagem = {
                            'url': url_imagem,
                            'erro': "Falha ao baixar imagem da URL fornecida. Possíveis causas: URL inacessível, formato não suportado, timeout, restrições de CORS."
                        }
                else:
                    falha_imagem = None
            else:
                falha_imagem = None

            # Salvar presente
            presente.save()

            # Registrar preço de cadastro no histórico (temperatura de preços)
            if presente.preco:
                presente.registrar_preco(presente.preco, loja='Cadastro', fonte='cadastro')

            # Se houve falha no download da imagem, criar issue no GitHub
            if 'falha_imagem' in locals() and falha_imagem:
                try:
                    resultado_issue = criar_issue_falha_imagem(
                        presente=presente,
                        url_imagem=falha_imagem['url'],
                        erro_descricao=falha_imagem['erro'],
                        usuario=request.user
                    )

                    if resultado_issue and resultado_issue.get('success'):
                        issue_url = resultado_issue.get('issue_url')
                        issue_num = resultado_issue.get('issue_number')
                        logger.info(f"Issue #{issue_num} criada automaticamente: {issue_url}")
                        messages.info(
                            request,
                            f'⚠️ Imagem não pôde ser carregada. '
                            f'Uma <a href="{issue_url}" target="_blank">issue #{issue_num}</a> '
                            f'foi criada automaticamente para investigação.'
                        )
                except Exception as e:
                    logger.error(f"Erro ao criar issue no GitHub: {str(e)}")

            # Buscar precos em background (nao bloqueia o request)
            import threading
            def _buscar_precos_background(presente_id):
                try:
                    from presentes.models import Presente as PresenteModel
                    p = PresenteModel.objects.get(pk=presente_id)
                    IAService.buscar_sugestoes_reais(p)
                except Exception as e:
                    logger.error(f"Erro ao buscar precos em background: {e}")

            thread = threading.Thread(target=_buscar_precos_background, args=(presente.id,), daemon=True)
            thread.start()

            messages.success(request, 'Presente adicionado com sucesso! As sugestões de preço serão buscadas em seguida.')

            # "Salvar e adicionar outro": volta para um cadastro em branco
            if request.POST.get('depois') == 'outro':
                return redirect('adicionar_presente')
            return redirect('meus_presentes')
    else:
        # Vindo do compartilhamento pelo celular (/compartilhar/): ja preenche e busca
        inicial = {}
        url_compartilhada = request.GET.get('url', '').strip()[:500]
        if url_compartilhada.startswith(('http://', 'https://')):
            inicial['url'] = url_compartilhada
        descricao = request.GET.get('descricao', '').strip()[:200]
        if descricao:
            inicial['descricao'] = descricao
        form = PresenteForm(initial=inicial)
        return render(request, 'presentes/adicionar_presente.html', {
            'form': form,
            'buscar_automaticamente': 'url' in inicial,
            'meus_presentes_atuais': _meus_presentes_atuais(request.user),
        })
    return render(request, 'presentes/adicionar_presente.html', {
        'form': form, 'meus_presentes_atuais': _meus_presentes_atuais(request.user),
    })


def _meus_presentes_atuais(usuario):
    """Link e descrição dos presentes da pessoa no grupo, para avisar de repetição."""
    return [
        {'url': url or '', 'descricao': (descricao or '').strip().lower()}
        for url, descricao in Presente.objects.filter(
            usuario=usuario, grupo=usuario.grupo_ativo, status='ATIVO'
        ).values_list('url', 'descricao')
    ]



@requer_grupo_ativo
def editar_presente_view(request, pk):
    grupo_ativo = request.user.grupo_ativo
    presente = get_object_or_404(Presente, pk=pk, grupo=grupo_ativo, usuario=request.user)
    if request.method == 'POST':
        form = PresenteForm(request.POST, request.FILES, instance=presente)
        if form.is_valid():
            presente = form.save(commit=False)

            # Converter imagem para base64 se foi enviada uma nova via upload
            if 'imagem' in request.FILES:
                imagem_file = request.FILES['imagem']
                imagem_base64, nome_arquivo, content_type = converter_imagem_para_base64(imagem_file)

                if imagem_base64:
                    presente.imagem_base64 = imagem_base64
                    presente.imagem_nome = nome_arquivo
                    presente.imagem_tipo = content_type
                    # Limpar o campo antigo para economizar espaço
                    presente.imagem = None
                    logger.info(f"Imagem atualizada e convertida para base64: {nome_arquivo}")

            # Se não houver imagem via upload, tentar baixar da URL
            else:
                url_imagem = request.POST.get('url_imagem', '').strip()
                if url_imagem:
                    logger.info(f"Tentando baixar imagem da URL para edição: {url_imagem}")
                    imagem_base64, nome_arquivo, content_type = baixar_imagem_da_url(url_imagem)

                    if imagem_base64:
                        presente.imagem_base64 = imagem_base64
                        presente.imagem_nome = nome_arquivo
                        presente.imagem_tipo = content_type
                        presente.imagem = None
                        logger.info(f"Imagem baixada e convertida para base64: {nome_arquivo}")

            presente.save()

            # Registrar alteração de preço no histórico (temperatura de preços)
            if presente.preco:
                presente.registrar_preco(presente.preco, loja='Cadastro', fonte='cadastro')

            messages.success(request, 'Presente atualizado com sucesso!')
            return redirect('meus_presentes')
    else:
        form = PresenteForm(instance=presente)
    return render(request, 'presentes/editar_presente.html', {'form': form, 'presente': presente})

@requer_grupo_ativo
def deletar_presente_view(request, pk):
    grupo_ativo = request.user.grupo_ativo
    presente = get_object_or_404(Presente, pk=pk, grupo=grupo_ativo, usuario=request.user)
    if request.method == 'POST':
        presente.delete()
        messages.success(request, 'Presente excluído com sucesso!')
        return redirect('meus_presentes')
    return render(request, 'presentes/deletar_presente.html', {'presente': presente})

def _resposta_imagem(request, modelo, pk, campo_base64, tipo, versao, rotulo, caminho_storage=''):
    """Resposta HTTP para uma imagem guardada em base64.

    So serve os formatos da lista de permitidos (imagens antigas em SVG ou com
    tipo desconhecido ficam de fora) e manda cabecalhos que impedem o
    navegador de tratar o arquivo como pagina.

    A versao da imagem vira o ETag: se o navegador ja tem essa versao, a
    resposta e 304 sem ler o base64 do banco. Quando precisa, so a coluna da
    imagem e lida.

    Imagem no Supabase Storage: depois da mesma checagem de permissao (feita
    por quem chama), redireciona para uma URL assinada e temporaria do bucket
    privado; o arquivo sai do Storage, nao do banco.
    """
    content_type = (tipo or 'image/jpeg').split(';')[0].strip().lower()
    if content_type not in rede.TIPOS_IMAGEM_PERMITIDOS:
        logger.warning(f"Imagem {rotulo} com tipo nao permitido ({content_type}); nao sera servida")
        return HttpResponse('Imagem não encontrada', status=404)

    def _cabecalhos(resposta):
        resposta['X-Content-Type-Options'] = 'nosniff'
        resposta['Content-Security-Policy'] = "default-src 'none'; sandbox"
        # Com ?v= igual a versao atual a URL muda quando a imagem muda, entao
        # o navegador pode guardar por bastante tempo.
        if versao and request.GET.get('v') == versao:
            resposta['Cache-Control'] = 'private, max-age=2592000, immutable'
        else:
            resposta['Cache-Control'] = 'private, max-age=86400'
        if versao:
            resposta['ETag'] = f'"{versao}"'
        return resposta

    if versao:
        recebido = request.headers.get('If-None-Match', '')
        if recebido.strip() == '*' or f'"{versao}"' in recebido:
            return _cabecalhos(HttpResponse(status=304))

    if caminho_storage:
        from . import storage
        if not storage.configurado():
            logger.error(f"Imagem {rotulo} esta no Storage, mas o Storage nao esta configurado")
            return HttpResponse('Imagem não encontrada', status=404)
        try:
            destino = storage.url_assinada(caminho_storage)
        except Exception as e:
            logger.error(f"Erro ao assinar a imagem {rotulo}: {str(e)}")
            return HttpResponse('Erro ao carregar imagem', status=502)
        resposta = HttpResponseRedirect(destino)
        # A URL assinada vale 7 dias e fica 6 em cache: 1 dia de redirect e seguro
        resposta['Cache-Control'] = 'private, max-age=86400'
        if versao:
            resposta['ETag'] = f'"{versao}"'
        return resposta

    imagem_base64 = modelo.objects.filter(pk=pk).values_list(campo_base64, flat=True).first()
    if not imagem_base64:
        return HttpResponse('Imagem não encontrada', status=404)
    try:
        imagem_data = base64.b64decode(imagem_base64)
    except Exception as e:
        logger.error(f"Erro ao decodificar imagem {rotulo}: {str(e)}")
        return HttpResponse('Erro ao carregar imagem', status=500)
    return _cabecalhos(HttpResponse(imagem_data, content_type=content_type))


def _compartilha_grupo(usuario, outro_id):
    """True se o usuario logado e outro_id sao membros de algum grupo em comum."""
    if usuario.pk == outro_id:
        return True
    return GrupoMembro.objects.filter(
        usuario_id=outro_id,
        grupo__membros__usuario=usuario,
    ).exists()


@login_required
def servir_imagem_view(request, pk):
    """Serve a foto do presente para membros do grupo do presente"""
    presente = get_object_or_404(Presente, pk=pk)
    if presente.grupo_id:
        permitido = GrupoMembro.objects.filter(grupo_id=presente.grupo_id, usuario=request.user).exists()
    else:
        permitido = _compartilha_grupo(request.user, presente.usuario_id)
    if not permitido:
        return HttpResponse('Imagem não encontrada', status=404)
    return _resposta_imagem(request, Presente, presente.pk, 'imagem_base64', presente.imagem_tipo,
                            presente.imagem_versao, f'do presente {pk}', presente.imagem_storage)

@requer_grupo_ativo
def buscar_sugestoes_ia_view(request, pk):
    grupo_ativo = request.user.grupo_ativo
    presente = get_object_or_404(Presente, pk=pk, grupo=grupo_ativo, usuario=request.user)

    # Um único botão: os motores de IA são tentados em sequência
    # (Gemini -> Claude -> ChatGPT), com fallback automático.
    try:
        sucesso, mensagem = IAService.buscar_sugestoes_com_fallback(presente)
        if sucesso:
            messages.success(request, mensagem)
        else:
            messages.warning(request, mensagem)
    except Exception as e:
        logger.error(f"Erro ao buscar sugestões: {str(e)}")
        messages.warning(request, "Não foi possível buscar sugestões no momento. Tente novamente mais tarde.")

    return redirect('ver_sugestoes', pk=pk)

@requer_grupo_ativo
def ver_sugestoes_view(request, pk):
    grupo_ativo = request.user.grupo_ativo

    # Otimizar query com select_related - FILTRADO POR GRUPO
    presente = get_object_or_404(
        Presente.objects.select_related('usuario'),
        pk=pk,
        grupo=grupo_ativo,
        usuario=request.user
    )

    # Sugestões já vem ordenadas por preço (definido no model) - FILTRADAS POR GRUPO
    sugestoes = SugestaoCompra.objects.filter(
        grupo=grupo_ativo,
        presente=presente
    ).select_related('presente')

    # Debug: Log das sugestões carregadas
    logger.info(f"Ver sugestões para presente {pk}: {sugestoes.count()} sugestões encontradas")
    for sug in sugestoes:
        loja = sug.local_compra or '(vazio)'
        preco = sug.preco_sugerido if sug.preco_sugerido else '(sem preço)'
        url = sug.url_compra or '(vazio)'
        logger.info(f"  - Loja: '{loja}', Preço: {preco}, URL: '{url}'")

    # Temperatura de preços + histórico para o sparkline (estilo LPII)
    historico = list(presente.historico_precos.all())
    sparkline = _montar_sparkline(historico)

    # Economia: melhor sugestão vs preço cadastrado
    melhor_sugestao = sugestoes.filter(preco_sugerido__isnull=False).order_by('preco_sugerido').first()
    economia = None
    if melhor_sugestao and presente.preco and melhor_sugestao.preco_sugerido < presente.preco:
        economia = presente.preco - melhor_sugestao.preco_sugerido

    return render(request, 'presentes/ver_sugestoes.html', {
        'presente': presente,
        'sugestoes': sugestoes,
        'temperatura': presente.temperatura(),
        'historico': historico,
        'sparkline': sparkline,
        'melhor_sugestao': melhor_sugestao,
        'economia': economia,
    })


def _montar_sparkline(historico, largura=600, altura=220):
    """
    Calcula as coordenadas SVG do gráfico de histórico de preços,
    no estilo do PriceComparisonModal do LPII: grade horizontal com
    valores, área em gradiente rose, linha 2.5px e pontos brancos.
    """
    pontos_validos = [h for h in historico if h.preco][-12:]
    if len(pontos_validos) < 2:
        return None

    pad_esq, pad_dir, pad_top, pad_inf = 64, 20, 16, 34
    plot_largura = largura - pad_esq - pad_dir
    plot_altura = altura - pad_top - pad_inf
    y_base = altura - pad_inf

    precos = [float(h.preco) for h in pontos_validos]
    p_min = min(precos) * 0.95
    p_max = max(precos) * 1.05
    faixa = (p_max - p_min) or 1.0

    def get_y(valor):
        return y_base - ((valor - p_min) * plot_altura) / faixa

    n = len(pontos_validos)
    # Rotular no máximo ~4 datas (primeira, intermediárias e última)
    passo_rotulo = max(1, (n - 1) // 3 or 1)
    indices_rotulo = set(range(0, n, passo_rotulo)) | {n - 1}

    # IMPORTANTE: coordenadas formatadas como string em Python (ponto decimal).
    # Com LANGUAGE_CODE=pt-br o Django renderiza floats com vírgula no template
    # ("217,5"), o que é inválido como atributo SVG e quebra o gráfico.
    pontos = []
    for i, h in enumerate(pontos_validos):
        x = pad_esq + i * plot_largura / (n - 1)
        pontos.append({
            'x': f'{x:.1f}',
            'y': f'{get_y(float(h.preco)):.1f}',
            'preco': h.preco, 'loja': h.loja, 'data': h.data,
            'data_fmt': h.data.strftime('%d/%m'),
            'rotulo': i in indices_rotulo,
        })

    # Grade horizontal com 4 níveis de preço (valores já formatados)
    grades = []
    for i in range(4):
        valor = p_min + faixa * i / 3
        grades.append({
            'y': f'{get_y(valor):.1f}',
            'y_texto': f'{get_y(valor) + 4:.1f}',
            'valor_fmt': f'R$ {valor:,.0f}'.replace(',', '.'),
        })

    polyline = ' '.join(f"{p['x']},{p['y']}" for p in pontos)
    area = f"M {pontos[0]['x']},{y_base} L " + ' L '.join(
        f"{p['x']},{p['y']}" for p in pontos
    ) + f" L {pontos[-1]['x']},{y_base} Z"

    return {
        'pontos': pontos, 'grades': grades,
        'polyline': polyline, 'area': area,
        'largura': largura, 'altura': altura,
        'pad_esq': pad_esq, 'grade_x2': largura - pad_dir,
        'pad_esq_texto': pad_esq - 8,
        'y_base': y_base, 'y_rotulo': y_base + 22,
        'min': min(precos), 'max': max(precos),
    }


@requer_grupo_ativo
def aplicar_preco_view(request, pk, sugestao_id):
    """Aplica o preço de uma sugestão ao presente e registra no histórico (LPII 'Aplicar')."""
    if request.method != 'POST':
        return redirect('ver_sugestoes', pk=pk)

    grupo_ativo = request.user.grupo_ativo
    presente = get_object_or_404(Presente, pk=pk, grupo=grupo_ativo, usuario=request.user)
    sugestao = get_object_or_404(SugestaoCompra, pk=sugestao_id, presente=presente)

    if not sugestao.preco_sugerido:
        messages.warning(request, 'Esta sugestão não possui preço para aplicar.')
        return redirect('ver_sugestoes', pk=pk)

    presente.preco = sugestao.preco_sugerido
    presente.save(update_fields=['preco'])
    presente.registrar_preco(sugestao.preco_sugerido, loja=sugestao.local_compra, fonte='aplicado')

    messages.success(request, f'Preço atualizado para R$ {sugestao.preco_sugerido} ({sugestao.local_compra}).')
    return redirect('ver_sugestoes', pk=pk)

def _atualizar_precos_background():
    """Função para atualizar preços em background"""
    try:
        # Buscar TODOS os presentes ativos de TODOS os usuários
        presentes = Presente.objects.filter(status='ATIVO').select_related('usuario')

        total_presentes = presentes.count()
        sucesso_count = 0
        erro_count = 0

        logger.info(f"[BACKGROUND] Iniciando atualização de preços para {total_presentes} presentes ativos do sistema")

        for presente in presentes:
            try:
                sucesso, mensagem = IAService.buscar_sugestoes_reais(presente)
                if sucesso:
                    sucesso_count += 1
                    logger.info(f"[BACKGROUND] Presente {presente.id} ({presente.usuario.first_name}): {mensagem}")
                else:
                    erro_count += 1
                    logger.warning(f"[BACKGROUND] Presente {presente.id}: {mensagem}")
            except Exception as e:
                erro_count += 1
                logger.error(f"[BACKGROUND] Erro ao atualizar presente {presente.id}: {str(e)}")

        logger.info(f"[BACKGROUND] Atualização concluída: {sucesso_count} sucessos, {erro_count} erros de {total_presentes} presentes")

    except Exception as e:
        logger.error(f"[BACKGROUND] Erro fatal na atualização de preços: {str(e)}")
        import traceback
        logger.error(f"[BACKGROUND] Traceback: {traceback.format_exc()}")

@login_required
def atualizar_todos_precos_view(request):
    """Inicia atualização de preços de TODOS os presentes ativos em background"""
    if request.method == 'POST':
        # Verificar se usuário é admin (apenas admins podem atualizar todos)
        if not request.user.is_superuser:
            messages.error(request, 'Apenas administradores podem atualizar todos os preços do sistema.')
            return redirect('meus_presentes')

        # Contar quantos presentes serão atualizados
        total_presentes = Presente.objects.filter(status='ATIVO').count()

        if total_presentes == 0:
            messages.warning(request, 'Não há presentes ativos para atualizar.')
            return redirect('meus_presentes')

        logger.info(f"Usuário {request.user.email} iniciou atualização em background de {total_presentes} presentes")

        # Iniciar thread em background
        import threading
        thread = threading.Thread(target=_atualizar_precos_background, daemon=True)
        thread.start()

        # Mensagem de feedback imediato
        messages.success(
            request,
            f'✓ Atualização de preços iniciada em background para {total_presentes} presentes! '
            f'O processo continuará executando e você pode acompanhar o progresso nos logs. '
            f'As sugestões serão atualizadas automaticamente.'
        )
        messages.info(
            request,
            '💡 Dica: Aguarde alguns minutos e recarregue a página para ver as atualizações.'
        )

        return redirect('meus_presentes')

    # Se não for POST, redirecionar para meus presentes
    return redirect('meus_presentes')

@requer_grupo_ativo
def lista_usuarios_view(request):
    from django.db.models import Min, Q

    grupo_ativo = request.user.grupo_ativo

    # Pegar parâmetros de filtro e ordenação
    ordenar_por = request.GET.get('ordenar', '-data_cadastro')
    preco_min = request.GET.get('preco_min', '')
    preco_max = request.GET.get('preco_max', '')

    # Otimizar query - PEGAR APENAS MEMBROS DO GRUPO ATIVO
    membros_grupo = GrupoMembro.objects.filter(grupo=grupo_ativo).select_related('usuario')
    usuarios_ids = membros_grupo.values_list('usuario_id', flat=True)

    presentes_grupo_qs = (Presente.objects.filter(grupo=grupo_ativo).select_related('usuario')
                          .defer(*CAMPOS_PESADOS_PRESENTE).prefetch_related('sugestoes', 'historico_precos'))

    usuarios_list = Usuario.objects.filter(
        id__in=usuarios_ids,
        ativo=True
    ).exclude(id=request.user.id).defer('foto_base64').prefetch_related(
        Prefetch('presentes', queryset=presentes_grupo_qs, to_attr='presentes_do_grupo')
    )

    usuarios_com_stats = []
    for usuario in usuarios_list:
        presentes = usuario.presentes_do_grupo
        usuario.total_presentes = len(presentes)
        usuario.presentes_ativos = sum(1 for p in presentes if p.status == 'ATIVO')
        usuario.presentes_comprados = sum(1 for p in presentes if p.status == 'COMPRADO')
        # Mostrar todos os presentes (ativos e comprados); ativos primeiro
        ordenados = sorted(presentes, key=lambda p: (p.status != 'ATIVO', -p.id))
        usuario.presentes_list = ordenados[:60]
        usuarios_com_stats.append(usuario)

    # Buscar todos os presentes do grupo (ativos e comprados) para a visualização por produto
    todos_presentes = Presente.objects.filter(
        grupo=grupo_ativo,
        usuario__ativo=True
    ).exclude(
        usuario=request.user
    ).select_related('usuario').defer(*CAMPOS_PESADOS_PRESENTE).prefetch_related('sugestoes', 'historico_precos')

    # Adicionar melhor preço (menor preço das sugestões) para cada presente
    todos_presentes = todos_presentes.annotate(
        melhor_preco=Min('sugestoes__preco_sugerido')
    )

    # Aplicar filtros de preço
    if preco_min:
        try:
            preco_min_valor = float(preco_min)
            todos_presentes = todos_presentes.filter(
                Q(preco__gte=preco_min_valor) | Q(melhor_preco__gte=preco_min_valor)
            )
        except ValueError:
            pass

    if preco_max:
        try:
            preco_max_valor = float(preco_max)
            todos_presentes = todos_presentes.filter(
                Q(preco__lte=preco_max_valor) | Q(melhor_preco__lte=preco_max_valor)
            )
        except ValueError:
            pass

    # Aplicar ordenação
    mapeamento_ordenacao = {
        'produto': 'descricao',
        '-produto': '-descricao',
        'usuario': 'usuario__first_name',
        '-usuario': '-usuario__first_name',
        'preco': 'preco',
        '-preco': '-preco',
        'melhor_preco': 'melhor_preco',
        '-melhor_preco': '-melhor_preco',
        'data': 'data_cadastro',
        '-data': '-data_cadastro',
    }

    # Disponíveis sempre antes dos comprados, depois a ordenação escolhida
    ordem_final = mapeamento_ordenacao.get(ordenar_por, '-data_cadastro')
    from django.db.models import Case, When, IntegerField
    todos_presentes = list(
        todos_presentes.annotate(
            ordem_status=Case(
                When(status='ATIVO', then=0), default=1, output_field=IntegerField()
            )
        ).order_by('ordem_status', ordem_final)
    )

    # Gráfico de evolução de preço (LPII) para o modal de cada produto
    for p in todos_presentes:
        p.sparkline = _montar_sparkline(list(p.historico_precos.all()), largura=500, altura=190)

    # Paginação (40 usuários por página)
    paginator = Paginator(usuarios_com_stats, 40)
    page = request.GET.get('page', 1)

    try:
        usuarios = paginator.page(page)
    except PageNotAnInteger:
        usuarios = paginator.page(1)
    except EmptyPage:
        usuarios = paginator.page(paginator.num_pages)

    return render(request, 'presentes/lista_usuarios.html', {
        'usuarios': usuarios,
        'todos_presentes': todos_presentes,
        'ordenar_por': ordenar_por,
        'preco_min': preco_min,
        'preco_max': preco_max,
    })

@requer_grupo_ativo
def presentes_usuario_view(request, user_id):
    grupo_ativo = request.user.grupo_ativo
    usuario = get_object_or_404(Usuario, pk=user_id)

    # Verificar se usuario e membro do grupo
    if not GrupoMembro.objects.filter(grupo=grupo_ativo, usuario=usuario).exists():
        messages.error(request, 'Este usuário não é membro do grupo ativo.')
        return redirect('lista_usuarios')

    # Otimizar query com select_related e prefetch_related - FILTRADO POR GRUPO
    presentes_list = Presente.objects.filter(
        grupo=grupo_ativo,
        usuario=usuario
    ).select_related('usuario').defer(*CAMPOS_PESADOS_PRESENTE).prefetch_related('sugestoes', 'compra', 'historico_precos')

    # Estatísticas
    total_presentes = presentes_list.count()
    presentes_ativos = presentes_list.filter(status='ATIVO').count()
    presentes_comprados = presentes_list.filter(status='COMPRADO').count()

    # Paginação (40 presentes por página)
    paginator = Paginator(presentes_list, 40)
    page = request.GET.get('page', 1)

    try:
        presentes = paginator.page(page)
    except PageNotAnInteger:
        presentes = paginator.page(1)
    except EmptyPage:
        presentes = paginator.page(paginator.num_pages)

    # Gráfico de evolução de preço na janela "Onde comprar" de cada presente
    for p in presentes:
        p.sparkline = _montar_sparkline(list(p.historico_precos.all()), largura=500, altura=190)

    return render(request, 'presentes/presentes_usuario.html', {
        'usuario_presente': usuario,
        'presentes': presentes,
        'total_presentes': total_presentes,
        'presentes_ativos': presentes_ativos,
        'presentes_comprados': presentes_comprados,
    })

@requer_grupo_ativo
@require_POST
@transaction.atomic
def marcar_comprado_view(request, pk):
    grupo_ativo = request.user.grupo_ativo

    # Usar select_for_update para criar um lock no banco de dados
    # Isso previne race condition quando dois usuários tentam comprar o mesmo presente
    try:
        presente = Presente.objects.select_for_update().get(pk=pk, grupo=grupo_ativo)
    except Presente.DoesNotExist:
        messages.error(request, 'Presente não encontrado neste grupo!')
        return redirect('lista_usuarios')

    # Não pode comprar seu próprio presente
    if presente.usuario == request.user:
        messages.error(request, 'Você não pode marcar seu próprio presente como comprado!')
        # Retornar para a página anterior ou lista_usuarios
        referer = request.META.get('HTTP_REFERER')
        if referer and 'usuarios' in referer:
            return redirect('lista_usuarios')
        return redirect('presentes_usuario', user_id=presente.usuario.id)

    # Verificar se já foi comprado
    if presente.status == 'COMPRADO':
        messages.warning(request, 'Este presente já foi comprado por outra pessoa!')
        # Retornar para a página anterior ou lista_usuarios
        referer = request.META.get('HTTP_REFERER')
        if referer and 'usuarios' in referer:
            return redirect('lista_usuarios')
        return redirect('presentes_usuario', user_id=presente.usuario.id)

    # Marcar como comprado
    presente.status = 'COMPRADO'
    presente.save()

    # Registrar compra
    compra = Compra.objects.create(
        grupo=grupo_ativo,
        presente=presente,
        comprador=request.user
    )

    # O dono é avisado (notificação, push e e-mail) depois do prazo para
    # desfazer, e só se a compra continuar valendo
    from .emails import agendar_avisos_da_compra
    agendar_avisos_da_compra(compra)

    # O aviso de sucesso vem com "Desfazer" por alguns segundos
    request.session['compra_desfazivel'] = presente.pk
    messages.success(request, 'Presente marcado como comprado!', extra_tags='desfazer')
    return _voltar_para_o_presente(request, presente)


def _voltar_para_o_presente(request, presente):
    """Volta para a mesma lista, já no presente (a página não sobe ao topo)."""
    referer = request.META.get('HTTP_REFERER') or ''
    if '/usuarios/' in referer:
        destino = reverse('lista_usuarios')
    else:
        destino = reverse('presentes_usuario', args=[presente.usuario_id])
    return redirect(f'{destino}#presente-{presente.pk}')


@requer_grupo_ativo
@require_POST
@transaction.atomic
def desfazer_compra_view(request, pk):
    """Desfaz um "Já comprei" marcado há poucos segundos pela própria pessoa."""
    from .emails import PRAZO_DESFAZER_COMPRA, mensagem_presente_comprado

    compra = (Compra.objects.select_for_update().select_related('presente')
              .filter(presente_id=pk, presente__grupo=request.user.grupo_ativo, comprador=request.user)
              .first())
    if not compra:
        messages.error(request, 'Não há compra sua deste presente para desfazer.')
        return redirect('lista_usuarios')
    presente = compra.presente
    if timezone.now() - compra.data_compra > timedelta(seconds=PRAZO_DESFAZER_COMPRA):
        messages.warning(request, 'O prazo para desfazer acabou. Peça a um administrador do grupo para ajustar.')
        return _voltar_para_o_presente(request, presente)

    data_compra = compra.data_compra
    compra.delete()
    presente.status = 'ATIVO'
    presente.save(update_fields=['status'])
    # Se o aviso ao dono já tiver saído, ele some da lista de notificações
    Notificacao.objects.filter(
        usuario_id=presente.usuario_id, mensagem=mensagem_presente_comprado(presente),
        data_notificacao__gte=data_compra,
    ).delete()
    request.session.pop('compra_desfazivel', None)
    messages.info(request, 'Compra desfeita. O presente voltou a ficar disponível.')
    return _voltar_para_o_presente(request, presente)

@requer_grupo_ativo
def notificacoes_view(request):
    grupo_ativo = request.user.grupo_ativo

    # Otimizar query com select_related - FILTRADO POR GRUPO
    notificacoes_list = Notificacao.objects.filter(
        grupo=grupo_ativo,
        usuario=request.user
    ).select_related('usuario').defer('usuario__foto_base64').order_by('-data_notificacao')

    # Contar notificações não lidas antes de marcar como lidas
    total_nao_lidas = notificacoes_list.filter(lida=False).count()
    total_lidas = notificacoes_list.filter(lida=True).count()

    # Marcar todas como lidas
    notificacoes_list.filter(lida=False).update(lida=True)

    # Paginação (30 notificações por página)
    paginator = Paginator(notificacoes_list, 30)
    page = request.GET.get('page', 1)

    try:
        notificacoes = paginator.page(page)
    except PageNotAnInteger:
        notificacoes = paginator.page(1)
    except EmptyPage:
        notificacoes = paginator.page(paginator.num_pages)

    return render(request, 'presentes/notificacoes.html', {
        'notificacoes': notificacoes,
        'total_nao_lidas': total_nao_lidas,
        'total_lidas': total_lidas,
    })

@requer_grupo_ativo
def notificacoes_nao_lidas_json(request):
    """API para buscar notificações não lidas"""
    grupo_ativo = request.user.grupo_ativo

    count = Notificacao.objects.filter(
        grupo=grupo_ativo,
        usuario=request.user,
        lida=False
    ).count()

    notificacoes = Notificacao.objects.filter(
        grupo=grupo_ativo,
        usuario=request.user,
        lida=False
    ).values('id', 'mensagem', 'data_notificacao')[:5]
    
    return JsonResponse({
        'count': count,
        'notificacoes': list(notificacoes)
    })


@login_required
def compras_grupo_json(request):
    """
    API: dados de compra do grupo ativo (presentes já comprados), para
    consulta e para evitar compra em duplicidade.

    Preserva a surpresa: NÃO retorna compras dos presentes do próprio
    solicitante (a pessoa não deve descobrir o que compraram para ela).
    Filtro opcional ?tipo=minhas retorna apenas as compras feitas por você.
    """
    grupo_ativo = request.user.grupo_ativo
    if not grupo_ativo:
        return JsonResponse({'total': 0, 'compras': [], 'erro': 'Sem grupo ativo'}, status=400)

    tipo = request.GET.get('tipo', 'grupo')

    compras = Compra.objects.filter(
        grupo=grupo_ativo
    ).select_related('presente', 'presente__usuario', 'comprador').defer(
        'presente__imagem_base64', 'presente__usuario__foto_base64', 'comprador__foto_base64')

    if tipo == 'minhas':
        # Compras que EU fiz (posso ver tudo)
        compras = compras.filter(comprador=request.user)
    else:
        # Compras do grupo, exceto as dos meus presentes (protege a surpresa)
        compras = compras.exclude(presente__usuario=request.user)

    compras = compras.order_by('-data_compra')[:100]

    dados = [{
        'presente': c.presente.descricao[:80],
        'para': c.presente.usuario.get_full_name() or c.presente.usuario.first_name,
        'comprador': c.comprador.get_full_name() or c.comprador.first_name,
        'foi_voce': c.comprador_id == request.user.id,
        'preco': str(c.presente.preco) if c.presente.preco else None,
        'data': c.data_compra.isoformat(),
    } for c in compras]

    return JsonResponse({'tipo': tipo, 'total': len(dados), 'compras': dados})


@csrf_exempt
def cron_pesquisar_precos(request):
    """
    Endpoint de cron para a pesquisa semanal de preços. Protegido por token
    no header 'X-Cron-Token' (nao aceita na URL, para nao vazar em logs). Chamado por um agendador externo
    (GitHub Actions) — mais confiável e observável que depender só do tráfego.

    Respeita o intervalo de 7 dias (use ?forcar=1 para ignorar). Dispara em
    background e responde imediatamente.
    """
    from django.conf import settings
    from .pesquisa_precos import pesquisa_em_atraso, executar_pesquisa

    token_esperado = getattr(settings, 'CRON_TOKEN', '') or ''
    token_recebido = request.headers.get('X-Cron-Token', '')

    if not token_esperado:
        return JsonResponse({'erro': 'CRON_TOKEN não configurado no servidor'}, status=503)
    if not hmac.compare_digest(token_recebido.encode(), token_esperado.encode()):
        return JsonResponse({'erro': 'Token inválido'}, status=403)

    forcar = request.GET.get('forcar') in ('1', 'true', 'sim')
    if not forcar and not pesquisa_em_atraso():
        return JsonResponse({'status': 'ignorado', 'motivo': 'Última pesquisa tem menos de 7 dias'})

    import threading
    threading.Thread(
        target=executar_pesquisa,
        kwargs={'origem': 'comando'},
        daemon=True
    ).start()

    return JsonResponse({'status': 'iniciado', 'mensagem': 'Pesquisa de preços disparada em background'})


@login_required
def extrair_info_produto_view(request):
    """
    Extrai informações de um produto a partir de uma URL.
    Retorna JSON com título, imagem e preço do produto.

    Em caso de falha de scraping (site acessível mas dados não extraídos),
    cria automaticamente uma issue no GitHub.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Método não permitido'}, status=405)

    url = request.POST.get('url', '').strip()

    if not url:
        return JsonResponse({'error': 'URL não fornecida'}, status=400)

    # Validar URL
    if not url.startswith('http'):
        url = 'https://' + url

    # Texto que nao e link (ex.: nome do produto digitado no campo do link)
    host = urlparse(url).hostname or ''
    if any(c.isspace() for c in url) or '.' not in host:
        return JsonResponse({
            'success': False,
            'error': 'Isso não parece um link. Cole o endereço completo da página do produto '
                     '(ex.: https://www.loja.com.br/produto).',
            'error_type': 'invalid_url'
        }, status=400)

    try:
        from .scrapers import ScraperFactory, limpar_url_rastreio
        from .github_helper import criar_issue_falha_scraping

        url = limpar_url_rastreio(url)

        logger.info(f"Extraindo informações de: {url}")

        # Usar o factory para obter o scraper apropriado (retorna dict agora)
        result = ScraperFactory.extract_product_info(url)

        if result.get('success'):
            # Extração bem-sucedida
            response_data = {
                'success': True,
                'titulo': result.get('titulo', ''),
                'imagem_url': result.get('imagem_url', ''),
                'preco': result.get('preco', ''),
                # Motivo conhecido de dado faltando (ex.: cartao-presente, produto fora do ar)
                'aviso': result.get('aviso') or '',
            }

            logger.info(f"Extração bem-sucedida: título={bool(result.get('titulo'))}, imagem={bool(result.get('imagem_url'))}, preco={result.get('preco')}")
            return JsonResponse(response_data)

        else:
            # Extração falhou
            error_type = result.get('error_type')
            error_message = result.get('error_message', 'Erro desconhecido')

            if error_type == 'blocked':
                # Site exigiu verificacao anti-robo (ex.: Mercado Livre)
                # Apenas informar ao usuario, NAO criar issue
                logger.warning(f"Acesso bloqueado pelo site {url}: {error_message}")
                return JsonResponse({
                    'success': False,
                    'error': 'Este site bloqueou a busca automática de informações. '
                             'Preencha a descrição, o preço e a imagem manualmente.',
                    'error_type': 'blocked'
                }, status=400)

            elif error_type == 'network':
                # Erro de rede/HTTP (404, 500, timeout, etc.)
                # Apenas informar ao usuário, NÃO criar issue
                logger.warning(f"Erro de rede ao acessar {url}: {error_message}")
                return JsonResponse({
                    'success': False,
                    'error': f'Não foi possível acessar o site: {error_message}',
                    'error_type': 'network'
                }, status=400)

            elif error_type == 'parsing':
                # Erro de parsing (site acessível mas dados não extraídos)
                # Criar issue no GitHub
                logger.warning(f"Falha de scraping para {url}: {error_message}")

                # Criar issue no GitHub
                partial_data = result.get('partial_data', {})
                dados_extraidos = {
                    'titulo': partial_data.get('titulo'),
                    'preco': partial_data.get('preco'),
                    'imagem_url': partial_data.get('imagem_url')
                }

                resultado_issue = criar_issue_falha_scraping(
                    url_produto=url,
                    dados_extraidos=dados_extraidos,
                    usuario=request.user,
                    grupo=request.user.grupo_ativo if hasattr(request.user, 'grupo_ativo') else None,
                    erro=error_message,
                    log_extracao=result.get('log_extracao'),
                )

                # Preparar mensagem de resposta
                mensagem_erro = 'Não foi possível extrair as informações desta página. '

                if resultado_issue and resultado_issue.get('success'):
                    issue_number = resultado_issue.get('issue_number')
                    issue_url = resultado_issue.get('issue_url')
                    mensagem_erro += f'Uma <a href="{issue_url}" target="_blank">issue #{issue_number}</a> foi criada automaticamente para investigação.'
                    logger.info(f"Issue #{issue_number} criada para falha de scraping: {url}")
                else:
                    mensagem_erro += 'Tente preencher os campos manualmente.'

                return JsonResponse({
                    'success': False,
                    'error': mensagem_erro,
                    'error_type': 'parsing',
                    'issue_created': bool(resultado_issue and resultado_issue.get('success'))
                }, status=400)

            else:
                # Erro desconhecido
                logger.error(f"Erro desconhecido ao extrair {url}: {error_message}")
                return JsonResponse({
                    'success': False,
                    'error': 'Erro ao processar a página. Tente preencher os campos manualmente.',
                    'error_type': 'unknown',
                    'details': error_message
                }, status=500)

    except Exception as e:
        logger.error(f"Erro inesperado ao extrair informações de {url}: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return JsonResponse({
            'error': 'Erro ao processar a página. Tente preencher os campos manualmente.',
            'details': str(e)
        }, status=500)

@requer_superusuario
def gerar_dados_teste_view(request):
    """
    View para gerar dados de teste (Render Free nao tem shell).
    Somente superusuarios: o comando cria usuarios com senha conhecida.
    Acesso via: /gerar-dados-teste/
    """
    if request.method == 'POST':
        try:
            from django.core.management import call_command
            from io import StringIO

            # Capturar a saída do comando
            output = StringIO()

            # Executar comando com 4 usuários e 4 presentes cada
            call_command('populate_test_data', users=4, gifts_per_user=4, stdout=output)

            # Pegar a saída
            result = output.getvalue()

            # Contar resultados
            usuarios_count = Usuario.objects.count()
            presentes_count = Presente.objects.count()
            presentes_ativos = Presente.objects.filter(status='ATIVO').count()

            messages.success(request, f'✓ Dados de teste gerados com sucesso!')
            messages.info(request, f'Total: {usuarios_count} usuários e {presentes_count} presentes ({presentes_ativos} ativos)')

            # Log com email se usuário autenticado, senão "público"
            user_identifier = request.user.email if request.user.is_authenticated else 'acesso público'
            logger.info(f"Dados de teste gerados por {user_identifier}")
            logger.info(result)

            return redirect('gerar_dados_teste')

        except Exception as e:
            logger.error(f"Erro ao gerar dados de teste: {str(e)}")
            messages.error(request, f'Erro ao gerar dados: {str(e)}')
            return redirect('gerar_dados_teste')

    # GET - Mostrar página de confirmação
    usuarios_count = Usuario.objects.count()
    presentes_count = Presente.objects.count()
    presentes_ativos = Presente.objects.filter(status='ATIVO').count()
    presentes_comprados = Presente.objects.filter(status='COMPRADO').count()
    grupos_count = Grupo.objects.count()
    membros_count = GrupoMembro.objects.count()

    return render(request, 'presentes/gerar_dados_teste.html', {
        'usuarios_count': usuarios_count,
        'presentes_count': presentes_count,
        'presentes_ativos': presentes_ativos,
        'presentes_comprados': presentes_comprados,
        'grupos_count': grupos_count,
        'membros_count': membros_count,
    })


# =====================================================================
# VIEW DE SETUP (PARA RENDER E OUTRAS PLATAFORMAS SEM SHELL)
# =====================================================================

@requer_superusuario
def setup_grupos_view(request):
    """
    Interface web para executar setup do grupo padrao.
    Util para plataformas como Render onde nao ha acesso SSH.
    Somente superusuarios: executa makemigrations/migrate e altera dados.
    """
    if request.method == 'POST':
        acao = request.POST.get('acao')

        try:
            if acao == 'migrations':
                # Executar migrations
                from django.core.management import call_command
                from io import StringIO

                output = StringIO()

                # Makemigrations
                call_command('makemigrations', stdout=output, interactive=False)
                output_make = output.getvalue()

                # Migrate
                output = StringIO()
                call_command('migrate', stdout=output, interactive=False)
                output_migrate = output.getvalue()

                messages.success(request, 'Migrations executadas com sucesso!')
                messages.info(request, f'Makemigrations: {output_make}')
                messages.info(request, f'Migrate: {output_migrate}')

            elif acao == 'criar_grupo':
                # Criar grupo padrao
                from django.core.management import call_command
                from io import StringIO

                output = StringIO()
                call_command('criar_grupo_padrao', stdout=output)
                resultado = output.getvalue()

                messages.success(request, 'Comando criar_grupo_padrao executado!')

                # Parsear resultado para exibir em mensagens separadas
                for linha in resultado.split('\n'):
                    if linha.strip():
                        if '✓' in linha or '✅' in linha:
                            messages.success(request, linha)
                        elif '⚠' in linha or '❌' in linha:
                            messages.warning(request, linha)
                        else:
                            messages.info(request, linha)

            elif acao == 'migrar_dados':
                # Migrar dados existentes
                from django.core.management import call_command
                from io import StringIO

                output = StringIO()
                call_command('migrar_dados_para_grupo', stdout=output)
                resultado = output.getvalue()

                messages.success(request, 'Comando migrar_dados_para_grupo executado!')

                # Parsear resultado
                for linha in resultado.split('\n'):
                    if linha.strip():
                        if '✓' in linha or '✅' in linha:
                            messages.success(request, linha)
                        elif '⚠' in linha or '❌' in linha:
                            messages.warning(request, linha)
                        else:
                            messages.info(request, linha)

            elif acao == 'setup_completo':
                # Executar setup completo
                from django.core.management import call_command
                from io import StringIO

                # 1. Migrations
                output = StringIO()
                call_command('makemigrations', stdout=output, interactive=False)
                call_command('migrate', stdout=output, interactive=False)
                messages.success(request, '1/3 Migrations aplicadas')

                # 2. Criar grupo
                output = StringIO()
                call_command('criar_grupo_padrao', stdout=output)
                resultado_grupo = output.getvalue()
                messages.success(request, '2/3 Grupo criado e usuários adicionados')

                # 3. Migrar dados
                output = StringIO()
                call_command('migrar_dados_para_grupo', stdout=output)
                resultado_dados = output.getvalue()
                messages.success(request, '3/3 Dados migrados para o grupo')

                messages.success(request, '✅ SETUP COMPLETO EXECUTADO COM SUCESSO!')

                # Exibir resumo
                for linha in resultado_grupo.split('\n'):
                    if 'Resumo:' in linha or '•' in linha:
                        messages.info(request, linha)

        except Exception as e:
            logger.error(f"Erro ao executar setup: {str(e)}")
            messages.error(request, f'Erro ao executar: {str(e)}')

    # Buscar informacoes do sistema
    try:
        total_usuarios = Usuario.objects.count()
        total_grupos = Grupo.objects.count()
        total_presentes = Presente.objects.count()
        presentes_sem_grupo = Presente.objects.filter(grupo__isnull=True).count()
        compras_sem_grupo = Compra.objects.filter(grupo__isnull=True).count()
        notificacoes_sem_grupo = Notificacao.objects.filter(grupo__isnull=True).count()

        # Verificar se existe grupo padrao
        grupo_padrao = None
        try:
            grupo_padrao = Grupo.objects.get(nome='Natal Família Cruz e Credos 2025')
            membros_grupo = grupo_padrao.membros.count()
        except Grupo.DoesNotExist:
            membros_grupo = 0

    except Exception as e:
        total_usuarios = 0
        total_grupos = 0
        total_presentes = 0
        presentes_sem_grupo = 0
        compras_sem_grupo = 0
        notificacoes_sem_grupo = 0
        grupo_padrao = None
        membros_grupo = 0

    context = {
        'total_usuarios': total_usuarios,
        'total_grupos': total_grupos,
        'total_presentes': total_presentes,
        'presentes_sem_grupo': presentes_sem_grupo,
        'compras_sem_grupo': compras_sem_grupo,
        'notificacoes_sem_grupo': notificacoes_sem_grupo,
        'grupo_padrao': grupo_padrao,
        'membros_grupo': membros_grupo,
    }

    return render(request, 'presentes/setup_grupos.html', context)


# =====================================================================
# VIEWS DE GRUPOS
# =====================================================================

@login_required
def grupos_lista_view(request):
    """
    Lista todos os grupos do usuario.
    Permite selecionar grupo ativo.
    """
    # Buscar membros de grupos (não apenas grupos) para ter acesso a e_mantenedor
    membros = GrupoMembro.objects.filter(
        usuario=request.user,
        grupo__ativo=True
    ).select_related('grupo').defer('grupo__imagem_base64').order_by('-grupo__data_criacao')

    grupo_ativo = request.user.grupo_ativo

    # Se usuario nao tem grupos, redirecionar para criar
    if not membros.exists():
        messages.info(request, 'Você ainda não faz parte de nenhum grupo. Crie um ou entre em um!')
        return redirect('criar_grupo')

    context = {
        'grupos': membros,  # Na verdade são GrupoMembro objects
        'grupo_ativo': grupo_ativo,
    }
    return render(request, 'presentes/grupos_lista.html', context)


@login_required
def criar_grupo_view(request):
    """Cria um novo grupo e adiciona o usuario como mantenedor"""
    if request.method == 'POST':
        form = GrupoForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    # Criar grupo
                    grupo = form.save()

                    # Processar imagem se URL fornecida
                    url_imagem = request.POST.get('url_imagem', '').strip()
                    if url_imagem:
                        imagem_base64, imagem_nome, imagem_tipo = baixar_imagem_da_url(url_imagem)
                        if imagem_base64:
                            grupo.imagem_base64 = imagem_base64
                            grupo.imagem_nome = imagem_nome
                            grupo.imagem_tipo = imagem_tipo
                            grupo.save()

                    # Adicionar usuario como mantenedor
                    GrupoMembro.objects.create(
                        grupo=grupo,
                        usuario=request.user,
                        e_mantenedor=True
                    )

                    # Definir como grupo ativo
                    request.user.grupo_ativo = grupo
                    request.user.save()

                    messages.success(request, f'Grupo "{grupo.nome}" criado com sucesso!')
                    logger.info(f"Grupo {grupo.id} criado por {request.user.email}")
                    return redirect('grupos_lista')

            except Exception as e:
                logger.error(f"Erro ao criar grupo: {str(e)}")
                messages.error(request, f'Erro ao criar grupo: {str(e)}')
    else:
        form = GrupoForm()

    return render(request, 'presentes/criar_grupo.html', {'form': form})


@login_required
def editar_grupo_view(request, pk):
    """Edita informacoes do grupo (apenas mantenedores)"""
    grupo = get_object_or_404(Grupo, pk=pk)

    # Verificar se usuario e mantenedor
    if not GrupoMembro.objects.filter(grupo=grupo, usuario=request.user, e_mantenedor=True).exists():
        messages.error(request, 'Apenas mantenedores podem editar o grupo.')
        return redirect('grupos_lista')

    if request.method == 'POST':
        form = GrupoForm(request.POST, instance=grupo)
        if form.is_valid():
            grupo = form.save()

            # Processar imagem se URL fornecida
            url_imagem = request.POST.get('url_imagem', '').strip()
            if url_imagem:
                imagem_base64, imagem_nome, imagem_tipo = baixar_imagem_da_url(url_imagem)
                if imagem_base64:
                    grupo.imagem_base64 = imagem_base64
                    grupo.imagem_nome = imagem_nome
                    grupo.imagem_tipo = imagem_tipo
                    grupo.save()

            messages.success(request, f'Grupo "{grupo.nome}" atualizado com sucesso!')
            logger.info(f"Grupo {grupo.id} editado por {request.user.email}")
            return redirect('gerenciar_membros', pk=grupo.pk)
    else:
        form = GrupoForm(instance=grupo)

    context = {
        'form': form,
        'grupo': grupo,
    }
    return render(request, 'presentes/editar_grupo.html', context)


@login_required
@require_POST
def ativar_grupo_view(request, pk):
    """Define o grupo ativo do usuario"""
    grupo = get_object_or_404(Grupo, pk=pk)

    # Verificar se usuario e membro
    if not GrupoMembro.objects.filter(grupo=grupo, usuario=request.user).exists():
        messages.error(request, 'Você não é membro deste grupo.')
        return redirect('grupos_lista')

    # Verificar se grupo esta ativo
    if not grupo.ativo:
        messages.error(request, 'Este grupo está desativado.')
        return redirect('grupos_lista')

    # Definir como grupo ativo
    request.user.grupo_ativo = grupo
    request.user.save()

    messages.success(request, f'Grupo "{grupo.nome}" ativado!')
    logger.info(f"Usuario {request.user.email} ativou grupo {grupo.id}")

    # Redirecionar para dashboard ou de onde veio
    # So volta para enderecos deste site (evita redirecionamento aberto)
    next_url = request.POST.get('next', '')
    if next_url and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(next_url)
    return redirect('dashboard')


@login_required
def gerenciar_membros_view(request, pk):
    """Gerencia membros do grupo (apenas mantenedores)"""
    grupo = get_object_or_404(Grupo, pk=pk)

    # Verificar se usuario e mantenedor
    e_mantenedor = GrupoMembro.objects.filter(
        grupo=grupo,
        usuario=request.user,
        e_mantenedor=True
    ).exists()

    if not e_mantenedor:
        messages.error(request, 'Apenas mantenedores podem gerenciar membros.')
        return redirect('grupos_lista')

    # Listar membros
    membros = grupo.membros.select_related('usuario').defer('usuario__foto_base64')

    # Construir link de convite usando a URL atual (funciona em qualquer ambiente)
    from django.urls import reverse
    link_convite_path = reverse('convite_grupo', args=[grupo.codigo_convite])
    link_convite = request.build_absolute_uri(link_convite_path)

    context = {
        'grupo': grupo,
        'membros': membros,
        'link_convite': link_convite,
        'e_mantenedor': e_mantenedor,
    }
    return render(request, 'presentes/gerenciar_membros.html', context)


@login_required
@require_POST
def remover_membro_view(request, pk, user_id):
    """Remove um membro do grupo (apenas mantenedores)"""
    grupo = get_object_or_404(Grupo, pk=pk)
    usuario_remover = get_object_or_404(Usuario, pk=user_id)

    # Verificar se usuario e mantenedor
    if not GrupoMembro.objects.filter(grupo=grupo, usuario=request.user, e_mantenedor=True).exists():
        messages.error(request, 'Apenas mantenedores podem remover membros.')
        return redirect('grupos_lista')

    # Nao pode remover a si mesmo
    if usuario_remover == request.user:
        messages.error(request, 'Você não pode remover a si mesmo. Use a opção de sair do grupo.')
        return redirect('gerenciar_membros', pk=pk)

    try:
        membro = GrupoMembro.objects.get(grupo=grupo, usuario=usuario_remover)
        membro.delete()

        # Se o usuario removido tinha esse grupo como ativo, limpar
        if usuario_remover.grupo_ativo == grupo:
            usuario_remover.grupo_ativo = None
            usuario_remover.save()

        messages.success(request, f'{usuario_remover} foi removido do grupo.')
        logger.info(f"Usuario {usuario_remover.email} removido do grupo {grupo.id} por {request.user.email}")
    except GrupoMembro.DoesNotExist:
        messages.error(request, 'Este usuário não é membro deste grupo.')

    return redirect('gerenciar_membros', pk=pk)


@login_required
@require_POST
def toggle_mantenedor_view(request, pk, user_id):
    """Alterna status de mantenedor de um membro (apenas mantenedores)"""
    grupo = get_object_or_404(Grupo, pk=pk)
    usuario_alvo = get_object_or_404(Usuario, pk=user_id)

    # Verificar se usuario e mantenedor
    if not GrupoMembro.objects.filter(grupo=grupo, usuario=request.user, e_mantenedor=True).exists():
        messages.error(request, 'Apenas mantenedores podem alterar permissoes.')
        return redirect('grupos_lista')

    try:
        membro = GrupoMembro.objects.get(grupo=grupo, usuario=usuario_alvo)

        # Alternar status
        membro.e_mantenedor = not membro.e_mantenedor
        membro.save()

        status = "mantenedor" if membro.e_mantenedor else "membro comum"
        messages.success(request, f'{usuario_alvo} agora é {status}.')
        logger.info(f"Usuario {usuario_alvo.email} agora e {status} do grupo {grupo.id}")
    except GrupoMembro.DoesNotExist:
        messages.error(request, 'Este usuário não é membro deste grupo.')

    return redirect('gerenciar_membros', pk=pk)


@login_required
@require_POST
def toggle_ativo_grupo_view(request, pk):
    """Ativa/Desativa um grupo (apenas mantenedores)"""
    grupo = get_object_or_404(Grupo, pk=pk)

    # Verificar se usuario e mantenedor
    if not GrupoMembro.objects.filter(grupo=grupo, usuario=request.user, e_mantenedor=True).exists():
        messages.error(request, 'Apenas mantenedores podem ativar/desativar o grupo.')
        return redirect('grupos_lista')

    # Alternar status
    grupo.ativo = not grupo.ativo
    grupo.save()

    status = "ativado" if grupo.ativo else "desativado"
    messages.success(request, f'Grupo "{grupo.nome}" {status}.')
    logger.info(f"Grupo {grupo.id} {status} por {request.user.email}")

    return redirect('gerenciar_membros', pk=pk)


@login_required
@require_POST
def sair_grupo_view(request, pk):
    """Usuario sai do grupo"""
    grupo = get_object_or_404(Grupo, pk=pk)

    try:
        membro = GrupoMembro.objects.get(grupo=grupo, usuario=request.user)

        # Verificar se e o ultimo mantenedor
        if membro.e_mantenedor:
            mantenedores_count = GrupoMembro.objects.filter(grupo=grupo, e_mantenedor=True).count()
            if mantenedores_count == 1:
                messages.error(request, 'Você é o último mantenedor. Promova outro membro antes de sair.')
                return redirect('gerenciar_membros', pk=pk)

        membro.delete()

        # Limpar grupo ativo se for este
        if request.user.grupo_ativo == grupo:
            request.user.grupo_ativo = None
            request.user.save()

        messages.success(request, f'Você saiu do grupo "{grupo.nome}".')
        logger.info(f"Usuario {request.user.email} saiu do grupo {grupo.id}")
    except GrupoMembro.DoesNotExist:
        messages.error(request, 'Você não é membro deste grupo.')

    return redirect('grupos_lista')


@login_required
def adicionar_membro_view(request, pk):
    """Adiciona um membro ao grupo pelo e-mail (apenas mantenedores)."""
    grupo = get_object_or_404(Grupo, pk=pk)

    e_mantenedor = GrupoMembro.objects.filter(
        grupo=grupo, usuario=request.user, e_mantenedor=True
    ).exists()
    if not e_mantenedor:
        messages.error(request, 'Apenas mantenedores podem adicionar membros.')
        return redirect('grupos_lista')

    if request.method == 'POST':
        email = (request.POST.get('email') or '').strip().lower()
        if not email:
            messages.error(request, 'Informe o e-mail do membro.')
            return redirect('gerenciar_membros', pk=pk)

        usuario = Usuario.objects.filter(email__iexact=email).first()
        if not usuario:
            messages.warning(
                request,
                f'Nenhum usuário cadastrado com o e-mail {email}. '
                f'Envie o link de convite — ao se cadastrar, a pessoa entra direto no grupo.'
            )
            return redirect('gerenciar_membros', pk=pk)

        _, criado = GrupoMembro.objects.get_or_create(
            grupo=grupo, usuario=usuario, defaults={'e_mantenedor': False}
        )
        if not criado:
            messages.info(request, f'{usuario.get_full_name() or email} já é membro do grupo.')
        else:
            if not usuario.grupo_ativo:
                usuario.grupo_ativo = grupo
                usuario.save(update_fields=['grupo_ativo'])
            Notificacao.objects.create(
                grupo=grupo,
                usuario=usuario,
                mensagem=f'👥 Você foi adicionado ao grupo "{grupo.nome}" por {request.user.get_full_name()}.'
            )
            messages.success(request, f'{usuario.get_full_name() or email} adicionado ao grupo!')
            logger.info(f"Usuario {usuario.email} adicionado ao grupo {grupo.id} por {request.user.email}")

    return redirect('gerenciar_membros', pk=pk)


@login_required
def entrar_com_codigo_view(request):
    """Permite ao usuário entrar em um grupo informando o código de convite."""
    if request.method != 'POST':
        return redirect('grupos_lista')

    codigo = (request.POST.get('codigo') or '').strip()
    if not codigo:
        messages.error(request, 'Informe o código de convite.')
        return redirect('grupos_lista')

    # Aceitar tanto o código puro quanto o link completo colado
    if '/convite/' in codigo:
        codigo = codigo.rstrip('/').split('/')[-1]

    if not Grupo.objects.filter(codigo_convite=codigo).exists():
        messages.error(request, 'Código de convite inválido. Confira com quem te convidou.')
        return redirect('grupos_lista')

    return redirect('convite_grupo', codigo=codigo)


def convite_grupo_view(request, codigo):
    """Aceita convite para entrar em um grupo.

    Quem ainda não entrou na conta vê primeiro de que grupo é o convite (nome,
    quem convidou e quantos participam) e escolhe entre criar conta ou entrar;
    o link segue no ?next= e, depois do cadastro/login, a pessoa entra no grupo.
    """
    grupo = get_object_or_404(Grupo, codigo_convite=codigo)

    if not request.user.is_authenticated:
        convidou = (GrupoMembro.objects.filter(grupo=grupo, e_mantenedor=True)
                    .select_related('usuario').defer('usuario__foto_base64')
                    .order_by('data_entrada').first())
        return render(request, 'presentes/convite.html', {
            'grupo': grupo,
            'convidou': convidou.usuario.first_name if convidou else '',
            'participantes': GrupoMembro.objects.filter(grupo=grupo).count(),
            'proximo': request.get_full_path(),
        })

    # Verificar se grupo esta ativo
    if not grupo.ativo:
        messages.error(request, 'Este grupo está desativado.')
        return redirect('grupos_lista')

    # Verificar se ja e membro
    if GrupoMembro.objects.filter(grupo=grupo, usuario=request.user).exists():
        messages.info(request, f'Você já é membro do grupo "{grupo.nome}".')
        if request.user.grupo_ativo_id != grupo.id:
            request.user.grupo_ativo = grupo
            request.user.save(update_fields=['grupo_ativo'])
        return redirect('dashboard')

    # Adicionar como membro
    GrupoMembro.objects.create(
        grupo=grupo,
        usuario=request.user,
        e_mantenedor=False
    )

    # Ativar o grupo do convite: quem abriu o link quer ver este grupo
    request.user.grupo_ativo = grupo
    request.user.save(update_fields=['grupo_ativo'])

    messages.success(request, f'Bem-vindo ao grupo "{grupo.nome}"!')
    logger.info(f"Usuario {request.user.email} entrou no grupo {grupo.id} via convite")

    return redirect('dashboard')


@login_required
def servir_imagem_grupo_view(request, pk):
    """Serve a imagem do grupo para os membros dele"""
    grupo = get_object_or_404(Grupo, pk=pk)
    if not GrupoMembro.objects.filter(grupo=grupo, usuario=request.user).exists():
        return HttpResponse('Imagem não encontrada', status=404)
    return _resposta_imagem(request, Grupo, grupo.pk, 'imagem_base64', grupo.imagem_tipo,
                            grupo.imagem_versao, f'do grupo {pk}', grupo.imagem_storage)


@login_required
def servir_foto_usuario_view(request, pk):
    """Serve a foto do usuario para quem divide algum grupo com ele"""
    usuario = get_object_or_404(Usuario, pk=pk)
    if not _compartilha_grupo(request.user, usuario.pk):
        return HttpResponse('Imagem não encontrada', status=404)
    return _resposta_imagem(request, Usuario, usuario.pk, 'foto_base64', usuario.foto_tipo,
                            usuario.foto_versao, f'do usuario {pk}', usuario.foto_storage)


@login_required
def push_subscription_save(request):
    """Salvar push subscription do navegador"""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método não permitido'}, status=405)
    try:
        import json as _json
        data = _json.loads(request.body)
        endpoint = data.get('endpoint')
        keys = data.get('keys', {})
        p256dh = keys.get('p256dh')
        auth = keys.get('auth')
        if not endpoint or not p256dh or not auth:
            return JsonResponse({'error': 'Dados incompletos'}, status=400)
        PushSubscription.objects.update_or_create(
            endpoint=endpoint,
            defaults={'usuario': request.user, 'p256dh': p256dh, 'auth': auth}
        )
        return JsonResponse({'success': True})
    except Exception as e:
        logger.error(f"Erro ao salvar push subscription: {e}")
        return JsonResponse({'error': str(e)}, status=500)


@login_required
def push_subscription_delete(request):
    """Remover push subscription"""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método não permitido'}, status=405)
    try:
        import json as _json
        data = _json.loads(request.body)
        endpoint = data.get('endpoint')
        if endpoint:
            PushSubscription.objects.filter(usuario=request.user, endpoint=endpoint).delete()
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


def vapid_public_key_view(request):
    """Retorna a chave publica VAPID para o frontend (vazia quando o push esta desligado)"""
    from .push import push_configurado
    return JsonResponse({'public_key': settings.VAPID_PUBLIC_KEY if push_configurado() else ''})


@login_required
def push_testar(request):
    """Envia uma notificacao de teste para os aparelhos do usuario"""
    from .push import enviar_push, push_configurado

    if request.method != 'POST':
        return JsonResponse({'error': 'Método não permitido'}, status=405)
    if not push_configurado():
        return JsonResponse({'error': 'As notificações no celular ainda não foram configuradas no servidor.'},
                            status=503)
    entregues = enviar_push(
        request.user,
        'Tudo certo! Você vai receber aqui os avisos da Lista de Presentes.',
        url='/notificacoes/', titulo='Notificações ativadas', tag='teste',
    )
    if not entregues:
        if PushSubscription.objects.filter(usuario=request.user).exists():
            erro = 'O serviço de notificações não entregou o teste. Desative e ative de novo neste aparelho.'
        else:
            erro = 'Nenhum aparelho com notificações ativadas. Toque em "Ativar notificações" e tente de novo.'
        return JsonResponse({'error': erro}, status=409)
    return JsonResponse({'entregues': entregues})


@login_required
def mercadolivre_conectar_view(request):
    """Inicia a autorizacao OAuth do app na API do Mercado Livre (apenas superusuarios)"""
    from .mercadolivre_api import credenciais_configuradas, url_autorizacao

    if not request.user.is_superuser:
        messages.error(request, 'Apenas administradores podem conectar o Mercado Livre.')
        return redirect('dashboard')

    if not credenciais_configuradas():
        messages.error(request, 'Configure MERCADOLIVRE_CLIENT_ID e MERCADOLIVRE_CLIENT_SECRET no servidor.')
        return redirect('dashboard')

    state = secrets.token_urlsafe(32)
    request.session['mercadolivre_oauth_state'] = state
    redirect_uri = request.build_absolute_uri(reverse('mercadolivre_callback'))
    return redirect(url_autorizacao(redirect_uri, state))


@login_required
def mercadolivre_callback_view(request):
    """Recebe o code do OAuth do Mercado Livre e guarda o token"""
    from .mercadolivre_api import trocar_codigo_por_token, MercadoLivreAPIError

    if not request.user.is_superuser:
        messages.error(request, 'Apenas administradores podem conectar o Mercado Livre.')
        return redirect('dashboard')

    state_esperado = request.session.pop('mercadolivre_oauth_state', None)
    code = request.GET.get('code')
    if not code or not state_esperado or request.GET.get('state') != state_esperado:
        messages.error(request, 'Autorização do Mercado Livre inválida ou expirada. Tente novamente.')
        return redirect('dashboard')

    redirect_uri = request.build_absolute_uri(reverse('mercadolivre_callback'))
    try:
        trocar_codigo_por_token(code, redirect_uri)
    except MercadoLivreAPIError as e:
        logger.error(f"Falha ao conectar Mercado Livre: {e}")
        messages.error(request, 'Não foi possível conectar o Mercado Livre. Veja os logs do servidor.')
        return redirect('dashboard')

    messages.success(request, 'Mercado Livre conectado. A busca de produtos agora usa a API oficial.')
    return redirect('dashboard')


URL_NO_TEXTO_RE = re.compile(r'https?://\S+')


@login_required
def compartilhar_view(request):
    """
    Destino do compartilhamento do Android (share_target do manifest.json).

    O app que compartilha manda title, text e url; o app do Mercado Livre
    costuma mandar "Nome do produto https://mercadolivre.com/sec/abc" no text.
    Redireciona para a tela de adicionar presente ja preenchida.
    """
    from urllib.parse import urlencode
    from .mercadolivre_api import eh_link_curto, expandir_link_curto

    titulo = request.GET.get('title', '').strip()
    texto = request.GET.get('text', '').strip()
    url = request.GET.get('url', '').strip()

    if not url:
        for origem in (texto, titulo):
            encontrado = URL_NO_TEXTO_RE.search(origem)
            if encontrado:
                url = encontrado.group(0).rstrip('.,;)')
                break

    # Descricao: o titulo, ou o texto sem o link
    descricao = titulo or URL_NO_TEXTO_RE.sub('', texto)
    descricao = ' '.join(descricao.split())

    if url and eh_link_curto(url):
        url = expandir_link_curto(url)

    params = {}
    if url:
        params['url'] = url
    else:
        messages.info(request, 'Não encontramos um link no conteúdo compartilhado. Preencha os dados manualmente.')
    if descricao:
        params['descricao'] = descricao

    logger.info(f"Compartilhamento recebido de {request.user.email}: url={bool(url)} descricao={bool(descricao)}")
    destino = reverse('adicionar_presente')
    return redirect(f"{destino}?{urlencode(params)}" if params else destino)


def acessos_resumo_view(request):
    """
    Resumo de acessos por hora e despertares do servidor, com sugestao de cron.

    Acesso: superusuario logado, ou o header 'X-Cron-Token' com o CRON_TOKEN
    (usado pelo workflow relatorio-acessos.yml, para a analise rodar sem
    ninguem precisar abrir a pagina).
    """
    import hmac
    from django.conf import settings
    from .acessos import resumo_acessos

    token_esperado = getattr(settings, 'CRON_TOKEN', '') or ''
    token_recebido = request.headers.get('X-Cron-Token', '')
    por_token = bool(token_esperado) and hmac.compare_digest(token_recebido, token_esperado)
    if not por_token and not request.user.is_superuser:
        return JsonResponse({'error': 'Apenas administradores'}, status=403)
    try:
        dias = min(max(int(request.GET.get('dias', 30)), 1), 365)
        limite = float(request.GET.get('limite', 5))
    except ValueError:
        return JsonResponse({'error': 'Parametros invalidos'}, status=400)
    return JsonResponse(resumo_acessos(dias=dias, limite_percentual=limite),
                        json_dumps_params={'ensure_ascii': False, 'indent': 2})

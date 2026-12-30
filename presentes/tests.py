import contextlib
import json
import re
import threading
from datetime import datetime, timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone
from django.urls import reverse

from .models import (
    Compra, Grupo, GrupoMembro, MercadoLivreToken, Notificacao, Presente, PrecoHistorico,
    PushSubscription, SugestaoCompra,
    Usuario,
)
from .mercadolivre_api import _titulo_da_descricao, buscar_produto, extrair_ids, obter_access_token
from .push import enviar_push
from .scrapers import ScraperFactory, limpar_url_rastreio
from .relevancia import calcular_relevancia, resultado_relevante
from .services import IAService


def _imagem_bytes(formato='PNG'):
    """Imagem minima valida no formato pedido, para testes que baixam fotos."""
    from io import BytesIO
    from PIL import Image
    saida = BytesIO()
    Image.new('RGB', (2, 2), (200, 30, 60)).save(saida, format=formato)
    return saida.getvalue()


class ConviteGrupoFluxoTest(TestCase):
    """
    Cobre o fluxo de entrada por link de convite, incluindo o caso de quem
    ainda nao tem conta: o convite precisa sobreviver ao cadastro e o usuario
    deve cair na tela principal ja com o grupo selecionado.
    """

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia Silva')
        self.url_convite = reverse('convite_grupo', args=[self.grupo.codigo_convite])

    def _dados_cadastro(self, email='novo@exemplo.com', username='novo'):
        return {
            'email': email,
            'nome': 'Novo Usuario',
            'telefone': '(31) 99876-5432',
            'password1': 'SenhaForte!2026',
            'password2': 'SenhaForte!2026',
        }

    def test_convite_deslogado_mostra_o_grupo_e_leva_o_next(self):
        """Quem ainda não tem conta vê de que grupo é o convite antes de se cadastrar."""
        dono = Usuario.objects.create_user(email='dono@exemplo.com', username='dono', password='x',
                                           first_name='Maxwell')
        GrupoMembro.objects.create(grupo=self.grupo, usuario=dono, e_mantenedor=True)
        resposta = self.client.get(self.url_convite)
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, 'Familia Silva')
        self.assertContains(resposta, 'Maxwell convidou você')
        self.assertContains(resposta, '1 participante')
        self.assertContains(resposta, f"{reverse('registro')}?next={self.url_convite}")
        self.assertContains(resposta, f"{reverse('login')}?next={self.url_convite}")
        self.assertFalse(GrupoMembro.objects.filter(grupo=self.grupo).exclude(usuario=dono).exists())

    def test_cadastro_respeita_next_e_consome_o_convite(self):
        """Regressao: o cadastro ignorava ?next=, jogava o usuario no dashboard
        sem grupo e ele terminava na tela de 'crie um grupo'."""
        resposta = self.client.post(
            f"{reverse('registro')}?next={self.url_convite}",
            self._dados_cadastro(),
            follow=True,
        )

        # Cadastro -> convite -> dashboard, sem passar por criar_grupo
        self.assertEqual(
            [url for url, _ in resposta.redirect_chain],
            [self.url_convite, reverse('dashboard')],
        )
        self.assertEqual(resposta.status_code, 200)

        usuario = Usuario.objects.get(email='novo@exemplo.com')
        self.assertEqual(usuario.grupo_ativo, self.grupo)
        self.assertTrue(GrupoMembro.objects.filter(grupo=self.grupo, usuario=usuario).exists())

    def test_cadastro_sem_next_continua_indo_para_o_dashboard(self):
        resposta = self.client.post(reverse('registro'), self._dados_cadastro())
        self.assertRedirects(resposta, reverse('dashboard'), target_status_code=302)

    def test_cadastro_ignora_next_para_host_externo(self):
        resposta = self.client.post(
            f"{reverse('registro')}?next=https://exemplo-malicioso.com/",
            self._dados_cadastro(),
        )
        self.assertRedirects(resposta, reverse('dashboard'), target_status_code=302)

    def test_convite_ativa_o_grupo_mesmo_com_outro_grupo_ja_ativo(self):
        outro = Grupo.objects.create(nome='Amigos do Trabalho')
        usuario = Usuario.objects.create_user(
            email='ja@exemplo.com', username='ja', password='SenhaForte!2026',
            first_name='Ja', last_name='Existe',
        )
        GrupoMembro.objects.create(grupo=outro, usuario=usuario)
        usuario.grupo_ativo = outro
        usuario.save()

        self.client.force_login(usuario)
        resposta = self.client.get(self.url_convite)
        self.assertRedirects(resposta, reverse('dashboard'))

        usuario.refresh_from_db()
        self.assertEqual(usuario.grupo_ativo, self.grupo)

    def test_convite_de_quem_ja_e_membro_leva_ao_dashboard(self):
        usuario = Usuario.objects.create_user(
            email='membro@exemplo.com', username='membro', password='SenhaForte!2026',
            first_name='Ja', last_name='Membro',
        )
        GrupoMembro.objects.create(grupo=self.grupo, usuario=usuario)

        self.client.force_login(usuario)
        resposta = self.client.get(self.url_convite)
        self.assertRedirects(resposta, reverse('dashboard'))

        usuario.refresh_from_db()
        self.assertEqual(usuario.grupo_ativo, self.grupo)
        self.assertEqual(GrupoMembro.objects.filter(grupo=self.grupo, usuario=usuario).count(), 1)

    def test_grupo_desativado_nao_entra(self):
        self.grupo.ativo = False
        self.grupo.save()
        usuario = Usuario.objects.create_user(
            email='x@exemplo.com', username='x', password='SenhaForte!2026',
            first_name='X', last_name='Y',
        )
        self.client.force_login(usuario)

        resposta = self.client.get(self.url_convite)
        self.assertRedirects(resposta, reverse("grupos_lista"), target_status_code=302)
        self.assertFalse(GrupoMembro.objects.filter(grupo=self.grupo, usuario=usuario).exists())


class ConvitePropagacaoNextTemplateTest(TestCase):
    """O ?next= precisa sobreviver a navegacao entre login e cadastro."""

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia Silva')
        self.url_convite = reverse('convite_grupo', args=[self.grupo.codigo_convite])

    def test_login_propaga_next_no_link_de_cadastro(self):
        resposta = self.client.get(f"{reverse('login')}?next={self.url_convite}")
        self.assertContains(resposta, f"{reverse('registro')}?next=")

    def test_registro_propaga_next_no_form_e_no_link_de_login(self):
        resposta = self.client.get(f"{reverse('registro')}?next={self.url_convite}")
        self.assertContains(resposta, 'name="next"')
        self.assertContains(resposta, f"{reverse('login')}?next=")


class ListaUsuariosImagemTest(TestCase):
    """
    As imagens dos presentes precisam ter tamanho fixo (360x270, 4:3 dentro do
    card de 360x428). Antes o tamanho vinha de aspect-ratio sobre a largura da
    coluna, e uma imagem alta esticava a linha inteira do grid.
    """

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia Silva')

        self.eu = Usuario.objects.create_user(
            email='eu@exemplo.com', username='eu', password='SenhaForte!2026',
            first_name='Eu', last_name='Mesmo',
        )
        self.outro = Usuario.objects.create_user(
            email='outro@exemplo.com', username='outro', password='SenhaForte!2026',
            first_name='Marcello', last_name='Silva',
        )
        for usuario in (self.eu, self.outro):
            GrupoMembro.objects.create(grupo=self.grupo, usuario=usuario)
            usuario.grupo_ativo = self.grupo
            usuario.save(update_fields=['grupo_ativo'])

        Presente.objects.create(
            grupo=self.grupo, usuario=self.outro,
            descricao='Perfume Dior Sauvage 200ml', preco='856.00',
        )

        self.client.force_login(self.eu)

    def test_caixa_de_imagem_tem_tamanho_fixo_nas_duas_visualizacoes(self):
        resposta = self.client.get(reverse('lista_usuarios'))
        self.assertEqual(resposta.status_code, 200)
        html = resposta.content.decode()

        # As duas views da pagina (por usuario e por produto) usam a caixa fixa
        self.assertEqual(html.count('presente-img-box bg-base-200'), 2)
        self.assertNotIn('aspect-[4/3]', html)

    def test_css_define_o_padrao_360x428(self):
        resposta = self.client.get(reverse('lista_usuarios'))
        html = resposta.content.decode()

        self.assertIn('max-width: 360px', html)
        self.assertIn('height: 270px', html)
        self.assertIn('object-fit: contain', html)


class ListaUsuariosCardUniformeTest(TestCase):
    """
    Todos os cards precisam ter a mesma altura. O que quebrava isso era a linha
    de preco do card comprado: selo "Comprado" + preco + temperatura + melhor
    oferta nao cabiam nos 328px uteis, a linha quebrava em duas e o card ficava
    19px mais alto (447 em vez de 428), levando a fileira inteira junto.

    Temperatura e melhor oferta agora aparecem so em item ativo - que e como a
    visualizacao "Por Membro" da mesma pagina ja se comportava. O selo saiu do
    corpo do card e virou o indicador "Ja comprado" no rodape.
    """

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia Silva')
        self.eu = Usuario.objects.create_user(
            email='eu@exemplo.com', username='eu', password='SenhaForte!2026',
            first_name='Eu', last_name='Mesmo',
        )
        self.outro = Usuario.objects.create_user(
            email='outro@exemplo.com', username='outro', password='SenhaForte!2026',
            first_name='Marcello', last_name='Silva',
        )
        for usuario in (self.eu, self.outro):
            GrupoMembro.objects.create(grupo=self.grupo, usuario=usuario)
            usuario.grupo_ativo = self.grupo
            usuario.save(update_fields=['grupo_ativo'])

        self.client.force_login(self.eu)

    def _presente(self, descricao, status):
        presente = Presente.objects.create(
            grupo=self.grupo, usuario=self.outro,
            descricao=descricao, preco='199.00', status=status,
        )
        # sugestao mais barata: e ela que alimenta o "a partir de" do card
        # (precisa ser plausivel: muito abaixo da referencia e tratada como outro produto)
        SugestaoCompra.objects.create(
            grupo=self.grupo, presente=presente,
            preco_sugerido='146.20', local_compra='Loja Teste',
        )
        return presente

    def test_item_ativo_mostra_a_melhor_oferta(self):
        self._presente('Perfume importado', 'ATIVO')

        html = self.client.get(reverse('lista_usuarios')).content.decode()
        self.assertIn('Melhor oferta encontrada', html)

    def test_item_comprado_nao_mostra_melhor_oferta(self):
        self._presente('Perfume importado', 'COMPRADO')

        html = self.client.get(reverse('lista_usuarios')).content.decode()
        self.assertNotIn('Melhor oferta encontrada', html)
        self.assertIn('Comprado', html)

    def test_selo_comprado_nao_ocupa_linha_propria_acima_do_titulo(self):
        """O selo discreto no corpo do card deu lugar ao banner COMPRADO,
        que fica logo abaixo da imagem e ocupa a largura toda."""
        self._presente('Perfume importado', 'COMPRADO')

        html = self.client.get(reverse('lista_usuarios')).content.decode()
        # o selo antigo tinha 'mb-2 self-start' por estar sozinho acima do titulo
        self.assertNotIn('bg-base-300 text-base-content/60 mb-2 self-start', html)
        self.assertIn('<div class="presente-banner-comprado">', html)


class ItemCompradoNaoPodeSerCompradoDeNovoTest(TestCase):
    """
    Na visualizacao por produto o card de item comprado ainda mostrava o botao
    "Comprar". O backend recusava a segunda compra, mas o usuario so descobria
    depois de clicar e confirmar, e recebia um aviso de erro.
    """

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia Silva')
        self.eu = Usuario.objects.create_user(
            email='eu@exemplo.com', username='eu', password='SenhaForte!2026',
            first_name='Eu', last_name='Mesmo',
        )
        self.dono = Usuario.objects.create_user(
            email='dono@exemplo.com', username='dono', password='SenhaForte!2026',
            first_name='Marcello', last_name='Silva',
        )
        for usuario in (self.eu, self.dono):
            GrupoMembro.objects.create(grupo=self.grupo, usuario=usuario)
            usuario.grupo_ativo = self.grupo
            usuario.save(update_fields=['grupo_ativo'])

        self.presente = Presente.objects.create(
            grupo=self.grupo, usuario=self.dono,
            descricao='Mata Formigas 10g, Formicel c/ 2 unidades', preco='28.00',
        )
        self.client.force_login(self.eu)

    def _html_lista(self):
        return self.client.get(reverse('lista_usuarios')).content.decode()

    def _comprar(self):
        self.presente.status = 'COMPRADO'
        self.presente.save(update_fields=['status'])

    def test_item_ativo_mostra_o_botao_comprar(self):
        html = self._html_lista()
        self.assertIn('<i class="bi bi-bag-heart"></i> Onde comprar', html)
        self.assertIn('Já comprei este presente', html)
        self.assertNotIn('<div class="presente-banner-comprado">', html)

    def test_item_comprado_nao_mostra_nada_de_compra(self):
        """Sem botao Comprar, sem sugestoes de lojas e sem link para a loja:
        nada que convide a comprar de novo."""
        SugestaoCompra.objects.create(
            grupo=self.grupo, presente=self.presente,
            preco_sugerido='19.90', local_compra='Loja Teste',
        )
        self.presente.url = 'https://loja.exemplo.com/produto'
        self.presente.save(update_fields=['url'])
        self._comprar()

        html = self._html_lista()
        self.assertNotIn('<i class="bi bi-bag-heart"></i> Onde comprar', html)
        self.assertNotIn('Já comprei este presente', html)
        self.assertNotIn(f'modalOndeComprar{self.presente.pk}', html)
        self.assertNotIn('https://loja.exemplo.com/produto', html)

    def test_item_comprado_mostra_o_banner(self):
        self._comprar()

        html = self._html_lista()
        self.assertIn('<div class="presente-banner-comprado">', html)
        self.assertIn('Comprado', html)

    def test_so_a_imagem_fica_em_cinza_nao_o_card(self):
        """O filter fica na caixa da imagem. No card inteiro ele atingiria
        toda a subarvore e deixaria o banner cinza tambem."""
        self._comprar()

        html = self._html_lista()
        self.assertIn('presente-comprado"', html)
        self.assertIn('.presente-comprado .presente-img-box', html)
        # a opacidade vai no filter: a classe opacity-75 perde para o
        # animate-slide-up, que termina em opacity:1 com fill-mode both
        self.assertIn('filter: grayscale(1) opacity(0.75)', html)
        self.assertNotIn("{% if presente.status == 'COMPRADO' %}grayscale", html)

    def test_backend_recusa_a_segunda_compra(self):
        primeira = self.client.post(reverse('marcar_comprado', args=[self.presente.pk]))
        self.assertEqual(primeira.status_code, 302)

        self.presente.refresh_from_db()
        self.assertEqual(self.presente.status, 'COMPRADO')
        self.assertEqual(Compra.objects.filter(presente=self.presente).count(), 1)

        # segunda tentativa (ex.: POST direto, botao antigo em cache, dois cliques)
        segunda = self.client.post(reverse('marcar_comprado', args=[self.presente.pk]))
        self.assertEqual(segunda.status_code, 302)
        self.assertEqual(
            Compra.objects.filter(presente=self.presente).count(), 1,
            'a segunda compra nao pode gerar um novo registro',
        )

    def test_nao_e_possivel_comprar_o_proprio_presente(self):
        meu = Presente.objects.create(
            grupo=self.grupo, usuario=self.eu, descricao='Presente meu', preco='10.00',
        )
        self.client.post(reverse('marcar_comprado', args=[meu.pk]))

        meu.refresh_from_db()
        self.assertEqual(meu.status, 'ATIVO')
        self.assertEqual(Compra.objects.filter(presente=meu).count(), 0)


class DesfazerCompraTest(TestCase):
    """'Já comprei' pode ser desfeito por alguns segundos; o dono só é avisado depois."""

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia')
        self.eu = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x', first_name='Eu')
        self.dono = Usuario.objects.create_user(email='ana@exemplo.com', username='ana', password='x', first_name='Ana')
        self.outro = Usuario.objects.create_user(email='bia@exemplo.com', username='bia', password='x', first_name='Bia')
        for usuario in (self.eu, self.dono, self.outro):
            GrupoMembro.objects.create(grupo=self.grupo, usuario=usuario)
            usuario.grupo_ativo = self.grupo
            usuario.save()
        self.presente = Presente.objects.create(grupo=self.grupo, usuario=self.dono, descricao='Livro', preco='40.00')
        self.client.force_login(self.eu)

    def _comprar(self):
        return self.client.post(reverse('marcar_comprado', args=[self.presente.pk]),
                                HTTP_REFERER='http://testserver' + reverse('lista_usuarios'))

    def _desfazer(self):
        return self.client.post(reverse('desfazer_compra', args=[self.presente.pk]),
                                HTTP_REFERER='http://testserver' + reverse('lista_usuarios'))

    def _avisos_do_dono(self):
        return Notificacao.objects.filter(usuario=self.dono).count()

    def test_comprar_mostra_aviso_com_desfazer_e_nao_avisa_o_dono_na_hora(self):
        resposta = self._comprar()
        self.assertRedirects(resposta, reverse('lista_usuarios') + f'#presente-{self.presente.pk}',
                             fetch_redirect_response=False)
        self.assertEqual(self._avisos_do_dono(), 0)

        html = self.client.get(reverse('lista_usuarios')).content.decode()
        self.assertIn('data-aviso-desfazer="Presente marcado como comprado!"', html)
        self.assertIn(f'action="{reverse("desfazer_compra", args=[self.presente.pk])}"', html)
        # A mensagem aparece uma vez só
        html = self.client.get(reverse('lista_usuarios')).content.decode()
        self.assertNotIn('data-aviso-desfazer="', html)

    def test_desfazer_no_prazo_volta_o_presente_e_nao_avisa_o_dono(self):
        from .emails import agendar_avisos_da_compra
        timers = []
        with mock.patch('presentes.emails.threading.Timer.start', lambda t: timers.append(t)), \
                self.captureOnCommitCallbacks(execute=True):
            self._comprar()
        self.assertEqual(len(timers), 1)
        self.assertTrue(agendar_avisos_da_compra)

        resposta = self._desfazer()
        self.assertRedirects(resposta, reverse('lista_usuarios') + f'#presente-{self.presente.pk}',
                             fetch_redirect_response=False)
        self.presente.refresh_from_db()
        self.assertEqual(self.presente.status, 'ATIVO')
        self.assertFalse(Compra.objects.filter(presente=self.presente).exists())

        # Passado o atraso, o aviso ao dono não sai: a compra foi desfeita
        with mock.patch('presentes.emails.connection.close'):
            timers[0].function()
        self.assertEqual(self._avisos_do_dono(), 0)

        html = self.client.get(reverse('lista_usuarios')).content.decode()
        self.assertIn('Compra desfeita', html)

    def test_sem_desfazer_o_dono_e_avisado_depois_do_prazo(self):
        from .emails import ATRASO_AVISO_COMPRA, PRAZO_DESFAZER_COMPRA
        self.assertGreater(ATRASO_AVISO_COMPRA, PRAZO_DESFAZER_COMPRA)
        timers = []
        with mock.patch('presentes.emails.threading.Timer.start', lambda t: timers.append(t)), \
                self.captureOnCommitCallbacks(execute=True):
            self._comprar()
        self.assertEqual(timers[0].interval, ATRASO_AVISO_COMPRA)
        with mock.patch('presentes.emails.connection.close'):
            timers[0].function()
        notificacao = Notificacao.objects.get(usuario=self.dono)
        self.assertIn('Livro', notificacao.mensagem)
        self.assertNotIn('Eu', notificacao.mensagem)

    def test_aviso_que_ja_saiu_some_ao_desfazer(self):
        from .emails import avisar_dono_da_compra
        self._comprar()
        avisar_dono_da_compra(Compra.objects.get(presente=self.presente).pk)
        self.assertEqual(self._avisos_do_dono(), 1)
        self._desfazer()
        self.assertEqual(self._avisos_do_dono(), 0)

    def test_fora_do_prazo_nao_desfaz(self):
        from .emails import PRAZO_DESFAZER_COMPRA
        self._comprar()
        Compra.objects.filter(presente=self.presente).update(
            data_compra=timezone.now() - timedelta(seconds=PRAZO_DESFAZER_COMPRA + 1))
        self._desfazer()
        self.presente.refresh_from_db()
        self.assertEqual(self.presente.status, 'COMPRADO')
        self.assertTrue(Compra.objects.filter(presente=self.presente).exists())

    def test_so_quem_comprou_pode_desfazer(self):
        self._comprar()
        self.client.force_login(self.outro)
        self._desfazer()
        self.presente.refresh_from_db()
        self.assertEqual(self.presente.status, 'COMPRADO')

    def test_desfazer_so_por_post(self):
        self._comprar()
        resposta = self.client.get(reverse('desfazer_compra', args=[self.presente.pk]))
        self.assertEqual(resposta.status_code, 405)


class MovimentoEToqueTest(TestCase):
    """Movimento reduzido, alvos de toque, foco visível, transição entre páginas e esqueleto."""

    @classmethod
    def setUpTestData(cls):
        from django.conf import settings
        caminho = settings.BASE_DIR / 'theme' / 'static' / 'css' / 'dist' / 'styles.css'
        cls.css = caminho.read_text(encoding='utf-8')

    def test_css_respeita_reduzir_movimento(self):
        self.assertRegex(self.css, r'@media \(prefers-reduced-motion:reduce\)\{[^@]*animation-duration:\.01ms!important')

    def test_css_tem_transicao_entre_paginas_com_topo_e_navegacao_parados(self):
        self.assertIn('@view-transition{navigation:auto}', self.css)
        self.assertIn('view-transition-name:topo-app', self.css)
        self.assertIn('view-transition-name:nav-inferior', self.css)

    def test_css_amplia_alvo_de_toque_e_tem_foco_visivel(self):
        self.assertIn('@media (pointer:coarse)', self.css)
        self.assertIn('max(100%,44px)', self.css)
        self.assertRegex(self.css, r':where\(a,button,[^)]*\):focus-visible\{outline:2px solid')

    def test_css_tem_esqueleto_e_saida_dos_avisos(self):
        self.assertIn('.esqueleto{', self.css)
        self.assertIn('.aviso-app.saindo{', self.css)

    def test_paginas_usam_o_topo_nomeado_e_o_esqueleto_na_busca(self):
        usuario = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x', first_name='Eu')
        grupo = Grupo.objects.create(nome='Familia')
        GrupoMembro.objects.create(grupo=grupo, usuario=usuario)
        usuario.grupo_ativo = grupo
        usuario.save()
        self.client.force_login(usuario)
        html = self.client.get(reverse('adicionar_presente')).content.decode()
        self.assertIn('class="topo-app ', html)
        self.assertIn("esqueleto(true)", html)


class RelevanciaDeResultadoTest(TestCase):
    """
    A busca de preco aceitava qualquer card que a pagina de resultados
    devolvesse, sem olhar o titulo. Um "Mata Formigas Formicel de R$ 28"
    terminava com melhor oferta de R$ 219 apontando para um serum facial.
    """

    FORMICEL = 'Mata Formigas 10g, Formicel c/ 2 unidades'

    def test_produto_sem_relacao_e_recusado(self):
        """O caso real relatado: serum facial no lugar do mata-formigas."""
        titulo = ('Serum TheSkcare Anti-envelhecimento de Celulas Tronco '
                  'de Maca com Colageno 30ml')
        self.assertEqual(calcular_relevancia(self.FORMICEL, titulo), 0.0)
        self.assertFalse(resultado_relevante(self.FORMICEL, titulo))

    def test_mesmo_produto_com_titulo_diferente_e_aceito(self):
        for titulo in (
            'Mata Formigas Formicel Gel 10g - 2 unidades',
            'Formicel Gel Mata Formigas Caseiras Tecnocell',
        ):
            with self.subTest(titulo=titulo):
                self.assertTrue(resultado_relevante(self.FORMICEL, titulo))

    def test_titulo_de_loja_verborragico_nao_e_punido(self):
        """Loja costuma encher o titulo de ruido; isso nao pode derrubar um
        resultado correto."""
        self.assertTrue(resultado_relevante(
            'Christian Dior Sauvage Eau De Toilette 200ml',
            'Perfume Masculino Dior Sauvage Eau de Toilette 200ml Importado Lacrado',
        ))

    def test_acessorio_do_produto_certo_e_recusado(self):
        """Acessorio e mais barato e venceria a ordenacao por menor preco."""
        presente = 'Smartwatch HUAWEI WATCH GT 6 Pro 46mm'
        for titulo in (
            'Pulseira de Silicone para Huawei Watch',
            'Pelicula de Vidro para Huawei Watch GT 6 Pro',
            'Capa Protetora para Huawei Watch GT 6',
        ):
            with self.subTest(titulo=titulo):
                self.assertFalse(resultado_relevante(presente, titulo))

    def test_acessorio_e_aceito_quando_o_presente_e_o_acessorio(self):
        self.assertTrue(resultado_relevante(
            'Capa de Silicone para controle PS5',
            'Capa de Silicone Protetora para Controle PS5 DualSense',
        ))

    def test_resultado_sem_titulo_e_recusado(self):
        """Sem titulo nao ha o que conferir - era por onde o produto errado
        entrava."""
        for titulo in ('', '   ', None):
            with self.subTest(titulo=titulo):
                self.assertFalse(resultado_relevante(self.FORMICEL, titulo))

    def test_numeros_e_unidades_nao_aproximam_produtos_diferentes(self):
        """"10g" e "2 unidades" nao identificam nada sozinhos."""
        self.assertFalse(resultado_relevante(
            self.FORMICEL, 'Creme Dental Infantil 10g kit com 2 unidades',
        ))

    def test_acentuacao_e_caixa_nao_atrapalham(self):
        self.assertTrue(resultado_relevante(
            'Máquina de Café Expresso Automática',
            'MAQUINA DE CAFE EXPRESSO AUTOMATICA INOX',
        ))


class SalvarSugestoesFiltraProdutoErradoTest(TestCase):
    """O filtro tambem vale para o que vem da IA, que erra o produto do mesmo
    jeito que o scraper."""

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia Silva')
        self.dono = Usuario.objects.create_user(
            email='dono@exemplo.com', username='dono', password='SenhaForte!2026',
            first_name='Marcello', last_name='Silva',
        )
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.dono)
        self.presente = Presente.objects.create(
            grupo=self.grupo, usuario=self.dono,
            descricao='Mata Formigas 10g, Formicel c/ 2 unidades', preco='28.00',
        )

    def test_sugestao_da_ia_com_produto_errado_nao_e_salva(self):
        IAService._salvar_sugestoes(self.presente, [
            {'loja': 'Magazine Luiza', 'produto': 'Serum TheSkcare Anti-envelhecimento 30ml',
             'url': 'https://magazineluiza.com.br/serum', 'preco': 219.66},
            {'loja': 'Zoom', 'produto': 'Serum TheSkcare Anti-envelhecimento 30ml',
             'url': 'https://zoom.com.br/serum', 'preco': 219.66},
        ])
        self.assertEqual(SugestaoCompra.objects.filter(presente=self.presente).count(), 0)

    def test_sugestao_da_ia_com_produto_certo_e_salva_com_o_titulo(self):
        IAService._salvar_sugestoes(self.presente, [
            {'loja': 'Amazon', 'produto': 'Mata Formigas Formicel Gel 10g 2 unidades',
             'url': 'https://amazon.com.br/formicel', 'preco': 28.00},
        ])
        sugestoes = SugestaoCompra.objects.filter(presente=self.presente)
        self.assertEqual(sugestoes.count(), 1)
        self.assertEqual(sugestoes.first().titulo_produto,
                         'Mata Formigas Formicel Gel 10g 2 unidades')

    def test_sugestao_da_ia_sem_o_campo_produto_nao_e_salva(self):
        """Era o formato antigo: sem titulo, nada podia ser conferido."""
        IAService._salvar_sugestoes(self.presente, [
            {'loja': 'Amazon', 'url': 'https://amazon.com.br/x', 'preco': 28.00},
        ])
        self.assertEqual(SugestaoCompra.objects.filter(presente=self.presente).count(), 0)

    def test_preco_de_produto_errado_nao_entra_no_historico(self):
        """Era o que estourava a temperatura do card em +684%."""
        IAService._salvar_sugestoes(self.presente, [
            {'loja': 'Zoom', 'produto': 'Serum TheSkcare Anti-envelhecimento 30ml',
             'url': 'https://zoom.com.br/serum', 'preco': 219.66},
        ])
        self.assertEqual(PrecoHistorico.objects.filter(presente=self.presente).count(), 0)


class BuscaDePrecoDescartaProdutoErradoTest(TestCase):
    """Caminho ponta a ponta do scraper, que foi onde o erro apareceu."""

    HTML_ZOOM = """
    <html><body>
      <div data-testid="product-card">
        <h2 data-testid="product-card::name">Serum TheSkcare Anti-envelhecimento 30ml</h2>
        <p data-testid="product-card::store-name">Menor preço via Magazine Luiza</p>
        <strong data-testid="product-card::price">R$ 219,66</strong>
        <a data-testid="product-card::card" href="/beleza/serum">ver</a>
      </div>
      <div data-testid="product-card">
        <h2 data-testid="product-card::name">Mata Formigas Formicel Gel 10g 2 unidades</h2>
        <p data-testid="product-card::store-name">Menor preço via Amazon</p>
        <strong data-testid="product-card::price">R$ 28,00</strong>
        <a data-testid="product-card::card" href="/casa/formicel">ver</a>
      </div>
    </body></html>
    """

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia Silva')
        self.dono = Usuario.objects.create_user(
            email='dono@exemplo.com', username='dono', password='SenhaForte!2026',
            first_name='Marcello', last_name='Silva',
        )
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.dono)
        self.presente = Presente.objects.create(
            grupo=self.grupo, usuario=self.dono,
            descricao='Mata Formigas 10g, Formicel c/ 2 unidades', preco='28.00',
        )

    def test_scraper_extrai_o_titulo_do_card(self):
        resposta = mock.Mock(status_code=200, content=self.HTML_ZOOM.encode())
        resposta.raise_for_status = mock.Mock()
        with mock.patch('presentes.services.requests.get', return_value=resposta):
            produtos = IAService.buscar_preco_zoom('Mata Formigas Formicel')

        self.assertEqual(len(produtos), 2)
        self.assertEqual(produtos[0]['titulo'], 'Serum TheSkcare Anti-envelhecimento 30ml')
        self.assertEqual(produtos[1]['titulo'], 'Mata Formigas Formicel Gel 10g 2 unidades')

    def test_so_o_resultado_do_produto_certo_vira_sugestao(self):
        resposta = mock.Mock(status_code=200, content=self.HTML_ZOOM.encode())
        resposta.raise_for_status = mock.Mock()

        with mock.patch('presentes.services.requests.get', return_value=resposta), \
                mock.patch.object(IAService, 'buscar_sugestoes_gemini',
                                  return_value=(False, 'sem chave')), \
                mock.patch.object(IAService, 'buscar_preco_buscape', return_value=[]), \
                mock.patch.object(IAService, 'buscar_imagem_para_presente', return_value=None):
            sucesso, _ = IAService.buscar_sugestoes_reais(self.presente)

        self.assertTrue(sucesso)
        sugestoes = list(SugestaoCompra.objects.filter(presente=self.presente))
        self.assertEqual(len(sugestoes), 1)
        self.assertEqual(sugestoes[0].titulo_produto,
                         'Mata Formigas Formicel Gel 10g 2 unidades')
        self.assertEqual(float(sugestoes[0].preco_sugerido), 28.00)

    def test_quando_nada_corresponde_nenhuma_sugestao_e_criada(self):
        html_so_errado = self.HTML_ZOOM.replace(
            '<h2 data-testid="product-card::name">Mata Formigas Formicel Gel 10g 2 unidades</h2>',
            '<h2 data-testid="product-card::name">Tablet Apple iPad 11 128GB</h2>',
        )
        resposta = mock.Mock(status_code=200, content=html_so_errado.encode())
        resposta.raise_for_status = mock.Mock()

        with mock.patch('presentes.services.requests.get', return_value=resposta), \
                mock.patch.object(IAService, 'buscar_sugestoes_gemini',
                                  return_value=(False, 'sem chave')), \
                mock.patch.object(IAService, 'buscar_preco_buscape', return_value=[]), \
                mock.patch.object(IAService, 'buscar_imagem_para_presente', return_value=None):
            sucesso, mensagem = IAService.buscar_sugestoes_reais(self.presente)

        self.assertFalse(sucesso)
        self.assertIn('corresponde', mensagem)
        self.assertEqual(SugestaoCompra.objects.filter(presente=self.presente).count(), 0)
        self.assertEqual(PrecoHistorico.objects.filter(presente=self.presente).count(), 0)


class LimparHistoricoPrecosTest(TestCase):
    """
    O filtro de relevancia impede novos precos errados, mas nao desfaz os que
    ja estao gravados - e sao eles que mantem a temperatura errada no card.
    """

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia Silva')
        self.dono = Usuario.objects.create_user(
            email='dono@exemplo.com', username='dono', password='SenhaForte!2026',
            first_name='Marcello', last_name='Silva',
        )
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.dono)

        # o caso relatado: item de R$ 28 com um ponto de R$ 219,66 de outro produto
        self.presente = Presente.objects.create(
            grupo=self.grupo, usuario=self.dono,
            descricao='Mata Formigas 10g, Formicel c/ 2 unidades', preco='28.00',
        )
        PrecoHistorico.objects.create(presente=self.presente, preco='28.00',
                                      loja='Amazon', fonte='cadastro')
        PrecoHistorico.objects.create(presente=self.presente, preco='27.50',
                                      loja='Amazon', fonte='pesquisa_semanal')
        self.ponto_errado = PrecoHistorico.objects.create(
            presente=self.presente, preco='219.66', loja='Zoom', fonte='sugestao')

    def _rodar(self, *args):
        saida = StringIO()
        call_command('limpar_historico_precos', *args, stdout=saida)
        return saida.getvalue()

    def test_sem_aplicar_nada_e_removido(self):
        saida = self._rodar()

        self.assertIn('219.66', saida)
        self.assertIn('--aplicar', saida)
        self.assertEqual(PrecoHistorico.objects.filter(presente=self.presente).count(), 3)

    def test_com_aplicar_o_ponto_errado_sai_e_os_certos_ficam(self):
        self._rodar('--aplicar')

        restantes = PrecoHistorico.objects.filter(presente=self.presente)
        self.assertEqual(restantes.count(), 2)
        self.assertFalse(restantes.filter(id=self.ponto_errado.id).exists())

    def test_temperatura_volta_ao_normal_depois_da_limpeza(self):
        self.assertEqual(self.presente.temperatura()['codigo'], 'frio')

        self._rodar('--aplicar')

        presente = Presente.objects.get(pk=self.presente.pk)
        self.assertNotEqual(presente.temperatura()['codigo'], 'frio')

    def test_preco_muito_abaixo_da_referencia_tambem_e_removido(self):
        """Acessorio barato no lugar do produto deixa o rastro para baixo."""
        barato = PrecoHistorico.objects.create(
            presente=self.presente, preco='2.00', loja='Zoom', fonte='sugestao')

        self._rodar('--aplicar')
        self.assertFalse(PrecoHistorico.objects.filter(id=barato.id).exists())

    def test_variacao_normal_de_preco_e_preservada(self):
        """Oscilacao real de mercado nao pode ser confundida com produto errado."""
        normal = PrecoHistorico.objects.create(
            presente=self.presente, preco='35.00', loja='Amazon', fonte='pesquisa_semanal')

        self._rodar('--aplicar')
        self.assertTrue(PrecoHistorico.objects.filter(id=normal.id).exists())

    def test_presente_sem_preco_de_referencia_e_ignorado(self):
        sem_preco = Presente.objects.create(
            grupo=self.grupo, usuario=self.dono, descricao='Presente sem preco')
        ponto = PrecoHistorico.objects.create(
            presente=sem_preco, preco='999.00', loja='Zoom', fonte='sugestao')

        self._rodar('--aplicar')
        self.assertTrue(PrecoHistorico.objects.filter(id=ponto.id).exists())

    def test_fator_mais_frouxo_preserva_o_ponto(self):
        self._rodar('--aplicar', '--fator', '10')
        self.assertTrue(PrecoHistorico.objects.filter(id=self.ponto_errado.id).exists())

    def test_limita_a_um_presente(self):
        outro = Presente.objects.create(
            grupo=self.grupo, usuario=self.dono, descricao='Outro presente', preco='50.00')
        ponto_outro = PrecoHistorico.objects.create(
            presente=outro, preco='900.00', loja='Zoom', fonte='sugestao')

        self._rodar('--aplicar', '--presente', str(self.presente.pk))

        self.assertFalse(PrecoHistorico.objects.filter(id=self.ponto_errado.id).exists())
        self.assertTrue(PrecoHistorico.objects.filter(id=ponto_outro.id).exists())

    def test_sugestoes_sem_titulo_saem_so_com_a_opcao(self):
        sem_titulo = SugestaoCompra.objects.create(
            grupo=self.grupo, presente=self.presente, local_compra='Zoom',
            url_compra='https://zoom.com.br/x', preco_sugerido='219.66')
        com_titulo = SugestaoCompra.objects.create(
            grupo=self.grupo, presente=self.presente, local_compra='Amazon',
            titulo_produto='Mata Formigas Formicel Gel 10g',
            url_compra='https://amazon.com.br/x', preco_sugerido='28.00')

        self._rodar('--aplicar')
        self.assertTrue(SugestaoCompra.objects.filter(id=sem_titulo.id).exists())

        self._rodar('--aplicar', '--sugestoes')
        self.assertFalse(SugestaoCompra.objects.filter(id=sem_titulo.id).exists())
        self.assertTrue(SugestaoCompra.objects.filter(id=com_titulo.id).exists())

    def test_fator_invalido_e_recusado(self):
        with self.assertRaises(CommandError):
            self._rodar('--fator', '1')


class ExtrairInfoProdutoBloqueioAntiRoboTest(TestCase):
    """Mercado Livre redireciona para /gz/account-verification quando bloqueia
    a consulta. Isso não é falha do parser: não deve abrir issue."""

    URL = 'https://www.mercadolivre.com.br/p/MLB2070594105?pdp_filters=item_id%3AMLB7136159042'

    def setUp(self):
        self.usuario = Usuario.objects.create_user(
            email='bloqueio@exemplo.com', username='bloqueio', password='SenhaForte!2026',
        )
        self.client.force_login(self.usuario)

    def _resposta_bloqueada(self):
        resposta = mock.Mock()
        resposta.url = 'https://www.mercadolivre.com.br/gz/account-verification?go=' + self.URL
        resposta.content = b'<html><head><title>Mercado Libre</title></head><body></body></html>'
        resposta.raise_for_status.return_value = None
        return resposta

    def test_bloqueio_retorna_erro_claro_sem_criar_issue(self):
        with mock.patch('presentes.scrapers.requests.get', return_value=self._resposta_bloqueada()), \
                mock.patch('presentes.github_helper.criar_issue_falha_scraping') as criar_issue:
            resposta = self.client.post(reverse('extrair_info_produto'), {'url': self.URL})

        self.assertEqual(resposta.status_code, 400)
        dados = resposta.json()
        self.assertEqual(dados['error_type'], 'blocked')
        self.assertIn('manualmente', dados['error'])
        criar_issue.assert_not_called()


@override_settings(MERCADOLIVRE_CLIENT_ID='app-id', MERCADOLIVRE_CLIENT_SECRET='app-secret')
class MercadoLivreAPITest(TestCase):
    URL = ('https://www.mercadolivre.com.br/p/MLB2070594105?pdp_filters=item_id%3AMLB7136159042'
           '&sid=cart#polycard_client=cart_list&wid=MLB7136159042&sid=cart')

    def _resposta(self, status, dados):
        resposta = mock.Mock(status_code=status, text=str(dados))
        resposta.json.return_value = dados
        return resposta

    def _token(self, expira_em):
        return MercadoLivreToken.objects.create(
            access_token='token-atual', refresh_token='refresh-atual', expira_em=expira_em,
        )

    def test_extrai_ids_de_anuncio_e_produto(self):
        self.assertEqual(extrair_ids(self.URL), ('MLB7136159042', 'MLB2070594105'))
        self.assertEqual(
            extrair_ids('https://produto.mercadolivre.com.br/MLB-123456789-fone-bluetooth-_JM'),
            ('MLB123456789', None),
        )

    def _api_falsa(self, rotas):
        """requests.get que responde conforme o caminho da URL ({trecho: (status, dados)})"""
        def get(url, **kwargs):
            for trecho, (status, dados) in rotas.items():
                if trecho in url:
                    return self._resposta(status, dados)
            return self._resposta(404, {'message': 'not_found'})
        return mock.patch('presentes.mercadolivre_api.requests.get', side_effect=get)

    # Respostas reais da API para anuncios de terceiros: /items bloqueado, catalogo liberado
    ROTAS_CATALOGO = {
        '/items/MLB7136159042/description': (200, {'plain_text': 'Paquímetro Manual 150 mm\n\nDetalhes...'}),
        '/items/': (403, {'message': 'Access to the requested resource is forbidden', 'error': 'access_denied'}),
        '/products/MLB2070594105/items': (200, {'results': [
            {'item_id': 'MLB5378977671', 'price': 31.76},
            {'item_id': 'MLB7136159042', 'price': 33.47},
        ]}),
        '/products/MLB2070594105': (200, {'name': 'Vernier Caliper',
                                          'pictures': [{'url': 'https://http2.mlstatic.com/cat.jpg'}]}),
    }

    def test_scraper_usa_catalogo_da_api(self):
        self._token(timezone.now() + timedelta(hours=1))

        # requests.get e o mesmo objeto nos dois modulos: um patch so cobre API e pagina
        with self._api_falsa(self.ROTAS_CATALOGO) as get:
            resultado = ScraperFactory.extract_product_info(self.URL)

        self.assertTrue(resultado['success'])
        self.assertEqual(resultado['titulo'], 'Paquímetro Manual 150 mm')
        self.assertEqual(resultado['preco'], 33.47)  # preco do anuncio do link, nao o menor
        self.assertEqual(resultado['imagem_url'], 'https://http2.mlstatic.com/cat.jpg')
        chamadas = [c.args[0] for c in get.call_args_list]
        self.assertTrue(all('api.mercadolibre.com' in url for url in chamadas))  # nao acessou a pagina
        self.assertEqual(get.call_args[1]['headers']['Authorization'], 'Bearer token-atual')

    def test_link_de_anuncio_acha_produto_pelo_titulo(self):
        self._token(timezone.now() + timedelta(hours=1))
        rotas = {
            '/products/search': (200, {'results': [{'id': 'MLB999'}, {'id': 'MLB2070594105'}]}),
            '/products/MLB999/items': (200, {'results': [{'item_id': 'MLB111', 'price': 10}]}),
            **self.ROTAS_CATALOGO,
        }
        url = 'https://produto.mercadolivre.com.br/MLB-7136159042-paquimetro-manual-150-mm-_JM'

        with self._api_falsa(rotas):
            resultado = buscar_produto(url)

        # MLB999 nao contem o anuncio: so o produto que contem e usado
        self.assertEqual(resultado, ('Paquímetro Manual 150 mm', 33.47, 'https://http2.mlstatic.com/cat.jpg'))

    def test_limite_de_consultas_tenta_de_novo(self):
        # Issue #43: HTTP 429 (local_rate_limited) passageiro
        self._token(timezone.now() + timedelta(hours=1))
        respostas_429 = iter([self._resposta(429, {'status': 429, 'message': 'local_rate_limited'})])
        precos = self.ROTAS_CATALOGO['/products/MLB2070594105/items'][1]

        def get(url, **kwargs):
            if '/products/MLB2070594105/items' in url:
                return next(respostas_429, None) or self._resposta(200, precos)
            for trecho, (status, dados) in self.ROTAS_CATALOGO.items():
                if trecho in url:
                    return self._resposta(status, dados)
            return self._resposta(404, {})

        with mock.patch('presentes.mercadolivre_api.requests.get', side_effect=get), \
                mock.patch('presentes.mercadolivre_api.time.sleep') as espera:
            resultado = buscar_produto(self.URL)
        self.assertEqual(resultado[1], 33.47)
        espera.assert_called_once()

    def test_limite_de_consultas_persistente_nao_abre_issue(self):
        self._token(timezone.now() + timedelta(hours=1))
        rotas = dict(self.ROTAS_CATALOGO)
        rotas['/products/MLB2070594105/items'] = (429, {'status': 429, 'message': 'local_rate_limited'})
        rotas = {'/products/MLB2070594105/items': rotas.pop('/products/MLB2070594105/items'), **rotas}

        with self._api_falsa(rotas), \
                mock.patch('presentes.mercadolivre_api.time.sleep'), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as criar_issue:
            resultado = ScraperFactory.extract_product_info(self.URL)

        self.assertTrue(resultado['success'])
        self.assertIsNone(resultado['preco'])
        self.assertEqual(resultado['imagem_url'], 'https://http2.mlstatic.com/cat.jpg')
        self.assertIn('limite de consultas', resultado['aviso'])
        criar_issue.assert_not_called()

    def test_link_de_anuncio_fora_do_catalogo_traz_so_titulo(self):
        self._token(timezone.now() + timedelta(hours=1))
        rotas = {'/products/search': (200, {'results': []}), '/items/': (403, {})}
        url = 'https://produto.mercadolivre.com.br/MLB-123456789-fone-bluetooth-sem-fio-_JM'

        with self._api_falsa(rotas):
            self.assertEqual(buscar_produto(url), ('Fone bluetooth sem fio', None, None))

    def test_obtem_token_por_client_credentials(self):
        novo = {'access_token': 'token-app', 'expires_in': 21600, 'scope': 'read'}

        with mock.patch('presentes.mercadolivre_api.requests.post', return_value=self._resposta(200, novo)) as post:
            self.assertEqual(obter_access_token(), 'token-app')

        self.assertEqual(post.call_args[1]['data']['grant_type'], 'client_credentials')
        self.assertEqual(post.call_args[1]['data']['client_id'], 'app-id')
        self.assertEqual(MercadoLivreToken.objects.get().access_token, 'token-app')

    def test_renova_token_vencido_e_guarda_novo_refresh(self):
        self._token(timezone.now() - timedelta(minutes=1))
        novo = {'access_token': 'token-novo', 'refresh_token': 'refresh-novo', 'expires_in': 21600}

        with mock.patch('presentes.mercadolivre_api.requests.post', return_value=self._resposta(200, novo)) as post:
            self.assertEqual(obter_access_token(), 'token-novo')

        self.assertEqual(post.call_args[1]['data']['grant_type'], 'refresh_token')
        self.assertEqual(post.call_args[1]['data']['refresh_token'], 'refresh-atual')
        token = MercadoLivreToken.objects.get()
        self.assertEqual(token.refresh_token, 'refresh-novo')

    @override_settings(MERCADOLIVRE_CLIENT_ID='', MERCADOLIVRE_CLIENT_SECRET='')
    def test_sem_credenciais_cai_na_pagina(self):
        with mock.patch('presentes.mercadolivre_api.requests.get') as api:
            self.assertIsNone(buscar_produto(self.URL))
        api.assert_not_called()

    def test_callback_rejeita_state_invalido(self):
        admin = Usuario.objects.create_superuser(
            email='admin@exemplo.com', username='admin', password='SenhaForte!2026',
        )
        self.client.force_login(admin)
        sessao = self.client.session
        sessao['mercadolivre_oauth_state'] = 'esperado'
        sessao.save()

        with mock.patch('presentes.mercadolivre_api.requests.post') as post:
            self.client.get(reverse('mercadolivre_callback'), {'code': 'abc', 'state': 'outro'})

        post.assert_not_called()
        self.assertFalse(MercadoLivreToken.objects.exists())

    def test_callback_guarda_token(self):
        admin = Usuario.objects.create_superuser(
            email='admin@exemplo.com', username='admin', password='SenhaForte!2026',
        )
        self.client.force_login(admin)
        sessao = self.client.session
        sessao['mercadolivre_oauth_state'] = 'esperado'
        sessao.save()
        dados = {'access_token': 'tok', 'refresh_token': 'ref', 'expires_in': 21600}

        with mock.patch('presentes.mercadolivre_api.requests.post', return_value=self._resposta(200, dados)) as post:
            self.client.get(reverse('mercadolivre_callback'), {'code': 'abc', 'state': 'esperado'})

        self.assertEqual(post.call_args[1]['data']['grant_type'], 'authorization_code')
        self.assertEqual(post.call_args[1]['data']['code'], 'abc')
        self.assertEqual(MercadoLivreToken.objects.get().refresh_token, 'ref')


class LembrarMeTest(TestCase):
    """O login com "Lembrar-me" dura SESSAO_DIAS, renova com o uso e não depende do processo do servidor."""

    def setUp(self):
        self.usuario = Usuario.objects.create_user(
            email='lembrar@exemplo.com', username='lembrar', password='SenhaForte!2026',
        )
        grupo = Grupo.objects.create(nome='Familia Lembrar')
        GrupoMembro.objects.create(grupo=grupo, usuario=self.usuario)
        self.usuario.grupo_ativo = grupo
        self.usuario.save()

    def _entrar(self, lembrar):
        dados = {'email': 'lembrar@exemplo.com', 'password': 'SenhaForte!2026'}
        if lembrar:
            dados['remember'] = '1'
        resposta = self.client.post(reverse('login'), dados)
        self.assertEqual(resposta.status_code, 302)
        return resposta

    def test_caixa_vem_marcada(self):
        self.assertContains(self.client.get(reverse('login')), 'name="remember" value="1" checked')

    def test_com_lembrar_o_cookie_dura_os_dias_configurados(self):
        from django.conf import settings

        resposta = self._entrar(lembrar=True)
        cookie = resposta.cookies[settings.SESSION_COOKIE_NAME]
        self.assertEqual(int(cookie['max-age']), settings.SESSION_COOKIE_AGE)
        self.assertGreaterEqual(settings.SESSION_COOKIE_AGE, 90 * 24 * 60 * 60)
        self.assertFalse(self.client.session.get_expire_at_browser_close())

    def test_sem_lembrar_termina_ao_fechar_o_navegador(self):
        from django.conf import settings

        resposta = self._entrar(lembrar=False)
        self.assertEqual(resposta.cookies[settings.SESSION_COOKIE_NAME]['max-age'], '')
        self.assertTrue(self.client.session.get_expire_at_browser_close())

    def test_login_fica_no_banco_e_vale_em_outro_processo(self):
        # Simula o Render reiniciando: um cliente novo, só com o cookie, continua logado
        from django.conf import settings
        from django.contrib.sessions.models import Session
        from django.test import Client

        self._entrar(lembrar=True)
        chave = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        self.assertTrue(Session.objects.filter(session_key=chave).exists())
        outro = Client()
        outro.cookies[settings.SESSION_COOKIE_NAME] = chave
        self.assertEqual(outro.get(reverse('editar_perfil')).status_code, 200)

    def test_uso_em_outro_dia_renova_a_validade(self):
        from django.conf import settings
        from django.utils import timezone

        from .sessao import CHAVE_RENOVACAO

        self._entrar(lembrar=True)
        sessao = self.client.session
        sessao[CHAVE_RENOVACAO] = '2000-01-01'
        sessao.save()
        resposta = self.client.get(reverse('editar_perfil'))
        self.assertIn(settings.SESSION_COOKIE_NAME, resposta.cookies)
        self.assertEqual(int(resposta.cookies[settings.SESSION_COOKIE_NAME]['max-age']), settings.SESSION_COOKIE_AGE)
        self.assertEqual(self.client.session[CHAVE_RENOVACAO], timezone.localdate().isoformat())
        # No mesmo dia não regrava a sessão a cada página
        self.assertNotIn(settings.SESSION_COOKIE_NAME, self.client.get(reverse('editar_perfil')).cookies)

    def test_sessao_sem_lembrar_nao_e_renovada(self):
        from django.conf import settings

        self._entrar(lembrar=False)
        self.client.get(reverse('editar_perfil'))
        resposta = self.client.get(reverse('editar_perfil'))
        self.assertNotIn(settings.SESSION_COOKIE_NAME, resposta.cookies)


class DialogosDoAppTest(TestCase):
    """Confirmações e avisos usam a janela do app (data-confirmar / dialogo.avisar), não confirm() e alert()."""

    NATIVO = r"\b(?:alert|confirm|prompt)\(\s*['\"]"

    def setUp(self):
        self.dono = Usuario.objects.create_user(email='dono@exemplo.com', username='dono', password='x',
                                                first_name='Ana')
        self.outro = Usuario.objects.create_user(email='outro@exemplo.com', username='outro', password='x',
                                                 first_name='Bia')
        self.grupo = Grupo.objects.create(nome='Familia')
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.dono, e_mantenedor=True)
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.outro)
        for u in (self.dono, self.outro):
            u.grupo_ativo = self.grupo
            u.save()
        Presente.objects.create(grupo=self.grupo, usuario=self.dono, descricao='Livro', preco=10)
        Presente.objects.create(grupo=self.grupo, usuario=self.outro, descricao='Caneca', preco=20)
        self.client.force_login(self.dono)

    def test_paginas_sem_confirm_ou_alert_do_navegador(self):
        urls = (reverse('meus_presentes'), reverse('grupos_lista'), reverse('lista_usuarios'),
                reverse('gerenciar_membros', args=[self.grupo.pk]), reverse('editar_grupo', args=[self.grupo.pk]),
                reverse('adicionar_presente'))
        for url in urls:
            with self.subTest(url=url):
                resposta = self.client.get(url)
                self.assertEqual(resposta.status_code, 200)
                html = resposta.content.decode()
                self.assertNotRegex(html, self.NATIVO)
                self.assertNotIn('onsubmit="return confirm', html)
                self.assertIn('id="dialogo-app"', html)

    def test_acoes_importantes_pedem_confirmacao_na_janela_do_app(self):
        casos = (
            (reverse('meus_presentes'), 'Atualizar os preços?'),
            (reverse('grupos_lista'), 'Sair do grupo?'),
            (reverse('gerenciar_membros', args=[self.grupo.pk]), 'Remover do grupo?'),
            (reverse('gerenciar_membros', args=[self.grupo.pk]), 'Desativar o grupo?'),
            (reverse('lista_usuarios'), 'Você já comprou este presente?'),
        )
        for url, titulo in casos:
            with self.subTest(titulo=titulo):
                self.assertContains(self.client.get(url), f'data-confirmar-titulo="{titulo}"')

    def test_janela_disponivel_tambem_deslogado(self):
        self.client.logout()
        html = self.client.get(reverse('login')).content.decode()
        self.assertIn('id="dialogo-app"', html)
        self.assertIn('window.dialogo', html)
        self.assertNotRegex(html, self.NATIVO)


class GraficoPrecoOndeComprarTest(TestCase):
    """A janela "Onde comprar" mostra o gráfico de evolução do preço (sumiu quando a janela foi refeita)."""

    def setUp(self):
        self.eu = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x')
        self.ana = Usuario.objects.create_user(email='ana@exemplo.com', username='ana', password='x', first_name='Ana')
        self.grupo = Grupo.objects.create(nome='Familia')
        for u in (self.eu, self.ana):
            GrupoMembro.objects.create(grupo=self.grupo, usuario=u)
            u.grupo_ativo = self.grupo
            u.save()
        self.fone = Presente.objects.create(grupo=self.grupo, usuario=self.ana, descricao='Fone', preco=289)
        for preco in (329.9, 319.9, 289):
            PrecoHistorico.objects.create(presente=self.fone, preco=preco, loja='KaBuM!')
        self.livro = Presente.objects.create(grupo=self.grupo, usuario=self.ana, descricao='Livro', preco=40)
        PrecoHistorico.objects.create(presente=self.livro, preco=40, loja='Amazon')
        self.client.force_login(self.eu)

    def _janela(self, html, presente):
        inicio = html.index(f'id="modalOndeComprar{presente.pk}"')
        return html[inicio:html.index('</dialog>', inicio)]

    def test_grafico_na_janela_da_lista_do_grupo_e_da_pagina_do_membro(self):
        for url in (reverse('lista_usuarios'), reverse('presentes_usuario', args=[self.ana.pk])):
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                janela = self._janela(html, self.fone)
                self.assertIn('data-grafico-preco', janela)
                self.assertIn('<polyline points="', janela)
                self.assertIn('Mín R$ 289,00 · Máx R$ 329,90', janela)
                # Coordenadas SVG com ponto decimal, mesmo em pt-br
                self.assertNotRegex(janela, r'points="[^"]*\d,\d+,')

    def test_sem_grafico_com_um_preco_so(self):
        html = self.client.get(reverse('lista_usuarios')).content.decode()
        self.assertNotIn('data-grafico-preco', self._janela(html, self.livro))


class PushRotasTest(TestCase):
    """Rotas usadas pelo cartão "Notificações neste aparelho" e pela sincronização do base.html."""

    def setUp(self):
        self.usuario = Usuario.objects.create_user(
            email='push@exemplo.com', username='push', password='SenhaForte!2026',
        )
        self.client.force_login(self.usuario)

    @override_settings(VAPID_PUBLIC_KEY='')
    def test_vapid_key_sem_chave_retorna_json_vazio(self):
        resposta = self.client.get('/api/push/vapid-key/')
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.json(), {'public_key': ''})

    @override_settings(VAPID_PUBLIC_KEY='chave-publica', VAPID_PRIVATE_KEY='privada', VAPID_ADMIN_EMAIL='a@b.com')
    def test_vapid_key_com_chave(self):
        self.assertEqual(self.client.get('/api/push/vapid-key/').json(), {'public_key': 'chave-publica'})

    @override_settings(VAPID_PUBLIC_KEY='chave-publica', VAPID_PRIVATE_KEY='')
    def test_vapid_key_sem_chave_privada_nao_oferece_push(self):
        # Sem a chave privada o servidor não consegue enviar: a tela não deve oferecer o botão
        self.assertEqual(self.client.get('/api/push/vapid-key/').json(), {'public_key': ''})

    def test_subscribe_salva_assinatura(self):
        dados = {'endpoint': 'https://push.exemplo.com/abc', 'keys': {'p256dh': 'p', 'auth': 'a'}}
        resposta = self.client.post('/api/push/subscribe/', data=dados, content_type='application/json')
        self.assertEqual(resposta.status_code, 200)
        self.assertTrue(PushSubscription.objects.filter(usuario=self.usuario, endpoint=dados['endpoint']).exists())

    def test_unsubscribe_remove_so_a_assinatura_do_usuario(self):
        PushSubscription.objects.create(usuario=self.usuario, endpoint='https://push.exemplo.com/abc',
                                        p256dh='p', auth='a')
        resposta = self.client.post('/api/push/unsubscribe/', data={'endpoint': 'https://push.exemplo.com/abc'},
                                    content_type='application/json')
        self.assertEqual(resposta.status_code, 200)
        self.assertFalse(PushSubscription.objects.exists())

    @override_settings(VAPID_PRIVATE_KEY='')
    def test_testar_sem_configuracao(self):
        resposta = self.client.post('/api/push/testar/')
        self.assertEqual(resposta.status_code, 503)
        self.assertIn('error', resposta.json())

    @override_settings(VAPID_PUBLIC_KEY='pub', VAPID_PRIVATE_KEY='priv', VAPID_ADMIN_EMAIL='a@b.com')
    def test_testar_envia_para_os_aparelhos(self):
        with mock.patch('presentes.push.enviar_push', return_value=2) as enviar:
            resposta = self.client.post('/api/push/testar/')
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.json(), {'entregues': 2})
        self.assertEqual(enviar.call_args[0][0], self.usuario)
        self.assertEqual(enviar.call_args[1]['tag'], 'teste')

    @override_settings(VAPID_PUBLIC_KEY='pub', VAPID_PRIVATE_KEY='priv', VAPID_ADMIN_EMAIL='a@b.com')
    def test_testar_sem_aparelho_assinado(self):
        with mock.patch('presentes.push.enviar_push', return_value=0):
            resposta = self.client.post('/api/push/testar/')
        self.assertEqual(resposta.status_code, 409)

    def test_testar_so_aceita_post_e_login(self):
        self.assertEqual(self.client.get('/api/push/testar/').status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.post('/api/push/testar/').status_code, 302)

    def _entrar_num_grupo(self):
        grupo = Grupo.objects.create(nome='Familia Push')
        GrupoMembro.objects.create(grupo=grupo, usuario=self.usuario)
        self.usuario.grupo_ativo = grupo
        self.usuario.save()

    def test_telas_mostram_cartao_de_notificacoes(self):
        self._entrar_num_grupo()
        for url in ('/notificacoes/', '/perfil/editar/'):
            resposta = self.client.get(url)
            self.assertEqual(resposta.status_code, 200, url)
            self.assertContains(resposta, 'data-push-card')
            self.assertContains(resposta, 'Ativar notificações')
            self.assertContains(resposta, 'Adicionar à Tela de Início')

    def test_pagina_nao_pede_permissao_ao_abrir(self):
        # O pedido de permissão só existe dentro de ativar(), chamado pelo botão
        self._entrar_num_grupo()
        resposta = self.client.get('/notificacoes/')
        self.assertEqual(resposta.status_code, 200)
        html = resposta.content.decode()
        self.assertEqual(html.count('Notification.requestPermission('), 1)
        self.assertNotIn('initPushNotifications', html)
        self.assertIn('window.notificacoesPush.sincronizar()', html)


class EnvioPushTest(TestCase):
    """Envio real pelo pywebpush, so com o POST ao servico de push simulado."""

    def setUp(self):
        import base64
        import os

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        from .push import gerar_chaves_vapid

        def b64url(dados):
            return base64.urlsafe_b64encode(dados).rstrip(b'=').decode()

        self.publica, self.privada = gerar_chaves_vapid()
        self.usuario = Usuario.objects.create_user(
            email='push@exemplo.com', username='push', password='SenhaForte!2026',
        )
        # Chaves que o navegador geraria ao assinar
        self.chave_navegador = ec.generate_private_key(ec.SECP256R1())
        self.auth = os.urandom(16)
        p256dh = self.chave_navegador.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        self.assinatura = PushSubscription.objects.create(
            usuario=self.usuario, endpoint='https://fcm.googleapis.com/fcm/send/abc',
            p256dh=b64url(p256dh), auth=b64url(self.auth),
        )

    def _settings(self):
        return override_settings(
            VAPID_PUBLIC_KEY=self.publica, VAPID_PRIVATE_KEY=self.privada,
            VAPID_ADMIN_EMAIL='maxwbh@gmail.com',
        )

    def test_envia_payload_criptografado_e_assinado(self):
        import json

        import http_ece

        with self._settings(), mock.patch('pywebpush.requests.post',
                                          return_value=mock.Mock(status_code=201)) as post:
            self.assertEqual(enviar_push(self.usuario, 'Seu presente foi comprado!'), 1)

        args, kwargs = post.call_args
        self.assertEqual(args[0], self.assinatura.endpoint)
        self.assertIn('vapid t=', kwargs['headers']['Authorization'])
        self.assertIn(f'k={self.publica}', kwargs['headers']['Authorization'])

        corpo = http_ece.decrypt(kwargs['data'], private_key=self.chave_navegador,
                                 auth_secret=self.auth, version='aes128gcm')
        self.assertEqual(json.loads(corpo), {
            'title': 'Lista de Presentes', 'body': 'Seu presente foi comprado!', 'url': '/notificacoes/',
        })

    def test_tag_vai_no_payload(self):
        import json

        import http_ece

        with self._settings(), mock.patch('pywebpush.requests.post',
                                          return_value=mock.Mock(status_code=201)) as post:
            enviar_push(self.usuario, 'Teste', tag='teste')
        corpo = http_ece.decrypt(post.call_args[1]['data'], private_key=self.chave_navegador,
                                 auth_secret=self.auth, version='aes128gcm')
        self.assertEqual(json.loads(corpo)['tag'], 'teste')

    def test_remove_assinatura_expirada(self):
        with self._settings(), mock.patch('pywebpush.requests.post',
                                          return_value=mock.Mock(status_code=410, text='Gone')):
            self.assertEqual(enviar_push(self.usuario, 'Teste'), 0)
        self.assertFalse(PushSubscription.objects.exists())

    def test_sem_chaves_nao_envia(self):
        with override_settings(VAPID_PRIVATE_KEY=''), mock.patch('pywebpush.requests.post') as post:
            self.assertEqual(enviar_push(self.usuario, 'Teste'), 0)
        post.assert_not_called()

    def test_notificacao_criada_dispara_push_apos_commit(self):
        with self._settings(), mock.patch('presentes.push.enviar_push') as enviar, \
                mock.patch('presentes.push.connection.close'):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                notificacao = Notificacao.objects.create(usuario=self.usuario, mensagem='Oi')
            self.assertEqual(len(callbacks), 1)
            # Executa a thread de forma sincrona para o teste
            with mock.patch('presentes.push.threading.Thread') as thread:
                callbacks[0]()
            alvo, args = thread.call_args[1]['target'], thread.call_args[1]['args']
            alvo(*args)
        enviar.assert_called_once_with(notificacao.usuario, 'Oi')


class ExtrairInfoProdutoTextoSemLinkTest(TestCase):
    """Nome do produto digitado no campo do link nao deve virar requisicao para 'https://sabonete natura'."""

    def setUp(self):
        self.usuario = Usuario.objects.create_user(
            email='link@exemplo.com', username='link', password='SenhaForte!2026',
        )
        self.client.force_login(self.usuario)

    def test_texto_sem_link_retorna_erro_claro_sem_acessar_rede(self):
        for texto in ('sabonete natura', 'sabonete'):
            with mock.patch('presentes.scrapers.requests.get') as get:
                resposta = self.client.post(reverse('extrair_info_produto'), {'url': texto})
            self.assertEqual(resposta.status_code, 400)
            self.assertEqual(resposta.json()['error_type'], 'invalid_url')
            get.assert_not_called()

    def test_link_sem_protocolo_continua_aceito(self):
        with mock.patch('presentes.scrapers.ScraperFactory.extract_product_info',
                        return_value={'success': True, 'titulo': 'Sabonete', 'preco': 10.0, 'imagem_url': ''}) as extrair:
            resposta = self.client.post(reverse('extrair_info_produto'), {'url': 'www.natura.com.br/p/sabonete'})
        self.assertEqual(resposta.status_code, 200)
        extrair.assert_called_once_with('https://www.natura.com.br/p/sabonete')


class CompartilharPeloCelularTest(TestCase):
    """Destino do share_target do manifest.json (compartilhar pelo Android)."""

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia')
        self.usuario = Usuario.objects.create_user(
            email='celular@exemplo.com', username='celular', password='SenhaForte!2026',
        )
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.usuario)
        self.usuario.grupo_ativo = self.grupo
        self.usuario.save()
        self.client.force_login(self.usuario)

    def _destino(self, resposta):
        from urllib.parse import parse_qs, urlparse
        self.assertEqual(resposta.status_code, 302)
        destino = urlparse(resposta['Location'])
        self.assertEqual(destino.path, reverse('adicionar_presente'))
        return {k: v[0] for k, v in parse_qs(destino.query).items()}

    def test_link_no_texto_como_o_app_do_mercado_livre(self):
        texto = 'Paquímetro Manual 150 mm https://produto.mercadolivre.com.br/MLB-7136159042-paquimetro-_JM'
        params = self._destino(self.client.get(reverse('compartilhar'), {'text': texto}))
        self.assertEqual(params['url'], 'https://produto.mercadolivre.com.br/MLB-7136159042-paquimetro-_JM')
        self.assertEqual(params['descricao'], 'Paquímetro Manual 150 mm')

    def test_campos_title_e_url(self):
        params = self._destino(self.client.get(reverse('compartilhar'), {
            'title': 'Fone Bluetooth', 'url': 'https://www.amazon.com.br/dp/B0TESTE',
        }))
        self.assertEqual(params, {'url': 'https://www.amazon.com.br/dp/B0TESTE', 'descricao': 'Fone Bluetooth'})

    def test_expande_link_curto(self):
        original = 'https://www.mercadolivre.com.br/p/MLB2070594105?pdp_filters=item_id%3AMLB7136159042'
        bloqueio = mock.Mock(url='https://www.mercadolivre.com.br/gz/account-verification?go='
                                 + 'https%3A%2F%2Fwww.mercadolivre.com.br%2Fp%2FMLB2070594105%3Fpdp_filters%3Ditem_id%253AMLB7136159042',
                             history=[])
        with mock.patch('presentes.mercadolivre_api.requests.get', return_value=bloqueio):
            params = self._destino(self.client.get(reverse('compartilhar'), {
                'text': 'Olha isso https://mercadolivre.com/sec/2abcXYZ',
            }))
        self.assertEqual(params['url'], original)

    def test_sem_link_preenche_so_a_descricao(self):
        params = self._destino(self.client.get(reverse('compartilhar'), {'text': 'Sabonete Natura'}))
        self.assertEqual(params, {'descricao': 'Sabonete Natura'})

    def test_tela_de_adicionar_ja_vem_preenchida_e_busca_sozinha(self):
        resposta = self.client.get(reverse('adicionar_presente'), {
            'url': 'https://www.amazon.com.br/dp/B0TESTE', 'descricao': 'Fone Bluetooth',
        })
        self.assertContains(resposta, 'value="https://www.amazon.com.br/dp/B0TESTE"')
        self.assertContains(resposta, 'Fone Bluetooth')
        # Busca automatica do link compartilhado
        self.assertContains(resposta, 'Link recebido pelo compartilhamento do celular')

    def test_tela_de_adicionar_ignora_url_que_nao_e_http(self):
        resposta = self.client.get(reverse('adicionar_presente'), {'url': 'javascript:alert(1)'})
        self.assertNotContains(resposta, 'javascript:alert(1)')
        self.assertNotContains(resposta, 'Link recebido pelo compartilhamento do celular')

    def test_manifest_declara_share_target(self):
        import json
        from pathlib import Path

        from django.conf import settings
        manifest = json.loads((Path(settings.BASE_DIR) / 'static' / 'manifest.json').read_text())
        self.assertEqual(manifest['share_target']['action'], reverse('compartilhar'))
        self.assertEqual(manifest['share_target']['params'], {'title': 'title', 'text': 'text', 'url': 'url'})


class RegistroAcessosTest(TestCase):
    """Despertares do servidor e acessos por hora para ajustar o keep-alive."""

    NAVEGADOR = 'Mozilla/5.0 (Linux; Android 14) Chrome/141.0 Mobile Safari/537.36'

    def setUp(self):
        from .acessos import RegistroAcessoMiddleware
        RegistroAcessoMiddleware._despertar_registrado = False

    def test_primeiro_acesso_registra_despertar_ignorando_health_do_render(self):
        from .models import DespertarServidor

        self.client.get('/health/', HTTP_USER_AGENT='Render/1.0')
        self.assertFalse(DespertarServidor.objects.exists())

        self.client.get(reverse('login'), HTTP_USER_AGENT=self.NAVEGADOR)
        self.client.get(reverse('login'), HTTP_USER_AGENT=self.NAVEGADOR)

        despertar = DespertarServidor.objects.get()
        self.assertEqual(despertar.origem, 'USUARIO')
        self.assertEqual(despertar.caminho, reverse('login'))

    def test_despertar_pelo_keep_alive_e_marcado_como_monitor(self):
        from .models import DespertarServidor

        self.client.get('/health/', HTTP_USER_AGENT='curl/8.5.0')
        self.assertEqual(DespertarServidor.objects.get().origem, 'MONITOR')

    def test_conta_so_acessos_de_pessoas(self):
        from .models import AcessoHora

        self.client.get(reverse('login'), HTTP_USER_AGENT=self.NAVEGADOR)
        self.client.get(reverse('login'), HTTP_USER_AGENT=self.NAVEGADOR)
        self.client.get('/health/', HTTP_USER_AGENT=self.NAVEGADOR)  # caminho ignorado
        self.client.get(reverse('login'), HTTP_USER_AGENT='curl/8.5.0')  # monitor

        registro = AcessoHora.objects.get()
        self.assertEqual(registro.acessos, 2)
        self.assertEqual(registro.hora, timezone.localtime().hour)

    def test_resumo_sugere_cron_utc_para_horas_de_pico(self):
        from .acessos import resumo_acessos
        from .models import AcessoHora

        hoje = timezone.localdate()
        AcessoHora.objects.create(data=hoje, hora=20, acessos=80)  # pico a noite
        AcessoHora.objects.create(data=hoje, hora=21, acessos=15)
        AcessoHora.objects.create(data=hoje, hora=3, acessos=5)

        resumo = resumo_acessos(dias=7, limite_percentual=10)

        self.assertEqual(resumo['total_acessos'], 100)
        self.assertEqual(resumo['horas_pico'], [20, 21])
        # Uma hora antes do pico: 19h-21h em Sao Paulo (UTC-3) = 22h-00h UTC
        self.assertEqual(resumo['faixas_sugeridas_local'], ['19:00-21:59'])
        self.assertEqual(resumo['cron_keep_alive_utc'], ['*/14 0 * * *', '*/14 22-23 * * *'])

    def test_resumo_estima_espera_e_acerto_do_monitor(self):
        import datetime
        from .acessos import resumo_acessos
        from .models import AcessoHora, DespertarServidor

        ontem = timezone.localdate() - timedelta(days=1)
        fuso = timezone.get_current_timezone()

        def quando(hora, minuto=5):
            return datetime.datetime.combine(ontem, datetime.time(hora, minuto), tzinfo=fuso)

        # Tres periodos de uso: 8-9h, 14h e 20h
        for hora in (8, 9, 14, 20):
            AcessoHora.objects.create(data=ontem, hora=hora, acessos=10)
        # 8h: a pessoa acordou o servidor (esperou)
        DespertarServidor.objects.create(iniciado_em=quando(8), primeiro_acesso_em=quando(8), origem='USUARIO')
        # 13h: o monitor acordou e houve acesso as 14h (ping util, sem espera)
        DespertarServidor.objects.create(iniciado_em=quando(13, 50), primeiro_acesso_em=quando(13, 50),
                                         origem='MONITOR')
        # 3h: o monitor acordou e ninguem acessou (ping perdido)
        DespertarServidor.objects.create(iniciado_em=quando(3), primeiro_acesso_em=quando(3), origem='MONITOR')

        espera = resumo_acessos(dias=7)['espera']

        self.assertEqual(espera['periodos_de_uso'], 3)
        self.assertEqual(espera['com_espera'], 1)
        self.assertEqual(espera['sem_espera'], 2)
        self.assertEqual(espera['despertares_monitor'], 2)
        self.assertEqual(espera['despertares_monitor_uteis'], 1)
        self.assertEqual(espera['acerto_monitor_percentual'], 50.0)

    def test_resumo_so_para_superusuario(self):
        usuario = Usuario.objects.create_user(email='comum@exemplo.com', username='comum', password='SenhaForte!2026')
        self.client.force_login(usuario)
        self.assertEqual(self.client.get(reverse('acessos_resumo')).status_code, 403)

        admin = Usuario.objects.create_superuser(email='adm@exemplo.com', username='adm', password='SenhaForte!2026')
        self.client.force_login(admin)
        resposta = self.client.get(reverse('acessos_resumo'), {'dias': 7})
        self.assertEqual(resposta.status_code, 200)
        self.assertIn('cron_keep_alive_utc', resposta.json())

    @override_settings(CRON_TOKEN='token-relatorio')
    def test_resumo_com_token_do_cron_sem_login(self):
        # Workflow relatorio-acessos.yml: analise sem precisar de alguem logado
        url = reverse('acessos_resumo')
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get(url, HTTP_X_CRON_TOKEN='errado').status_code, 403)
        resposta = self.client.get(url, {'dias': 7}, HTTP_X_CRON_TOKEN='token-relatorio')
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.json()['periodo_dias'], 7)

    @override_settings(CRON_TOKEN='')
    def test_sem_cron_token_configurado_header_vazio_nao_libera(self):
        resposta = self.client.get(reverse('acessos_resumo'), HTTP_X_CRON_TOKEN='')
        self.assertEqual(resposta.status_code, 403)


class SenhaSimplesTest(TestCase):
    """Senha simples de 4 digitos permitida no cadastro e na redefinicao."""

    def test_validador_aceita_quatro_digitos_e_recusa_menos(self):
        from django.contrib.auth.password_validation import validate_password
        from django.core.exceptions import ValidationError

        validate_password('1234')
        with self.assertRaises(ValidationError):
            validate_password('123')


class RedefinicaoSenhaTest(TestCase):
    """Token sem estado (vale depois de o servidor reiniciar) e e-mail opcional."""

    def setUp(self):
        self.usuario = Usuario.objects.create_user(
            email='ana@exemplo.com', username='ana', password='SenhaAntiga!2026', first_name='Ana',
        )

    def test_link_redefine_senha_uma_unica_vez(self):
        from .senha import token_redefinicao

        url = reverse('redefinir_senha', args=[token_redefinicao(self.usuario)])
        self.assertContains(self.client.get(url), 'name="nova_senha"')

        resposta = self.client.post(url, {'nova_senha': '1234', 'confirmar_senha': '1234'})
        self.assertRedirects(resposta, reverse('login'), fetch_redirect_response=False)
        self.usuario.refresh_from_db()
        self.assertTrue(self.usuario.check_password('1234'))

        # Trocar a senha invalida o link
        self.assertNotContains(self.client.get(url), 'name="nova_senha"')

    def test_token_invalido(self):
        resposta = self.client.get(reverse('redefinir_senha', args=['abc.def']))
        self.assertNotContains(resposta, 'name="nova_senha"')

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend')
    def test_sem_email_configurado_orienta_procurar_administrador(self):
        with mock.patch('presentes.emails.EmailMultiAlternatives.send') as enviar:
            resposta = self.client.post(reverse('esqueceu_senha'), {'email': 'ana@exemplo.com'})
        self.assertContains(resposta, 'Peça ao administrador')
        enviar.assert_not_called()

    @override_settings(EMAIL_BACKEND='presentes.email_backend.BrevoEmailBackend', BREVO_API_KEY='chave-teste',
                       DEFAULT_FROM_EMAIL='Lista de Presentes <maxwbh@gmail.com>')
    def test_envia_email_pela_api_da_brevo(self):
        from .senha import usuario_do_token

        with mock.patch('presentes.email_backend.requests.post',
                        return_value=mock.Mock(status_code=201)) as post:
            resposta = self.client.post(reverse('esqueceu_senha'), {'email': 'ana@exemplo.com'})

        self.assertContains(resposta, 'você receberá as instruções')
        args, kwargs = post.call_args
        self.assertEqual(args[0], 'https://api.brevo.com/v3/smtp/email')
        self.assertEqual(kwargs['headers']['api-key'], 'chave-teste')
        self.assertEqual(kwargs['json']['sender'], {'email': 'maxwbh@gmail.com', 'name': 'Lista de Presentes'})
        self.assertEqual(kwargs['json']['to'], [{'email': 'ana@exemplo.com'}])
        # O link enviado funciona
        token = re.search(r'/redefinir-senha/([^/]+)/', kwargs['json']['textContent']).group(1)
        self.assertEqual(usuario_do_token(token), self.usuario)

    def test_acao_do_admin_gera_link(self):
        admin_user = Usuario.objects.create_superuser(email='adm@exemplo.com', username='adm', password='SenhaForte!2026')
        self.client.force_login(admin_user)
        resposta = self.client.post(reverse('admin:presentes_usuario_changelist'), {
            'action': 'gerar_link_redefinicao_senha', '_selected_action': [self.usuario.pk],
        }, follow=True)
        self.assertContains(resposta, '/redefinir-senha/')


class ScraperBloqueioCaptchaTest(TestCase):
    """Issue #7: pagina de captcha (Radware) tratada como produto."""

    def test_pagina_de_captcha_vira_bloqueio(self):
        html = b'<html><head><title>Radware Bot Manager Captcha</title></head><body></body></html>'
        resposta = mock.Mock(url='https://www.lojadomecanico.com.br/produto/604405', content=html)
        resposta.raise_for_status.return_value = None
        with mock.patch('presentes.scrapers.requests.get', return_value=resposta), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as criar_issue:
            resultado = ScraperFactory.extract_product_info('https://www.lojadomecanico.com.br/produto/604405')
        self.assertEqual(resultado['error_type'], 'blocked')
        criar_issue.assert_not_called()


@override_settings(GITHUB_AUTO_CREATE_ISSUES=True, GITHUB_TOKEN='token-teste')
class IssueDuplicadaTest(TestCase):
    """Issues #12, #13 e #14: a mesma issue criada varias vezes."""

    def setUp(self):
        from . import github_helper
        github_helper._ISSUES_RECENTES.clear()

    def test_issue_recem_criada_nao_duplica_mesmo_sem_aparecer_na_listagem(self):
        # Issues #26 a #29: a listagem do GitHub ainda nao mostrava a issue criada
        # segundos antes, e a mesma issue foi aberta 4 vezes
        from .github_helper import criar_issue_erro_geral

        criada = mock.Mock(status_code=201, json=mock.Mock(return_value={
            'number': 26, 'html_url': 'u', 'body': 'URL: https://loja.com/1',
            'comments': 0, 'comments_url': 'https://api.github.com/repos/x/y/issues/26/comments'}))
        with mock.patch('presentes.github_helper.requests.get',
                        return_value=mock.Mock(status_code=200, json=mock.Mock(return_value=[]))), \
                mock.patch('presentes.github_helper.requests.post', return_value=criada) as post:
            primeira = criar_issue_erro_geral('[AUTO] Site X', 'URL: https://loja.com/1',
                                              contexto={'URL': 'https://loja.com/1'})
            segunda = criar_issue_erro_geral('[AUTO] Site X', 'URL: https://loja.com/1',
                                             contexto={'URL': 'https://loja.com/1'})

        post.assert_called_once()
        self.assertEqual(primeira['issue_number'], 26)
        self.assertEqual(segunda['issue_number'], 26)

    def test_reaproveita_issue_aberta_com_mesmo_titulo(self):
        from .github_helper import criar_issue_erro_geral

        abertas = [{'number': 12, 'title': '[AUTO] Site não mapeado: www.comprasparaguai.com.br',
                    'html_url': 'https://github.com/Maxwbh/Lista_de_Presentes/issues/12'}]
        with mock.patch('presentes.github_helper.requests.get',
                        return_value=mock.Mock(status_code=200, json=mock.Mock(return_value=abertas))), \
                mock.patch('presentes.github_helper.requests.post') as post:
            resultado = criar_issue_erro_geral('[AUTO] Site não mapeado: www.comprasparaguai.com.br', 'x')

        post.assert_not_called()
        self.assertEqual(resultado['issue_number'], 12)

    def test_nova_ocorrencia_vira_comentario_na_issue_aberta(self):
        from .github_helper import criar_issue_erro_geral

        abertas = [{'number': 22, 'title': '[AUTO] Leitura incompleta em site mapeado: produto.mercadolivre.com.br',
                    'html_url': 'u', 'body': 'URL: https://produto.mercadolivre.com.br/MLB-1',
                    'comments': 0, 'comments_url': 'https://api.github.com/repos/x/y/issues/22/comments'}]
        with mock.patch('presentes.github_helper.requests.get',
                        return_value=mock.Mock(status_code=200, json=mock.Mock(return_value=abertas))), \
                mock.patch('presentes.github_helper.requests.post') as post:
            criar_issue_erro_geral(abertas[0]['title'], 'detalhes do MLB-2',
                                   contexto={'URL': 'https://produto.mercadolivre.com.br/MLB-2'})
            # A mesma URL de novo nao comenta outra vez
            criar_issue_erro_geral(abertas[0]['title'], 'detalhes do MLB-1',
                                   contexto={'URL': 'https://produto.mercadolivre.com.br/MLB-1'})

        post.assert_called_once()
        self.assertEqual(post.call_args[0][0], abertas[0]['comments_url'])
        self.assertIn('Nova ocorrência', post.call_args[1]['json']['body'])
        self.assertIn('detalhes do MLB-2', post.call_args[1]['json']['body'])

    def test_cria_quando_nao_existe(self):
        from .github_helper import criar_issue_erro_geral

        criada = mock.Mock(status_code=201, json=mock.Mock(return_value={'number': 20, 'html_url': 'u'}))
        with mock.patch('presentes.github_helper.requests.get',
                        return_value=mock.Mock(status_code=200, json=mock.Mock(return_value=[]))), \
                mock.patch('presentes.github_helper.requests.post', return_value=criada) as post:
            resultado = criar_issue_erro_geral('[AUTO] Site novo', 'x')

        post.assert_called_once()
        self.assertEqual(resultado['issue_number'], 20)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
                   DEFAULT_FROM_EMAIL='ListadePresentes <no-reply@exemplo.com>',
                   SITE_URL='https://lista.exemplo.com')
class EmailsTest(TestCase):
    """Redefinicao de senha, boas-vindas e presente comprado."""

    @contextlib.contextmanager
    def _enviar_apos_commit(self):
        """
        Roda os envios agendados para depois do commit, de forma sincrona.

        O connection.close() da thread fica simulado durante todo o bloco,
        inclusive quando os callbacks rodam na saida do
        captureOnCommitCallbacks: senao fecharia a conexao do proprio teste
        (no PostgreSQL do CI isso quebra os testes seguintes).
        """
        def iniciar(thread):
            # Timer (aviso ao dono depois do prazo para desfazer) roda sem esperar
            if isinstance(thread, threading.Timer):
                thread.function(*thread.args, **thread.kwargs)
            else:
                thread._target(*thread._args, **thread._kwargs)
        with mock.patch('presentes.emails.connection.close'), \
                mock.patch('presentes.emails.threading.Thread.start', iniciar), \
                self.captureOnCommitCallbacks(execute=True):
            yield

    def test_boas_vindas_no_cadastro(self):
        from django.core import mail

        with self._enviar_apos_commit():
            self.client.post(reverse('registro'), {
                'email': 'novo@exemplo.com', 'nome': 'Bia Souza', 'telefone': '31998765432',
                'password1': '1234', 'password2': '1234', 'avatar': 'avatar1',
            })

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ['novo@exemplo.com'])
        self.assertIn('Bem-vindo', email.subject)
        self.assertIn('Bia', email.body)
        self.assertIn('https://lista.exemplo.com/adicionar-presente/', email.body)
        self.assertIn('Adicionar meu primeiro presente', email.alternatives[0][0])

    def test_presente_comprado_avisa_dono_sem_dizer_quem_comprou(self):
        from django.core import mail

        grupo = Grupo.objects.create(nome='Familia')
        dono = Usuario.objects.create_user(email='dono@exemplo.com', username='dono', password='1234', first_name='Ana')
        comprador = Usuario.objects.create_user(email='comprador@exemplo.com', username='comp', password='1234',
                                                first_name='Carlos')
        for usuario in (dono, comprador):
            GrupoMembro.objects.create(grupo=grupo, usuario=usuario)
            usuario.grupo_ativo = grupo
            usuario.save()
        presente = Presente.objects.create(grupo=grupo, usuario=dono, descricao='Fone & Capa', preco='99.90')

        self.client.force_login(comprador)
        with self._enviar_apos_commit():
            self.client.post(reverse('marcar_comprado', args=[presente.pk]))

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ['dono@exemplo.com'])
        self.assertIn('Fone & Capa', email.body)  # texto sem escapar HTML
        self.assertNotIn('Carlos', email.body)
        self.assertNotIn('Carlos', email.alternatives[0][0])

    def test_redefinicao_envia_texto_e_html_com_o_link(self):
        from django.core import mail

        Usuario.objects.create_user(email='ana@exemplo.com', username='ana', password='1234', first_name='Ana')
        self.client.post(reverse('esqueceu_senha'), {'email': 'ana@exemplo.com'})

        email = mail.outbox[0]
        link = re.search(r'https?://\S+/redefinir-senha/\S+/', email.body).group(0)
        self.assertIn(link, email.alternatives[0][0])
        self.assertIn('24 horas', email.body)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend')
    def test_sem_email_configurado_nao_agenda_nada(self):
        from .emails import agendar_boas_vindas

        usuario = Usuario.objects.create_user(email='x@exemplo.com', username='x', password='1234')
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            agendar_boas_vindas(usuario)
        self.assertEqual(callbacks, [])


class IssueSiteNaoMapeadoTest(TestCase):
    """Issue de site nao mapeado so quando o scraper generico le os dados de forma incompleta."""

    def _extrair(self, html):
        resposta = mock.Mock(url='https://loja-nova.com.br/produto/1', content=html)
        resposta.raise_for_status.return_value = None
        with mock.patch('presentes.scrapers.requests.get', return_value=resposta), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as criar_issue:
            resultado = ScraperFactory.extract_product_info('https://loja-nova.com.br/produto/1')
        return resultado, criar_issue

    def test_leitura_completa_nao_abre_issue(self):
        html = (b'<html><head><title>Loja</title>'
                b'<meta property="og:title" content="Shampoo 1L">'
                b'<meta property="og:image" content="https://loja-nova.com.br/foto.jpg">'
                b'<meta property="product:price:amount" content="309.90"></head></html>')
        resultado, criar_issue = self._extrair(html)
        self.assertTrue(resultado['success'])
        criar_issue.assert_not_called()

    def test_leitura_sem_preco_abre_issue(self):
        html = (b'<html><head><title>Loja</title>'
                b'<meta property="og:title" content="Shampoo 1L">'
                b'<meta property="og:image" content="https://loja-nova.com.br/foto.jpg"></head></html>')
        resultado, criar_issue = self._extrair(html)
        self.assertTrue(resultado['success'])
        criar_issue.assert_called_once()
        self.assertEqual(criar_issue.call_args[1]['titulo'], '[AUTO] Site não mapeado: loja-nova.com.br')
        # A issue mostra o log da leitura (resposta da pagina)
        descricao = criar_issue.call_args[1]['descricao']
        self.assertIn('### Log da Extração', descricao)
        self.assertIn('HTTP', descricao)

    def test_leitura_sem_imagem_abre_issue_dizendo_o_que_faltou(self):
        html = (b'<html><head><title>Loja</title>'
                b'<meta property="og:title" content="Shampoo 1L">'
                b'<meta property="product:price:amount" content="309.90"></head></html>')
        resultado, criar_issue = self._extrair(html)
        self.assertTrue(resultado['success'])
        criar_issue.assert_called_once()
        self.assertIn('faltou: imagem', criar_issue.call_args[1]['descricao'])
        self.assertEqual(criar_issue.call_args[1]['contexto']['Dados faltando'], 'imagem')

    def test_leitura_sem_titulo_abre_issue_de_falha_de_extracao(self):
        html = (b'<html><head>'
                b'<meta property="og:image" content="https://loja-nova.com.br/foto.jpg">'
                b'<meta property="product:price:amount" content="309.90"></head></html>')
        resposta = mock.Mock(url='https://loja-nova.com.br/produto/1', content=html)
        resposta.raise_for_status.return_value = None
        with mock.patch('presentes.scrapers.requests.get', return_value=resposta), \
                mock.patch('presentes.github_helper.criar_issue_falha_scraping') as falha_scraping:
            resultado = ScraperFactory.extract_product_info('https://loja-nova.com.br/produto/1')
        self.assertEqual(resultado['error_type'], 'parsing')
        falha_scraping.assert_called_once()
        kwargs = falha_scraping.call_args[1]
        self.assertIn('Nao foi possivel extrair titulo', kwargs['erro'])
        self.assertTrue(any('Página obtida' in linha for linha in kwargs['log_extracao']))
        self.assertTrue(resultado['log_extracao'])

    def test_descricao_com_aviso_entre_simbolos_nao_vira_titulo(self):
        texto = '*****************ATENÇÃO FRETE GRÁTIS ******************\nPelúcia de vaca 45 cm\n'
        with mock.patch('presentes.mercadolivre_api._get', return_value={'plain_text': texto}):
            self.assertEqual(_titulo_da_descricao('MLB123', 'token'), 'Pelúcia de vaca 45 cm')

    def test_anuncio_ml_fora_do_catalogo_nao_abre_issue(self):
        # Limite do Mercado Livre, nao defeito no codigo: so informa o motivo
        url = 'https://produto.mercadolivre.com.br/MLB-5186755357'
        with mock.patch('presentes.mercadolivre_api.buscar_produto', return_value=('Pelúcia', None, None)), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as criar_issue:
            resultado = ScraperFactory.extract_product_info(url)
        self.assertTrue(resultado['success'])
        self.assertIn('fora do catálogo', resultado['aviso'])
        criar_issue.assert_not_called()

    def test_site_mapeado_sem_motivo_conhecido_continua_abrindo_issue(self):
        url = 'https://produto.mercadolivre.com.br/MLB-5186755357'
        with mock.patch('presentes.mercadolivre_api.buscar_produto', return_value=('Pelúcia', 99.9, None)), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as criar_issue:
            ScraperFactory.extract_product_info(url)
        criar_issue.assert_called_once()
        self.assertIn('bug', criar_issue.call_args[1]['labels'])

    def test_chamada_de_venda_nao_vira_titulo(self):
        # Varios presentes ficaram com o titulo 'Pronta Entrega!'
        texto = 'Pronta Entrega!\n\nAcessórios De Jogos 10 Em 1 Esportivos Para Nintendo Switch\nItens...'
        with mock.patch('presentes.mercadolivre_api._get', return_value={'plain_text': texto}):
            self.assertEqual(_titulo_da_descricao('MLB123', 'token'),
                             'Acessórios De Jogos 10 Em 1 Esportivos Para Nintendo Switch')

    def test_descricao_so_com_chamadas_de_venda_nao_da_titulo(self):
        texto = 'Pronta Entrega!\nEnvio imediato\nProduto novo e original\n'
        with mock.patch('presentes.mercadolivre_api._get', return_value={'plain_text': texto}):
            self.assertIsNone(_titulo_da_descricao('MLB123', 'token'))

    def test_descricao_so_com_separador_nao_vira_titulo(self):
        texto = '________________________________________________\nLuva de treino roxa tamanho M\n'
        with mock.patch('presentes.mercadolivre_api._get', return_value={'plain_text': texto}):
            self.assertEqual(_titulo_da_descricao('MLB123', 'token'), 'Luva de treino roxa tamanho M')

    def _extrair_site_mapeado(self, dados):
        url = 'https://www.kabum.com.br/produto/1'
        with mock.patch('presentes.scrapers.KabumScraper.extract', return_value=dados), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as criar_issue:
            resultado = ScraperFactory.extract_product_info(url)
        return resultado, criar_issue

    def test_site_mapeado_com_leitura_completa_nao_abre_issue(self):
        resultado, criar_issue = self._extrair_site_mapeado(
            ('Mouse', 99.9, 'https://www.kabum.com.br/foto.jpg'))
        self.assertTrue(resultado['success'])
        criar_issue.assert_not_called()

    def test_site_mapeado_sem_preco_abre_issue_de_ajuste(self):
        resultado, criar_issue = self._extrair_site_mapeado(
            ('Mouse', None, 'https://www.kabum.com.br/foto.jpg'))
        self.assertTrue(resultado['success'])
        criar_issue.assert_called_once()
        kwargs = criar_issue.call_args[1]
        self.assertEqual(kwargs['titulo'], '[AUTO] Leitura incompleta em site mapeado: www.kabum.com.br')
        self.assertEqual(kwargs['contexto']['Scraper usado'], 'KabumScraper')
        self.assertEqual(kwargs['contexto']['Dados faltando'], 'preço')


class DecathlonScraperTest(TestCase):
    """Decathlon: preco vem do JSON-LD (ProductGroup com uma variante por tamanho)."""

    HTML = (
        '<html><head><title>Luva | Decathlon</title>'
        '<meta property="og:title" content="Luva Corength Roxa">'
        '<script type="application/ld+json">[{"@type": "ProductGroup", "name": "Luva Corength Roxa",'
        ' "image": ["https://decathlonpro.vtexassets.com/luva.jpg"], "hasVariant": ['
        '{"@type": "Product", "sku": "1", "offers": {"price": 79.99, '
        '"availability": "https://schema.org/OutOfStock"}},'
        '{"@type": "Product", "sku": "2", "offers": {"price": 71.99, '
        '"availability": "https://schema.org/InStock"}},'
        '{"@type": "Product", "sku": "3", "offers": {"price": 65.00, '
        '"availability": "https://schema.org/InStock"}}]}]</script>'
        '</head></html>'
    ).encode()

    def _extrair(self, url):
        resposta = mock.Mock(url=url, content=self.HTML, status_code=200)
        resposta.raise_for_status.return_value = None
        with mock.patch('presentes.scrapers.requests.get', return_value=resposta) as get, \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as criar_issue:
            resultado = ScraperFactory.extract_product_info(url)
        return resultado, criar_issue, get

    def test_le_titulo_preco_e_imagem_do_json_ld(self):
        resultado, criar_issue, _ = self._extrair('https://www.decathlon.com.br/luva-8948970/p')
        self.assertTrue(resultado['success'])
        self.assertFalse(resultado['used_generic_scraper'])
        self.assertEqual(resultado['titulo'], 'Luva Corength Roxa')
        # Primeira variante em estoque
        self.assertEqual(resultado['preco'], 71.99)
        self.assertEqual(resultado['imagem_url'], 'https://decathlonpro.vtexassets.com/luva.jpg')
        criar_issue.assert_not_called()

    def test_usa_o_preco_da_variante_do_link(self):
        resultado, _, _ = self._extrair('https://www.decathlon.com.br/luva-8948970/p?skuId=3')
        self.assertEqual(resultado['preco'], 65.00)

    def test_remove_parametros_de_rastreio_da_url(self):
        _, _, get = self._extrair('https://www.decathlon.com.br/luva-8948970/p?utm_source=chatgpt.com&skuId=3')
        self.assertEqual(get.call_args[0][0], 'https://www.decathlon.com.br/luva-8948970/p?skuId=3')


class KabumScraperTest(TestCase):
    """KaBuM: o preço e a foto grande vêm do JSON-LD (a página não tem mais o preço em classes CSS)."""

    HTML = (
        '<html><head><title>Câmera Instax Mini 12 | KaBuM!</title>'
        '<meta property="og:image" content="https://images.kabum.com.br/produtos/fotos/1080044/instax_m.jpg">'
        '<script type="application/ld+json">{"@context": "https://schema.org", "@type": "Product",'
        ' "@id": "https://www.kabum.com.br/produto/1080044",'
        ' "name": "Câmera Instantânea Fujifilm Instax Mini 12, Branco - 705069129",'
        ' "image": "https://images.kabum.com.br/produtos/fotos/1080044/instax_g.jpg",'
        ' "offers": {"@type": "Offer", "priceCurrency": "BRL", "price": 499.9,'
        ' "availability": "https://schema.org/InStock"}}</script>'
        '<script type="application/ld+json">{"@type": "BreadcrumbList", "itemListElement": []}</script>'
        '</head><body><h1 class="text-sm">Câmera Instantânea Fujifilm Instax Mini 12, Branco - 705069129</h1>'
        '<b class="text-xs">Economize R$ 55,54</b></body></html>'
    ).encode()

    def test_le_preco_e_foto_do_json_ld(self):
        url = 'https://www.kabum.com.br/produto/1080044/camera-instantanea-fujifilm-instax-mini-12'
        resposta = mock.Mock(url=url, content=self.HTML, status_code=200)
        resposta.raise_for_status.return_value = None
        with mock.patch('presentes.scrapers.requests.get', return_value=resposta), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as criar_issue:
            resultado = ScraperFactory.extract_product_info(url)
        self.assertTrue(resultado['success'])
        self.assertFalse(resultado['used_generic_scraper'])
        self.assertEqual(resultado['titulo'], 'Câmera Instantânea Fujifilm Instax Mini 12, Branco - 705069129')
        self.assertEqual(resultado['preco'], 499.9)
        self.assertEqual(resultado['imagem_url'], 'https://images.kabum.com.br/produtos/fotos/1080044/instax_g.jpg')
        criar_issue.assert_not_called()


class LimparUrlRastreioTest(TestCase):

    def test_remove_utm_gclid_e_fbclid(self):
        self.assertEqual(
            limpar_url_rastreio('https://loja.com/p?id=7&utm_source=x&utm_medium=y&gclid=1&fbclid=2'),
            'https://loja.com/p?id=7')

    def test_url_sem_query_fica_igual(self):
        self.assertEqual(limpar_url_rastreio('https://loja.com/p'), 'https://loja.com/p')


class BuscarImagensAdminTest(TestCase):
    """Botao e acao do admin que buscam no site a foto, o preco e a descricao que faltam."""

    def setUp(self):
        self.admin = Usuario.objects.create_superuser(
            email='adm-img@exemplo.com', username='adm-img', password='SenhaForte!2026')
        self.client.force_login(self.admin)
        self.sem_imagem = Presente.objects.create(
            usuario=self.admin, descricao='Tesoura', url='https://www.loja.com.br/tesoura')
        self.sem_link = Presente.objects.create(usuario=self.admin, descricao='Sabonete')
        self.completo = Presente.objects.create(
            usuario=self.admin, descricao='Meia', url='https://www.loja.com.br/meia', imagem_base64='aGVsbG8=',
            preco=20)
        self.url_botao = reverse('admin:presentes_presente_buscar_imagens')

    def _leitura(self, preco=59.9, titulo='Tesoura de costura em titânio 21 cm'):
        return {'success': True, 'titulo': titulo, 'preco': preco,
                'imagem_url': 'https://www.loja.com.br/foto.jpg'}

    def _foto(self):
        resposta = mock.Mock(content=_imagem_bytes('JPEG'), headers={'content-type': 'image/jpeg'})
        resposta.raise_for_status.return_value = None
        return resposta

    def test_filtro_incompletos_e_botao_com_total(self):
        resposta = self.client.get(reverse('admin:presentes_presente_changelist') + '?incompleto=sim')
        self.assertContains(resposta, 'Buscar no site o que falta (1)')
        descricoes = [p.descricao for p in resposta.context['cl'].result_list]
        self.assertEqual(descricoes, ['Tesoura'])

    def test_botao_busca_imagem_e_preco_que_faltavam(self):
        with mock.patch('presentes.scrapers.ScraperFactory.extract_product_info',
                        return_value=self._leitura()) as extrair, \
                mock.patch('presentes.services.requests.get', return_value=self._foto()):
            resposta = self.client.post(self.url_botao, follow=True)
        # So o presente com link e dados faltando e consultado
        extrair.assert_called_once_with('https://www.loja.com.br/tesoura')
        self.sem_imagem.refresh_from_db()
        self.assertTrue(self.sem_imagem.tem_imagem())
        self.assertEqual(str(self.sem_imagem.preco), '59.90')
        # Descricao digitada (nao generica) nao e trocada
        self.assertEqual(self.sem_imagem.descricao, 'Tesoura')
        self.assertContains(resposta, '1 foto(s), 1 preço(s) preenchido(s)')

    def test_preco_existente_nao_e_alterado(self):
        self.sem_imagem.preco = 10
        self.sem_imagem.save()
        with mock.patch('presentes.scrapers.ScraperFactory.extract_product_info',
                        return_value=self._leitura()), \
                mock.patch('presentes.services.requests.get', return_value=self._foto()):
            self.client.post(self.url_botao)
        self.sem_imagem.refresh_from_db()
        self.assertEqual(str(self.sem_imagem.preco), '10.00')

    def test_com_foto_e_sem_preco_busca_so_o_preco(self):
        self.completo.preco = None
        self.completo.save()
        with mock.patch('presentes.scrapers.ScraperFactory.extract_product_info',
                        side_effect=lambda url: self._leitura(preco=25)), \
                mock.patch('presentes.services.requests.get', return_value=self._foto()) as baixar:
            self.client.post(self.url_botao)
        self.completo.refresh_from_db()
        self.assertEqual(str(self.completo.preco), '25.00')
        self.assertEqual(self.completo.imagem_base64, 'aGVsbG8=')  # foto existente mantida
        self.assertEqual(baixar.call_count, 1)  # so a foto da tesoura
        self.assertEqual(self.completo.busca_imagem_resultado, 'Preço preenchido.')

    def test_descricao_generica_e_trocada_pelo_titulo_do_site(self):
        generico = Presente.objects.create(usuario=self.admin, descricao='Pronta Entrega!', preco=162.75,
                                           imagem_base64='aGVsbG8=', url='https://www.loja.com.br/switch')
        titulo = 'Acessórios De Jogos 10 Em 1 Esportivos Para Nintendo Switch'
        with mock.patch('presentes.scrapers.ScraperFactory.extract_product_info',
                        return_value=self._leitura(titulo=titulo)), \
                mock.patch('presentes.services.requests.get', return_value=self._foto()):
            self.client.post(self.url_botao)
        generico.refresh_from_db()
        self.assertEqual(generico.descricao, titulo)
        self.assertEqual(str(generico.preco), '162.75')
        self.assertIn('Descrição atualizada.', generico.busca_imagem_resultado)

    def test_descricao_generica_fica_se_o_site_tambem_for_generico(self):
        generico = Presente.objects.create(usuario=self.admin, descricao='Pronta Entrega!', preco=10,
                                           imagem_base64='aGVsbG8=', url='https://www.loja.com.br/x')
        with mock.patch('presentes.scrapers.ScraperFactory.extract_product_info',
                        return_value=self._leitura(titulo='Pronta Entrega')), \
                mock.patch('presentes.services.requests.get', return_value=self._foto()):
            self.client.post(self.url_botao)
        generico.refresh_from_db()
        self.assertEqual(generico.descricao, 'Pronta Entrega!')
        self.assertIn('Sem descrição', generico.busca_imagem_resultado)

    def test_muitos_presentes_rodam_em_segundo_plano(self):
        for i in range(6):
            Presente.objects.create(usuario=self.admin, descricao=f'Item {i}', url=f'https://loja.com/{i}')
        with mock.patch('presentes.admin.threading.Thread') as thread:
            resposta = self.client.post(self.url_botao, follow=True)
        thread.return_value.start.assert_called_once()
        self.assertContains(resposta, 'Busca no site iniciada para 7 presentes')

    def test_registra_o_motivo_quando_nao_acha_os_dados(self):
        casos = [
            ({'success': True, 'titulo': 'Pelúcia', 'preco': None, 'imagem_url': None,
              'aviso': 'Anúncio fora do catálogo do Mercado Livre'}, 'fora do catálogo'),
            ({'success': False, 'error_type': 'blocked', 'error_message': 'x'}, 'bloqueou a consulta'),
            ({'success': False, 'error_type': 'network', 'error_message': 'HTTP 404'}, 'HTTP 404'),
        ]
        for leitura, esperado in casos:
            with mock.patch('presentes.scrapers.ScraperFactory.extract_product_info', return_value=leitura):
                resposta = self.client.post(self.url_botao, follow=True)
            self.sem_imagem.refresh_from_db()
            self.assertIn(esperado, self.sem_imagem.busca_imagem_resultado)
            self.assertIn('Sem foto e preço', self.sem_imagem.busca_imagem_resultado)
            self.assertIsNotNone(self.sem_imagem.busca_imagem_em)
            # A mensagem do admin mostra o motivo de cada presente
            self.assertContains(resposta, f'Tesoura: {self.sem_imagem.busca_imagem_resultado}')

    def test_foto_encontrada_fica_registrada(self):
        with mock.patch('presentes.scrapers.ScraperFactory.extract_product_info',
                        return_value=self._leitura()), \
                mock.patch('presentes.services.requests.get', return_value=self._foto()):
            self.client.post(self.url_botao)
        self.sem_imagem.refresh_from_db()
        self.assertEqual(self.sem_imagem.busca_imagem_resultado, 'Foto encontrada. Preço preenchido.')

    def test_get_nao_dispara_busca(self):
        with mock.patch('presentes.admin._buscar_imagens') as buscar:
            self.client.get(self.url_botao)
        buscar.assert_not_called()


class PrecoMetaTagTest(TestCase):
    """Preco das meta tags: formato de maquina (ponto decimal) e moeda estrangeira."""

    def _extrair(self, html, url='https://www.loja-nova.com.br/produto/1'):
        resposta = mock.Mock(url=url, content=html.encode(), status_code=200)
        resposta.raise_for_status.return_value = None
        with mock.patch('presentes.scrapers.requests.get', return_value=resposta), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral'):
            return ScraperFactory.extract_product_info(url)

    def test_ponto_decimal_da_meta_tag(self):
        # Antes '309.90' virava 30990 (o ponto era lido como separador de milhar)
        resultado = self._extrair(
            '<html><head><meta property="og:title" content="Shampoo">'
            '<meta property="product:price:amount" content="309.90"></head></html>')
        self.assertEqual(resultado['preco'], 309.90)

    def test_preco_em_dolar_usa_o_valor_em_reais_da_pagina(self):
        # Compras Paraguai: 'US$ 254,00 (R$ 1.371,60)', meta em USD
        resultado = self._extrair(
            '<html><head><meta property="og:title" content="SSD WD Green 2TB">'
            '<meta itemprop="price" content="254.00"><meta itemprop="priceCurrency" content="USD">'
            '</head><body><div class="cotacao">Dólar hoje: R$ 5,40</div>'
            '<div class="price"><span>US$ 254,00</span> <span>(R$ 1.371,60)</span></div></body></html>',
            url='https://www.comprasparaguai.com.br/ssd_54489/')
        self.assertEqual(resultado['preco'], 1371.60)

    def test_preco_em_dolar_usa_a_cotacao_da_pagina_quando_falta_o_valor_em_reais(self):
        # Issue #55: 799,00 x 6,08 = 4.857,92, o mesmo valor que o site mostra
        resultado = self._extrair(
            '<html><head><meta property="og:title" content="Drone Dji Mini 5 Pro">'
            '<meta property="product:price:amount" content="799.0">'
            '<meta property="product:price:currency" content="USD"></head><body>'
            '<span class="cotacao-label">Dólar hoje:</span> <strong>R$ 6,08</strong>'
            '<span class="price">US$ 799,00</span></body></html>',
            url='https://www.comprasparaguai.com.br/drone-dji-mini-5-pro__5012200/')
        self.assertEqual(resultado['preco'], 4857.92)

    def test_produto_indisponivel_no_compras_paraguai_traz_ultimo_preco_com_aviso(self):
        # Issue #55: 'Ops! Produto indisponível :(' - sem valor em reais na pagina
        html = ('<html><head><meta property="og:title" content="Mga Muñeca Lol Surprise">'
                '<meta property="og:image" content="https://bucket.com/lol.jpg">'
                '<meta property="product:price:amount" content="13.0">'
                '<meta property="product:price:currency" content="USD"></head><body>'
                '<span class="cotacao-label">Dólar hoje:</span> <strong>R$ 6,08</strong>'
                '<span>Ops! Produto indisponível :(</span></body></html>')
        with mock.patch('presentes.github_helper.criar_issue_falha_scraping') as issue:
            resultado = self._extrair(html, url='https://www.comprasparaguai.com.br/lol__4643142/')
        self.assertEqual(resultado['preco'], 79.04)
        self.assertIn('indisponível na loja', resultado['aviso'])
        issue.assert_not_called()

    def test_preco_em_dolar_sem_valor_em_reais_fica_vazio(self):
        resultado = self._extrair(
            '<html><head><meta property="og:title" content="SSD WD Green 2TB">'
            '<meta property="product:price:amount" content="254.00">'
            '<meta property="product:price:currency" content="USD"></head>'
            '<body><span class="price">Por 254,00</span></body></html>')
        self.assertIsNone(resultado['preco'])


class ConverterPrecoTest(TestCase):
    """Separador decimal em todas as leituras de preco (sites, meta tags, APIs e IA)."""

    def test_formatos(self):
        from .precos import converter_preco

        casos = {
            'R$ 1.371,60': 1371.60,   # brasileiro
            '1.371,60': 1371.60,
            '254,00': 254.00,
            '254,9': 254.90,
            'R$ 1.371': 1371.00,      # milhar sem centavos
            '1.371.600': 1371600.00,
            '254.00': 254.00,         # formato de maquina (meta tag / JSON)
            '254.0': 254.00,          # antes virava 2540
            '309.90': 309.90,         # antes virava 30990
            '1371.6': 1371.60,
            '1,371.60': 1371.60,      # formato americano
            '1,371': 1371.00,
            'US$ 254,00': 254.00,
            ' R$\xa049,90 ': 49.90,
            254: 254.00,
            1371.6: 1371.60,
        }
        for entrada, esperado in casos.items():
            with self.subTest(entrada=entrada):
                self.assertAlmostEqual(converter_preco(entrada), esperado)

    def test_invalidos(self):
        from .precos import converter_preco

        for entrada in (None, '', 'Grátis', 'R$', '0,00', 0, -5, True, '.'):
            with self.subTest(entrada=entrada):
                self.assertIsNone(converter_preco(entrada))

    def test_decimal_com_duas_casas(self):
        from decimal import Decimal
        from .precos import converter_preco_decimal

        self.assertEqual(converter_preco_decimal('R$ 1.371,60'), Decimal('1371.60'))
        self.assertEqual(converter_preco_decimal('254.0'), Decimal('254.00'))
        self.assertIsNone(converter_preco_decimal('sem preço'))


class DadosEstruturadosTest(TestCase):
    """Issues #31 (Farm Rio) e #32 (amzn.to)."""

    def test_preco_de_oferta_embutida_em_atributo(self):
        # Farm Rio (deco.cx): o produto schema.org vem com URL-encoding num atributo
        from urllib.parse import quote
        oferta = quote('{"offers":{"@type":"AggregateOffer","priceCurrency":"BRL",'
                       '"highPrice":311.35,"lowPrice":311.35,"offerCount":2}}')
        html = ('<html><head><meta property="og:title" content="Calca Estampada">'
                '<meta property="og:image" content="https://farmrio.com.br/foto.jpg"></head>'
                f'<body><div data-dt-event="{oferta}"></div></body></html>').encode()
        resposta = mock.Mock(url='https://www.farmrio.com.br/calca/p', content=html, status_code=200)
        resposta.raise_for_status.return_value = None
        with mock.patch('presentes.scrapers.requests.get', return_value=resposta), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as criar_issue:
            resultado = ScraperFactory.extract_product_info('https://www.farmrio.com.br/calca/p')
        self.assertEqual(resultado['preco'], 311.35)
        criar_issue.assert_not_called()

    def test_preco_do_json_ld_no_scraper_generico(self):
        html = ('<html><head><meta property="og:title" content="Tenis">'
                '<script type="application/ld+json">{"@type": "Product", "name": "Tenis",'
                ' "offers": {"@type": "Offer", "price": "199.90", "priceCurrency": "BRL"}}</script>'
                '</head></html>').encode()
        resposta = mock.Mock(url='https://loja.com.br/tenis', content=html, status_code=200)
        resposta.raise_for_status.return_value = None
        with mock.patch('presentes.scrapers.requests.get', return_value=resposta), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral'):
            resultado = ScraperFactory.extract_product_info('https://loja.com.br/tenis')
        self.assertEqual(resultado['preco'], 199.90)

    def _extrair_html(self, html, url='https://loja.com.br/produtos/onibus-espacial/'):
        resposta = mock.Mock(url=url, content=html.encode(), status_code=200)
        resposta.raise_for_status.return_value = None
        with mock.patch('presentes.scrapers.requests.get', return_value=resposta), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral'), \
                mock.patch('presentes.github_helper.criar_issue_falha_scraping'):
            return ScraperFactory.extract_product_info(url)

    @staticmethod
    def _produto_ld(nome, preco, url=None):
        produto = {'@type': 'Product', 'name': nome,
                   'offers': {'@type': 'Offer', 'price': preco, 'priceCurrency': 'BRL'}}
        if url:
            produto['url'] = url
        return f'<script type="application/ld+json">{json.dumps(produto)}</script>'

    def test_nuvemshop_usa_o_preco_da_meta_e_nao_o_do_produto_relacionado(self):
        # Space Orbit (Nuvemshop): o JSON-LD so traz produtos relacionados
        html = ('<html><head><meta property="og:title" content="Miniatura Ônibus Espacial NASA – Completo">'
                '<meta property="nuvemshop:price" content="499" /></head><body>'
                + self._produto_ld('Miniatura Foguete SLS NASA', '599.9')
                + self._produto_ld('Miniatura Telescópio Hubble NASA', '99.9')
                + '</body></html>')
        self.assertEqual(self._extrair_html(html)['preco'], 499.0)

    def test_json_ld_so_com_produtos_relacionados_nao_da_preco(self):
        html = ('<html><head><meta property="og:title" content="Miniatura Ônibus Espacial NASA"></head><body>'
                + self._produto_ld('Miniatura Foguete SLS NASA', '599.9')
                + self._produto_ld('Miniatura Telescópio Hubble NASA', '99.9')
                + '</body></html>')
        self.assertIsNone(self._extrair_html(html)['preco'])

    def test_json_ld_com_varios_produtos_usa_o_da_pagina(self):
        html = ('<html><head><meta property="og:title" content="Miniatura Onibus Espacial NASA"></head><body>'
                + self._produto_ld('Miniatura Foguete SLS NASA', '599.9')
                + self._produto_ld('Miniatura Ônibus Espacial NASA', '499.00')
                + '</body></html>')
        self.assertEqual(self._extrair_html(html)['preco'], 499.0)

    def test_json_ld_com_varios_produtos_usa_o_do_link(self):
        html = ('<html><head><meta property="og:title" content="Outro nome"></head><body>'
                + self._produto_ld('Foguete', '599.9', 'https://loja.com.br/produtos/foguete/')
                + self._produto_ld('Nave', '450', 'https://loja.com.br/produtos/onibus-espacial/')
                + '</body></html>')
        self.assertEqual(self._extrair_html(html)['preco'], 450.0)

    def test_link_curto_da_amazon_usa_o_scraper_da_amazon(self):
        from .scrapers import AmazonScraper
        for url in ('https://amzn.to/4pxiozo', 'https://a.co/d/abc123'):
            with self.subTest(url=url):
                scraper, generico = ScraperFactory.get_scraper(url)
                self.assertIsInstance(scraper, AmazonScraper)
                self.assertFalse(generico)


class PaginasDeAdministracaoTest(TestCase):
    """/setup/ e /gerar-dados-teste/ alteram o banco: somente superusuarios."""

    def setUp(self):
        self.comum = Usuario.objects.create_user(
            email='comum-adm@exemplo.com', username='comum-adm', password='1234')
        self.admin = Usuario.objects.create_superuser(
            email='super-adm@exemplo.com', username='super-adm', password='SenhaForte!2026')

    def test_sem_login_vai_para_o_login(self):
        for nome in ('setup_grupos', 'gerar_dados_teste'):
            with self.subTest(pagina=nome):
                resposta = self.client.get(reverse(nome))
                self.assertEqual(resposta.status_code, 302)
                self.assertIn('/login/', resposta['Location'])

    def test_post_sem_login_nao_executa_nada(self):
        with mock.patch('django.core.management.call_command') as comando:
            self.client.post(reverse('gerar_dados_teste'))
            self.client.post(reverse('setup_grupos'), {'acao': 'migrations'})
        comando.assert_not_called()
        self.assertFalse(Usuario.objects.filter(email__endswith='@example.com').exists())

    def test_usuario_comum_recebe_403(self):
        self.client.force_login(self.comum)
        for nome in ('setup_grupos', 'gerar_dados_teste'):
            with self.subTest(pagina=nome):
                self.assertEqual(self.client.get(reverse(nome)).status_code, 403)

    def test_superusuario_acessa(self):
        self.client.force_login(self.admin)
        for nome in ('setup_grupos', 'gerar_dados_teste'):
            with self.subTest(pagina=nome):
                self.assertEqual(self.client.get(reverse(nome)).status_code, 200)


class ValidacaoAppleTest(TestCase):
    """Login com Apple: Team ID em 'key', Key ID em 'secret' e a chave em settings."""

    CHAVE = '-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----'

    def _validar(self, app):
        from .social_validation import validar_formato
        return validar_formato('apple', app)

    def test_configuracao_completa(self):
        ok, _ = self._validar({'client_id': 'br.com.lista', 'key': 'TEAM123', 'secret': 'KEY456',
                               'settings': {'certificate_key': self.CHAVE}})
        self.assertTrue(ok)

    def test_sem_team_id_ou_sem_key_id(self):
        ok, msg = self._validar({'client_id': 'br.com.lista', 'key': '', 'secret': 'KEY456',
                                 'settings': {'certificate_key': self.CHAVE}})
        self.assertFalse(ok)
        self.assertIn('APPLE_TEAM_ID', msg)
        ok, msg = self._validar({'client_id': 'br.com.lista', 'key': 'TEAM123', 'secret': '',
                                 'settings': {'certificate_key': self.CHAVE}})
        self.assertFalse(ok)
        self.assertIn('APPLE_KEY_ID', msg)

    def test_nomes_novos_e_antigos_das_variaveis(self):
        import importlib
        from lista_presentes import settings as modulo
        novos = {'APPLE_TEAM_ID': 'TEAM123', 'APPLE_KEY_ID': 'KEY456', 'APPLE_CLIENT_SECRET': ''}
        antigos = {'APPLE_TEAM_ID': '', 'APPLE_KEY_ID': 'TEAM123', 'APPLE_CLIENT_SECRET': 'KEY456'}
        try:
            for nome, ambiente in (('novos', novos), ('antigos', antigos)):
                with self.subTest(nomes=nome), mock.patch.dict('os.environ', ambiente):
                    app = importlib.reload(modulo).SOCIALACCOUNT_PROVIDERS['apple']['APP']
                    self.assertEqual(app['key'], 'TEAM123')
                    self.assertEqual(app['secret'], 'KEY456')
        finally:
            importlib.reload(modulo)


class PresenteObrigatoriosTest(TestCase):
    """Descricao e preco obrigatorios; imagem e link opcionais."""

    def _form(self, **dados):
        from .forms import PresenteForm
        return PresenteForm(data={'descricao': 'Kit 3 tesouras', 'preco': '89.90', 'url': '', **dados})

    def test_aceita_sem_imagem_e_sem_link(self):
        self.assertTrue(self._form().is_valid())

    def test_recusa_sem_preco(self):
        form = self._form(preco='')
        self.assertFalse(form.is_valid())
        self.assertIn('preco', form.errors)

    def test_recusa_preco_zero(self):
        form = self._form(preco='0')
        self.assertFalse(form.is_valid())
        self.assertIn('maior que zero', form.errors['preco'][0])

    def test_recusa_sem_descricao(self):
        form = self._form(descricao='   ')
        self.assertFalse(form.is_valid())
        self.assertIn('descricao', form.errors)


class SugestaoDaLojaDoLinkTest(TestCase):
    """A loja do link do presente entra na comparacao; descricao generica nao busca em outras lojas."""

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia')
        self.dono = Usuario.objects.create_user(email='mel@exemplo.com', username='mel', password='x')

    def _presente(self, descricao, url='https://www.mercadolivre.com.br/up/MLBU1979771151', preco=None):
        return Presente.objects.create(grupo=self.grupo, usuario=self.dono, descricao=descricao,
                                       url=url, preco=preco, imagem_base64='aGVsbG8=')

    def _leitura(self, titulo, preco):
        return {'success': True, 'titulo': titulo, 'preco': preco, 'imagem_url': None}

    def test_nome_da_loja_pelo_link(self):
        casos = {
            'https://www.mercadolivre.com.br/p/MLB1': 'Mercado Livre',
            'https://produto.mercadolivre.com.br/MLB-1': 'Mercado Livre',
            'https://www.amazon.com.br/dp/B0': 'Amazon',
            'https://spaceorbit.com.br/produtos/x/': 'Spaceorbit',
        }
        for url, loja in casos.items():
            with self.subTest(url=url):
                self.assertEqual(IAService.nome_loja_do_link(url), loja)

    def test_descricao_generica_so_traz_a_loja_do_link(self):
        presente = self._presente('Pronta Entrega!')
        with mock.patch('presentes.scrapers.ScraperFactory.extract_product_info',
                        return_value=self._leitura('Pronta Entrega', 162.75)), \
                mock.patch.object(IAService, 'buscar_preco_zoom') as zoom, \
                mock.patch.object(IAService, 'buscar_sugestoes_gemini') as gemini:
            sucesso, mensagem = IAService.buscar_sugestoes_reais(presente)
        zoom.assert_not_called()
        gemini.assert_not_called()
        self.assertTrue(sucesso)
        self.assertIn('genérica', mensagem)
        sugestoes = list(SugestaoCompra.objects.filter(presente=presente))
        self.assertEqual([(s.local_compra, float(s.preco_sugerido)) for s in sugestoes], [('Mercado Livre', 162.75)])
        self.assertEqual(sugestoes[0].url_compra, presente.url)

    def test_loja_do_link_entra_com_o_preco_atual_junto_das_outras(self):
        presente = self._presente('Mata Formigas Formicel Gel 10g', url='https://www.loja-x.com.br/formicel', preco=30)
        zoom = [{'loja': 'Amazon', 'titulo': 'Mata Formigas Formicel Gel 10g 2 unidades',
                 'url': 'https://amazon.com.br/f', 'preco': 28.0, 'fonte': 'Zoom'}]
        with mock.patch('presentes.scrapers.ScraperFactory.extract_product_info',
                        return_value=self._leitura('Mata Formigas Formicel Gel 10g', 31.5)), \
                mock.patch.object(IAService, 'buscar_preco_zoom', return_value=zoom), \
                mock.patch.object(IAService, 'buscar_preco_buscape', return_value=[]), \
                mock.patch.object(IAService, 'buscar_sugestoes_gemini', return_value=(False, 'sem chave')):
            sucesso, _ = IAService.buscar_sugestoes_reais(presente)
        self.assertTrue(sucesso)
        lojas = {s.local_compra: float(s.preco_sugerido) for s in SugestaoCompra.objects.filter(presente=presente)}
        self.assertEqual(lojas, {'Amazon': 28.0, 'Loja-x': 31.5})
        presente.refresh_from_db()
        self.assertEqual(float(presente.preco), 30)  # preco cadastrado nao muda

    def test_migracao_limpa_sugestoes_e_historico_de_descricao_generica(self):
        import importlib
        from django.apps import apps
        migracao = importlib.import_module('presentes.migrations.0012_limpa_sugestoes_descricao_generica')
        generico = self._presente('Pronta Entrega!')
        normal = self._presente('Acessórios De Jogos 10 Em 1 Para Nintendo Switch')
        for p in (generico, normal):
            SugestaoCompra.objects.create(presente=p, local_compra='Magazine Luiza',
                                          url_compra='https://magalu.com/b', preco_sugerido=131.92)
            PrecoHistorico.objects.create(presente=p, preco=459.08, fonte='sugestao')
        PrecoHistorico.objects.create(presente=generico, preco=162.75, fonte='site')

        migracao.limpar(apps, None)

        self.assertFalse(SugestaoCompra.objects.filter(presente=generico).exists())
        self.assertEqual(list(PrecoHistorico.objects.filter(presente=generico).values_list('fonte', flat=True)),
                         ['site'])
        self.assertEqual(SugestaoCompra.objects.filter(presente=normal).count(), 1)
        self.assertEqual(PrecoHistorico.objects.filter(presente=normal).count(), 1)


class IssuesDeNovembroTest(TestCase):
    """Issues #47 a #54: bloqueios, foto no JSON-LD e produto fora do ar."""

    def _extrair(self, html, url='https://www.loja-nova.com.br/produto/1'):
        resposta = mock.Mock(url=url, content=html.encode(), status_code=200)
        resposta.raise_for_status.return_value = None
        with mock.patch('presentes.scrapers.requests.get', return_value=resposta), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as geral, \
                mock.patch('presentes.github_helper.criar_issue_falha_scraping') as falha:
            resultado = ScraperFactory.extract_product_info(url)
        return resultado, geral.call_count + falha.call_count

    def test_pagina_continuar_comprando_da_amazon_e_bloqueio(self):
        html = ('<html><head><title>Amazon.com.br</title></head><body><!-- To discuss automated access '
                'to Amazon data please contact us. -->'
                'Clique no botão abaixo para continuar comprando</body></html>')
        # Link sem o nome do produto: continua como bloqueio
        resultado, issues = self._extrair(html, 'https://www.amazon.com.br/dp/B0D8JYHFMN')
        self.assertEqual(resultado['error_type'], 'blocked')
        self.assertEqual(issues, 0)

        # Link com o nome: a descricao vem do link, com aviso e sem issue
        url = 'https://www.amazon.com.br/Kiki-Cones-Pel%C3%BAcia-Cone-Fantasy/dp/B0BFXNQQV3/ref=asc_df?psc=1'
        resultado, issues = self._extrair(html, url)
        self.assertTrue(resultado['success'])
        self.assertEqual(resultado['titulo'], 'Kiki Cones Pelúcia Cone Fantasy')
        self.assertIsNone(resultado['preco'])
        self.assertIsNone(resultado['imagem_url'])
        self.assertIn('Amazon bloqueou', resultado['aviso'])
        self.assertEqual(issues, 0)

    def test_titulo_do_link_da_amazon(self):
        from .scrapers import AmazonScraper
        casos = {
            'https://www.amazon.com.br/Glazy-Vidros-Redutor-Atrito-Microfibra/dp/B0D8JYHFMN':
                'Glazy Vidros Redutor Atrito Microfibra',
            'http://amazon.com.br/EA-SPORTS-FC-26-PlayStation/dp/B0FH132GYR/ref=asc_df_B0FH132GYR?mcid=1':
                'EA SPORTS FC 26 PlayStation',
            'https://www.amazon.com.br/dp/B0D8JYHFMN': None,
            'https://www.amazon.com.br/-/pt/dp/B0D8JYHFMN': None,
            'https://amzn.to/4pxiozo': None,
        }
        for url, esperado in casos.items():
            with self.subTest(url=url):
                self.assertEqual(AmazonScraper.titulo_do_link(url), esperado)

    def test_verificacao_do_aliexpress_e_bloqueio(self):
        html = ('<script>var url = window.location.protocol + "//pt.aliexpress.com//item/1.html'
                '/_____tmd_____/punish?x5secdata=abc";</script>')
        resultado, issues = self._extrair(html, 'https://pt.aliexpress.com/item/1.html')
        self.assertEqual(resultado['error_type'], 'blocked')
        self.assertEqual(issues, 0)

    def test_foto_do_json_ld_quando_nao_ha_og_image(self):
        produto = {'@type': 'Product', 'name': 'Aspirador Wap 12 Litros',
                   'image': 'https://joli.vtexassets.com/arquivos/ids/1/aspirador.jpg',
                   'offers': {'@type': 'Offer', 'price': 299.99, 'priceCurrency': 'BRL'}}
        html = (f'<html><head><title>Aspirador Wap 12 Litros - Joli</title>'
                f'<script type="application/ld+json">{json.dumps(produto)}</script></head></html>')
        resultado, issues = self._extrair(html)
        self.assertEqual(resultado['imagem_url'], 'https://joli.vtexassets.com/arquivos/ids/1/aspirador.jpg')
        self.assertEqual(resultado['preco'], 299.99)
        self.assertEqual(issues, 0)

    def test_foto_do_json_ld_como_lista_de_imageobject(self):
        produto = {'@type': 'Product', 'name': 'GTA VI', 'offers': {'price': 549.9},
                   'image': [{'@type': 'ImageObject', 'url': 'https://image.api.playstation.com/gta.png'}]}
        html = (f'<html><head><title>GTA VI</title>'
                f'<script type="application/ld+json">{json.dumps(produto)}</script></head></html>')
        resultado, _ = self._extrair(html)
        self.assertEqual(resultado['imagem_url'], 'https://image.api.playstation.com/gta.png')

    def test_cartao_presente_da_steam_avisa_e_nao_abre_issue(self):
        # Issue #51: pagina de escolha do valor, sem preco unico
        html = ('<html><head><meta property="og:title" content="Cartões-Presente Steam">'
                '<meta property="og:image" content="https://store.akamai.steamstatic.com/steam.jpg"></head>'
                '<body><div class="giftcard_text price">R$ 50,00</div></body></html>')
        resultado, issues = self._extrair(
            html, 'https://store.steampowered.com/digitalgiftcards/selectgiftcard?l=portuguese')
        self.assertTrue(resultado['success'])
        self.assertIsNone(resultado['preco'])
        self.assertEqual(resultado['imagem_url'], 'https://store.akamai.steamstatic.com/steam.jpg')
        self.assertIn('Cartão-presente', resultado['aviso'])
        self.assertEqual(issues, 0)

    def test_produto_fora_do_ar_na_farm_nao_usa_preco_de_outro_produto(self):
        html = ('<html><head><title>Macaquinho Estampado Bandana</title>'
                '<meta property="og:image" content="https://decoims.com/farmrio/logo.png"></head><body><script>'
                '{hasProduct:!1,products:[{"@type":"Product",offers:{priceCurrency:"BRL",lowPrice:234.5}}]}'
                '</script></body></html>')
        resultado, issues = self._extrair(html, 'https://www.farmrio.com.br/macaquinho-366695-57783/p')
        self.assertTrue(resultado['success'])
        self.assertIsNone(resultado['preco'])
        self.assertIsNone(resultado['imagem_url'])
        self.assertIn('não está mais disponível', resultado['aviso'])
        self.assertEqual(issues, 0)


@override_settings(MERCADOLIVRE_CLIENT_ID='app-id', MERCADOLIVRE_CLIENT_SECRET='app-secret')
class MercadoLivreSemOfertaTest(TestCase):
    """Issue #53: produto de catalogo sem oferta ('No winners found') e titulo de destaque."""

    URL = ('https://www.mercadolivre.com.br/p/MLB52919694?pdp_filters=item_id%3AMLB6464323148'
           '#wid=MLB6464323148')

    def _resposta(self, status, dados):
        resposta = mock.Mock(status_code=status, text=json.dumps(dados))
        resposta.json.return_value = dados
        return resposta

    def _get(self, rotas):
        def get(url, **kwargs):
            for trecho, (status, dados) in rotas.items():
                if trecho in url:
                    return self._resposta(status, dados)
            return self._resposta(404, {})
        return mock.patch('presentes.mercadolivre_api.requests.get', side_effect=get)

    def test_sem_oferta_ativa_avisa_e_nao_abre_issue(self):
        MercadoLivreToken.objects.create(access_token='t', refresh_token='r',
                                         expira_em=timezone.now() + timedelta(hours=1))
        rotas = {
            '/items/MLB6464323148/description': (200, {'plain_text': 'Fácil de mover e armazenar\nDetalhes'}),
            '/products/MLB52919694/items': (404, {'message': 'No winners found', 'error': 'not_found'}),
            '/products/MLB52919694': (200, {'name': 'Carrinho De Feira Dobrável 4 Rodas Com Bolsa',
                                            'pictures': [{'url': 'https://http2.mlstatic.com/c.jpg'}]}),
        }
        with self._get(rotas), mock.patch('presentes.github_helper.criar_issue_erro_geral') as issue:
            resultado = ScraperFactory.extract_product_info(self.URL)
        self.assertTrue(resultado['success'])
        self.assertIsNone(resultado['preco'])
        self.assertIn('sem oferta ativa', resultado['aviso'])
        # 'Fácil de mover e armazenar' e um destaque, nao o produto
        self.assertEqual(resultado['titulo'], 'Carrinho De Feira Dobrável 4 Rodas Com Bolsa')
        issue.assert_not_called()

    def test_escolha_do_titulo(self):
        from .mercadolivre_api import _escolher_titulo
        # Nome curto do catalogo em outro idioma: fica a descricao
        self.assertEqual(_escolher_titulo('Paquímetro Manual 150 mm', 'Vernier Caliper'), 'Paquímetro Manual 150 mm')
        # Palavra em comum: fica a descricao (mais especifica)
        self.assertEqual(_escolher_titulo('Kit Hama Beads 28000 peças', 'Kit Completo Hama Beads 72 Cores'),
                         'Kit Hama Beads 28000 peças')
        self.assertEqual(_escolher_titulo(None, 'Carrinho De Feira'), 'Carrinho De Feira')

    def test_preco_recusado_pela_api_avisa_e_nao_abre_issue(self):
        """Issue #60: desde 23/11 a API responde 403 (PolicyAgent) no preço do catálogo."""
        MercadoLivreToken.objects.create(access_token='t', refresh_token='r',
                                         expira_em=timezone.now() + timedelta(hours=1))
        recusa = {'status': 403, 'message': 'At least one policy returned UNAUTHORIZED.',
                  'code': 'PA_UNAUTHORIZED_RESULT_FROM_POLICIES', 'blocked_by': 'PolicyAgent'}
        rotas = {
            '/items/MLB6464323148/description': (200, {'plain_text': 'Lavadora de Alta Pressão 1600 PSI'}),
            '/products/MLB52919694/items': (403, recusa),
            '/products/MLB52919694': (200, {'name': 'Lavadora de Alta Pressão LAP-01',
                                            'pictures': [{'url': 'https://http2.mlstatic.com/l.jpg'}]}),
        }
        with self._get(rotas), mock.patch('presentes.github_helper.criar_issue_erro_geral') as issue:
            resultado = ScraperFactory.extract_product_info(self.URL)
        self.assertTrue(resultado['success'])
        self.assertIsNone(resultado['preco'])
        self.assertEqual(resultado['imagem_url'], 'https://http2.mlstatic.com/l.jpg')
        self.assertIn('deixou de informar o preço', resultado['aviso'])
        issue.assert_not_called()


class LojasDasIssuesTest(TestCase):
    """Issues #68 (Shopee), #69 (Renner) e #70 (Carolina Etz, loja Dizy Commerce)."""

    def _pagina(self, html, url):
        resposta = mock.Mock(url=url, content=html.encode(), status_code=200)
        resposta.raise_for_status.return_value = None
        return resposta

    def test_renner_moeda_escrita_como_simbolo(self):
        url = 'https://www.lojasrenner.com.br/p/-/A-931260505-br.lr?sku=931260548'
        html = ('<html><head><title>Pijama Curto em Ribana Roxo</title>'
                '<meta property="og:title" content="Pijama Curto em Ribana Roxo">'
                '<meta property="og:image" content="https://img.lojasrenner.com.br/item/931260548/large/3.jpg">'
                '<meta property="og:price:amount" content="105.900000"/>'
                '<meta property="og:price:currency" content="R$"/></head><body></body></html>')
        with mock.patch('presentes.scrapers.requests.get', return_value=self._pagina(html, url)), \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as issue:
            resultado = ScraperFactory.extract_product_info(url)
        self.assertTrue(resultado['success'])
        self.assertEqual(resultado['preco'], 105.9)
        issue.assert_not_called()

    def test_preco_com_casas_decimais_extras(self):
        from .precos import converter_preco
        self.assertEqual(converter_preco('105.900000'), 105.9)
        self.assertEqual(converter_preco('2999,0000'), 2999.0)
        # 3 dígitos depois do separador continua sendo milhar
        self.assertEqual(converter_preco('1.371'), 1371.0)

    def test_loja_dizy_le_pela_api_da_loja(self):
        url = 'https://carolinaetz.com.br/conjunto-karine-nila-marinho-sideral-40818-1235r-700.html#size=5436'
        html = ('<html><head><title>Carregando…</title><script src="/api/tenant.js"></script>'
                '<script type="module" src="/assets/index-x.js"></script></head>'
                '<body><div id="root">Carregando…</div></body></html>')
        dados = {'data': {'products': {'items': [{
            'name': 'CONJUNTO KARINE NILA - MARINHO SIDERAL',
            'price_range': {'minimum_price': {'final_price': {'value': 148, 'currency': 'BRL'}}},
            'image': {'url': 'https://cdnlojas.dizycommerce.com.br/lojas/carolinaetz/k.jpg'},
            'small_image': {'url': 'https://cdnlojas.dizycommerce.com.br/lojas/carolinaetz/k-p.jpg'},
        }]}}}
        api = mock.Mock(status_code=200)
        api.raise_for_status.return_value = None
        api.json.return_value = dados
        with mock.patch('presentes.scrapers.requests.get', return_value=self._pagina(html, url)), \
                mock.patch('presentes.rede.requests.post', return_value=api) as post, \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as issue:
            resultado = ScraperFactory.extract_product_info(url)
        self.assertTrue(resultado['success'])
        self.assertEqual(resultado['titulo'], 'CONJUNTO KARINE NILA - MARINHO SIDERAL')
        self.assertEqual(resultado['preco'], 148.0)
        self.assertEqual(resultado['imagem_url'], 'https://cdnlojas.dizycommerce.com.br/lojas/carolinaetz/k.jpg')
        self.assertEqual(post.call_args[0][0], 'https://carolinaetz.com.br/api/magento/graphql')
        self.assertEqual(post.call_args[1]['json']['variables'],
                         {'chave': 'conjunto-karine-nila-marinho-sideral-40818-1235r-700'})
        issue.assert_not_called()

    def test_loja_dizy_sem_o_produto_nao_usa_carregando_como_titulo(self):
        url = 'https://carolinaetz.com.br/nao-existe.html'
        html = '<html><head><title>Carregando…</title><script src="/api/tenant.js"></script></head></html>'
        api = mock.Mock(status_code=200)
        api.raise_for_status.return_value = None
        api.json.return_value = {'data': {'products': {'items': []}}}
        with mock.patch('presentes.scrapers.requests.get', return_value=self._pagina(html, url)), \
                mock.patch('presentes.rede.requests.post', return_value=api), \
                mock.patch('presentes.github_helper.criar_issue_falha_scraping', return_value=None):
            resultado = ScraperFactory.extract_product_info(url)
        self.assertFalse(resultado['success'])
        self.assertEqual(resultado['error_type'], 'parsing')

    def test_shopee_link_curto_avisa_sem_abrir_issue(self):
        with mock.patch('presentes.scrapers.requests.get') as get, \
                mock.patch('presentes.github_helper.criar_issue_falha_scraping') as issue:
            resultado = ScraperFactory.extract_product_info('https://br.shp.ee/pP1wpDyJ')
        self.assertFalse(resultado['success'])
        self.assertEqual(resultado['error_type'], 'blocked')
        get.assert_not_called()
        issue.assert_not_called()

    def test_shopee_link_com_nome_usa_o_nome(self):
        url = 'https://shopee.com.br/Fone-de-Ouvido-Bluetooth-TWS-Sem-Fio-i.123456.7891011?sp_atk=abc'
        with mock.patch('presentes.scrapers.requests.get') as get, \
                mock.patch('presentes.github_helper.criar_issue_erro_geral') as issue:
            resultado = ScraperFactory.extract_product_info(url)
        self.assertTrue(resultado['success'])
        self.assertEqual(resultado['titulo'], 'Fone de Ouvido Bluetooth TWS Sem Fio')
        self.assertIsNone(resultado['preco'])
        self.assertIn('Shopee', resultado['aviso'])
        get.assert_not_called()
        issue.assert_not_called()


SVG_COM_SCRIPT =b'<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>'


def _resolver_para(ip):
    """socket.getaddrinfo falso que resolve qualquer nome para o IP dado."""
    import socket
    familia = socket.AF_INET6 if ':' in ip else socket.AF_INET
    return mock.patch('presentes.rede.socket.getaddrinfo',
                      return_value=[(familia, socket.SOCK_STREAM, 6, '', (ip, 443))])


class RedeDestinoTest(TestCase):
    """O servidor so busca URLs http(s) que apontem para a internet publica."""

    def test_recusa_esquemas_que_nao_sao_http(self):
        from .rede import DestinoBloqueado, validar_destino
        for url in ('file:///etc/passwd', 'ftp://exemplo.com/a.jpg', 'gopher://x/', '', 'https:///sem-host'):
            with self.subTest(url=url), self.assertRaises(DestinoBloqueado):
                validar_destino(url)

    def test_recusa_ips_internos(self):
        from .rede import DestinoBloqueado, validar_destino
        for url in ('http://127.0.0.1/', 'http://169.254.169.254/latest/meta-data/', 'http://10.0.0.5/',
                    'http://192.168.1.1/', 'http://100.64.0.1/', 'http://0.0.0.0/', 'http://[::1]/',
                    'http://[::ffff:127.0.0.1]/', 'http://[fd00::1]/'):
            with self.subTest(url=url), self.assertRaises(DestinoBloqueado):
                validar_destino(url)

    def test_recusa_nome_que_resolve_para_rede_interna(self):
        from .rede import DestinoBloqueado, validar_destino
        with _resolver_para('10.1.2.3'), self.assertRaises(DestinoBloqueado):
            validar_destino('https://loja.exemplo.com.br/foto.jpg')

    def test_aceita_destino_publico(self):
        from .rede import validar_destino
        with _resolver_para('93.184.216.34'):
            validar_destino('https://loja.exemplo.com.br/foto.jpg')

    def test_redirecionamento_para_rede_interna_e_barrado_antes_de_ser_seguido(self):
        import io
        import requests
        from .rede import DestinoBloqueado, obter

        enviados = []

        def enviar(adapter, request, **kwargs):
            enviados.append(request.url)
            resposta = requests.Response()
            resposta.status_code = 302
            resposta.headers['Location'] = 'http://169.254.169.254/latest/meta-data/'
            resposta.url = request.url
            resposta.request = request
            resposta.raw = io.BytesIO(b'')
            return resposta

        with _resolver_para('93.184.216.34'), \
                mock.patch('requests.adapters.HTTPAdapter.send', autospec=True, side_effect=enviar):
            with self.assertRaises(DestinoBloqueado):
                obter('https://loja.exemplo.com.br/foto.jpg', timeout=5)
        self.assertEqual(enviados, ['https://loja.exemplo.com.br/foto.jpg'])

    def test_destino_bloqueado_nao_chega_a_fazer_requisicao(self):
        from .views import baixar_imagem_da_url
        with mock.patch('presentes.rede.requests.get') as get:
            self.assertEqual(baixar_imagem_da_url('http://169.254.169.254/latest/'), (None, None, None))
        get.assert_not_called()


class ImagemPeloConteudoTest(TestCase):
    """O tipo da imagem vem dos bytes, nunca do que o site ou o navegador declarou."""

    def _resposta(self, conteudo, tipo):
        resposta = mock.Mock(content=conteudo, headers={'content-type': tipo})
        resposta.raise_for_status.return_value = None
        return resposta

    def test_identifica_formatos_aceitos(self):
        from .rede import identificar_imagem
        for formato, mime in (('JPEG', 'image/jpeg'), ('PNG', 'image/png'), ('GIF', 'image/gif'),
                              ('WEBP', 'image/webp')):
            with self.subTest(formato=formato):
                self.assertEqual(identificar_imagem(_imagem_bytes(formato)), mime)
        self.assertIsNone(identificar_imagem(SVG_COM_SCRIPT))
        self.assertIsNone(identificar_imagem(b'<html></html>'))
        self.assertIsNone(identificar_imagem(b''))

    def test_svg_baixado_por_url_e_recusado(self):
        from .views import baixar_imagem_da_url
        with _resolver_para('93.184.216.34'), \
                mock.patch('presentes.rede.requests.get',
                           return_value=self._resposta(SVG_COM_SCRIPT, 'image/svg+xml')):
            self.assertEqual(baixar_imagem_da_url('https://loja.exemplo.com.br/x.svg'), (None, None, None))

    def test_tipo_declarado_pelo_site_e_ignorado(self):
        from .views import baixar_imagem_da_url
        with _resolver_para('93.184.216.34'), \
                mock.patch('presentes.rede.requests.get',
                           return_value=self._resposta(_imagem_bytes('PNG'), 'text/html')):
            dados, nome, tipo = baixar_imagem_da_url('https://loja.exemplo.com.br/foto')
        self.assertTrue(dados)
        # Regravada a partir do conteudo (o text/html do site nao vale)
        self.assertEqual(tipo, 'image/webp')
        self.assertEqual(nome, 'foto.webp')

    def test_foto_do_site_em_svg_e_recusada(self):
        presente = Presente(descricao='X')
        with _resolver_para('93.184.216.34'), \
                mock.patch('presentes.rede.requests.get',
                           return_value=self._resposta(SVG_COM_SCRIPT, 'image/svg+xml')):
            motivo = IAService._baixar_foto(presente, 'https://loja.exemplo.com.br/x.svg')
        self.assertIn('não devolveu uma imagem aceita', motivo)
        self.assertFalse(presente.imagem_base64)

    def test_upload_usa_o_tipo_real_do_arquivo(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .views import converter_imagem_para_base64
        arquivo = SimpleUploadedFile('foto.svg', _imagem_bytes('PNG'), content_type='image/svg+xml')
        _, nome, tipo = converter_imagem_para_base64(arquivo)
        self.assertEqual(tipo, 'image/webp')
        self.assertEqual(nome, 'foto.webp')
        svg = SimpleUploadedFile('foto.png', SVG_COM_SCRIPT, content_type='image/png')
        self.assertEqual(converter_imagem_para_base64(svg), (None, None, None))


class ServirImagensTest(TestCase):
    """Fotos de presentes, grupos e usuarios so para quem esta no mesmo grupo."""

    def setUp(self):
        import base64
        self.png = base64.b64encode(_imagem_bytes('PNG')).decode()
        self.grupo = Grupo.objects.create(nome='Familia', imagem_base64=self.png, imagem_tipo='image/png')
        self.outro_grupo = Grupo.objects.create(nome='Outra')
        self.dono = Usuario.objects.create_user(email='dono@exemplo.com', username='dono', password='x',
                                                foto_base64=self.png, foto_tipo='image/png')
        self.membro = Usuario.objects.create_user(email='membro@exemplo.com', username='membro', password='x')
        self.estranho = Usuario.objects.create_user(email='fora@exemplo.com', username='fora', password='x')
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.dono)
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.membro)
        GrupoMembro.objects.create(grupo=self.outro_grupo, usuario=self.estranho)
        self.presente = Presente.objects.create(grupo=self.grupo, usuario=self.dono, descricao='Livro',
                                                imagem_base64=self.png, imagem_tipo='image/png')
        self.urls = [
            reverse('servir_imagem', args=[self.presente.pk]),
            reverse('servir_imagem_grupo', args=[self.grupo.pk]),
            reverse('servir_foto_usuario', args=[self.dono.pk]),
        ]

    def test_anonimo_vai_para_o_login(self):
        for url in self.urls:
            with self.subTest(url=url):
                resposta = self.client.get(url)
                self.assertEqual(resposta.status_code, 302)
                self.assertIn('/login/', resposta['Location'])

    def test_quem_nao_e_do_grupo_recebe_404(self):
        self.client.force_login(self.estranho)
        for url in self.urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_membro_do_grupo_ve_a_imagem_com_cabecalhos_de_protecao(self):
        self.client.force_login(self.membro)
        for url in self.urls:
            with self.subTest(url=url):
                resposta = self.client.get(url)
                self.assertEqual(resposta.status_code, 200)
                self.assertEqual(resposta['Content-Type'], 'image/png')
                self.assertEqual(resposta['X-Content-Type-Options'], 'nosniff')
                self.assertIn('sandbox', resposta['Content-Security-Policy'])

    def test_imagem_antiga_em_svg_nao_e_servida(self):
        import base64
        self.presente.imagem_base64 = base64.b64encode(SVG_COM_SCRIPT).decode()
        self.presente.imagem_tipo = 'image/svg+xml'
        self.presente.save()
        self.client.force_login(self.membro)
        self.assertEqual(self.client.get(self.urls[0]).status_code, 404)


class AcoesSoPorPostTest(TestCase):
    """Acoes que mudam dados nao podem ser disparadas por um link (GET)."""

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia')
        self.admin = Usuario.objects.create_user(email='admin@exemplo.com', username='admin', password='x')
        self.membro = Usuario.objects.create_user(email='membro@exemplo.com', username='membro', password='x')
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.admin, e_mantenedor=True)
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.membro)
        self.admin.grupo_ativo = self.grupo
        self.admin.save()
        self.presente = Presente.objects.create(grupo=self.grupo, usuario=self.membro, descricao='Livro')
        self.client.force_login(self.admin)

    def test_get_recebe_405_e_nao_muda_nada(self):
        urls = [
            reverse('marcar_comprado', args=[self.presente.pk]),
            reverse('ativar_grupo', args=[self.grupo.pk]),
            reverse('remover_membro', args=[self.grupo.pk, self.membro.pk]),
            reverse('toggle_mantenedor', args=[self.grupo.pk, self.membro.pk]),
            reverse('toggle_ativo_grupo', args=[self.grupo.pk]),
            reverse('sair_grupo', args=[self.grupo.pk]),
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(Compra.objects.count(), 0)
        self.assertEqual(GrupoMembro.objects.filter(grupo=self.grupo).count(), 2)
        self.assertFalse(GrupoMembro.objects.get(usuario=self.membro).e_mantenedor)
        self.grupo.refresh_from_db()
        self.assertTrue(self.grupo.ativo)

    def test_post_continua_funcionando(self):
        self.client.post(reverse('toggle_mantenedor', args=[self.grupo.pk, self.membro.pk]))
        self.assertTrue(GrupoMembro.objects.get(usuario=self.membro).e_mantenedor)
        self.client.post(reverse('remover_membro', args=[self.grupo.pk, self.membro.pk]))
        self.assertFalse(GrupoMembro.objects.filter(usuario=self.membro).exists())

    def test_ativar_grupo_so_volta_para_enderecos_do_site(self):
        url = reverse('ativar_grupo', args=[self.grupo.pk])
        resposta = self.client.post(url, {'next': '/usuarios/'})
        self.assertRedirects(resposta, '/usuarios/', fetch_redirect_response=False)
        for externo in ('https://exemplo.org/', '//exemplo.org/', 'javascript:alert(1)'):
            with self.subTest(next=externo):
                resposta = self.client.post(url, {'next': externo})
                self.assertRedirects(resposta, reverse('dashboard'), fetch_redirect_response=False)

    def test_telas_usam_formularios_post(self):
        for url in (reverse('grupos_lista'), reverse('gerenciar_membros', args=[self.grupo.pk])):
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                self.assertNotRegex(html, r'<a [^>]*href="[^"]*/(ativar|sair|remover|toggle-mantenedor)/')
                self.assertRegex(html, r'<form method="post" action="[^"]*/(ativar|sair|toggle-mantenedor)/')


class EscapeDeNomesTest(TestCase):
    """Nomes digitados por usuarios nao viram HTML nem JavaScript."""

    NOME = '<img src=x onerror=alert(1)>'

    def test_avatar_escapa_o_nome(self):
        from .templatetags.avatar_tags import user_avatar_html
        import base64
        usuario = Usuario.objects.create_user(
            email='nome@exemplo.com', username='nome', password='x', first_name=self.NOME, last_name='"',
            foto_base64=base64.b64encode(_imagem_bytes()).decode(), foto_tipo='image/png')
        html = user_avatar_html(usuario)
        self.assertNotIn('<img src=x', html)
        self.assertIn('&lt;img src=x', html)
        self.assertNotIn('alt="<', html)

    def test_avatar_ignora_tipo_de_foto_fora_da_lista(self):
        from .templatetags.avatar_tags import user_avatar_html
        usuario = Usuario(foto_base64='PHN2Zz4=', foto_tipo='image/svg+xml" onerror="alert(1)')
        html = user_avatar_html(usuario)
        self.assertNotIn('<img', html)
        self.assertNotIn('onerror', html)

    def test_nome_do_grupo_na_confirmacao_e_escapado(self):
        usuario = Usuario.objects.create_user(email='a@exemplo.com', username='a', password='x')
        grupo = Grupo.objects.create(nome='Fam" onmouseover="alert(1)')
        GrupoMembro.objects.create(grupo=grupo, usuario=usuario, e_mantenedor=True)
        self.client.force_login(usuario)
        for url in (reverse('grupos_lista'), reverse('gerenciar_membros', args=[grupo.pk])):
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                # O nome vai num atributo data-confirmar: as aspas não podem fechar o atributo
                self.assertNotIn('Fam" onmouseover', html)
                self.assertRegex(html, r'data-confirmar="[^"]*Fam&quot; onmouseover=&quot;alert\(1\)')


class CronTokenTest(TestCase):

    @override_settings(CRON_TOKEN='segredo-do-cron')
    def test_token_so_no_header(self):
        url = reverse('cron_pesquisar_precos')
        with mock.patch('threading.Thread') as thread:
            self.assertEqual(self.client.post(url + '?forcar=1&token=segredo-do-cron').status_code, 403)
            self.assertEqual(self.client.post(url + '?forcar=1', HTTP_X_CRON_TOKEN='errado').status_code, 403)
            resposta = self.client.post(url + '?forcar=1', HTTP_X_CRON_TOKEN='segredo-do-cron')
        self.assertEqual(resposta.status_code, 200)
        thread.assert_called_once()


class VersaoDaImagemTest(TestCase):
    """A versao acompanha o base64 sem que as listagens precisem carrega-lo."""

    def setUp(self):
        import base64
        self.png = base64.b64encode(_imagem_bytes('PNG')).decode()
        self.jpeg = base64.b64encode(_imagem_bytes('JPEG')).decode()
        self.usuario = Usuario.objects.create_user(email='v@exemplo.com', username='v', password='x')

    def test_versao_acompanha_a_imagem(self):
        from .models import versao_da_imagem
        presente = Presente.objects.create(usuario=self.usuario, descricao='Livro', imagem_base64=self.png)
        self.assertEqual(presente.imagem_versao, versao_da_imagem(self.png))
        self.assertEqual(presente.get_imagem_url(), f'/presente/{presente.pk}/imagem/?v={presente.imagem_versao}')

        # save com update_fields tambem grava a versao
        presente.imagem_base64 = self.jpeg
        presente.save(update_fields=['imagem_base64'])
        presente.refresh_from_db()
        self.assertEqual(presente.imagem_versao, versao_da_imagem(self.jpeg))

        presente.imagem_base64 = None
        presente.save()
        presente.refresh_from_db()
        self.assertEqual(presente.imagem_versao, '')
        self.assertFalse(presente.tem_imagem())

    def test_save_sem_o_base64_carregado_nao_apaga_a_versao(self):
        self.usuario.foto_base64 = self.png
        self.usuario.save(update_fields=['foto_base64'])
        versao = Usuario.objects.get(pk=self.usuario.pk).foto_versao
        self.assertTrue(versao)
        adiado = Usuario.objects.defer('foto_base64').get(pk=self.usuario.pk)
        adiado.first_name = 'Outro'
        adiado.save()
        self.assertEqual(Usuario.objects.get(pk=self.usuario.pk).foto_versao, versao)

    def test_com_base64_adiado_nao_busca_a_imagem(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        Presente.objects.create(usuario=self.usuario, descricao='Livro', imagem_base64=self.png)
        presente = Presente.objects.defer('imagem_base64').get()
        with CaptureQueriesContext(connection) as consultas:
            self.assertTrue(presente.tem_imagem())
            self.assertIn('?v=', presente.get_imagem_url())
        self.assertEqual(len(consultas), 0)

    def test_migracao_preenche_versoes_existentes(self):
        import importlib
        from django.apps import apps
        from .models import versao_da_imagem
        grupo = Grupo.objects.create(nome='G', imagem_base64=self.png)
        Grupo.objects.filter(pk=grupo.pk).update(imagem_versao='')
        Usuario.objects.filter(pk=self.usuario.pk).update(foto_base64=self.jpeg, foto_versao='')
        migracao = importlib.import_module('presentes.migrations.0013_versao_das_imagens')
        migracao.preencher_versoes(apps, None)
        self.assertEqual(Grupo.objects.get(pk=grupo.pk).imagem_versao, versao_da_imagem(self.png))
        self.assertEqual(Usuario.objects.get(pk=self.usuario.pk).foto_versao, versao_da_imagem(self.jpeg))


class ListagemSemBase64Test(TestCase):
    """As listagens nao embutem fotos no HTML nem trazem o base64 do banco."""

    def setUp(self):
        import base64
        self.foto = base64.b64encode(_imagem_bytes('PNG')).decode()
        self.grupo = Grupo.objects.create(nome='Familia', imagem_base64=self.foto)
        self.eu = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x',
                                              first_name='Eu')
        self.outro = Usuario.objects.create_user(email='outro@exemplo.com', username='outro', password='x',
                                                 first_name='Outro', foto_base64=self.foto, foto_tipo='image/png')
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.eu, e_mantenedor=True)
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.outro)
        self.eu.grupo_ativo = self.grupo
        self.eu.save()
        for i in range(5):
            Presente.objects.create(grupo=self.grupo, usuario=self.outro, descricao=f'Presente {i}',
                                    imagem_base64=self.foto, imagem_tipo='image/png')
        self.client.force_login(self.eu)

    def test_avatar_vem_pela_url_versionada(self):
        html = self.client.get(reverse('lista_usuarios')).content.decode()
        self.assertNotIn('data:image', html)
        self.assertNotIn(self.foto[:40], html)
        self.assertIn(f'/usuario/{self.outro.pk}/foto/?v={self.outro.foto_versao}', html)

    def test_listagens_nao_selecionam_o_base64_dos_presentes(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        urls = (reverse('lista_usuarios'), reverse('presentes_usuario', args=[self.outro.pk]),
                reverse('grupos_lista'), reverse('gerenciar_membros', args=[self.grupo.pk]))
        for url in urls:
            with self.subTest(url=url), CaptureQueriesContext(connection) as consultas:
                self.assertEqual(self.client.get(url).status_code, 200)
            for consulta in consultas.captured_queries:
                sql = consulta['sql']
                if 'FROM "presentes_presente"' in sql:
                    self.assertNotIn('"imagem_base64"', sql)
                if 'FROM "presentes_grupomembro"' in sql:
                    self.assertNotIn('"foto_base64"', sql)
                    self.assertNotIn('"imagem_base64"', sql)

    def test_quantidade_de_consultas_nao_cresce_com_as_imagens(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        # A primeira página do dia renova o login (presentes/sessao.py); fica fora da contagem
        self.client.get(reverse('lista_usuarios'))
        with CaptureQueriesContext(connection) as antes:
            self.client.get(reverse('lista_usuarios'))
        for i in range(5):
            Presente.objects.create(grupo=self.grupo, usuario=self.outro, descricao=f'Mais {i}',
                                    imagem_base64=self.foto, imagem_tipo='image/png')
        with CaptureQueriesContext(connection) as depois:
            self.client.get(reverse('lista_usuarios'))
        self.assertEqual(len(depois), len(antes))

    def test_cache_longo_so_com_a_versao_atual(self):
        url = self.outro.get_foto_url()
        self.assertIn('immutable', self.client.get(url)['Cache-Control'])
        caminho = url.split('?')[0]
        self.assertEqual(self.client.get(caminho)['Cache-Control'], 'private, max-age=86400')
        self.assertEqual(self.client.get(caminho + '?v=antiga')['Cache-Control'], 'private, max-age=86400')


class FluxosDePresentesTest(TestCase):
    """Cadastro, edicao, exclusao e precos de presentes pelas telas."""

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia')
        self.eu = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x', first_name='Eu')
        self.outro = Usuario.objects.create_user(email='outro@exemplo.com', username='outro', password='x')
        for usuario in (self.eu, self.outro):
            GrupoMembro.objects.create(grupo=self.grupo, usuario=usuario)
            usuario.grupo_ativo = self.grupo
            usuario.save()
        self.client.force_login(self.eu)
        # A busca de precos roda numa thread; nos testes ela nao deve sair para a rede
        self.thread = mock.patch('threading.Thread').start()
        self.addCleanup(mock.patch.stopall)

    def test_telas_principais_abrem(self):
        Presente.objects.create(grupo=self.grupo, usuario=self.eu, descricao='Livro', preco=10)
        for nome in ('dashboard', 'meus_presentes', 'adicionar_presente', 'notificacoes', 'grupos_lista',
                     'criar_grupo', 'editar_perfil'):
            with self.subTest(tela=nome):
                self.assertEqual(self.client.get(reverse(nome)).status_code, 200)

    def test_adicionar_presente_vindo_do_compartilhamento_ja_preenche(self):
        resposta = self.client.get(reverse('adicionar_presente'),
                                   {'url': 'https://loja.com.br/produto', 'descricao': 'Livro'})
        self.assertEqual(resposta.context['form'].initial['url'], 'https://loja.com.br/produto')
        self.assertTrue(resposta.context['buscar_automaticamente'])

    def test_adicionar_presente_com_foto(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        foto = SimpleUploadedFile('foto.png', _imagem_bytes('PNG'), content_type='image/png')
        resposta = self.client.post(reverse('adicionar_presente'), {
            'descricao': 'Livro de receitas', 'preco': '59.90', 'url': 'loja.com.br/livro', 'imagem': foto,
        })
        self.assertRedirects(resposta, reverse('meus_presentes'), fetch_redirect_response=False)
        presente = Presente.objects.get()
        self.assertEqual((presente.usuario, presente.grupo), (self.eu, self.grupo))
        self.assertEqual(presente.imagem_tipo, 'image/webp')
        self.assertTrue(presente.imagem_versao)
        # Link sem esquema vira https (padrao do Django 6)
        self.assertEqual(presente.url, 'https://loja.com.br/livro')
        self.assertEqual(presente.historico_precos.get().fonte, 'cadastro')
        self.thread.assert_called_once()

    def test_adicionar_presente_sem_preco_nao_salva(self):
        resposta = self.client.post(reverse('adicionar_presente'), {'descricao': 'Livro'})
        self.assertEqual(resposta.status_code, 200)
        self.assertIn('preco', resposta.context['form'].errors)
        self.assertFalse(Presente.objects.exists())

    def test_editar_e_excluir_so_o_proprio_presente(self):
        meu = Presente.objects.create(grupo=self.grupo, usuario=self.eu, descricao='Livro', preco=10)
        dele = Presente.objects.create(grupo=self.grupo, usuario=self.outro, descricao='Bola', preco=20)

        self.assertEqual(self.client.get(reverse('editar_presente', args=[meu.pk])).status_code, 200)
        self.client.post(reverse('editar_presente', args=[meu.pk]), {'descricao': 'Livro novo', 'preco': '12.50'})
        meu.refresh_from_db()
        self.assertEqual((meu.descricao, str(meu.preco)), ('Livro novo', '12.50'))

        for nome in ('editar_presente', 'deletar_presente'):
            with self.subTest(tela=nome):
                self.assertEqual(self.client.get(reverse(nome, args=[dele.pk])).status_code, 404)

        self.assertEqual(self.client.get(reverse('deletar_presente', args=[meu.pk])).status_code, 200)
        self.client.post(reverse('deletar_presente', args=[meu.pk]))
        self.assertFalse(Presente.objects.filter(pk=meu.pk).exists())
        self.assertTrue(Presente.objects.filter(pk=dele.pk).exists())

    def test_aplicar_preco_da_sugestao(self):
        presente = Presente.objects.create(grupo=self.grupo, usuario=self.eu, descricao='Livro', preco=50)
        sugestao = SugestaoCompra.objects.create(grupo=self.grupo, presente=presente, local_compra='Loja',
                                                 url_compra='https://loja.com.br/livro', preco_sugerido=39)
        url = reverse('aplicar_preco', args=[presente.pk, sugestao.pk])
        self.assertRedirects(self.client.get(url), reverse('ver_sugestoes', args=[presente.pk]))
        presente.refresh_from_db()
        self.assertEqual(presente.preco, 50)

        self.client.post(url)
        presente.refresh_from_db()
        self.assertEqual(presente.preco, 39)
        self.assertEqual(presente.historico_precos.get().fonte, 'aplicado')
        self.assertEqual(self.client.get(reverse('ver_sugestoes', args=[presente.pk])).status_code, 200)

    def test_notificacoes_sao_marcadas_como_lidas(self):
        Notificacao.objects.create(grupo=self.grupo, usuario=self.eu, mensagem='Oi')
        self.assertEqual(self.client.get(reverse('notificacoes_json')).json()['count'], 1)
        resposta = self.client.get(reverse('notificacoes'))
        self.assertEqual(resposta.context['total_nao_lidas'], 1)
        self.assertEqual(self.client.get(reverse('notificacoes_json')).json()['count'], 0)

    def test_data_da_notificacao_com_as_e_hora(self):
        notificacao = Notificacao.objects.create(grupo=self.grupo, usuario=self.eu, mensagem='Oi')
        quando = timezone.make_aware(datetime(2026, 12, 28, 18, 52, 49))
        Notificacao.objects.filter(pk=notificacao.pk).update(data_notificacao=quando)
        html = self.client.get(reverse('notificacoes')).content.decode()
        # "às" escrito sem escape vira "à" + os segundos ("à49")
        self.assertIn('28/12/2026 às 18:52', html)
        self.assertNotIn('à49', html)

    def test_compras_do_grupo_em_json(self):
        presente = Presente.objects.create(grupo=self.grupo, usuario=self.outro, descricao='Bola', preco=20)
        self.client.post(reverse('marcar_comprado', args=[presente.pk]))
        dados = self.client.get(reverse('compras_json')).json()
        self.assertEqual(dados['total'], 1)


class FluxosDeGruposTest(TestCase):
    """Criacao, edicao e participacao em grupos."""

    def setUp(self):
        self.admin = Usuario.objects.create_user(email='admin@exemplo.com', username='admin', password='x',
                                                 first_name='Ana')
        self.membro = Usuario.objects.create_user(email='membro@exemplo.com', username='membro', password='x')
        self.grupo = Grupo.objects.create(nome='Familia')
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.admin, e_mantenedor=True)
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.membro)
        self.client.force_login(self.admin)

    def test_criar_grupo_deixa_o_criador_como_mantenedor_e_ativo(self):
        self.client.post(reverse('criar_grupo'), {'nome': 'Amigos', 'descricao': ''})
        grupo = Grupo.objects.get(nome='Amigos')
        self.assertTrue(GrupoMembro.objects.get(grupo=grupo, usuario=self.admin).e_mantenedor)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.grupo_ativo, grupo)

    def test_so_mantenedor_edita_o_grupo(self):
        url = reverse('editar_grupo', args=[self.grupo.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.post(url, {'nome': 'Familia Silva', 'descricao': 'Natal'})
        self.grupo.refresh_from_db()
        self.assertEqual(self.grupo.nome, 'Familia Silva')

        self.client.force_login(self.membro)
        self.assertRedirects(self.client.post(url, {'nome': 'Invadido'}), reverse('grupos_lista'),
                             fetch_redirect_response=False)
        self.grupo.refresh_from_db()
        self.assertEqual(self.grupo.nome, 'Familia Silva')

    def test_adicionar_membro_pelo_email(self):
        novo = Usuario.objects.create_user(email='novo@exemplo.com', username='novo', password='x')
        url = reverse('adicionar_membro', args=[self.grupo.pk])
        self.client.post(url, {'email': 'NOVO@exemplo.com'})
        self.assertTrue(GrupoMembro.objects.filter(grupo=self.grupo, usuario=novo).exists())
        novo.refresh_from_db()
        self.assertEqual(novo.grupo_ativo, self.grupo)
        self.assertTrue(Notificacao.objects.filter(usuario=novo, grupo=self.grupo).exists())

        self.client.post(url, {'email': 'ninguem@exemplo.com'})
        self.assertEqual(GrupoMembro.objects.filter(grupo=self.grupo).count(), 3)

        self.client.force_login(self.membro)
        outro = Usuario.objects.create_user(email='outro@exemplo.com', username='outro', password='x')
        self.client.post(url, {'email': 'outro@exemplo.com'})
        self.assertFalse(GrupoMembro.objects.filter(usuario=outro).exists())

    def test_entrar_com_codigo_aceita_codigo_ou_link(self):
        url = reverse('entrar_com_codigo')
        convite = reverse('convite_grupo', args=[self.grupo.codigo_convite])
        for valor in (self.grupo.codigo_convite, 'https://site.com.br' + convite):
            with self.subTest(valor=valor):
                self.assertRedirects(self.client.post(url, {'codigo': valor}), convite,
                                     fetch_redirect_response=False)
        self.assertRedirects(self.client.post(url, {'codigo': 'nao-existe'}), reverse('grupos_lista'),
                             fetch_redirect_response=False)

    def test_ultimo_mantenedor_nao_sai_mas_membro_sai(self):
        url = reverse('sair_grupo', args=[self.grupo.pk])
        self.client.post(url)
        self.assertTrue(GrupoMembro.objects.filter(grupo=self.grupo, usuario=self.admin).exists())

        self.membro.grupo_ativo = self.grupo
        self.membro.save()
        self.client.force_login(self.membro)
        self.client.post(url)
        self.assertFalse(GrupoMembro.objects.filter(grupo=self.grupo, usuario=self.membro).exists())
        self.membro.refresh_from_db()
        self.assertIsNone(self.membro.grupo_ativo)

    def test_mantenedor_desativa_e_reativa_o_grupo(self):
        url = reverse('toggle_ativo_grupo', args=[self.grupo.pk])
        self.client.post(url)
        self.grupo.refresh_from_db()
        self.assertFalse(self.grupo.ativo)
        self.client.post(url)
        self.grupo.refresh_from_db()
        self.assertTrue(self.grupo.ativo)


class PerfilESessaoTest(TestCase):

    def setUp(self):
        self.usuario = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x',
                                                   first_name='Eu', last_name='Mesmo')
        self.client.force_login(self.usuario)

    def _dados(self, **extra):
        dados = {'nome': 'Novo Nome', 'email': 'eu@exemplo.com', 'telefone': '(31) 99876-5432',
                 'avatar': 'avatar-3'}
        dados.update(extra)
        return dados

    def test_editar_perfil_trocar_e_remover_foto(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        foto = SimpleUploadedFile('eu.jpg', _imagem_bytes('JPEG'), content_type='image/jpeg')
        self.client.post(reverse('editar_perfil'), self._dados(foto=foto))
        self.usuario.refresh_from_db()
        self.assertEqual((self.usuario.first_name, self.usuario.avatar), ('Novo', 'avatar-3'))
        self.assertEqual(self.usuario.foto_tipo, 'image/webp')
        self.assertTrue(self.usuario.foto_versao)

        self.client.post(reverse('editar_perfil'), self._dados(remover_foto='True'))
        self.usuario.refresh_from_db()
        self.assertIsNone(self.usuario.foto_base64)
        self.assertEqual(self.usuario.foto_versao, '')

    def test_email_de_outra_conta_e_recusado(self):
        Usuario.objects.create_user(email='outra@exemplo.com', username='outra', password='x')
        resposta = self.client.post(reverse('editar_perfil'), self._dados(email='outra@exemplo.com'))
        self.assertIn('email', resposta.context['form'].errors)

    def test_logout_encerra_a_sessao(self):
        self.assertRedirects(self.client.get(reverse('logout')), reverse('login'), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse('dashboard')).status_code, 302)


class InicioDoGrupoTest(TestCase):
    """A tela inicial mostra o que mudou no grupo sem estragar a surpresa."""

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia')
        self.eu = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x', first_name='Eu')
        self.ana = Usuario.objects.create_user(email='ana@exemplo.com', username='ana', password='x', first_name='Ana')
        self.bia = Usuario.objects.create_user(email='bia@exemplo.com', username='bia', password='x', first_name='Bia')
        for usuario in (self.eu, self.ana, self.bia):
            GrupoMembro.objects.create(grupo=self.grupo, usuario=usuario)
        self.eu.grupo_ativo = self.grupo
        self.eu.save()
        self.client.force_login(self.eu)

    def _presente(self, usuario, descricao, status='ATIVO', **extra):
        return Presente.objects.create(grupo=self.grupo, usuario=usuario, descricao=descricao, status=status,
                                       preco=extra.pop('preco', 100), **extra)

    def test_novidades_e_quem_ainda_nao_ganhou(self):
        self._presente(self.ana, 'Livro da Ana')
        self._presente(self.bia, 'Bola da Bia')
        self._presente(self.bia, 'Tenis da Bia', status='COMPRADO')
        self._presente(self.eu, 'Meu presente')
        contexto = self.client.get(reverse('dashboard')).context

        novidades = [p.descricao for p in contexto['novidades']]
        self.assertIn('Livro da Ana', novidades)
        self.assertNotIn('Meu presente', novidades)
        self.assertNotIn('Tenis da Bia', novidades)
        # Bia ja ganhou; eu nao apareco (seria revelar o que compraram para mim)
        self.assertEqual([m.first_name for m in contexto['sem_presente']], ['Ana'])

    def test_precos_em_queda_dos_outros(self):
        caiu = self._presente(self.ana, 'Fone')
        for preco in (200, 200, 150):
            PrecoHistorico.objects.create(presente=caiu, preco=preco)
        meu = self._presente(self.eu, 'Relogio')
        for preco in (200, 200, 150):
            PrecoHistorico.objects.create(presente=meu, preco=preco)
        contexto = self.client.get(reverse('dashboard')).context
        self.assertEqual([p.descricao for p in contexto['precos_em_queda']], ['Fone'])

    def test_boas_vindas_so_para_quem_nao_tem_presentes(self):
        html = self.client.get(reverse('dashboard')).content.decode()
        self.assertIn('Vamos começar?', html)
        self.assertIn('Adicionar meu primeiro presente', html)
        self.assertNotIn('Escolher um presente para comprar', html)
        self._presente(self.eu, 'Meu presente')
        html = self.client.get(reverse('dashboard')).content.decode()
        self.assertNotIn('Vamos começar?', html)
        self.assertIn('Escolher um presente para comprar', html)
        self.assertNotRegex(html, r'<details[^>]*\bopen\b')


class InterfaceTest(TestCase):
    """Detalhes de acessibilidade e texto da interface."""

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia')
        self.eu = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x', first_name='Eu')
        self.outro = Usuario.objects.create_user(email='outro@exemplo.com', username='outro', password='x')
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.eu, e_mantenedor=True)
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.outro)
        self.eu.grupo_ativo = self.grupo
        self.eu.save()
        self.client.force_login(self.eu)

    def test_mensagem_aparece_uma_vez_so(self):
        resposta = self.client.post(reverse('toggle_mantenedor', args=[self.grupo.pk, self.outro.pk]), follow=True)
        self.assertEqual(resposta.content.decode().count('agora é mantenedor'), 1)

    def test_botoes_so_com_icone_tem_nome_acessivel(self):
        html = self.client.get(reverse('gerenciar_membros', args=[self.grupo.pk])).content.decode()
        for rotulo in ('Adicionar presente', 'Notificações', 'Remover do grupo', 'Promover a admin'):
            with self.subTest(rotulo=rotulo):
                self.assertIn(f'aria-label="{rotulo}"', html)

    def test_menu_em_portugues(self):
        html = self.client.get(reverse('dashboard')).content.decode()
        self.assertNotIn('Dashboard', html)
        self.assertIn('Início', html)

    def test_texto_com_contraste_minimo(self):
        """Texto em text-base-content abaixo de /70 reprova o contraste AA nos temas claros."""
        import re
        html = self.client.get(reverse('lista_usuarios')).content.decode()
        for tag in re.findall(r'<(?!i\b)\w+[^>]*class="[^"]*text-base-content/[1-6]0\b[^"]*"', html):
            self.assertIn('togglePassword', tag)

    def test_filtros_recolhidos_no_celular(self):
        html = self.client.get(reverse('lista_usuarios')).content.decode()
        self.assertIn('id="filtros-avancados" class="hidden lg:flex', html)
        self.assertIn('aria-expanded="false"', html)
        html = self.client.get(reverse('lista_usuarios'), {'preco_min': '10'}).content.decode()
        self.assertIn('id="filtros-avancados" class="flex lg:flex', html)


def _foto_grande(largura=2400, altura=1600, formato='JPEG', **extra):
    """Foto com ruido (comprime mal, como uma foto de verdade)."""
    from io import BytesIO
    from PIL import Image
    canais = [Image.effect_noise((largura, altura), 80) for _ in range(3)]
    imagem = Image.merge('RGB', canais)
    saida = BytesIO()
    imagem.save(saida, format=formato, quality=95, **extra)
    return saida.getvalue()


class CompressaoDeImagensTest(TestCase):
    """Toda imagem gravada fica com no maximo 800 px e mira menos de 100 KB."""

    def _abrir(self, dados):
        from io import BytesIO
        from PIL import Image
        return Image.open(BytesIO(dados))

    def test_foto_grande_fica_pequena(self):
        from .imagens import otimizar_imagem
        original = _foto_grande()
        self.assertGreater(len(original), 1024 * 1024)
        dados, tipo = otimizar_imagem(original)
        self.assertEqual(tipo, 'image/webp')
        self.assertLessEqual(max(self._abrir(dados).size), 800)
        self.assertLess(len(dados), 100 * 1024)

    def test_orientacao_exif_e_aplicada(self):
        from PIL import Image
        from .imagens import otimizar_imagem
        exif = Image.Exif()
        exif[0x0112] = 6  # foto de celular "deitada": girar 90 graus
        dados, _ = otimizar_imagem(_foto_grande(400, 200, exif=exif.tobytes()))
        self.assertEqual(self._abrir(dados).size, (200, 400))

    def test_transparencia_e_mantida(self):
        from io import BytesIO
        from PIL import Image
        from .imagens import otimizar_imagem
        saida = BytesIO()
        Image.new('RGBA', (1200, 900), (200, 30, 60, 0)).save(saida, format='PNG')
        dados, tipo = otimizar_imagem(saida.getvalue())
        self.assertEqual(self._abrir(dados).mode, 'RGBA')
        self.assertEqual(self._abrir(dados).size, (800, 600))

    def test_conteudo_que_nao_e_imagem_e_recusado(self):
        from .imagens import otimizar_imagem
        self.assertEqual(otimizar_imagem(SVG_COM_SCRIPT), (None, None))
        self.assertEqual(otimizar_imagem(b''), (None, None))

    def test_upload_de_presente_grava_a_versao_reduzida(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .views import converter_imagem_para_base64
        import base64
        arquivo = SimpleUploadedFile('ferias.jpg', _foto_grande(), content_type='image/jpeg')
        texto, nome, tipo = converter_imagem_para_base64(arquivo)
        self.assertEqual((nome, tipo), ('ferias.webp', 'image/webp'))
        self.assertLess(len(base64.b64decode(texto)), 100 * 1024)


class RecomprimirImagensTest(TestCase):

    def setUp(self):
        import base64
        self.usuario = Usuario.objects.create_user(email='r@exemplo.com', username='r', password='x')
        self.grande = base64.b64encode(_foto_grande()).decode()
        self.presente = Presente.objects.create(usuario=self.usuario, descricao='Foto grande',
                                                imagem_base64=self.grande, imagem_tipo='image/jpeg',
                                                imagem_nome='foto.jpg')
        self.svg = Presente.objects.create(usuario=self.usuario, descricao='Antigo',
                                           imagem_base64=base64.b64encode(SVG_COM_SCRIPT).decode(),
                                           imagem_tipo='image/svg+xml')

    def _rodar(self, *args):
        saida = StringIO()
        call_command('recomprimir_imagens', *args, stdout=saida)
        return saida.getvalue()

    def test_dry_run_nao_grava(self):
        saida = self._rodar('--dry-run')
        self.assertIn('Seriam reduzidas 1 imagem(ns)', saida)
        self.presente.refresh_from_db()
        self.assertEqual(self.presente.imagem_base64, self.grande)

    def test_reduz_e_atualiza_tipo_nome_e_versao(self):
        from .models import versao_da_imagem
        versao_antiga = self.presente.imagem_versao
        saida = self._rodar()
        self.assertIn('Reduzidas 1 imagem(ns)', saida)
        self.assertIn('mantida(s)', saida)
        self.presente.refresh_from_db()
        self.assertLess(len(self.presente.imagem_base64), len(self.grande) // 10)
        self.assertEqual((self.presente.imagem_tipo, self.presente.imagem_nome), ('image/webp', 'foto.webp'))
        self.assertEqual(self.presente.imagem_versao, versao_da_imagem(self.presente.imagem_base64))
        self.assertNotEqual(self.presente.imagem_versao, versao_antiga)
        # Rodar de novo nao muda nada
        self.assertIn('Reduzidas 0 imagem(ns)', self._rodar())

    def test_migracao_reduz_no_deploy(self):
        """O Render Free nao tem console: a reducao das antigas roda no migrate."""
        import importlib
        from django.apps import apps
        migracao = importlib.import_module('presentes.migrations.0015_recomprimir_imagens_existentes')
        with mock.patch('builtins.print') as imprimir:
            migracao.recomprimir(apps, None)
        self.presente.refresh_from_db()
        self.assertEqual(self.presente.imagem_tipo, 'image/webp')
        self.assertLess(len(self.presente.imagem_base64), len(self.grande) // 10)
        self.assertIn('Imagens reduzidas: 1', str(imprimir.call_args_list))


class SupabaseFalso:
    """Imita a API do Supabase Storage (enviar, assinar, remover, criar bucket)."""

    def __init__(self, falhar_envio=False):
        self.arquivos = {}
        self.removidos = []
        self.assinaturas = 0
        self.cabecalhos = []
        self.falhar_envio = falhar_envio

    def _resposta(self, status, dados=None):
        resposta = mock.Mock(status_code=status, text=json.dumps(dados or {}))
        resposta.json.return_value = dados or {}
        return resposta

    def post(self, url, **kwargs):
        self.cabecalhos.append(kwargs.get('headers', {}))
        base = 'https://proj.supabase.co/storage/v1'
        assert url.startswith(base), url
        caminho = url[len(base):]
        if caminho == '/bucket':
            return self._resposta(200, {'name': 'lista-presentes'})
        if caminho.startswith('/object/sign/lista-presentes/'):
            self.assinaturas += 1
            objeto = caminho[len('/object/sign/lista-presentes/'):]
            return self._resposta(200, {'signedURL': f'/object/sign/lista-presentes/{objeto}?token=t{self.assinaturas}'})
        if caminho.startswith('/object/lista-presentes/'):
            if self.falhar_envio:
                return self._resposta(500, {'error': 'falhou'})
            self.arquivos[caminho[len('/object/lista-presentes/'):]] = kwargs['data']
            return self._resposta(200, {'Key': caminho})
        raise AssertionError(f'URL inesperada: {url}')

    def delete(self, url, **kwargs):
        self.removidos += kwargs['json']['prefixes']
        return self._resposta(200, [])

    def ativo(self):
        pilha = contextlib.ExitStack()
        pilha.enter_context(override_settings(SUPABASE_URL='https://proj.supabase.co',
                                              SUPABASE_SERVICE_ROLE_KEY='sb_secret_teste'))
        pilha.enter_context(mock.patch('presentes.storage.requests.post', side_effect=self.post))
        pilha.enter_context(mock.patch('presentes.storage.requests.delete', side_effect=self.delete))
        return pilha


class SupabaseStorageTest(TestCase):
    """Imagens no bucket privado do Supabase, servidas por URL assinada."""

    def setUp(self):
        import base64
        from django.core.cache import cache
        cache.clear()
        self.supabase = SupabaseFalso()
        self.png = _imagem_bytes('PNG')
        self.png_b64 = base64.b64encode(self.png).decode()
        self.grupo = Grupo.objects.create(nome='Familia')
        self.eu = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x', first_name='Eu')
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.eu)
        self.eu.grupo_ativo = self.grupo
        self.eu.save()
        self.client.force_login(self.eu)

    def _presente(self, **extra):
        return Presente.objects.create(grupo=self.grupo, usuario=self.eu, descricao='Livro',
                                       imagem_base64=self.png_b64, imagem_tipo='image/png', **extra)

    def test_sem_storage_configurado_a_imagem_fica_no_banco(self):
        presente = self._presente()
        self.assertEqual(presente.imagem_storage, '')
        self.assertEqual(presente.imagem_base64, self.png_b64)

    def test_ao_salvar_a_imagem_vai_para_o_bucket(self):
        from .models import versao_da_imagem
        with self.supabase.ativo():
            presente = self._presente()
        presente.refresh_from_db()
        self.assertIsNone(presente.imagem_base64)
        self.assertRegex(presente.imagem_storage, r'^presente/[0-9a-f]{32}\.png$')
        self.assertEqual(self.supabase.arquivos[presente.imagem_storage], self.png)
        # A versao vem do conteudo: igual a de quando estava no banco
        self.assertEqual(presente.imagem_versao, versao_da_imagem(self.png_b64))
        self.assertTrue(presente.tem_imagem())
        # Chave nova (sb_secret_) vai so no apikey; nunca no navegador
        self.assertEqual(self.supabase.cabecalhos[0]['apikey'], 'sb_secret_teste')
        self.assertNotIn('Authorization', self.supabase.cabecalhos[0])

    def test_se_o_envio_falha_a_imagem_continua_no_banco(self):
        falho = SupabaseFalso(falhar_envio=True)
        with falho.ativo():
            presente = self._presente()
        presente.refresh_from_db()
        self.assertEqual(presente.imagem_base64, self.png_b64)
        self.assertEqual(presente.imagem_storage, '')

    def test_rota_redireciona_para_url_assinada_com_cache(self):
        with self.supabase.ativo():
            presente = self._presente()
            url = presente.get_imagem_url()
            resposta = self.client.get(url)
            self.assertEqual(resposta.status_code, 302)
            self.assertTrue(resposta['Location'].startswith(
                f'https://proj.supabase.co/storage/v1/object/sign/lista-presentes/{presente.imagem_storage}?token='))
            self.assertEqual(resposta['Cache-Control'], 'private, max-age=86400')
            # A segunda vez usa a URL guardada, sem chamar o Supabase
            self.assertEqual(self.client.get(url)['Location'], resposta['Location'])
            self.assertEqual(self.supabase.assinaturas, 1)
            # ETag continua valendo
            self.assertEqual(self.client.get(url, HTTP_IF_NONE_MATCH=resposta['ETag']).status_code, 304)

            estranho = Usuario.objects.create_user(email='fora@exemplo.com', username='fora', password='x')
            self.client.force_login(estranho)
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_trocar_e_excluir_apagam_o_arquivo_antigo(self):
        import base64
        with self.supabase.ativo():
            presente = self._presente()
            antigo = presente.imagem_storage
            with self.captureOnCommitCallbacks(execute=True):
                presente.imagem_base64 = base64.b64encode(_imagem_bytes('JPEG')).decode()
                presente.imagem_tipo = 'image/jpeg'
                presente.save()
            self.assertEqual(self.supabase.removidos, [antigo])
            novo = presente.imagem_storage
            with self.captureOnCommitCallbacks(execute=True):
                presente.delete()
            self.assertEqual(self.supabase.removidos, [antigo, novo])

    def test_remover_foto_do_perfil_apaga_do_bucket(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        dados = {'nome': 'Eu Mesmo', 'email': 'eu@exemplo.com', 'telefone': '(31) 99876-5432',
                 'avatar': 'avatar-1'}
        with self.supabase.ativo():
            foto = SimpleUploadedFile('eu.png', self.png, content_type='image/png')
            self.client.post(reverse('editar_perfil'), {**dados, 'foto': foto})
            self.eu.refresh_from_db()
            caminho = self.eu.foto_storage
            self.assertTrue(caminho.startswith('usuario/'))
            self.assertTrue(self.eu.tem_foto())
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(reverse('editar_perfil'), {**dados, 'remover_foto': 'True'})
        self.eu.refresh_from_db()
        self.assertEqual((self.eu.foto_storage, self.eu.foto_versao), ('', ''))
        self.assertFalse(self.eu.tem_foto())
        self.assertIn(caminho, self.supabase.removidos)

    def test_listagens_mostram_imagem_do_storage_sem_ler_base64(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        outro = Usuario.objects.create_user(email='outro@exemplo.com', username='outro', password='x')
        GrupoMembro.objects.create(grupo=self.grupo, usuario=outro)
        with self.supabase.ativo():
            presente = Presente.objects.create(grupo=self.grupo, usuario=outro, descricao='Bola', preco=10,
                                               imagem_base64=self.png_b64, imagem_tipo='image/png')
        with CaptureQueriesContext(connection) as consultas:
            html = self.client.get(reverse('lista_usuarios')).content.decode()
        self.assertIn(presente.get_imagem_url(), html)
        self.assertFalse(any('"imagem_base64"' in c['sql'] for c in consultas.captured_queries))


class MigrarImagensStorageTest(TestCase):

    def setUp(self):
        import base64
        self.supabase = SupabaseFalso()
        self.usuario = Usuario.objects.create_user(email='m@exemplo.com', username='m', password='x')
        self.b64 = base64.b64encode(_imagem_bytes('PNG')).decode()
        # Criados sem Storage configurado: ficam no banco, como os antigos
        self.presente = Presente.objects.create(usuario=self.usuario, descricao='Antigo',
                                                imagem_base64=self.b64, imagem_tipo='image/png')
        self.grupo = Grupo.objects.create(nome='G', imagem_base64=self.b64, imagem_tipo='image/png')

    def _rodar(self, *args):
        saida = StringIO()
        call_command('migrar_imagens_storage', *args, stdout=saida)
        return saida.getvalue()

    def test_sem_configuracao_nao_faz_nada(self):
        self.assertIn('Storage não configurado', self._rodar())
        self.presente.refresh_from_db()
        self.assertEqual(self.presente.imagem_base64, self.b64)

    def test_dry_run_so_conta(self):
        with self.supabase.ativo():
            saida = self._rodar('--dry-run')
        self.assertIn('Presente: 1 imagem(ns) no banco', saida)
        self.assertEqual(self.supabase.arquivos, {})

    def test_move_para_o_bucket_e_mantem_a_versao(self):
        versao = self.presente.imagem_versao
        with self.supabase.ativo():
            saida = self._rodar()
            self.assertIn('2 imagem(ns) levadas ao Storage', saida)
            self.assertIn('Nenhuma imagem no banco', self._rodar())
        self.presente.refresh_from_db()
        self.assertIsNone(self.presente.imagem_base64)
        self.assertTrue(self.presente.imagem_storage.startswith('presente/'))
        self.assertEqual(self.presente.imagem_versao, versao)
        self.assertIn(self.presente.imagem_storage, self.supabase.arquivos)

    def test_falha_no_envio_mantem_no_banco(self):
        falho = SupabaseFalso(falhar_envio=True)
        with falho.ativo():
            self.assertIn('ficaram no banco', self._rodar())
        self.presente.refresh_from_db()
        self.assertEqual(self.presente.imagem_base64, self.b64)
        self.assertEqual(self.presente.imagem_storage, '')


class ConsultasSemImagemTest(TestCase):
    """Nenhuma pagina comum le colunas base64; as rotas de imagem usam ETag."""

    def setUp(self):
        import base64
        foto = base64.b64encode(_imagem_bytes('PNG')).decode()
        self.grupo = Grupo.objects.create(nome='Familia', imagem_base64=foto, imagem_tipo='image/png')
        self.eu = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x',
                                              first_name='Eu', foto_base64=foto, foto_tipo='image/png')
        self.outro = Usuario.objects.create_user(email='outro@exemplo.com', username='outro', password='x',
                                                 first_name='Outro', foto_base64=foto, foto_tipo='image/png')
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.eu, e_mantenedor=True)
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.outro)
        self.eu.grupo_ativo = self.grupo
        self.eu.save()
        self.presente = Presente.objects.create(grupo=self.grupo, usuario=self.outro, descricao='Livro',
                                                preco=10, imagem_base64=foto, imagem_tipo='image/png')
        Presente.objects.create(grupo=self.grupo, usuario=self.eu, descricao='Meu', preco=10,
                                imagem_base64=foto, imagem_tipo='image/png')
        self.client.force_login(self.eu)

    def _consultas(self, url, **extra):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as consultas:
            resposta = self.client.get(url, **extra)
        return resposta, [c['sql'] for c in consultas.captured_queries]

    def test_paginas_nao_leem_base64(self):
        urls = [reverse(nome) for nome in ('dashboard', 'lista_usuarios', 'meus_presentes', 'grupos_lista',
                                           'notificacoes', 'editar_perfil')]
        urls += [reverse('presentes_usuario', args=[self.outro.pk]),
                 reverse('gerenciar_membros', args=[self.grupo.pk]),
                 reverse('editar_grupo', args=[self.grupo.pk])]
        for url in urls:
            with self.subTest(url=url):
                resposta, sqls = self._consultas(url)
                self.assertEqual(resposta.status_code, 200)
                for sql in sqls:
                    self.assertNotIn('"imagem_base64"', sql)
                    self.assertNotIn('"foto_base64"', sql)

    def test_etag_responde_304_sem_ler_a_imagem(self):
        url = reverse('servir_imagem', args=[self.presente.pk])
        primeira = self.client.get(url)
        self.assertEqual(primeira.status_code, 200)
        self.assertEqual(primeira['ETag'], f'"{self.presente.imagem_versao}"')

        resposta, sqls = self._consultas(url, HTTP_IF_NONE_MATCH=primeira['ETag'])
        self.assertEqual(resposta.status_code, 304)
        self.assertEqual(resposta['ETag'], primeira['ETag'])
        self.assertFalse(any('"imagem_base64"' in sql for sql in sqls))

        # ETag antigo: manda a imagem de novo, lendo so a coluna da imagem
        resposta, sqls = self._consultas(url, HTTP_IF_NONE_MATCH='"antigo"')
        self.assertEqual(resposta.status_code, 200)
        com_imagem = [sql for sql in sqls if '"imagem_base64"' in sql]
        self.assertEqual(len(com_imagem), 1)
        self.assertNotIn('"descricao"', com_imagem[0])

    def test_sem_permissao_nem_com_etag(self):
        estranho = Usuario.objects.create_user(email='fora@exemplo.com', username='fora', password='x')
        self.client.force_login(estranho)
        resposta = self.client.get(reverse('servir_imagem', args=[self.presente.pk]),
                                   HTTP_IF_NONE_MATCH=f'"{self.presente.imagem_versao}"')
        self.assertEqual(resposta.status_code, 404)

    def test_refresh_from_db_recarrega_a_imagem(self):
        import base64
        nova = base64.b64encode(_imagem_bytes('JPEG')).decode()
        Presente.objects.filter(pk=self.presente.pk).update(imagem_base64=nova)
        self.presente.refresh_from_db()
        self.assertEqual(self.presente.imagem_base64, nova)


class FluxoDeCompraTest(TestCase):
    """'Onde comprar' abre as lojas; 'Já comprei' só aparece depois delas."""

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia')
        self.eu = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x', first_name='Eu')
        self.ana = Usuario.objects.create_user(email='ana@exemplo.com', username='ana', password='x',
                                               first_name='Ana', last_name='Souza')
        for usuario in (self.eu, self.ana):
            GrupoMembro.objects.create(grupo=self.grupo, usuario=usuario)
        self.eu.grupo_ativo = self.grupo
        self.eu.save()
        self.livro = Presente.objects.create(grupo=self.grupo, usuario=self.ana, descricao='Livro O Poder do Hábito',
                                             preco='44.90', url='https://www.amazon.com.br/dp/livro')
        self.client.force_login(self.eu)

    def _oferta(self, loja, preco, titulo, url='https://loja.exemplo.com/x'):
        return SugestaoCompra.objects.create(grupo=self.grupo, presente=self.livro, local_compra=loja,
                                             preco_sugerido=preco, titulo_produto=titulo, url_compra=url)

    def test_card_mostra_a_partir_de_e_quantas_lojas(self):
        self._oferta('Amazon', '39.90', 'O Poder do Hábito')
        self._oferta('Magazine Luiza', '1299.90', 'Kit Livros O Poder do Hábito + 10')
        html = self.client.get(reverse('lista_usuarios')).content.decode()
        self.assertIn('a partir de', html)
        self.assertIn('R$ 39,90', html)
        self.assertIn('2 lojas', html)
        # Preço formatado: nada de R$ 296,100000000000
        self.assertIn('R$ 1.299,90', html)
        self.assertNotRegex(html, r'R\$ \d+,\d{3,}')

    def test_janela_mostra_titulo_confere_preco_e_avisa_oferta_destoante(self):
        self._oferta('Amazon', '39.90', 'O Poder do Hábito')
        self._oferta('Zoom', '39.90', 'O Poder do Hábito')  # mesma oferta pelo comparador
        self._oferta('Magazine Luiza', '12.00', 'O Livro das Mulheres')
        self.livro.refresh_from_db()
        presente = Presente.objects.prefetch_related('sugestoes').get(pk=self.livro.pk)
        self.assertEqual(len(presente.ofertas), 2)
        self.assertEqual(presente.melhor_oferta.titulo_produto, 'O Poder do Hábito')

        html = self.client.get(reverse('presentes_usuario', args=[self.ana.pk])).content.decode()
        self.assertIn(f'id="modalOndeComprar{self.livro.pk}"', html)
        self.assertIn('O Livro das Mulheres', html)
        self.assertIn('confira se é o mesmo produto', html)
        self.assertIn('Preços conferidos em', html)
        self.assertIn('Loja escolhida por Ana', html)
        self.assertIn('Procurar preço em outras lojas', html)
        self.assertIn(f'action="{reverse("marcar_comprado", args=[self.livro.pk])}"', html)

    def _janela(self, url):
        html = self.client.get(url).content.decode()
        inicio = html.index(f'id="modalOndeComprar{self.livro.pk}"')
        return html[inicio:html.index('</dialog>', inicio)]

    def test_loja_cadastrada_pelo_dono_no_topo_da_janela(self):
        self._oferta('Amazon', '41.50', 'O Poder do Hábito - capa comum', url=self.livro.url)
        self._oferta('Magazine Luiza', '39.90', 'O Poder do Hábito')
        for url in (reverse('lista_usuarios'), reverse('presentes_usuario', args=[self.ana.pk])):
            with self.subTest(url=url):
                janela = self._janela(url)
                topo = janela.index('data-loja-do-dono')
                self.assertLess(topo, janela.index('Magazine Luiza'))
                cartao = janela[topo:janela.index('Magazine Luiza')]
                self.assertIn('Loja escolhida por Ana', cartao)
                self.assertIn('Amazon', cartao)
                self.assertIn('R$ 41,50', cartao)  # preço conferido na página do link
                self.assertIn(f'href="{self.livro.url}"', cartao)
                # A oferta do link não se repete entre as outras lojas
                self.assertEqual(janela.count(f'href="{self.livro.url}"'), 1)
                self.assertIn('Outras lojas', janela)

    def test_link_sem_preco_conferido_mostra_o_preco_de_referencia(self):
        janela = self._janela(reverse('lista_usuarios'))
        cartao = janela[janela.index('data-loja-do-dono'):]
        self.assertIn('Amazon', cartao)
        self.assertIn('R$ 44,90', cartao)
        self.assertIn('preço de referência', cartao)
        self.assertIn('Ainda não encontramos outras lojas', janela)

    def test_presente_sem_link_nao_tem_cartao_da_loja(self):
        Presente.objects.filter(pk=self.livro.pk).update(url=None)
        janela = self._janela(reverse('lista_usuarios'))
        self.assertNotIn('data-loja-do-dono', janela)
        self.assertIn('Ainda não encontramos lojas', janela)

    def test_sem_lojas_oferece_procurar_preco(self):
        html = self.client.get(reverse('lista_usuarios')).content.decode()
        self.assertIn(f'id="modalOndeComprar{self.livro.pk}"', html)
        self.assertIn('Ainda não encontramos outras lojas', html)
        self.assertIn('google.com/search?tbm=shop&amp;q=Livro%20O%20Poder%20do%20H%C3%A1bito', html)

    def test_ja_comprei_volta_para_o_mesmo_presente(self):
        url = reverse('marcar_comprado', args=[self.livro.pk])
        resposta = self.client.post(url, HTTP_REFERER='http://testserver' + reverse('lista_usuarios'))
        self.assertRedirects(resposta, reverse('lista_usuarios') + f'#presente-{self.livro.pk}',
                             fetch_redirect_response=False)
        outro = Presente.objects.create(grupo=self.grupo, usuario=self.ana, descricao='Vela', preco=10)
        resposta = self.client.post(reverse('marcar_comprado', args=[outro.pk]),
                                    HTTP_REFERER='http://testserver' + reverse('presentes_usuario', args=[self.ana.pk]))
        self.assertRedirects(resposta, reverse('presentes_usuario', args=[self.ana.pk]) + f'#presente-{outro.pk}',
                             fetch_redirect_response=False)

    def test_pagina_do_membro_compacta_e_sem_email(self):
        html = self.client.get(reverse('presentes_usuario', args=[self.ana.pk])).content.decode()
        self.assertNotIn('ana@exemplo.com', html)
        self.assertIn('Presentes de Ana', html)
        # Caixa da imagem com altura fixa: foto vertical não estica o card
        self.assertIn('class="relative h-36 sm:h-56 bg-base-200 overflow-hidden', html)

    def test_inicio_leva_direto_para_comprar(self):
        Presente.objects.create(grupo=self.grupo, usuario=self.eu, descricao='Meu', preco=10)
        html = self.client.get(reverse('dashboard')).content.decode()
        self.assertIn('Escolher um presente para comprar', html)
        self.assertIn(f'href="{reverse("lista_usuarios")}" class="btn btn-primary w-full', html)
        self.assertIn('aria-label="Navegação principal"', html)


class FormulariosNoCelularTest(TestCase):

    def test_cadastro_sem_nome_de_usuario(self):
        Usuario.objects.create_user(email='maria@outro.com', username='maria', password='x')
        dados = {'email': 'maria@exemplo.com', 'nome': '  Maria  da Silva ', 'telefone': '+55 (31) 9 9876-5432',
                 'password1': 'SenhaForte!2026', 'password2': 'SenhaForte!2026'}
        self.assertNotContains(self.client.get(reverse('registro')), 'Nome de Usuário')
        resposta = self.client.post(reverse('registro'), dados)
        self.assertEqual(resposta.status_code, 302)
        maria = Usuario.objects.get(email='maria@exemplo.com')
        self.assertEqual(maria.username, 'maria2')
        self.assertEqual((maria.first_name, maria.last_name), ('Maria', 'da Silva'))
        self.assertEqual(maria.telefone, '(31) 99876-5432')

    def test_cadastro_pede_nome_email_e_telefone(self):
        html = self.client.get(reverse('registro')).content.decode()
        self.assertIn('name="nome"', html)
        self.assertIn('name="telefone"', html)
        self.assertNotIn('name="first_name"', html)
        self.assertNotIn('name="last_name"', html)
        self.assertNotIn('Sobrenome', html)

    def test_telefone_opcional_mas_conferido_se_preenchido(self):
        base = {'nome': 'Bia', 'password1': 'SenhaForte!2026', 'password2': 'SenhaForte!2026'}
        for telefone in ('9876-5432', '(00) 99876-5432', '(31) 89876-5432', '(31) 99999-9999 99'):
            with self.subTest(telefone=telefone):
                resposta = self.client.post(reverse('registro'),
                                            {**base, 'email': 'bia@exemplo.com', 'telefone': telefone})
                self.assertEqual(resposta.status_code, 200)
                self.assertIn('telefone', resposta.context['form'].errors)
        self.assertFalse(Usuario.objects.filter(email='bia@exemplo.com').exists())
        # Só o primeiro nome também vale; telefone em branco também
        resposta = self.client.post(reverse('registro'), {**base, 'email': 'bia@exemplo.com', 'telefone': ''})
        self.assertEqual(resposta.status_code, 302)
        bia = Usuario.objects.get(email='bia@exemplo.com')
        self.assertEqual((bia.first_name, bia.last_name, bia.telefone), ('Bia', '', ''))
        self.client.logout()
        self.client.post(reverse('registro'), {**base, 'email': 'bia2@exemplo.com', 'telefone': '(31) 3333-4444'})
        self.assertEqual(Usuario.objects.get(email='bia2@exemplo.com').telefone, '(31) 3333-4444')

    def test_telefone_aceita_como_as_pessoas_digitam(self):
        from django import forms as dj_forms
        from .forms import normalizar_telefone
        for digitado, esperado in (('31998765432', '(31) 99876-5432'), ('(31) 99876-5432', '(31) 99876-5432'),
                                   ('+55 31 99876 5432', '(31) 99876-5432'), ('031 99876-5432', '(31) 99876-5432'),
                                   ('11 3333-4444', '(11) 3333-4444'), ('5511 3333 4444', '(11) 3333-4444')):
            with self.subTest(digitado=digitado):
                self.assertEqual(normalizar_telefone(digitado), esperado)
        for errado in ('', '123', '(20) 99876-5432', '(31) 9876-5432', '(31) 88765-4321', '(31) 99999-9999'):
            with self.subTest(errado=errado):
                with self.assertRaises(dj_forms.ValidationError):
                    normalizar_telefone(errado)

    def test_perfil_com_nome_em_um_campo_e_sem_usuario(self):
        eu = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x',
                                         first_name='Ana', last_name='Maria Souza', telefone='31998765432')
        self.client.force_login(eu)
        html = self.client.get(reverse('editar_perfil')).content.decode()
        self.assertIn('value="Ana Maria Souza"', html)
        self.assertIn('value="(31) 99876-5432"', html)
        self.assertNotIn('name="username"', html)
        self.assertNotIn('Sobrenome', html)
        resposta = self.client.post(reverse('editar_perfil'),
                                    {'nome': 'Ana Souza', 'email': 'eu@exemplo.com', 'telefone': '123'})
        self.assertIn('telefone', resposta.context['form'].errors)
        self.client.post(reverse('editar_perfil'), {'nome': 'Ana Souza', 'email': 'eu@exemplo.com', 'telefone': ''})
        eu.refresh_from_db()
        self.assertEqual(eu.telefone, '')
        self.client.post(reverse('editar_perfil'),
                         {'nome': 'Ana Souza', 'email': 'eu@exemplo.com', 'telefone': '31 3333 4444'})
        eu.refresh_from_db()
        self.assertEqual((eu.first_name, eu.last_name, eu.telefone, eu.username), ('Ana', 'Souza', '(31) 3333-4444', 'eu'))

    def test_preco_aceita_virgula(self):
        from .forms import PresenteForm
        for digitado, esperado in (('59,90', '59.90'), ('R$ 1.299,90', '1299.90'), ('49.9', '49.90')):
            with self.subTest(digitado=digitado):
                form = PresenteForm(data={'descricao': 'Livro', 'preco': digitado})
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(str(form.cleaned_data['preco'].quantize(__import__('decimal').Decimal('0.01'))), esperado)
        html = str(PresenteForm()['preco'])
        self.assertIn('inputmode="decimal"', html)

    def test_campos_com_preenchimento_automatico(self):
        login = self.client.get(reverse('login')).content.decode()
        self.assertIn('autocomplete="email"', login)
        self.assertIn('autocomplete="current-password"', login)
        cadastro = self.client.get(reverse('registro')).content.decode()
        for valor in ('name', 'tel', 'new-password'):
            self.assertIn(f'autocomplete="{valor}"', cadastro)

    def test_formato_em_reais(self):
        from .templatetags.preco_tags import reais
        self.assertEqual(reais(296.1), 'R$ 296,10')
        self.assertEqual(reais('1299.9'), 'R$ 1.299,90')
        self.assertEqual(reais(None), '')


class CadastroDePresenteTest(TestCase):

    def setUp(self):
        self.grupo = Grupo.objects.create(nome='Familia')
        self.eu = Usuario.objects.create_user(email='eu@exemplo.com', username='eu', password='x', first_name='Eu')
        GrupoMembro.objects.create(grupo=self.grupo, usuario=self.eu)
        self.eu.grupo_ativo = self.grupo
        self.eu.save()
        self.client.force_login(self.eu)
        mock.patch('threading.Thread').start()
        self.addCleanup(mock.patch.stopall)

    def test_link_e_campos_na_mesma_tela(self):
        html = self.client.get(reverse('adicionar_presente')).content.decode()
        self.assertIn('Auto-Preenchimento Inteligente', html)
        self.assertIn('id="btn-buscar-info"', html)
        self.assertIn('name="descricao"', html)
        self.assertIn('name="preco"', html)
        self.assertNotIn('etapa-conferir', html)
        self.assertNotIn('Etapa 1 de 2', html)
        # Avisos na tela em vez de alert('...')
        self.assertNotRegex(html, r"\balert\(['\"]")

    def test_erro_de_validacao_volta_para_a_mesma_tela(self):
        resposta = self.client.post(reverse('adicionar_presente'), {'descricao': 'Livro'})
        self.assertEqual(resposta.status_code, 200)
        html = resposta.content.decode()
        self.assertIn('name="preco"', html)
        self.assertNotIn('etapa-conferir', html)

    def test_salvar_e_adicionar_outro(self):
        resposta = self.client.post(reverse('adicionar_presente'),
                                    {'descricao': 'Livro', 'preco': '39,90', 'depois': 'outro'})
        self.assertRedirects(resposta, reverse('adicionar_presente'), fetch_redirect_response=False)
        resposta = self.client.post(reverse('adicionar_presente'), {'descricao': 'Bola', 'preco': '10'})
        self.assertRedirects(resposta, reverse('meus_presentes'), fetch_redirect_response=False)

    def test_lista_atual_vai_para_o_aviso_de_repetido(self):
        Presente.objects.create(grupo=self.grupo, usuario=self.eu, descricao='Livro Azul',
                                url='https://loja.com.br/livro', preco=10)
        html = self.client.get(reverse('adicionar_presente')).content.decode()
        self.assertIn('id="meus-presentes-atuais"', html)
        self.assertIn('"descricao": "livro azul"', html)
        self.assertIn('https://loja.com.br/livro', html)


class AppInstaladoTest(TestCase):
    """O service worker fica na raiz para controlar as páginas, sem guardar dados logados."""

    def test_service_worker_servido_na_raiz(self):
        resposta = self.client.get('/serviceworker.js')
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta['Content-Type'], 'application/javascript')
        conteudo = resposta.content.decode()
        self.assertIn("PAGINA_OFFLINE = '/offline/'", conteudo)
        self.assertIn('LIMPAR_CACHE', conteudo)
        # Páginas sempre da rede: nada de cache.put para navegação
        self.assertNotIn("cache.put(request, responseToCache)", conteudo)

    def test_registro_usa_o_escopo_da_raiz(self):
        html = self.client.get(reverse('login')).content.decode()
        self.assertIn("register('/serviceworker.js', { scope: '/' })", html)

    def test_pagina_offline_sem_nada_externo(self):
        resposta = self.client.get('/offline/')
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, 'Você está sem conexão')
        self.assertNotContains(resposta, 'cdn.tailwindcss.com')
        self.assertNotContains(resposta, 'fonts.googleapis.com')


class ConviteDesativadoTest(TestCase):

    def test_convite_de_grupo_desativado_para_visitante(self):
        grupo = Grupo.objects.create(nome='Antigo', ativo=False)
        resposta = self.client.get(reverse('convite_grupo', args=[grupo.codigo_convite]))
        self.assertContains(resposta, 'Este convite não está mais ativo')
        self.assertNotContains(resposta, 'Criar minha conta')

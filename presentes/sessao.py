"""
Login que continua valendo enquanto a pessoa usa o app.

A sessão fica no banco (Supabase), então não se perde quando o Render
dorme, reinicia ou publica uma versão nova. Quem marcou "Lembrar-me" tem a
validade renovada uma vez por dia de uso: só sai depois de SESSAO_DIAS sem
abrir o app.
"""
from django.utils import timezone

CHAVE_RENOVACAO = '_sessao_renovada_em'


class RenovarSessaoMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        usuario = getattr(request, 'user', None)
        sessao = getattr(request, 'session', None)
        if (usuario is not None and usuario.is_authenticated and sessao is not None
                and not sessao.get_expire_at_browser_close()):
            hoje = timezone.localdate().isoformat()
            if sessao.get(CHAVE_RENOVACAO) != hoje:
                # Alterar a sessão faz o SessionMiddleware regravar e reenviar o cookie com a validade nova
                sessao[CHAVE_RENOVACAO] = hoje
        return response

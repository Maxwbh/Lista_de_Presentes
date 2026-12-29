<div align="center">

# 🎁 Lista de Presentes

### Presentear ficou mais fácil. A surpresa continua.

Crie a sua lista de desejos, compartilhe com a família e os amigos e veja quais presentes ainda estão disponíveis.
Cole o link de uma loja, acompanhe o preço e ajude o grupo a evitar compras repetidas, sem estragar a surpresa de quem vai ganhar.

[![Experimentar agora](https://img.shields.io/badge/Experimentar%20agora-0B7A55?style=for-the-badge&logo=googlechrome&logoColor=white)](https://lista-presentes-im4b.onrender.com)
[![Manual do usuário](https://img.shields.io/badge/Manual%20do%20usu%C3%A1rio-1D4ED8?style=for-the-badge&logo=readthedocs&logoColor=white)](docs/USUARIO.md)
[![Instalação](https://img.shields.io/badge/Instala%C3%A7%C3%A3o-5F6C88?style=for-the-badge&logo=python&logoColor=white)](docs/development/INSTALACAO.md)

[![Testes](https://github.com/Maxwbh/Lista_de_Presentes/actions/workflows/tests.yml/badge.svg)](https://github.com/Maxwbh/Lista_de_Presentes/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-0D1B4B.svg)](https://www.python.org/)
[![Django](https://img.shields.io/badge/django-5.2_LTS-0891B2.svg)](https://www.djangoproject.com/)
[![PWA](https://img.shields.io/badge/PWA-instal%C3%A1vel-06B6D4.svg)](#-instale-no-celular)
[![Licença MIT](https://img.shields.io/badge/licen%C3%A7a-MIT-5F6C88.svg)](LICENSE)

**No celular e no computador · Instalável como aplicativo · Código aberto**

<table>
  <tr>
    <th>Minha lista</th>
    <th>Adicionar presente</th>
    <th>Presentes do grupo</th>
  </tr>
  <tr>
    <td><img src="docs/images/manual/03-minha-lista.webp" alt="Minha lista de presentes no celular" width="240"></td>
    <td><img src="docs/images/manual/02-adicionar-presente.webp" alt="Adicionar presente colando o link, no celular" width="240"></td>
    <td><img src="docs/images/manual/04-ver-presentes.webp" alt="Presentes do grupo, por pessoa, no celular" width="240"></td>
  </tr>
  <tr>
    <td align="center"><sub>Organize os seus desejos</sub></td>
    <td align="center"><sub>Cadastre pelo link da loja</sub></td>
    <td align="center"><sub>Escolha o que presentear</sub></td>
  </tr>
</table>

<img src="docs/images/ver-presentes.png" alt="Presentes do grupo no computador" width="820">

<sub>Telas com produtos, preços e fotos reais da KaBuM! (consultados em 28/12/2026). Pessoas e grupo de exemplo.</sub>

</div>

---

## 🚀 Como funciona

| 1. Crie o seu grupo | 2. Monte a sua lista | 3. Escolha e presenteie |
|---|---|---|
| Convide a família e os amigos pelo WhatsApp ou por um link. | Adicione produtos das suas lojas favoritas colando o link. | Veja os desejos de cada pessoa, compre na loja e marque como comprado. |

Guia completo para quem vai usar: **[Manual do usuário](docs/USUARIO.md)**.

---

## 💡 Por que usar

- **Evite presentes repetidos.** Veja o que ainda está disponível e marque o que comprou, para o grupo saber o que já foi.
- **Preserve a surpresa.** Você é avisado quando um presente da sua lista é comprado, mas não fica sabendo quem comprou.
- **Economize tempo.** Cole o link do produto e a descrição, o preço e a foto são buscados automaticamente. Se a loja não permitir a leitura, complete os dados à mão.
- **Acompanhe os preços.** Veja o histórico de cada presente e saiba quando ele está mais barato.
- **Um grupo para cada ocasião.** Cada grupo tem as suas listas e o seu link de convite.

---

## 🎉 Para todas as ocasiões

| Ocasião | Como usar |
|---|---|
| Natal | Organizar os presentes da família |
| Aniversários | Compartilhar sugestões do aniversariante |
| Casamentos | Reunir em um grupo a lista dos noivos e os convidados |
| Chá de bebê | Listar os itens que os pais precisam |
| Chá de casa nova | Compartilhar o que falta na casa nova |
| Confraternizações | Trocar listas entre amigos e colegas |

---

## ✨ Funcionalidades

### Lista de presentes
- Preenchimento automático pelo link do produto: descrição, preço e foto
- Botão **Colar** e busca automática ao colar o link
- Leitura específica para **Amazon** (inclusive links `amzn.to`), **Mercado Livre** (API oficial), **KaBuM!** e **Decathlon**
- Outras lojas: leitura pelas meta tags e pelos dados estruturados da página (schema.org), com preço em reais mesmo em sites que mostram dólar
- Foto por upload, por link ou colando com Ctrl+V

### Preços
- Histórico e gráfico da evolução do preço de cada presente
- Indicador de "temperatura" do preço (caiu, estável, subiu)
- Pesquisa semanal automática de preços
- Sugestões de onde comprar mais barato, com busca por IA

### Grupos
- Vários grupos por pessoa, com troca rápida no topo da tela
- Convite por link exclusivo ou WhatsApp
- Dados isolados por grupo
- Gerenciamento de participantes

### Avisos
- Notificações no site e push no celular
- E-mail de boas-vindas, de recuperação de senha e de "um presente seu foi comprado"

### Conta
- Login com e-mail ou com Google, Facebook, LinkedIn e Apple
- Temas claros e escuros

<p align="center">
  <img src="docs/images/sugestoes.png" alt="Evolução do preço e sugestões de onde comprar" width="820">
</p>

> **Funções que dependem de configuração no servidor.** O cadastro, as listas e as compras funcionam sem nada extra. Já estas precisam de chaves ou serviços configurados:
> login social (credenciais de cada provedor), sugestões por IA (chave de um serviço de IA, como o Gemini), e-mails (Brevo ou SMTP; sem eles, vão para o log),
> notificações push (chaves VAPID e permissão no aparelho) e pesquisa semanal de preços (workflow agendado com `CRON_TOKEN`).
> Veja a seção "Variáveis de ambiente" do [guia de instalação](docs/development/INSTALACAO.md).

---

## 📱 Instale no celular

A Lista de Presentes é um **PWA**: abra o [site](https://lista-presentes-im4b.onrender.com) no navegador e use **Adicionar à tela inicial** (Android e iOS) ou **Instalar** (Chrome e Edge no computador).

- **Compartilhar para a lista:** no Android, com o app instalado, compartilhe um produto do app da loja direto para a Lista de Presentes.
- **Notificações push:** em **Notificações** (ou **Editar perfil**), toque em **Ativar** no cartão **Notificações neste aparelho**. No iPhone, instale o app na tela de início antes.

---

## 🛠️ Tecnologias

Python 3.11+ · Django 5.2 LTS · PostgreSQL (Supabase) · Tailwind CSS + daisyUI · Render · GitHub Actions

---

## 💻 Rodando localmente

```bash
git clone https://github.com/Maxwbh/Lista_de_Presentes.git
cd Lista_de_Presentes

python -m venv venv
source venv/bin/activate

pip install -r requirements.txt

mkdir -p data
export USE_SQLITE=True

python manage.py migrate
python manage.py populate_test_data
python manage.py runserver
```

<details>
<summary><strong>Windows (PowerShell)</strong></summary>

```powershell
git clone https://github.com/Maxwbh/Lista_de_Presentes.git
cd Lista_de_Presentes

python -m venv venv
.\venv\Scripts\Activate.ps1

pip install -r requirements.txt

New-Item -ItemType Directory -Force data | Out-Null
$env:USE_SQLITE = "True"

python manage.py migrate
python manage.py populate_test_data
python manage.py runserver
```

</details>

### Dados de demonstração

O `populate_test_data` cria um grupo com pessoas, presentes, preços e compras de exemplo.

| Campo | Valor |
|---|---|
| Endereço | http://127.0.0.1:8000 |
| E-mail | `joao.silva1@example.com` |
| Senha | `senha123` |

Os outros usuários seguem o mesmo padrão (`maria.santos2@example.com`, `pedro.oliveira3@example.com`…), todos com a senha `senha123`.

> Dados fictícios, só para o ambiente local de desenvolvimento.

Para PostgreSQL, Docker, deploy no Render, variáveis de ambiente e solução de problemas, veja o **[guia de instalação](docs/development/INSTALACAO.md)**.

---

## 🧪 Testes

```bash
python manage.py test presentes
```

O GitHub Actions roda os testes (Python 3.11 e 3.12), o lint e a verificação de segurança nos pushes e pull requests para as branches `main` e `master`.

---

## 📚 Documentação

**Para quem usa**

- [Manual do usuário](docs/USUARIO.md): como usar o app e perguntas frequentes
- [Grupos e participantes](docs/features/SETUP_GRUPOS.md)
- [Temas e cores](docs/features/TEMAS.md)

**Para quem desenvolve**

- [Instalação, deploy, testes e manutenção](docs/development/INSTALACAO.md)
- [Arquitetura, modelos e endpoints internos](docs/development/ARQUITETURA.md)
- [Versionamento](docs/development/VERSIONAMENTO.md)
- [Como contribuir](docs/development/CONTRIBUTING.md)
- [Histórico de mudanças](CHANGELOG.md)

<details>
<summary><strong>Infraestrutura e integrações</strong></summary>

- [Docker](docs/deployment/DOCKER.md)
- [Deploy no Render](docs/deployment/RENDER.md)
- [Banco de dados (Supabase)](docs/database/SUPABASE.md)
- [Login social](docs/features/SOCIAL_LOGIN_CONFIG.md)
- [Keep-alive no Render Free](docs/features/KEEP_ALIVE.md)
- [Logs de leitura dos sites e issues automáticas](docs/features/SCRAPING_LOGS.md)

</details>

<details>
<summary><strong>Marca e licença</strong></summary>

- [Licença MIT](LICENSE)
- [Uso da marca M&S no projeto](docs/development/MARCA.md)
- [Código de conduta](CODE_OF_CONDUCT.md)

</details>

---

## 🤝 Contribuindo

Sugestões, problemas e pull requests são bem-vindos.

- Encontrou um erro ou um site que não é lido direito? Abra uma [issue](https://github.com/Maxwbh/Lista_de_Presentes/issues).
- Quer contribuir com código? Veja o [guia de contribuição](docs/development/CONTRIBUTING.md) e o [código de conduta](CODE_OF_CONDUCT.md).

---

## 👥 Autor

**Maxwell Oliveira** ([@Maxwbh](https://github.com/Maxwbh/))

- E-mail: [maxwbh@gmail.com](mailto:maxwbh@gmail.com)
- GitHub: [github.com/Maxwbh](https://github.com/Maxwbh/)
- LinkedIn: [linkedin.com/in/maxwbh](https://www.linkedin.com/in/maxwbh/)

---

## 📄 Licença

Distribuído sob a licença MIT. Veja o arquivo [LICENSE](LICENSE).

A licença vale para o código. O nome e a marca da M&S do Brasil não estão
incluídos nela — veja [MARCA.md](docs/development/MARCA.md).

<div align="center">

**Gostou? Deixe uma ⭐ no repositório e compartilhe com a sua família!**

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/marca/ms-assinatura-horizontal-fundo-escuro-256.png">
  <img src="docs/images/marca/ms-assinatura-horizontal-fundo-claro-256.png" alt="M&S do Brasil" width="150">
</picture>

um projeto **M&S do Brasil** · [msbrasil.inf.br](https://msbrasil.inf.br)

</div>

# Instruções para o Claude Code

## Commits e PRs

As regras de autoria e de atribuição são aplicadas por configuração e pelo CI,
não por este arquivo:

- `.claude/settings.json`: identidade do Git (`GIT_AUTHOR_*`/`GIT_COMMITTER_*`)
  e atribuição automática desligada.
- `.github/workflows/guarda-commits.yml`: o PR falha se algum commit tiver
  autor ou committer fora da lista permitida, ou se commits, título ou corpo
  do PR tiverem referência a IA.
- `.github/workflows/guarda-comentarios.yml`: avisa quando um comentário no
  PR tem referência a IA.

## Issues

- Não fechar issues sem desenvolvimento feito. Fechar uma issue só quando o
  PR que a resolve for para a main ou quando for pedido explicitamente
  ("Fechar issues x").

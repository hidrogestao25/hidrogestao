# Pagamentos durante a carga histórica

Durante a inclusão de dados e arquivos antigos, Financeiro e Suprimento podem registrar pagamentos sem aprovação operacional e sem aprovação da Diretoria. As configurações `FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL` e `FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA` têm valor padrão `0` durante essa fase.

A dispensa não altera os estados de aprovação nem atribui decisões aos líderes ou à Diretoria. Permanecem as validações de vínculo entre NF, BM, Evento/OS e contrato, saldo, cancelamento, autoria, histórico e idempotência. Pagamentos parciais seguem os mesmos critérios. Um lançamento liberado temporariamente para pagamento pode conservar aprovação pendente ou reprovada no histórico; liberação para registro não equivale a uma decisão de aprovação.

Nos BMs reprogramados, com as duas configurações em `0`, o registro do pagamento dispensa também as decisões de renovação do ciclo atual. Os pagamentos continuam vinculados ao ciclo, com controle do saldo e impedimento de divergências financeiras. Se apenas a regra operacional for restabelecida, volta a ser exigida a renovação válida do Líder; se a regra da Diretoria for restabelecida, o ciclo volta a exigir as decisões de renovação antes da liquidação.

A exceção atende ao formulário de NF, à edição de NF sem pagamentos anteriores, aos movimentos de pagamento e ao Admin, com proteção equivalente no SQLite. O painel usa a mesma política para disponibilizar as ações. Os estados operacionais reais continuam visíveis.

## Ativação

A migration `0131_politica_operacional_pagamentos` adapta a exigência operacional em cinco gatilhos existentes; a `0132_politica_diretoria_pagamentos` torna configurável a exigência da Diretoria em três deles. Não há reescrita de registros. As configurações são internas do servidor e não podem ser alteradas por campos enviados pelo navegador.

## Restabelecimento da regra

Defina no ambiente ou no `.env`:

```dotenv
FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=1
FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=1
```

Reinicie os processos Django para carregar o ambiente atualizado. Não é necessário reverter as migrations. A partir disso, os novos pagamentos voltam a exigir aprovação operacional válida e autorização da Diretoria, inclusive as aprovações de liderança dos BMs compartilhados e as decisões do ciclo atual. Os pagamentos históricos permanecem registrados. Cada configuração também pode ser restabelecida separadamente.

## Validação

`gestao_contratos/test_carga_historica_pagamentos.py` verifica a exceção nos dois perfis e nas duas origens, pagamentos parciais, cadastro/edição da NF com arquivos, BMs compartilhados, painéis, limites fiscais, reprogramação, restabelecimento independente das exigências e reversibilidade do DDL. As regressões existentes em `BaseUserTestCase` exercitam explicitamente a política definitiva; os testes da carga histórica exercitam as configurações temporárias, com e sem exigência da Diretoria.

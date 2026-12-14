# Pagamentos durante a carga histórica

Durante a inclusão de dados e arquivos antigos, Financeiro e Suprimento podem registrar pagamentos sem aprovação operacional e sem aprovação da Diretoria. As configurações `FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL`, `FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA` e `FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO` têm valor padrão `0` durante essa fase.

A configuração `FINANCEIRO_PERMITIR_REPROGRAMACAO_ANTECIPADA` tem valor padrão `1`: Financeiro e Suprimento podem reprogramar um BM antes ou no dia de seu pagamento, mesmo com autorização da Diretoria pendente ou aprovada. Também atende BMs reprovados, sem pagamento ou pagos parcialmente. A ação continua explícita pelo usuário; consultar a página ou executar a rotina sem operador não antecipa automaticamente os BMs sem reprovação.

A dispensa não altera os estados de aprovação nem atribui decisões aos líderes ou à Diretoria. Permanecem as validações de vínculo entre NF, BM, Evento/OS e contrato, saldo, cancelamento, autoria, histórico e idempotência. Pagamentos parciais seguem os mesmos critérios. Um lançamento liberado temporariamente para pagamento pode conservar aprovação pendente ou reprovada no histórico; liberação para registro não equivale a uma decisão de aprovação.

Com `FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=0`, reprogramar o BM altera a programação financeira e preserva as aprovações existentes, sem abrir novas pendências de aprovação. São exibidas as últimas decisões reais dos ciclos anteriores ou, na ausência delas, os estados originais do BM. Decisões não são copiadas, inventadas ou apagadas. Os BMs que já estavam reprogramados também usam essa apresentação enquanto a configuração estiver desativada, sem reescrever seu histórico.

Aprovações originais que já estavam pendentes continuam pendentes; a Diretoria pode concluir sua primeira decisão original. Revisões expressas mantêm suas etapas próprias. Os pagamentos continuam vinculados ao ciclo, com controle do saldo e impedimento de divergências financeiras. Restabelecer somente as exigências de aprovação mantém válidas as aprovações preservadas; para exigir uma nova rodada por reprogramação, restabeleça também a configuração de renovação.

A exceção atende ao formulário de NF, à edição de NF sem pagamentos anteriores, aos movimentos de pagamento e ao Admin, com proteção equivalente no SQLite. O painel usa a mesma política para disponibilizar as ações. Os estados operacionais reais continuam visíveis.

## Ativação

A migration `0131_politica_operacional_pagamentos` adapta a exigência operacional em cinco gatilhos existentes; a `0132_politica_diretoria_pagamentos` torna configurável a exigência da Diretoria em três deles. Não há reescrita de registros. As configurações são internas do servidor e não podem ser alteradas por campos enviados pelo navegador.

## Restabelecimento da regra

Defina no ambiente ou no `.env`:

```dotenv
FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=1
FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=1
FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=1
FINANCEIRO_PERMITIR_REPROGRAMACAO_ANTECIPADA=0
```

Reinicie os processos Django para carregar o ambiente atualizado. Não é necessário reverter as migrations. Com as três configurações em `1`, os novos pagamentos voltam a exigir aprovação operacional válida, autorização da Diretoria e renovação das decisões no ciclo reprogramado. Os pagamentos e as decisões históricas permanecem registrados. Cada configuração também pode ser restabelecida separadamente. A configuração de renovação atua nos ciclos reprogramados existentes e novos; não modifica os registros persistidos.

Com `FINANCEIRO_PERMITIR_REPROGRAMACAO_ANTECIPADA=0`, a reprogramação antes ou no dia do pagamento volta a exigir reprovação da Diretoria. A exceção de reprovação é preservada. A configuração é verificada tanto pelo serviço quanto pela validação do SQLite, sem necessidade de uma nova migration.

## Alteração de decisões e reprogramação após reprovação

A Diretoria pode alterar uma aprovação para reprovação e uma reprovação para aprovação, usando os mesmos controles da previsão e dos detalhes do BM. A justificativa continua obrigatória para reprovar e opcional para aprovar. Cada operação recarrega a página; formulários e tokens antigos não podem sobrescrever decisões mais recentes.

As mudanças do BM original são auditadas com estado anterior e posterior. Nos ciclos, cada alteração é acrescentada em `RevisaoDiretoriaCicloBM`, sem apagar a decisão inicial ou as alterações anteriores. A migration `0133_revisoes_diretoria_bm` cria essa estrutura e os gatilhos de autoria, validação e imutabilidade. Alterar a decisão não desfaz pagamentos já realizados.

Uma reprovação da Diretoria permite ao Financeiro e ao Suprimento reprogramar o saldo para a próxima data do calendário, inclusive antes de vencer a programação reprovada. Durante a liberação temporária, a antecipação também é permitida sem reprovação. A nova data será a próxima data válida do calendário posterior à programação atual, respeitando a data de hoje e os prazos de NF já acordados. Permanecem os controles de vínculo, saldo, calendário e aprovação operacional quando exigida. Uma reprovação da liderança continua exigindo revisão expressa. BMs integralmente pagos não podem ser reprogramados; a operação preserva NFs e movimentos de caixa e transporta somente o saldo pendente.

O motivo da última reprogramação também aparece na coluna **Medição e recebimento**, na previsão e nos detalhes do Evento/OS, e na mesma coluna do Excel. O motivo é exibido a partir do histórico, sem substituir os dois textos preenchidos pelo Financeiro.

## Avisos de reprovação e card do Financeiro

Cada reprovação confirmada da Diretoria, no BM original, no ciclo ou em alteração posterior, agenda um único e-mail após o commit. São destinatários os usuários ativos de Financeiro/Suprimento e o Líder competente da origem financeira do BM, com e-mail cadastrado. O vínculo da OS/projeto é respeitado; endereços repetidos são deduplicados. O aviso informa BM, fornecedor, contrato, projeto, origem, valor, autor da decisão, justificativa e link dos detalhes. Rollbacks e solicitações com token antigo não enviam aviso. A entrega usa a configuração SMTP do ambiente.

A Home do Financeiro e o Painel do Financeiro possuem o card **BMs com pagamento reprovado pela Diretoria**, com quantidade, prévia de até cinco BMs, justificativa, links e lista completa paginada. A pendência considera todo o histórico, respeitando filtros de fornecedor/contrato, independentemente da dispensa temporária de aprovação para pagamento.

O BM sai do card ao ser reprogramado ou aprovado novamente, sem apagar a reprovação original. Uma nova reprovação posterior à reprogramação recoloca o BM no card. Revisão expressa sem reprogramar não elimina a pendência. Não há alteração de pagamentos ou decisões para controlar a exibição.

## Período da previsão de pagamentos dos BMs

O filtro padrão **Data de pagamento do BM** seleciona pela programação vigente: a data do último ciclo de reprogramação/revisão, quando houver, ou a data de pagamento cadastrada no BM. Um ciclo inicial antigo não substitui a data atual do BM. As datas das aprovações e a previsão do Evento/OS não definem esse recorte. A ordenação do filtro padrão segue a mesma data vigente.

As aprovações continuam visíveis e não são modificadas pela consulta. O Excel usa a mesma seleção; o ZIP usa o mesmo período e mantém sua restrição a BMs operacionalmente aprovados. O filtro alternativo **Período de Medição** conserva seu critério. A coluna de referência do BM mantém a data original; a programação vigente é exibida no quadro de aprovações e programação. O planejamento por Evento/OS continua sendo um relatório separado.

A pesquisa da tabela permite combinar **Fornecedor** e **Aprovação do pagamento** (Todos, Sem aprovação de pagamento, Pagamento reprovado ou Pagamento aprovado). O fornecedor é o da origem financeira do BM, inclusive em compartilhamentos entre contratos. As opções respeitam os BMs do período e o acesso do usuário. A situação segue a decisão vigente da Diretoria, com as mesmas regras de preservação dos ciclos; a dispensa temporária de aprovação não transforma pendências em aprovações.

Os totais dos BMs e o Excel seguem a pesquisa; o ZIP aplica também sua exigência de aprovação operacional. Os filtros são mantidos ao trocar datas ou o critério de período. A pesquisa continua disponível quando não há resultado. Valores inválidos não ampliam os resultados nem as exportações. O planejamento por Evento/OS e os gráficos gerais mantêm seus próprios recortes.

## Testes da política e da previsão

`gestao_contratos/test_carga_historica_pagamentos.py` verifica a dispensa das aprovações para pagamentos. `gestao_contratos/test_reprogramacao_aprovacoes_preservadas.py` verifica a preservação dos estados originais, decisões de ciclos anteriores, justificativas, telas, Excel, primeira decisão original, revisões expressas e restabelecimento da renovação. As regressões existentes em `BaseUserTestCase` exercitam explicitamente a política definitiva; os testes específicos exercitam as configurações temporárias.
`gestao_contratos/test_decisao_pagamento_flexivel.py` verifica alterações sucessivas da Diretoria, histórico imutável, reprogramação de reprovações antes do vencimento, perfis autorizados, preservação do caixa e motivo na coluna e no Excel.
`gestao_contratos/test_avisos_reprovacao.py` verifica destinatários, líder de Evento/OS, deduplicação, perfis inativos, rollback, alterações de ciclos, cards, paginação e retirada/reinclusão após reprogramação e nova decisão.
`gestao_contratos/test_reprogramacao_antecipada.py` verifica os dois perfis em Evento/OS e nos três estados da Diretoria, reprogramação no dia do pagamento, destino posterior, pagamentos parciais, prazos de NF, bloqueios financeiros, acesso, rotina sem operador e restabelecimento da restrição no serviço e no SQLite.
`gestao_contratos/test_previsao_data_pagamento.py` verifica seleção por data do BM, limites inclusivos, independência das aprovações e do Evento/OS, preservação do filtro do ZIP, prioridade do ciclo vigente, ciclos iniciais históricos, tela, Excel, totais e escopo de acesso.
`gestao_contratos/test_filtros_bms_previsao.py` verifica os dois filtros isolados e combinados nos três perfis, fornecedor financeiro compartilhado, acesso às opções, consulta sem resultado, parâmetros inválidos, totais, Excel, ZIP e decisões vigentes de ciclos estritos e preservados.

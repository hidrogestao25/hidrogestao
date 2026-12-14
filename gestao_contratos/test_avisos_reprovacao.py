"""Destinatários e atomicidade dos avisos; pendências removidas ao reprogramar."""
from datetime import date
from unittest.mock import patch

from django.core import mail
from django.db import transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from . import bm_cycles as cycles, bm_payment_views as payment, models as m
from . import test_bm_cycles as fixtures
from .tests import BaseUserTestCase


class AvisosReprovacaoTests(BaseUserTestCase):
    setUp = fixtures.CiclosBMTests.setUp
    bm = fixtures.CiclosBMTests.bm
    nf = fixtures.CiclosBMTests.nf
    approved = fixtures.CiclosBMTests.approved
    assign = fixtures.CiclosBMTests.assign
    process = fixtures.CiclosBMTests.process
    head = fixtures.CiclosBMTests.head
    approve = fixtures.CiclosBMTests.approve

    def post(self, bm, action='reprovar_pagamento', reason='NF precisa de correção', token=None):
        self.client.force_login(self.director)
        current = payment.payment_info(m.BM.objects.get(pk=bm.pk), self.director)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse('acao_pagamento_bm_previsao', args=[bm.pk]),
                {'acao': action, 'justificativa': reason, 'token': token or current['token']})

    def emails(self):
        return [item for item in mail.outbox if 'pagamento de bm reprovado' in item.subject.lower()]

    def expected(self):
        return {self.finance.email.lower(), self.supply.email.lower(), self.manager.email.lower()}

    def counts(self):
        self.client.force_login(self.finance)
        return self.client.get(reverse('home')).context['financial_home_counts']['reprovados']

    def test_reprovacao_original_avisa_financeiro_suprimento_e_lider_evento_os(self):
        for os in (False, True):
            bm = self.bm(os=os, operational='aprovado'); self.assign(bm)
            before = len(self.emails())
            self.assertEqual(self.post(bm).status_code, 200)
            messages = self.emails()
            self.assertEqual(len(messages), before + 1)
            self.assertEqual({email.lower() for email in messages[-1].to}, self.expected())
            self.assertIn('NF precisa de correção', messages[-1].body)
            self.assertIn(reverse('detalhe_bm_financeiro', args=[bm.pk]), messages[-1].body)
            self.assertIn(bm.contrato_financeiro.num_contrato, messages[-1].body)

    def test_reprovacao_do_ciclo_e_nova_reprovacao_enviam_um_aviso_cada(self):
        bm = self.approved(); self.assign(bm); self.process(bm)
        cycles.decide(self.head(bm).pk, self.manager, 'gerencia', True)
        self.assertEqual(self.post(bm).status_code, 200)
        self.assertEqual(len(self.emails()), 1)
        self.assertEqual(self.post(bm, 'aprovar_pagamento', 'Conferido').status_code, 200)
        self.assertEqual(len(self.emails()), 1)
        self.assertEqual(self.post(bm, reason='Outro ajuste').status_code, 200)
        self.assertEqual(len(self.emails()), 2)
        for message in self.emails():
            self.assertEqual({email.lower() for email in message.to}, self.expected())
            self.assertIn('Ciclo financeiro:', message.body)

    @override_settings(FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=False,
                       FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=False, FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=False)
    def test_modo_temporario_tambem_envia_aviso(self):
        bm = self.approved(); self.assign(bm); self.process(bm)
        self.assertEqual(self.post(bm).status_code, 200)
        self.assertEqual(len(self.emails()), 1)
        self.assertEqual({email.lower() for email in self.emails()[0].to}, self.expected())

    def test_deduplica_enderecos_e_ignora_inativos_e_sem_email(self):
        self.finance.email = 'compartilhado@example.com'; self.finance.save()
        self.supply.email = 'COMPARTILHADO@example.com'; self.supply.save()
        self.manager.email = ' compartilhado@example.com '; self.manager.save()
        inactive = self.create_user('aviso_inativo', 'financeiro', email='inativo@example.com')
        inactive.is_active = False; inactive.save()
        self.create_user('aviso_sem_email', 'suprimento', email='')
        bm = self.bm(operational='aprovado'); self.assign(bm)
        self.assertEqual(self.post(bm).status_code, 200)
        self.assertEqual(len(self.emails()), 1)
        self.assertEqual([email.lower() for email in self.emails()[0].to], ['compartilhado@example.com'])
        external = self.create_user('aviso_fornecedor', 'fornecedor', email='fornecedor@example.com')
        contract = self.contracts[0]
        contract.lider_contrato = external; contract.save()
        another = self.bm(operational='aprovado')
        self.assertEqual(self.post(another).status_code, 200)
        self.assertNotIn(external.email, self.emails()[-1].to)

    def test_sem_justificativa_ou_token_antigo_nao_envia_aviso(self):
        bm = self.bm(operational='aprovado'); self.assign(bm)
        self.assertEqual(self.post(bm, reason='').status_code, 400)
        token = payment.payment_info(bm, self.director)['token']
        self.assertEqual(self.post(bm, token=token).status_code, 200)
        self.assertEqual(self.post(bm, token=token).status_code, 409)
        self.assertEqual(len(self.emails()), 1)

    def test_rollback_nao_envia_aviso_nem_persiste_decisao(self):
        bm = self.approved(); self.assign(bm); self.process(bm)
        cycles.decide(self.head(bm).pk, self.manager, 'gerencia', True)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    cycles.decide(self.head(bm).pk, self.director, 'diretoria', False, 'Não deve enviar')
                    raise RuntimeError('Rollback sintético')
        self.assertEqual(callbacks, [])
        self.assertEqual(self.emails(), [])
        self.assertFalse(self.head(bm).decisoes.filter(etapa='diretoria').exists())

    def test_cobertura_de_gerente_ausente_nao_desvia_aviso_da_diretoria(self):
        self.manager.gerente_contrato_ausente = True; self.manager.save()
        bm = self.bm(); self.assign(bm)
        self.assertEqual(self.post(bm).status_code, 200)
        self.assertEqual(len(self.emails()), 1)
        self.assertEqual({email.lower() for email in self.emails()[0].to}, self.expected())

    def test_card_home_painel_e_lista_completa_mostram_reprovacao_e_justificativa(self):
        bm = self.bm(operational='aprovado'); self.assign(bm); self.post(bm, reason='<script>alert(1)</script> Corrigir NF')
        self.assertEqual(self.counts(), 1)
        home = self.client.get(reverse('home'))
        card = next(card for card in home.context['financial_home_cards'] if card['key'] == 'reprovados')
        self.assertContains(home, 'BMs com pagamento reprovado pela Diretoria')
        self.assertContains(home, '&lt;script&gt;alert(1)&lt;/script&gt; Corrigir NF')
        panel = self.client.get(reverse('painel_financeiro'))
        self.assertContains(panel, 'data-financial-director-rejections')
        self.assertEqual(panel.context['financial_rejected_card']['count'], 1)
        selected = self.client.get(card['url'])
        self.assertEqual([row['id'] for row in selected.context['financial_selection']['rows']], [bm.pk])

    def test_reprogramar_retira_card_sem_apagar_reprovacao(self):
        bm = self.bm(operational='aprovado'); self.assign(bm); self.post(bm)
        self.assertEqual(self.counts(), 1)
        self.process(bm)
        bm.refresh_from_db(); self.assertEqual(bm.aprovacao_pagamento, 'reprovado')
        self.assertEqual(self.counts(), 0)

    def test_aprovar_retira_card_e_nova_reprovacao_reinsere(self):
        bm = self.bm(operational='aprovado'); self.assign(bm); self.post(bm)
        self.assertEqual(self.counts(), 1)
        self.post(bm, 'aprovar_pagamento', 'Conferido'); self.assertEqual(self.counts(), 0)
        self.post(bm, reason='Nova pendência'); self.assertEqual(self.counts(), 1)

    @override_settings(FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=False,
                       FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=False, FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=False)
    def test_preservar_reprovacao_na_reprogramacao_nao_mantem_card_e_reprovar_de_novo_reinsere(self):
        bm = self.bm(operational='aprovado'); self.assign(bm)
        with patch('django.utils.timezone.now', return_value=timezone.now()):
            self.post(bm)
            self.process(bm)
            self.assertEqual(self.counts(), 0)
            self.post(bm, reason='Nova decisão após reprogramar')
            self.assertEqual(self.counts(), 1)
        self.assertEqual(self.emails()[-1].body.count('Nova decisão após reprogramar'), 1)

    def test_reprovacao_do_ciclo_nao_projetada_no_bm_entra_e_sai_ao_reprogramar(self):
        bm = self.approved(); self.assign(bm); self.process(bm)
        cycle = self.head(bm)
        cycles.decide(cycle.pk, self.manager, 'gerencia', True)
        cycles.decide(cycle.pk, self.director, 'diretoria', False, 'Pendência no ciclo')
        bm.refresh_from_db(); self.assertEqual(bm.aprovacao_pagamento, 'aprovado')
        self.assertEqual(self.counts(), 1)
        self.process(bm)
        self.assertEqual(self.counts(), 0)

    def test_revisao_expressa_nao_substitui_reprogramacao_para_retirar_card(self):
        bm = self.approved(); self.assign(bm); self.process(bm)
        cycle = self.head(bm)
        cycles.decide(cycle.pk, self.manager, 'gerencia', True)
        cycles.decide(cycle.pk, self.director, 'diretoria', False, 'Revisar documentos')
        self.assertEqual(self.counts(), 1)
        cycles.revise(cycle.pk, self.supply, 'Revisão sem mudar programação')
        self.assertEqual(self.counts(), 1)

    def test_previa_limitada_lista_paginada_e_suprimento_sem_acesso_ao_painel_exclusivo(self):
        for i in range(8): self.bm(operational='aprovado', director='reprovado')
        self.assertEqual(self.counts(), 8)
        panel = self.client.get(reverse('painel_financeiro'))
        self.assertEqual(len(panel.context['financial_rejected_card']['rows']), 5)
        selected = self.client.get(panel.context['financial_rejected_card']['url'])
        self.assertEqual(selected.context['financial_selection']['page_obj'].paginator.count, 8)
        self.client.force_login(self.supply)
        self.assertEqual(self.client.get(reverse('painel_financeiro')).status_code, 403)

"""Alteração auditada da Diretoria, reprogramação por reprovação e motivo visível."""
from datetime import date
from io import BytesIO
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError
from django.test import override_settings
from django.urls import reverse
from openpyxl import load_workbook

from . import models as m, bm_cycles as cycles, bm_payment_views as payment
from . import test_bm_cycles as fixtures
from .financial_audit import financial_audit_context
from .tests import BaseUserTestCase


class DecisaoFlexivelTests(BaseUserTestCase):
    setUp = fixtures.CiclosBMTests.setUp
    bm = fixtures.CiclosBMTests.bm
    nf = fixtures.CiclosBMTests.nf
    approved = fixtures.CiclosBMTests.approved
    assign = fixtures.CiclosBMTests.assign
    process = fixtures.CiclosBMTests.process
    head = fixtures.CiclosBMTests.head
    approve = fixtures.CiclosBMTests.approve
    pay = fixtures.CiclosBMTests.pay

    def current(self, bm):
        return payment.payment_info(m.BM.objects.get(pk=bm.pk), self.director)

    def post(self, bm, action, text='', token=None):
        self.client.force_login(self.director)
        return self.client.post(reverse('acao_pagamento_bm_previsao', args=[bm.pk]),
            {'acao': action, 'justificativa': text, 'token': token or self.current(bm)['token']})

    def test_alterna_aprovacao_original_evento_os_com_historico_e_token_obsoleto(self):
        for os in (False, True):
            bm = self.bm(os=os, operational='aprovado')
            for action, text, status in (('aprovar_pagamento', '', 'aprovado'), ('reprovar_pagamento', 'NF incorreta', 'reprovado'), ('aprovar_pagamento', 'NF corrigida', 'aprovado')):
                token = self.current(bm)['token']
                response = self.post(bm, action, text, token)
                self.assertEqual(response.status_code, 200, response.content)
                bm.refresh_from_db(); self.assertEqual(bm.aprovacao_pagamento, status)
                self.assertTrue(self.current(bm)['can_decide'])
                self.assertEqual(self.post(bm, action, text, token).status_code, 409)
            events = m.RegistroAuditoria.objects.filter(object_id=bm.pk, operacao_financeira='decisao_bm')
            self.assertEqual(events.count(), 3)
            self.assertEqual(events.order_by('pk')[1].estado_anterior['aprovacao_pagamento'], 'aprovado')
            self.assertEqual(events.order_by('pk')[1].estado_posterior['aprovacao_pagamento'], 'reprovado')

    def test_reprovacao_novamente_sem_motivo_nao_altera_aprovacao(self):
        bm = self.approved()
        self.assertEqual(self.post(bm, 'reprovar_pagamento').status_code, 400)
        bm.refresh_from_db(); self.assertEqual(bm.aprovacao_pagamento, 'aprovado')

    def test_reprovacao_inicial_reprograma_antes_do_vencimento_nos_dois_perfis(self):
        for user in (self.finance, self.supply):
            for os in (False, True):
                bm = self.approved(os=os, aprovacao_pagamento='reprovado')
                self.assign(bm); self.client.force_login(user)
                with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 19)):
                    url = reverse('reprogramar_bm', args=[bm.pk])
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200, response.content)
                    self.assertEqual(response.context['plan']['next_date'], date(2026, 12, 20))
                    result = self.client.post(url, response.context['form'].initial | {'motivo': 'Diretoria solicitou correção da NF'})
                    self.assertEqual(result.status_code, 302, result.content)
                self.assertEqual(self.head(bm).motivo, 'Diretoria solicitou correção da NF')
                bm.refresh_from_db(); self.assertEqual(bm.aprovacao_pagamento, 'reprovado')

    def test_reprovacao_do_ciclo_reprograma_sem_apagar_reprovacao(self):
        bm = self.approved(); self.assign(bm); self.process(bm)
        source = self.head(bm)
        cycles.decide(source.pk, self.manager, 'gerencia', True)
        decision = cycles.decide(source.pk, self.director, 'diretoria', False, 'Faltam documentos')
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 21)):
            result = cycles.process_bm(bm.pk, self.finance, reprogram_only=True)
        self.assertEqual(len(result['created']), 1)
        self.assertEqual(self.head(bm).data_prevista, date(2027, 1, 20))
        decision.refresh_from_db(); self.assertEqual(decision.situacao, 'reprovado')

    def test_altera_decisao_no_mesmo_ciclo_e_preserva_original_e_revisoes(self):
        bm = self.approved(); self.assign(bm); nf = self.nf(bm, value='50000')
        self.process(bm); self.approve(bm)
        cycle = self.head(bm)
        original = cycle.decisoes.get(etapa='diretoria')
        self.assertEqual(self.post(bm, 'reprovar_pagamento', 'Conferir NF').status_code, 200)
        bm.refresh_from_db(); self.assertEqual(bm.aprovacao_pagamento, 'reprovado')
        with self.assertRaises(ValidationError): self.pay(nf, 1)
        self.assertEqual(self.post(bm, 'aprovar_pagamento', 'Conferência concluída').status_code, 200)
        self.pay(nf, 1)
        original.refresh_from_db(); self.assertEqual(original.situacao, 'aprovado')
        self.assertEqual(list(cycle.revisoes_diretoria.values_list('situacao', flat=True)), ['reprovado', 'aprovado'])
        self.client.force_login(self.finance)
        export = self.client.get(reverse('exportar_bms_previsao_excel'), {'data_inicial': '2026-12-01', 'data_limite': '2026-12-31', 'ciclo': 'reprogramados'})
        book = load_workbook(BytesIO(export.content), read_only=True)
        history = str(list(book['Ciclos de pagamento'].values))
        self.assertIn('Alteração: Reprovado', history)
        self.assertIn('Conferência concluída', history)
        book.close()
        with self.assertRaises(IntegrityError), transaction.atomic(): cycle.revisoes_diretoria.update(justificativa='forjada')
        with self.assertRaises(IntegrityError), transaction.atomic(): cycle.revisoes_diretoria.all().delete()

    @override_settings(FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=False, FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=False,
                       FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=False)
    def test_modo_preservado_tambem_altera_decisao_sem_abrir_renovacao(self):
        bm = self.approved(); self.assign(bm); self.process(bm)
        self.assertEqual(self.post(bm, 'reprovar_pagamento', 'Mudar programação').status_code, 200)
        self.assertEqual(self.current(bm)['status'], 'reprovado')
        self.assertEqual(self.post(bm, 'aprovar_pagamento', '').status_code, 200)
        self.assertEqual(self.current(bm)['status'], 'aprovado')
        self.assertFalse(self.head(bm).decisoes.exists())
        self.assertEqual(self.head(bm).revisoes_diretoria.count(), 2)

    def test_alteracao_preserva_pagamentos_realizados(self):
        bm = self.approved(); self.assign(bm); nf = self.nf(bm, value='50000'); self.process(bm); self.approve(bm)
        movement = self.pay(nf, 50000)
        before = m.PagamentoNF.objects.values().get(pk=movement.pk)
        self.assertEqual(self.post(bm, 'reprovar_pagamento', 'Revisão posterior').status_code, 200)
        self.assertEqual(m.PagamentoNF.objects.values().get(pk=movement.pk), before)
        self.assertEqual(nf.total_pago, 50000)

    def test_perfis_indevidos_nao_alteram_e_insert_direto_nao_fabrica_decisao(self):
        bm = self.approved(); self.assign(bm); self.process(bm); self.approve(bm)
        url = reverse('acao_pagamento_bm_previsao', args=[bm.pk])
        for user in (self.finance, self.supply, self.manager):
            self.client.force_login(user)
            self.assertEqual(self.client.post(url, {'acao': 'reprovar_pagamento', 'justificativa': 'Forjada', 'token': self.current(bm)['token']}).status_code, 403)
        with financial_audit_context(self.finance), self.assertRaises(IntegrityError), transaction.atomic():
            m.RevisaoDiretoriaCicloBM.objects.create(ciclo=self.head(bm), situacao='aprovado', saldo_avaliado=50000,
                versao_material=cycles.cycle_state(cycles.raw_connection(), bm.pk)['version'], registrado_por=self.finance)

    def test_motivo_na_coluna_e_excel_sem_sobrescrever_informacao_financeira(self):
        bm = self.approved(); self.assign(bm)
        info = m.MedicaoRecebimentoBM.objects.create(bm=bm, sobre_medicao='Medição conferida',
            sobre_medicao_recebimento='Recebimento pendente', criado_por=self.finance, atualizado_por=self.finance)
        self.process(bm)
        # Motivo é imutável no ciclo; configurar o cenário pela própria reprogramação.
        self.client.force_login(self.finance)
        another = self.approved(); self.assign(another)
        reason = '<script>alert(1)</script> NF entregue fora do prazo'
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 21)):
            cycles.process_bm(another.pk, self.finance, reason=reason, reprogram_only=True)
        filters = {'data_inicial': '2026-12-01', 'data_limite': '2026-12-31', 'ciclo': 'reprogramados'}
        response = self.client.get(reverse('previsao_pagamentos'), filters)
        self.assertContains(response, 'data-bm-reprogramming-reason')
        self.assertContains(response, '&lt;script&gt;alert(1)&lt;/script&gt; NF entregue fora do prazo')
        self.assertContains(response, 'Medição conferida')
        self.assertContains(response, 'Recebimento pendente')
        info.refresh_from_db(); self.assertEqual(info.sobre_medicao, 'Medição conferida')
        detail = self.client.get(reverse('detalhes_entrega', args=[another.evento_id]))
        self.assertContains(detail, 'Motivo da reprogramação:')
        export = self.client.get(reverse('exportar_bms_previsao_excel'), filters)
        book = load_workbook(BytesIO(export.content), read_only=True)
        values = list(book['Boletins de Medição'].values)
        self.assertIn('Motivo da reprogramação:', str(values))
        self.assertIn('NF entregue fora do prazo', str(values))
        book.close()

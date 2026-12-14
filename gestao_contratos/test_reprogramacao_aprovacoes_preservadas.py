"""Reprogramação temporária sem nova rodada de aprovações, com histórico real."""
from datetime import date
from io import BytesIO
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse
from openpyxl import load_workbook

from . import bm_cycles as cycles, bm_cycle_views, bm_payment_views as payment, models as m
from . import test_bm_cycles as fixtures
from .tests import BaseUserTestCase


@override_settings(FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=False,
                   FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=False,
                   FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=False)
class AprovacoesPreservadasTests(BaseUserTestCase):
    setUp = fixtures.CiclosBMTests.setUp
    bm = fixtures.CiclosBMTests.bm
    nf = fixtures.CiclosBMTests.nf
    approved = fixtures.CiclosBMTests.approved
    assign = fixtures.CiclosBMTests.assign
    process = fixtures.CiclosBMTests.process
    head = fixtures.CiclosBMTests.head
    pay = fixtures.CiclosBMTests.pay
    approve = fixtures.CiclosBMTests.approve

    def test_reprograma_sem_nf_sem_alterar_bm_ou_criar_decisoes(self):
        for os in (False, True):
            bm = self.approved(os=os); self.assign(bm)
            before = m.BM.objects.values().get(pk=bm.pk)
            result = self.process(bm)
            state = cycles.cycle_state(cycles.raw_connection(), bm.pk)
            self.assertEqual(state['stage'], 'preservado')
            self.assertEqual((state['preserved_manager_status'], state['preserved_director_status']), ('aprovado', 'aprovado'))
            self.assertIn('aprovações anteriores preservadas', result['reason'])
            self.assertEqual(m.BM.objects.values().get(pk=bm.pk), before)
            self.assertFalse(self.head(bm).decisoes.exists())
            self.assertFalse(m.NF.objects.exists())

    def test_previsao_mantem_aprovado_e_justificativa_original(self):
        bm = self.approved(justificativa_aprovacao_diretor='Autorização original preservada')
        self.process(bm)
        current = payment.payment_info(m.BM.objects.get(pk=bm.pk), self.director)
        self.assertEqual((current['status'], current['text'], current['cycle_id']), ('aprovado', 'Autorização original preservada', None))
        self.assertTrue(current['can_decide'])
        for user in (self.manager, self.director):
            info = bm_cycle_views.info(m.BM.objects.get(pk=bm.pk), user, history=True)
            self.assertEqual(info['can_decide'], user.grupo == 'diretoria')
            self.assertIn('sem nova rodada', info['label'])

    def test_aprovacoes_pendentes_originais_nao_sao_inventadas(self):
        bm = self.bm(value='50000'); self.assign(bm); self.process(bm)
        state = cycles.cycle_state(cycles.raw_connection(), bm.pk)
        self.assertEqual(state['stage'], 'preservado')
        self.assertEqual((state['preserved_manager_status'], state['preserved_director_status']), ('pendente', 'pendente'))
        self.assertFalse(self.head(bm).decisoes.exists())
        self.assertEqual(payment.payment_info(bm, self.director)['status'], 'pendente')
        self.assertTrue(cycles.apply_filter(m.BM.objects.filter(pk=bm.pk), 'autorizado').exists())
        with self.settings(FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=True):
            self.assertFalse(cycles.apply_filter(m.BM.objects.filter(pk=bm.pk), 'autorizado').exists())

    def test_diretoria_pode_concluir_primeira_aprovacao_original_sem_renovacao(self):
        bm = self.bm(value='50000'); self.assign(bm); self.process(bm)
        self.client.force_login(self.director)
        current = payment.payment_info(bm, self.director)
        self.assertTrue(current['can_decide'])
        response = self.client.post(reverse('acao_pagamento_bm_previsao', args=[bm.pk]),
            {'acao': 'aprovar_pagamento', 'token': current['token'], 'justificativa': 'Primeira decisão original'})
        self.assertTrue(response.json()['success'], response.content)
        bm.refresh_from_db()
        self.assertEqual((bm.aprovacao_pagamento, bm.status_gerente), ('aprovado', 'pendente'))
        self.assertFalse(self.head(bm).decisoes.exists())

    def test_reprogramacoes_sucessivas_conservam_ultima_decisao_real(self):
        bm = self.approved(); self.assign(bm)
        with self.settings(FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=True):
            self.process(bm); self.approve(bm)
        source = self.head(bm)
        director_decision = source.decisoes.get(etapa='diretoria')
        self.process(bm, day=date(2026, 12, 21))
        state = cycles.cycle_state(cycles.raw_connection(), bm.pk)
        self.assertEqual(state['stage'], 'preservado')
        self.assertEqual(state['decisions']['diretoria']['id'], director_decision.pk)
        self.assertEqual(state['approval_sources']['diretoria']['id'], source.pk)
        current = payment.payment_info(m.BM.objects.get(pk=bm.pk), self.director)
        self.assertEqual((current['status'], current['cycle_id']), ('aprovado', source.pk))
        self.assertFalse(self.head(bm).decisoes.exists())
        self.assertEqual(m.DecisaoCicloBM.objects.filter(ciclo__bm=bm).count(), 2)
        self.nf(bm, value='50000')
        after_nf = payment.payment_info(m.BM.objects.get(pk=bm.pk), self.director)
        self.assertEqual((after_nf['status'], after_nf['cycle_id']), ('aprovado', source.pk))

    def test_modo_temporario_tambem_resolve_ciclo_existente_sem_reescrever_historico(self):
        bm = self.approved(); self.assign(bm)
        with self.settings(FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=True):
            self.process(bm)
            self.assertEqual(cycles.cycle_state(cycles.raw_connection(), bm.pk)['stage'], 'gerencia')
        before = m.CicloPagamentoBM.objects.values().get(pk=self.head(bm).pk)
        self.assertEqual(cycles.cycle_state(cycles.raw_connection(), bm.pk)['stage'], 'preservado')
        self.assertEqual(m.CicloPagamentoBM.objects.values().get(pk=self.head(bm).pk), before)

    def test_nao_permite_nova_decisao_de_renovacao_por_post(self):
        bm = self.approved(); self.assign(bm); self.process(bm)
        for stage, user in (('gerencia', self.manager), ('diretoria', self.director)):
            with self.assertRaises(ValidationError): cycles.decide(self.head(bm).pk, user, stage, True)
        self.assertFalse(self.head(bm).decisoes.exists())

    def test_restabelecer_renovacao_reabre_etapas_sem_apagar_decisoes_originais(self):
        bm = self.approved(); self.assign(bm); nf = self.nf(bm, value='50000'); self.process(bm)
        before = m.BM.objects.values().get(pk=bm.pk)
        with self.settings(FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=True,
                           FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=True, FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=True):
            self.assertEqual(cycles.cycle_state(cycles.raw_connection(), bm.pk)['stage'], 'gerencia')
            with self.assertRaises(ValidationError): self.pay(nf, 1)
            self.approve(bm)
            self.pay(nf, 1)
        self.assertEqual(m.BM.objects.values().get(pk=bm.pk), before)

    def test_aprovacoes_originais_continuam_validas_se_exigidas_sem_renovacao(self):
        bm = self.approved(); self.assign(bm); nf = self.nf(bm, value='50000'); self.process(bm)
        with self.settings(FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=True, FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=True):
            self.pay(nf, 1)
        self.assertFalse(self.head(bm).decisoes.exists())

    def test_revisao_expressa_ainda_tem_decisoes_proprias(self):
        bm = self.approved(); self.assign(bm); self.process(bm)
        cycles.revise(self.head(bm).pk, self.supply, 'Revisão expressa sintética')
        state = cycles.cycle_state(cycles.raw_connection(), bm.pk)
        self.assertEqual(state['cycle']['tipo'], 'revisao')
        self.assertFalse(state['preserves_approvals'])
        self.assertEqual(state['stage'], 'gerencia')

    def test_telas_e_excel_nao_pedem_nova_aprovacao_ao_reprogramar(self):
        bm = self.approved(); self.assign(bm)
        self.client.force_login(self.finance)
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 21)):
            confirm = self.client.get(reverse('reprogramar_bm', args=[bm.pk]))
            self.assertContains(confirm, 'sem reiniciar a aprovação')
            self.assertNotContains(confirm, 'O saldo será submetido')
            response = self.client.post(reverse('reprogramar_bm', args=[bm.pk]), confirm.context['form'].initial)
            self.assertEqual(response.status_code, 302)
        filters = {'data_inicial': '2026-12-01', 'data_limite': '2026-12-31', 'ciclo': 'reprogramados'}
        forecast = self.client.get(reverse('previsao_pagamentos'), filters)
        self.assertContains(forecast, 'Aprovações anteriores preservadas')
        self.assertContains(forecast, 'Liderança: aprovado · Diretoria: aprovado')
        self.assertNotContains(forecast, '>Reaprovar ciclo<')
        self.assertNotContains(forecast, '>Autorizar ciclo<')
        export = self.client.get(reverse('exportar_bms_previsao_excel'), filters)
        self.assertEqual(export.status_code, 200)
        book = load_workbook(BytesIO(export.content), read_only=True)
        contents = str(list(book['Ciclos de pagamento'].values))
        self.assertIn('sem nova rodada de aprovação', contents)
        book.close()

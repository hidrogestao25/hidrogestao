"""Carga histórica: reprogramar antes da data, sem exigir reprovação da Diretoria."""
from datetime import date
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError
from django.test import override_settings
from django.urls import reverse

from . import models as m, bm_cycles as cycles, payment_services as payments
from . import test_bm_cycles as fixtures
from .tests import BaseUserTestCase


@override_settings(FINANCEIRO_PERMITIR_REPROGRAMACAO_ANTECIPADA=True,
                   FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=False,
                   FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=False,
                   FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=False)
class ReprogramacaoAntecipadaTests(BaseUserTestCase):
    setUp = fixtures.CiclosBMTests.setUp
    bm = fixtures.CiclosBMTests.bm
    nf = fixtures.CiclosBMTests.nf
    approved = fixtures.CiclosBMTests.approved
    assign = fixtures.CiclosBMTests.assign
    head = fixtures.CiclosBMTests.head
    pay = fixtures.CiclosBMTests.pay

    def test_financeiro_suprimento_evento_os_todos_status_da_diretoria(self):
        for user in (self.finance, self.supply):
            for os in (False, True):
                for status in ('pendente', 'aprovado', 'reprovado'):
                    with self.subTest(role=user.grupo, os=os, status=status):
                        bm = self.bm(os=os, value='50000', director=status); self.assign(bm)
                        before = m.BM.objects.values().get(pk=bm.pk)
                        self.client.force_login(user)
                        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 19)):
                            url = reverse('reprogramar_bm', args=[bm.pk])
                            response = self.client.get(url)
                            self.assertEqual(response.status_code, 200, response.content)
                            self.assertEqual(response.context['plan']['next_date'], date(2026, 12, 20))
                            self.assertFalse(m.CicloPagamentoBM.objects.filter(bm=bm).exists())
                            result = self.client.post(url, response.context['form'].initial | {'motivo': 'NF não chegará dentro do prazo'})
                            self.assertEqual(result.status_code, 302, result.content)
                        cycle = self.head(bm)
                        self.assertEqual((cycle.data_prevista, cycle.saldo_inclusao, cycle.registrado_por_id), (date(2026, 12, 20), 50000, user.pk))
                        self.assertEqual(cycle.motivo, 'NF não chegará dentro do prazo')
                        self.assertEqual(m.BM.objects.values().get(pk=bm.pk), before)
                        self.assertFalse(cycle.decisoes.exists())
                        self.assertFalse(m.NF.objects.filter(bm=bm).exists())

    def test_reprograma_no_dia_previsto_e_destino_e_sempre_posterior(self):
        bm = self.bm(value='50000')
        m.CalendarioPagamento.objects.create(data_pagamento=date(2026, 11, 19))
        m.CalendarioPagamento.objects.create(data_pagamento=date(2026, 11, 21))
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 20)):
            cycles.process_bm(bm.pk, self.finance, reprogram_only=True)
        self.assertEqual(self.head(bm).data_prevista, date(2026, 11, 21))

    def test_desativar_flag_volta_a_bloquear_sem_reprovacao_inclusive_no_sql(self):
        bm = self.bm(value='50000')
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 19)):
            cycles.process_bm(bm.pk, self.finance, reprogram_only=True)
            current = self.head(bm)
            with self.settings(FINANCEIRO_PERMITIR_REPROGRAMACAO_ANTECIPADA=False):
                plan = cycles.reprogramming_plan(cycles.raw_connection(), bm.pk)
                self.assertFalse(plan['available'])
                with self.assertRaises(ValidationError): cycles.process_bm(bm.pk, self.finance, reprogram_only=True)
                state = cycles.financial_state(cycles.raw_connection(), bm.pk)
                with self.assertRaises(IntegrityError), transaction.atomic():
                    with cycles.cycle_transaction(bm.pk, self.finance, 'processar', today='2026-11-19'):
                        m.CicloPagamentoBM.objects.create(bm=bm, numero=current.numero+1, anterior=current,
                            tipo='reprogramacao', data_prevista=date(2027, 1, 20), calendario=m.CalendarioPagamento.objects.get(data_pagamento=date(2027, 1, 20)),
                            saldo_inclusao=50000, contexto_inclusao=cycles.snapshot(state), versao_material=state['version'], registrado_por=self.finance)
        self.assertEqual(m.CicloPagamentoBM.objects.filter(bm=bm).count(), 2)

    def test_flag_desativada_preserva_excecao_por_reprovacao_da_diretoria(self):
        bm = self.bm(value='50000', director='reprovado')
        with self.settings(FINANCEIRO_PERMITIR_REPROGRAMACAO_ANTECIPADA=False), patch(
            'gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 19)):
            cycles.process_bm(bm.pk, self.supply, reprogram_only=True)
        self.assertEqual(self.head(bm).data_prevista, date(2026, 12, 20))

    def test_nao_cria_reprogramacao_antecipada_por_rotina_sem_operador(self):
        bm = self.bm(value='50000')
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 19)):
            result = cycles.process_bm(bm.pk)
        self.assertEqual(len(result['created']), 1)
        self.assertEqual(self.head(bm).tipo, 'inicial')

    def test_outros_perfis_nao_reprogramam_com_a_flag_ativa(self):
        bm = self.bm(value='50000')
        for actor in (self.director, self.manager, self.leader, self.create_user('antecipado_fornecedor', 'fornecedor')):
            self.client.force_login(actor)
            self.assertEqual(self.client.get(reverse('reprogramar_bm', args=[bm.pk])).status_code, 403)
        self.assertFalse(m.CicloPagamentoBM.objects.filter(bm=bm).exists())

    def test_pago_integral_sem_calendario_e_dados_divergentes_continuam_bloqueados(self):
        paid = self.approved(); self.nf(paid, value='50000', paid=True)
        self.assertFalse(cycles.reprogramming_plan(cycles.raw_connection(), paid.pk)['available'])
        wrong = self.bm(value='100'); self.nf(wrong, value='101')
        self.assertFalse(cycles.reprogramming_plan(cycles.raw_connection(), wrong.pk)['available'])
        future = self.bm(value='50000')
        m.CalendarioPagamento.objects.filter(data_pagamento__gt=date(2026, 11, 20)).delete()
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 19)):
            self.assertFalse(cycles.reprogramming_plan(cycles.raw_connection(), future.pk)['available'])

    def test_parcial_preserva_nf_e_caixa_reprogramando_so_o_saldo(self):
        bm = self.approved(); nf = self.nf(bm, value='50000')
        movement = self.pay(nf, 20000)
        before = m.PagamentoNF.objects.values().get(pk=movement.pk)
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 19)):
            cycles.process_bm(bm.pk, self.finance, reprogram_only=True)
        self.assertEqual(self.head(bm).saldo_inclusao, 30000)
        self.assertEqual(m.PagamentoNF.objects.values().get(pk=movement.pk), before)
        self.assertEqual(m.NF.objects.filter(bm=bm).count(), 1)

    def test_prazo_futuro_da_nf_e_respeitado(self):
        bm = self.bm(value='50000'); nf = self.nf(bm, value='50000')
        schedule, _ = payments.schedule(nf_id=nf.pk, user=self.finance, valor=50000,
            data_prevista=date(2027, 1, 20), motivo='Acordo existente', key='prazo-futuro')
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 19)):
            cycles.process_bm(bm.pk, self.finance, reprogram_only=True)
        self.assertEqual(self.head(bm).data_prevista, date(2027, 1, 20))
        schedule.refresh_from_db(); self.assertEqual(schedule.data_prevista, date(2027, 1, 20))

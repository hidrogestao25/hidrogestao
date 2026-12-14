"""Exceção temporária e restabelecimento da política, em dados sintéticos."""
from datetime import date
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction, IntegrityError
from django.test import override_settings
from django.urls import reverse

from . import models as m, payment_services as service, financial_queries as fq, bm_cycles as cycles
from .financial_audit import financial_audit_context
from .forms import NFForm
from .permissions import payment_registration_error, bm_has_valid_operational_approval
from . import test_financeiro as fixtures1, test_financeiro_fase2 as fixtures2
from .tests import BaseUserTestCase
from .views import user_can_approve_bm_payment


@override_settings(FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=False, FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=True)
class CargaHistoricaPagamentoTests(BaseUserTestCase):
    setUp = fixtures2.FinanceiroFase2Tests.setUp
    bm = fixtures2.FinanceiroFase2Tests.bm
    nf = fixtures2.FinanceiroFase2Tests.nf
    payload = fixtures1.FinanceiroFase1Tests.payload
    create_nf = fixtures1.FinanceiroFase1Tests.create_nf

    def pay(self, nf, user=None, amount=10, key='carga'):
        return service.record_payment(nf_id=nf.pk, user=user or self.finance, valor=amount,
            data_pagamento=date(2026, 11, 15), key=key)[0]

    def sql_payment(self, nf, user=None, key='sql', amount=10):
        user = user or self.finance
        with financial_audit_context(user):
            return m.PagamentoNF.objects.create(nf=nf, valor=amount, tipo='pagamento',
                data_pagamento=date(2026, 11, 15), registrado_por=user, chave_idempotencia=key)

    def test_pagamentos_parciais_sem_operacional_nos_dois_perfis_e_origens(self):
        for user in (self.finance, self.supply):
            for os in (False, True):
                for status in ('pendente', 'reprovado'):
                    with self.subTest(role=user.grupo, os=os, status=status):
                        bm = self.bm(os=os, operational=status, director='aprovado')
                        nf = self.nf(bm)
                        self.assertIsNone(payment_registration_error(self.finance, bm, bm.evento or bm.os))
                        self.pay(nf, user, 20, str(nf.pk))
                        self.pay(nf, user, 30, f'final-{nf.pk}')
                        nf.refresh_from_db(); bm.refresh_from_db()
                        self.assertEqual((nf.total_pago, nf.saldo_pendente, nf.financeiro_autorizou), (50, 0, True))
                        self.assertEqual(bm.status_gerente, status)
                        self.assertFalse(bm_has_valid_operational_approval(bm))
                        self.assertEqual(nf.movimentos.get(valor=20).registrado_por_id, user.pk)

    def test_diretoria_pendente_ou_reprovada_permanece_bloqueada_no_servico_e_sql(self):
        for user in (self.finance, self.supply):
            for status in ('pendente', 'reprovado'):
                nf = self.nf(self.bm(director=status))
                with self.subTest(role=user.grupo, status=status):
                    with self.assertRaises(ValidationError):
                        self.pay(nf, user, key=str(nf.pk))
                    with self.assertRaises(IntegrityError), transaction.atomic():
                        self.sql_payment(nf, user, key=str(nf.pk))
                    self.assertFalse(nf.movimentos.exists())

    def test_nf_cadastrada_com_pagamento_sem_operacional_nos_dois_perfis_e_origens(self):
        for user in (self.finance, self.supply):
            self.client.force_login(user)
            for os in (False, True):
                bm = self.bm(os=os, director='aprovado')
                response = self.create_nf(bm.os if os else bm.evento, self.payload(bm, paid=True, value='50,00'))
                self.assertTrue(response.json()['success'], response.content)
                nf = m.NF.objects.get(bm=bm)
                self.assertEqual(nf.total_pago, 50)
                self.assertEqual(nf.movimentos.get().registrado_por_id, user.pk)

    def test_edicao_nf_sem_movimentos_permite_registrar_pagamento(self):
        for user in (self.finance, self.supply):
            self.client.force_login(user)
            bm = self.bm(director='aprovado'); nf = self.nf(bm)
            response = self.client.post(reverse('editar_nf', args=[nf.pk]), self.payload(bm, paid=True, value='50,00'))
            self.assertTrue(response.json()['success'], response.content)
            nf.refresh_from_db(); self.assertEqual(nf.total_pago, 50)

    def test_restabelecer_configuracao_bloqueia_form_servico_e_sql_na_mesma_conexao(self):
        bm = self.bm(director='aprovado'); nf = self.nf(bm)
        self.sql_payment(nf, amount=10)
        with self.settings(FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=True):
            form = NFForm(self.payload(bm, paid=True), evento=bm.evento, user=self.finance)
            self.assertFalse(form.is_valid())
            self.assertIn('financeiro_autorizou', form.errors)
            with self.assertRaises(ValidationError): self.pay(nf)
            with self.assertRaises(IntegrityError), transaction.atomic():
                self.sql_payment(nf, key='restaurado')
            self.assertFalse(fq.nf_rows(fq.eager_nfs(m.NF.objects.filter(pk=nf.pk)), self.finance)[0]['can_pay'])
        self.pay(nf, key='liberado-novamente')
        self.assertEqual(nf.movimentos.count(), 2)

    def test_diretoria_aprova_sem_inventar_aprovacao_operacional_inclusive_bm_compartilhado(self):
        director = self.create_user('dir_historico', 'diretoria')
        self.client.force_login(director)
        for shared in (False, True):
            bm = self.bm(index=1 if shared else 0, evento=self.events[0])
            self.assertTrue(user_can_approve_bm_payment(director, bm))
            response = self.client.post(reverse('avaliar_bm', args=[bm.pk]), {'acao': 'aprovar_pagamento'})
            self.assertEqual(response.status_code, 200, response.content)
            bm.refresh_from_db()
            self.assertEqual(bm.aprovacao_pagamento, 'aprovado')
            self.assertEqual((bm.status_coordenador, bm.status_gerente), ('pendente', 'pendente'))
            self.assertIsNone(bm.aprovador_lider_documental_id)
            self.assertIsNone(bm.aprovador_lider_financeiro_id)
            self.pay(self.nf(bm), key=f'bm-{bm.pk}')

    def test_painel_formulario_e_contadores_seguem_a_excecao(self):
        bm = self.bm(director='aprovado'); nf = self.nf(bm)
        row = fq.nf_rows(fq.eager_nfs(m.NF.objects.filter(pk=nf.pk)), self.finance)[0]
        self.assertTrue(row['can_pay'])
        self.assertTrue(row['authorized'])
        self.assertFalse(row['reasons'])
        self.assertEqual(fq.bm_row(bm, self.finance)['operational'], 'Pendente')
        self.assertTrue(fq.financial_bms().filter(fq.authorized_query(), pk=bm.pk).exists())
        self.assertFalse(fq.financial_bms().filter(fq.bm_attention_query(), pk=bm.pk).exists())
        self.assertFalse(fq.financial_nfs().filter(fq.nf_attention_query(), pk=nf.pk).exists())
        form = NFForm(evento=bm.evento, user=self.finance, initial={'bm': bm.pk})
        self.assertNotIn('disabled', form.fields['financeiro_autorizou'].widget.attrs)
        self.assertIn('Autorizado pela Diretoria', form.fields['bm'].label_from_instance(bm))

    def test_outros_perfis_e_saldo_continuam_protegidos(self):
        nf = self.nf(self.bm(director='aprovado'))
        with self.assertRaises(PermissionDenied): self.pay(nf, self.leader)
        with self.assertRaises(ValidationError): self.pay(nf, amount=51)
        with self.assertRaises(IntegrityError), transaction.atomic(): self.sql_payment(nf, amount=51)
        self.assertFalse(nf.movimentos.exists())

    def test_bm_compartilhado_retorna_a_exigir_lideres_quando_regra_reestabelecida(self):
        bm = self.bm(index=1, evento=self.events[0], director='aprovado'); nf = self.nf(bm)
        with self.settings(FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=True):
            with self.assertRaises(ValidationError): self.pay(nf)
            with self.assertRaises(IntegrityError), transaction.atomic(): self.sql_payment(nf)

    def test_reprogramacao_mantem_renovacao_do_lider_e_diretoria_no_ciclo_atual(self):
        director = self.create_user('dir_ciclo_historico', 'diretoria')
        bm = self.bm(); nf = self.nf(bm, value='100')
        for day in (date(2026, 11, 15), date(2026, 12, 20)):
            m.CalendarioPagamento.objects.create(data_pagamento=day)
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 16)):
            cycles.process_bm(bm.pk, self.finance, today=date(2026, 11, 16), reprogram_only=True)
            cycle = m.CicloPagamentoBM.objects.get(bm=bm, sucessor__isnull=True)
            with self.assertRaises(ValidationError): self.pay(nf)
            cycles.decide(cycle.pk, self.leader, 'gerencia', True)
            with self.assertRaises(ValidationError): self.pay(nf)
            cycles.decide(cycle.pk, director, 'diretoria', True)
            self.pay(nf)
        bm.refresh_from_db()
        self.assertEqual((bm.status_coordenador, bm.status_gerente), ('pendente', 'pendente'))

    def test_migration_reversivel_preserva_ddl_original_e_dados(self):
        migration = import_module('gestao_contratos.migrations.0131_politica_operacional_pagamentos')
        with connection.cursor() as cursor:
            before = dict(cursor.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'").fetchall())
        # Os callbacks não reconstroem tabelas nem escrevem decisões/pagamentos.
        with connection.cursor() as cursor:
            editor = SimpleNamespace(connection=connection, execute=cursor.execute)
            migration.backwards(None, editor)
            migration.forwards(None, editor)
        with connection.cursor() as cursor:
            after = dict(cursor.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'").fetchall())
        self.assertEqual(before, after)


@override_settings(FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=False, FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=False)
class CargaHistoricaSemDiretoriaTests(BaseUserTestCase):
    setUp = fixtures2.FinanceiroFase2Tests.setUp
    bm = fixtures2.FinanceiroFase2Tests.bm
    nf = fixtures2.FinanceiroFase2Tests.nf
    payload = fixtures1.FinanceiroFase1Tests.payload
    create_nf = fixtures1.FinanceiroFase1Tests.create_nf
    pay = CargaHistoricaPagamentoTests.pay
    sql_payment = CargaHistoricaPagamentoTests.sql_payment

    def test_parciais_sem_nenhuma_aprovacao_preservam_status_e_autoria(self):
        for user in (self.finance, self.supply):
            for os in (False, True):
                for status in ('pendente', 'reprovado'):
                    with self.subTest(role=user.grupo, os=os, status=status):
                        bm = self.bm(os=os, director=status, operational=status)
                        nf = self.nf(bm)
                        self.pay(nf, user, 20, str(nf.pk))
                        self.pay(nf, user, 30, f'final-{nf.pk}')
                        nf.refresh_from_db(); bm.refresh_from_db()
                        self.assertEqual((nf.total_pago, nf.saldo_pendente, nf.financeiro_autorizou), (50, 0, True))
                        self.assertEqual((bm.aprovacao_pagamento, bm.status_gerente), (status, status))
                        self.assertIsNone(bm.data_aprovacao_diretor)
                        self.assertEqual(set(nf.movimentos.values_list('registrado_por_id', flat=True)), {user.pk})
                        self.assertFalse(m.RegistroAuditoria.objects.filter(modelo='BM', object_id=bm.pk, operacao_financeira='decisao_bm').exists())

    def test_cadastro_nf_com_arquivo_e_pagamento_sem_aprovacoes(self):
        from .test_auditoria import pdf
        for user in (self.finance, self.supply):
            self.client.force_login(user)
            for os in (False, True):
                bm = self.bm(os=os)
                payload = self.payload(bm, paid=True, value='50,00') | {'arquivo_nf': pdf('historico.pdf')}
                response = self.create_nf(bm.os if os else bm.evento, payload)
                self.assertTrue(response.json()['success'], response.content)
                nf = m.NF.objects.get(bm=bm)
                self.assertEqual(nf.total_pago, 50)
                self.assertTrue(nf.arquivo_nf.storage.exists(nf.arquivo_nf.name))
                self.assertEqual(nf.movimentos.get().registrado_por_id, user.pk)

    def test_edicao_nf_nao_paga_e_movimento_http_sem_aprovacoes(self):
        for user in (self.finance, self.supply):
            self.client.force_login(user)
            bm = self.bm(); nf = self.nf(bm)
            response = self.client.post(reverse('editar_nf', args=[nf.pk]), self.payload(bm, paid=True, value='50,00'))
            self.assertTrue(response.json()['success'], response.content)
            another = self.nf(self.bm())
            response = self.client.post(reverse('pagamento_nf', args=[another.pk]),
                {'valor': '10,00', 'data_pagamento': '2026-11-15', 'key': f'http-{another.pk}'})
            self.assertEqual(response.status_code, 302, response.content)
            self.assertEqual(another.total_pago, 10)

    def test_restabelecer_diretoria_bloqueia_form_servico_sql_e_painel(self):
        for user in (self.finance, self.supply):
            bm = self.bm(); nf = self.nf(bm)
            self.sql_payment(nf, user, key=f'antes-{nf.pk}')
            with self.settings(FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=True):
                form = NFForm(self.payload(bm, paid=True), evento=bm.evento, user=user)
                self.assertFalse(form.is_valid())
                self.assertIn('financeiro_autorizou', form.errors)
                with self.assertRaises(ValidationError): self.pay(nf, user)
                with self.assertRaises(IntegrityError), transaction.atomic():
                    self.sql_payment(nf, user, key=f'restaurado-{nf.pk}')
                self.assertFalse(fq.nf_rows(fq.eager_nfs(m.NF.objects.filter(pk=nf.pk)), user)[0]['can_pay'])
            self.pay(nf, user, key=f'liberado-{nf.pk}')
            self.assertEqual(nf.movimentos.count(), 2)

    def test_politicas_independentes_operacional_continua_reversivel(self):
        bm = self.bm(); nf = self.nf(bm)
        with self.settings(FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=True):
            with self.assertRaises(ValidationError): self.pay(nf)
            with self.assertRaises(IntegrityError), transaction.atomic(): self.sql_payment(nf)
        self.pay(nf)

    def test_painel_e_formulario_liberam_sem_fingir_aprovacao(self):
        for shared in (False, True):
            bm = self.bm(index=1 if shared else 0, evento=self.events[0]); nf = self.nf(bm)
            row = fq.nf_rows(fq.eager_nfs(m.NF.objects.filter(pk=nf.pk)), self.finance)[0]
            self.assertTrue(row['can_pay'])
            self.assertFalse(row['reasons'])
            self.assertEqual(fq.bm_row(bm, self.finance)['director'], 'Pendente')
            self.assertTrue(fq.financial_bms().filter(fq.authorized_query(), pk=bm.pk).exists())
            self.sql_payment(nf, key=f'sql-{nf.pk}')
            self.assertFalse(fq.financial_nfs().filter(fq.nf_attention_query(), pk=nf.pk).exists())
            form = NFForm(evento=bm.evento, user=self.finance, initial={'bm': bm.pk})
            self.assertNotIn('disabled', form.fields['financeiro_autorizou'].widget.attrs)
            self.assertIn('liberado temporariamente', form.fields['bm'].label_from_instance(bm))
            self.assertIn('liberado temporariamente', form.payment_notice)

    def test_bm_reprogramado_paga_sem_decisoes_mantendo_vinculo_do_ciclo(self):
        bm = self.bm(); nf = self.nf(bm, value='100')
        for day in (date(2026, 11, 15), date(2026, 12, 20)):
            m.CalendarioPagamento.objects.create(data_pagamento=day)
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 16)):
            cycles.process_bm(bm.pk, self.finance, today=date(2026, 11, 16), reprogram_only=True)
            cycle = m.CicloPagamentoBM.objects.get(bm=bm, sucessor__isnull=True)
            self.assertFalse(cycle.decisoes.exists())
            row = fq.nf_rows(fq.eager_nfs(m.NF.objects.filter(pk=nf.pk)), self.finance)[0]
            self.assertTrue(row['can_pay'])
            self.pay(nf, amount=30)
            self.sql_payment(nf, key='ciclo-sql', amount=20)
            self.assertEqual(set(cycle.pagamentos_vinculados.values_list('pagamento_id', flat=True)), set(nf.movimentos.values_list('pk', flat=True)))
            with self.settings(FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=True):
                with self.assertRaises(ValidationError): self.pay(nf, key='novo-bloqueado')
                with self.assertRaises(IntegrityError), transaction.atomic(): self.sql_payment(nf, key='sql-bloqueado')
            self.assertFalse(cycle.decisoes.exists())
        bm.refresh_from_db(); self.assertEqual(bm.aprovacao_pagamento, 'pendente')

    def test_ciclo_com_divergencia_financeira_continua_bloqueado(self):
        bm = self.bm(); nf = self.nf(bm, value='100')
        for day in (date(2026, 11, 15), date(2026, 12, 20)):
            m.CalendarioPagamento.objects.create(data_pagamento=day)
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 16)):
            cycles.process_bm(bm.pk, self.finance, today=date(2026, 11, 16), reprogram_only=True)
            self.nf(bm, value='10')
            with self.assertRaises(ValidationError): self.pay(nf)
            with self.assertRaises(IntegrityError), transaction.atomic(): self.sql_payment(nf)

    def test_ciclo_exige_renovacao_do_lider_se_apenas_regra_operacional_for_restabelecida(self):
        bm = self.bm(operational='aprovado'); nf = self.nf(bm, value='100')
        for day in (date(2026, 11, 15), date(2026, 12, 20)):
            m.CalendarioPagamento.objects.create(data_pagamento=day)
        with self.settings(FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=True), patch(
            'gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 16)):
            cycles.process_bm(bm.pk, self.finance, today=date(2026, 11, 16), reprogram_only=True)
            cycle = m.CicloPagamentoBM.objects.get(bm=bm, sucessor__isnull=True)
            with self.assertRaises(ValidationError): self.pay(nf)
            with self.assertRaises(IntegrityError), transaction.atomic(): self.sql_payment(nf)
            cycles.decide(cycle.pk, self.leader, 'gerencia', True)
            self.assertEqual(cycles.cycle_state(cycles.raw_connection(), bm.pk)['stage'], 'diretoria')
            self.assertTrue(fq.financial_bms().filter(fq.authorized_query(), pk=bm.pk).exists())
            self.pay(nf)
            self.sql_payment(nf, key='apenas-lider')
            self.assertFalse(cycle.decisoes.filter(etapa='diretoria').exists())

    def test_ciclo_inicial_com_divergencia_nao_e_liberado_pela_dispensa(self):
        bm = self.bm(); nf = self.nf(bm, value='100')
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 15)):
            cycles.process_bm(bm.pk, self.finance, today=date(2026, 11, 15))
            self.assertEqual(m.CicloPagamentoBM.objects.get(bm=bm).tipo, 'inicial')
            self.nf(bm, value='10')
            with self.assertRaises(ValidationError): self.pay(nf)
            with self.assertRaises(IntegrityError), transaction.atomic(): self.sql_payment(nf)
            self.assertTrue(fq.financial_nfs().filter(fq.nf_attention_query(), pk=nf.pk).exists())
            self.assertFalse(fq.nf_rows(fq.eager_nfs(m.NF.objects.filter(pk=nf.pk)), self.finance)[0]['can_pay'])

    def test_dispensa_no_ciclo_reprovado_preserva_decisoes_e_coerencia_do_painel(self):
        director = self.create_user('dir_reprovacao_historica', 'diretoria')
        bm = self.bm(); nf = self.nf(bm, value='100')
        for day in (date(2026, 11, 15), date(2026, 12, 20)):
            m.CalendarioPagamento.objects.create(data_pagamento=day)
        with patch('gestao_contratos.bm_cycles.timezone.localdate', return_value=date(2026, 11, 16)):
            cycles.process_bm(bm.pk, self.finance, today=date(2026, 11, 16), reprogram_only=True)
            cycle = m.CicloPagamentoBM.objects.get(bm=bm, sucessor__isnull=True)
            cycles.decide(cycle.pk, self.leader, 'gerencia', True)
            decision = cycles.decide(cycle.pk, director, 'diretoria', False, 'Reprovação histórica sintética')
            self.assertTrue(fq.financial_bms().filter(fq.authorized_query(), pk=bm.pk).exists())
            self.assertFalse(fq.financial_nfs().filter(fq.nf_attention_query(), pk=nf.pk).exists())
            self.assertTrue(fq.nf_rows(fq.eager_nfs(m.NF.objects.filter(pk=nf.pk)), self.finance)[0]['can_pay'])
            self.pay(nf)
            decision.refresh_from_db(); self.assertEqual(decision.situacao, 'reprovado')
            self.assertEqual(cycle.decisoes.count(), 2)

    def test_perfis_saldo_cancelamento_e_idempotencia_preservados(self):
        nf = self.nf(self.bm())
        with self.assertRaises(PermissionDenied): self.pay(nf, self.leader)
        with self.assertRaises(ValidationError): self.pay(nf, amount=51)
        with self.assertRaises(IntegrityError), transaction.atomic(): self.sql_payment(nf, amount=51)
        first = self.pay(nf)
        self.assertEqual(self.pay(nf).pk, first.pk)
        self.assertEqual(nf.movimentos.count(), 1)
        service.cancel_invoice(nf_id=nf.pk, user=self.supply, motivo='Cancelamento sintético')
        with self.assertRaises(ValidationError): self.pay(nf, key='cancelada')

    def test_migration_diretoria_reversivel(self):
        migration = import_module('gestao_contratos.migrations.0132_politica_diretoria_pagamentos')
        with connection.cursor() as cursor:
            before = dict(cursor.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'").fetchall())
            editor = SimpleNamespace(connection=connection, execute=cursor.execute)
            migration.backwards(None, editor)
            migration.forwards(None, editor)
            after = dict(cursor.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'").fetchall())
        self.assertEqual(before, after)

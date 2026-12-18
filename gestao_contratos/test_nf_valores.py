from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
import subprocess
import sys

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.urls import reverse
from openpyxl import load_workbook

from . import models as m, payment_queries, payment_services, test_financeiro_fase2 as fixtures
from .financial_audit import financial_audit_context
from .tests import BaseUserTestCase


class NFValoresTests(BaseUserTestCase):
    setUp = fixtures.FinanceiroFase2Tests.setUp
    bm = fixtures.FinanceiroFase2Tests.bm
    nf = fixtures.FinanceiroFase2Tests.nf
    data = fixtures.FinanceiroFase2Tests.data

    def payload(self, bm, net='9.350,00'):
        return dict(bm=bm.pk, valor_pago='10.000,00', valor_pago_liquido=net,
                    parcela_paga=1, data_pagamento='2026-11-15')

    def create_nf(self, bm, payload):
        name, origin = ('cadastrar_nf_os', bm.os) if bm.os_id else ('cadastrar_nf', bm.evento)
        url = reverse(name, args=[origin.pk])
        page = self.client.get(url)
        self.assertContains(page, 'Informe o valor total bruto da Nota Fiscal')
        self.assertContains(page, 'Informe o valor líquido da Nota Fiscal')
        return self.client.post(url, payload | {'submission_token': page.context['submission_token']})

    def test_cadastro_por_evento_ou_os_aceita_diferenca_igualdade_e_zero(self):
        for is_os, raw, amount in ((False, '9.350,00', 9350), (False, '10.000,00', 10000), (True, '0,00', 0)):
            with self.subTest(raw=raw):
                bm = self.bm(os=is_os, value='11000')
                response = self.create_nf(bm, self.payload(bm, raw))
                self.assertTrue(response.json()['success'], response.content)
                nf = m.NF.objects.get(bm=bm)
                self.assertEqual((nf.valor_pago, nf.valor_pago_liquido, nf.diferenca_bruto_liquido),
                                 (10000, amount, 10000-amount))
                self.assertEqual((nf.total_pago, nf.saldo_pendente), (0, 10000))
                self.assertFalse(nf.financeiro_autorizou)
                bm.refresh_from_db()
                self.assertEqual(bm.valor_pago, 11000)
                detail = self.client.get(reverse('detalhe_nf', args=[nf.pk]))
                self.assertContains(detail, 'Diferença entre bruto e líquido')
                if amount == 0:
                    self.assertContains(detail, '<dd>R$ 0,00</dd>', html=True)

    def test_form_rejeita_liquido_ausente_negativo_superior_e_sem_centavos_exatos(self):
        bm = self.bm()
        for raw in ('', '-0,01', '10.000,01', '9.350,001', '1.23,45', 'NaN'):
            with self.subTest(raw=raw):
                response = self.create_nf(bm, self.payload(bm, raw))
                self.assertFalse(response.json()['success'])
                self.assertIn('valor_pago_liquido', response.json()['errors'])
        self.assertFalse(m.NF.objects.exists())

    def test_historico_exibe_desconhecido_e_pode_ser_editado_sem_liquido(self):
        nf = self.nf(self.bm(), value='10000')
        page = self.client.get(reverse('detalhe_nf', args=[nf.pk]))
        self.assertContains(page, '<dt>Valor pago líquido</dt><dd>Não informado</dd>', html=True)
        self.assertNotContains(page, 'Diferença entre bruto e líquido')
        data = self.payload(nf.bm)
        data.pop('valor_pago_liquido')
        response = self.client.post(reverse('editar_nf', args=[nf.pk]), data)
        self.assertTrue(response.json()['success'], response.content)
        nf.refresh_from_db()
        self.assertIsNone(nf.valor_pago_liquido)
        self.assertEqual(nf.valor_pago, 10000)

    def test_model_e_sql_rejeitam_valores_invalidos(self):
        nf = self.nf(self.bm(), value='10000')
        for value in (Decimal('-0.01'), Decimal('10000.01'), Decimal('10000.001')):
            with self.subTest(value=value):
                nf.valor_pago_liquido = value
                with self.assertRaises(ValidationError):
                    nf.save()
                with self.assertRaises(IntegrityError), transaction.atomic():
                    m.NF.objects.filter(pk=nf.pk).update(valor_pago_liquido=value)
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute('UPDATE gestao_contratos_nf SET valor_pago_liquido=%s WHERE id=%s', ['?', nf.pk])
        m.NF.objects.filter(pk=nf.pk).update(valor_pago_liquido=9350)
        with self.assertRaises(IntegrityError), transaction.atomic():
            m.NF.objects.filter(pk=nf.pk).update(valor_pago=9349)

    def test_edicao_historico_e_permissoes_de_nf_com_pagamento(self):
        bm = self.bm(value='10000', operational='aprovado', director='aprovado')
        self.assertTrue(self.create_nf(bm, self.payload(bm) | {'financeiro_autorizou': 'on'}).json()['success'])
        nf = m.NF.objects.get(bm=bm)
        self.assertEqual((nf.total_pago, nf.saldo_pendente), (10000, 0))
        url = reverse('editar_nf', args=[nf.pk])
        data = self.payload(bm, '9.000,00') | {'financeiro_autorizou': 'on', 'justificativa_correcao': 'Conferência da NF'}
        for role in ('diretoria', 'gerente_contrato', 'lider_contrato', 'coordenador'):
            self.client.force_login(self.create_user(f'perfil_{role}', role))
            self.assertRedirects(self.client.post(url, data), reverse('home'), fetch_redirect_response=False)
        self.client.force_login(self.finance)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        with self.assertRaises(IntegrityError), transaction.atomic(), financial_audit_context(self.finance, 'Motivo'):
            m.NF.objects.filter(pk=nf.pk).update(valor_pago_liquido=9000)
        self.client.force_login(self.supply)
        before = self.data(historico=True).indicators()
        self.assertTrue(self.client.post(url, data).json()['success'])
        nf.refresh_from_db()
        self.assertEqual((nf.total_pago, nf.saldo_pendente, nf.movimentos.count()), (10000, 0, 1))
        self.assertEqual(before, self.data(historico=True).indicators())
        audit = m.RegistroAuditoria.objects.get(content_type=ContentType.objects.get_for_model(m.NF),
                                               object_id=nf.pk, operacao_financeira='correcao_paga')
        self.assertEqual((audit.usuario, audit.justificativa), (self.supply, 'Conferência da NF'))
        self.assertEqual((audit.estado_anterior['valor_pago_liquido'], audit.estado_posterior['valor_pago_liquido']), (9350, 9000))

    def test_parcial_reprogramacao_os_e_guarda_chuva_independentes_do_liquido(self):
        contract = self.order.contrato
        contract.guarda_chuva = True
        contract.save(update_fields=['guarda_chuva'])
        bm = self.bm(os=True, value='11000', operational='aprovado', director='aprovado')
        self.assertTrue(self.create_nf(bm, self.payload(bm)).json()['success'])
        nf = m.NF.objects.get(bm=bm)
        payment_services.record_payment(nf_id=nf.pk, user=self.finance, valor=4000,
                                        data_pagamento=date(2026, 11, 15), key='parcial')
        payment_services.schedule(nf_id=nf.pk, user=self.finance, valor=6000,
                                   data_prevista=date(2026, 12, 10), motivo='Programação', key='parcela')
        due = date(2026, 12, 20)
        payment_services.renegotiate(nf_id=nf.pk, user=self.finance, novo_vencimento=due,
                                      motivo='Acordo com fornecedor', key='acordo')
        nf.refresh_from_db()
        state = payment_queries.financial_state(nf, today=date(2026, 11, 15))
        self.assertEqual((state['paid'], state['balance'], state['scheduled'], state['due']), (4000, 6000, 6000, due))
        self.assertEqual(state['next_installment'].data_prevista, due)
        self.assertEqual(nf.situacao_liquidacao, 'Parcialmente paga')
        filters = dict(historico=True, contrato=contract, projeto=self.order.cod_projeto, fornecedor=self.supplier)
        before = self.data(**filters).indicators()
        self.assertEqual(tuple(before[k] for k in ('medido', 'faturado', 'pago', 'a_pagar')), (11000, 10000, 4000, 6000))
        nf.valor_pago_liquido = Decimal('0.00')
        with financial_audit_context(self.supply, 'Conferência da NF'):
            nf.save(update_fields=['valor_pago_liquido'])
        self.assertEqual(self.data(**filters).indicators(), before)
        self.assertEqual(payment_queries.financial_state(nf, today=date(2026, 11, 15)), state)
        self.order.refresh_from_db()
        self.assertEqual(self.order.valor_pago, 4000)

    def test_admin_exige_liquido_e_mostra_historico_ausente(self):
        self.supply.is_staff = True
        self.supply.is_superuser = True
        self.supply.save(update_fields=['is_staff', 'is_superuser'])
        self.client.force_login(self.supply)
        url = reverse('admin:gestao_contratos_nf_add')
        bm = self.bm()
        data = self.payload(bm, '') | {'valor_pago': '10000.00', 'contrato': bm.contrato_id, 'evento': bm.evento_id}
        response = self.client.post(url, data)
        self.assertContains(response, 'Informe o valor pago líquido.')
        response = self.client.post(url, data | {'valor_pago_liquido': '9.350,00'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(m.NF.objects.get(bm=bm).valor_pago_liquido, 9350)
        self.nf(self.bm())
        response = self.client.get(reverse('admin:gestao_contratos_nf_changelist'))
        self.assertContains(response, 'Valor pago bruto')
        self.assertContains(response, 'Valor pago líquido')
        self.assertContains(response, 'Não informado')

    def test_excel_preserva_movimentos_e_diferencia_zero_de_ausente(self):
        legacy_bm = self.bm(operational='aprovado', director='aprovado')
        legacy = self.nf(legacy_bm, paid=True)
        zero_bm = self.bm(os=True, value='10000', operational='aprovado', director='aprovado')
        response = self.create_nf(zero_bm, self.payload(zero_bm, '0,00') | {'financeiro_autorizou': 'on'})
        self.assertTrue(response.json()['success'], response.content)
        known = m.NF.objects.get(bm=zero_bm)
        for kind in ('contas', 'pagamentos'):
            response = self.client.get(reverse('relatorio_operacional', args=[kind]), {'historico': 'on'})
            self.assertEqual(response.status_code, 200)
            book = load_workbook(BytesIO(response.content))
            self.addCleanup(book.close)
            headers, *rows = book.worksheets[0].values
            by_id = {row[0]: dict(zip(headers, row)) for row in rows}
            self.assertEqual(by_id[legacy.pk]['Valor pago líquido'], 'Não informado')
            self.assertEqual(by_id[known.pk]['Valor pago bruto'], 10000)
            self.assertEqual(by_id[known.pk]['Valor pago líquido'], 0)
            self.assertEqual(by_id[known.pk]['Valor movimento' if kind == 'pagamentos' else 'Total pago após estornos'], 10000)

    def test_migracao_sqlite_ida_e_volta_com_movimentos_e_auditoria(self):
        result = subprocess.run([sys.executable, '-B', '-m', 'gestao_contratos.integration_checks', 'nf-amount-migration'],
                                cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('nf-amount-migration: OK', result.stdout)

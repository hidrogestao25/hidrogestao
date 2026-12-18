from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import OperationalError, connection
from django.test import Client, override_settings
from django.urls import reverse

from . import models as m
from .tests import BaseUserTestCase


class PrevisaoVolumeTests(BaseUserTestCase):
    def test_previsao_os_com_fronteiras_de_relacionamentos(self):
        director = self.create_user('diretor_volume', 'diretoria')
        supplier = self.create_supplier()
        project = self.create_contract()
        start = date(2026, 1, 1)
        contracts = m.ContratoTerceiros.objects.bulk_create([
            m.ContratoTerceiros(cod_projeto=project, empresa_terceira=supplier,
                guarda_chuva=True, num_contrato=f'CT-VOLUME-{index}', objeto='Volume', status='ativo')
            for index in range(5000)
        ])
        m.OS.objects.bulk_create([
            m.OS(contrato=contract, cod_projeto=project, titulo=f'OS {index}', descricao='Volume',
                valor=Decimal('1.23'), data_prevista_pagamento=start+timedelta(days=index))
            for index, contract in enumerate(contracts)
        ])
        self.client.force_login(director)
        for amount in (500, 999, 1000, 1001, 2000, 5000):
            with self.subTest(related_contracts=amount):
                response = self.client.get(reverse('previsao_pagamentos'), {
                    'data_inicial': start.isoformat(),
                    'data_limite': (start+timedelta(days=amount-1)).isoformat(),
                })
                self.assertEqual(response.status_code, 200)
                rows = response.context['pagamentos']
                self.assertEqual(len(rows), amount)
                self.assertEqual([row['data_prevista'] for row in rows],
                                 [start+timedelta(days=i) for i in range(amount)])
                self.assertEqual(response.context['total_previsto'], Decimal('1.23')*amount)
                self.assertEqual(response.context['total_pago'], Decimal('0'))


class CadastroFiscalConcorrenteTests(BaseUserTestCase):
    def setUp(self):
        self.finance_a = self.create_user('fin_carga_a', 'financeiro')
        self.finance_b = self.create_user('fin_carga_b', 'financeiro')
        self.contract = self.create_supplier_contract(guarda_chuva=True)
        self.order = self.create_os(contrato=self.contract)
        self.bm = m.BM.objects.create(contrato=self.contract, os=self.order, numero_bm=1,
                                     parcela_paga=1, valor_pago=Decimal('200.00'))
        self.url = reverse('cadastrar_nf_os', args=[self.order.pk])
        self.a = Client()
        self.b = Client()
        self.a.force_login(self.finance_a)
        self.b.force_login(self.finance_b)

    def payload(self, client, number):
        page = client.get(self.url, {'bm': self.bm.pk})
        return {'submission_token': page.context['submission_token'], 'bm': self.bm.pk,
                'numero_nf': number, 'serie': 'A', 'tipo_documento': 'nf',
                'data_emissao': '2026-11-18', 'valor_pago': '30,00', 'valor_pago_liquido': '26,00',
                'parcela_paga': 1, 'data_pagamento': '2026-11-18'}

    def test_sessoes_independentes_na_mesma_identidade_fiscal(self):
        first = self.payload(self.a, 'NF-CARGA-1')
        duplicate = self.payload(self.b, 'NF-CARGA-1')
        self.assertTrue(self.a.post(self.url, first).json()['success'])
        response = self.b.post(self.url, duplicate)
        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json()['success'])
        self.assertEqual(m.NF.objects.filter(bm=self.bm).count(), 1)
        self.assertTrue(self.b.post(self.url, self.payload(self.b, 'NF-CARGA-2')).json()['success'])
        self.assertEqual(m.NF.objects.filter(bm=self.bm).count(), 2)

    def test_participacoes_sem_identificador_em_formularios_distintos(self):
        for client in (self.a, self.b):
            self.assertTrue(client.post(self.url, self.payload(client, '')).json()['success'])
        self.assertEqual(m.NF.objects.filter(bm=self.bm).count(), 2)

    def test_rollback_de_cadastro_remove_somente_novo_anexo(self):
        sqlite_error = sqlite3.OperationalError('database is locked')
        sqlite_error.sqlite_errorname = 'SQLITE_BUSY'
        failure = OperationalError('database is locked')
        failure.__cause__ = sqlite_error
        data = self.payload(self.a, 'NF-ROLLBACK')
        data['arquivo_nf'] = SimpleUploadedFile('nova.pdf', b'%PDF-1.4\n%%EOF\n', content_type='application/pdf')
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            old_file = Path(media) / 'existente.pdf'
            old_file.write_bytes(b'%PDF-1.4\n%%EOF\n')
            with patch('gestao_contratos.views.sync_paid_total', side_effect=failure):
                response = self.a.post(self.url, data)
            self.assertEqual(response.status_code, 409)
            self.assertFalse(m.NF.objects.filter(bm=self.bm).exists())
            self.assertEqual([path for path in Path(media).rglob('*') if path.is_file()], [old_file])

    def test_notificacoes_do_evento_apenas_apos_cadastro_confirmado(self):
        event = self.create_event(contrato=self.contract, empresa_terceira=self.contract.empresa_terceira)
        self.bm = m.BM.objects.create(contrato=self.contract, evento=event, numero_bm=2,
                                     parcela_paga=1, valor_pago=Decimal('200.00'))
        self.url = reverse('cadastrar_nf', args=[event.pk])
        first = self.payload(self.a, 'NF-NOTIFICACAO')
        duplicate = self.payload(self.b, 'NF-NOTIFICACAO')
        with patch('gestao_contratos.views.send_mail') as notify:
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                self.assertTrue(self.a.post(self.url, first).json()['success'])
                self.assertFalse(self.b.post(self.url, duplicate).json()['success'])
                notify.assert_not_called()
            self.assertEqual(len(callbacks), 1)
            self.assertEqual(notify.call_count, 2)


class GuardasConexaoTests(BaseUserTestCase):
    def test_guarda_financeira_permanece_apos_wrapper_temporario(self):
        from .financial_audit import guard_writes

        other = connection.copy()

        def temporary(execute, sql, params, many, context):
            return execute(sql, params, many, context)

        try:
            with other.execute_wrapper(temporary):
                other.ensure_connection()
                self.assertEqual(other.execute_wrappers, [guard_writes, temporary])
                with other.cursor() as cursor:
                    self.assertEqual(cursor.execute('SELECT 1').fetchone(), (1,))
            self.assertEqual(other.execute_wrappers, [guard_writes])
        finally:
            if other.connection is not None:
                other.connection.close()


class ConfiguracaoSLARequestTests(BaseUserTestCase):
    def test_reutiliza_somente_na_requisicao_e_inclui_feriados_vazios(self):
        from .views import build_holiday_date_set, get_sla_config_map, reuse_sla_configuration

        @reuse_sla_configuration
        def read_twice():
            with self.assertNumQueries(2):
                holidays = build_holiday_date_set()
                config = get_sla_config_map()
                self.assertIs(build_holiday_date_set(), holidays)
                self.assertIs(get_sla_config_map(), config)
            return holidays

        self.assertEqual(read_twice(), set())
        day = date(2026, 12, 23)
        m.Feriado.objects.create(nome='Feriado do teste', data=day)
        self.assertEqual(read_twice(), {day})

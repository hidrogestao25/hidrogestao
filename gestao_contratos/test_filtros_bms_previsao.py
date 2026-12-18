"""Filtros da tabela e exportações seguem fornecedor financeiro e decisão vigente."""
from io import BytesIO
from unittest.mock import patch
import zipfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import load_workbook

from . import models as m, bm_cycles as cycles
from . import test_bm_cycles as fixtures
from .tests import BaseUserTestCase


class FiltrosBMsPrevisaoTests(BaseUserTestCase):
    def setUp(self):
        fixtures.CiclosBMTests.setUp(self)
        self.other_supplier=self.create_supplier('Outro fornecedor da previsão')
        self.contracts[1].empresa_terceira=self.other_supplier;self.contracts[1].save()
        self.params={'data_inicial':'2026-11-01','data_limite':'2026-11-30'}
        mock=patch('gestao_contratos.views.plot',return_value='');mock.start();self.addCleanup(mock.stop)

    def bm(self, **extra):
        extra.setdefault('operational','aprovado')
        extra.setdefault('numero_bm',m.BM.objects.count()+1)
        return fixtures.CiclosBMTests.bm(self,**extra)

    def forecast(self, **params):
        return self.client.get(reverse('previsao_pagamentos'),self.params|params)

    def ids(self, **params):
        response=self.forecast(**params)
        self.assertEqual(response.status_code,200)
        return {b.pk for b in response.context['bms']}

    def test_todos_tres_status_combinacao_e_totais_nos_tres_perfis(self):
        approved=self.bm(director='aprovado',value='10')
        pending=self.bm(os=True,value='20')
        rejected=self.bm(director='reprovado',value='30')
        other=self.bm(index=1,director='aprovado',value='40')
        for user in (self.finance,self.supply,self.director):
            self.client.force_login(user)
            self.assertEqual(self.ids(),{approved.pk,pending.pk,rejected.pk,other.pk})
            self.assertEqual(self.ids(situacao_pagamento_bm='aprovado'),{approved.pk,other.pk})
            self.assertEqual(self.ids(situacao_pagamento_bm='pendente'),{pending.pk})
            self.assertEqual(self.ids(situacao_pagamento_bm='reprovado'),{rejected.pk})
            response=self.forecast(fornecedor_bm=self.supplier.pk,situacao_pagamento_bm='aprovado')
            self.assertEqual([b.pk for b in response.context['bms']],[approved.pk])
            self.assertEqual(response.context['total_bm_pago'],10)
            self.assertEqual(response.context['total_bm_previsto'],60000)
            self.assertContains(response,'name="fornecedor_bm"')
            self.assertContains(response,'Sem aprovação de pagamento')
            self.assertIn('fornecedor_bm=',response.context['bm_export_query'])
            self.assertIn('situacao_pagamento_bm=aprovado',response.context['bm_export_query'])

    def test_tabela_exige_uma_aprovacao_e_filtra_a_decisao_da_diretoria(self):
        self.bm(index=1, operational='pendente', value='100')
        self.bm(operational='reprovado', director='reprovado', value='200')
        leader = self.bm(operational='pendente', status_coordenador='aprovado', value='10')
        director = self.bm(os=True, operational='pendente', director='aprovado', value='20')
        rejected = self.bm(director='reprovado', value='30')

        self.assertEqual(self.ids(), {leader.pk, director.pk, rejected.pk})
        self.assertEqual(self.ids(situacao_pagamento_bm='pendente'), {leader.pk})
        self.assertEqual(self.ids(situacao_pagamento_bm='aprovado'), {director.pk})
        self.assertEqual(self.ids(situacao_pagamento_bm='reprovado'), {rejected.pk})
        response = self.forecast()
        self.assertEqual(response.context['total_bm_pago'], 60)
        self.assertEqual(list(response.context['bm_filter_form'].fields['fornecedor_bm'].queryset), [self.supplier])
        self.assertContains(response, 'Aprovação do pagamento pela Diretoria')
        exported = self.client.get(reverse('exportar_bms_previsao_excel'), self.params)
        self.assertEqual(exported.status_code, 200)
        with BytesIO(exported.content) as buffer:
            book = load_workbook(buffer, read_only=True, data_only=True)
            try:
                rows = book['Boletins de Medição'].iter_rows(min_row=2, values_only=True)
                self.assertEqual(sorted(row[7] for row in rows), [10, 20, 30])
            finally:
                book.close()

    def test_fornecedor_compartilhado_segue_contrato_financeiro_e_nao_documental(self):
        shared=self.bm(index=1,evento=self.events[0],director='aprovado')
        self.assertEqual(self.ids(fornecedor_bm=self.supplier.pk),{shared.pk})
        self.assertNotIn(self.other_supplier.pk,self.forecast().context['bm_filter_form'].fields['fornecedor_bm'].queryset.values_list('pk',flat=True))

    def test_escopo_de_acesso_vale_para_opcoes_e_resultados(self):
        visible=self.bm();self.bm(index=1)
        manager=self.create_user('filtro_bm_gerente','gerente_lider')
        center=self.create_center('FILTRO','Filtro');manager.centros.add(center);self.coord.centros.add(center)
        self.client.force_login(manager)
        response=self.forecast()
        self.assertEqual({b.pk for b in response.context['bms']},{visible.pk})
        self.assertEqual(list(response.context['bm_filter_form'].fields['fornecedor_bm'].queryset),[self.supplier])
        export=self.client.get(reverse('exportar_bms_previsao_excel'),self.params|{'fornecedor_bm':self.other_supplier.pk})
        self.assertEqual(export.status_code,400)

    def test_sem_resultados_mantem_controles_e_limpar_filtros_retorna_todos(self):
        approved=self.bm(director='aprovado')
        response=self.forecast(situacao_pagamento_bm='reprovado',fornecedor_bm=self.supplier.pk)
        self.assertEqual(response.context['bms'],[])
        self.assertContains(response,'name="fornecedor_bm"')
        self.assertContains(response,'Pagamento reprovado')
        self.assertEqual(self.ids(fornecedor_bm='',situacao_pagamento_bm=''),{approved.pk})

    def test_valores_invalidos_nao_ampliam_consulta_ou_exportacoes(self):
        self.bm()
        for params in ({'situacao_pagamento_bm':'forjado'},{'fornecedor_bm':'invalido'},{'fornecedor_bm':'999999'}):
            response=self.forecast(**params)
            self.assertEqual(response.context['bms'],[])
            self.assertTrue(response.context['bm_filter_form'].errors)
            for url in ('exportar_bms_previsao_excel','download_bms_aprovados'):
                self.assertEqual(self.client.get(reverse(url),self.params|params).status_code,400)

    def test_excel_e_zip_preservam_selecao_e_zip_exige_aprovacao_operacional(self):
        def file(name):return SimpleUploadedFile(name,b'%PDF-1.4\n'+name.encode(),content_type='application/pdf')
        approved=self.bm(director='aprovado',value='10',arquivo_bm=file('aprovado.pdf'))
        self.bm(director='reprovado',value='20',arquivo_bm=file('reprovado.pdf'))
        self.bm(index=1,director='aprovado',value='30',arquivo_bm=file('outro.pdf'))
        self.bm(director='aprovado',operational='pendente',value='40',arquivo_bm=file('sem-operacional.pdf'))
        params=self.params|{'fornecedor_bm':self.supplier.pk,'situacao_pagamento_bm':'aprovado'}
        response=self.client.get(reverse('exportar_bms_previsao_excel'),params)
        self.assertEqual(response.status_code,200)
        book=load_workbook(BytesIO(response.content),read_only=True,data_only=True)
        rows=list(book['Boletins de Medição'].iter_rows(min_row=2,values_only=True))
        self.assertEqual(sorted(row[7] for row in rows),[10,40])
        criteria=dict(book['Critérios'].iter_rows(min_row=2,values_only=True))
        self.assertEqual(criteria['Fornecedor dos BMs'],self.supplier.nome)
        self.assertEqual(criteria['Aprovação do pagamento pela Diretoria'],'Pagamento aprovado')
        book.close()
        response=self.client.get(reverse('download_bms_aprovados'),params)
        self.assertEqual(response.status_code,200)
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            self.assertEqual(len(archive.namelist()),1)
            self.assertIn(f'_BM{approved.numero_bm}_',archive.namelist()[0])

    def test_decisao_vigente_pendente_e_preservada_nao_confunde_com_liberacao(self):
        bm=self.bm(director='aprovado',value='50000')
        fixtures.CiclosBMTests.assign(self,bm)
        fixtures.CiclosBMTests.process(self,bm)
        self.params={'data_inicial':'2026-12-01','data_limite':'2026-12-31'}
        # A aprovação original não autoriza automaticamente um novo ciclo estrito.
        self.assertEqual(self.ids(situacao_pagamento_bm='pendente'),{bm.pk})
        self.assertEqual(self.ids(situacao_pagamento_bm='aprovado'),set())
        with self.settings(FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=False):
            self.assertEqual(self.ids(situacao_pagamento_bm='aprovado'),{bm.pk})
        with self.settings(FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=False):
            self.assertEqual(self.ids(situacao_pagamento_bm='pendente'),{bm.pk})

"""Previsão por data vigente do BM, independente das datas das aprovações."""
from datetime import date, datetime
from io import BytesIO
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from . import models as m, views, bm_cycles as cycles
from . import test_financeiro_fase2 as fixtures
from .tests import BaseUserTestCase


@override_settings(FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=False)
class PrevisaoDataPagamentoTests(BaseUserTestCase):
    setUp = fixtures.FinanceiroFase2Tests.setUp

    def bm(self, day=date(2026,12,21), approval=date(2026,10,23), **extra):
        return fixtures.FinanceiroFase2Tests.bm(self, data_pagamento=day,
            data_aprovacao_gerente=timezone.make_aware(datetime.combine(approval,datetime.min.time())) if approval else None,
            operational=extra.pop('operational','aprovado'), **extra)

    def ids(self, user=None, **extra):
        return set(views.forecast_bms(user or self.finance,date(2026,11,25),date(2026,12,21),**extra).values_list('pk',flat=True))

    def test_evento410_entra_por_pagamento_e_411_sai_apesar_da_aprovacao_recente(self):
        included=self.bm()
        excluded=self.bm(date(2026,1,26),date(2026,12,2),os=True)
        for actor in (self.finance,self.supply,self.create_user('data_bm_diretoria','diretoria')):
            self.assertEqual(self.ids(actor),{included.pk})
        self.assertNotIn(excluded.pk,self.ids())

    def test_intervalo_inclusivo_nao_usa_data_do_evento_ou_aprovacao(self):
        first=self.bm(date(2026,11,25));last=self.bm()
        self.bm(date(2026,11,24));self.bm(date(2026,12,22))
        self.events[0].data_prevista_pagamento=date(2026,12,21);self.events[0].save()
        self.assertEqual(self.ids(),{first.pk,last.pk})

    def test_status_nao_define_periodo_e_zip_mantem_filtro_de_aprovados(self):
        approved=self.bm()
        pending=self.bm(approval=None,operational='pendente')
        rejected=self.bm(operational='reprovado')
        self.assertEqual(self.ids(),{approved.pk,pending.pk,rejected.pk})
        self.assertEqual(self.ids(approved_only=True),{approved.pk})

    def test_reprogramacao_prevalece_e_nao_repete_bm_no_periodo_original(self):
        for day in (date(2026,12,21),date(2027,1,26)):
            m.CalendarioPagamento.objects.create(data_pagamento=day)
        returned=self.bm(date(2026,11,24))
        with patch('gestao_contratos.bm_cycles.timezone.localdate',return_value=date(2026,11,25)):
            cycles.process_bm(returned.pk,self.finance,reprogram_only=True)
        moved=self.bm()
        with patch('gestao_contratos.bm_cycles.timezone.localdate',return_value=date(2026,12,22)):
            cycles.process_bm(moved.pk,self.supply,reprogram_only=True)
        self.assertEqual(self.ids(),{returned.pk})
        self.assertNotIn(returned.pk,set(views.forecast_bms(self.finance,date(2026,11,1),date(2026,11,24)).values_list('pk',flat=True)))
        self.assertEqual(m.CicloPagamentoBM.objects.filter(bm=returned).count(),2)

    def test_ciclo_inicial_historico_nao_substitui_data_atual_do_bm(self):
        bm=self.bm(date(2026,11,24))
        with patch('gestao_contratos.bm_cycles.timezone.localdate',return_value=date(2026,11,20)):
            cycles.process_bm(bm.pk,self.finance)
        bm.data_pagamento=date(2026,12,21);bm.save()
        self.assertEqual(self.ids(),{bm.pk})
        self.assertEqual(m.CicloPagamentoBM.objects.get(bm=bm).data_prevista,date(2026,11,24))

    def test_pagina_excel_totais_rotulos_e_escopo_usam_mesmo_criterio(self):
        included=self.bm(value='123')
        self.bm(date(2026,1,26),date(2026,12,2),value='456')
        other=self.bm(index=1,value='789')
        params={'data_inicial':'2026-11-25','data_limite':'2026-12-21'}
        response=self.client.get(reverse('previsao_pagamentos'),params)
        self.assertEqual({b.pk for b in response.context['bms']},{included.pk,other.pk})
        self.assertEqual(response.context['total_bm_pago'],912)
        self.assertContains(response,'Data de pagamento do BM')
        self.assertNotContains(response,'Data de Aprovação Operacional')
        export=self.client.get(reverse('exportar_bms_previsao_excel'),params)
        book=load_workbook(BytesIO(export.content),read_only=True,data_only=True)
        self.assertEqual(sum(row[7] for row in book['Boletins de Medição'].iter_rows(min_row=2,values_only=True)),912)
        self.assertEqual(dict(book['Critérios'].iter_rows(min_row=2,values_only=True))['Filtro de BMs'],'Data de pagamento do BM (programação vigente)')
        manager=self.create_user('data_bm_gerente_lider','gerente_lider')
        center=self.create_center('DATA','Escopo');manager.centros.add(center);self.coord.centros.add(center)
        self.assertEqual(self.ids(manager),{included.pk})

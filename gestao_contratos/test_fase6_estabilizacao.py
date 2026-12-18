"""Caracterização de histórico e gráficos em dados sintéticos."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from plotly.offline import get_plotlyjs, plot

from . import models as m, test_financeiro_fase2 as fixtures
from .tests import BaseUserTestCase


class HistoricoComEmpateTests(BaseUserTestCase):
    def test_timestamp_define_cronologia_e_pk_desempata_insercoes(self):
        instante = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)
        base = m.RegistroAuditoria.objects.filter(
            content_type=ContentType.objects.get_for_model(m.BM),
            object_id=1, operacao_financeira="medicao_recebimento_bm",
        )
        criacao = base.create(content_type_id=ContentType.objects.get_for_model(m.BM).pk,
                              object_id=1, operacao_financeira="medicao_recebimento_bm",
                              data_hora=instante, acao="criado", estado_posterior={"nota": "Medição"},
                              modelo="BM", representacao_objeto="BM sintético")
        base.create(content_type_id=criacao.content_type_id,
                    object_id=1, operacao_financeira="medicao_recebimento_bm",
                    data_hora=instante, acao="atualizado", estado_anterior=criacao.estado_posterior,
                    modelo="BM", representacao_objeto="BM sintético")
        self.assertEqual(base.filter(data_hora=instante).count(), 2)
        self.assertEqual(m.RegistroAuditoria._meta.ordering, ["-data_hora"])
        self.assertIn(base.first().estado_posterior, (None, {"nota": "Medição"}))
        self.assertIsNone(base.order_by("-data_hora", "-pk").first().estado_posterior)

        retroativo = base.create(content_type_id=criacao.content_type_id,
                                 object_id=1, operacao_financeira="medicao_recebimento_bm",
                                 data_hora=instante - timedelta(days=1), acao="atualizado",
                                 modelo="BM", representacao_objeto="BM sintético")
        self.assertEqual(base.order_by("-pk").first().pk, retroativo.pk)
        self.assertNotEqual(base.order_by("-data_hora", "-pk").first().pk, retroativo.pk)


class GraficosContratoTests(BaseUserTestCase):
    setUp = fixtures.FinanceiroFase2Tests.setUp
    bm = fixtures.FinanceiroFase2Tests.bm
    nf = fixtures.FinanceiroFase2Tests.nf

    def test_detalhe_preserva_series_de_planejamento_e_caixa(self):
        bm = self.bm(operational="aprovado", director="aprovado")
        self.nf(bm, value="42.25", paid=True, day=date(2026, 11, 18))
        url = reverse("contrato_fornecedor_detalhe", args=[self.contracts[0].pk])
        with patch("gestao_contratos.views.plot", wraps=plot) as plotagem:
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(plotagem.call_count, 2)
        acumulado, comparativo = (call.args[0] for call in plotagem.call_args_list)
        self.assertEqual(list(acumulado.data[0].y), [Decimal("60000.00"), Decimal("60350.00")])
        self.assertEqual(list(acumulado.data[1].y), [Decimal("42.25")])
        self.assertEqual(list(comparativo.data[0].y), [Decimal("1000.00"), Decimal("60000.00"), Decimal("42.25")])
        self.assertContains(response, 'class="plotly-graph-div"', count=2)
        self.assertEqual(response.content.count(get_plotlyjs().encode()), 1)

    def test_detalhe_sem_dados_para_o_grafico_acumulado(self):
        contrato = self.create_supplier_contract(cod_projeto=self.projects[0], num_contrato="SEM-GRAFICO")
        url = reverse("contrato_fornecedor_detalhe", args=[contrato.pk])
        response = self.client.get(url)
        self.assertContains(response, "Não há nenhuma previsão ou pagamento cadastrado.")
        self.assertContains(response, 'class="plotly-graph-div"', count=1)
        self.assertIn(get_plotlyjs(), response.context["comparativo_div"])

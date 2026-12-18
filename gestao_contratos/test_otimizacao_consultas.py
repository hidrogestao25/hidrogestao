"""Caracterização da previsão e da renderização das listas operacionais."""
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import models as m, payment_services, test_financeiro_fase2 as fixtures
from .tests import BaseUserTestCase


class OtimizacaoConsultasTests(BaseUserTestCase):
    setUp = fixtures.FinanceiroFase2Tests.setUp
    bm = fixtures.FinanceiroFase2Tests.bm
    nf = fixtures.FinanceiroFase2Tests.nf
    periodo = {"data_inicial": "2026-11-01", "data_limite": "2026-11-30"}

    def test_previsao_conserva_valores_atribuicao_e_series_de_guarda_chuva(self):
        contrato = self.contracts[0]
        contrato.guarda_chuva = True
        contrato.save()
        self.order.cod_projeto = self.projects[1]
        self.order.coordenador = None
        self.order.lider_contrato = self.leader
        self.order.save()
        self.coord.centros.add(self.create_center("B", "Centro B"), self.create_center("A", "Centro A"))

        bm_evento = self.bm(operational="aprovado", director="aprovado", value="80.10")
        bm_os = self.bm(os=True, operational="aprovado", director="aprovado", value="90.20")
        nota = self.nf(bm_evento, value="50.05", paid=True)
        self.nf(bm_os, value="12.34", paid=True, day=date(2026, 11, 23))
        payment_services.reverse_payment(
            movement_id=nota.movimentos.get().pk, user=self.supply, valor=Decimal("0.01"),
            data_estorno=date(2026, 11, 16), motivo="Caracterização", key="previsao-estorno",
        )
        models = (m.BM, m.NF, m.PagamentoNF, m.RegistroAuditoria)
        before = [list(model.objects.order_by("pk").values()) for model in models]
        mail_count = len(mail.outbox)

        with patch("gestao_contratos.views.plot", return_value="<div>Gráfico de referência</div>") as plot:
            response = self.client.get(reverse("previsao_pagamentos"), self.periodo)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "gestao_contratos/previsao_pagamentos.html")
        context = response.context
        self.assertEqual((context["total_previsto"], context["total_pago"], context["nf_paid_total"]),
                         (Decimal("100350.00"), Decimal("62.38"), Decimal("62.38")))
        self.assertEqual((context["total_bm_pago"], context["total_bm_previsto"]),
                         (Decimal("170.30"), Decimal("60350.00")))
        self.assertEqual([bm.pk for bm in context["bms"]], [bm_os.pk, bm_evento.pk])
        self.assertEqual([(row["tipo"], row["projeto"], row["valor_pago"]) for row in context["pagamentos"]],
                         [("Evento", self.projects[1].cod_projeto, Decimal("0.00")),
                          ("Evento", self.projects[0].cod_projeto, Decimal("50.04")),
                          ("OS", self.projects[1].cod_projeto, Decimal("12.34"))])

        series = {
            call.args[0].layout.title.text: {trace.name: tuple(trace.y) for trace in call.args[0].data}
            for call in plot.call_args_list
        }
        self.assertEqual(series["Pagamentos Previstos x Pagos (Eventos + OS por Projeto, por mês)"],
                         {self.projects[0].cod_projeto: (Decimal("60000.00"), Decimal("50.04")),
                          self.projects[1].cod_projeto: (Decimal("40350.00"), Decimal("12.34"))})
        self.assertEqual(series["Pagamentos Previstos x Pagos (Eventos + OS por Líder de Contrato, por mês)"],
                         {self.leader.get_full_name(): (Decimal("60000.00"), Decimal("50.04")),
                          self.other.get_full_name(): (Decimal("40350.00"), Decimal("12.34"))})
        self.assertEqual(series["Pagamentos Previstos x Pagos por Centro (centros dos Líderes Técnicos)"],
                         {"Centro A (A)": (Decimal("30000.00"), Decimal("25.02")),
                          "Centro B (B)": (Decimal("30000.00"), Decimal("25.02")),
                          "Sem Centro": (Decimal("40350.00"), Decimal("12.34"))})
        self.assertEqual([list(model.objects.order_by("pk").values()) for model in models], before)
        self.assertEqual(len(mail.outbox), mail_count)

    def test_previsao_preserva_redirecionamento_e_escopo_por_grupo(self):
        bm_local = self.bm(operational="aprovado")
        bm_externo = self.bm(index=1, operational="aprovado")
        center = self.create_center("ESC", "Escopo")
        self.coord.centros.add(center)
        url = reverse("previsao_pagamentos")
        self.client.logout()
        self.assertRedirects(self.client.get(url), reverse("login") + "?next=" + url,
                             fetch_redirect_response=False)

        for group in [value for value, _ in m.User.GRUPOS_CHOICES] + [None]:
            with self.subTest(grupo=group):
                user = self.create_user(f"escopo_{group}", group)
                if group is None:
                    user.is_staff = user.is_superuser = True
                    user.save(update_fields=["is_staff", "is_superuser"])
                user.centros.add(center)
                self.client.force_login(user)
                with patch("gestao_contratos.views.plot", return_value=""):
                    response = self.client.get(url, self.periodo)
                if group in {"suprimento", "financeiro", "diretoria", "gerente_contrato"}:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual([bm.pk for bm in response.context["bms"]], [bm_externo.pk, bm_local.pk])
                elif group in {"gerente", "gerente_lider"}:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual([bm.pk for bm in response.context["bms"]], [bm_local.pk])
                    self.assertEqual({row["projeto"] for row in response.context["pagamentos"]},
                                     {self.projects[0].cod_projeto})
                else:
                    self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)

    def test_listas_preservam_relacoes_nulas_filtro_e_paginacao(self):
        projeto = self.projects[0]
        projeto.coordenadores.add(self.create_user("coord_adicional", "coordenador"))
        for i in range(11):
            item = self.create_contract(codigo=f"PAGINA-{i:02}", cliente=projeto.cliente)
            item.data_inicio = date(2026, 11, i + 1)
            item.save(update_fields=["data_inicio"])

        response = self.client.get(reverse("lista_contratos"), {"search": "PAGINA", "page": "2"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].paginator.count, 11)
        self.assertEqual([item.cod_projeto for item in response.context["page_obj"]], ["PAGINA-00"])
        self.assertContains(response, projeto.cliente.nome)

        response = self.client.get(reverse("lista_contratos"), {"search": projeto.cod_projeto})
        self.assertContains(response, self.coord.get_full_name())
        self.assertContains(response, "Coord_adicional")
        response = self.client.get(reverse("lista_contratos_fornecedores"), {"search": projeto.cod_projeto})
        self.assertEqual([item.pk for item in response.context["page_obj"]], [self.contracts[0].pk])
        self.assertContains(response, self.supplier.nome)
        self.assertContains(response, projeto.cliente.nome)

        response = self.client.get(reverse("lista_ordens_servico"), {"search": self.order.titulo})
        self.assertEqual([item.pk for item in response.context["page_obj"]], [self.order.pk])
        self.assertContains(response, projeto.cliente.nome)

    def test_consultas_da_previsao_nao_crescem_com_as_mesmas_relacoes(self):
        self.coord.centros.add(self.create_center("SQL", "Centro de referência"))
        route = reverse("previsao_pagamentos")
        payment_day = date(2026, 11, 19)

        with patch("gestao_contratos.views.plot", return_value=""):
            self.client.get(route, self.periodo)
            with CaptureQueriesContext(connection) as small:
                before = self.client.get(route, self.periodo)
            for i in range(24):
                evento = self.create_event(contrato=self.contracts[0])
                evento.data_prevista_pagamento = payment_day
                evento.save(update_fields=["data_prevista_pagamento"])
                self.create_os(contrato=self.contracts[0], titulo=f"OS {i}", data_prevista_pagamento=payment_day)
            with CaptureQueriesContext(connection) as large:
                after = self.client.get(route, self.periodo)

        self.assertEqual(before.status_code, 200)
        self.assertEqual(after.status_code, 200)
        self.assertEqual(len(after.context["pagamentos"]) - len(before.context["pagamentos"]), 48)
        self.assertLessEqual(len(large), len(small) + 4)

from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth.models import Group
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook, Workbook
import zipfile

from .models import (
    AditivoContratoTerceiro,
    AvaliacaoFornecedor,
    CalendarioPagamento,
    CentroDeTrabalho,
    Cliente,
    BM,
    ConfiguracaoSLA,
    Contrato,
    ContratoTerceiros,
    DocumentoBM,
    DocumentoContratoTerceiro,
    EmpresaTerceira,
    Evento,
    NF,
    NFCliente,
    OS,
    PropostaFornecedor,
    RegistroAuditoria,
    SolicitacaoContrato,
    SolicitacaoOrdemServico,
    SolicitacaoProspeccao,
    ShortenedUploadPath,
)
from .forms import (
    BMForm,
    ClienteForm,
    ContratoFornecedorForm,
    ContratoForm,
    EventoEntregaForm,
    FornecedorForm,
    NFClienteForm,
    NFForm,
    OrdemServicoForm,
    RegistroEntregaOSForm,
    SolicitacaoContratoForm,
    SolicitacaoGuardaChuvaForm,
    SolicitacaoProspeccaoForm,
)
from .views import (
    build_supply_user_indicator_rows,
    build_weekly_supply_report,
    can_user_adjust_rejected_contract_request,
    can_user_edit_contract_request,
    can_user_request_contract_addendum,
    can_supply_regress_supplier_approval,
    can_user_manage_event_delivery,
    can_user_manage_os_delivery,
    can_user_manage_supplier_choice,
    can_user_view_event_delivery_details,
    calculate_timeline_progress_percent,
    criar_contrato_se_aprovado,
    criar_contrato_se_aprovado_minuta,
    format_request_line,
    get_gerente_contrato_action_groups,
    get_responsible_groups_for_sla_item,
    get_week_ranges,
    get_signed_files_pending_status,
    get_next_timeline_index,
    _group_emails,
    is_request_concluded,
    normalize_email_text,
    send_mail as app_send_mail,
    send_request_notification_to_management,
    user_has_gerente_contrato_role,
    user_shares_center_with_coordinator,
)


def xlsx_fixture():
    buffer = BytesIO()
    Workbook().save(buffer)
    return buffer.getvalue()


User = get_user_model()


# Regressões existentes conservam a política definitiva; a carga histórica é
# exercitada separadamente com override_settings nos testes específicos.
@override_settings(FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL=True, FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA=True,
                   FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO=True, FINANCEIRO_PERMITIR_REPROGRAMACAO_ANTECIPADA=False)
class BaseUserTestCase(TestCase):
    def seed_legacy_origin_payments(self):
        """Somente fixtures: os antigos valores esperados agora têm NF e abertura explícita."""
        from .payment_context import ledger_context
        for model,field in ((Evento,'evento'),(OS,'os')):
            for origin in model.objects.filter(valor_pago__gt=0):
                if NF.objects.filter(**{field:origin}).exists():continue
                contract=origin.contrato_terceiro if field=='evento' else origin.contrato
                if not contract:continue
                bm=BM.objects.create(contrato=contract,**{field:origin},numero_bm=999,parcela_paga=1,
                    valor_pago=origin.valor_pago,status_gerente='aprovado',aprovacao_pagamento='aprovado')
                with ledger_context(legacy=True):
                    NF.objects.create(contrato=contract,**{field:origin},bm=bm,parcela_paga=1,
                        valor_pago=origin.valor_pago,data_pagamento=origin.data_pagamento or timezone.localdate(),financeiro_autorizou=True)

    def create_user(self, username, grupo, password="senha123", email=None):
        return User.objects.create_user(
            username=username,
            password=password,
            grupo=grupo,
            email=f"{username}@example.com" if email is None else email,
            first_name=username.capitalize(),
        )

    def create_center(self, codigo="CT1", nome="Centro 1"):
        return CentroDeTrabalho.objects.create(codigo=codigo, nome=nome)

    def create_client(self, nome="Cliente Teste", cpf_cnpj=None):
        if cpf_cnpj is None:
            cpf_cnpj = f"00.000.000/0001-{Cliente.objects.count() + 1:02d}"
        return Cliente.objects.create(nome=nome, cpf_cnpj=cpf_cnpj)

    def create_contract(
        self,
        codigo="PRJ-001",
        cliente=None,
        coordenador=None,
        lider_contrato=None,
        valor_total=Decimal("1000.00"),
    ):
        return Contrato.objects.create(
            cod_projeto=codigo,
            cliente=cliente or self.create_client(),
            coordenador=coordenador,
            lider_contrato=lider_contrato,
            valor_total=valor_total,
            objeto="Objeto do contrato",
            status="ativo",
        )

    def create_supplier(self, nome="Fornecedor Teste", cpf_cnpj=None):
        if cpf_cnpj is None:
            cpf_cnpj = f"11.111.111/0001-{EmpresaTerceira.objects.count() + 1:02d}"
        email_base = nome.lower().replace(" ", "")
        return EmpresaTerceira.objects.create(
            nome=nome,
            cpf_cnpj=cpf_cnpj,
            informacoes_bancarias="Banco XPTO",
            email=f"{email_base}{EmpresaTerceira.objects.count() + 1}@example.com",
        )

    def create_supplier_contract(
        self,
        cod_projeto=None,
        empresa_terceira=None,
        coordenador=None,
        lider_contrato=None,
        guarda_chuva=False,
        status="ativo",
        num_contrato="CT-001",
    ):
        return ContratoTerceiros.objects.create(
            cod_projeto=cod_projeto or self.create_contract(),
            empresa_terceira=empresa_terceira or self.create_supplier(),
            coordenador=coordenador,
            lider_contrato=lider_contrato,
            guarda_chuva=guarda_chuva,
            num_contrato=num_contrato,
            objeto="Objeto contrato fornecedor",
            status=status,
        )

    def create_os_request(
        self,
        contrato=None,
        solicitante=None,
        lider_contrato=None,
        coordenador=None,
        titulo="OS Solicitada",
        status="pendente_gerente",
        data_prevista_pagamento=None,
    ):
        contrato = contrato or self.create_supplier_contract(guarda_chuva=True)
        return SolicitacaoOrdemServico.objects.create(
            contrato=contrato,
            cod_projeto=contrato.cod_projeto,
            solicitante=solicitante or lider_contrato or self.create_user("solicitante_os", "lider_contrato"),
            lider_contrato=lider_contrato,
            coordenador=coordenador or contrato.referencia_coordenador or contrato.coordenador,
            titulo=titulo,
            descricao="Descrição da solicitação de OS",
            valor_previsto=Decimal("250.00"),
            data_prevista_pagamento=data_prevista_pagamento or date(2026, 4, 25),
            prazo_execucao=date(2026, 4, 30),
            status=status,
        )

    def create_os(
        self,
        contrato=None,
        solicitacao=None,
        coordenador=None,
        lider_contrato=None,
        titulo="OS Cadastrada",
        status="em_execucao",
        prazo_execucao=None,
        data_prevista_pagamento=None,
    ):
        contrato = contrato or self.create_supplier_contract(guarda_chuva=True)
        return OS.objects.create(
            contrato=contrato,
            solicitacao=solicitacao,
            cod_projeto=contrato.cod_projeto,
            coordenador=coordenador or contrato.referencia_coordenador or contrato.coordenador,
            lider_contrato=lider_contrato or contrato.referencia_lider_contrato or contrato.lider_contrato,
            titulo=titulo,
            descricao="Descrição da OS",
            valor=Decimal("350.00"),
            data_prevista_pagamento=data_prevista_pagamento or date(2026, 4, 25),
            prazo_execucao=prazo_execucao or date(2026, 4, 20),
            status=status,
        )

    def create_event(
        self,
        contrato=None,
        prospeccao=None,
        empresa_terceira=None,
        data_prevista=None,
        realizado=False,
    ):
        contrato = contrato or self.create_supplier_contract()
        empresa_terceira = empresa_terceira or contrato.empresa_terceira
        return Evento.objects.create(
            contrato_terceiro=contrato,
            prospeccao=prospeccao,
            empresa_terceira=empresa_terceira,
            descricao="Entrega prevista",
            data_prevista=data_prevista or date(2026, 4, 18),
            valor_previsto=Decimal("500.00"),
            realizado=realizado,
        )


class UppercaseNormalizationTests(BaseUserTestCase):
    def test_cliente_e_salvo_em_maiusculas(self):
        cliente = Cliente.objects.create(
            nome="Clínica São José",
            razao_social="Clínica são josé ltda",
            cpf_cnpj="00.000.000/0001-99",
            endereco="Rua das flores, 123",
            ponto_focal="João da Silva",
            observacao="cliente estratégico",
        )

        self.assertEqual(cliente.nome, "CLÍNICA SÃO JOSÉ")
        self.assertEqual(cliente.razao_social, "CLÍNICA SÃO JOSÉ LTDA")
        self.assertEqual(cliente.endereco, "RUA DAS FLORES, 123")
        self.assertEqual(cliente.ponto_focal, "JOÃO DA SILVA")
        self.assertEqual(cliente.observacao, "CLIENTE ESTRATÉGICO")

    def test_fornecedor_e_salvo_em_maiusculas(self):
        fornecedor = EmpresaTerceira.objects.create(
            nome="Ação engenharia",
            setor_de_atuacao="manutenção elétrica",
            cpf_cnpj="11.111.111/0001-99",
            endereco="av. brasil",
            numero="bloco b",
            bairro="centro",
            municipio="são luís",
            estado="ma",
            cep="65000-000",
            informacoes_bancarias="banco do brasil ag 1234",
            ponto_focal="Márcia Souza",
            ponto_focal2="José Neto",
            observacao="fornecedor homologado",
        )

        self.assertEqual(fornecedor.nome, "AÇÃO ENGENHARIA")
        self.assertEqual(fornecedor.setor_de_atuacao, "MANUTENÇÃO ELÉTRICA")
        self.assertEqual(fornecedor.endereco, "AV. BRASIL")
        self.assertEqual(fornecedor.numero, "BLOCO B")
        self.assertEqual(fornecedor.bairro, "CENTRO")
        self.assertEqual(fornecedor.municipio, "SÃO LUÍS")
        self.assertEqual(fornecedor.estado, "MA")
        self.assertEqual(fornecedor.informacoes_bancarias, "BANCO DO BRASIL AG 1234")
        self.assertEqual(fornecedor.ponto_focal, "MÁRCIA SOUZA")
        self.assertEqual(fornecedor.ponto_focal2, "JOSÉ NETO")
        self.assertEqual(fornecedor.observacao, "FORNECEDOR HOMOLOGADO")

    def test_codigo_do_projeto_e_salvo_em_maiusculas(self):
        contrato = Contrato.objects.create(
            cod_projeto="prj-aç-001",
            cliente=self.create_client(cpf_cnpj="00.000.000/0001-88"),
            objeto="Objeto",
            status="ativo",
        )

        self.assertEqual(contrato.cod_projeto, "PRJ-AÇ-001")

    def test_forms_tambem_persistem_dados_em_maiusculas(self):
        cliente_form = ClienteForm(
            data={
                "nome": "Cliente teste",
                "razao_social": "Razão social teste",
                "cpf_cnpj": "00.000.000/0001-77",
                "endereco": "rua alfa",
                "telefone": "",
                "email": "cliente@example.com",
                "ponto_focal": "Ana cláudia",
                "email_focal": "",
                "telefone_focal": "",
                "observacao": "observação geral",
            }
        )
        self.assertTrue(cliente_form.is_valid(), cliente_form.errors)
        cliente = cliente_form.save()

        fornecedor_form = FornecedorForm(
            data={
                "nome": "Fornecedor teste",
                "setor_de_atuacao": "obras civis",
                "cpf_cnpj": "11.111.111/0001-77",
                "endereco": "avenida beta",
                "numero": "sala 2",
                "bairro": "centro",
                "municipio": "belém",
                "estado": "pa",
                "cep": "66000-000",
                "telefone": "",
                "email": "fornecedor@example.com",
                "informacoes_bancarias": "caixa ag 55",
                "guarda_chuva": False,
                "ponto_focal": "Carlos eduardo",
                "email_focal": "",
                "telefone_focal": "",
                "ponto_focal2": "Bia lima",
                "email_focal2": "",
                "telefone_focal2": "",
                "observacao": "fornecedor novo",
            }
        )
        self.assertTrue(fornecedor_form.is_valid(), fornecedor_form.errors)
        fornecedor = fornecedor_form.save()

        contrato_form = ContratoForm(
            data={
                "cod_projeto": "abc-ç-01",
                "cliente": cliente.pk,
                "coordenador": "",
                "data_inicio": "",
                "data_fim": "",
                "valor_total": "",
                "status": "ativo",
                "objeto": "Objeto teste",
                "proposta": "",
                "lider_contrato": "",
                "observacao": "",
            }
        )
        self.assertTrue(contrato_form.is_valid(), contrato_form.errors)
        contrato = contrato_form.save()

        self.assertEqual(cliente.nome, "CLIENTE TESTE")
        self.assertEqual(fornecedor.nome, "FORNECEDOR TESTE")
        self.assertEqual(contrato.cod_projeto, "ABC-Ç-01")


class MoneyFieldNormalizationTests(BaseUserTestCase):
    def setUp(self):
        self.coordenador = self.create_user("coordenador_moeda", "coordenador")
        self.lider = self.create_user("lider_moeda", "lider_contrato")
        self.contrato_cliente = self.create_contract(
            codigo="PRJ-MONEY",
            cliente=self.create_client(cpf_cnpj="00.000.000/0001-65"),
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_fornecedor = self.create_supplier_contract(
            cod_projeto=self.contrato_cliente,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-MONEY",
        )
        self.solicitacao_os = self.create_os_request(
            contrato=self.contrato_fornecedor,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            titulo="OS Money",
            status="aprovada",
        )
        self.evento = self.create_event(contrato=self.contrato_fornecedor)
        self.os = self.create_os(
            contrato=self.contrato_fornecedor,
            solicitacao=self.solicitacao_os,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            titulo="OS Money",
        )
        self.bm = BM.objects.create(
            contrato=self.contrato_fornecedor,
            evento=self.evento,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("500.00"),
            data_pagamento=date(2026, 4, 20),
        )

    def test_forms_de_valor_aceitam_formato_brasileiro(self):
        evento_form = EventoEntregaForm(
            instance=self.evento,
            data={
                "observacao": "Entrega validada",
                "caminho_evidencia": "Pasta/Arquivo",
                "avaliacao": "Aprovado",
                "data_entrega": "2026-04-20",
                "realizado": "on",
            },
        )
        self.assertTrue(evento_form.is_valid(), evento_form.errors)
        self.assertEqual(evento_form.cleaned_data["avaliacao"], "Aprovado")

        registro_os_form = RegistroEntregaOSForm(
            instance=self.os,
            data={
                "caminho_evidencia": "Evidencia/OS",
                "avaliacao": "Aprovado",
                "data_entrega": "2026-04-20",
                "realizado": "on",
                "valor_pago": "2.345,67",
                "data_pagamento": "2026-04-23",
                "observacao": "Entrega OS",
            },
        )
        self.assertTrue(registro_os_form.is_valid(), registro_os_form.errors)
        self.assertEqual(registro_os_form.cleaned_data["valor_pago"], Decimal("2345.67"))

        bm_form = BMForm(
            instance=self.bm,
            data={
                "numero_bm": 1,
                "parcela_paga": 1,
                "valor_pago": "3.456,78",
                "data_pagamento": "2026-04-24",
                "data_inicial_medicao": "",
                "data_final_medicao": "",
                "observacao": "BM atualizado",
            },
        )
        self.assertTrue(bm_form.is_valid(), bm_form.errors)
        self.assertEqual(bm_form.cleaned_data["valor_pago"], Decimal("3456.78"))

        nf_form = NFForm(
            evento=self.evento,
            data={
                "bm": self.bm.id,
                "valor_pago": "4.567,89",
                "valor_pago_liquido": "4.567,89",
                "parcela_paga": 1,
                "data_pagamento": "2026-04-25",
                "observacao": "NF fornecedor",
                "financeiro_autorizou": "",
                "nf_dentro_prazo": "on",
            },
        )
        self.assertTrue(nf_form.is_valid(), nf_form.errors)
        self.assertEqual(nf_form.cleaned_data["valor_pago"], Decimal("4567.89"))

        nf_cliente_form = NFClienteForm(
            data={
                "valor_pago": "5.678,90",
                "parcela_paga": 2,
                "data_emissao": "2026-04-24",
                "data_pagamento": "2026-04-26",
                "observacao": "NF cliente",
            },
        )
        self.assertTrue(nf_cliente_form.is_valid(), nf_cliente_form.errors)
        self.assertEqual(nf_cliente_form.cleaned_data["valor_pago"], Decimal("5678.90"))

        ordem_servico_form = OrdemServicoForm(
            instance=self.os,
            data={
                "contrato": self.contrato_fornecedor.id,
                "solicitacao": self.solicitacao_os.id,
                "cod_projeto": self.contrato_cliente.id,
                "coordenador": self.coordenador.id,
                "lider_contrato": self.lider.id,
                "titulo": "OS com mascara",
                "descricao": "Descricao da OS",
                "valor": "6.789,01",
                "prazo_execucao": "2026-05-10",
                "status": "em_execucao",
            },
        )
        self.assertTrue(ordem_servico_form.is_valid(), ordem_servico_form.errors)
        self.assertEqual(ordem_servico_form.cleaned_data["valor"], Decimal("6789.01"))

    def test_evento_entrega_aceita_fluxo_atual_sem_campos_financeiros(self):
        form = EventoEntregaForm(
            instance=self.evento,
            data={
                "observacao": "Entrega validada",
                "caminho_evidencia": "Pasta/Arquivo",
                "avaliacao": "Aprovado",
                "data_entrega": "2026-04-20",
                "realizado": "on",
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn("valor_pago", form.fields)


class MultipleCoordenadoresContratoTests(BaseUserTestCase):
    def setUp(self):
        self.coordenador_principal = self.create_user("coordprincipal", "coordenador")
        self.coordenador_extra = self.create_user("coordextra", "coordenador")
        self.gerente_lider = self.create_user("gerentelider", "gerente_lider")
        self.centro_a = self.create_center("CTA", "Centro A")
        self.centro_b = self.create_center("CTB", "Centro B")
        self.coordenador_principal.centros.add(self.centro_a)
        self.coordenador_extra.centros.add(self.centro_b)
        self.gerente_lider.centros.add(self.centro_b)
        self.cliente = self.create_client(cpf_cnpj="00.000.000/0001-66")

    def test_contrato_cliente_sincroniza_coordenador_principal_na_lista_de_coordenadores(self):
        contrato = Contrato.objects.create(
            cod_projeto="PRJ-MULTI-01",
            cliente=self.cliente,
            coordenador=self.coordenador_principal,
            objeto="Contrato com múltiplos coordenadores",
            status="ativo",
        )

        self.assertIn(self.coordenador_principal, contrato.coordenadores.all())

    def test_form_de_contrato_persiste_coordenadores_adicionais(self):
        form = ContratoForm(
            data={
                "cod_projeto": "PRJ-MULTI-02",
                "cliente": self.cliente.pk,
                "coordenador": self.coordenador_principal.pk,
                "coordenadores": [self.coordenador_principal.pk, self.coordenador_extra.pk],
                "data_inicio": "",
                "data_fim": "",
                "valor_total": "",
                "status": "ativo",
                "objeto": "Objeto",
                "proposta": "",
                "lider_contrato": "",
                "observacao": "",
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        contrato = form.save()

        self.assertCountEqual(
            contrato.coordenadores.values_list("pk", flat=True),
            [self.coordenador_principal.pk, self.coordenador_extra.pk],
        )

    def test_coordenador_adicional_aparece_na_lista_de_contratos_cliente(self):
        contrato = Contrato.objects.create(
            cod_projeto="PRJ-MULTI-03",
            cliente=self.cliente,
            coordenador=self.coordenador_principal,
            objeto="Objeto",
            status="ativo",
        )
        contrato.coordenadores.add(self.coordenador_extra)

        self.client.force_login(self.coordenador_extra)
        response = self.client.get(reverse("lista_contratos"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, contrato.cod_projeto)

    def test_coordenador_adicional_aparece_na_lista_de_contratos_fornecedor(self):
        contrato_base = Contrato.objects.create(
            cod_projeto="PRJ-MULTI-04",
            cliente=self.cliente,
            coordenador=self.coordenador_principal,
            objeto="Objeto",
            status="ativo",
        )
        fornecedor = self.create_supplier(cpf_cnpj="11.111.111/0001-66")
        contrato_fornecedor = ContratoTerceiros.objects.create(
            cod_projeto=contrato_base,
            empresa_terceira=fornecedor,
            coordenador=self.coordenador_principal,
            objeto="Contrato fornecedor",
            status="ativo",
            num_contrato="CF-MULTI-01",
        )
        contrato_fornecedor.coordenadores.add(self.coordenador_extra)

        self.client.force_login(self.coordenador_extra)
        response = self.client.get(reverse("lista_contratos_fornecedores"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, contrato_fornecedor.num_contrato)

    def test_gerente_lider_com_centro_de_coordenador_adicional_ve_contrato_fornecedor(self):
        contrato_base = Contrato.objects.create(
            cod_projeto="PRJ-MULTI-05",
            cliente=self.cliente,
            coordenador=self.coordenador_principal,
            objeto="Objeto",
            status="ativo",
        )
        fornecedor = self.create_supplier(cpf_cnpj="11.111.111/0001-65")
        contrato_fornecedor = ContratoTerceiros.objects.create(
            cod_projeto=contrato_base,
            empresa_terceira=fornecedor,
            coordenador=self.coordenador_principal,
            objeto="Contrato fornecedor",
            status="ativo",
            num_contrato="CF-MULTI-02",
        )
        contrato_fornecedor.coordenadores.add(self.coordenador_extra)

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("lista_contratos_fornecedores"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, contrato_fornecedor.num_contrato)

    def test_gerente_lider_ve_contrato_fornecedor_quando_e_lider_mesmo_sem_centro_do_coordenador(self):
        outro_centro = self.create_center("CT-OUTRO-LIDER", "Centro de outro coordenador")
        outro_coordenador = self.create_user("coord_outro_lider", "coordenador")
        outro_coordenador.centros.add(outro_centro)
        contrato_base = Contrato.objects.create(
            cod_projeto="PRJ-GL-LIDER",
            cliente=self.cliente,
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
            objeto="Objeto gerente lider como lider",
            status="ativo",
        )
        fornecedor = self.create_supplier(cpf_cnpj="11.111.111/0001-64")
        contrato_fornecedor = ContratoTerceiros.objects.create(
            cod_projeto=contrato_base,
            empresa_terceira=fornecedor,
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
            objeto="Contrato fornecedor gerente lider como lider",
            status="ativo",
            num_contrato="CF-GL-LIDER",
        )

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("lista_contratos_fornecedores"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, contrato_fornecedor.num_contrato)

    def test_gerente_lider_acessa_detalhe_de_contrato_fornecedor_quando_e_lider_mesmo_sem_centro_do_coordenador(self):
        outro_centro = self.create_center("CT-OUTRO-DET", "Centro detalhe outro coordenador")
        outro_coordenador = self.create_user("coord_outro_det", "coordenador")
        outro_coordenador.centros.add(outro_centro)
        contrato_base = Contrato.objects.create(
            cod_projeto="PRJ-GL-DET",
            cliente=self.cliente,
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
            objeto="Objeto detalhe gerente lider",
            status="ativo",
        )
        fornecedor = self.create_supplier(cpf_cnpj="11.111.111/0001-63")
        contrato_fornecedor = ContratoTerceiros.objects.create(
            cod_projeto=contrato_base,
            empresa_terceira=fornecedor,
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
            objeto="Contrato fornecedor detalhe gerente lider",
            status="ativo",
            num_contrato="CF-GL-DET",
        )

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", args=[contrato_fornecedor.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, contrato_fornecedor.num_contrato)

    def test_gerente_lider_nao_acessa_detalhe_de_contrato_fornecedor_sem_lideranca_ou_centro(self):
        outro_centro = self.create_center("CT-OUTRO-BLOCK", "Centro detalhe bloqueado")
        outro_coordenador = self.create_user("coord_outro_block", "coordenador")
        outro_lider = self.create_user("lider_outro_block", "lider_contrato")
        outro_coordenador.centros.add(outro_centro)
        contrato_base = Contrato.objects.create(
            cod_projeto="PRJ-GL-BLOCK",
            cliente=self.cliente,
            coordenador=outro_coordenador,
            lider_contrato=outro_lider,
            objeto="Objeto detalhe bloqueado",
            status="ativo",
        )
        fornecedor = self.create_supplier(cpf_cnpj="11.111.111/0001-62")
        contrato_fornecedor = ContratoTerceiros.objects.create(
            cod_projeto=contrato_base,
            empresa_terceira=fornecedor,
            coordenador=outro_coordenador,
            lider_contrato=outro_lider,
            objeto="Contrato fornecedor detalhe bloqueado",
            status="ativo",
            num_contrato="CF-GL-BLOCK",
        )

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", args=[contrato_fornecedor.pk]), follow=False)

        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)


class ContractListVisibilityTests(BaseUserTestCase):
    def setUp(self):
        self.suprimento = self.create_user("suprimento_lista_contratos", "suprimento")
        self.coordenador = self.create_user("coord_lista_contratos", "coordenador")
        self.lider = self.create_user("lider_lista_contratos", "lider_contrato")
        self.cliente = self.create_client("Cliente Lista Contratos")
        self.contrato_ativo = Contrato.objects.create(
            cod_projeto="PRJ-LISTA-ATIVO",
            cliente=self.cliente,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            objeto="Contrato ativo",
            status="ativo",
        )
        self.contrato_encerrado = Contrato.objects.create(
            cod_projeto="PRJ-LISTA-ENC",
            cliente=self.cliente,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            objeto="Contrato encerrado",
            status="encerrado",
        )
        self.fornecedor = self.create_supplier("Fornecedor Lista Contratos")
        self.contrato_fornecedor_ativo = ContratoTerceiros.objects.create(
            cod_projeto=self.contrato_ativo,
            empresa_terceira=self.fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            objeto="Contrato fornecedor ativo",
            status="ativo",
            num_contrato="CF-LISTA-ATIVO",
        )
        self.contrato_fornecedor_encerrado = ContratoTerceiros.objects.create(
            cod_projeto=self.contrato_encerrado,
            empresa_terceira=self.fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            objeto="Contrato fornecedor encerrado",
            status="encerrado",
            num_contrato="CF-LISTA-ENC",
        )

    def test_lista_contratos_omite_encerrados_por_padrao(self):
        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("lista_contratos"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.contrato_ativo.cod_projeto)
        self.assertNotContains(response, self.contrato_encerrado.cod_projeto)

    def test_lista_contratos_exibe_encerrados_quando_filtro_marcado(self):
        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("lista_contratos"), {"show_encerrados": "1"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.contrato_ativo.cod_projeto)
        self.assertContains(response, self.contrato_encerrado.cod_projeto)

    def test_lista_contratos_fornecedores_omite_encerrados_por_padrao(self):
        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("lista_contratos_fornecedores"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.contrato_fornecedor_ativo.num_contrato)
        self.assertNotContains(response, self.contrato_fornecedor_encerrado.num_contrato)

    def test_lista_contratos_fornecedores_exibe_encerrados_quando_filtro_marcado(self):
        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("lista_contratos_fornecedores"), {"show_encerrados": "1"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.contrato_fornecedor_ativo.num_contrato)
        self.assertContains(response, self.contrato_fornecedor_encerrado.num_contrato)


class GuiaPermissoesTests(BaseUserTestCase):
    def test_guia_permissoes_exige_login(self):
        response = self.client.get(reverse("guia_permissoes"))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)

    def test_usuario_suprimento_ve_todos_os_grupos(self):
        user = self.create_user("supri", "suprimento")
        self.client.force_login(user)

        response = self.client.get(reverse("guia_permissoes"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["can_view_all_groups"])
        self.assertEqual(len(response.context["group_guides"]), len(User.GRUPOS_CHOICES))
        self.assertContains(response, "Coordenador de Contrato")
        self.assertContains(response, "Gerente de Contratos")
        self.assertContains(response, "Fornecedor")

    def test_usuario_nao_suprimento_ve_apenas_o_proprio_grupo(self):
        user = self.create_user("lider", "lider_contrato")
        self.client.force_login(user)

        response = self.client.get(reverse("guia_permissoes"))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["can_view_all_groups"])
        self.assertEqual(response.context["current_group_item"]["key"], "lider_contrato")
        self.assertContains(response, "Seu grupo")
        self.assertContains(response, "Líder de Contrato")
        self.assertNotContains(response, "Gerente de Contratos")


class IndicadoresSuprimentoTests(BaseUserTestCase):
    def setUp(self):
        self.suprimento = self.create_user("supindic", "suprimento")
        self.gerente = self.create_user("gerindic", "gerente")
        self.gerente_contrato = self.create_user("gcindic", "gerente_contrato")
        self.coordenador = self.create_user("coordindic", "coordenador")
        self.centro = self.create_center("CTIND", "Centro Indicadores")
        self.coordenador.centros.add(self.centro)

        self.cliente = self.create_client("Cliente Indicadores", "00.000.000/0001-30")
        self.fornecedor = self.create_supplier("Fornecedor Indicadores", "11.111.111/0001-30")

        self.contrato_base_prospeccao = self.create_contract(
            codigo="PRJ-IND-PROSP",
            cliente=self.cliente,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
        )
        self.contrato_base_contratacao = self.create_contract(
            codigo="PRJ-IND-CONTR",
            cliente=self.cliente,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
        )

        self.solicitacao_prospeccao_concluida = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base_prospeccao,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Prospeccao concluida",
            status="Onboarding",
            fornecedor_escolhido=self.fornecedor,
        )
        self.solicitacao_contratacao_concluida = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base_contratacao,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Contratacao concluida",
            status="Onboarding",
            fornecedor_escolhido=self.fornecedor,
        )

        inicio_referencia = timezone.now() - timedelta(days=10)
        SolicitacaoProspeccao.objects.filter(pk=self.solicitacao_prospeccao_concluida.pk).update(
            data_solicitacao=inicio_referencia + timedelta(days=4)
        )
        SolicitacaoContrato.objects.filter(pk=self.solicitacao_contratacao_concluida.pk).update(
            data_solicitacao=inicio_referencia
        )
        self.solicitacao_prospeccao_concluida.refresh_from_db()
        self.solicitacao_contratacao_concluida.refresh_from_db()

        self.contrato_fornecedor_prospeccao = self.create_supplier_contract(
            cod_projeto=self.contrato_base_prospeccao,
            empresa_terceira=self.fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            status="ativo",
            num_contrato="CT-IND-PROSP",
        )
        self.contrato_fornecedor_prospeccao.prospeccao = self.solicitacao_prospeccao_concluida
        self.contrato_fornecedor_prospeccao.valor_total = Decimal("1000.00")
        self.contrato_fornecedor_prospeccao.save()

        self.contrato_fornecedor_contratacao = self.create_supplier_contract(
            cod_projeto=self.contrato_base_contratacao,
            empresa_terceira=self.fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            status="ativo",
            num_contrato="CT-IND-CONTR",
        )
        self.contrato_fornecedor_contratacao.solicitacao = self.solicitacao_contratacao_concluida
        self.contrato_fornecedor_contratacao.valor_total = Decimal("2000.00")
        self.contrato_fornecedor_contratacao.save()

        prospeccao_content_type = ContentType.objects.get_for_model(SolicitacaoProspeccao)
        contratacao_content_type = ContentType.objects.get_for_model(SolicitacaoContrato)
        RegistroAuditoria.objects.create(
            content_type=prospeccao_content_type,
            object_id=self.solicitacao_prospeccao_concluida.pk,
            acao="atualizado",
            usuario=self.suprimento,
            modelo=SolicitacaoProspeccao._meta.verbose_name.title(),
            representacao_objeto=str(self.solicitacao_prospeccao_concluida),
            data_hora=self.solicitacao_prospeccao_concluida.data_solicitacao + timedelta(days=4),
        )
        RegistroAuditoria.objects.create(
            content_type=contratacao_content_type,
            object_id=self.solicitacao_contratacao_concluida.pk,
            acao="atualizado",
            usuario=self.suprimento,
            modelo=SolicitacaoContrato._meta.verbose_name.title(),
            representacao_objeto=str(self.solicitacao_contratacao_concluida),
            data_hora=self.solicitacao_contratacao_concluida.data_solicitacao + timedelta(days=8),
        )

        SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base_prospeccao,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Prospeccao pendente",
            status="Em análise",
            nenhum_fornecedor_ideal=True,
        )
        SolicitacaoContrato.objects.create(
            contrato=self.contrato_base_contratacao,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Contratacao pendente",
            status="Planejamento do Contrato",
            reprovacao_gerencia=True,
        )

        self.evento_sem_nf = self.create_event(
            contrato=self.contrato_fornecedor_prospeccao,
            empresa_terceira=self.fornecedor,
            data_prevista=timezone.localdate(),
            realizado=True,
        )
        BM.objects.create(
            contrato=self.contrato_fornecedor_prospeccao,
            evento=self.evento_sem_nf,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("400.00"),
            data_pagamento=timezone.localdate(),
            status_coordenador="aprovado",
            status_gerente="pendente",
            aprovacao_pagamento="aprovado",
        )
        BM.objects.create(
            contrato=self.contrato_fornecedor_contratacao,
            evento=self.create_event(
                contrato=self.contrato_fornecedor_contratacao,
                empresa_terceira=self.fornecedor,
                data_prevista=timezone.localdate(),
                realizado=True,
            ),
            numero_bm=2,
            parcela_paga=1,
            valor_pago=Decimal("300.00"),
            data_pagamento=timezone.localdate(),
            status_coordenador="pendente",
            status_gerente="pendente",
            aprovacao_pagamento="pendente",
        )
        BM.objects.create(
            contrato=self.contrato_fornecedor_contratacao,
            evento=self.create_event(
                contrato=self.contrato_fornecedor_contratacao,
                empresa_terceira=self.fornecedor,
                data_prevista=timezone.localdate(),
                realizado=True,
            ),
            numero_bm=3,
            parcela_paga=1,
            valor_pago=Decimal("350.00"),
            data_pagamento=timezone.localdate(),
            status_coordenador="aprovado",
            status_gerente="pendente",
            aprovacao_pagamento="pendente",
        )

    def test_indicadores_suprimento_bloqueia_usuario_sem_permissao(self):
        self.client.force_login(self.gerente)

        response = self.client.get(reverse("indicadores_suprimento"), follow=True)

        self.assertRedirects(response, reverse("home"))

    def test_indicadores_suprimento_exibe_metricas_principais(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("indicadores_suprimento"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Indicadores de Suprimento")
        self.assertEqual(response.context["media_prazo_prospeccao"], 4.0)
        self.assertEqual(response.context["media_prazo_contratacao"], 8.0)
        self.assertEqual(response.context["media_prazo_geral"], 6.0)
        self.assertEqual(response.context["backlog_total"], 2)
        self.assertEqual(response.context["backlog_os_total"], 0)
        self.assertEqual(response.context["backlog_guarda_chuva_total"], 0)
        self.assertIsNone(response.context["media_prazo_os"])
        self.assertIsNone(response.context["media_prazo_guarda_chuva"])
        self.assertEqual(response.context["total_solicitacoes_prospeccao"], 1)
        self.assertEqual(response.context["total_solicitacoes_contratacao"], 1)
        self.assertEqual(response.context["prospeccao_status_rows"], [("Onboarding", 1)])
        self.assertEqual(response.context["contratacao_status_rows"], [("Onboarding", 1)])
        self.assertEqual(response.context["guarda_chuva_status_rows"], [])
        self.assertEqual(response.context["os_status_rows"], [])
        self.assertEqual(response.context["total_retrabalho"], 2)
        self.assertEqual(response.context["percentual_retrabalho"], 50.0)
        self.assertEqual(response.context["contratos_ativos_total"], 2)
        self.assertEqual(response.context["contratos_gerados_total"], 2)
        self.assertEqual(response.context["eventos_sem_nf_count"], 1)
        self.assertEqual(response.context["eventos_atrasados_count"], 0)
        self.assertEqual(response.context["bms_pendentes_operacionais"], 1)
        self.assertEqual(response.context["bms_pendentes_diretoria"], 1)
        self.assertEqual(response.context["bms_pendentes_total"], 2)
        self.assertEqual(response.context["valor_total_contratos_ativos"], Decimal("1500"))
        self.assertEqual(response.context["valor_pago_contratos_ativos"], Decimal("0"))
        self.assertEqual(response.context["valor_previsto_contratos_ativos"], Decimal("1500"))
        self.assertEqual(response.context["ano_execucao_contratos"], timezone.localdate().year)
        self.assertEqual(response.context["valor_planejado_contratos_ano"], Decimal("0.00"))
        self.assertEqual(response.context["valor_executado_contratos_ano"], Decimal("0"))
        self.assertEqual(response.context["percentual_executado_contratos_ano"], 0.0)
        self.assertEqual(response.context["sla_summary"]["ativos_total"], 4)
        self.assertTrue(response.context["sla_stage_rows"])
        self.assertTrue(response.context["sla_stage_mapping_rows"])
        self.assertTrue(any(row["tipo_fluxo"] == "bm" for row in response.context["sla_stage_rows"]))
        self.assertContains(response, "Indicadores por usuario")
        self.assertTrue(response.context["user_options"])
        self.assertIsNotNone(response.context["selected_user_metrics"])
        user_rows = {item["usuario_id"]: item for item in response.context["user_indicator_rows"]}
        self.assertIn(self.coordenador.pk, user_rows)
        self.assertIn(self.gerente_contrato.pk, user_rows)
        self.assertEqual(user_rows[self.coordenador.pk]["solicitacoes_vinculadas"], 2)
        self.assertEqual(user_rows[self.coordenador.pk]["em_aberto"], 0)
        self.assertEqual(user_rows[self.coordenador.pk]["concluidas"], 2)
        self.assertEqual(user_rows[self.coordenador.pk]["retrabalho"], 0)
        self.assertEqual(user_rows[self.coordenador.pk]["media_prazo"], 6.0)
        self.assertEqual(user_rows[self.gerente_contrato.pk]["solicitacoes_vinculadas"], 2)
        self.assertEqual(user_rows[self.gerente_contrato.pk]["em_aberto"], 0)
        self.assertEqual(user_rows[self.gerente_contrato.pk]["concluidas"], 2)
        self.assertEqual(user_rows[self.gerente_contrato.pk]["retrabalho"], 0)
        self.assertEqual(user_rows[self.gerente_contrato.pk]["media_prazo"], 6.0)
        self.assertEqual(
            response.context["selected_user"].pk,
            response.context["user_indicator_rows"][0]["usuario_id"],
        )
        self.assertContains(response, "Ultimos processos concluidos")

    def test_indicadores_suprimento_total_real_de_contratos_gerados_nao_limita_aos_ultimos_dez(self):
        content_type = ContentType.objects.get_for_model(SolicitacaoContrato)
        inicio = timezone.now() - timedelta(days=20)
        for indice in range(11):
            solicitacao = SolicitacaoContrato.objects.create(
                contrato=self.contrato_base_contratacao,
                coordenador=self.coordenador,
                lider_contrato=self.gerente_contrato,
                descricao=f"Contratacao concluida extra {indice}",
                status="Onboarding",
                fornecedor_escolhido=self.fornecedor,
            )
            SolicitacaoContrato.objects.filter(pk=solicitacao.pk).update(
                data_solicitacao=inicio + timedelta(days=indice)
            )
            solicitacao.refresh_from_db()
            ContratoTerceiros.objects.create(
                cod_projeto=self.contrato_base_contratacao,
                solicitacao=solicitacao,
                empresa_terceira=self.fornecedor,
                coordenador=self.coordenador,
                lider_contrato=self.gerente_contrato,
                status="ativo",
                num_contrato=f"CT-IND-GERADO-{indice}",
                objeto="Contrato extra gerado",
            )
            RegistroAuditoria.objects.create(
                content_type=content_type,
                object_id=solicitacao.pk,
                acao="atualizado",
                usuario=self.suprimento,
                modelo=SolicitacaoContrato._meta.verbose_name.title(),
                representacao_objeto=str(solicitacao),
                data_hora=solicitacao.data_solicitacao + timedelta(days=1),
            )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("indicadores_suprimento"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["contratos_gerados_total"], 13)
        self.assertEqual(len(response.context["latest_completed"]), 10)

    def test_indicadores_suprimento_exibe_planejado_executado_e_percentual_do_ano_atual(self):
        ano_atual = timezone.localdate().year
        eventos = list(Evento.objects.order_by("pk"))
        eventos[0].data_prevista_pagamento = date(ano_atual, 3, 1)
        eventos[0].valor_previsto = Decimal("1000.00")
        eventos[0].valor_pago = Decimal("250.00")
        eventos[0].save(update_fields=["data_prevista_pagamento", "valor_previsto", "valor_pago"])
        eventos[1].data_prevista_pagamento = date(ano_atual, 4, 1)
        eventos[1].valor_previsto = Decimal("500.00")
        eventos[1].valor_pago = Decimal("200.00")
        eventos[1].save(update_fields=["data_prevista_pagamento", "valor_previsto", "valor_pago"])
        eventos[2].data_prevista_pagamento = date(ano_atual - 1, 12, 1)
        eventos[2].valor_previsto = Decimal("900.00")
        eventos[2].save(update_fields=["data_prevista_pagamento", "valor_previsto"])
        os_planejada = self.create_os(
            contrato=self.contrato_fornecedor_contratacao,
            data_prevista_pagamento=date(ano_atual, 5, 1),
        )
        os_planejada.valor_pago = Decimal("300.00")
        os_planejada.save(update_fields=["valor_pago"])
        contrato_suspenso = self.create_supplier_contract(
            cod_projeto=self.contrato_base_contratacao,
            empresa_terceira=self.fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            status="suspenso",
            num_contrato="CT-IND-SUSP",
        )
        evento_suspenso = self.create_event(contrato=contrato_suspenso)
        evento_suspenso.data_prevista_pagamento = date(ano_atual, 6, 1)
        evento_suspenso.valor_previsto = Decimal("9999.00")
        evento_suspenso.save(update_fields=["data_prevista_pagamento", "valor_previsto"])
        BM.objects.create(
            contrato=contrato_suspenso,
            evento=evento_suspenso,
            numero_bm=99,
            parcela_paga=1,
            valor_pago=Decimal("9999.00"),
            data_pagamento=date(ano_atual, 6, 10),
            status_coordenador="aprovado",
            status_gerente="pendente",
            aprovacao_pagamento="pendente",
        )

        Evento.objects.filter(pk__in=[eventos[0].pk,eventos[1].pk]).update(data_pagamento=date(ano_atual,5,1))
        OS.objects.filter(pk=os_planejada.pk).update(data_pagamento=date(ano_atual,5,1))
        self.seed_legacy_origin_payments()
        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("indicadores_suprimento"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["ano_execucao_contratos"], ano_atual)
        self.assertEqual(response.context["valor_planejado_contratos_ano"], Decimal("1850.00"))
        self.assertEqual(response.context["valor_executado_contratos_ano"], Decimal("750"))
        self.assertEqual(response.context["percentual_executado_contratos_ano"], 40.5)
        self.assertContains(response, "Planejado")
        self.assertContains(response, "Percentual executado")

    def test_indicadores_suprimento_filtra_metricas_por_usuario_selecionado(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("indicadores_suprimento"),
            {"usuario": self.gerente_contrato.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_user"].pk, self.gerente_contrato.pk)
        selected_metrics = response.context["selected_user_metrics"]
        self.assertEqual(selected_metrics["usuario"].pk, self.gerente_contrato.pk)
        self.assertEqual(selected_metrics["numero_solicitacoes"], 4)
        self.assertEqual(selected_metrics["contratos_ativos_total"], 2)
        self.assertEqual(selected_metrics["valor_total_contratos_ativos"], Decimal("1500"))
        self.assertEqual(selected_metrics["valor_pago_contratos_ativos"], Decimal("0"))
        self.assertEqual(selected_metrics["valor_previsto_contratos_ativos"], Decimal("1500"))

    def test_indicadores_suprimento_valor_total_usa_eventos_planejados_quando_contrato_esta_zerado(self):
        contrato_base = self.create_contract(
            codigo="PRJ-IND-ZERADO",
            cliente=self.cliente,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
        )
        contrato_zerado = self.create_supplier_contract(
            cod_projeto=contrato_base,
            empresa_terceira=self.fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            status="ativo",
            num_contrato="CT-IND-ZERADO",
        )
        contrato_zerado.valor_total = Decimal("0.00")
        contrato_zerado.save(update_fields=["valor_total"])
        evento = self.create_event(contrato=contrato_zerado)
        evento.valor_previsto = Decimal("4500.00")
        evento.save(update_fields=["valor_previsto"])

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("indicadores_suprimento"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["valor_total_contratos_ativos"], Decimal("6000"))
        self.assertEqual(response.context["valor_previsto_contratos_ativos"], Decimal("6000"))

    def test_indicadores_suprimento_exibem_sla_por_responsavel(self):
        SolicitacaoContrato.objects.create(
            contrato=self.contrato_base_contratacao,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            fornecedor_escolhido=self.fornecedor,
            descricao="Contratacao pendente SLA responsavel",
            status="Solicitação de contratação",
            data_solicitacao=timezone.now() - timedelta(days=5),
            aprovacao_fornecedor_gerente="pendente",
            aprovacao_fornecedor_diretor="pendente",
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(
            reverse("indicadores_suprimento"),
            {"usuario": self.gerente_contrato.pk},
        )

        self.assertEqual(response.status_code, 200)
        selected_metrics = response.context["selected_user_metrics"]
        self.assertGreaterEqual(selected_metrics["sla_summary"]["ativos_total"], 1)
        self.assertTrue(selected_metrics["sla_stage_rows"])
        self.assertContains(response, "SLA do responsavel")
        self.assertContains(response, "Solicitação de contratação")
        self.assertContains(response, "Responsável atual")

        user_rows = {item["usuario_id"]: item for item in response.context["user_indicator_rows"]}
        self.assertGreaterEqual(user_rows[self.gerente_contrato.pk]["sla_ativos"], 1)

    def test_indicadores_gerente_contrato_consideram_contratos_de_lideres_e_gerentes_lider(self):
        lider_extra = self.create_user("lider_extra_ind", "lider_contrato")
        gerente_lider_extra = self.create_user("gl_extra_ind", "gerente_lider")
        coordenador_extra = self.create_user("coord_extra_ind", "coordenador")

        contrato_base_lider = self.create_contract(
            codigo="PRJ-IND-LIDER-EXTRA",
            cliente=self.cliente,
            coordenador=coordenador_extra,
            lider_contrato=lider_extra,
        )
        contrato_base_gl = self.create_contract(
            codigo="PRJ-IND-GL-EXTRA",
            cliente=self.cliente,
            coordenador=coordenador_extra,
            lider_contrato=gerente_lider_extra,
        )

        contrato_fornecedor_lider = self.create_supplier_contract(
            cod_projeto=contrato_base_lider,
            empresa_terceira=self.fornecedor,
            coordenador=coordenador_extra,
            lider_contrato=lider_extra,
            status="ativo",
            num_contrato="CT-IND-LIDER-EXTRA",
        )
        contrato_fornecedor_lider.valor_total = Decimal("1500.00")
        contrato_fornecedor_lider.save(update_fields=["valor_total"])

        contrato_fornecedor_gl = self.create_supplier_contract(
            cod_projeto=contrato_base_gl,
            empresa_terceira=self.fornecedor,
            coordenador=coordenador_extra,
            lider_contrato=gerente_lider_extra,
            status="ativo",
            num_contrato="CT-IND-GL-EXTRA",
        )
        contrato_fornecedor_gl.valor_total = Decimal("2500.00")
        contrato_fornecedor_gl.save(update_fields=["valor_total"])

        self.client.force_login(self.suprimento)
        response = self.client.get(
            reverse("indicadores_suprimento"),
            {"usuario": self.gerente_contrato.pk},
        )

        self.assertEqual(response.status_code, 200)
        selected_metrics = response.context["selected_user_metrics"]
        self.assertEqual(selected_metrics["contratos_ativos_total"], 4)
        self.assertEqual(selected_metrics["valor_total_contratos_ativos"], Decimal("5500"))

    def test_indicadores_suprimento_exibem_mapeamento_padrao_de_sla(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("indicadores_suprimento"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(ConfiguracaoSLA.objects.exists())
        mapping_rows = response.context["sla_stage_mapping_rows"]
        self.assertTrue(any(row["tipo_fluxo"] == "prospeccao" for row in mapping_rows))
        self.assertTrue(any(row["tipo_fluxo"] == "contratacao" for row in mapping_rows))
        self.assertTrue(any(row["tipo_fluxo"] == "os" for row in mapping_rows))
        self.assertTrue(any(row["tipo_fluxo"] == "bm" for row in mapping_rows))
        self.assertTrue(any(row["tipo_fluxo"] == "aditivo" for row in mapping_rows))

    def test_indicadores_por_usuario_ignoram_solicitacoes_sem_data_solicitacao(self):
        solicitacao_sem_data = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base_prospeccao,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Sem data de solicitacao",
            status="Onboarding",
            fornecedor_escolhido=self.fornecedor,
        )
        solicitacao_sem_data.data_solicitacao = None

        rows = build_supply_user_indicator_rows(
            [self.solicitacao_prospeccao_concluida, solicitacao_sem_data],
            [self.solicitacao_contratacao_concluida],
            {self.solicitacao_prospeccao_concluida.pk: SimpleNamespace(data_hora=self.solicitacao_prospeccao_concluida.data_solicitacao + timedelta(days=4))},
            {self.solicitacao_contratacao_concluida.pk: SimpleNamespace(data_hora=self.solicitacao_contratacao_concluida.data_solicitacao + timedelta(days=8))},
        )

        user_rows = {item["usuario_id"]: item for item in rows}
        self.assertEqual(user_rows[self.coordenador.pk]["solicitacoes_vinculadas"], 2)
        self.assertEqual(user_rows[self.coordenador.pk]["concluidas"], 2)
        self.assertEqual(user_rows[self.coordenador.pk]["media_prazo"], 6.0)

    def test_indicadores_por_usuario_ignoram_solicitacoes_sem_auditoria(self):
        solicitacao_sem_auditoria = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base_prospeccao,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Sem auditoria",
            status="Em análise",
            fornecedor_escolhido=self.fornecedor,
        )

        rows = build_supply_user_indicator_rows(
            [self.solicitacao_prospeccao_concluida, solicitacao_sem_auditoria],
            [self.solicitacao_contratacao_concluida],
            {self.solicitacao_prospeccao_concluida.pk: SimpleNamespace(data_hora=self.solicitacao_prospeccao_concluida.data_solicitacao + timedelta(days=4))},
            {self.solicitacao_contratacao_concluida.pk: SimpleNamespace(data_hora=self.solicitacao_contratacao_concluida.data_solicitacao + timedelta(days=8))},
        )

        user_rows = {item["usuario_id"]: item for item in rows}
        self.assertEqual(user_rows[self.coordenador.pk]["solicitacoes_vinculadas"], 2)
        self.assertEqual(user_rows[self.coordenador.pk]["em_aberto"], 0)
        self.assertEqual(user_rows[self.coordenador.pk]["concluidas"], 2)
        self.assertEqual(user_rows[self.coordenador.pk]["media_prazo"], 6.0)

    def test_backlog_nao_contabiliza_solicitacoes_reprovadas_pelo_suprimento(self):
        SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base_prospeccao,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Prospeccao reprovada pelo suprimento",
            status="Reprovada pelo suprimento",
        )
        SolicitacaoContrato.objects.create(
            contrato=self.contrato_base_contratacao,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Contratacao reprovada pelo suprimento",
            status="Reprovada pelo suprimento",
        )

        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("indicadores_suprimento"))

        self.assertEqual(response.context["backlog_total"], 2)

    def test_backlog_contabiliza_solicitacoes_guarda_chuva_e_os(self):
        solicitacao_guarda_chuva = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base_contratacao,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Contratacao guarda-chuva em aberto",
            status="Em análise",
            guarda_chuva=True,
        )
        solicitacao_os = SolicitacaoOrdemServico.objects.create(
            contrato=self.contrato_fornecedor_contratacao,
            cod_projeto=self.contrato_base_contratacao,
            solicitante=self.gerente_contrato,
            lider_contrato=self.gerente_contrato,
            coordenador=self.coordenador,
            titulo="OS pendente",
            descricao="OS para backlog",
            status="pendente_gerente",
        )
        RegistroAuditoria.objects.create(
            content_type=ContentType.objects.get_for_model(SolicitacaoContrato),
            object_id=solicitacao_guarda_chuva.pk,
            acao="criado",
            usuario=self.suprimento,
            modelo=SolicitacaoContrato._meta.verbose_name.title(),
            representacao_objeto=str(solicitacao_guarda_chuva),
        )
        RegistroAuditoria.objects.create(
            content_type=ContentType.objects.get_for_model(SolicitacaoOrdemServico),
            object_id=solicitacao_os.pk,
            acao="criado",
            usuario=self.suprimento,
            modelo=SolicitacaoOrdemServico._meta.verbose_name.title(),
            representacao_objeto=str(solicitacao_os),
        )

        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("indicadores_suprimento"))

        self.assertEqual(response.context["backlog_total"], 4)
        self.assertEqual(response.context["backlog_os_total"], 1)
        self.assertEqual(response.context["backlog_guarda_chuva_total"], 1)
        self.assertEqual(response.context["guarda_chuva_status_rows"], [("Em análise", 1)])
        self.assertEqual(response.context["os_status_rows"], [("pendente_gerente", 1)])

    def test_cards_exibem_prazo_medio_para_os_e_guarda_chuva(self):
        solicitacao_guarda_chuva = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base_contratacao,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Contratacao guarda-chuva concluida",
            status="Onboarding",
            guarda_chuva=True,
            fornecedor_escolhido=self.fornecedor,
        )
        inicio_guarda_chuva = timezone.now() - timedelta(days=12)
        SolicitacaoContrato.objects.filter(pk=solicitacao_guarda_chuva.pk).update(
            data_solicitacao=inicio_guarda_chuva
        )
        solicitacao_guarda_chuva.refresh_from_db()
        RegistroAuditoria.objects.create(
            content_type=ContentType.objects.get_for_model(SolicitacaoContrato),
            object_id=solicitacao_guarda_chuva.pk,
            acao="atualizado",
            usuario=self.suprimento,
            modelo=SolicitacaoContrato._meta.verbose_name.title(),
            representacao_objeto=str(solicitacao_guarda_chuva),
            data_hora=inicio_guarda_chuva + timedelta(days=5),
        )

        solicitacao_os = SolicitacaoOrdemServico.objects.create(
            contrato=self.contrato_fornecedor_contratacao,
            cod_projeto=self.contrato_base_contratacao,
            solicitante=self.gerente_contrato,
            lider_contrato=self.gerente_contrato,
            coordenador=self.coordenador,
            titulo="OS concluida",
            descricao="OS concluida para prazo medio",
            status="finalizada",
        )
        criado_os = timezone.now() - timedelta(days=9)
        SolicitacaoOrdemServico.objects.filter(pk=solicitacao_os.pk).update(criado_em=criado_os)
        solicitacao_os.refresh_from_db()
        RegistroAuditoria.objects.create(
            content_type=ContentType.objects.get_for_model(SolicitacaoOrdemServico),
            object_id=solicitacao_os.pk,
            acao="atualizado",
            usuario=self.suprimento,
            modelo=SolicitacaoOrdemServico._meta.verbose_name.title(),
            representacao_objeto=str(solicitacao_os),
            data_hora=criado_os + timedelta(days=3),
        )

        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("indicadores_suprimento"))

        self.assertEqual(response.context["media_prazo_guarda_chuva"], 5.0)
        self.assertIsNone(response.context["media_prazo_os"])


class RankingFornecedoresTests(BaseUserTestCase):
    def setUp(self):
        self.suprimento = self.create_user("supranking", "suprimento")
        self.gerente_contrato = self.create_user("gcranking", "gerente_contrato")
        self.outro_gerente_contrato = self.create_user("gcoutranking", "gerente_contrato")
        self.gerente_lider = self.create_user("glranking", "gerente_lider")
        self.coordenador = self.create_user("coordranking", "coordenador")
        self.outro_coordenador = self.create_user("coordoutranking", "coordenador")
        self.centro = self.create_center("CTRANK", "Centro Ranking")
        self.outro_centro = self.create_center("CTOUTRANK", "Centro Outro Ranking")
        self.coordenador.centros.add(self.centro)
        self.outro_coordenador.centros.add(self.outro_centro)
        self.gerente_lider.centros.add(self.centro)

        self.fornecedor_ativo = self.create_supplier("Fornecedor Ativo")
        self.contrato_base_ativo = self.create_contract(
            codigo="PRJ-RANK-ATV",
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
        )
        self.contrato_ativo = self.create_supplier_contract(
            cod_projeto=self.contrato_base_ativo,
            empresa_terceira=self.fornecedor_ativo,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            status="ativo",
            num_contrato="CTRANK1",
        )
        self.contrato_ativo.valor_total = Decimal("1000.00")
        self.contrato_ativo.save(update_fields=["valor_total"])
        self.evento_ativo = self.create_event(
            contrato=self.contrato_ativo,
            empresa_terceira=self.fornecedor_ativo,
            data_prevista=timezone.localdate(),
        )
        self.evento_ativo.valor_previsto = Decimal("1000.00")
        self.evento_ativo.valor_pago = Decimal("400.00")
        self.evento_ativo.save(update_fields=["valor_previsto", "valor_pago"])

        self.contrato_base_encerrado = self.create_contract(
            codigo="PRJ-RANK-END",
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
        )
        self.contrato_encerrado = self.create_supplier_contract(
            cod_projeto=self.contrato_base_encerrado,
            empresa_terceira=self.fornecedor_ativo,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            status="encerrado",
            num_contrato="CTRANK2",
        )
        self.contrato_encerrado.valor_total = Decimal("9000.00")
        self.contrato_encerrado.save(update_fields=["valor_total"])
        self.evento_encerrado_mesmo_fornecedor = self.create_event(
            contrato=self.contrato_encerrado,
            empresa_terceira=self.fornecedor_ativo,
            data_prevista=timezone.localdate(),
        )
        self.evento_encerrado_mesmo_fornecedor.valor_previsto = Decimal("9000.00")
        self.evento_encerrado_mesmo_fornecedor.valor_pago = Decimal("8000.00")
        self.evento_encerrado_mesmo_fornecedor.save(update_fields=["valor_previsto", "valor_pago"])

        self.fornecedor_so_encerrado = self.create_supplier("Fornecedor Encerrado")
        self.contrato_base_so_encerrado = self.create_contract(
            codigo="PRJ-RANK-OLD",
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
        )
        self.contrato_so_encerrado = self.create_supplier_contract(
            cod_projeto=self.contrato_base_so_encerrado,
            empresa_terceira=self.fornecedor_so_encerrado,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            status="encerrado",
            num_contrato="CTRANK3",
        )
        self.contrato_so_encerrado.valor_total = Decimal("5000.00")
        self.contrato_so_encerrado.save(update_fields=["valor_total"])
        self.evento_so_encerrado = self.create_event(
            contrato=self.contrato_so_encerrado,
            empresa_terceira=self.fornecedor_so_encerrado,
            data_prevista=timezone.localdate(),
        )
        self.evento_so_encerrado.valor_previsto = Decimal("5000.00")
        self.evento_so_encerrado.valor_pago = Decimal("3000.00")
        self.evento_so_encerrado.save(update_fields=["valor_previsto", "valor_pago"])

        self.fornecedor_outro_escopo = self.create_supplier("Fornecedor Outro Escopo")
        self.contrato_base_outro_escopo = self.create_contract(
            codigo="PRJ-RANK-OTH",
            coordenador=self.outro_coordenador,
            lider_contrato=self.outro_gerente_contrato,
        )
        self.contrato_outro_escopo = self.create_supplier_contract(
            cod_projeto=self.contrato_base_outro_escopo,
            empresa_terceira=self.fornecedor_outro_escopo,
            coordenador=self.outro_coordenador,
            lider_contrato=self.outro_gerente_contrato,
            status="ativo",
            num_contrato="CTRANK4",
        )
        self.contrato_outro_escopo.valor_total = Decimal("2000.00")
        self.contrato_outro_escopo.save(update_fields=["valor_total"])
        self.evento_outro_escopo = self.create_event(
            contrato=self.contrato_outro_escopo,
            empresa_terceira=self.fornecedor_outro_escopo,
            data_prevista=timezone.localdate(),
        )
        self.evento_outro_escopo.valor_previsto = Decimal("2000.00")
        self.evento_outro_escopo.valor_pago = Decimal("1000.00")
        self.evento_outro_escopo.save(update_fields=["valor_previsto", "valor_pago"])

    def test_ranking_fornecedores_exclui_fornecedor_com_apenas_contrato_encerrado(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("ranking_fornecedores"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "FORNECEDOR ATIVO")
        self.assertNotContains(response, "FORNECEDOR ENCERRADO")

    def test_ranking_fornecedores_ignora_eventos_de_contratos_encerrados(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("ranking_fornecedores"))

        self.assertEqual(response.status_code, 200)
        dados_por_fornecedor = {item["fornecedor"]: item for item in response.context["dados"]}
        self.assertIn("FORNECEDOR ATIVO", dados_por_fornecedor)
        self.assertEqual(dados_por_fornecedor["FORNECEDOR ATIVO"]["valor_total_contratos"], Decimal("1000.00"))
        self.assertEqual(dados_por_fornecedor["FORNECEDOR ATIVO"]["valor_previsto"], Decimal("1000.00"))
        self.assertEqual(dados_por_fornecedor["FORNECEDOR ATIVO"]["valor_pago"], Decimal("400.00"))

    def test_ranking_fornecedores_restringe_gerente_contrato_ao_proprio_vinculo(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(reverse("ranking_fornecedores"))

        self.assertEqual(response.status_code, 200)
        dados = response.context["dados"]
        self.assertEqual(len(dados), 1)
        self.assertEqual(dados[0]["fornecedor"], "FORNECEDOR ATIVO")
        self.assertNotContains(response, "FORNECEDOR OUTRO ESCOPO")

    def test_ranking_fornecedores_restringe_gerente_lider_ao_mesmo_centro(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("ranking_fornecedores"))

        self.assertEqual(response.status_code, 200)
        dados = response.context["dados"]
        self.assertEqual(len(dados), 1)
        self.assertEqual(dados[0]["fornecedor"], "FORNECEDOR ATIVO")
        self.assertNotContains(response, "FORNECEDOR OUTRO ESCOPO")

    def test_ranking_fornecedores_informa_projetos_ativos(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("ranking_fornecedores"))

        self.assertEqual(response.status_code, 200)
        dados_por_fornecedor = {item["fornecedor"]: item for item in response.context["dados"]}
        self.assertEqual(dados_por_fornecedor["FORNECEDOR ATIVO"]["projetos_ativos"], ["PRJ-RANK-ATV"])
        self.assertContains(response, "PRJ-RANK-ATV")

    def test_ranking_fornecedores_nao_duplica_mesmo_contrato_por_multiplos_coordenadores_do_mesmo_centro(self):
        coordenador_extra_mesmo_centro = self.create_user("coordrankextra", "coordenador")
        coordenador_extra_mesmo_centro.centros.add(self.centro)
        self.contrato_ativo.coordenadores.add(self.coordenador, coordenador_extra_mesmo_centro)

        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("ranking_fornecedores"))

        self.assertEqual(response.status_code, 200)
        dados_por_fornecedor = {item["fornecedor"]: item for item in response.context["dados"]}
        self.assertEqual(dados_por_fornecedor["FORNECEDOR ATIVO"]["valor_total_contratos"], Decimal("1000.00"))
        self.assertEqual(dados_por_fornecedor["FORNECEDOR ATIVO"]["valor_previsto"], Decimal("1000.00"))
        self.assertEqual(dados_por_fornecedor["FORNECEDOR ATIVO"]["valor_pago"], Decimal("400.00"))


class ClienteAjaxTests(BaseUserTestCase):
    def test_add_cliente_permite_cadastro_para_lider_contrato(self):
        user = self.create_user("lidercliente", "lider_contrato")
        self.client.force_login(user)

        response = self.client.post(
            reverse("add_cliente"),
            {
                "nome": "Cliente Ajax",
                "cpf_cnpj": "12.345.678/0001-99",
                "email": "clienteajax@example.com",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["nome"], "CLIENTE AJAX")
        self.assertTrue(Cliente.objects.filter(nome="CLIENTE AJAX").exists())

    def test_add_cliente_bloqueia_usuario_sem_permissao(self):
        user = self.create_user("coordenadorcliente", "coordenador")
        self.client.force_login(user)

        response = self.client.post(
            reverse("add_cliente"),
            {
                "nome": "Cliente Bloqueado",
                "cpf_cnpj": "98.765.432/0001-11",
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Cliente.objects.filter(nome="Cliente Bloqueado").exists())

    def test_tela_nova_solicitacao_prospeccao_exibe_modal_de_cliente(self):
        user = self.create_user("liderprosp", "lider_contrato")
        self.client.force_login(user)

        response = self.client.get(reverse("nova_solicitacao_prospeccao"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="modalCliente"')
        self.assertContains(response, reverse("add_cliente"))
        self.assertContains(response, 'name="valor_vendido"', html=False)
        self.assertContains(response, 'class="form-control money"', html=False)

    def test_tela_nova_solicitacao_contrato_exibe_modal_de_cliente(self):
        user = self.create_user("lidercontr", "lider_contrato")
        self.client.force_login(user)

        response = self.client.get(reverse("nova_solicitacao_contrato"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="modalCliente"')
        self.assertContains(response, reverse("add_cliente"))
        self.assertContains(response, 'name="valor_vendido"', html=False)
        self.assertContains(response, 'class="form-control money"', html=False)
        self.assertContains(response, "Objeto de contrato")
        self.assertNotContains(response, "Escopo de Contratação")
        self.assertEqual(response.context["form"].fields["descricao"].label, "Objeto de contrato")

    def test_cliente_criado_via_ajax_aparece_em_nova_solicitacao_prospeccao(self):
        user = self.create_user("liderprospajax", "lider_contrato")
        self.client.force_login(user)

        create_response = self.client.post(
            reverse("add_cliente"),
            {
                "nome": "Cliente Prospeccao Ajax",
                "cpf_cnpj": "11.222.333/0001-44",
                "email": "clienteprospajax@example.com",
            },
        )

        self.assertEqual(create_response.status_code, 200)

        response = self.client.get(reverse("nova_solicitacao_prospeccao"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "CLIENTE PROSPECCAO AJAX")
        self.assertContains(response, 'id="clienteSelect"')


class AuxiliaryAjaxEndpointsTests(BaseUserTestCase):
    def setUp(self):
        self.suprimento = self.create_user("supaux", "suprimento")
        self.financeiro = self.create_user("finaux", "financeiro")
        self.lider = self.create_user("lideraux", "lider_contrato")
        self.coordenador = self.create_user("coordaux", "coordenador")
        self.contrato_base = self.create_contract(
            codigo="PRJ-AUX",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-AUX-001",
        )
        self.evento = self.create_event(
            contrato=self.contrato_terceiro,
            data_prevista=date(2026, 6, 10),
        )
        self.os = self.create_os(
            contrato=self.contrato_terceiro,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            prazo_execucao=date(2026, 6, 20),
        )

    def test_buscar_proxima_data_pagamento_sem_data_retorna_none(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("buscar_proxima_data_pagamento"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"data": None})

    def test_buscar_proxima_data_pagamento_retorna_primeira_data_disponivel(self):
        CalendarioPagamento.objects.create(data_pagamento=date(2026, 6, 20))
        CalendarioPagamento.objects.create(data_pagamento=date(2026, 6, 15))
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("buscar_proxima_data_pagamento"),
            {"data_prevista": "2026-06-12"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"data": "2026-06-15"})

    def test_buscar_proxima_data_pagamento_considera_entrega_e_igualdade(self):
        for dia in (date(2025, 6, 30), date(2026, 8, 29), date(2026, 9, 30),
                    date(2026, 10, 30), date(2026, 11, 28), date(2026, 12, 30)):
            CalendarioPagamento.objects.create(data_pagamento=dia)
        self.client.force_login(self.suprimento)
        url = reverse("buscar_proxima_data_pagamento")

        for entrega, esperado in (
            ("2026-11-05", "2026-11-28"),
            ("2026-11-28", "2026-11-28"),
            ("2026-12-31", None),
            ("data-invalida", None),
        ):
            with self.subTest(entrega=entrega):
                response = self.client.get(url, {"data_prevista": entrega})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"data": esperado})

    def test_formularios_de_cadastro_sugerem_data_sem_impedir_escolha_manual(self):
        prospeccao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção para evento",
        )
        solicitacao_contrato = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Contratação para evento",
        )
        self.client.force_login(self.suprimento)
        for nome, pk in (
            ("cadastrar_evento", prospeccao.pk),
            ("cadastrar_evento_solicitacao", solicitacao_contrato.pk),
            ("cadastrar_evento_contrato", self.contrato_terceiro.pk),
        ):
            with self.subTest(formulario=nome):
                response = self.client.get(reverse(nome, args=[pk]))
                self.assertContains(response, 'pagamento.on("input change"')
                self.assertContains(response, 'entrega.on("change"')

        response = self.client.post(
            reverse("cadastrar_evento_contrato", args=[self.contrato_terceiro.pk]),
            {
                "descricao": "Pagamento escolhido manualmente",
                "data_prevista": "2026-11-05",
                "valor_previsto": "100,00",
                "data_prevista_pagamento": "2026-12-15",
            },
        )
        self.assertEqual(response.status_code, 302)
        evento = Evento.objects.get(descricao="Pagamento escolhido manualmente")
        self.assertEqual(evento.data_prevista_pagamento, date(2026, 12, 15))

    def test_cadastrar_bm_retorna_erros_json_quando_formulario_e_invalido(self):
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_bm", args=[self.contrato_terceiro.pk, self.evento.pk]),
            {
                "parcela_paga": 1,
                "valor_pago": "500,00",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["success"])
        self.assertIn("numero_bm", payload["errors"])

    def test_cadastrar_nf_os_retorna_erros_json_quando_formulario_e_invalido(self):
        self.client.force_login(self.financeiro)

        response = self.client.post(
            reverse("cadastrar_nf_os", args=[self.os.pk]),
            {
                "parcela_paga": 1,
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["success"])
        self.assertIn("valor_pago", payload["errors"])

    def test_editar_bm_sem_permissao_retorna_403_json(self):
        bm = BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=77,
            parcela_paga=1,
            valor_pago=Decimal("500.00"),
            data_pagamento=date(2026, 6, 12),
        )
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("editar_bm", args=[bm.pk]),
            {
                "numero_bm": 77,
                "parcela_paga": 2,
                "valor_pago": "600,00",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"success": False, "error": "Sem permissão."})

    def test_cliente_criado_via_ajax_aparece_em_nova_solicitacao_contrato(self):
        user = self.create_user("lidercontrajax", "lider_contrato")
        self.client.force_login(user)

        create_response = self.client.post(
            reverse("add_cliente"),
            {
                "nome": "Cliente Contratacao Ajax",
                "cpf_cnpj": "55.666.777/0001-88",
                "email": "clientecontrajax@example.com",
            },
        )

        self.assertEqual(create_response.status_code, 200)

        response = self.client.get(reverse("nova_solicitacao_contrato"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "CLIENTE CONTRATACAO AJAX")
        self.assertContains(response, 'id="clienteSelect"')


class ReportSuprimentoViewTests(BaseUserTestCase):
    def test_report_suprimento_bloqueia_usuario_de_outro_grupo(self):
        user = self.create_user("lider", "lider_contrato")
        self.client.force_login(user)

        response = self.client.post(reverse("enviar_report_suprimento"), follow=True)

        self.assertRedirects(response, reverse("home"))
        messages = [message.message for message in get_messages(response.wsgi_request)]
        self.assertIn("Você não tem permissão para isso!", messages)
        self.assertEqual(len(mail.outbox), 0)

    def test_report_suprimento_requer_post(self):
        user = self.create_user("supri", "suprimento")
        self.client.force_login(user)

        response = self.client.get(reverse("enviar_report_suprimento"))

        self.assertRedirects(response, reverse("home"))
        self.assertEqual(len(mail.outbox), 0)

    def test_report_suprimento_exige_email_no_usuario(self):
        user = self.create_user("supri", "suprimento", email="")
        self.client.force_login(user)

        response = self.client.post(reverse("enviar_report_suprimento"), follow=True)

        self.assertRedirects(response, reverse("home"))
        messages = [message.message for message in get_messages(response.wsgi_request)]
        self.assertIn("Seu usuário não possui e-mail cadastrado.", messages)
        self.assertEqual(len(mail.outbox), 0)

    def test_report_suprimento_post_envia_email_para_o_proprio_usuario(self):
        user = self.create_user("supri", "suprimento", email="suprimento@example.com")
        self.client.force_login(user)

        response = self.client.post(reverse("enviar_report_suprimento"), follow=True)

        self.assertRedirects(response, reverse("home"))
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ["suprimento@example.com"])
        self.assertEqual(email.subject, "Report Semanal de Suprimentos")

        messages = [message.message for message in get_messages(response.wsgi_request)]
        self.assertIn("Report enviado para suprimento@example.com.", messages)


class PermissionHelperTests(BaseUserTestCase):
    def test_user_shares_center_with_coordinator_returns_true_when_centers_intersect(self):
        centro = self.create_center()
        gerente_lider = self.create_user("gl", "gerente_lider")
        coordenador = self.create_user("coord", "coordenador")
        gerente_lider.centros.add(centro)
        coordenador.centros.add(centro)

        self.assertTrue(user_shares_center_with_coordinator(gerente_lider, coordenador))

    def test_user_shares_center_with_coordinator_returns_false_without_intersection(self):
        centro_a = self.create_center("CTA", "Centro A")
        centro_b = self.create_center("CTB", "Centro B")
        gerente_lider = self.create_user("gl", "gerente_lider")
        coordenador = self.create_user("coord", "coordenador")
        gerente_lider.centros.add(centro_a)
        coordenador.centros.add(centro_b)

        self.assertFalse(user_shares_center_with_coordinator(gerente_lider, coordenador))

    def test_can_user_manage_supplier_choice_respects_group_rules(self):
        centro = self.create_center()
        lider = self.create_user("lider", "lider_contrato")
        outro_lider = self.create_user("outro", "lider_contrato")
        gerente_lider = self.create_user("gl", "gerente_lider")
        gerente_contrato = self.create_user("gc", "gerente_contrato")
        coordenador = self.create_user("coord", "coordenador")
        gerente_lider.centros.add(centro)
        coordenador.centros.add(centro)
        contrato = self.create_contract(codigo="PRJ-SUP", coordenador=coordenador, lider_contrato=lider)
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=contrato,
            coordenador=coordenador,
            lider_contrato=lider,
            descricao="Solicitação teste",
            status="Triagem realizada",
        )

        self.assertTrue(can_user_manage_supplier_choice(lider, solicitacao))
        self.assertFalse(can_user_manage_supplier_choice(outro_lider, solicitacao))
        self.assertTrue(can_user_manage_supplier_choice(gerente_contrato, solicitacao))
        self.assertTrue(can_user_manage_supplier_choice(gerente_lider, solicitacao))

    def test_diretoria_pode_assumir_permissoes_de_gerente_contrato_quando_ausente(self):
        centro = self.create_center()
        lider = self.create_user("lider_sub", "lider_contrato")
        diretoria = self.create_user("dir_sub", "diretoria")
        gerente_contrato = self.create_user("gc_sub", "gerente_contrato")
        coordenador = self.create_user("coord_sub", "coordenador")
        coordenador.centros.add(centro)
        gerente_contrato.gerente_contrato_ausente = True
        gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        contrato = self.create_contract(codigo="PRJ-SUB", coordenador=coordenador, lider_contrato=lider)
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=contrato,
            coordenador=coordenador,
            lider_contrato=lider,
            descricao="Solicitação substituição",
            status="Triagem realizada",
        )
        os_obj = SimpleNamespace(lider_contrato=lider, coordenador=coordenador)

        self.assertTrue(user_has_gerente_contrato_role(diretoria))
        self.assertTrue(can_user_manage_supplier_choice(diretoria, solicitacao))
        self.assertTrue(can_user_manage_event_delivery(diretoria, SimpleNamespace(lider_contrato=lider, coordenador=coordenador)))
        self.assertTrue(can_user_manage_os_delivery(diretoria, os_obj))
        self.assertTrue(can_user_request_contract_addendum(diretoria, self.create_supplier_contract(cod_projeto=contrato, coordenador=coordenador, lider_contrato=lider)))

    def test_diretoria_nao_assume_permissoes_de_gerente_contrato_sem_ausencia(self):
        centro = self.create_center()
        lider = self.create_user("lider_sem_sub", "lider_contrato")
        diretoria = self.create_user("dir_sem_sub", "diretoria")
        self.create_user("gc_sem_sub", "gerente_contrato")
        coordenador = self.create_user("coord_sem_sub", "coordenador")
        coordenador.centros.add(centro)
        contrato = self.create_contract(codigo="PRJ-SEM-SUB", coordenador=coordenador, lider_contrato=lider)
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=contrato,
            coordenador=coordenador,
            lider_contrato=lider,
            descricao="Solicitação sem substituição",
            status="Triagem realizada",
        )

        self.assertFalse(user_has_gerente_contrato_role(diretoria))
        self.assertFalse(can_user_manage_supplier_choice(diretoria, solicitacao))
        self.assertFalse(can_user_manage_event_delivery(diretoria, SimpleNamespace(lider_contrato=lider, coordenador=coordenador)))
        self.assertFalse(can_user_manage_os_delivery(diretoria, SimpleNamespace(lider_contrato=lider, coordenador=coordenador)))
        self.assertFalse(can_user_request_contract_addendum(
            diretoria,
            self.create_supplier_contract(cod_projeto=contrato, coordenador=coordenador, lider_contrato=lider),
        ))

    def test_gerente_contrato_inativo_ausente_nao_habilita_cobertura_da_diretoria(self):
        diretoria = self.create_user("dir_gc_inativo", "diretoria")
        gerente_contrato = self.create_user("gc_inativo_ausente", "gerente_contrato")
        gerente_contrato.gerente_contrato_ausente = True
        gerente_contrato.is_active = False
        gerente_contrato.save(update_fields=["gerente_contrato_ausente", "is_active"])

        self.assertEqual(get_gerente_contrato_action_groups(), {"gerente_contrato"})
        self.assertFalse(user_has_gerente_contrato_role(diretoria))

    def test_grupos_de_acao_incluem_diretoria_somente_quando_gerente_contrato_ausente(self):
        gerente_contrato = self.create_user("gc_action_groups", "gerente_contrato")

        self.assertEqual(get_gerente_contrato_action_groups(), {"gerente_contrato"})

        gerente_contrato.gerente_contrato_ausente = True
        gerente_contrato.save(update_fields=["gerente_contrato_ausente"])

        self.assertEqual(get_gerente_contrato_action_groups(), {"gerente_contrato", "diretoria"})

    def test_menu_diretoria_nao_exibe_atalhos_de_criacao_ao_cobrir_gerente_contrato(self):
        diretoria = self.create_user("dir_menu_cobertura", "diretoria")
        gerente_contrato = self.create_user("gc_menu_ausente", "gerente_contrato")
        gerente_contrato.gerente_contrato_ausente = True
        gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        self.client.force_login(diretoria)

        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Lista de Solicitações")
        self.assertNotContains(response, "Solicitação de Contratação")
        self.assertNotContains(response, "Solicitação de Prospecção")
        self.assertNotContains(response, "Solicitação de Contrato Guarda-chuva")

    def test_group_emails_expande_gerente_contrato_e_envio_remove_email_da_diretoria(self):
        gerente_contrato = self.create_user("gc_email_ausente", "gerente_contrato", email="gc.ausente@example.com")
        diretoria = self.create_user("dir_email_ausente", "diretoria", email="dir.ausente@example.com")
        gerente_contrato.gerente_contrato_ausente = True
        gerente_contrato.save(update_fields=["gerente_contrato_ausente"])

        emails = _group_emails("gerente_contrato")

        self.assertIn(gerente_contrato.email, emails)
        self.assertIn(diretoria.email, emails)

        app_send_mail("Teste ausencia", "Mensagem", "no-reply@example.com", emails)

        self.assertEqual(len(mail.outbox), 1)
        self.assertCountEqual(mail.outbox[0].to, [gerente_contrato.email])
        self.assertNotIn(diretoria.email, mail.outbox[0].to)

    def test_envio_preserva_email_de_suprimento_compartilhado_com_diretoria(self):
        email_compartilhado = "bianca.abreu@example.com"
        suprimento = self.create_user("bianca_abreu_email", "suprimento", email=email_compartilhado)
        self.create_user("diretoria_email_compartilhado", "diretoria", email=email_compartilhado)
        diretoria = self.create_user("diretoria_email_exclusivo", "diretoria", email="diretoria.exclusivo@example.com")
        gerente_contrato = self.create_user("gc_email_compartilhado", "gerente_contrato", email="gc.compartilhado@example.com")
        gerente_contrato.gerente_contrato_ausente = True
        gerente_contrato.save(update_fields=["gerente_contrato_ausente"])

        app_send_mail(
            "Teste suprimento",
            "Mensagem",
            "no-reply@example.com",
            [suprimento.email, diretoria.email, gerente_contrato.email],
        )

        self.assertEqual(len(mail.outbox), 1)
        self.assertCountEqual(mail.outbox[0].to, [email_compartilhado, gerente_contrato.email])

    def test_normalize_email_text_corrige_mojibake_de_acentuacao(self):
        self.assertEqual(
            normalize_email_text("SolicitaÃ§Ã£o de contrataÃ§Ã£o aprovada"),
            "Solicitação de contratação aprovada",
        )

    def test_send_mail_normaliza_assunto_corpo_e_html(self):
        app_send_mail(
            "SolicitaÃ§Ã£o aprovada",
            "NÃ£o foi possÃ­vel enviar a notificaÃ§Ã£o.",
            "no-reply@example.com",
            ["destinatario@example.com"],
            html_message="<p>AÃ§Ã£o necessÃ¡ria</p>",
        )

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Solicitação aprovada")
        self.assertEqual(mail.outbox[0].body, "Não foi possível enviar a notificação.")
        self.assertEqual(mail.outbox[0].alternatives[0][0], "<p>Ação necessária</p>")

    def test_can_user_manage_supplier_choice_blocks_gerente_lider_outside_center(self):
        centro_a = self.create_center("CTA", "Centro A")
        centro_b = self.create_center("CTB", "Centro B")
        lider = self.create_user("lider", "lider_contrato")
        gerente_lider = self.create_user("gl", "gerente_lider")
        coordenador = self.create_user("coord", "coordenador")
        gerente_lider.centros.add(centro_a)
        coordenador.centros.add(centro_b)
        contrato = self.create_contract(codigo="PRJ-NO", coordenador=coordenador, lider_contrato=lider)
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=contrato,
            coordenador=coordenador,
            lider_contrato=lider,
            descricao="Solicitação teste",
            status="Triagem realizada",
        )

        self.assertFalse(can_user_manage_supplier_choice(gerente_lider, solicitacao))

    def test_can_user_manage_event_delivery_respects_group_rules(self):
        centro = self.create_center()
        lider = self.create_user("lider", "lider_contrato")
        outro_lider = self.create_user("outro", "lider_contrato")
        gerente_lider = self.create_user("gl", "gerente_lider")
        gerente_contrato = self.create_user("gc", "gerente_contrato")
        coordenador = self.create_user("coord", "coordenador")
        gerente_lider.centros.add(centro)
        coordenador.centros.add(centro)
        contrato = SimpleNamespace(lider_contrato=lider, coordenador=coordenador)

        self.assertTrue(can_user_manage_event_delivery(lider, contrato))
        self.assertFalse(can_user_manage_event_delivery(outro_lider, contrato))
        self.assertTrue(can_user_manage_event_delivery(gerente_contrato, contrato))
        self.assertFalse(can_user_manage_event_delivery(gerente_lider, contrato))
        self.assertTrue(can_user_view_event_delivery_details(gerente_lider, contrato))
        contrato_com_gerente_lider_como_lider = SimpleNamespace(lider_contrato=gerente_lider, coordenador=coordenador)
        self.assertTrue(can_user_manage_event_delivery(gerente_lider, contrato_com_gerente_lider_como_lider))

    def test_can_user_manage_os_delivery_respects_group_rules(self):
        centro = self.create_center()
        lider = self.create_user("lider", "lider_contrato")
        outro_lider = self.create_user("outro", "lider_contrato")
        gerente_lider = self.create_user("gl", "gerente_lider")
        gerente_contrato = self.create_user("gc", "gerente_contrato")
        coordenador = self.create_user("coord", "coordenador")
        gerente_lider.centros.add(centro)
        coordenador.centros.add(centro)
        os_obj = SimpleNamespace(lider_contrato=lider, coordenador=coordenador)

        self.assertTrue(can_user_manage_os_delivery(lider, os_obj))
        self.assertFalse(can_user_manage_os_delivery(outro_lider, os_obj))
        self.assertTrue(can_user_manage_os_delivery(gerente_contrato, os_obj))
        self.assertTrue(can_user_manage_os_delivery(gerente_lider, os_obj))
        self.assertFalse(can_user_manage_os_delivery(None, os_obj))


class HelperFunctionTests(BaseUserTestCase):
    def test_get_week_ranges_returns_expected_boundaries(self):
        reference = date(2026, 4, 24)  # sexta-feira

        weeks = get_week_ranges(reference)

        self.assertEqual(weeks["current_week_start"], date(2026, 4, 20))
        self.assertEqual(weeks["current_week_end"], date(2026, 4, 26))
        self.assertEqual(weeks["previous_week_start"], date(2026, 4, 13))
        self.assertEqual(weeks["previous_week_end"], date(2026, 4, 19))
        self.assertEqual(weeks["next_week_start"], date(2026, 4, 27))
        self.assertEqual(weeks["next_week_end"], date(2026, 5, 3))

    def test_is_request_concluded_by_status(self):
        contrato = self.create_contract(codigo="PRJ-HELP")
        guarda_chuva = self.create_supplier_contract(
            cod_projeto=contrato,
            guarda_chuva=True,
            num_contrato="CT-HELP",
        )
        solicitante = self.create_user("solicitante", "lider_contrato")

        prospeccao = SolicitacaoProspeccao(contrato=contrato, status="Onboarding")
        solicitacao_contrato = SolicitacaoContrato(status="Onboarding")
        solicitacao_os = SolicitacaoOrdemServico(
            contrato=guarda_chuva,
            solicitante=solicitante,
            titulo="OS",
            descricao="Descrição",
            status="finalizada",
        )
        solicitacao_os_pendente = SolicitacaoOrdemServico(
            contrato=guarda_chuva,
            solicitante=solicitante,
            titulo="OS pendente",
            descricao="Descrição",
            status="pendente_gerente",
        )

        self.assertTrue(is_request_concluded(prospeccao))
        self.assertTrue(is_request_concluded(solicitacao_contrato))
        self.assertTrue(is_request_concluded(solicitacao_os))
        self.assertFalse(is_request_concluded(solicitacao_os_pendente))

    def test_format_request_line_uses_type_id_and_status(self):
        contrato = self.create_contract(codigo="PRJ-LINE")
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=contrato,
            descricao="Comprar serviço especializado",
            status="Triagem realizada",
        )

        line = format_request_line("Prospecção", solicitacao)

        self.assertIn("Prospecção", line)
        self.assertIn(f"#{solicitacao.id}", line)
        self.assertIn("Triagem realizada", line)

    def test_send_request_notification_to_management_sends_only_to_valid_recipients(self):
        self.create_user("diretor", "diretoria", email="diretor@example.com")
        self.create_user("gerente_contrato", "gerente_contrato", email="gc@example.com")
        self.create_user("sem_email", "diretoria", email="")
        self.create_user("lider", "lider_contrato", email="lider@example.com")

        send_request_notification_to_management("Nova solicitação", "Mensagem de teste")

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.subject, "Nova solicitação")
        self.assertCountEqual(email.to, ["gc@example.com"])
        self.assertNotIn("diretor@example.com", email.to)


class WeeklyReportBuilderTests(BaseUserTestCase):
    def test_build_weekly_supply_report_includes_expected_sections_and_records(self):
        reference_date = date(2026, 4, 24)
        weeks = get_week_ranges(reference_date)

        suprimento = self.create_user("supri", "suprimento", email="supri@example.com")
        coordenador = self.create_user("coord", "coordenador")
        lider = self.create_user("lider", "lider_contrato")
        cliente = self.create_client("Cliente Report", "22.222.222/0001-22")
        contrato = self.create_contract(
            codigo="PRJ-REPORT",
            cliente=cliente,
            coordenador=coordenador,
            lider_contrato=lider,
        )
        fornecedor = self.create_supplier("Fornecedor Report", "33.333.333/0001-33")
        contrato_terceiro = self.create_supplier_contract(
            cod_projeto=contrato,
            empresa_terceira=fornecedor,
            coordenador=coordenador,
            lider_contrato=lider,
            guarda_chuva=True,
            status="encerrado",
            num_contrato="CTR-REPORT",
        )
        contrato_terceiro.data_fim = weeks["previous_week_end"]
        contrato_terceiro.save(update_fields=["data_fim"])

        prospeccao = SolicitacaoProspeccao.objects.create(
            contrato=contrato,
            coordenador=coordenador,
            lider_contrato=lider,
            descricao="Prospecção semanal",
            status="Em análise",
        )
        SolicitacaoProspeccao.objects.filter(pk=prospeccao.pk).update(
            data_solicitacao=timezone.make_aware(
                datetime.combine(weeks["previous_week_start"], datetime.min.time())
            )
        )
        prospeccao.refresh_from_db()

        solicitacao_pendente = SolicitacaoContrato.objects.create(
            contrato=contrato,
            coordenador=coordenador,
            lider_contrato=lider,
            descricao="Contratação pendente geral",
            status="Em análise",
        )
        SolicitacaoContrato.objects.filter(pk=solicitacao_pendente.pk).update(
            data_solicitacao=timezone.make_aware(
                datetime.combine(weeks["current_week_start"], datetime.min.time())
            )
        )

        solicitacao_os = SolicitacaoOrdemServico.objects.create(
            contrato=contrato_terceiro,
            cod_projeto=contrato,
            solicitante=lider,
            lider_contrato=lider,
            coordenador=coordenador,
            titulo="OS semanal",
            descricao="OS criada na semana anterior",
            status="finalizada",
        )
        SolicitacaoOrdemServico.objects.filter(pk=solicitacao_os.pk).update(
            criado_em=timezone.make_aware(
                datetime.combine(weeks["previous_week_start"], datetime.min.time())
            )
        )

        Evento.objects.create(
            empresa_terceira=fornecedor,
            contrato_terceiro=contrato_terceiro,
            descricao="Entrega semana anterior",
            data_prevista=weeks["previous_week_end"],
            data_entrega=weeks["previous_week_end"],
            realizado=True,
        )
        Evento.objects.create(
            empresa_terceira=fornecedor,
            contrato_terceiro=contrato_terceiro,
            descricao="Entrega semana atual",
            data_prevista=weeks["current_week_start"],
            realizado=False,
        )
        Evento.objects.create(
            empresa_terceira=fornecedor,
            contrato_terceiro=contrato_terceiro,
            descricao="Evento atrasado sem entrega",
            data_prevista=weeks["previous_week_start"],
            realizado=False,
        )
        contrato_proxima_semana = self.create_supplier_contract(
            cod_projeto=contrato,
            empresa_terceira=fornecedor,
            coordenador=coordenador,
            lider_contrato=lider,
            guarda_chuva=False,
            status="ativo",
            num_contrato="CTR-NEXT",
        )
        contrato_proxima_semana.data_fim = weeks["next_week_start"]
        contrato_proxima_semana.save(update_fields=["data_fim"])

        contrato_atrasado = self.create_supplier_contract(
            cod_projeto=contrato,
            empresa_terceira=fornecedor,
            coordenador=coordenador,
            lider_contrato=lider,
            guarda_chuva=False,
            status="ativo",
            num_contrato="CTR-OVERDUE",
        )
        contrato_atrasado.data_fim = weeks["previous_week_start"]
        contrato_atrasado.save(update_fields=["data_fim"])

        with patch("gestao_contratos.views.timezone.localdate", return_value=reference_date):
            html = build_weekly_supply_report(suprimento)

        self.assertIn("Report Semanal de Suprimentos", html)
        self.assertIn("Semana anterior", html)
        self.assertIn("Semana atual", html)
        self.assertIn("Próxima semana", html)
        self.assertIn("Pendências gerais", html)
        self.assertIn("Solicitação para PRJ-REPORT - CLIENTE REPORT", html)
        self.assertIn("OS semanal", html)
        self.assertIn("Entrega semana anterior", html)
        self.assertIn("Entrega semana atual", html)
        self.assertIn("Contratação", html)
        self.assertIn("Em análise", html)
        self.assertIn("Evento atrasado sem entrega", html)
        self.assertIn("FORNECEDOR REPORT", html)
        self.assertIn("Solicitações criadas", html)
        self.assertIn("Todas as solicitações pendentes", html)
        self.assertIn("Eventos previstos que não foram entregues", html)
        self.assertIn("Contratos com data fim vencida e ainda não encerrados", html)
        self.assertIn("Contratos previstos para finalizar na próxima semana", html)
        self.assertIn("Ativo", html)

    def test_build_weekly_supply_report_excludes_requests_rejected_by_supply(self):
        reference_date = date(2026, 4, 24)
        weeks = get_week_ranges(reference_date)

        suprimento = self.create_user("supri", "suprimento", email="supri@example.com")
        coordenador = self.create_user("coord", "coordenador")
        lider = self.create_user("lider", "lider_contrato")
        cliente = self.create_client("Cliente Report", "22.222.222/0001-22")
        contrato = self.create_contract(
            codigo="PRJ-REPORT",
            cliente=cliente,
            coordenador=coordenador,
            lider_contrato=lider,
        )

        prospeccao_reprovada = SolicitacaoProspeccao.objects.create(
            contrato=contrato,
            coordenador=coordenador,
            lider_contrato=lider,
            descricao="Prospecção reprovada pelo suprimento",
            status="Reprovada pelo suprimento",
        )
        SolicitacaoProspeccao.objects.filter(pk=prospeccao_reprovada.pk).update(
            data_solicitacao=timezone.make_aware(
                datetime.combine(weeks["previous_week_start"], datetime.min.time())
            )
        )

        contratacao_reprovada = SolicitacaoContrato.objects.create(
            contrato=contrato,
            coordenador=coordenador,
            lider_contrato=lider,
            descricao="Contratação reprovada pelo suprimento",
            status="Reprovada pelo suprimento",
        )
        SolicitacaoContrato.objects.filter(pk=contratacao_reprovada.pk).update(
            data_solicitacao=timezone.make_aware(
                datetime.combine(weeks["previous_week_start"], datetime.min.time())
            )
        )

        with patch("gestao_contratos.views.timezone.localdate", return_value=reference_date):
            html = build_weekly_supply_report(suprimento)

        self.assertNotIn("Prospecção reprovada pelo suprimento", html)
        self.assertNotIn("Contratação reprovada pelo suprimento", html)

    def test_build_weekly_supply_report_does_not_render_none_for_guardachuva_without_project(self):
        reference_date = date(2026, 4, 24)
        weeks = get_week_ranges(reference_date)

        suprimento = self.create_user("supri_guardachuva", "suprimento")
        coordenador = self.create_user("coord_guardachuva", "coordenador")
        lider = self.create_user("lider_guardachuva", "lider_contrato")
        fornecedor = self.create_supplier("Fornecedor Guarda Chuva", "33.333.333/0001-44")

        solicitacao = SolicitacaoContrato.objects.create(
            contrato=None,
            coordenador=coordenador,
            lider_contrato=lider,
            fornecedor_escolhido=fornecedor,
            descricao="Contratação guarda-chuva semanal",
            guarda_chuva=True,
            status="Solicitação de contratação",
        )
        SolicitacaoContrato.objects.filter(pk=solicitacao.pk).update(
            data_solicitacao=timezone.make_aware(
                datetime.combine(weeks["previous_week_start"], datetime.min.time())
            )
        )

        with patch("gestao_contratos.views.timezone.localdate", return_value=reference_date):
            html = build_weekly_supply_report(suprimento)

        self.assertIn("Solicitação guarda-chuva para FORNECEDOR GUARDA CHUVA", html)
        self.assertNotIn("Solicitação para None", html)


class ApproveFornecedorGerenteTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.coordenador = self.create_user("coord", "coordenador")
        self.lider = self.create_user("lider", "lider_contrato")
        self.gerente_contrato = self.create_user("gc", "gerente_contrato")
        self.gerente_lider = self.create_user("gl", "gerente_lider")
        self.suprimento = self.create_user("supri", "suprimento")
        self.diretor = self.create_user("diretor", "diretoria")
        self.coordenador.centros.add(self.centro)
        self.gerente_lider.centros.add(self.centro)
        self.contrato = self.create_contract(
            codigo="PRJ-APR",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.fornecedor = self.create_supplier("Fornecedor Aprovação", "44.444.444/0001-44")
        self.solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação para aprovação",
            aprovado=True,
            triagem_realizada=True,
            fornecedor_escolhido=self.fornecedor,
            status="Fornecedor selecionado",
        )

    def test_aprovar_fornecedor_gerente_bloqueia_usuario_sem_permissao(self):
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("aprovar_fornecedor_gerente", args=[self.solicitacao.pk]),
            {"acao": "aprovar"},
            follow=True,
        )

        self.assertRedirects(response, reverse("home"))
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_gerente, "pendente")

    def test_aprovar_fornecedor_gerente_como_gerente_contrato(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("aprovar_fornecedor_gerente", args=[self.solicitacao.pk]),
            {"acao": "aprovar"},
            follow=True,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"))
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_gerente, "aprovado")
        self.assertIsNotNone(self.solicitacao.aprocacao_fornecedor_gerente_em)

    def test_diretoria_pode_aprovar_fornecedor_como_gerente_quando_ausencia_esta_marcada(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        self.client.force_login(self.diretor)

        response = self.client.post(
            reverse("aprovar_fornecedor_gerente", args=[self.solicitacao.pk]),
            {"acao": "aprovar"},
            follow=True,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"))
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_gerente, "aprovado")

    def test_lista_solicitacoes_exibe_avaliar_fornecedor_para_diretoria_quando_ausencia_esta_marcada(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        self.client.force_login(self.diretor)

        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")
        self.assertIn(reverse("aprovar_fornecedor_diretor", args=[self.solicitacao.pk]), html)
        self.assertNotIn(reverse("aprovar_fornecedor_gerente", args=[self.solicitacao.pk]), html)

    def test_aprovar_fornecedor_gerente_como_gerente_lider_fora_do_centro(self):
        outro_centro = self.create_center("CT2", "Centro 2")
        gerente_lider_sem_escopo = self.create_user("gl2", "gerente_lider")
        gerente_lider_sem_escopo.centros.add(outro_centro)
        self.client.force_login(gerente_lider_sem_escopo)

        response = self.client.post(
            reverse("aprovar_fornecedor_gerente", args=[self.solicitacao.pk]),
            {"acao": "aprovar"},
            follow=True,
        )

        self.assertRedirects(response, reverse("home"))
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_gerente, "pendente")

    def test_aprovar_fornecedor_gerente_bloqueia_lider_contrato(self):
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("aprovar_fornecedor_gerente", args=[self.solicitacao.pk]),
            {"acao": "aprovar"},
            follow=True,
        )

        self.assertRedirects(response, reverse("home"))
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_gerente, "pendente")

    def test_reprovar_fornecedor_gerente_limpa_escolha_e_solicita_nova_triagem(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("aprovar_fornecedor_gerente", args=[self.solicitacao.pk]),
            {"acao": "reprovar", "justificativa": "Fornecedor fora do escopo"},
            follow=True,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"))
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_gerente, "pendente")
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_diretor, "pendente")
        self.assertEqual(self.solicitacao.status, "Aprovada pelo suprimento")
        self.assertFalse(self.solicitacao.triagem_realizada)
        self.assertIsNone(self.solicitacao.fornecedor_escolhido)
        self.assertEqual(self.solicitacao.justificativa_gerencia, "Fornecedor fora do escopo")

    def test_suprimento_regride_prospeccao_para_aprovacao_do_fornecedor(self):
        self.solicitacao.status = "Planejamento do Contrato"
        self.solicitacao.aprovacao_fornecedor_gerente = "aprovado"
        self.solicitacao.aprovacao_fornecedor_diretor = "aprovado"
        self.solicitacao.aprovacao_gerencia = True
        self.solicitacao.justificativa_gerencia = "Aprovado antes"
        self.solicitacao.justificativa_diretoria = "Aprovado antes"
        self.solicitacao.save(
            update_fields=[
                "status",
                "aprovacao_fornecedor_gerente",
                "aprovacao_fornecedor_diretor",
                "aprovacao_gerencia",
                "justificativa_gerencia",
                "justificativa_diretoria",
            ]
        )

        self.assertTrue(can_supply_regress_supplier_approval(self.suprimento, self.solicitacao))
        self.client.force_login(self.suprimento)

        detail_response = self.client.get(reverse("detalhes_solicitacao", args=[self.solicitacao.pk]))
        list_response = self.client.get(reverse("lista_solicitacoes"))

        self.assertContains(detail_response, reverse("regredir_solicitacao_aprovacao_fornecedor", args=[self.solicitacao.pk]))
        self.assertContains(list_response, reverse("regredir_solicitacao_aprovacao_fornecedor", args=[self.solicitacao.pk]))

        response = self.client.post(
            reverse("regredir_solicitacao_aprovacao_fornecedor", args=[self.solicitacao.pk]),
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao", kwargs={"pk": self.solicitacao.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.status, "Fornecedor selecionado")
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_gerente, "pendente")
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_diretor, "pendente")
        self.assertFalse(self.solicitacao.aprovacao_gerencia)
        self.assertIsNone(self.solicitacao.justificativa_gerencia)
        self.assertIsNone(self.solicitacao.justificativa_diretoria)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("voltou para Fornecedor selecionado", mail.outbox[0].subject)

    def test_suprimento_regride_prospeccao_para_triagem_e_nao_consegue_avancar(self):
        self.solicitacao.status = "Aprovação Final"
        self.solicitacao.aprovacao_fornecedor_gerente = "aprovado"
        self.solicitacao.aprovacao_fornecedor_diretor = "aprovado"
        self.solicitacao.aprovacao_gerencia = True
        self.solicitacao.save(
            update_fields=[
                "status",
                "aprovacao_fornecedor_gerente",
                "aprovacao_fornecedor_diretor",
                "aprovacao_gerencia",
            ]
        )
        self.client.force_login(self.suprimento)

        detail_response = self.client.get(reverse("detalhes_solicitacao", args=[self.solicitacao.pk]))

        option_statuses = [option["status"] for option in detail_response.context["regression_options"]]
        self.assertIn("Triagem realizada", option_statuses)
        self.assertIn("Fornecedor selecionado", option_statuses)
        self.assertNotIn(get_signed_files_pending_status(), option_statuses)

        response = self.client.post(
            reverse("regredir_solicitacao_aprovacao_fornecedor", args=[self.solicitacao.pk]),
            {"target_status": "Triagem realizada"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao", kwargs={"pk": self.solicitacao.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.status, "Triagem realizada")
        self.assertTrue(self.solicitacao.triagem_realizada)
        self.assertIsNone(self.solicitacao.fornecedor_escolhido)
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_gerente, "pendente")
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_diretor, "pendente")

        response = self.client.post(
            reverse("regredir_solicitacao_aprovacao_fornecedor", args=[self.solicitacao.pk]),
            {"target_status": "Fornecedor aprovado"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao", kwargs={"pk": self.solicitacao.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.status, "Triagem realizada")

    def test_aprovar_fornecedor_gerente_define_status_final_quando_diretoria_ja_aprovou(self):
        self.solicitacao.aprovacao_fornecedor_diretor = "aprovado"
        self.solicitacao.save(update_fields=["aprovacao_fornecedor_diretor"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("aprovar_fornecedor_gerente", args=[self.solicitacao.pk]),
            {"acao": "aprovar"},
            follow=True,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"))
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.status, "Fornecedor aprovado")


class ApproveFornecedorDiretoriaTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.coordenador = self.create_user("coorddir", "coordenador")
        self.lider = self.create_user("liderdir", "lider_contrato")
        self.gerente_contrato = self.create_user("gcdir", "gerente_contrato")
        self.diretoria = self.create_user("dirdir", "diretoria")
        self.suprimento = self.create_user("supdir", "suprimento")
        self.coordenador.centros.add(self.centro)
        self.contrato = self.create_contract(
            codigo="PRJ-DIR-APR",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.fornecedor = self.create_supplier("Fornecedor Diretoria", "77.777.777/0001-77")
        self.solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação diretoria",
            aprovado=True,
            triagem_realizada=True,
            fornecedor_escolhido=self.fornecedor,
            status="Fornecedor selecionado",
        )

    def test_aprovar_fornecedor_diretoria_define_status_final_quando_gerente_ja_aprovou(self):
        self.solicitacao.aprovacao_fornecedor_gerente = "aprovado"
        self.solicitacao.save(update_fields=["aprovacao_fornecedor_gerente"])
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("aprovar_fornecedor_diretor", args=[self.solicitacao.pk]),
            {"acao": "aprovar"},
            follow=True,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"))
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_diretor, "aprovado")
        self.assertEqual(self.solicitacao.status, "Fornecedor aprovado")

    def test_aprovacao_fornecedor_retorna_a_origem_da_lista_ou_do_detalhe(self):
        self.client.force_login(self.diretoria)
        lista_url = reverse("lista_solicitacoes") + "?page=2"
        action_url = reverse("aprovar_fornecedor_diretor", args=[self.solicitacao.pk])

        intermediary = self.client.get(action_url, {"next": lista_url})
        response = self.client.get(intermediary.url)
        self.assertEqual(response.context["approval_next"], lista_url)
        response = self.client.post(
            action_url,
            {"acao": "aprovar", "next": response.context["approval_next"]},
        )
        self.assertRedirects(response, lista_url, fetch_redirect_response=False)

    def test_aprovacao_fornecedor_ignora_destino_externo(self):
        self.client.force_login(self.diretoria)
        response = self.client.post(
            reverse("aprovar_fornecedor_diretor", args=[self.solicitacao.pk]),
            {"acao": "aprovar", "next": "https://example.com/fora"},
        )
        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)

    def test_reprovar_fornecedor_diretoria_limpa_escolha_e_exige_nova_triagem(self):
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("aprovar_fornecedor_diretor", args=[self.solicitacao.pk]),
            {"acao": "reprovar", "justificativa": "Fornecedor fora da estratégia."},
            follow=True,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"))
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_gerente, "pendente")
        self.assertEqual(self.solicitacao.aprovacao_fornecedor_diretor, "pendente")
        self.assertEqual(self.solicitacao.status, "Aprovada pelo suprimento")
        self.assertFalse(self.solicitacao.triagem_realizada)
        self.assertIsNone(self.solicitacao.fornecedor_escolhido)
        self.assertEqual(self.solicitacao.justificativa_diretoria, "Fornecedor fora da estratégia.")
        self.assertGreaterEqual(len(mail.outbox), 1)

class SLAVisibilityTests(BaseUserTestCase):
    def setUp(self):
        self.suprimento = self.create_user("sup_sla_view", "suprimento")
        self.gerente_contrato = self.create_user("gc_sla_view", "gerente_contrato")
        self.coordenador = self.create_user("coord_sla_view", "coordenador")
        self.cliente = self.create_client("Cliente SLA View", "00.000.000/0001-77")
        self.fornecedor = self.create_supplier("Fornecedor SLA View", "22.222.222/0001-22")
        self.contrato_base = self.create_contract(
            codigo="PRJ-SLA-VIEW",
            cliente=self.cliente,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
        )
        self.contrato_fornecedor = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            guarda_chuva=True,
            num_contrato="CT-SLA-VIEW",
        )

        self.prospeccao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Prospeccao com SLA",
            status="Triagem realizada",
            aprovado=True,
            triagem_realizada=True,
            fornecedor_escolhido=self.fornecedor,
        )
        SolicitacaoProspeccao.objects.filter(pk=self.prospeccao.pk).update(
            data_solicitacao=timezone.now() - timedelta(days=4)
        )
        self.prospeccao.refresh_from_db()

        self.contratacao = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Contratacao com SLA",
            status="Planejamento do Contrato",
            fornecedor_escolhido=self.fornecedor,
            aprovacao_fornecedor_gerente="aprovado",
            aprovacao_fornecedor_diretor="aprovado",
            aprocacao_fornecedor_gerente_em=timezone.now() - timedelta(days=3),
            aprocacao_fornecedor_diretor_em=timezone.now() - timedelta(days=3),
        )
        SolicitacaoContrato.objects.filter(pk=self.contratacao.pk).update(
            data_solicitacao=timezone.now() - timedelta(days=6)
        )
        self.contratacao.refresh_from_db()

        self.solicitacao_os = self.create_os_request(
            contrato=self.contrato_fornecedor,
            solicitante=self.gerente_contrato,
            lider_contrato=self.gerente_contrato,
            coordenador=self.coordenador,
            titulo="OS com SLA",
            status="pendente_suprimento",
        )
        SolicitacaoOrdemServico.objects.filter(pk=self.solicitacao_os.pk).update(
            criado_em=timezone.now() - timedelta(days=2)
        )
        self.solicitacao_os.refresh_from_db()

        self.aditivo = AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_fornecedor,
            solicitado_por=self.gerente_contrato,
            motivo="Aditivo com SLA",
            valor_total_anterior=Decimal("1000.00"),
            novo_valor_total=Decimal("1200.00"),
            data_fim_anterior=date(2026, 5, 1),
            nova_data_fim=date(2026, 6, 1),
            status_gerente="aprovado",
            status_diretoria="aprovado",
            data_aprovacao_gerente=timezone.now() - timedelta(days=2),
            data_aprovacao_diretoria=timezone.now() - timedelta(days=2),
        )

        RegistroAuditoria.objects.create(
            usuario=self.suprimento,
            content_type=ContentType.objects.get_for_model(SolicitacaoProspeccao),
            object_id=self.prospeccao.pk,
            acao="atualizado",
            modelo="SolicitacaoProspeccao",
            representacao_objeto=str(self.prospeccao),
            detalhes="GET /detalhes/",
            data_hora=timezone.now() - timedelta(days=1),
        )
        RegistroAuditoria.objects.create(
            usuario=self.suprimento,
            content_type=ContentType.objects.get_for_model(SolicitacaoContrato),
            object_id=self.contratacao.pk,
            acao="atualizado",
            modelo="SolicitacaoContrato",
            representacao_objeto=str(self.contratacao),
            detalhes="GET /detalhes/",
            data_hora=timezone.now() - timedelta(days=1),
        )
        RegistroAuditoria.objects.create(
            usuario=self.suprimento,
            content_type=ContentType.objects.get_for_model(SolicitacaoOrdemServico),
            object_id=self.solicitacao_os.pk,
            acao="atualizado",
            modelo="SolicitacaoOrdemServico",
            representacao_objeto=str(self.solicitacao_os),
            detalhes="GET /detalhes/",
            data_hora=timezone.now() - timedelta(days=1),
        )

    def test_lista_solicitacoes_exibe_sla_nos_fluxos(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "SLA")
        self.assertContains(response, "Dentro do SLA")

    def test_lista_solicitacoes_padroniza_colunas_e_exibe_fornecedor(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Nome do fornecedor", count=4)
        self.assertContains(response, "Solicitante", count=4)
        self.assertContains(response, "Solicitado em", count=4)
        self.assertContains(response, "Valor", count=4)
        self.assertContains(response, "Etapa atual", count=4)
        self.assertContains(response, "Título", count=1)
        self.assertContains(response, self.fornecedor.nome)

    def test_detalhes_de_fluxos_exibem_bloco_de_sla(self):
        self.client.force_login(self.suprimento)

        response_prospeccao = self.client.get(reverse("detalhes_solicitacao", args=[self.prospeccao.pk]))
        response_contratacao = self.client.get(reverse("detalhes_solicitacao_contrato", args=[self.contratacao.pk]))
        response_os = self.client.get(reverse("detalhe_ordem_servico", args=[self.solicitacao_os.pk]))
        response_aditivo = self.client.get(reverse("detalhes_aditivo_contrato", args=[self.aditivo.pk]))

        self.assertContains(response_prospeccao, "SLA da etapa atual")
        self.assertContains(response_contratacao, "SLA da etapa atual")
        self.assertContains(response_os, "SLA da etapa atual")
        self.assertContains(response_aditivo, "SLA da etapa atual")
        self.assertContains(response_prospeccao, "dono")
        self.assertContains(response_contratacao, "dono")
        self.assertContains(response_os, "dono")
        self.assertContains(response_aditivo, "dono")


class ProspeccaoFlowAdjustmentsTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.lider = self.create_user("lider_prosp", "lider_contrato")
        self.gerente_lider = self.create_user("gl_prosp", "gerente_lider")
        self.gerente_contrato = self.create_user("gc_prosp", "gerente_contrato")
        self.diretoria = self.create_user("dir_prosp", "diretoria")
        self.suprimento = self.create_user("sup_prosp", "suprimento")
        self.coordenador = self.create_user("coord_prosp", "coordenador")
        self.coordenador.centros.add(self.centro)
        self.gerente_lider.centros.add(self.centro)
        self.contrato = self.create_contract(
            codigo="PRJ-PROSP",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.fornecedor = self.create_supplier("Fornecedor Prosp", "33.333.333/0001-33")

    def test_nova_solicitacao_prospeccao_salva_zero_quando_valor_disponivel_vazio(self):
        form = SolicitacaoProspeccaoForm(
            data={
                "contrato": self.contrato.pk,
                "coordenador": self.coordenador.pk,
                "descricao": "Nova prospecção sem valor",
                "requisitos": "Requisitos mínimos",
                "previsto_no_orcamento": "",
                "valor_disponivel": "",
                "data_inicio": "01-05-2026",
                "data_fim": "31-05-2026",
                "cronograma": "Cronograma base",
                "forma_pagamento": "30",
                "justificativa_orcamento": "Sem orçamento definido",
                "justificativa_fornecedor_escolhido": "",
            },
            user=self.gerente_lider,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["valor_disponivel"], Decimal("0.00"))
        self.assertIsNone(form.cleaned_data["valor_vendido"])

    def test_nova_solicitacao_prospeccao_aceita_valor_vendido_opcional(self):
        form = SolicitacaoProspeccaoForm(
            data={
                "contrato": self.contrato.pk,
                "coordenador": self.coordenador.pk,
                "descricao": "Nova prospecção com valor vendido",
                "requisitos": "Requisitos mínimos",
                "previsto_no_orcamento": "",
                "valor_disponivel": "",
                "valor_vendido": "1.234,56",
                "data_inicio": "01-05-2026",
                "data_fim": "31-05-2026",
                "cronograma": "Cronograma base",
                "forma_pagamento": "30",
                "justificativa_orcamento": "Sem orçamento definido",
                "justificativa_fornecedor_escolhido": "",
            },
            user=self.gerente_lider,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["valor_vendido"], Decimal("1234.56"))

    def test_forma_pagamento_exibe_opcoes_textuais_antes_dos_prazos(self):
        form = SolicitacaoProspeccaoForm(user=self.gerente_lider)

        choices = list(form.fields["forma_pagamento"].choices)

        self.assertEqual(
            choices[1:3],
            [
                ("conforme_pagamento_cliente", "Conforme Pagamento do Cliente"),
                ("conforme_medicao_aprovada", "Conforme Medição Aprovada"),
            ],
        )

    def test_detalhes_solicitacao_prospeccao_exibe_dias_para_prazo_numerico(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção com prazo de pagamento",
            forma_pagamento=60,
            status="Solicitação de prospecção",
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("detalhes_solicitacao", kwargs={"pk": solicitacao.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Valor a ser contratado")
        self.assertNotContains(response, "Valor Disponível")
        self.assertContains(response, "Forma de pagamento")
        self.assertContains(response, "60 dias")

    def test_detalhes_solicitacao_prospeccao_exibe_observacao_e_justificativa_sem_planejamento(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção sem planejamento",
            requisitos="Observação preenchida na contratação",
            justificativa_orcamento="Justificativa preenchida sem planejamento",
            status="Solicitação de prospecção",
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("detalhes_solicitacao", kwargs={"pk": solicitacao.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Observação de contratação")
        self.assertContains(response, "Observação preenchida na contratação")
        self.assertContains(response, "Justificativa para contratação dos serviços sem planejamento")
        self.assertContains(response, "Justificativa preenchida sem planejamento")

    def test_timeline_solicitacao_prospeccao_marca_proxima_etapa_quando_status_foi_concluido(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção em triagem",
            status="Fornecedor selecionado",
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("detalhes_solicitacao", kwargs={"pk": solicitacao.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["current_index"], get_next_timeline_index(3, 9))
        self.assertEqual(response.context["status_order"][response.context["current_index"]], "Fornecedor aprovado")
        self.assertContains(response, "aprovação da gerência de contrato e da diretoria")

    def test_timeline_solicitacao_prospeccao_planejamento_concluido_marca_proxima_etapa(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção em planejamento",
            status="Planejamento do Contrato",
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("detalhes_solicitacao", kwargs={"pk": solicitacao.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["current_index"], get_next_timeline_index(5, 9))
        self.assertEqual(response.context["status_order"][response.context["current_index"]], "Aprovação Final")
        self.assertEqual(response.context["progress_percent"], calculate_timeline_progress_percent(6, 9))
        self.assertContains(response, '<div class="step active">', html=False)

    def test_timeline_solicitacao_prospeccao_aprovacao_final_pendente_fica_na_etapa_atual(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção aguardando aprovação final",
            status="Aprovação Final",
            aprovacao_gerencia=False,
            reprovacao_gerencia=False,
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("detalhes_solicitacao", kwargs={"pk": solicitacao.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["status_order"][response.context["current_index"]], "Aprovação Final")
        self.assertEqual(response.context["progress_percent"], calculate_timeline_progress_percent(6, 9))

    def test_timeline_solicitacao_prospeccao_aguardando_assinados_marca_onboarding_sem_barra_cheia(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção aguardando arquivos",
            status=get_signed_files_pending_status(),
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("detalhes_solicitacao", kwargs={"pk": solicitacao.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["current_index"], 8)
        self.assertEqual(response.context["status_order"][response.context["current_index"]], "Onboarding")
        self.assertEqual(response.context["progress_percent"], calculate_timeline_progress_percent(8, 9))
        self.assertNotEqual(response.context["progress_percent"], "100.00")

    def test_nova_solicitacao_prospeccao_ignora_reenvio_com_mesmo_token(self):
        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("nova_solicitacao_prospeccao"))
        token = response.context["submission_token"]
        data = {
            "submission_token": token,
            "contrato": self.contrato.pk,
            "coordenador": self.coordenador.pk,
            "descricao": "Nova prospeccao com duplo clique",
            "requisitos": "Requisitos minimos",
            "previsto_no_orcamento": "",
            "valor_disponivel": "",
            "data_inicio": "01-05-2026",
            "data_fim": "31-05-2026",
            "cronograma": "Cronograma base",
            "forma_pagamento": "30",
            "justificativa_orcamento": "Sem orcamento definido",
            "justificativa_fornecedor_escolhido": "",
        }

        first_response = self.client.post(reverse("nova_solicitacao_prospeccao"), data, follow=False)
        second_response = self.client.post(reverse("nova_solicitacao_prospeccao"), data, follow=False)

        self.assertRedirects(first_response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.assertRedirects(second_response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.assertEqual(
            SolicitacaoProspeccao.objects.filter(descricao="Nova prospeccao com duplo clique").count(),
            1,
        )

    def test_selecao_de_fornecedor_notifica_gerente_contrato_sem_email_para_diretoria(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação em triagem",
            aprovado=True,
            triagem_realizada=True,
            status="Triagem realizada",
        )
        solicitacao.fornecedores_selecionados.add(self.fornecedor)
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("detalhes_triagem_fornecedores", args=[solicitacao.pk]),
            {
                "fornecedor_escolhido": self.fornecedor.pk,
                "justificativa_fornecedor_escolhido": "Melhor aderência técnica",
            },
            follow=False,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        solicitacao.refresh_from_db()
        self.assertEqual(solicitacao.fornecedor_escolhido, self.fornecedor)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.gerente_contrato.email, mail.outbox[0].to)
        self.assertNotIn(self.diretoria.email, mail.outbox[0].to)

    def test_triagem_fornecedores_notifica_lider_contrato_e_nao_coordenador(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação em triagem para notificação",
            aprovado=True,
            status="Aprovada pelo suprimento",
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("triagem_fornecedores", args=[solicitacao.pk]),
            {
                "fornecedores": [str(self.fornecedor.pk)],
                f"valor_{self.fornecedor.pk}": "1.500,00",
                f"prazo_{self.fornecedor.pk}": "2026-06-30",
                f"condicao_{self.fornecedor.pk}": "30",
            },
            follow=False,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.lider.email])
        self.assertNotIn(self.coordenador.email, mail.outbox[0].to)

    def test_selecao_de_fornecedor_exibe_warning_quando_proposta_difere_do_total_previsto(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação com diferença de valores",
            aprovado=True,
            triagem_realizada=True,
            status="Triagem realizada",
        )
        solicitacao.fornecedores_selecionados.add(self.fornecedor)
        PropostaFornecedor.objects.create(
            solicitacao=solicitacao,
            fornecedor=self.fornecedor,
            valor_proposta=Decimal("900.00"),
        )
        self.create_event(
            contrato=self.create_supplier_contract(
                cod_projeto=self.contrato,
                empresa_terceira=self.fornecedor,
                coordenador=self.coordenador,
                lider_contrato=self.lider,
                num_contrato="CT-PROSP-VALORES",
            ),
            prospeccao=solicitacao,
            empresa_terceira=self.fornecedor,
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("detalhes_triagem_fornecedores", args=[solicitacao.pk]),
            {
                "fornecedor_escolhido": self.fornecedor.pk,
                "justificativa_fornecedor_escolhido": "Melhor aderência técnica",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        mensagens = [message.message for message in get_messages(response.wsgi_request)]
        self.assertTrue(
            any(
                "Atenção: a soma dos valores previstos (R$ 500,00) difere do valor total da proposta (R$ 900,00)." in mensagem
                for mensagem in mensagens
            )
        )

    def test_lista_solicitacoes_exibe_apenas_um_botao_selecionar_fornecedor_para_gerente_lider(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação com triagem pronta",
            aprovado=True,
            triagem_realizada=True,
            status="Triagem realizada",
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        url = reverse("detalhes_triagem_fornecedores", args=[solicitacao.pk])
        self.assertEqual(response.content.decode("utf-8").count(url), 1)

    def test_lista_solicitacoes_nao_exibe_avaliar_fornecedor_para_gerente_lider(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Fornecedor já escolhido",
            aprovado=True,
            triagem_realizada=True,
            fornecedor_escolhido=self.fornecedor,
            status="Fornecedor selecionado",
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(reverse("aprovar_fornecedor_gerente", args=[solicitacao.pk]), response.content.decode("utf-8"))

    def test_lista_solicitacoes_exibe_avaliar_fornecedor_para_gerente_contrato(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Fornecedor aguardando avaliação",
            aprovado=True,
            triagem_realizada=True,
            fornecedor_escolhido=self.fornecedor,
            status="Fornecedor selecionado",
        )
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(reverse("aprovar_fornecedor_gerente", args=[solicitacao.pk]), response.content.decode("utf-8"))

    def test_nova_solicitacao_guarda_chuva_notifica_gerente_contrato_sem_email_para_diretoria(self):
        lider = self.create_user("lider_guardachuva", "lider_contrato", email="lider.guardachuva@example.com")
        coordenador = self.create_user("coord_guardachuva", "coordenador")
        fornecedor = self.create_supplier("Fornecedor Guarda Chuva", "44.444.444/0001-44")
        self.client.force_login(lider)

        response = self.client.post(
            reverse("nova_solicitacao_guarda_chuva"),
            {
                "fornecedor_escolhido": fornecedor.pk,
                "coordenador": coordenador.pk,
                "descricao": "Contratação guarda-chuva para suporte especializado",
                "requisitos": "Equipe dedicada",
                "previsto_no_orcamento": "",
                "justificativa_fornecedor_escolhido": "Fornecedor já homologado",
                "valor_disponivel": "10.000,00",
                "data_inicio": "01-05-2026",
                "data_fim": "31-12-2026",
                "cronograma": "Cronograma anual",
                "forma_pagamento": "30",
                "justificativa_orcamento": "Demanda recorrente",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 3)
        management_email = next(email for email in mail.outbox if self.gerente_contrato.email in email.to)
        self.assertNotIn(self.diretoria.email, management_email.to)
        self.assertTrue(any(email.to == [lider.email] for email in mail.outbox))
        self.assertEqual(
            management_email.subject,
            "Nova Solicitação de contratação guarda-chuva",
        )


class DocumentoBMApprovalTests(BaseUserTestCase):
    def setUp(self):
        self.coordenador_group = Group.objects.create(name="Coordenador de Contrato")
        self.gerente_group = Group.objects.create(name="Gerente de Contrato")
        self.coordenador = self.create_user("coord", "coordenador")
        self.gerente_contrato = self.create_user("gc", "gerente_contrato")
        self.suprimento = self.create_user("supri", "suprimento")
        self.coordenador.groups.add(self.coordenador_group)
        self.gerente_contrato.groups.add(self.gerente_group)

        self.cliente = self.create_client("Cliente BM", "55.555.555/0001-55")
        self.contrato = self.create_contract(
            codigo="PRJ-BM",
            cliente=self.cliente,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
        )
        self.solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Solicitação BM",
            status="Planejamento do contrato",
        )
        self.documento_bm = DocumentoBM.objects.create(
            solicitacao=self.solicitacao,
            minuta_boletim=SimpleUploadedFile("minuta-bm.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )

    def test_aprovar_bm_como_coordenador_nao_altera_a_minuta(self):
        self.client.force_login(self.coordenador)

        response = self.client.get(reverse("aprovar_bm", args=[self.documento_bm.pk, "coordenador"]))

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_coordenador, "pendente")
        self.assertEqual(self.documento_bm.status_gerente, "pendente")

    def test_aprovar_bm_como_gerente(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(reverse("detalhe_bm", args=[self.documento_bm.pk]), {"acao": "aprovar"})

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_gerente, "aprovado")
        self.assertIsNotNone(self.documento_bm.data_aprovacao_gerente)

    def test_diretoria_pode_aprovar_bm_como_gerente_quando_ausencia_esta_marcada(self):
        diretoria = self.create_user("dir_bm_sub", "diretoria")
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        self.client.force_login(diretoria)

        response = self.client.post(reverse("detalhe_bm", args=[self.documento_bm.pk]), {"acao": "aprovar"})

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_gerente, "aprovado")

    def test_aprovar_bm_bloqueia_usuario_sem_group_do_django(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("aprovar_bm", args=[self.documento_bm.pk, "gerente"]),
            follow=True,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"))
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_gerente, "pendente")

    def test_reprovar_bm_como_gerente_envia_email_para_suprimento(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("reprovar_bm", args=[self.documento_bm.pk, "gerente"]),
            {"justificativa": "Documento com inconsistencias."},
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_gerente, "reprovado")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.suprimento.email, mail.outbox[0].to)

    def test_reprovar_bm_sem_justificativa_nao_altera_status(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("reprovar_bm", args=[self.documento_bm.pk, "gerente"]),
            {"justificativa": ""},
            follow=True,
        )

        self.assertRedirects(response, reverse("detalhe_bm", kwargs={"pk": self.documento_bm.pk}), fetch_redirect_response=False)
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_gerente, "pendente")

    def test_reprovar_bm_bloqueia_usuario_sem_permissao(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("reprovar_bm", args=[self.documento_bm.pk, "coordenador"]),
            follow=True,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"))
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_coordenador, "pendente")

    def test_lider_pode_aprovar_minuta_sem_aprovacao_da_gerencia(self):
        lider = self.create_user("lider_minuta_bm", "lider_contrato")
        self.solicitacao.lider_contrato = lider
        self.solicitacao.save(update_fields=["lider_contrato"])
        self.client.force_login(lider)

        response = self.client.post(
            reverse("detalhe_bm", args=[self.documento_bm.pk]), {"acao": "aprovar"}
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_coordenador, "aprovado")
        self.assertEqual(self.documento_bm.status_gerente, "pendente")
        self.assertTrue(self.documento_bm.aprovado)

        self.client.force_login(self.gerente_contrato)
        self.client.post(reverse("detalhe_bm", args=[self.documento_bm.pk]), {"acao": "aprovar"})
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_gerente, "pendente")

    def test_lider_ve_botao_da_minuta_na_lista_e_nos_detalhes(self):
        lider = self.create_user("lider_botao_bm", "lider_contrato")
        self.solicitacao.lider_contrato = lider
        self.solicitacao.save(update_fields=["lider_contrato"])
        self.client.force_login(lider)
        bm_url = reverse("detalhe_bm", args=[self.documento_bm.pk])

        for url in (reverse("lista_solicitacoes"), reverse("detalhes_solicitacao", args=[self.solicitacao.pk])):
            response = self.client.get(url)
            self.assertContains(response, bm_url)
            self.assertContains(response, "Avaliar Minuta BM")

    def test_aprovacao_repetida_nao_reabre_fluxo_nem_envia_email(self):
        self.client.force_login(self.gerente_contrato)
        url = reverse("detalhe_bm", args=[self.documento_bm.pk])

        self.client.post(url, {"acao": "aprovar"})
        self.client.post(url, {"acao": "reprovar", "justificativa": "Nova tentativa"})

        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_gerente, "aprovado")
        self.assertEqual(len(mail.outbox), 0)

    def test_aprovacao_do_lider_libera_arquivos_assinados_e_reenvia_aviso(self):
        lider = self.create_user("lider_bm_assinados", "lider_contrato")
        self.solicitacao.lider_contrato = lider
        self.solicitacao.aprovacao_gerencia = True
        self.solicitacao.save(update_fields=["lider_contrato", "aprovacao_gerencia"])
        DocumentoContratoTerceiro.objects.create(
            solicitacao=self.solicitacao,
            numero_contrato="BM-LIDER-001",
            objeto="Objeto da contratação",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1000.00"),
        )
        self.client.force_login(lider)
        url = reverse("detalhe_bm", args=[self.documento_bm.pk])

        self.client.post(url, {"acao": "aprovar"})
        self.solicitacao.refresh_from_db()
        self.assertEqual(self.solicitacao.status, get_signed_files_pending_status())
        self.assertEqual(len(mail.outbox), 1)

        self.client.post(url, {"acao": "aprovar"})
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_coordenador, "aprovado")
        self.assertEqual(self.documento_bm.status_gerente, "pendente")
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].subject, mail.outbox[1].subject)

    def test_get_no_link_antigo_nao_aprova(self):
        self.client.force_login(self.gerente_contrato)
        response = self.client.get(reverse("aprovar_bm", args=[self.documento_bm.pk, "gerente"]))

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_gerente, "pendente")

    def test_nova_minuta_reabre_avaliacao_e_notifica_gerencia(self):
        lider = self.create_user("lider_aviso_bm", "lider_contrato")
        self.solicitacao.lider_contrato = lider
        self.solicitacao.save(update_fields=["lider_contrato"])
        self.documento_bm.status_gerente = "reprovado"
        self.documento_bm.save(update_fields=["status_gerente"])
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("inserir_minuta_bm", args=[self.solicitacao.pk]),
            {"minuta_boletim": SimpleUploadedFile("minuta-revisada.pdf", b"%PDF-1.4", content_type="application/pdf")},
        )

        self.assertEqual(response.status_code, 302)
        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_gerente, "pendente")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.gerente_contrato.email, mail.outbox[0].to)
        self.assertIn(lider.email, mail.outbox[0].to)
        self.assertNotIn(self.suprimento.email, mail.outbox[0].to)

    def test_nova_minuta_reabre_avaliacao_apos_aprovacao_do_lider(self):
        lider = self.create_user("lider_reenvio_bm", "lider_contrato")
        self.solicitacao.lider_contrato = lider
        self.solicitacao.save(update_fields=["lider_contrato"])
        self.documento_bm.status_coordenador = "aprovado"
        self.documento_bm.save(update_fields=["status_coordenador"])
        self.client.force_login(self.suprimento)

        self.client.post(
            reverse("inserir_minuta_bm", args=[self.solicitacao.pk]),
            {"minuta_boletim": SimpleUploadedFile("nova-minuta.pdf", b"%PDF-1.4", content_type="application/pdf")},
        )

        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_avaliacao, "pendente")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(lider.email, mail.outbox[0].to)

    def test_segundo_envio_da_minuta_reenvia_email_aos_aprovadores(self):
        lider = self.create_user("lider_segundo_envio_bm", "lider_contrato")
        self.solicitacao.lider_contrato = lider
        self.solicitacao.save(update_fields=["lider_contrato"])
        self.client.force_login(self.suprimento)
        url = reverse("inserir_minuta_bm", args=[self.solicitacao.pk])

        for filename in ("primeira-minuta.pdf", "segunda-minuta.pdf"):
            self.client.post(
                url,
                {"minuta_boletim": SimpleUploadedFile(filename, b"%PDF-1.4", content_type="application/pdf")},
            )

        self.assertEqual(len(mail.outbox), 2)
        for email in mail.outbox:
            self.assertIn(lider.email, email.to)
            self.assertIn(self.gerente_contrato.email, email.to)

    def test_lider_aprova_minuta_de_solicitacao_de_contratacao(self):
        lider = self.create_user("lider_bm_contratacao", "lider_contrato")
        solicitacao_contrato = SolicitacaoContrato.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=lider,
            descricao="Contratação BM",
            status="Aprovação Final",
        )
        bm = DocumentoBM.objects.create(
            solicitacao_contrato=solicitacao_contrato,
            minuta_boletim=SimpleUploadedFile("bm-contratacao.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        self.client.force_login(lider)

        response = self.client.post(reverse("detalhe_bm_contrato", args=[bm.pk]), {"acao": "aprovar"})

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        bm.refresh_from_db()
        self.assertEqual(bm.status_coordenador, "aprovado")
        self.assertEqual(bm.status_gerente, "pendente")
        self.assertTrue(bm.aprovado)

    def test_envio_apenas_do_bm_assinado_nao_reenvia_aviso_de_avaliacao(self):
        self.documento_bm.status_gerente = "aprovado"
        self.documento_bm.save(update_fields=["status_gerente"])
        self.client.force_login(self.suprimento)

        self.client.post(
            reverse("inserir_minuta_bm", args=[self.solicitacao.pk]),
            {"minuta_boletim_assinado": SimpleUploadedFile("bm-assinado.pdf", b"%PDF-1.4", content_type="application/pdf")},
        )

        self.documento_bm.refresh_from_db()
        self.assertEqual(self.documento_bm.status_gerente, "aprovado")
        self.assertEqual(len(mail.outbox), 0)

    def test_nova_minuta_respeita_bloqueio_global_de_email_para_diretoria(self):
        diretoria = self.create_user("dir_minuta_bm", "diretoria")
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        self.client.force_login(self.suprimento)

        self.client.post(
            reverse("inserir_minuta_bm", args=[self.solicitacao.pk]),
            {"minuta_boletim": SimpleUploadedFile("minuta-nova.pdf", b"%PDF-1.4", content_type="application/pdf")},
        )

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.gerente_contrato.email, mail.outbox[0].to)
        self.assertNotIn(diretoria.email, mail.outbox[0].to)

    def test_reprovacao_de_minuta_de_contratacao_reenvia_email_na_segunda_submissao(self):
        solicitacao_contrato = SolicitacaoContrato.objects.create(
            contrato=self.contrato,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            descricao="Contratação BM",
            status="Aprovação Final",
        )
        bm = DocumentoBM.objects.create(
            solicitacao_contrato=solicitacao_contrato,
            minuta_boletim=SimpleUploadedFile("bm-contratacao.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        self.client.force_login(self.gerente_contrato)
        url = reverse("detalhe_bm_contrato", args=[bm.pk])

        self.client.post(url, {"acao": "reprovar", "justificativa": "Revisar valores."})
        self.client.post(url, {"acao": "reprovar", "justificativa": "Revisar valores."})

        bm.refresh_from_db()
        solicitacao_contrato.refresh_from_db()
        self.assertEqual(bm.status_gerente, "reprovado")
        self.assertEqual(solicitacao_contrato.status, "Planejamento do Contrato")
        self.assertEqual(len(mail.outbox), 2)
        for email in mail.outbox:
            self.assertIn(self.suprimento.email, email.to)
            self.assertIn("Revisar valores.", email.body)


class DiretoriaPagamentoBMTests(BaseUserTestCase):
    def setUp(self):
        self.diretoria = self.create_user("diretoria_bm", "diretoria")
        self.gerente_contrato = self.create_user("gerente_bm", "gerente_contrato")
        self.lider = self.create_user("lider_bm", "lider_contrato")
        self.suprimento = self.create_user("suprimento_bm", "suprimento")
        self.financeiro = self.create_user("financeiro_bm", "financeiro")
        self.financeiro_extra = self.create_user("financeiro_bm_extra", "financeiro")
        self.coordenador = self.create_user("coord_bm", "coordenador")
        self.centro = self.create_center()
        self.coordenador.centros.add(self.centro)

        self.contrato_base = self.create_contract(
            codigo="PRJ-DIR-BM",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-DIR-BM",
        )
        self.evento = self.create_event(contrato=self.contrato_terceiro)
        self.bm = BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("1234.56"),
            status_coordenador="aprovado",
            status_gerente="aprovado",
        )

    def test_diretoria_nao_aprova_pagamento_sem_aprovacoes_previas(self):
        self.bm.status_coordenador = "pendente"
        self.bm.status_gerente = "pendente"
        self.bm.save(update_fields=["status_coordenador", "status_gerente"])
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("avaliar_bm", args=[self.bm.pk]),
            {"acao": "aprovar_pagamento"},
        )

        self.assertEqual(response.status_code, 400)
        self.bm.refresh_from_db()
        self.assertEqual(self.bm.aprovacao_pagamento, "pendente")

    def test_diretoria_aprova_pagamento_e_notifica_todos_os_membros_de_financeiro(self):
        self.client.force_login(self.diretoria)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("avaliar_bm", args=[self.bm.pk]),
                {"acao": "aprovar_pagamento"},
            )

        self.assertEqual(response.status_code, 200)
        self.bm.refresh_from_db()
        self.assertEqual(self.bm.aprovacao_pagamento, "aprovado")
        self.assertIsNotNone(self.bm.data_aprovacao_diretor)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox[0].subject,
            f"Pagamento Aprovado pela Diretoria – BM {self.bm.pk}",
        )
        self.assertCountEqual(
            mail.outbox[0].to,
            [
                self.suprimento.email,
                self.financeiro.email,
                self.financeiro_extra.email,
            ],
        )

    def test_diretoria_reprova_pagamento_registra_justificativa(self):
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("avaliar_bm", args=[self.bm.pk]),
            {"acao": "reprovar_pagamento", "justificativa": "Valor divergente."},
        )

        self.assertEqual(response.status_code, 200)
        self.bm.refresh_from_db()
        self.assertEqual(self.bm.aprovacao_pagamento, "reprovado")
        self.assertEqual(self.bm.justificativa_reprovacao_diretor, "Valor divergente.")
        self.assertIsNotNone(self.bm.data_aprovacao_diretor)

    def test_diretoria_reprovar_pagamento_sem_justificativa_retorna_erro(self):
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("avaliar_bm", args=[self.bm.pk]),
            {"acao": "reprovar_pagamento", "justificativa": ""},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("justificativa", response.json()["error"].lower())
        self.bm.refresh_from_db()
        self.assertEqual(self.bm.aprovacao_pagamento, "pendente")


class EventBMApprovalFlowTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.lider = self.create_user("lider_bm_fluxo", "lider_contrato")
        self.gerente_lider = self.create_user("gl_bm_fluxo", "gerente_lider")
        self.gerente_contrato = self.create_user("gc_bm_fluxo", "gerente_contrato")
        self.diretoria = self.create_user("dir_bm_fluxo", "diretoria")
        self.coordenador = self.create_user("coord_bm_fluxo", "coordenador")
        self.suprimento = self.create_user("sup_bm_fluxo", "suprimento")
        self.financeiro = self.create_user("fin_bm_fluxo", "financeiro")
        self.coordenador.centros.add(self.centro)
        self.gerente_lider.centros.add(self.centro)

        self.contrato_base = self.create_contract(
            codigo="PRJ-BM-FLUXO",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-BM-FLUXO",
        )
        self.evento = self.create_event(contrato=self.contrato_terceiro)

    def create_bm_evento(self):
        return BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("500.00"),
        )

    def create_bm_os(self, lider_os):
        contrato_guarda = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            guarda_chuva=True,
            num_contrato="CT-BM-OS-FLUXO",
        )
        os_obj = self.create_os(
            contrato=contrato_guarda,
            coordenador=self.coordenador,
            lider_contrato=lider_os,
            titulo="OS BM Fluxo",
        )
        return BM.objects.create(
            contrato=contrato_guarda,
            os=os_obj,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("500.00"),
        )

    def avaliar_evento_com(self, usuario, comentario="Evento avaliado para liberar BM."):
        return AvaliacaoFornecedor.objects.create(
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            contrato_terceiro=self.contrato_terceiro,
            evento=self.evento,
            area_avaliadora=usuario.grupo,
            avaliador=usuario,
            nota_gestao=5,
            nota_tecnica=4,
            nota_entrega=5,
            comentario=comentario,
        )

    def test_lider_aprova_bm_e_notifica_gerente_contrato(self):
        bm = self.create_bm_evento()
        self.avaliar_evento_com(self.lider)
        self.client.force_login(self.lider)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("avaliar_bm", args=[bm.pk]),
                {"acao": "aprovar"},
            )

        self.assertEqual(response.status_code, 200)
        bm.refresh_from_db()
        self.assertEqual(bm.status_coordenador, "aprovado")
        self.assertEqual(bm.status_gerente, "pendente")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.gerente_contrato.email, mail.outbox[0].to)

    def test_lider_da_os_pode_aprovar_bm_da_os(self):
        lider_os = self.create_user("lider_os_bm_fluxo", "lider_contrato")
        bm = self.create_bm_os(lider_os)
        self.client.force_login(lider_os)

        response = self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "aprovar"},
        )

        self.assertEqual(response.status_code, 200)
        bm.refresh_from_db()
        self.assertEqual(bm.status_coordenador, "aprovado")
        self.assertEqual(bm.status_gerente, "pendente")

    def test_gerente_contrato_aprova_bm_sem_precisar_de_aprovacao_do_lider(self):
        bm = self.create_bm_evento()
        self.avaliar_evento_com(self.gerente_contrato)
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "aprovar"},
        )

        self.assertEqual(response.status_code, 200)
        bm.refresh_from_db()
        self.assertEqual(bm.status_coordenador, "pendente")
        self.assertEqual(bm.status_gerente, "aprovado")

    def test_diretoria_pode_aprovar_pagamento_quando_apenas_o_lider_aprovou(self):
        bm = self.create_bm_evento()
        self.avaliar_evento_com(self.lider)
        self.client.force_login(self.lider)
        self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "aprovar"},
        )
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "aprovar_pagamento"},
        )

        self.assertEqual(response.status_code, 200)
        bm.refresh_from_db()
        self.assertEqual(bm.aprovacao_pagamento, "aprovado")

    def test_diretoria_aprova_pagamento_e_gerencia_quando_gerente_ausente(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        bm = self.create_bm_evento()
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "aprovar_pagamento"},
        )

        self.assertEqual(response.status_code, 200)
        bm.refresh_from_db()
        self.assertEqual(bm.status_gerente, "aprovado")
        self.assertEqual(bm.aprovacao_pagamento, "aprovado")
        self.assertIsNotNone(bm.data_aprovacao_gerente)
        self.assertEqual(bm.data_aprovacao_gerente, bm.data_aprovacao_diretor)

    def test_segunda_aprovacao_operacional_e_bloqueada_apos_aprovacao_inicial(self):
        bm = self.create_bm_evento()
        self.avaliar_evento_com(self.lider)
        self.client.force_login(self.lider)
        self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "aprovar"},
        )
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "aprovar"},
        )

        self.assertEqual(response.status_code, 400)
        bm.refresh_from_db()
        self.assertEqual(bm.status_gerente, "pendente")

    def test_lider_nao_pode_aprovar_pagamento_no_endpoint_ajax(self):
        bm = self.create_bm_evento()
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "aprovar_pagamento"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["error"],
            "Ação inválida para o perfil de liderança.",
        )
        bm.refresh_from_db()
        self.assertEqual(bm.aprovacao_pagamento, "pendente")

    def test_diretoria_nao_pode_fazer_aprovacao_operacional_no_endpoint_ajax(self):
        bm = self.create_bm_evento()
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "aprovar"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["error"],
            "Ação inválida para a diretoria.",
        )
        bm.refresh_from_db()
        self.assertEqual(bm.status_coordenador, "pendente")
        self.assertEqual(bm.status_gerente, "pendente")

    def test_reprovacao_operacional_exige_justificativa_no_endpoint_ajax(self):
        bm = self.create_bm_evento()
        self.avaliar_evento_com(self.gerente_contrato)
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "reprovar", "justificativa": ""},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("justificativa", response.json()["error"].lower())
        bm.refresh_from_db()
        self.assertEqual(bm.status_gerente, "pendente")

    def test_lider_nao_pode_aprovar_bm_sem_avaliar_evento_antes(self):
        bm = self.create_bm_evento()
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "aprovar"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["error"],
            "Avalie o evento antes de aprovar ou reprovar o BM.",
        )
        self.assertEqual(
            response.json()["redirect_url"],
            reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]),
        )
        bm.refresh_from_db()
        self.assertEqual(bm.status_coordenador, "pendente")

    def test_gerente_contrato_nao_pode_reprovar_bm_sem_avaliar_evento_antes(self):
        bm = self.create_bm_evento()
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "reprovar", "justificativa": "Precisa revisar."},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["error"],
            "Avalie o evento antes de aprovar ou reprovar o BM.",
        )
        self.assertEqual(
            response.json()["redirect_url"],
            reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]),
        )
        bm.refresh_from_db()
        self.assertEqual(bm.status_gerente, "pendente")

    def test_gerente_lider_como_gerente_tecnico_nao_pode_aprovar_bm(self):
        bm = self.create_bm_evento()
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("avaliar_bm", args=[bm.pk]),
            {"acao": "aprovar"},
        )

        self.assertEqual(response.status_code, 403)
        bm.refresh_from_db()
        self.assertEqual(bm.status_coordenador, "pendente")


class DiretoriaHomeDashboardTests(BaseUserTestCase):
    def setUp(self):
        self.diretoria = self.create_user("diretoria_home", "diretoria")
        self.coordenador = self.create_user("coord_home", "coordenador")
        self.lider = self.create_user("lider_home", "lider_contrato")
        self.centro = self.create_center()
        self.coordenador.centros.add(self.centro)

        self.contrato_base = self.create_contract(
            codigo="PRJ-HOME-DIR",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-DIR",
        )
        self.evento = self.create_event(contrato=self.contrato_terceiro)

    def test_home_diretoria_lista_bms_com_aprovacao_do_lider_ou_do_gerente(self):
        bm_aprovado_por_ambos = BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("100.00"),
            status_coordenador="aprovado",
            status_gerente="aprovado",
        )
        bm_aprovado_pelo_gerente = BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=2,
            parcela_paga=2,
            valor_pago=Decimal("200.00"),
            status_coordenador="pendente",
            status_gerente="aprovado",
        )
        bm_aprovado_pelo_lider = BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=3,
            parcela_paga=3,
            valor_pago=Decimal("300.00"),
            status_coordenador="aprovado",
            status_gerente="pendente",
        )
        BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=4,
            parcela_paga=4,
            valor_pago=Decimal("400.00"),
            status_coordenador="pendente",
            status_gerente="pendente",
        )

        self.client.force_login(self.diretoria)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        bms_pendentes = list(response.context["bms_pendentes"])
        self.assertCountEqual(
            [bm.id for bm in bms_pendentes],
            [bm_aprovado_por_ambos.id, bm_aprovado_pelo_gerente.id, bm_aprovado_pelo_lider.id],
        )

    def test_home_diretoria_lista_bm_pendente_de_gerencia_quando_cobre_ausencia(self):
        self.gerente_contrato = self.create_user("gc_home_dir_cover", "gerente_contrato")
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        bm_pendente = BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=5,
            parcela_paga=1,
            valor_pago=Decimal("500.00"),
            status_coordenador="pendente",
            status_gerente="pendente",
            aprovacao_pagamento="pendente",
        )

        self.client.force_login(self.diretoria)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(bm_pendente, list(response.context["bms_pendentes"]))

    def test_home_diretoria_lista_aditivos_pendentes_de_aprovacao_da_solicitacao(self):
        aditivo_visivel = AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Prorrogacao",
            novo_valor_total=Decimal("2000.00"),
            nova_data_fim=date(2026, 7, 31),
            status_gerente="aprovado",
        )
        AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Ja aprovado pela diretoria",
            novo_valor_total=Decimal("2100.00"),
            nova_data_fim=date(2026, 8, 15),
            status_gerente="aprovado",
            status_diretoria="aprovado",
        )
        AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Reprovado pela diretoria",
            novo_valor_total=Decimal("2200.00"),
            nova_data_fim=date(2026, 8, 20),
            status_diretoria="reprovado",
        )

        self.client.force_login(self.diretoria)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["aditivos_pendentes"]), [aditivo_visivel])
        self.assertContains(response, f"Contrato #{self.contrato_base.id} - {self.contrato_base.cod_projeto}")
        self.assertContains(response, reverse("detalhes_aditivo_contrato", args=[aditivo_visivel.id]))

    def test_home_diretoria_lista_pendencias_de_gerencia_quando_ausencia_esta_marcada(self):
        gerente_contrato = self.create_user("gc_home_ausente", "gerente_contrato")
        gerente_contrato.gerente_contrato_ausente = True
        gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        fornecedor = self.create_supplier("Fornecedor Home Ausencia", "12.345.678/0001-90")

        solicitacao_prospeccao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=fornecedor,
            descricao="Prospecção aguardando gerência coberta",
            status="Fornecedor selecionado",
            aprovacao_fornecedor_gerente="pendente",
            aprovacao_fornecedor_diretor="aprovado",
        )
        solicitacao_contrato = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=fornecedor,
            descricao="Contratação aguardando gerência coberta",
            status="Solicitação de contratação",
            aprovacao_fornecedor_gerente="pendente",
            aprovacao_fornecedor_diretor="aprovado",
            data_inicio=date(2026, 5, 1),
            data_fim=date(2026, 6, 1),
            valor_provisionado=Decimal("1300.00"),
        )
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_gerente",
        )
        aditivo = AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Aguardando gerência coberta",
            novo_valor_total=Decimal("2100.00"),
            nova_data_fim=date(2026, 8, 31),
            status_gerente="pendente",
            status_diretoria="aprovado",
        )

        self.client.force_login(self.diretoria)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(solicitacao_prospeccao, response.context["solicitacoes_prospeccao"])
        self.assertIn(solicitacao_contrato, response.context["solicitacoes_contrato"])
        self.assertIn(os_request, response.context["solicitacoes_os"])
        self.assertIn(aditivo, response.context["aditivos_pendentes"])
        self.assertContains(
            response,
            f"Contrato #{self.contrato_base.id} - {self.contrato_base.cod_projeto}",
            count=4,
        )

    def test_home_diretoria_cobrindo_gerente_ausente_renderiza_cards_unicos(self):
        gerente_contrato = self.create_user("gc_home_cards_ausente", "gerente_contrato")
        gerente_contrato.gerente_contrato_ausente = True
        gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        fornecedor = self.create_supplier("Fornecedor Cards Unicos", "12.345.678/0001-91")
        solicitacao_contrato = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=fornecedor,
            descricao="Contratação pendente para cards únicos",
            status="Solicitação de contratação",
            aprovacao_fornecedor_gerente="pendente",
            aprovacao_fornecedor_diretor="pendente",
            data_inicio=date(2026, 5, 1),
            data_fim=date(2026, 6, 1),
            valor_provisionado=Decimal("1300.00"),
        )

        self.client.force_login(self.diretoria)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_diretoria"])
        self.assertFalse(response.context["is_gerente_contrato"])
        self.assertEqual(
            [item.pk for item in response.context["solicitacoes_contrato"]].count(solicitacao_contrato.pk),
            1,
        )
        html = response.content.decode()
        self.assertEqual(html.count("Solicitações Pendentes"), 1)
        self.assertEqual(html.count("Boletins Pendentes Aprovação de Pagamento"), 1)


class SuprimentoHomeDashboardTests(BaseUserTestCase):
    def setUp(self):
        self.suprimento = self.create_user("sup_home_aditivo", "suprimento")
        self.coordenador = self.create_user("coord_home_sup", "coordenador")
        self.lider = self.create_user("lider_home_sup", "lider_contrato")
        self.centro = self.create_center()
        self.coordenador.centros.add(self.centro)

        self.contrato_base = self.create_contract(
            codigo="PRJ-HOME-SUP",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-SUP",
        )

    def test_home_suprimento_lista_aditivos_sem_documento_ou_reprovados(self):
        aditivo_sem_documento = AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Aguardando minuta",
            novo_valor_total=Decimal("1500.00"),
            nova_data_fim=date(2026, 6, 30),
            status_gerente="aprovado",
            status_diretoria="aprovado",
        )
        aditivo_reprovado = AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Minuta reprovada",
            novo_valor_total=Decimal("1700.00"),
            nova_data_fim=date(2026, 7, 30),
            arquivo_aditivo=SimpleUploadedFile("aditivo.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf"),
            status_gerente="aprovado",
            status_diretoria="aprovado",
            status_lider="reprovado",
        )
        aditivo_assinatura_pendente = AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Aguardando documento assinado",
            novo_valor_total=Decimal("1800.00"),
            nova_data_fim=date(2026, 8, 30),
            arquivo_aditivo=SimpleUploadedFile("aditivo_ok.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf"),
            status_lider="aprovado",
            status_diretoria="aprovado",
            status_gerente="aprovado",
        )
        AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Ja concluido",
            novo_valor_total=Decimal("1900.00"),
            nova_data_fim=date(2026, 9, 30),
            arquivo_aditivo=SimpleUploadedFile("minuta.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf"),
            arquivo_aditivo_assinado=SimpleUploadedFile("aditivo_assinado.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf"),
            status_lider="aprovado",
            status_diretoria="aprovado",
            status_gerente="aprovado",
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(
            [a.id for a in response.context["aditivos_pendentes"]],
            [aditivo_sem_documento.id, aditivo_reprovado.id, aditivo_assinatura_pendente.id],
        )
        self.assertContains(
            response,
            f"Contrato #{self.contrato_base.id} - {self.contrato_base.cod_projeto}",
            count=3,
        )
        for aditivo in (aditivo_sem_documento, aditivo_reprovado, aditivo_assinatura_pendente):
            self.assertContains(response, reverse("detalhes_aditivo_contrato", args=[aditivo.id]))

    def test_home_suprimento_lista_solicitacoes_aguardando_arquivos_assinados(self):
        solicitacao_prospeccao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção aguardando assinaturas",
            status="Aguardando Arquivos Assinados",
        )
        solicitacao_contrato = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Contratação aguardando assinaturas",
            status="Aguardando Arquivos Assinados",
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(solicitacao_prospeccao, response.context["solicitacoes_prospeccao"])
        self.assertIn(solicitacao_contrato, response.context["solicitacoes_contrato"])
        self.assertContains(response, reverse("detalhes_solicitacao", args=[solicitacao_prospeccao.id]))
        self.assertContains(response, reverse("detalhes_solicitacao_contrato", args=[solicitacao_contrato.id]))

    def test_home_suprimento_identifica_aditivo_de_contrato_guarda_chuva(self):
        contrato = ContratoTerceiros.objects.create(
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            lider_contrato=self.lider,
            guarda_chuva=True,
            objeto="Contrato guarda-chuva",
            status="ativo",
        )
        aditivo = AditivoContratoTerceiro.objects.create(
            contrato=contrato,
            solicitado_por=self.lider,
            motivo="Aguardando documento assinado",
            status_gerente="aprovado",
            status_diretoria="aprovado",
            status_lider="aprovado",
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(aditivo, response.context["aditivos_pendentes"])
        self.assertContains(response, "Solicitação de aditivo de contrato guarda-chuva")
        self.assertContains(response, reverse("detalhes_aditivo_contrato", args=[aditivo.id]))
        self.assertNotContains(response, "Sem contrato vinculado")

    def test_home_suprimento_exibe_apenas_identificacao_do_contrato_nas_solicitacoes_pendentes(self):
        SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção com SLA no home",
            status="Solicitação de prospecção",
            data_solicitacao=date(2026, 5, 20),
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"Contrato #{self.contrato_base.id} - {self.contrato_base.cod_projeto}")
        self.assertNotContains(response, "Dentro do SLA")
        self.assertNotContains(response, "Etapa:")

    def test_home_suprimento_exibe_contrato_vencido_com_dias_de_atraso(self):
        contrato_vencido = ContratoTerceiros.objects.create(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-VENCIDO",
            objeto="Contrato vencido no card",
            status="ativo",
            data_fim=date.today() - timedelta(days=3),
        )
        contrato_a_vencer = ContratoTerceiros.objects.create(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-PROXIMO",
            objeto="Contrato quase vencendo",
            status="ativo",
            data_fim=date.today() + timedelta(days=7),
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(contrato_vencido, response.context["contratos_vencendo"])
        self.assertIn(contrato_a_vencer, response.context["contratos_vencendo"])
        self.assertContains(response, "Vencido h\u00e1 3 dias")
        self.assertContains(response, "Vence em 7 dias")

    def test_home_suprimento_considera_data_fim_do_aditivo_assinado_para_contrato_vencendo(self):
        contrato_prorrogado = ContratoTerceiros.objects.create(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-ADITIVO-FORA",
            objeto="Contrato prorrogado por aditivo",
            status="ativo",
            data_fim=date.today() + timedelta(days=5),
        )
        contrato_com_aditivo_a_vencer = ContratoTerceiros.objects.create(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-ADITIVO-DENTRO",
            objeto="Contrato vencendo pela data do aditivo",
            status="ativo",
            data_fim=date.today() + timedelta(days=60),
        )
        AditivoContratoTerceiro.objects.create(
            contrato=contrato_prorrogado,
            solicitado_por=self.lider,
            motivo="Prorrogacao fora do card",
            nova_data_fim=date.today() + timedelta(days=60),
            arquivo_aditivo_assinado=SimpleUploadedFile("aditivo_fora.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf"),
        )
        AditivoContratoTerceiro.objects.create(
            contrato=contrato_com_aditivo_a_vencer,
            solicitado_por=self.lider,
            motivo="Aditivo dentro do card",
            nova_data_fim=date.today() + timedelta(days=5),
            arquivo_aditivo_assinado=SimpleUploadedFile("aditivo_dentro.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf"),
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        contratos_vencendo = list(response.context["contratos_vencendo"])
        self.assertNotIn(contrato_prorrogado, contratos_vencendo)
        self.assertIn(contrato_com_aditivo_a_vencer, contratos_vencendo)
        contrato_renderizado = next(c for c in contratos_vencendo if c.pk == contrato_com_aditivo_a_vencer.pk)
        self.assertEqual(contrato_renderizado.data_vencimento_home, date.today() + timedelta(days=5))
        self.assertEqual(contrato_renderizado.dias_para_vencer_home, 5)
        self.assertContains(response, "Vence em 5 dias")

    def test_home_suprimento_pode_ocultar_contrato_vencido_do_card(self):
        contrato_vencido = ContratoTerceiros.objects.create(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-OCULTAR",
            objeto="Contrato vencido ocultavel",
            status="ativo",
            data_fim=date.today() - timedelta(days=4),
        )
        contrato_a_vencer = ContratoTerceiros.objects.create(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-MANTER",
            objeto="Contrato mantido no card",
            status="ativo",
            data_fim=date.today() + timedelta(days=6),
        )

        self.client.force_login(self.suprimento)
        response = self.client.post(
            reverse("ocultar_contrato_vencido_home", args=[contrato_vencido.pk]),
            {"next": reverse("home")},
            follow=True,
        )

        contrato_vencido.refresh_from_db()
        self.assertTrue(contrato_vencido.ocultar_home_contrato_vencido)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(contrato_vencido, response.context["contratos_vencendo"])
        self.assertIn(contrato_a_vencer, response.context["contratos_vencendo"])

    def test_home_suprimento_nao_oculta_contrato_que_ainda_nao_venceu(self):
        contrato_a_vencer = ContratoTerceiros.objects.create(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-NAO-OCULTAR",
            objeto="Contrato que ainda nao venceu",
            status="ativo",
            data_fim=date.today() + timedelta(days=5),
        )

        self.client.force_login(self.suprimento)
        response = self.client.post(
            reverse("ocultar_contrato_vencido_home", args=[contrato_a_vencer.pk]),
            {"next": reverse("home")},
            follow=False,
        )

        self.assertEqual(response.status_code, 404)
        contrato_a_vencer.refresh_from_db()
        self.assertFalse(contrato_a_vencer.ocultar_home_contrato_vencido)

    def test_home_suprimento_prioriza_solicitacoes_com_sla_vencido(self):
        solicitacao_vencida = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção vencida",
            status="Solicitação de prospecção",
            data_solicitacao=date(2026, 5, 10),
        )
        SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção dentro do SLA",
            status="Solicitação de prospecção",
            data_solicitacao=date(2026, 5, 20),
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["solicitacoes_prospeccao"][0].id, solicitacao_vencida.id)

    def test_home_suprimento_nao_lista_solicitacoes_reprovadas_pelo_suprimento(self):
        solicitacao_prospeccao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Prospecção reprovada pelo suprimento",
            status="Reprovada pelo suprimento",
        )
        solicitacao_contrato = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Contratação reprovada pelo suprimento",
            status="Reprovada pelo suprimento",
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(solicitacao_prospeccao, response.context["solicitacoes_prospeccao"])
        self.assertNotIn(solicitacao_contrato, response.context["solicitacoes_contrato"])
        self.assertNotContains(response, "Prospecção reprovada pelo suprimento")
        self.assertNotContains(response, "Contratação reprovada pelo suprimento")

    def test_home_suprimento_lista_eventos_para_entrega_ate_proxima_data_pagamento(self):
        data_corte = timezone.localdate() + timedelta(days=5)
        evento_para_entrega = self.create_event(
            contrato=self.contrato_terceiro,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            data_prevista=timezone.localdate() + timedelta(days=2),
        )
        evento_para_entrega.data_prevista_pagamento = data_corte
        evento_para_entrega.save(update_fields=["data_prevista_pagamento"])

        evento_com_bm = self.create_event(
            contrato=self.contrato_terceiro,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            data_prevista=timezone.localdate() + timedelta(days=3),
        )
        evento_com_bm.data_prevista_pagamento = data_corte
        evento_com_bm.save(update_fields=["data_prevista_pagamento"])
        BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=evento_com_bm,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("500.00"),
        )

        evento_fora_do_corte = self.create_event(
            contrato=self.contrato_terceiro,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            data_prevista=timezone.localdate() + timedelta(days=6),
        )
        evento_fora_do_corte.data_prevista_pagamento = timezone.localdate() + timedelta(days=9)
        evento_fora_do_corte.save(update_fields=["data_prevista_pagamento"])

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["proxima_data_pagamento_bm"], data_corte)
        self.assertEqual(
            [evento.id for evento in response.context["eventos_bm_para_entrega"]],
            [evento_para_entrega.id],
        )
        self.assertContains(response, "BMs previstos para a próxima data de pagamento")
        self.assertContains(response, evento_para_entrega.empresa_terceira.nome)

    def test_home_suprimento_lista_eventos_e_os_realizados_sem_pagamento(self):
        evento_sem_pagamento = self.create_event(
            contrato=self.contrato_terceiro,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            data_prevista=timezone.localdate() - timedelta(days=2),
        )
        evento_sem_pagamento.realizado = True
        evento_sem_pagamento.data_entrega = timezone.localdate() - timedelta(days=1)
        evento_sem_pagamento.valor_pago = None
        evento_sem_pagamento.data_pagamento = None
        evento_sem_pagamento.save(update_fields=["realizado", "data_entrega", "valor_pago", "data_pagamento"])

        os_sem_pagamento = self.create_os(
            contrato=self.contrato_terceiro,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            titulo="OS sem pagamento no home",
        )
        os_sem_pagamento.realizado = True
        os_sem_pagamento.data_entrega = timezone.localdate() - timedelta(days=1)
        os_sem_pagamento.valor_pago = None
        os_sem_pagamento.data_pagamento = None
        os_sem_pagamento.save(update_fields=["realizado", "data_entrega", "valor_pago", "data_pagamento"])

        evento_pago = self.create_event(
            contrato=self.contrato_terceiro,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            data_prevista=timezone.localdate() - timedelta(days=3),
        )
        evento_pago.realizado = True
        evento_pago.data_entrega = timezone.localdate() - timedelta(days=2)
        evento_pago.valor_pago = Decimal("500.00")
        evento_pago.data_pagamento = timezone.localdate() - timedelta(days=1)
        evento_pago.save(update_fields=["realizado", "data_entrega", "valor_pago", "data_pagamento"])

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(evento_sem_pagamento, list(response.context["eventos_sem_pagamento"]))
        self.assertIn(os_sem_pagamento, list(response.context["os_sem_pagamento"]))
        self.assertNotIn(evento_pago, list(response.context["eventos_sem_pagamento"]))
        self.assertContains(response, "Entregas aguardando o pagamento")
        self.assertContains(response, f"Evento #{evento_sem_pagamento.id}")
        self.assertContains(response, "OS sem pagamento no home")


class CoordenadorHomeDashboardTests(BaseUserTestCase):
    def setUp(self):
        self.coordenador = self.create_user("coord_home_entrega", "coordenador")
        self.lider = self.create_user("lider_home_entrega", "lider_contrato")
        self.centro = self.create_center()
        self.coordenador.centros.add(self.centro)
        self.contrato_base = self.create_contract(
            codigo="PRJ-HOME-COORD",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-COORD",
        )

    def test_home_coordenador_exibe_detalhes_do_contrato_em_vez_de_registrar_entrega(self):
        evento_atrasado = self.create_event(
            contrato=self.contrato_terceiro,
            data_prevista=date(2026, 6, 1),
        )
        evento_proximo = self.create_event(
            contrato=self.contrato_terceiro,
            data_prevista=date(2026, 6, 20),
        )

        self.client.force_login(self.coordenador)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ver Detalhes")
        self.assertContains(response, reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]))
        self.assertNotContains(response, reverse("registrar_entrega", args=[evento_atrasado.pk]))
        self.assertNotContains(response, reverse("registrar_entrega", args=[evento_proximo.pk]))


class LiderHomeDashboardTests(BaseUserTestCase):
    def setUp(self):
        self.lider = self.create_user("lider_home_bm", "lider_contrato")
        self.coordenador = self.create_user("coord_home_bm", "coordenador")
        self.centro = self.create_center()
        self.coordenador.centros.add(self.centro)
        self.contrato_base = self.create_contract(
            codigo="PRJ-HOME-LIDER",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-LIDER",
        )
        self.evento = self.create_event(contrato=self.contrato_terceiro)

    def test_home_lider_identifica_solicitacao_de_os_de_contrato_guarda_chuva(self):
        contrato = ContratoTerceiros.objects.create(
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            lider_contrato=self.lider,
            guarda_chuva=True,
            objeto="Contrato guarda-chuva",
            status="ativo",
        )
        solicitacao = self.create_os_request(
            contrato=contrato,
            lider_contrato=self.lider,
            status="solicitacao_os",
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(solicitacao, response.context["solicitacoes_os"])
        self.assertContains(response, "Solicitação de OS de contrato guarda-chuva")
        self.assertContains(response, reverse("detalhe_ordem_servico", args=[solicitacao.id]))
        self.assertNotContains(response, "Sem contrato vinculado")

    def test_home_lider_exibe_card_de_bms_pendentes(self):
        bm_pendente = BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("100.00"),
            status_coordenador="pendente",
            status_gerente="pendente",
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Boletins Pendentes de Aprovação")
        content = response.content.decode()
        self.assertLess(
            content.index("Solicitações Pendentes"),
            content.index("Boletins Pendentes de Aprovação"),
        )
        self.assertIn(bm_pendente, list(response.context["bms_pendentes"]))
        self.assertEqual(response.context["bms_pendentes"][0].sla_display["tipo_fluxo"], "bm")
        self.assertContains(response, "Aprovação operacional do BM")
        self.assertContains(response, self.contrato_terceiro.empresa_terceira.nome)

    def test_home_lider_exibe_os_em_execucao_no_card_de_os_em_aberto(self):
        os_em_execucao = self.create_os(
            contrato=self.contrato_terceiro,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            titulo="OS Home Lider",
            status="em_execucao",
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ordens de Serviço em Aberto")
        self.assertIn(os_em_execucao, list(response.context["os_em_aberto"]))
        self.assertContains(response, "OS Home Lider")

    def test_home_lider_exibe_evento_aguardando_avaliacao(self):
        self.evento.realizado = True
        self.evento.data_entrega = timezone.localdate()
        self.evento.save(update_fields=["realizado", "data_entrega"])

        self.client.force_login(self.lider)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Eventos Aguardando Avaliação")
        self.assertIn(self.evento, list(response.context["eventos_para_avaliar"]))


class GerenteLiderHomeDashboardTests(BaseUserTestCase):
    def setUp(self):
        self.gerente_lider = self.create_user("gl_home_sem_bm", "gerente_lider")
        self.coordenador = self.create_user("coord_home_sem_bm", "coordenador")
        self.centro = self.create_center()
        self.gerente_lider.centros.add(self.centro)
        self.coordenador.centros.add(self.centro)
        self.contrato_base = self.create_contract(
            codigo="PRJ-HOME-GL",
            coordenador=self.coordenador,
            lider_contrato=self.gerente_lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_lider,
            num_contrato="CT-HOME-GL",
        )
        self.evento = self.create_event(contrato=self.contrato_terceiro)

    def test_home_gerente_lider_exibe_bm_pendente_quando_e_lider_do_contrato(self):
        bm_pendente = BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("100.00"),
            status_coordenador="pendente",
            status_gerente="pendente",
        )

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Boletins Pendentes de Aprovação")
        self.assertIn(bm_pendente, list(response.context["bms_pendentes"]))

    def test_home_gerente_lider_nao_exibe_bm_apenas_por_centro_tecnico(self):
        outro_lider = self.create_user("lider_home_gl_outro", "lider_contrato")
        contrato_base = self.create_contract(
            codigo="PRJ-HOME-GL-CENTRO",
            coordenador=self.coordenador,
            lider_contrato=outro_lider,
        )
        contrato_fornecedor = self.create_supplier_contract(
            cod_projeto=contrato_base,
            coordenador=self.coordenador,
            lider_contrato=outro_lider,
            num_contrato="CT-HOME-GL-CENTRO",
        )
        evento = self.create_event(contrato=contrato_fornecedor)
        bm_pendente = BM.objects.create(
            contrato=contrato_fornecedor,
            evento=evento,
            numero_bm=3,
            parcela_paga=1,
            valor_pago=Decimal("300.00"),
            status_coordenador="pendente",
            status_gerente="pendente",
        )

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(bm_pendente, list(response.context["bms_pendentes"]))

    def test_home_gerente_lider_exibe_bm_pendente_quando_e_lider_da_os(self):
        outro_lider = self.create_user("lider_home_gl_os_outro", "lider_contrato")
        contrato_fornecedor = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=outro_lider,
            guarda_chuva=True,
            num_contrato="CT-HOME-GL-OS",
        )
        os = self.create_os(
            contrato=contrato_fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_lider,
            titulo="OS BM Gerente Lider",
        )
        bm_pendente = BM.objects.create(
            contrato=contrato_fornecedor,
            os=os,
            numero_bm=4,
            parcela_paga=1,
            valor_pago=Decimal("400.00"),
            status_coordenador="pendente",
            status_gerente="pendente",
        )

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(bm_pendente, list(response.context["bms_pendentes"]))

    def test_home_gerente_lider_exibe_bm_pendente_quando_e_lider_do_contrato_sem_centro_do_coordenador(self):
        outro_centro = self.create_center("CT-HOME-GL-LIDER", "Centro fora do gerente lider")
        outro_coordenador = self.create_user("coord_home_gl_lider", "coordenador")
        outro_coordenador.centros.add(outro_centro)
        contrato_base = self.create_contract(
            codigo="PRJ-HOME-GL-LIDER",
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
        )
        contrato_fornecedor = self.create_supplier_contract(
            cod_projeto=contrato_base,
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
            num_contrato="CT-HOME-GL-LIDER",
        )
        evento = self.create_event(contrato=contrato_fornecedor)
        bm_pendente = BM.objects.create(
            contrato=contrato_fornecedor,
            evento=evento,
            numero_bm=2,
            parcela_paga=1,
            valor_pago=Decimal("200.00"),
            status_coordenador="pendente",
            status_gerente="pendente",
        )

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Boletins Pendentes de Aprovação")
        self.assertIn(bm_pendente, list(response.context["bms_pendentes"]))
        self.assertContains(response, contrato_fornecedor.empresa_terceira.nome)

    def test_home_gerente_lider_exibe_entrega_para_avaliar_quando_e_lider_do_contrato_sem_centro_do_coordenador(self):
        outro_centro = self.create_center("CT-HOME-GL-AV", "Centro avaliacao fora do gerente lider")
        outro_coordenador = self.create_user("coord_home_gl_av", "coordenador")
        outro_coordenador.centros.add(outro_centro)
        contrato_base = self.create_contract(
            codigo="PRJ-HOME-GL-AV",
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
        )
        contrato_fornecedor = self.create_supplier_contract(
            cod_projeto=contrato_base,
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
            num_contrato="CT-HOME-GL-AV",
        )
        evento = self.create_event(contrato=contrato_fornecedor)
        evento.realizado = True
        evento.data_entrega = timezone.localdate()
        evento.save(update_fields=["realizado", "data_entrega"])

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(evento, list(response.context["eventos_para_avaliar"]))


class GerenteContratoHomeDashboardTests(BaseUserTestCase):
    def setUp(self):
        self.gerente_contrato = self.create_user("gc_home_aditivo", "gerente_contrato")
        self.coordenador = self.create_user("coord_home_gc", "coordenador")
        self.lider = self.create_user("lider_home_gc", "lider_contrato")
        self.centro = self.create_center()
        self.coordenador.centros.add(self.centro)

        self.contrato_base = self.create_contract(
            codigo="PRJ-HOME-GC",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-HOME-GC",
        )

    def test_home_gerente_contrato_lista_aditivos_aguardando_sua_acao(self):
        aditivo_aprovacao_solicitacao = AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Aguardando aprovacao da solicitacao",
            novo_valor_total=Decimal("2100.00"),
            nova_data_fim=date(2026, 7, 31),
            status_gerente="pendente",
        )
        aditivo_aprovacao_minuta = AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Aguardando aprovacao da minuta",
            novo_valor_total=Decimal("2200.00"),
            nova_data_fim=date(2026, 8, 31),
            status_gerente="aprovado",
            status_diretoria="aprovado",
            status_lider="pendente",
            arquivo_aditivo=SimpleUploadedFile("minuta_aditivo.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf"),
        )
        AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Aguardando suprimento",
            novo_valor_total=Decimal("2300.00"),
            nova_data_fim=date(2026, 9, 30),
            status_gerente="aprovado",
            status_diretoria="aprovado",
        )

        self.client.force_login(self.gerente_contrato)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(
            [a.id for a in response.context["aditivos_pendentes"]],
            [aditivo_aprovacao_solicitacao.id, aditivo_aprovacao_minuta.id],
        )
        self.assertContains(
            response,
            f"Contrato #{self.contrato_base.id} - {self.contrato_base.cod_projeto}",
            count=2,
        )
        for aditivo in (aditivo_aprovacao_solicitacao, aditivo_aprovacao_minuta):
            self.assertContains(response, reverse("detalhes_aditivo_contrato", args=[aditivo.id]))
        self.assertNotContains(response, "Aditivos Pendentes")

    def test_home_gerente_contrato_lista_solicitacao_com_minuta_de_contrato_pendente_de_avaliacao(self):
        solicitacao = SolicitacaoContrato.objects.create(
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.contrato_terceiro.empresa_terceira,
            descricao="Solicitação aguardando avaliação da minuta de contrato",
            status="Planejamento do Contrato",
            aprovacao_fornecedor_gerente="aprovado",
            aprovacao_fornecedor_diretor="aprovado",
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=solicitacao,
            objeto="Minuta de contrato",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 12, 31),
            valor_total=Decimal("2500.00"),
            arquivo_contrato=SimpleUploadedFile(
                "minuta_contrato.pdf",
                b'%PDF-1.4\nconteudo',
                content_type="application/pdf",
            ),
        )

        self.client.force_login(self.gerente_contrato)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(solicitacao, response.context["solicitacoes_contrato"])
        self.assertContains(response, reverse("detalhes_solicitacao_contrato", args=[solicitacao.id]))

    def test_home_gerente_contrato_exibe_identificacao_sem_contrato_vinculado(self):
        solicitacao = SolicitacaoContrato.objects.create(
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.contrato_terceiro.empresa_terceira,
            descricao="Solicitação com SLA visível no home",
            status="Solicitação de contratação",
            data_solicitacao=date(2026, 5, 20),
        )

        self.client.force_login(self.gerente_contrato)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(solicitacao, response.context["solicitacoes_contrato"])
        self.assertContains(response, "Sem contrato vinculado")
        self.assertNotContains(response, "Dentro do SLA")

    def test_home_gerente_contrato_identifica_solicitacao_de_contrato_guarda_chuva(self):
        solicitacao = SolicitacaoContrato.objects.create(
            lider_contrato=self.lider,
            fornecedor_escolhido=self.contrato_terceiro.empresa_terceira,
            descricao="Solicitação de contratação guarda-chuva",
            guarda_chuva=True,
            status="Solicitação de contratação",
        )

        self.client.force_login(self.gerente_contrato)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(solicitacao, response.context["solicitacoes_contrato"])
        self.assertContains(response, "Solicitação de contrato guarda-chuva")
        self.assertContains(response, reverse("detalhes_solicitacao_contrato", args=[solicitacao.id]))
        self.assertNotContains(response, "Sem contrato vinculado")

    def test_home_gerente_contrato_prioriza_pendencia_com_sla_vencido(self):
        solicitacao_vencida = SolicitacaoContrato.objects.create(
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.contrato_terceiro.empresa_terceira,
            descricao="Contratação vencida",
            status="Solicitação de contratação",
            data_solicitacao=date(2026, 5, 10),
        )
        SolicitacaoContrato.objects.create(
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.contrato_terceiro.empresa_terceira,
            descricao="Contratação dentro do SLA",
            status="Solicitação de contratação",
            data_solicitacao=date(2026, 5, 20),
        )

        self.client.force_login(self.gerente_contrato)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["solicitacoes_contrato"][0].id, solicitacao_vencida.id)

    def test_home_gerente_contrato_exibe_card_de_bms_pendentes(self):
        evento = self.create_event(contrato=self.contrato_terceiro)
        bm_pendente = BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=evento,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("100.00"),
            status_coordenador="pendente",
            status_gerente="pendente",
        )

        self.client.force_login(self.gerente_contrato)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Boletins Pendentes de Aprovação")
        self.assertIn(bm_pendente, list(response.context["bms_pendentes"]))
        self.assertEqual(response.context["bms_pendentes"][0].sla_display["tipo_fluxo"], "bm")
        self.assertContains(response, "Aprovação operacional do BM")
        self.assertContains(response, self.contrato_terceiro.empresa_terceira.nome)

class PrevisaoPagamentosTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.outro_centro = self.create_center("CT2", "Centro 2")
        self.suprimento = self.create_user("suprimento_prev", "suprimento")
        self.gerente_lider = self.create_user("gerente_lider_prev", "gerente_lider")
        self.gerente_contrato = self.create_user("gerente_contrato_prev", "gerente_contrato")
        self.outro_gerente_contrato = self.create_user("gerente_contrato_outro_prev", "gerente_contrato")
        self.coordenador = self.create_user("coord_prev", "coordenador")
        self.outro_coordenador = self.create_user("coord_outro_prev", "coordenador")
        self.gerente_lider.centros.add(self.centro)
        self.coordenador.centros.add(self.centro)
        self.outro_coordenador.centros.add(self.outro_centro)
        self.fornecedor = self.create_supplier("Fornecedor Previsao", "88.888.888/0001-88")
        self.fornecedor_outro = self.create_supplier("Fornecedor Fora Escopo", "99.999.999/0001-99")
        self.contrato_base = self.create_contract(
            codigo="PRJ-PREV",
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            guarda_chuva=True,
            num_contrato="CT-PREV",
        )
        self.evento = self.create_event(
            contrato=self.contrato_terceiro,
            empresa_terceira=self.fornecedor,
            data_prevista=timezone.localdate(),
        )
        self.evento.data_prevista_pagamento = timezone.localdate()
        self.evento.valor_previsto = Decimal("1500.00")
        self.evento.save(update_fields=["data_prevista_pagamento", "valor_previsto"])
        self.os_visivel = self.create_os(
            contrato=self.contrato_terceiro,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            titulo="OS Visível Prev",
            data_prevista_pagamento=timezone.localdate(),
        )
        self.os_visivel.data_pagamento = timezone.localdate()
        self.os_visivel.valor = Decimal("700.00")
        self.os_visivel.valor_pago = Decimal("650.00")
        self.os_visivel.save(update_fields=["data_prevista_pagamento", "data_pagamento", "valor", "valor_pago"])
        self.outro_contrato_base = self.create_contract(
            codigo="PRJ-OUT",
            coordenador=self.outro_coordenador,
            lider_contrato=self.outro_gerente_contrato,
        )
        self.outro_contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.outro_contrato_base,
            empresa_terceira=self.fornecedor_outro,
            coordenador=self.outro_coordenador,
            lider_contrato=self.outro_gerente_contrato,
            guarda_chuva=True,
            num_contrato="CT-OUT",
        )
        self.outro_evento = self.create_event(
            contrato=self.outro_contrato_terceiro,
            empresa_terceira=self.fornecedor_outro,
            data_prevista=timezone.localdate(),
        )
        self.outro_evento.data_prevista_pagamento = timezone.localdate()
        self.outro_evento.valor_previsto = Decimal("900.00")
        self.outro_evento.save(update_fields=["data_prevista_pagamento", "valor_previsto"])
        self.os_fora_escopo = self.create_os(
            contrato=self.outro_contrato_terceiro,
            coordenador=self.outro_coordenador,
            lider_contrato=self.outro_gerente_contrato,
            titulo="OS Fora Escopo Prev",
            data_prevista_pagamento=timezone.localdate(),
        )
        self.os_fora_escopo.data_pagamento = timezone.localdate()
        self.os_fora_escopo.valor = Decimal("400.00")
        self.os_fora_escopo.valor_pago = Decimal("350.00")
        self.os_fora_escopo.save(update_fields=["data_prevista_pagamento", "data_pagamento", "valor", "valor_pago"])

    def create_bm_for_previsao(self, **overrides):
        defaults = {
            "contrato": self.contrato_terceiro,
            "evento": self.evento,
            "numero_bm": 10,
            "parcela_paga": 1,
            "valor_pago": Decimal("1200.00"),
            "data_pagamento": timezone.localdate(),
            "status_coordenador": "aprovado",
            "status_gerente": "pendente",
            "data_aprovacao_coordenador": timezone.now(),
        }
        defaults.update(overrides)
        return BM.objects.create(**defaults)

    def create_out_of_scope_bm(self, **overrides):
        defaults = {
            "contrato": self.outro_contrato_terceiro,
            "evento": self.outro_evento,
            "numero_bm": 99,
            "parcela_paga": 1,
            "valor_pago": Decimal("800.00"),
            "data_pagamento": timezone.localdate(),
            "status_coordenador": "aprovado",
            "status_gerente": "pendente",
            "data_aprovacao_coordenador": timezone.now(),
        }
        defaults.update(overrides)
        return BM.objects.create(**defaults)

    def test_previsao_pagamentos_lista_bm_aprovado_pelo_lider_sem_aprovacao_do_gerente(self):
        bm = self.create_bm_for_previsao()
        RegistroAuditoria.objects.create(
            usuario=self.coordenador,
            content_type=ContentType.objects.get_for_model(BM),
            object_id=bm.pk,
            acao="atualizado",
            modelo="BM",
            representacao_objeto=str(bm),
            detalhes="Aprovação operacional do BM",
            data_hora=bm.data_aprovacao_coordenador,
        )
        self.seed_legacy_origin_payments()
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Boletins de Medição")
        self.assertContains(response, str(bm.numero_bm))
        self.assertContains(
            response,
            self.coordenador.get_full_name() or self.coordenador.username,
        )
        self.assertContains(
            response,
            self.coordenador.get_grupo_display() or self.coordenador.grupo,
        )
        self.assertNotContains(response, "Pendente")

    def test_previsao_pagamentos_exibe_aprovacoes_com_usuario_grupo_data_e_hora(self):
        horario_lider = timezone.now().replace(second=0, microsecond=0)
        horario_gerente = horario_lider + timedelta(minutes=3)
        bm = self.create_bm_for_previsao(
            status_coordenador="aprovado",
            data_aprovacao_coordenador=horario_lider,
            status_gerente="aprovado",
            data_aprovacao_gerente=horario_gerente,
        )
        content_type = ContentType.objects.get_for_model(BM)
        RegistroAuditoria.objects.create(
            usuario=self.coordenador,
            content_type=content_type,
            object_id=bm.pk,
            acao="atualizado",
            modelo="BM",
            representacao_objeto=str(bm),
            detalhes="Aprovação operacional do BM",
            data_hora=horario_lider,
        )
        RegistroAuditoria.objects.create(
            usuario=self.gerente_contrato,
            content_type=content_type,
            object_id=bm.pk,
            acao="atualizado",
            modelo="BM",
            representacao_objeto=str(bm),
            detalhes="Aprovação gerencial do BM",
            data_hora=horario_gerente,
        )
        self.seed_legacy_origin_payments()
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.coordenador.get_full_name() or self.coordenador.username)
        self.assertContains(response, self.coordenador.get_grupo_display())
        self.assertContains(response, timezone.localtime(horario_lider).strftime("%d/%m/%Y %H:%M"))
        self.assertContains(response, self.gerente_contrato.get_full_name() or self.gerente_contrato.username)
        self.assertContains(response, self.gerente_contrato.get_grupo_display())
        self.assertContains(response, timezone.localtime(horario_gerente).strftime("%d/%m/%Y %H:%M"))
        self.assertNotContains(response, "Pendente")

    def test_download_bms_aprovados_inclui_bm_aprovado_pelo_lider(self):
        bm = self.create_bm_for_previsao(
            arquivo_bm=SimpleUploadedFile("bm_teste.pdf", b'%PDF-1.4\nconteudo pdf', content_type="application/pdf")
        )
        self.seed_legacy_origin_payments()
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("download_bms_aprovados"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        zip_buffer = BytesIO(response.content)
        with zipfile.ZipFile(zip_buffer) as zip_file:
            self.assertEqual(len(zip_file.namelist()), 1)
            self.assertIn(f"{self.contrato_base.cod_projeto}_BM{bm.numero_bm}_", zip_file.namelist()[0])

    def test_download_bms_aprovados_nao_duplica_arquivo_repetido(self):
        bm_original = self.create_bm_for_previsao(
            numero_bm=21,
            arquivo_bm=SimpleUploadedFile("bm_repetido.pdf", b'%PDF-1.4\nmesmo conteudo', content_type="application/pdf"),
        )
        bm_duplicado = self.create_bm_for_previsao(
            numero_bm=22,
            arquivo_bm=None,
        )
        bm_duplicado.arquivo_bm = bm_original.arquivo_bm.name
        bm_duplicado.save(update_fields=["arquivo_bm"])
        self.seed_legacy_origin_payments()
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("download_bms_aprovados"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        zip_buffer = BytesIO(response.content)
        with zipfile.ZipFile(zip_buffer) as zip_file:
            names = zip_file.namelist()
            self.assertEqual(len(names), 1)
            self.assertIn(f"{self.contrato_base.cod_projeto}_BM{bm_original.numero_bm}_", names[0])
            self.assertTrue(names[0].endswith(".pdf"))

    def test_download_bms_aprovados_sem_resultados_para_coordenador_redireciona(self):
        coordenador_sem_bm = self.create_user("coord_prev_sem_bm", "coordenador")
        coordenador_sem_bm.centros.add(self.outro_centro)
        self.create_bm_for_previsao(
            numero_bm=31,
            arquivo_bm=SimpleUploadedFile("bm_coord_visivel.pdf", b'%PDF-1.4\nconteudo visivel', content_type="application/pdf"),
        )
        self.seed_legacy_origin_payments()
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("download_bms_aprovados"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
                "coordenador": str(coordenador_sem_bm.pk),
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("previsao_pagamentos"))

    def test_exportar_previsao_pagamentos_permite_gerente_lider(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("exportar_previsao_pagamentos_excel"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_exportar_previsao_pagamentos_permite_gerente_contrato(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("exportar_previsao_pagamentos_excel"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_previsao_pagamentos_mostra_atalho_para_gerente_contrato(self):
        bm = self.create_bm_for_previsao()
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("detalhes_entrega", args=[bm.evento.id]))
        self.assertContains(response, "Verificar")

    def test_previsao_pagamentos_restringe_gerente_lider_ao_mesmo_centro(self):
        bm_visivel = self.create_bm_for_previsao(numero_bm=11)
        self.create_out_of_scope_bm(numero_bm=77)
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(
            [bm.id for bm in response.context["bms"]],
            [bm_visivel.id, BM.objects.get(os=self.os_visivel, numero_bm=999).pk],
        )
        self.assertContains(response, str(bm_visivel.numero_bm))
        self.assertNotContains(response, "Fornecedor Fora Escopo")

    def test_previsao_pagamentos_totais_restringem_gerente_lider_em_eventos_e_os(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_previsto"], Decimal("2200.00"))
        self.assertEqual(response.context["total_pago"], Decimal("650.00"))
        pagamentos = list(response.context["pagamentos"])
        self.assertEqual(len(pagamentos), 2)
        self.assertCountEqual([item["tipo"] for item in pagamentos], ["Evento", "OS"])
        self.assertTrue(all(item["projeto"] == "PRJ-PREV" for item in pagamentos))

    def test_previsao_pagamentos_documentos_globais_para_gerente_contrato(self):
        bm_visivel = self.create_bm_for_previsao(numero_bm=12)
        bm_outro = self.create_out_of_scope_bm(numero_bm=78, status_gerente="aprovado", data_aprovacao_gerente=timezone.now())
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(
            [bm.id for bm in response.context["bms"]],
            [bm_visivel.id, bm_outro.id,
             BM.objects.get(os=self.os_visivel, numero_bm=999).pk,
             BM.objects.get(os=self.os_fora_escopo, numero_bm=999).pk],
        )
        self.assertContains(response, str(bm_visivel.numero_bm))
        self.assertTrue(bm_outro.contrato.empresa_terceira.nome in response.content.decode())

    def test_previsao_pagamentos_totais_globais_para_gerente_contrato_em_eventos_e_os(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_previsto"], Decimal("3500.00"))
        self.assertEqual(response.context["total_pago"], Decimal("1000.00"))
        pagamentos = list(response.context["pagamentos"])
        self.assertEqual(len(pagamentos), 4)
        self.assertCountEqual([item["tipo"] for item in pagamentos], ["Evento", "OS", "Evento", "OS"])
        self.assertSetEqual({item["projeto"] for item in pagamentos}, {"PRJ-PREV", "PRJ-OUT"})

    def test_previsao_pagamentos_total_pago_ignora_bm_aprovado_operacionalmente(self):
        self.create_bm_for_previsao(
            numero_bm=41,
            valor_pago=Decimal("1234.56"),
            data_pagamento=timezone.localdate(),
        )
        self.evento.valor_pago = Decimal("0.00")
        self.evento.save(update_fields=["valor_pago"])
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_pago"], Decimal("650.00"))
        evento_pagamento = next(
            item for item in response.context["pagamentos"] if item["tipo"] == "Evento"
        )
        self.assertEqual(evento_pagamento["valor_pago"], Decimal("0"))
        self.assertIsNone(evento_pagamento["data_pagamento"])

    def test_previsao_pagamentos_tabela_mostra_evento_e_os_no_escopo(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<td>Evento</td>", html=True)
        self.assertContains(response, "<td>OS</td>", html=True)
        self.assertContains(response, "PRJ-PREV")
        pagamentos = list(response.context["pagamentos"])
        self.assertTrue(all(item["projeto"] == "PRJ-PREV" for item in pagamentos))

    def test_previsao_pagamentos_nao_duplica_evento_ou_os_por_multiplos_centros_compartilhados(self):
        centro_extra = self.create_center("CT3", "Centro 3")
        self.gerente_lider.centros.add(centro_extra)
        self.coordenador.centros.add(centro_extra)

        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        pagamentos = list(response.context["pagamentos"])
        self.assertEqual(len(pagamentos), 2)
        self.assertEqual(response.context["total_previsto"], Decimal("2200.00"))
        self.assertEqual(response.context["total_pago"], Decimal("650.00"))
        self.assertEqual(
            sum(1 for item in pagamentos if item["tipo"] == "Evento" and item["projeto"] == "PRJ-PREV"),
            1,
        )
        self.assertEqual(
            sum(1 for item in pagamentos if item["tipo"] == "OS" and item["projeto"] == "PRJ-PREV"),
            1,
        )

    def test_previsao_pagamentos_graficos_por_lider_e_projeto_somam_eventos_e_os(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("2200.0", response.context["grafico_barras"])
        self.assertIn("2200.0", response.context["grafico_barras_lider_contrato"])
        self.assertIn("2200.0", response.context["grafico_barras_projeto"])

    def test_previsao_pagamentos_grafico_previsto_pago_respeita_escopo_do_usuario(self):
        self.outro_evento.valor_previsto = Decimal("9000.00")
        self.outro_evento.save(update_fields=["valor_previsto"])
        CalendarioPagamento.objects.create(data_pagamento=timezone.localdate())
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("2200.0", response.context["grafico_barra"])
        self.assertNotIn("11200.0", response.context["grafico_barra"])

    def test_previsao_pagamentos_grafico_previsto_pago_usa_data_pagamento_da_os(self):
        os_paga_no_periodo = self.create_os(
            contrato=self.contrato_terceiro,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            titulo="OS paga no período",
            data_prevista_pagamento=timezone.localdate() - timedelta(days=10),
        )
        os_paga_no_periodo.data_pagamento = timezone.localdate()
        os_paga_no_periodo.valor = Decimal("100.00")
        os_paga_no_periodo.valor_pago = Decimal("777.00")
        os_paga_no_periodo.save(
            update_fields=[
                "data_prevista_pagamento",
                "data_pagamento",
                "valor",
                "valor_pago",
            ]
        )
        CalendarioPagamento.objects.create(data_pagamento=timezone.localdate())
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_pago"], Decimal("1427.00"))
        self.assertIn("1427.0", response.context["grafico_barra"])

    def test_previsao_pagamentos_total_pago_ignora_pagamento_fora_do_periodo(self):
        self.evento.data_pagamento = timezone.localdate() - timedelta(days=1)
        self.evento.valor_pago = Decimal("333.00")
        self.evento.save(update_fields=["data_pagamento", "valor_pago"])
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_pago"], Decimal("650.00"))
        evento_pagamento = next(
            item for item in response.context["pagamentos"] if item["tipo"] == "Evento"
        )
        self.assertIsNone(evento_pagamento["data_pagamento"])
        self.assertEqual(evento_pagamento["valor_pago"], Decimal("0"))

    def test_exportar_previsao_pagamentos_ignora_valor_pago_fora_do_periodo(self):
        self.evento.data_pagamento = timezone.localdate() - timedelta(days=1)
        self.evento.valor_pago = Decimal("333.00")
        self.evento.save(update_fields=["data_pagamento", "valor_pago"])
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("exportar_previsao_pagamentos_excel"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        worksheet = workbook.active
        rows = list(worksheet.iter_rows(values_only=True))
        evento_row = next(row for row in rows if row[0] == "Evento")
        self.assertIsNone(evento_row[6])
        self.assertEqual(evento_row[7], 0)

    def test_download_bms_aprovados_respeita_escopo_do_gerente_lider(self):
        bm_visivel = self.create_bm_for_previsao(
            numero_bm=15,
            arquivo_bm=SimpleUploadedFile("bm_gl_visivel.pdf", b'%PDF-1.4\nconteudo visivel', content_type="application/pdf"),
        )
        self.create_out_of_scope_bm(
            numero_bm=81,
            arquivo_bm=SimpleUploadedFile("bm_gl_oculto.pdf", b'%PDF-1.4\nconteudo oculto', content_type="application/pdf"),
        )
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("download_bms_aprovados"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        zip_buffer = BytesIO(response.content)
        with zipfile.ZipFile(zip_buffer) as zip_file:
            names = zip_file.namelist()
            self.assertEqual(len(names), 1)
            self.assertIn(f"{self.contrato_base.cod_projeto}_BM{bm_visivel.numero_bm}_", names[0])
            self.assertNotIn("PRJ-OUT", names[0])

    def test_download_bms_aprovados_acesso_global_do_gerente_contrato(self):
        bm_visivel = self.create_bm_for_previsao(
            numero_bm=13,
            arquivo_bm=SimpleUploadedFile("bm_visivel.pdf", b'%PDF-1.4\nconteudo visivel', content_type="application/pdf"),
        )
        self.create_out_of_scope_bm(
            numero_bm=79,
            arquivo_bm=SimpleUploadedFile("bm_oculto.pdf", b'%PDF-1.4\nconteudo oculto', content_type="application/pdf"),
        )
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("download_bms_aprovados"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        zip_buffer = BytesIO(response.content)
        with zipfile.ZipFile(zip_buffer) as zip_file:
            names = zip_file.namelist()
            self.assertEqual(len(names), 2)
            self.assertTrue(any(f"{self.contrato_base.cod_projeto}_BM{bm_visivel.numero_bm}_" in name for name in names))
            self.assertTrue(any("PRJ-OUT" in name for name in names))

    def test_exportar_previsao_pagamentos_restringe_gerente_lider_ao_mesmo_centro(self):
        self.create_bm_for_previsao(numero_bm=14)
        self.create_out_of_scope_bm(numero_bm=80)
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("exportar_previsao_pagamentos_excel"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        worksheet = workbook.active
        exported_values = " ".join(str(cell) for row in worksheet.iter_rows(values_only=True) for cell in row if cell)
        self.assertIn("PRJ-PREV", exported_values)
        self.assertNotIn("PRJ-OUT", exported_values)
        self.assertEqual(worksheet.max_row, 3)

    def test_exportar_previsao_pagamentos_marca_os_na_coluna_tipo(self):
        self.create_bm_for_previsao(numero_bm=17)
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("exportar_previsao_pagamentos_excel"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        worksheet = workbook.active
        rows = list(worksheet.iter_rows(values_only=True))

        self.assertEqual(rows[0][0], "Tipo")
        self.assertCountEqual([rows[1][0], rows[2][0]], ["Evento", "OS"])

    def test_exportar_previsao_pagamentos_usa_data_prevista_da_os(self):
        self.create_bm_for_previsao(numero_bm=18)
        self.os_visivel.data_prevista_pagamento = date(2026, 5, 20)
        self.os_visivel.data_pagamento = date(2026, 5, 25)
        self.os_visivel.save(update_fields=["data_prevista_pagamento", "data_pagamento"])
        BM.objects.create(
            contrato=self.contrato_terceiro,
            os=self.os_visivel,
            numero_bm=36,
            parcela_paga=1,
            valor_pago=Decimal("650.00"),
            data_pagamento=date(2026, 5, 25),
            status_coordenador="aprovado",
            status_gerente="pendente",
            data_aprovacao_coordenador=timezone.now(),
        )
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("exportar_previsao_pagamentos_excel"),
            {
                "data_inicial": date(2026, 5, 1).strftime("%Y-%m-%d"),
                "data_limite": date(2026, 5, 31).strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        worksheet = workbook.active
        rows = list(worksheet.iter_rows(values_only=True))
        os_row = next(row for row in rows[1:] if row[0] == "OS")

        self.assertEqual(os_row[1], "20/05/2026")
        self.assertEqual(os_row[6], "25/05/2026")
        self.assertEqual(os_row[7], 650)

    def test_exportar_previsao_pagamentos_preserva_leitura_global_do_gerente_contrato(self):
        self.create_bm_for_previsao(numero_bm=16)
        self.create_out_of_scope_bm(numero_bm=82)
        self.seed_legacy_origin_payments()
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("exportar_previsao_pagamentos_excel"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        worksheet = workbook.active
        exported_values = " ".join(str(cell) for row in worksheet.iter_rows(values_only=True) for cell in row if cell)
        self.assertIn("PRJ-PREV", exported_values)
        self.assertIn("PRJ-OUT", exported_values)
        self.assertEqual(worksheet.max_row, 5)

    def test_exportar_previsao_pagamentos_com_filtro_de_coordenador_restringe_eventos_e_os(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("exportar_previsao_pagamentos_excel"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
                "coordenador": str(self.coordenador.pk),
            },
        )

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        worksheet = workbook.active
        exported_values = " ".join(str(cell) for row in worksheet.iter_rows(values_only=True) for cell in row if cell)
        self.assertIn("PRJ-PREV", exported_values)
        self.assertNotIn("PRJ-OUT", exported_values)
        self.assertIn("OS", exported_values)

    def test_previsao_pagamentos_diretoria_cobrindo_ausencia_ve_os_dois_escopos(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        self.create_bm_for_previsao(numero_bm=23)
        self.create_out_of_scope_bm(numero_bm=83)
        diretoria = self.create_user("diretoria_prev_aus", "diretoria")
        self.seed_legacy_origin_payments()
        self.client.force_login(diretoria)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "PRJ-PREV")
        self.assertContains(response, "PRJ-OUT")
        self.assertCountEqual(
            [bm.numero_bm for bm in response.context["bms"]],
            [23, 83, 999, 999],
        )

    def test_exportar_previsao_pagamentos_diretoria_cobrindo_ausencia_inclui_os_dois_escopos(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        self.create_bm_for_previsao(numero_bm=24)
        self.create_out_of_scope_bm(numero_bm=84)
        diretoria = self.create_user("diretoria_prev_export", "diretoria")
        self.seed_legacy_origin_payments()
        self.client.force_login(diretoria)

        response = self.client.get(
            reverse("exportar_previsao_pagamentos_excel"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        worksheet = workbook.active
        exported_values = " ".join(str(cell) for row in worksheet.iter_rows(values_only=True) for cell in row if cell)
        self.assertIn("PRJ-PREV", exported_values)
        self.assertIn("PRJ-OUT", exported_values)


class FinanceiroCoverageTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.financeiro = self.create_user("financeiro_full", "financeiro")
        self.suprimento = self.create_user("suprimento_full", "suprimento")
        self.gerente_contrato = self.create_user("gerente_contrato_full", "gerente_contrato")
        self.coordenador = self.create_user("coordenador_full", "coordenador")
        self.coordenador.centros.add(self.centro)

        self.cliente = self.create_client("Cliente Financeiro", "00.000.000/0001-10")
        self.outro_cliente = self.create_client("Cliente Financeiro 2", "00.000.000/0001-11")
        self.fornecedor = self.create_supplier("Fornecedor Financeiro", "11.111.111/0001-10")
        self.fornecedor_outro = self.create_supplier("Fornecedor Financeiro 2", "11.111.111/0001-11")

        self.contrato_cliente = self.create_contract(
            codigo="PRJ-FIN-001",
            cliente=self.cliente,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            valor_total=Decimal("5000.00"),
        )
        self.contrato_cliente_outro = self.create_contract(
            codigo="PRJ-FIN-002",
            cliente=self.outro_cliente,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            valor_total=Decimal("3000.00"),
        )

        self.contrato_fornecedor = self.create_supplier_contract(
            cod_projeto=self.contrato_cliente,
            empresa_terceira=self.fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            guarda_chuva=True,
            num_contrato="CT-FIN-001",
        )
        self.contrato_fornecedor.valor_total = Decimal("4000.00")
        self.contrato_fornecedor.data_inicio = date(2026, 4, 1)
        self.contrato_fornecedor.data_fim = date(2026, 12, 31)
        self.contrato_fornecedor.save()

        self.contrato_fornecedor_outro = self.create_supplier_contract(
            cod_projeto=self.contrato_cliente_outro,
            empresa_terceira=self.fornecedor_outro,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            guarda_chuva=True,
            num_contrato="CT-FIN-002",
        )
        self.contrato_fornecedor_outro.valor_total = Decimal("2500.00")
        self.contrato_fornecedor_outro.data_inicio = date(2026, 4, 1)
        self.contrato_fornecedor_outro.data_fim = date(2026, 10, 31)
        self.contrato_fornecedor_outro.save()

        self.evento = self.create_event(
            contrato=self.contrato_fornecedor,
            empresa_terceira=self.fornecedor,
            data_prevista=timezone.localdate(),
            realizado=True,
        )
        self.evento.data_prevista_pagamento = timezone.localdate()
        self.evento.data_pagamento = timezone.localdate()
        self.evento.valor_previsto = Decimal("1500.00")
        self.evento.valor_pago = Decimal("1200.00")
        self.evento.realizado = True
        self.evento.save(
            update_fields=[
                "data_prevista_pagamento",
                "data_pagamento",
                "valor_previsto",
                "valor_pago",
                "realizado",
            ]
        )

        self.evento_outro = self.create_event(
            contrato=self.contrato_fornecedor_outro,
            empresa_terceira=self.fornecedor_outro,
            data_prevista=timezone.localdate(),
            realizado=True,
        )
        self.evento_outro.data_prevista_pagamento = timezone.localdate()
        self.evento_outro.data_pagamento = timezone.localdate()
        self.evento_outro.valor_previsto = Decimal("800.00")
        self.evento_outro.valor_pago = Decimal("700.00")
        self.evento_outro.realizado = True
        self.evento_outro.save(
            update_fields=[
                "data_prevista_pagamento",
                "data_pagamento",
                "valor_previsto",
                "valor_pago",
                "realizado",
            ]
        )

        self.os = self.create_os(
            contrato=self.contrato_fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            titulo="OS Financeiro 1",
        )
        self.os.data_pagamento = timezone.localdate()
        self.os.valor = Decimal("600.00")
        self.os.valor_pago = Decimal("550.00")
        self.os.save(update_fields=["data_pagamento", "valor", "valor_pago"])

        self.os_outro = self.create_os(
            contrato=self.contrato_fornecedor_outro,
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
            titulo="OS Financeiro 2",
        )
        self.os_outro.data_pagamento = timezone.localdate()
        self.os_outro.valor = Decimal("300.00")
        self.os_outro.valor_pago = Decimal("280.00")
        self.os_outro.save(update_fields=["data_pagamento", "valor", "valor_pago"])

        self.bm_aprovado = BM.objects.create(
            contrato=self.contrato_fornecedor,
            evento=self.evento,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("1200.00"),
            data_pagamento=timezone.localdate(),
            status_coordenador="aprovado",
            status_gerente="aprovado",
            data_aprovacao_coordenador=timezone.now(),
            data_aprovacao_gerente=timezone.now(),
            aprovacao_pagamento="aprovado",
            data_aprovacao_diretor=timezone.now(),
        )

    def test_home_exibe_painel_do_financeiro(self):
        self.client.force_login(self.financeiro)

        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["is_financeiro"])
        self.assertEqual(response.context["painel_titulo"], "Painel do Financeiro")
        self.assertContains(response, "Painel do Financeiro")
        authorized = next(group for group in response.context['financial_home_lists'] if group['key'] == 'autorizados')
        self.assertIn(self.bm_aprovado.pk, [row['id'] for row in authorized['rows']])

    def test_home_financeiro_oculta_bms_sem_avaliacao_do_card_da_diretoria(self):
        bm_pendente = BM.objects.create(
            contrato=self.contrato_fornecedor,
            evento=self.evento,
            numero_bm=99,
            parcela_paga=1,
            valor_pago=Decimal("400.00"),
            data_pagamento=timezone.localdate(),
            status_coordenador="pendente",
            status_gerente="pendente",
            aprovacao_pagamento="pendente",
        )

        self.client.force_login(self.financeiro)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "BMs aguardando avaliação")
        waiting = next(group for group in response.context['financial_home_lists'] if group['key'] == 'diretoria')
        self.assertNotIn(bm_pendente.pk, [row['id'] for row in waiting['rows']])

    def test_home_financeiro_ordena_bms_aguardando_diretoria_por_data_de_pagamento(self):
        today = timezone.localdate()
        for day in (today - timedelta(days=7), today + timedelta(days=7)):
            CalendarioPagamento.objects.get_or_create(data_pagamento=day)
        later, earlier = [
            BM.objects.create(contrato=self.contrato_fornecedor, evento=self.evento,
                              numero_bm=number, parcela_paga=1, valor_pago=Decimal('300.00'),
                              data_pagamento=day, status_coordenador='aprovado')
            for number, day in ((101, today + timedelta(days=1)), (102, today))
        ]

        self.client.force_login(self.financeiro)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        waiting = next(group for group in response.context['financial_home_lists'] if group['key'] == 'diretoria')
        self.assertEqual([row['id'] for row in waiting['rows']], [earlier.pk, later.pk])

    def test_home_financeiro_exibe_evento_com_pagamento_aprovado_sem_nf_quando_so_lider_aprovou(self):
        evento_lider = self.create_event(
            contrato=self.contrato_fornecedor,
            empresa_terceira=self.fornecedor,
            data_prevista=timezone.localdate(),
            realizado=True,
        )
        BM.objects.create(
            contrato=self.contrato_fornecedor,
            evento=evento_lider,
            numero_bm=2,
            parcela_paga=1,
            valor_pago=Decimal("500.00"),
            data_pagamento=timezone.localdate(),
            status_coordenador="aprovado",
            status_gerente="pendente",
            data_aprovacao_coordenador=timezone.now(),
            aprovacao_pagamento="aprovado",
            data_aprovacao_diretor=timezone.now(),
        )

        self.client.force_login(self.financeiro)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        authorized = next(group for group in response.context['financial_home_lists'] if group['key'] == 'autorizados')
        self.assertIn(evento_lider, [row['origin'] for row in authorized['rows']])

    def test_home_financeiro_nao_exibe_evento_que_ja_tem_nf(self):
        NF.objects.create(
            contrato=self.contrato_fornecedor,
            evento=self.evento,
            bm=self.bm_aprovado,
            valor_pago=Decimal("1200.00"),
            parcela_paga=1,
            data_pagamento=timezone.localdate(),
        )

        self.client.force_login(self.financeiro)
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        authorized = next(group for group in response.context['financial_home_lists'] if group['key'] == 'autorizados')
        self.assertNotIn(self.evento, [row['origin'] for row in authorized['rows']])

    def test_lista_contratos_financeiro_ve_todos_os_contratos(self):
        self.client.force_login(self.financeiro)

        response = self.client.get(reverse("lista_contratos"))

        self.assertEqual(response.status_code, 200)
        contratos = list(response.context["page_obj"].object_list)
        self.assertCountEqual(
            [contrato.id for contrato in contratos],
            [self.contrato_cliente.id, self.contrato_cliente_outro.id],
        )

    def test_contrato_cliente_detalhe_financeiro_exibe_resumo_e_form_nf(self):
        self.client.force_login(self.financeiro)

        response = self.client.get(reverse("contrato_cliente_detalhe", args=[self.contrato_cliente.id]))

        self.assertEqual(response.status_code, 200)
        self.assertIn("form_nf", response.context)
        self.assertContains(response, "Resumo Financeiro")
        self.assertContains(response, self.contrato_cliente.cod_projeto)

    def test_financeiro_cadastra_nf_cliente(self):
        self.client.force_login(self.financeiro)

        response = self.client.post(
            reverse("cadastrar_nf_cliente", args=[self.contrato_cliente.id]),
            {
                "valor_pago": "1.234,56",
                "parcela_paga": 1,
                "data_emissao": "2026-04-10",
                "data_pagamento": "2026-04-20",
                "observacao": "NF cliente financeiro",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        nf = NFCliente.objects.get()
        self.assertEqual(nf.contrato, self.contrato_cliente)
        self.assertEqual(nf.inserido_por, self.financeiro)
        self.assertEqual(nf.valor_pago, Decimal("1234.56"))

    def test_financeiro_edita_nf_cliente(self):
        nf = NFCliente.objects.create(
            contrato=self.contrato_cliente,
            valor_pago=Decimal("1000.00"),
            parcela_paga=1,
            data_emissao=date(2026, 4, 10),
            data_pagamento=date(2026, 4, 20),
            inserido_por=self.financeiro,
        )
        self.client.force_login(self.financeiro)

        response = self.client.post(
            reverse("editar_nf_cliente", args=[nf.id]),
            {
                f"edit_{nf.id}-valor_pago": "2.000,00",
                f"edit_{nf.id}-parcela_paga": 2,
                f"edit_{nf.id}-data_emissao": "2026-04-11",
                f"edit_{nf.id}-data_pagamento": "2026-04-21",
                f"edit_{nf.id}-observacao": "NF cliente editada",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        nf.refresh_from_db()
        self.assertEqual(nf.valor_pago, Decimal("2000.00"))
        self.assertEqual(nf.parcela_paga, 2)

    def test_financeiro_exclui_nf_cliente(self):
        nf = NFCliente.objects.create(
            contrato=self.contrato_cliente,
            valor_pago=Decimal("900.00"),
            parcela_paga=1,
            data_emissao=date(2026, 4, 10),
            data_pagamento=date(2026, 4, 20),
            inserido_por=self.financeiro,
        )
        self.client.force_login(self.financeiro)

        response = self.client.post(reverse("excluir_nf_cliente", args=[nf.id]), follow=False)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(NFCliente.objects.filter(id=nf.id).exists())

    def test_contrato_fornecedor_detalhe_financeiro_exibe_grafico(self):
        self.client.force_login(self.financeiro)

        response = self.client.get(reverse("contrato_fornecedor_detalhe", args=[self.contrato_fornecedor.id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Gráfico de Pagamentos")
        self.assertIn("plot_div", response.context)

    def test_financeiro_pode_acessar_detalhes_entrega(self):
        self.client.force_login(self.financeiro)

        response = self.client.get(reverse("detalhes_entrega", args=[self.evento.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["evento"], self.evento)

    def test_financeiro_cadastra_nf_evento_e_notifica_suprimento_e_coordenador(self):
        self.client.force_login(self.financeiro)

        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            response = self.client.post(
                reverse("cadastrar_nf", args=[self.evento.id]),
                {
                    "bm": self.bm_aprovado.pk,
                    "valor_pago": "1.200,00",
                    "valor_pago_liquido": "1.200,00",
                    "parcela_paga": 1,
                    "data_pagamento": "2026-04-20",
                    "observacao": "NF do evento",
                    "financeiro_autorizou": "on",
                    "nf_dentro_prazo": "on",
                },
                follow=False,
            )
            self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(len(callbacks), 1)

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {"success": True})
        nf = NF.objects.get()
        self.assertEqual(nf.contrato, self.contrato_fornecedor)
        self.assertEqual(nf.evento, self.evento)
        self.assertEqual(nf.valor_pago, Decimal("1200.00"))
        self.evento.refresh_from_db()
        self.assertEqual(self.evento.valor_pago, Decimal("1200.00"))
        self.assertEqual(self.evento.data_pagamento, date(2026, 4, 20))
        self.assertEqual(self.evento.justificativa, "NF do evento")
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, [self.suprimento.email])
        self.assertEqual(mail.outbox[1].to, [self.coordenador.email])

    def test_popup_cadastrar_nf_exibe_campo_valor_pago_com_classe_money(self):
        self.client.force_login(self.financeiro)

        response = self.client.get(reverse("cadastrar_nf", args=[self.evento.id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="form-control money"')

    def test_financeiro_edita_nf_evento(self):
        nf = NF.objects.create(
            contrato=self.contrato_fornecedor,
            evento=self.evento,
            bm=self.bm_aprovado,
            valor_pago=Decimal("1100.00"),
            parcela_paga=1,
            data_pagamento=date(2026, 4, 20),
        )
        self.client.force_login(self.financeiro)

        response = self.client.post(
            reverse("editar_nf", args=[nf.id]),
            {
                "bm": self.bm_aprovado.pk,
                "valor_pago": "1.350,00",
                "parcela_paga": 2,
                "data_pagamento": "2026-04-25",
                "observacao": "NF ajustada",
                "financeiro_autorizou": "on",
                "nf_dentro_prazo": "on",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {"success": True})
        nf.refresh_from_db()
        self.assertEqual(nf.valor_pago, Decimal("1350.00"))
        self.assertEqual(nf.parcela_paga, 2)
        self.evento.refresh_from_db()
        self.assertEqual(self.evento.valor_pago, Decimal("1350.00"))
        self.assertEqual(self.evento.data_pagamento, date(2026, 4, 25))
        self.assertEqual(self.evento.justificativa, "NF ajustada")

    def test_financeiro_deleta_nf_evento_e_retorna_para_detalhes_entrega(self):
        nf = NF.objects.create(
            contrato=self.contrato_fornecedor,
            evento=self.evento,
            bm=self.bm_aprovado,
            valor_pago=Decimal("1100.00"),
            parcela_paga=1,
            data_pagamento=date(2026, 4, 20),
        )
        self.client.force_login(self.financeiro)

        response = self.client.post(reverse("deletar_nf", args=[nf.id]), follow=False)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("detalhes_entrega", args=[self.evento.id]))
        self.assertFalse(NF.objects.filter(id=nf.id).exists())

    def test_previsao_pagamentos_financeiro_ve_escopo_global(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.financeiro)

        response = self.client.get(
            reverse("previsao_pagamentos"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_previsto"], Decimal("2300.00"))
        self.assertEqual(response.context["total_pago"], Decimal("2730.00"))
        pagamentos = list(response.context["pagamentos"])
        self.assertEqual(len(pagamentos), 4)
        self.assertCountEqual(
            [item["projeto"] for item in pagamentos],
            ["PRJ-FIN-001", "PRJ-FIN-001", "PRJ-FIN-002", "PRJ-FIN-002"],
        )

    def test_exportar_previsao_pagamentos_financeiro_inclui_todos_os_projetos(self):
        self.seed_legacy_origin_payments()
        self.client.force_login(self.financeiro)

        response = self.client.get(
            reverse("exportar_previsao_pagamentos_excel"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        worksheet = workbook.active
        exported_values = " ".join(str(cell) for row in worksheet.iter_rows(values_only=True) for cell in row if cell)
        self.assertIn("PRJ-FIN-001", exported_values)
        self.assertIn("PRJ-FIN-002", exported_values)

    def test_download_bms_aprovados_financeiro_inclui_bms_de_todos_os_projetos(self):
        BM.objects.create(
            contrato=self.contrato_fornecedor_outro,
            evento=self.evento_outro,
            numero_bm=2,
            parcela_paga=1,
            valor_pago=Decimal("700.00"),
            data_pagamento=timezone.localdate(),
            status_coordenador="aprovado",
            status_gerente="aprovado",
            data_aprovacao_coordenador=timezone.now(),
            data_aprovacao_gerente=timezone.now(),
            arquivo_bm=SimpleUploadedFile("bm_fin_outro.pdf", b'%PDF-1.4\nconteudo outro', content_type="application/pdf"),
        )
        self.bm_aprovado.arquivo_bm = SimpleUploadedFile(
            "bm_fin_visivel.pdf",
            b'%PDF-1.4\nconteudo principal',
            content_type="application/pdf",
        )
        self.bm_aprovado.save(update_fields=["arquivo_bm"])
        self.bm_aprovado.status_gerente = "aprovado"
        self.bm_aprovado.data_aprovacao_gerente = timezone.now()
        self.bm_aprovado.save(update_fields=["status_gerente", "data_aprovacao_gerente"])
        self.client.force_login(self.financeiro)

        response = self.client.get(
            reverse("download_bms_aprovados"),
            {
                "data_inicial": timezone.localdate().strftime("%Y-%m-%d"),
                "data_limite": timezone.localdate().strftime("%Y-%m-%d"),
            },
        )

        self.assertEqual(response.status_code, 200)
        zip_buffer = BytesIO(response.content)
        with zipfile.ZipFile(zip_buffer) as zip_file:
            names = zip_file.namelist()
            self.assertEqual(len(names), 2)
            self.assertTrue(any(name.startswith("PRJ-FIN-001_BM1_") for name in names))
            self.assertTrue(any(name.startswith("PRJ-FIN-002_BM2_") for name in names))

    def test_ranking_fornecedores_financeiro_ve_todos_os_fornecedores_ativos(self):
        self.client.force_login(self.financeiro)

        response = self.client.get(reverse("ranking_fornecedores"))

        self.assertEqual(response.status_code, 200)
        fornecedores = list(response.context["dados"])
        self.assertEqual(len(fornecedores), 2)
        self.assertContains(response, self.fornecedor.nome)
        self.assertContains(response, self.fornecedor_outro.nome)


class SolicitarOSViewTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.lider = self.create_user("lideros", "lider_contrato")
        self.gerente_lider = self.create_user("glos", "gerente_lider")
        self.gerente_contrato = self.create_user("gcos", "gerente_contrato")
        self.diretoria = self.create_user("diros", "diretoria")
        self.coordenador = self.create_user("coordos", "coordenador")
        self.suprimento = self.create_user("suprios", "suprimento")
        self.coordenador.centros.add(self.centro)
        self.gerente_lider.centros.add(self.centro)
        self.contrato_base = self.create_contract(
            codigo="PRJ-OS",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-OS-001",
        )
        self.os_cadastrada = self.create_os(
            contrato=self.contrato_terceiro,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            titulo="OS Base Cadastrada",
        )

    def test_solicitar_os_com_contrato_bloqueia_usuario_sem_permissao(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("solicitar_os_com_contrato"), follow=True)

        self.assertRedirects(response, reverse("home"))
        self.assertEqual(SolicitacaoOrdemServico.objects.count(), 0)

    def test_suprimento_nao_pode_solicitar_os_a_partir_do_contrato_guarda_chuva(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("solicitar_os", args=[self.contrato_terceiro.pk]), follow=True)

        self.assertRedirects(response, reverse("home"))
        self.assertEqual(SolicitacaoOrdemServico.objects.count(), 0)
        self.assertEqual(OS.objects.count(), 1)

    def test_suprimento_pode_cadastrar_os_direta_no_contrato_guarda_chuva(self):
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_os_contrato_" "guarda_chuva", args=[self.contrato_terceiro.pk]),
            {
                "titulo": "Nova OS do suprimento",
                "descricao": "OS cadastrada diretamente pelo suprimento",
                "valor": "2.345,67",
                "prazo_execucao": "2026-05-02",
            },
            follow=False,
        )

        os_cadastrada = OS.objects.get(titulo="Nova OS do suprimento")
        self.assertRedirects(
            response,
            reverse("detalhes_os", kwargs={"pk": os_cadastrada.pk}),
            fetch_redirect_response=False,
        )
        self.assertEqual(os_cadastrada.contrato, self.contrato_terceiro)
        self.assertIsNone(os_cadastrada.solicitacao)
        self.assertEqual(os_cadastrada.cod_projeto, self.contrato_base)
        self.assertEqual(os_cadastrada.coordenador, self.contrato_base.coordenador)
        self.assertEqual(os_cadastrada.lider_contrato, self.contrato_base.lider_contrato)
        self.assertEqual(os_cadastrada.status, "em_execucao")
        self.assertEqual(os_cadastrada.valor, Decimal("2345.67"))

    def test_suprimento_pode_editar_os_cadastrada(self):
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("editar_os_cadastrada", kwargs={"pk": self.os_cadastrada.pk}),
            {
                "contrato": self.contrato_terceiro.pk,
                "cod_projeto": self.contrato_base.pk,
                "coordenador": self.coordenador.pk,
                "lider_contrato": self.lider.pk,
                "titulo": "OS Editada",
                "descricao": "Descricao atualizada",
                "valor": "4.567,89",
                "data_prevista_pagamento": "2026-05-05",
                "prazo_execucao": "2026-05-10",
                "status": "paralizada",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_os", kwargs={"pk": self.os_cadastrada.pk}),
            fetch_redirect_response=False,
        )
        self.os_cadastrada.refresh_from_db()
        self.assertEqual(self.os_cadastrada.titulo, "OS Editada")
        self.assertEqual(self.os_cadastrada.descricao, "Descricao atualizada")
        self.assertEqual(self.os_cadastrada.valor, Decimal("4567.89"))
        self.assertEqual(self.os_cadastrada.status, "paralizada")

    def test_suprimento_pode_duplicar_os_cadastrada(self):
        self.client.force_login(self.suprimento)
        self.os_cadastrada.realizado = True
        self.os_cadastrada.avaliacao = "Aprovado"
        self.os_cadastrada.valor_pago = Decimal("100.00")
        self.os_cadastrada.save()

        response = self.client.post(
            reverse("duplicar_os_cadastrada", kwargs={"pk": self.os_cadastrada.pk}),
            follow=False,
        )

        self.assertEqual(OS.objects.count(), 2)
        nova_os = OS.objects.exclude(pk=self.os_cadastrada.pk).get()
        self.assertRedirects(
            response,
            reverse("editar_os_cadastrada", kwargs={"pk": nova_os.pk}),
            fetch_redirect_response=False,
        )
        self.assertEqual(nova_os.contrato, self.os_cadastrada.contrato)
        self.assertEqual(nova_os.cod_projeto, self.os_cadastrada.cod_projeto)
        self.assertEqual(nova_os.coordenador, self.os_cadastrada.coordenador)
        self.assertEqual(nova_os.lider_contrato, self.os_cadastrada.lider_contrato)
        self.assertEqual(nova_os.descricao, self.os_cadastrada.descricao)
        self.assertEqual(nova_os.valor, self.os_cadastrada.valor)
        self.assertEqual(nova_os.data_prevista_pagamento, self.os_cadastrada.data_prevista_pagamento)
        self.assertEqual(nova_os.prazo_execucao, self.os_cadastrada.prazo_execucao)
        self.assertEqual(nova_os.status, "em_execucao")
        self.assertIsNone(nova_os.solicitacao)
        self.assertEqual(nova_os.titulo, "OS Base Cadastrada - Copia")
        self.assertFalse(nova_os.realizado)
        self.assertIsNone(nova_os.avaliacao)
        self.assertIsNone(nova_os.valor_pago)

    def test_duplicar_os_cadastrada_via_get_nao_cria_novo_registro(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("duplicar_os_cadastrada", kwargs={"pk": self.os_cadastrada.pk}),
            follow=False,
        )

        self.assertEqual(OS.objects.count(), 1)
        self.assertRedirects(
            response,
            reverse("detalhes_os", kwargs={"pk": self.os_cadastrada.pk}),
            fetch_redirect_response=False,
        )

    def test_usuario_sem_permissao_nao_pode_duplicar_os_cadastrada(self):
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("duplicar_os_cadastrada", kwargs={"pk": self.os_cadastrada.pk}),
            follow=False,
        )

        self.assertEqual(OS.objects.count(), 1)
        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)

    def test_contrato_guarda_chuva_nao_mantem_lider_ou_coordenador_no_contrato(self):
        contrato = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-OS-SEM-RESP",
        )

        contrato.refresh_from_db()

        self.assertIsNone(contrato.coordenador)
        self.assertIsNone(contrato.lider_contrato)
        self.assertEqual(contrato.referencia_coordenador, self.coordenador)
        self.assertEqual(contrato.referencia_lider_contrato, self.lider)

    def test_lider_contrato_pode_criar_solicitacao_os_com_contrato(self):
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("solicitar_os_com_contrato"),
            {
                "contrato": self.contrato_terceiro.pk,
                "cod_projeto": self.contrato_base.pk,
                "titulo": "Nova OS do líder",
                "descricao": "Precisa executar o serviço",
                "valor_previsto": "R$ 1.234,56",
                "prazo_execucao": "2026-04-30",
                "coordenador": self.coordenador.pk,
            },
            follow=False,
        )

        os_request = SolicitacaoOrdemServico.objects.get()
        self.assertRedirects(response, reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}), fetch_redirect_response=False)
        self.assertEqual(os_request.solicitante, self.lider)
        self.assertEqual(os_request.lider_contrato, self.lider)
        self.assertEqual(os_request.status, "pendente_gerente")
        self.assertEqual(os_request.contrato, self.contrato_terceiro)
        self.assertEqual(os_request.coordenador, self.coordenador)
        self.assertEqual(os_request.valor_previsto, Decimal("1234.56"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(set(mail.outbox[0].to), {self.gerente_contrato.email})
        self.assertNotIn(self.diretoria.email, mail.outbox[0].to)

    def test_solicitar_os_com_contrato_ignora_reenvio_com_mesmo_token(self):
        self.client.force_login(self.lider)
        response = self.client.get(reverse("solicitar_os_com_contrato"))
        token = response.context["submission_token"]
        data = {
            "submission_token": token,
            "contrato": self.contrato_terceiro.pk,
            "cod_projeto": self.contrato_base.pk,
            "titulo": "OS com duplo clique",
            "descricao": "Precisa executar o servico",
            "valor_previsto": "R$ 1.234,56",
            "prazo_execucao": "2026-04-30",
            "coordenador": self.coordenador.pk,
        }

        first_response = self.client.post(reverse("solicitar_os_com_contrato"), data, follow=False)
        second_response = self.client.post(reverse("solicitar_os_com_contrato"), data, follow=False)

        os_request = SolicitacaoOrdemServico.objects.get(titulo="OS com duplo clique")
        self.assertRedirects(first_response, reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}), fetch_redirect_response=False)
        self.assertRedirects(second_response, reverse("home"), fetch_redirect_response=False)
        self.assertEqual(SolicitacaoOrdemServico.objects.filter(titulo="OS com duplo clique").count(), 1)

    def test_gerente_contrato_pode_criar_solicitacao_os_com_contrato(self):
        projeto_da_gerencia = self.create_contract(
            codigo="PRJ-OS-GC",
            coordenador=self.coordenador,
            lider_contrato=self.gerente_contrato,
        )
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("solicitar_os_com_contrato"),
            {
                "contrato": self.contrato_terceiro.pk,
                "cod_projeto": projeto_da_gerencia.pk,
                "titulo": "Nova OS da gerência",
                "descricao": "Fluxo criado pela gerência",
                "valor_previsto": "R$ 2.000,00",
                "prazo_execucao": "2026-05-05",
                "coordenador": self.coordenador.pk,
            },
            follow=False,
        )

        os_request = SolicitacaoOrdemServico.objects.get(titulo="Nova OS da gerência")
        self.assertRedirects(response, reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}), fetch_redirect_response=False)
        self.assertEqual(os_request.solicitante, self.gerente_contrato)
        self.assertEqual(os_request.lider_contrato, self.gerente_contrato)
        self.assertEqual(os_request.cod_projeto, projeto_da_gerencia)
        self.assertEqual(os_request.valor_previsto, Decimal("2000.00"))

    def test_gerente_lider_pode_criar_solicitacao_os_com_contrato_do_mesmo_centro(self):
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("solicitar_os_com_contrato"),
            {
                "contrato": self.contrato_terceiro.pk,
                "cod_projeto": self.contrato_base.pk,
                "titulo": "Nova OS do gerente líder",
                "descricao": "Fluxo criado pelo gerente líder",
                "valor_previsto": "R$ 1.800,00",
                "prazo_execucao": "2026-05-08",
                "coordenador": self.coordenador.pk,
            },
            follow=False,
        )

        os_request = SolicitacaoOrdemServico.objects.get(titulo="Nova OS do gerente líder")
        self.assertRedirects(response, reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}), fetch_redirect_response=False)
        self.assertEqual(os_request.solicitante, self.gerente_lider)
        self.assertEqual(os_request.lider_contrato, self.lider)
        self.assertEqual(os_request.cod_projeto, self.contrato_base)
        self.assertEqual(os_request.valor_previsto, Decimal("1800.00"))

    def test_lider_contrato_ve_todos_os_proprios_projetos_no_campo_cod_projeto_com_contrato_fixo(self):
        projeto_sem_contrato_guarda_chuva = self.create_contract(
            codigo="PRJ-OS-LIDER-FIXO",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        outro_lider = self.create_user("outroliderfixo", "lider_contrato")
        projeto_outro_lider = self.create_contract(
            codigo="PRJ-OS-FORA-FIXO",
            coordenador=self.coordenador,
            lider_contrato=outro_lider,
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("solicitar_os", args=[self.contrato_terceiro.pk]))

        self.assertEqual(response.status_code, 200)
        projetos = list(response.context["form"].fields["cod_projeto"].queryset.order_by("pk"))
        self.assertIn(self.contrato_base, projetos)
        self.assertIn(projeto_sem_contrato_guarda_chuva, projetos)
        self.assertNotIn(projeto_outro_lider, projetos)

    def test_lider_contrato_com_contrato_fixo_nao_herda_projeto_base_de_outro_lider(self):
        outro_lider = self.create_user("outroliderbasefixa", "lider_contrato")
        projeto_base_outro_lider = self.create_contract(
            codigo="PRJ-BASE-FORA",
            coordenador=self.coordenador,
            lider_contrato=outro_lider,
        )
        contrato_fixo = self.create_supplier_contract(
            cod_projeto=projeto_base_outro_lider,
            coordenador=self.coordenador,
            lider_contrato=outro_lider,
            guarda_chuva=True,
            num_contrato="CT-OS-BASE-FORA",
        )
        projeto_do_lider = self.create_contract(
            codigo="PRJ-LIDER-VALIDO",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("solicitar_os", args=[contrato_fixo.pk]))

        self.assertEqual(response.status_code, 200)
        projetos = list(response.context["form"].fields["cod_projeto"].queryset.order_by("pk"))
        self.assertIn(self.contrato_base, projetos)
        self.assertIn(projeto_do_lider, projetos)
        self.assertNotIn(projeto_base_outro_lider, projetos)

    def test_lider_contrato_ve_todos_os_proprios_projetos_no_campo_cod_projeto(self):
        projeto_sem_contrato_guarda_chuva = self.create_contract(
            codigo="PRJ-OS-LIDER-EXTRA",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        outro_lider = self.create_user("outrolideros", "lider_contrato")
        projeto_outro_lider = self.create_contract(
            codigo="PRJ-OS-FORA",
            coordenador=self.coordenador,
            lider_contrato=outro_lider,
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("solicitar_os_com_contrato"))

        self.assertEqual(response.status_code, 200)
        projetos = list(response.context["form"].fields["cod_projeto"].queryset.order_by("pk"))
        self.assertIn(self.contrato_base, projetos)
        self.assertIn(projeto_sem_contrato_guarda_chuva, projetos)
        self.assertNotIn(projeto_outro_lider, projetos)

    def test_lider_contrato_ve_contratos_guarda_chuva_e_todos_os_proprios_projetos_sem_contrato_fixo(self):
        projeto_sem_contrato_guarda_chuva = self.create_contract(
            codigo="PRJ-OS-LIDER-LISTA",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        outro_lider = self.create_user("outroliderlista", "lider_contrato")
        projeto_outro_lider = self.create_contract(
            codigo="PRJ-OS-LISTA-FORA",
            coordenador=self.coordenador,
            lider_contrato=outro_lider,
        )
        contrato_outro_lider = self.create_supplier_contract(
            cod_projeto=projeto_outro_lider,
            coordenador=self.coordenador,
            lider_contrato=outro_lider,
            guarda_chuva=True,
            num_contrato="CT-OS-FORA-LISTA",
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("solicitar_os_com_contrato"))

        self.assertEqual(response.status_code, 200)
        contratos = list(response.context["form"].fields["contrato"].queryset.order_by("pk"))
        projetos = list(response.context["form"].fields["cod_projeto"].queryset.order_by("pk"))
        self.assertIn(self.contrato_terceiro, contratos)
        self.assertIn(contrato_outro_lider, contratos)
        self.assertIn(self.contrato_base, projetos)
        self.assertIn(projeto_sem_contrato_guarda_chuva, projetos)
        self.assertNotIn(projeto_outro_lider, projetos)

    def test_gerente_lider_ve_apenas_contratos_do_mesmo_centro_no_form(self):
        outro_centro = self.create_center("CT2", "Centro 2")
        outro_coord = self.create_user("coordfora", "coordenador")
        outro_coord.centros.add(outro_centro)
        outro_base = self.create_contract(codigo="PRJ-FORA", coordenador=outro_coord, lider_contrato=self.lider)
        self.create_supplier_contract(
            cod_projeto=outro_base,
            coordenador=outro_coord,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-OS-002",
        )

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("solicitar_os_com_contrato"))

        self.assertEqual(response.status_code, 200)
        contratos = list(response.context["form"].fields["contrato"].queryset)
        self.assertEqual(contratos, [self.contrato_terceiro])
        self.assertNotIn("coordenador", response.context["form"].fields)

    def test_gerente_lider_ve_codigo_projeto_quando_coordenador_adicional_compartilha_centro(self):
        centro_fora = self.create_center("CT3", "Centro 3")
        coordenador_principal = self.create_user("coordprincipalos", "coordenador")
        coordenador_principal.centros.add(centro_fora)
        coordenador_adicional = self.create_user("coordadicionalos", "coordenador")
        coordenador_adicional.centros.add(self.centro)
        contrato_base = self.create_contract(
            codigo="PRJ-ADICIONAL",
            coordenador=coordenador_principal,
            lider_contrato=self.lider,
        )
        contrato_base.coordenadores.add(coordenador_adicional)
        contrato_terceiro = self.create_supplier_contract(
            cod_projeto=contrato_base,
            coordenador=coordenador_principal,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-OS-003",
        )
        contrato_terceiro.coordenadores.add(coordenador_adicional)

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("solicitar_os_com_contrato"))

        self.assertEqual(response.status_code, 200)
        projetos = list(response.context["form"].fields["cod_projeto"].queryset.order_by("pk"))
        self.assertIn(contrato_base, projetos)

    def test_gerente_lider_ve_todos_os_projetos_dos_coordenadores_do_mesmo_centro(self):
        projeto_mesmo_centro_sem_contrato = self.create_contract(
            codigo="PRJ-CENTRO",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("solicitar_os_com_contrato"))

        self.assertEqual(response.status_code, 200)
        projetos = list(response.context["form"].fields["cod_projeto"].queryset.order_by("pk"))
        self.assertIn(self.contrato_base, projetos)
        self.assertIn(projeto_mesmo_centro_sem_contrato, projetos)


class CenterScopedViewTests(BaseUserTestCase):
    def setUp(self):
        self.centro_compartilhado = self.create_center()
        self.centro_outro = self.create_center("CT2", "Centro 2")
        self.gerente_lider = self.create_user("glscope", "gerente_lider")
        self.lider = self.create_user("liderscope", "lider_contrato")
        self.gerente_lider.centros.add(self.centro_compartilhado)
        self.coord_ok = self.create_user("coordok", "coordenador")
        self.coord_ok.centros.add(self.centro_compartilhado)
        self.coord_fora = self.create_user("coordfora2", "coordenador")
        self.coord_fora.centros.add(self.centro_outro)

        self.base_ok = self.create_contract(codigo="PRJ-OK", coordenador=self.coord_ok, lider_contrato=self.lider)
        self.base_fora = self.create_contract(codigo="PRJ-FORA2", coordenador=self.coord_fora, lider_contrato=self.lider)
        self.ct_ok = self.create_supplier_contract(
            cod_projeto=self.base_ok,
            coordenador=self.coord_ok,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-SCOPE-1",
        )
        self.ct_fora = self.create_supplier_contract(
            cod_projeto=self.base_fora,
            coordenador=self.coord_fora,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-SCOPE-2",
        )
        self.solic_ok = SolicitacaoProspeccao.objects.create(
            contrato=self.base_ok,
            coordenador=self.coord_ok,
            lider_contrato=self.lider,
            descricao="Solicitação visível",
            status="Solicitação de prospecção",
        )
        self.solic_fora = SolicitacaoProspeccao.objects.create(
            contrato=self.base_fora,
            coordenador=self.coord_fora,
            lider_contrato=self.lider,
            descricao="Solicitação oculta",
            status="Solicitação de prospecção",
        )
        self.os_visivel = self.create_os(
            contrato=self.ct_ok,
            coordenador=self.coord_ok,
            lider_contrato=self.lider,
            titulo="OS visível",
        )
        self.os_oculta = self.create_os(
            contrato=self.ct_fora,
            coordenador=self.coord_fora,
            lider_contrato=self.lider,
            titulo="OS oculta",
        )
        self.os_request_visivel = self.create_os_request(
            contrato=self.ct_ok,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coord_ok,
            titulo="Solicitação OS visível",
        )
        self.os_request_oculta = self.create_os_request(
            contrato=self.ct_fora,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coord_fora,
            titulo="Solicitação OS oculta",
        )

    def test_lista_solicitacoes_do_gerente_lider_filtra_por_centro(self):
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        lista_ids = {item["solicitacao"].pk for item in response.context["lista_solicitacoes"]}
        os_ids = {item.pk for item in response.context["ordens_servico_page"].object_list}
        self.assertIn(self.solic_ok.pk, lista_ids)
        self.assertNotIn(self.solic_fora.pk, lista_ids)
        self.assertIn(self.os_visivel.pk, os_ids)
        self.assertNotIn(self.os_oculta.pk, os_ids)

    def test_lista_solicitacoes_do_gerente_lider_inclui_contratacao_em_que_e_lider(self):
        solicitacao_como_lider = SolicitacaoContrato.objects.create(
            contrato=self.base_fora,
            coordenador=self.coord_fora,
            lider_contrato=self.gerente_lider,
            descricao="Contratação liderada pelo gerente lider",
            status="Solicitação de contratação",
        )
        solicitacao_sem_coordenador = SolicitacaoContrato.objects.create(
            contrato=self.base_fora,
            coordenador=None,
            lider_contrato=self.gerente_lider,
            descricao="Contratação sem coordenador liderada pelo gerente lider",
            status="Solicitação de contratação",
        )
        os_como_lider = self.create_os_request(
            contrato=self.ct_fora,
            solicitante=self.gerente_lider,
            lider_contrato=self.gerente_lider,
            coordenador=self.coord_fora,
            titulo="OS liderada pelo gerente lider",
        )

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        lista_ids = {item["solicitacao"].pk for item in response.context["lista_solicitacoes"]}
        os_ids = {item.pk for item in response.context["ordens_servico_page"].object_list}
        self.assertIn(solicitacao_como_lider.pk, lista_ids)
        self.assertIn(solicitacao_sem_coordenador.pk, lista_ids)
        self.assertIn(os_como_lider.pk, os_ids)

    def test_detalhes_solicitacao_bloqueia_gerente_lider_fora_do_centro(self):
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("detalhes_solicitacao", args=[self.solic_fora.pk]), follow=True)

        self.assertRedirects(response, reverse("home"))

    def test_detalhe_os_bloqueia_gerente_lider_fora_do_centro(self):
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("detalhe_ordem_servico", args=[self.os_request_oculta.pk]), follow=True)

        self.assertRedirects(response, reverse("lista_solicitacoes"))

    def test_detalhes_solicitacao_contrato_bloqueia_gerente_lider_fora_do_centro(self):
        solicitacao_contrato_fora = SolicitacaoContrato.objects.create(
            contrato=self.base_fora,
            coordenador=self.coord_fora,
            lider_contrato=self.lider,
            descricao="Contratação fora do centro",
            status="Solicitação de contratação",
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", args=[solicitacao_contrato_fora.pk]),
            follow=True,
        )

        self.assertRedirects(response, reverse("home"))

    def test_detalhes_solicitacao_contrato_permite_gerente_lider_quando_e_lider(self):
        solicitacao_contrato_liderada = SolicitacaoContrato.objects.create(
            contrato=self.base_fora,
            coordenador=self.coord_fora,
            lider_contrato=self.gerente_lider,
            descricao="Contratação fora do centro liderada",
            status="Solicitação de contratação",
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", args=[solicitacao_contrato_liderada.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Contratação fora do centro liderada")

    def test_detalhes_aditivo_bloqueia_gerente_lider_fora_do_centro(self):
        aditivo_fora = AditivoContratoTerceiro.objects.create(
            contrato=self.ct_fora,
            solicitado_por=self.lider,
            motivo="Aditivo fora do centro",
            valor_total_anterior=Decimal("1000.00"),
            novo_valor_total=Decimal("1500.00"),
            data_fim_anterior=date(2026, 5, 31),
            nova_data_fim=date(2026, 6, 30),
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(
            reverse("detalhes_aditivo_contrato", args=[aditivo_fora.pk]),
            follow=True,
        )

        self.assertRedirects(response, reverse("home"))

    def test_detalhe_os_bloqueia_coordenador_que_nao_e_solicitante(self):
        self.client.force_login(self.coord_ok)

        response = self.client.get(
            reverse("detalhe_ordem_servico", args=[self.os_request_visivel.pk]),
            follow=True,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"))

    def test_lista_ordens_servico_filtra_por_centro_e_busca_por_titulo(self):
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("lista_ordens_servico"), {"search": "visível"})

        self.assertEqual(response.status_code, 200)
        os_ids = {item.pk for item in response.context["page_obj"].object_list}
        self.assertEqual(os_ids, {self.os_visivel.pk})

    def test_lista_ordens_servico_mostra_faltando_pagamento_para_os_realizada_sem_pagamento(self):
        self.os_visivel.realizado = True
        self.os_visivel.valor_pago = None
        self.os_visivel.data_pagamento = None
        self.os_visivel.save(update_fields=["realizado", "valor_pago", "data_pagamento"])

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("lista_ordens_servico"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Faltando Pagamento")

    def test_lista_ordens_servico_mostra_em_atraso_quando_prazo_expirou_sem_entrega(self):
        self.os_visivel.realizado = False
        self.os_visivel.prazo_execucao = timezone.localdate() - timedelta(days=1)
        self.os_visivel.save(update_fields=["realizado", "prazo_execucao"])

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("lista_ordens_servico"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Em atraso")

    def test_lista_ordens_servico_mostra_em_execucao_quando_esta_dentro_do_prazo_sem_entrega(self):
        self.os_visivel.realizado = False
        self.os_visivel.status = "em_execucao"
        self.os_visivel.prazo_execucao = timezone.localdate() + timedelta(days=1)
        self.os_visivel.save(update_fields=["realizado", "status", "prazo_execucao"])

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("lista_ordens_servico"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Em execução")


class ListaSolicitacoesOSTests(BaseUserTestCase):
    def setUp(self):
        self.gerente_contrato = self.create_user("gclistaos", "gerente_contrato")
        self.diretoria = self.create_user("dirlistaos", "diretoria")
        self.lider = self.create_user("liderlistaos", "lider_contrato")
        self.coordenador = self.create_user("coordlistaos", "coordenador")
        self.contrato_base = self.create_contract(
            codigo="PRJ-LISTA-OS",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-LISTA-OS",
        )
        self.os_pendente = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            titulo="Solicitação OS pendente para gerente",
            status="pendente_gerente",
        )

    def test_lista_solicitacoes_exibe_solicitacao_os_para_gerente_contrato(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        os_ids = {item.pk for item in response.context["ordens_servico_page"].object_list}
        self.assertIn(self.os_pendente.pk, os_ids)
        self.assertContains(response, "Solicitação OS pendente para gerente")

    def test_lista_solicitacoes_exibe_aprovacao_de_os_para_diretoria_quando_gerente_ausente(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        self.client.force_login(self.diretoria)

        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        os_ids = {item.pk for item in response.context["ordens_servico_page"].object_list}
        self.assertIn(self.os_pendente.pk, os_ids)
        self.assertContains(response, reverse("aprovar_os_diretoria", args=[self.os_pendente.pk, "aprovar"]))
        self.assertContains(response, "Aprovar Solicitação")

    def test_aprovacao_os_na_lista_retorna_a_mesma_pagina(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        self.client.force_login(self.diretoria)
        lista_url = reverse("lista_solicitacoes") + "?page_os=1"

        page = self.client.get(lista_url)
        self.assertContains(page, f"next={reverse('lista_solicitacoes')}%3Fpage_os%3D1")
        response = self.client.post(
            reverse("aprovar_os_diretoria", args=[self.os_pendente.pk, "aprovar"]),
            {"next": lista_url},
        )

        self.assertRedirects(response, lista_url, fetch_redirect_response=False)

    def test_lista_solicitacoes_exibe_aprovacao_de_minuta_os_para_diretoria_quando_gerente_ausente(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        self.os_pendente.status = "pendente_minuta_gerente"
        self.os_pendente.aprovacao_gerente = "aprovado"
        self.os_pendente.aprovacao_diretor = "aprovado"
        self.os_pendente.arquivo_os = SimpleUploadedFile(
            "minuta-os.pdf",
            b'%PDF-1.4\npdf-content',
            content_type="application/pdf",
        )
        self.os_pendente.save(update_fields=["status", "aprovacao_gerente", "aprovacao_diretor", "arquivo_os"])
        self.client.force_login(self.diretoria)

        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        os_ids = {item.pk for item in response.context["ordens_servico_page"].object_list}
        self.assertIn(self.os_pendente.pk, os_ids)
        self.assertContains(response, reverse("aprovar_os_gerente_contrato", args=[self.os_pendente.pk, "aprovar"]))
        self.assertContains(response, "Aprovar Minuta")
        self.assertNotContains(response, "Editar")


class DeliveryRegistrationTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.outro_centro = self.create_center("CT2", "Centro 2")
        self.lider = self.create_user("liderent", "lider_contrato")
        self.gerente_lider = self.create_user("glent", "gerente_lider")
        self.gerente_contrato = self.create_user("gcent", "gerente_contrato")
        self.suprimento = self.create_user("suprent", "suprimento")
        self.financeiro = self.create_user("finent", "financeiro")
        self.coordenador = self.create_user("coordent", "coordenador")
        self.coordenador.centros.add(self.centro)
        self.gerente_lider.centros.add(self.centro)
        self.contrato_base = self.create_contract(
            codigo="PRJ-ENT",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-ENT-1",
        )
        self.evento = self.create_event(contrato=self.contrato_terceiro, data_prevista=date(2026, 4, 18))
        self.os = self.create_os(
            contrato=self.contrato_terceiro,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            prazo_execucao=date(2026, 4, 20),
        )

    def test_registrar_entrega_evento_bloqueia_lider_sem_vinculo(self):
        outro_lider = self.create_user("liderfora", "lider_contrato")
        self.client.force_login(outro_lider)

        response = self.client.get(reverse("registrar_entrega", args=[self.evento.pk]), follow=True)

        self.assertRedirects(response, reverse("home"))

    def test_registrar_entrega_evento_como_suprimento_abre_tela(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("registrar_entrega", args=[self.evento.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["evento"], self.evento)
        self.assertContains(response, 'id="id_valor_pago"')
        self.assertContains(response, 'id="id_data_pagamento"')

    def test_registrar_entrega_evento_sem_campos_de_pagamento_para_gerente_contrato(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(reverse("registrar_entrega", args=[self.evento.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="id_valor_pago"')
        self.assertNotContains(response, 'id="id_data_pagamento"')

    def test_registrar_entrega_redireciona_evento_sem_contrato_para_origem(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação sem contrato vinculado",
            status="Em análise",
        )
        evento = Evento.objects.create(
            prospeccao=solicitacao,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            descricao="Evento sem contrato",
            data_prevista=date(2026, 4, 18),
            valor_previsto=Decimal("500.00"),
        )
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("registrar_entrega", args=[evento.pk]), follow=False)

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao", args=[solicitacao.pk]),
            fetch_redirect_response=False,
        )

    def test_detalhes_entrega_redireciona_evento_de_contratacao_sem_contrato_para_origem(self):
        solicitacao = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Contratação sem contrato vinculado",
            status="Em análise",
        )
        evento = Evento.objects.create(
            solicitacao_contrato=solicitacao,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            descricao="Evento contratação sem contrato",
            data_prevista=date(2026, 4, 18),
            valor_previsto=Decimal("500.00"),
        )
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("detalhes_entrega", args=[evento.pk]), follow=False)

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", args=[solicitacao.pk]),
            fetch_redirect_response=False,
        )

    def test_registrar_entrega_evento_expoe_reprovacao_diretor_no_contexto(self):
        BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("500.00"),
            data_pagamento=date(2026, 4, 22),
            aprovacao_pagamento="reprovado",
            justificativa_reprovacao_diretor="Pagamento bloqueado para revisão.",
        )
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("registrar_entrega", args=[self.evento.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["tem_reprovacao_diretor"])
        self.assertContains(response, "Justificativa Diretor")

    def test_cadastrar_bm_nao_duplica_registro_no_banco(self):
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_bm", args=[self.contrato_terceiro.pk, self.evento.pk]),
            {
                "numero_bm": 10,
                "parcela_paga": 1,
                "valor_pago": "500,00",
                "data_pagamento": "2026-04-22",
                "data_inicial_medicao": "2026-04-01",
                "data_final_medicao": "2026-04-20",
                "observacao": "BM de teste sem duplicidade",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {"success": True})

        bms = BM.objects.filter(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=10,
            parcela_paga=1,
        )
        self.assertEqual(bms.count(), 1)

    def test_cadastrar_bm_notifica_lider_contrato_e_nao_coordenador(self):
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_bm", args=[self.contrato_terceiro.pk, self.evento.pk]),
            {
                "numero_bm": 12,
                "parcela_paga": 1,
                "valor_pago": "500,00",
                "data_pagamento": "2026-04-22",
                "data_inicial_medicao": "2026-04-01",
                "data_final_medicao": "2026-04-20",
                "observacao": "BM com notificacao para lider.",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {"success": True})
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.lider.email, mail.outbox[0].to)
        self.assertNotIn(self.coordenador.email, mail.outbox[0].to)

    def test_financeiro_pode_cadastrar_editar_e_excluir_bm_do_evento(self):
        self.client.force_login(self.financeiro)

        create_response = self.client.post(
            reverse("cadastrar_bm", args=[self.contrato_terceiro.pk, self.evento.pk]),
            {
                "numero_bm": 31,
                "parcela_paga": 1,
                "valor_pago": "500,00",
                "data_pagamento": "2026-04-22",
                "data_inicial_medicao": "2026-04-01",
                "data_final_medicao": "2026-04-20",
                "observacao": "BM financeiro evento",
            },
            follow=False,
        )

        self.assertEqual(create_response.status_code, 200)
        self.assertJSONEqual(create_response.content, {"success": True})
        bm = BM.objects.get(numero_bm=31, contrato=self.contrato_terceiro, evento=self.evento)

        edit_response = self.client.post(
            reverse("editar_bm", args=[bm.id]),
            {
                "numero_bm": 31,
                "parcela_paga": 2,
                "valor_pago": "700,00",
                "data_pagamento": "2026-04-23",
                "data_inicial_medicao": "2026-04-02",
                "data_final_medicao": "2026-04-21",
                "observacao": "BM financeiro evento editado",
            },
            follow=False,
        )

        self.assertEqual(edit_response.status_code, 200)
        self.assertJSONEqual(edit_response.content, {"success": True})
        bm.refresh_from_db()
        self.assertEqual(bm.parcela_paga, 2)
        self.assertEqual(bm.valor_pago, Decimal("700.00"))

        delete_response = self.client.post(reverse("deletar_bm", args=[bm.id]), follow=False)

        self.assertEqual(delete_response.status_code, 302)
        self.assertEqual(delete_response.url, reverse("detalhes_entrega", args=[self.evento.id]))
        self.assertFalse(BM.objects.filter(id=bm.id).exists())

    def test_detalhes_entrega_exibe_nome_de_quem_aprovou_bm(self):
        lider_aprovador = self.lider
        gerente_aprovador = self.gerente_contrato
        diretor_aprovador = self.create_user("diretorbm", "diretoria")
        lider_aprovador.first_name = "Lider"
        lider_aprovador.last_name = "Aprovador"
        lider_aprovador.save(update_fields=["first_name", "last_name"])
        gerente_aprovador.first_name = "Gerente"
        gerente_aprovador.last_name = "Contrato"
        gerente_aprovador.save(update_fields=["first_name", "last_name"])
        diretor_aprovador.first_name = "Diretora"
        diretor_aprovador.last_name = "Financeira"
        diretor_aprovador.save(update_fields=["first_name", "last_name"])

        aprovado_em = timezone.now()
        bm = BM.objects.create(
            contrato=self.contrato_terceiro,
            evento=self.evento,
            numero_bm=41,
            parcela_paga=1,
            valor_pago=Decimal("500.00"),
            data_pagamento=date(2026, 4, 22),
            status_coordenador="aprovado",
            data_aprovacao_coordenador=aprovado_em,
            status_gerente="aprovado",
            data_aprovacao_gerente=aprovado_em + timedelta(seconds=1),
            aprovacao_pagamento="aprovado",
            data_aprovacao_diretor=aprovado_em + timedelta(seconds=2),
        )
        content_type = ContentType.objects.get_for_model(BM)
        for usuario, data_hora in [
            (lider_aprovador, bm.data_aprovacao_coordenador),
            (gerente_aprovador, bm.data_aprovacao_gerente),
            (diretor_aprovador, bm.data_aprovacao_diretor),
        ]:
            RegistroAuditoria.objects.create(
                content_type=content_type,
                object_id=bm.pk,
                acao="atualizado",
                usuario=usuario,
                modelo="BM",
                representacao_objeto=str(bm),
                data_hora=data_hora,
            )

        self.client.force_login(self.financeiro)
        response = self.client.get(reverse("detalhes_entrega", args=[self.evento.id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "por Lider Aprovador")
        self.assertContains(response, "por Gerente Contrato")
        self.assertContains(response, "por Diretora Financeira")

    def test_registrar_entrega_evento_como_gerente_contrato_atualiza_campos(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("registrar_entrega", args=[self.evento.pk]),
            {
                "observacao": "Entrega concluída",
                "caminho_evidencia": "C:/evidencias/entrega.pdf",
                "avaliacao": "Aprovado",
                "data_entrega": "2026-04-21",
                "realizado": "on",
                "valor_pago": "900,00",
                "data_pagamento": "2026-04-22",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}),
            fetch_redirect_response=False,
        )
        self.evento.refresh_from_db()
        self.assertTrue(self.evento.realizado)
        self.assertEqual(self.evento.avaliacao, "Aprovado")
        self.assertEqual(self.evento.data_entrega, date(2026, 4, 21))
        self.assertIsNone(self.evento.valor_pago)
        self.assertIsNone(self.evento.data_pagamento)

    def test_gerente_lider_registra_entrega_quando_e_lider_do_contrato_sem_centro_do_coordenador(self):
        outro_coordenador = self.create_user("coord_ent_gl_lider", "coordenador")
        outro_coordenador.centros.add(self.outro_centro)
        contrato_base = self.create_contract(
            codigo="PRJ-ENT-GL-LIDER",
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
        )
        contrato = self.create_supplier_contract(
            cod_projeto=contrato_base,
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
            num_contrato="CT-ENT-GL-LIDER",
        )
        evento = self.create_event(contrato=contrato, data_prevista=date(2026, 4, 18))
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("registrar_entrega", args=[evento.pk]),
            {
                "observacao": "Entrega registrada pelo gerente líder responsável",
                "caminho_evidencia": "C:/evidencias/gl-lider.pdf",
                "avaliacao": "Aprovado",
                "data_entrega": "2026-04-21",
                "realizado": "on",
                "valor_pago": "900,00",
                "data_pagamento": "2026-04-22",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("contrato_fornecedor_detalhe", kwargs={"pk": contrato.pk}),
            fetch_redirect_response=False,
        )
        evento.refresh_from_db()
        self.assertTrue(evento.realizado)
        self.assertEqual(evento.avaliacao, "Aprovado")
        self.assertEqual(evento.data_entrega, date(2026, 4, 21))
        self.assertIsNone(evento.valor_pago)
        self.assertIsNone(evento.data_pagamento)

    def test_gerente_lider_avalia_evento_quando_e_lider_do_contrato_sem_centro_do_coordenador(self):
        outro_coordenador = self.create_user("coord_av_gl_lider", "coordenador")
        outro_coordenador.centros.add(self.outro_centro)
        contrato_base = self.create_contract(
            codigo="PRJ-AV-GL-LIDER",
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
        )
        contrato = self.create_supplier_contract(
            cod_projeto=contrato_base,
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
            num_contrato="CT-AV-GL-LIDER",
        )
        evento = self.create_event(contrato=contrato, data_prevista=date(2026, 4, 18))
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("avaliar_evento_fornecedor", args=[evento.pk]),
            {
                "nota_gestao": 5,
                "nota_tecnica": 4,
                "nota_entrega": 5,
                "comentario": "Evento aprovado pelo gerente líder responsável.",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("contrato_fornecedor_detalhe", kwargs={"pk": contrato.pk}),
            fetch_redirect_response=False,
        )
        avaliacao = AvaliacaoFornecedor.objects.get(evento=evento)
        self.assertEqual(avaliacao.avaliador, self.gerente_lider)
        self.assertEqual(avaliacao.contrato_terceiro, contrato)

    def test_gerente_lider_ve_botao_de_aprovacao_bm_quando_e_lider_do_contrato_sem_centro_do_coordenador(self):
        outro_coordenador = self.create_user("coord_bm_gl_lider", "coordenador")
        outro_coordenador.centros.add(self.outro_centro)
        contrato_base = self.create_contract(
            codigo="PRJ-BM-GL-LIDER",
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
        )
        contrato = self.create_supplier_contract(
            cod_projeto=contrato_base,
            coordenador=outro_coordenador,
            lider_contrato=self.gerente_lider,
            num_contrato="CT-BM-GL-LIDER",
        )
        evento = self.create_event(contrato=contrato, data_prevista=date(2026, 4, 18))
        BM.objects.create(
            contrato=contrato,
            evento=evento,
            numero_bm=1,
            parcela_paga=1,
            valor_pago=Decimal("900.00"),
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("registrar_entrega", args=[evento.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["can_approve_bm_as_lider"])

    def test_gerente_lider_como_gerente_tecnico_ve_detalhes_sem_registrar_entrega(self):
        self.client.force_login(self.gerente_lider)

        response = self.client.get(reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["can_view_event_delivery_details"])
        self.assertFalse(response.context["can_manage_event_delivery"])
        self.assertContains(response, reverse("detalhes_entrega", args=[self.evento.pk]))
        self.assertNotContains(response, reverse("registrar_entrega", args=[self.evento.pk]))

    def test_gerente_lider_como_gerente_tecnico_acessa_detalhes_entrega_mas_nao_registro(self):
        self.client.force_login(self.gerente_lider)

        detalhes_response = self.client.get(reverse("detalhes_entrega", args=[self.evento.pk]))
        registro_response = self.client.get(reverse("registrar_entrega", args=[self.evento.pk]), follow=False)

        self.assertEqual(detalhes_response.status_code, 200)
        self.assertFalse(detalhes_response.context["can_approve_bm_as_lider"])
        self.assertRedirects(
            registro_response,
            reverse("home"),
            fetch_redirect_response=False,
        )

    def test_registrar_entrega_evento_como_suprimento_atualiza_campos(self):
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("registrar_entrega", args=[self.evento.pk]),
            {
                "observacao": "Entrega registrada pelo suprimento",
                "caminho_evidencia": "C:/evidencias/suprimento.pdf",
                "avaliacao": "Aprovado",
                "data_entrega": "2026-04-19",
                "realizado": "on",
                "valor_pago": "1.250,50",
                "data_pagamento": "2026-04-20",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}),
            fetch_redirect_response=False,
        )
        self.evento.refresh_from_db()
        self.assertTrue(self.evento.realizado)
        self.assertEqual(self.evento.observacao, "Entrega registrada pelo suprimento")
        self.assertEqual(self.evento.data_entrega, date(2026, 4, 19))
        self.assertEqual(self.evento.valor_pago, Decimal("1250.50"))
        self.assertEqual(self.evento.data_pagamento, date(2026, 4, 20))

    def test_registrar_entrega_os_como_gerente_lider_finaliza_com_atraso(self):
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("registrar_entrega_os", args=[self.os.pk]),
            {
                "caminho_evidencia": "C:/evidencias/os.pdf",
                "avaliacao": "Aprovado",
                "data_entrega": "2026-04-22",
                "realizado": "on",
                "valor_pago": "350.00",
                "data_pagamento": "2026-04-23",
                "observacao": "Finalizada com atraso",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_os", kwargs={"pk": self.os.pk}),
            fetch_redirect_response=False,
        )

    def test_registrar_entrega_os_exibe_botoes_e_listas_para_suprimento(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("registrar_entrega_os", args=[self.os.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Cadastrar BM")
        self.assertContains(response, "Cadastrar NF")
        self.assertContains(response, 'id="id_valor_pago"')
        self.assertContains(response, 'id="id_data_pagamento"')

    def test_registrar_entrega_evento_exibe_botoes_bm_e_nf_para_financeiro(self):
        self.client.force_login(self.financeiro)

        response = self.client.get(reverse("registrar_entrega", args=[self.evento.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Cadastrar BM")
        self.assertContains(response, "Cadastrar NF")

    def test_registrar_entrega_os_exibe_botoes_bm_e_nf_para_financeiro(self):
        self.client.force_login(self.financeiro)

        response = self.client.get(reverse("registrar_entrega_os", args=[self.os.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Cadastrar BM")
        self.assertContains(response, "Cadastrar NF")

    def test_registrar_entrega_os_exibe_campos_sem_pagamento_para_gerente_contrato(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(reverse("registrar_entrega_os", args=[self.os.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="id_valor_pago"')
        self.assertNotContains(response, 'id="id_data_pagamento"')

    def test_registrar_entrega_os_preenche_data_entrega_existente_no_formulario(self):
        self.os.data_entrega = date(2026, 4, 22)
        self.os.save(update_fields=["data_entrega"])
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("registrar_entrega_os", args=[self.os.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="2026-04-22"', html=False)

    def test_detalhes_os_exibe_botao_avaliar_para_lider_quando_os_foi_realizada(self):
        self.os.realizado = True
        self.os.data_entrega = date(2026, 4, 22)
        self.os.save(update_fields=["realizado", "data_entrega"])
        self.client.force_login(self.lider)

        response = self.client.get(reverse("detalhes_os", kwargs={"pk": self.os.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Avaliar OS")

    def test_lider_contrato_pode_avaliar_os_realizada(self):
        self.os.realizado = True
        self.os.data_entrega = date(2026, 4, 22)
        self.os.save(update_fields=["realizado", "data_entrega"])
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("avaliar_os_fornecedor", kwargs={"os_id": self.os.pk}),
            {
                "nota_gestao": "5",
                "nota_tecnica": "4",
                "nota_entrega": "5",
                "comentario": "OS avaliada pelo lider.",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_os", kwargs={"pk": self.os.pk}),
            fetch_redirect_response=False,
        )
        avaliacao = AvaliacaoFornecedor.objects.get(os=self.os)
        self.assertEqual(avaliacao.avaliador, self.lider)
        self.assertEqual(avaliacao.nota_gestao, 5)
        self.assertEqual(avaliacao.nota_tecnica, 4)
        self.assertEqual(avaliacao.nota_entrega, 5)
        self.assertEqual(avaliacao.comentario, "OS avaliada pelo lider.")

    def test_gerente_contrato_pode_avaliar_os_no_lugar_do_lider(self):
        self.os.realizado = True
        self.os.data_entrega = date(2026, 4, 22)
        self.os.save(update_fields=["realizado", "data_entrega"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_os_fornecedor", kwargs={"os_id": self.os.pk}),
            {
                "nota_gestao": "4",
                "nota_tecnica": "4",
                "nota_entrega": "4",
                "comentario": "OS avaliada pela gerencia.",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_os", kwargs={"pk": self.os.pk}),
            fetch_redirect_response=False,
        )
        avaliacao = AvaliacaoFornecedor.objects.get(os=self.os)
        self.assertEqual(avaliacao.avaliador, self.gerente_contrato)
        self.assertEqual(avaliacao.comentario, "OS avaliada pela gerencia.")

    def test_financeiro_nao_pode_avaliar_os_realizada(self):
        self.os.realizado = True
        self.os.data_entrega = date(2026, 4, 22)
        self.os.save(update_fields=["realizado", "data_entrega"])
        self.client.force_login(self.financeiro)

        response = self.client.post(
            reverse("avaliar_os_fornecedor", kwargs={"os_id": self.os.pk}),
            {
                "nota_gestao": "5",
                "nota_tecnica": "5",
                "nota_entrega": "5",
                "comentario": "Tentativa indevida.",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_os", kwargs={"pk": self.os.pk}),
            fetch_redirect_response=False,
        )
        self.assertFalse(AvaliacaoFornecedor.objects.filter(os=self.os).exists())

    def test_avaliacao_da_os_nao_duplica_quando_ja_existe(self):
        self.os.realizado = True
        self.os.data_entrega = date(2026, 4, 22)
        self.os.save(update_fields=["realizado", "data_entrega"])
        AvaliacaoFornecedor.objects.create(
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            contrato_terceiro=self.contrato_terceiro,
            os=self.os,
            area_avaliadora="OS",
            avaliador=self.lider,
            nota_gestao=5,
            nota_tecnica=4,
            nota_entrega=5,
            comentario="Avaliação original.",
        )
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_os_fornecedor", kwargs={"os_id": self.os.pk}),
            {
                "nota_gestao": "1",
                "nota_tecnica": "1",
                "nota_entrega": "1",
                "comentario": "Não deveria sobrescrever.",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_os", kwargs={"pk": self.os.pk}),
            fetch_redirect_response=False,
        )
        self.assertEqual(AvaliacaoFornecedor.objects.filter(os=self.os).count(), 1)
        avaliacao = AvaliacaoFornecedor.objects.get(os=self.os)
        self.assertEqual(avaliacao.comentario, "Avaliação original.")

    def test_cadastrar_bm_os_vincula_boletim_a_ordem_de_servico(self):
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_bm_os", args=[self.os.pk]),
            {
                "numero_bm": 11,
                "parcela_paga": 1,
                "valor_pago": "500,00",
                "data_pagamento": "2026-04-22",
                "data_inicial_medicao": "2026-04-01",
                "data_final_medicao": "2026-04-20",
                "observacao": "BM OS",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {"success": True})

        bm = BM.objects.get(numero_bm=11, contrato=self.contrato_terceiro, os=self.os)
        self.assertIsNone(bm.evento)

    def test_financeiro_pode_cadastrar_editar_e_excluir_bm_da_os(self):
        self.client.force_login(self.financeiro)

        create_response = self.client.post(
            reverse("cadastrar_bm_os", args=[self.os.pk]),
            {
                "numero_bm": 41,
                "parcela_paga": 1,
                "valor_pago": "500,00",
                "data_pagamento": "2026-04-22",
                "data_inicial_medicao": "2026-04-01",
                "data_final_medicao": "2026-04-20",
                "observacao": "BM financeiro OS",
            },
            follow=False,
        )

        self.assertEqual(create_response.status_code, 200)
        self.assertJSONEqual(create_response.content, {"success": True})
        bm = BM.objects.get(numero_bm=41, contrato=self.contrato_terceiro, os=self.os)

        edit_response = self.client.post(
            reverse("editar_bm", args=[bm.id]),
            {
                "numero_bm": 41,
                "parcela_paga": 2,
                "valor_pago": "650,00",
                "data_pagamento": "2026-04-23",
                "data_inicial_medicao": "2026-04-02",
                "data_final_medicao": "2026-04-21",
                "observacao": "BM financeiro OS editado",
            },
            follow=False,
        )

        self.assertEqual(edit_response.status_code, 200)
        self.assertJSONEqual(edit_response.content, {"success": True})
        bm.refresh_from_db()
        self.assertEqual(bm.parcela_paga, 2)
        self.assertEqual(bm.valor_pago, Decimal("650.00"))

        delete_response = self.client.post(reverse("deletar_bm", args=[bm.id]), follow=False)

        self.assertEqual(delete_response.status_code, 302)
        self.assertEqual(delete_response.url, reverse("registrar_entrega_os", args=[self.os.id]))
        self.assertFalse(BM.objects.filter(id=bm.id).exists())

    def test_cadastrar_nf_os_com_autorizacao_atualiza_campos_da_os(self):
        financeiro = self.create_user("finosent", "financeiro")
        bm = BM.objects.create(
            contrato=self.contrato_terceiro,
            os=self.os,
            numero_bm=21,
            status_gerente="aprovado",
            aprovacao_pagamento="aprovado",
            parcela_paga=1,
            valor_pago=Decimal("800.00"),
            data_pagamento=date(2026, 4, 22),
        )
        self.client.force_login(financeiro)

        response = self.client.post(
            reverse("cadastrar_nf_os", args=[self.os.pk]),
            {
                "bm": bm.pk,
                "parcela_paga": 1,
                "valor_pago": "900,00",
                "valor_pago_liquido": "900,00",
                "data_pagamento": "2026-04-23",
                "observacao": "NF da OS",
                "financeiro_autorizou": "on",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {"success": True})

        self.os.refresh_from_db()
        nf = NF.objects.get(os=self.os, parcela_paga=1)
        self.assertIsNone(nf.evento)
        self.assertEqual(self.os.valor_pago, Decimal("900.00"))
        self.assertEqual(self.os.data_pagamento, date(2026, 4, 23))
        self.assertEqual(self.os.observacao, "NF da OS")


class EventDeletionNavigationTests(BaseUserTestCase):
    def setUp(self):
        self.suprimento = self.create_user("suprimento_delete_event", "suprimento")
        self.coordenador = self.create_user("coord_delete_event", "coordenador")
        self.lider = self.create_user("lider_delete_event", "lider_contrato")
        self.contrato_base = self.create_contract(
            codigo="PRJ-DEL-EVT",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-DEL-EVT",
        )

    def test_excluir_evento_contrato_redireciona_para_next_se_item_ja_foi_removido(self):
        evento = self.create_event(contrato=self.contrato_terceiro)
        next_url = reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk])
        excluir_url = f"{reverse('excluir_evento_contrato', args=[evento.pk])}?next={next_url}"
        self.client.force_login(self.suprimento)

        response = self.client.post(excluir_url, {"next": next_url})
        self.assertRedirects(response, next_url)
        self.assertFalse(Evento.objects.filter(pk=evento.pk).exists())

        response = self.client.get(excluir_url)
        self.assertRedirects(response, next_url)

    def test_duplicar_evento_contrato_preenche_empresa_terceira_quando_original_esta_vazio(self):
        evento = self.create_event(
            contrato=self.contrato_terceiro,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            data_prevista=date(2026, 4, 18),
        )
        evento.empresa_terceira = None
        evento.save(update_fields=["empresa_terceira"])
        self.client.force_login(self.suprimento)

        response = self.client.post(reverse("duplicar_evento_contrato", args=[evento.pk]), follow=False)

        self.assertRedirects(
            response,
            reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]),
            fetch_redirect_response=False,
        )
        evento_duplicado = Evento.objects.exclude(pk=evento.pk).get(descricao=evento.descricao)
        self.assertEqual(evento_duplicado.empresa_terceira, self.contrato_terceiro.empresa_terceira)
        self.assertEqual(evento_duplicado.data_prevista, date(2026, 5, 18))

    def test_duplicar_evento_contrato_ignora_reenvio_imediato(self):
        evento = self.create_event(
            contrato=self.contrato_terceiro,
            data_prevista=date(2026, 4, 18),
        )
        evento.descricao = "Evento com duplo clique"
        evento.save(update_fields=["descricao"])
        self.client.force_login(self.suprimento)
        url = reverse("duplicar_evento_contrato", args=[evento.pk])

        first_response = self.client.post(url, follow=False)
        second_response = self.client.post(url, follow=False)

        self.assertRedirects(
            first_response,
            reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]),
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            second_response,
            reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(Evento.objects.filter(descricao="Evento com duplo clique").count(), 2)

    def test_duplicar_evento_contrato_via_get_nao_cria_registro(self):
        evento = self.create_event(
            contrato=self.contrato_terceiro,
            data_prevista=date(2026, 4, 18),
        )
        evento.descricao = "Evento GET nao duplica"
        evento.save(update_fields=["descricao"])
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("duplicar_evento_contrato", args=[evento.pk]), follow=False)

        self.assertRedirects(
            response,
            reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(Evento.objects.filter(descricao="Evento GET nao duplica").count(), 1)

    def test_excluir_evento_redireciona_para_next_se_item_ja_foi_removido(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação para exclusão de evento",
            status="Em análise",
        )
        evento = self.create_event(
            contrato=self.contrato_terceiro,
            prospeccao=solicitacao,
        )
        next_url = reverse("detalhes_solicitacao", args=[solicitacao.pk])
        excluir_url = f"{reverse('excluir_evento', args=[evento.pk])}?next={next_url}"
        self.client.force_login(self.suprimento)

        response = self.client.post(excluir_url, {"next": next_url})
        self.assertRedirects(response, next_url)
        self.assertFalse(Evento.objects.filter(pk=evento.pk).exists())

        response = self.client.get(excluir_url)
        self.assertRedirects(response, next_url)

    def test_excluir_evento_ignora_next_externo_e_retorna_para_detalhe(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação com next externo",
            status="Em análise",
        )
        evento = self.create_event(
            contrato=self.contrato_terceiro,
            prospeccao=solicitacao,
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            f"{reverse('excluir_evento', args=[evento.pk])}?next=https://malicioso.exemplo/fora",
            {"next": "https://malicioso.exemplo/fora"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao", args=[solicitacao.pk]),
            fetch_redirect_response=False,
        )

    def test_excluir_evento_contrato_ignora_next_externo_e_retorna_para_detalhe_do_contrato(self):
        evento = self.create_event(contrato=self.contrato_terceiro)
        self.client.force_login(self.suprimento)

        response = self.client.post(
            f"{reverse('excluir_evento_contrato', args=[evento.pk])}?next=https://malicioso.exemplo/fora",
            {"next": "https://malicioso.exemplo/fora"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]),
            fetch_redirect_response=False,
        )

    def test_editar_evento_redireciona_para_detalhes_da_prospeccao(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação de prospecção para edição",
            status="Em análise",
        )
        evento = Evento.objects.create(
            contrato_terceiro=self.contrato_terceiro,
            prospeccao=solicitacao,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            descricao="Evento prospecção",
            data_prevista=date(2026, 4, 18),
            valor_previsto=Decimal("500.00"),
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("editar_evento", args=[evento.pk]),
            {
                "descricao": "Evento prospecção editado",
                "data_prevista": "2026-04-20",
                "valor_previsto": "500,00",
                "data_prevista_pagamento": "2026-04-25",
                "observacao": "Atualizado",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao", args=[solicitacao.pk]),
            fetch_redirect_response=False,
        )

    def test_editar_evento_redireciona_para_detalhes_da_contratacao_quando_nao_ha_prospeccao(self):
        solicitacao = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação de contratação para edição",
            status="Em análise",
        )
        evento = Evento.objects.create(
            contrato_terceiro=self.contrato_terceiro,
            solicitacao_contrato=solicitacao,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            descricao="Evento contratação",
            data_prevista=date(2026, 4, 18),
            valor_previsto=Decimal("500.00"),
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("editar_evento", args=[evento.pk]),
            {
                "descricao": "Evento contratação editado",
                "data_prevista": "2026-04-20",
                "valor_previsto": "600,00",
                "data_prevista_pagamento": "2026-04-26",
                "observacao": "Atualizado contratação",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", args=[solicitacao.pk]),
            fetch_redirect_response=False,
        )


class OrdemServicoApprovalFlowTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.outro_centro = self.create_center("CT2", "Centro 2")
        self.lider = self.create_user("liderflow", "lider_contrato")
        self.gerente_lider = self.create_user("glflow", "gerente_lider")
        self.gerente_contrato = self.create_user("gcflow", "gerente_contrato")
        self.diretoria = self.create_user("dirflow", "diretoria")
        self.suprimento = self.create_user("supriflow", "suprimento")
        self.coordenador = self.create_user("coordflow", "coordenador")
        self.coordenador.centros.add(self.centro)
        self.gerente_lider.centros.add(self.centro)
        self.contrato_base = self.create_contract(
            codigo="PRJ-FLOW",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-FLOW-1",
        )

    def test_aprovar_os_gerente_contrato_envia_para_diretoria_quando_aprova_primeiro(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_gerente",
        )
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(reverse("aprovar_os_gerente_contrato", args=[os_request.pk, "aprovar"]), follow=False)

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_diretoria")
        self.assertEqual(os_request.aprovacao_gerente, "aprovado")
        self.assertIsNotNone(os_request.aprovado_gerente_em)
        self.assertFalse(OS.objects.filter(solicitacao=os_request).exists())

    def test_aprovar_os_diretoria_envia_para_suprimento_quando_gerente_ja_aprovou(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_diretoria",
        )
        os_request.aprovacao_gerente = "aprovado"
        os_request.aprovado_gerente_em = timezone.now()
        os_request.save(update_fields=["aprovacao_gerente", "aprovado_gerente_em"])
        self.client.force_login(self.diretoria)

        response = self.client.post(reverse("aprovar_os_diretoria", args=[os_request.pk, "aprovar"]), follow=False)

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_suprimento")
        self.assertEqual(os_request.aprovacao_diretor, "aprovado")

    def test_aprovar_os_no_detalhe_retorna_a_pagina_anterior(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_diretoria",
        )
        os_request.aprovacao_gerente = "aprovado"
        os_request.save(update_fields=["aprovacao_gerente"])
        self.client.force_login(self.diretoria)

        detail = self.client.get(
            reverse("detalhe_ordem_servico", args=[os_request.pk]),
            HTTP_REFERER="http://testserver" + reverse("home"),
        )
        self.assertEqual(detail.context["approval_next"], "http://testserver" + reverse("home"))
        response = self.client.post(
            reverse("aprovar_os_diretoria", args=[os_request.pk, "aprovar"]),
            {"next": detail.context["approval_next"]},
        )

        self.assertRedirects(response, "http://testserver" + reverse("home"), fetch_redirect_response=False)

    def test_detalhe_os_exibe_aprovacao_para_diretoria_quando_gerente_ausente(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_gerente",
        )
        self.client.force_login(self.diretoria)

        response = self.client.get(reverse("detalhe_ordem_servico", args=[os_request.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("aprovar_os_diretoria", args=[os_request.pk, "aprovar"]))
        self.assertContains(response, "Aprovar Solicitacao")
        self.assertNotContains(response, "Editar OS")
        self.assertNotContains(response, reverse("editar_ordem_servico", args=[os_request.pk]))

    def test_aprovar_os_diretoria_bloqueia_pendente_gerente_sem_ausencia(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_gerente",
        )
        self.client.force_login(self.diretoria)

        response = self.client.post(reverse("aprovar_os_diretoria", args=[os_request.pk, "aprovar"]), follow=False)

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_gerente")
        self.assertNotEqual(os_request.aprovacao_diretor, "aprovado")

    def test_aprovar_os_diretoria_cobre_gerente_ausente_e_envia_para_suprimento(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_gerente",
        )
        self.client.force_login(self.diretoria)

        response = self.client.post(reverse("aprovar_os_diretoria", args=[os_request.pk, "aprovar"]), follow=False)

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_suprimento")
        self.assertEqual(os_request.aprovacao_gerente, "aprovado")
        self.assertEqual(os_request.aprovacao_diretor, "aprovado")

    def test_upload_minuta_envia_para_avaliacao_do_gerente(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_suprimento",
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("upload_contrato_os", args=[os_request.pk]),
            {"arquivo_os": SimpleUploadedFile("minuta-os.pdf", b'%PDF-1.4\npdf-content', content_type="application/pdf")},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_minuta_gerente")
        self.assertTrue(bool(os_request.arquivo_os))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(set(mail.outbox[0].to), {self.gerente_contrato.email})

    def test_timeline_os_etapa_atual_fica_ativa_com_barra_ate_a_etapa(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_suprimento",
        )
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("detalhe_ordem_servico", args=[os_request.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["current_index"], 3)
        self.assertEqual(response.context["status_order"][response.context["current_index"]], "Minuta da OS")
        self.assertEqual(response.context["progress_percent"], calculate_timeline_progress_percent(3, 6))
        self.assertContains(response, '<div class="step active">', html=False)

    def test_upload_minuta_da_os_notifica_gerente_sem_email_para_diretoria_quando_ausente(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_suprimento",
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("upload_contrato_os", args=[os_request.pk]),
            {"arquivo_os": SimpleUploadedFile("minuta-os.pdf", b'%PDF-1.4\npdf-content', content_type="application/pdf")},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertCountEqual(mail.outbox[0].to, [self.gerente_contrato.email])
        self.assertNotIn(self.diretoria.email, mail.outbox[0].to)

    def test_aprovar_minuta_da_os_cria_registro_no_banco(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_minuta_gerente",
            titulo="OS para cadastro final",
            data_prevista_pagamento=date(2026, 5, 12),
        )
        os_request.aprovacao_diretor = "aprovado"
        os_request.save(update_fields=["aprovacao_diretor"])
        os_request.arquivo_os = SimpleUploadedFile("minuta-final.pdf", b'%PDF-1.4\npdf-content', content_type="application/pdf")
        os_request.save(update_fields=["arquivo_os"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(reverse("aprovar_os_gerente_contrato", args=[os_request.pk, "aprovar"]), follow=False)

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "aprovada")
        os_cadastrada = OS.objects.get(solicitacao=os_request)
        self.assertEqual(os_cadastrada.contrato, self.contrato_terceiro)
        self.assertEqual(os_cadastrada.titulo, "OS para cadastro final")
        self.assertEqual(os_cadastrada.coordenador, self.coordenador)
        self.assertEqual(os_cadastrada.valor, os_request.valor_previsto)
        self.assertEqual(os_cadastrada.data_prevista_pagamento, date(2026, 5, 12))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.suprimento.email, mail.outbox[0].to)
        self.assertIn(self.gerente_contrato.email, mail.outbox[0].to)
        self.assertNotIn(self.diretoria.email, mail.outbox[0].to)
        self.assertIn(self.lider.email, mail.outbox[0].to)
        self.assertIn(self.coordenador.email, mail.outbox[0].to)
        self.assertIn("OS cadastrada", mail.outbox[0].subject)

    def test_reprovar_minuta_da_os_devolve_para_suprimento_sem_criar_os(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_minuta_gerente",
        )
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("aprovar_os_gerente_contrato", args=[os_request.pk, "reprovar"]),
            {"justificativa": "Documento com cláusulas incorretas."},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_suprimento")
        self.assertEqual(os_request.aprovacao_gerente, "reprovado")
        self.assertEqual(os_request.justificativa_reprovacao_gerente, "Documento com cláusulas incorretas.")
        self.assertFalse(OS.objects.filter(solicitacao=os_request).exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(set(mail.outbox[0].to), {self.suprimento.email})
        self.assertIn("Minuta reprovada", mail.outbox[0].subject)

    def test_reprovar_minuta_da_os_exige_justificativa(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_minuta_gerente",
        )
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("aprovar_os_gerente_contrato", args=[os_request.pk, "reprovar"]),
            {"justificativa": ""},
            follow=True,
        )

        self.assertRedirects(response, reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}))
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_minuta_gerente")
        self.assertContains(response, "A justificativa é obrigatória para reprovar a minuta da OS.")

    def test_upload_minuta_da_os_fora_de_ordem_nao_avanca_fluxo(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_gerente",
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("upload_contrato_os", args=[os_request.pk]),
            {"arquivo_os": SimpleUploadedFile("minuta-os.pdf", b'%PDF-1.4\npdf-content', content_type="application/pdf")},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_gerente")
        self.assertFalse(bool(os_request.arquivo_os))
        self.assertEqual(len(mail.outbox), 0)

    def test_suprimento_regride_solicitacao_os_para_etapa_anterior(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_minuta_gerente",
        )
        os_request.aprovacao_gerente = "aprovado"
        os_request.aprovado_gerente_em = timezone.now()
        os_request.aprovacao_diretor = "aprovado"
        os_request.aprovado_diretor_em = timezone.now()
        os_request.arquivo_os = SimpleUploadedFile("minuta-os.pdf", b'%PDF-1.4\npdf-content', content_type="application/pdf")
        os_request.save(
            update_fields=[
                "aprovacao_gerente",
                "aprovado_gerente_em",
                "aprovacao_diretor",
                "aprovado_diretor_em",
                "arquivo_os",
            ]
        )
        self.client.force_login(self.suprimento)

        detail_response = self.client.get(reverse("detalhe_ordem_servico", args=[os_request.pk]))
        list_response = self.client.get(reverse("lista_solicitacoes"))

        self.assertContains(detail_response, reverse("regredir_solicitacao_os", args=[os_request.pk]))
        self.assertContains(list_response, reverse("regredir_solicitacao_os", args=[os_request.pk]))
        option_statuses = [option["status"] for option in detail_response.context["regression_options"]]
        self.assertIn("pendente_suprimento", option_statuses)
        self.assertNotIn("aprovada", option_statuses)

        response = self.client.post(
            reverse("regredir_solicitacao_os", args=[os_request.pk]),
            {"target_status": "pendente_suprimento"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_suprimento")
        self.assertEqual(os_request.aprovacao_gerente, "aprovado")
        self.assertEqual(os_request.aprovacao_diretor, "aprovado")
        self.assertFalse(OS.objects.filter(solicitacao=os_request).exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("voltou para Minuta da OS", mail.outbox[0].subject)

    def test_suprimento_regride_solicitacao_os_para_diretoria_e_limpa_etapas_posteriores(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_suprimento",
        )
        os_request.aprovacao_gerente = "aprovado"
        os_request.aprovado_gerente_em = timezone.now()
        os_request.aprovacao_diretor = "aprovado"
        os_request.aprovado_diretor_em = timezone.now()
        os_request.arquivo_os = SimpleUploadedFile("minuta-os.pdf", b'%PDF-1.4\npdf-content', content_type="application/pdf")
        os_request.save(
            update_fields=[
                "aprovacao_gerente",
                "aprovado_gerente_em",
                "aprovacao_diretor",
                "aprovado_diretor_em",
                "arquivo_os",
            ]
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("regredir_solicitacao_os", args=[os_request.pk]),
            {"target_status": "pendente_diretoria"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_diretoria")
        self.assertEqual(os_request.aprovacao_gerente, "aprovado")
        self.assertEqual(os_request.aprovacao_diretor, "pendente")
        self.assertIsNone(os_request.aprovado_diretor_em)
        self.assertFalse(bool(os_request.arquivo_os))

    def test_suprimento_nao_consegue_avancar_solicitacao_os_pela_regressao(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_diretoria",
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("regredir_solicitacao_os", args=[os_request.pk]),
            {"target_status": "pendente_suprimento"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_diretoria")

    def test_aprovar_minuta_da_os_ja_aprovada_nao_cria_duplicidade(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="aprovada",
        )
        OS.objects.create(
            contrato=self.contrato_terceiro,
            solicitacao=os_request,
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            titulo=os_request.titulo,
            descricao=os_request.descricao,
            valor=os_request.valor_previsto,
            data_prevista_pagamento=os_request.data_prevista_pagamento,
            prazo_execucao=os_request.prazo_execucao,
        )
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(reverse("aprovar_os_gerente_contrato", args=[os_request.pk, "aprovar"]), follow=False)

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        self.assertEqual(OS.objects.filter(solicitacao=os_request).count(), 1)

    def test_diretoria_reprova_solicitacao_os_e_notifica_gerencia(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_diretoria",
        )
        os_request.aprovacao_gerente = "aprovado"
        os_request.aprovado_gerente_em = timezone.now()
        os_request.save(update_fields=["aprovacao_gerente", "aprovado_gerente_em"])
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("aprovar_os_diretoria", args=[os_request.pk, "reprovar"]),
            {"justificativa": "Ajustar escopo antes de prosseguir."},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_gerente")
        self.assertEqual(os_request.aprovacao_diretor, "reprovado")
        self.assertEqual(os_request.justificativa_reprovacao_diretor, "Ajustar escopo antes de prosseguir.")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.gerente_contrato.email, mail.outbox[0].to)

    def test_diretoria_nao_aprova_os_fora_da_etapa_correta(self):
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_minuta_gerente",
        )
        mail.outbox = []
        self.client.force_login(self.diretoria)

        response = self.client.post(reverse("aprovar_os_diretoria", args=[os_request.pk, "aprovar"]), follow=False)

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_minuta_gerente")
        self.assertIsNone(os_request.aprovacao_diretor)
        self.assertEqual(len(mail.outbox), 0)

    def test_diretoria_aprova_como_diretoria_e_cobre_gerente_quando_ausencia_esta_marcada(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        os_request = self.create_os_request(
            contrato=self.contrato_terceiro,
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            status="pendente_gerente",
        )
        self.client.force_login(self.diretoria)

        response = self.client.post(reverse("aprovar_os_diretoria", args=[os_request.pk, "aprovar"]), follow=False)

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", kwargs={"pk": os_request.pk}),
            fetch_redirect_response=False,
        )
        os_request.refresh_from_db()
        self.assertEqual(os_request.status, "pendente_suprimento")
        self.assertEqual(os_request.aprovacao_gerente, "aprovado")
        self.assertEqual(os_request.aprovacao_diretor, "aprovado")
        self.assertEqual(os_request.aprovado_gerente_em, os_request.aprovado_diretor_em)


class AuditoriaTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.lider = self.create_user("lideraudit", "lider_contrato")
        self.gerente_lider = self.create_user("glaudit", "gerente_lider")
        self.coordenador = self.create_user("coordaudit", "coordenador")
        self.coordenador.centros.add(self.centro)
        self.gerente_lider.centros.add(self.centro)
        self.contrato_base = self.create_contract(
            codigo="PRJ-AUD",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-AUD-1",
        )

    def xest_criacao_via_view_gera_registro_auditoria(self):
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("solicitar_os_com_contrato"),
            {
                "contrato": self.contrato_terceiro.pk,
                "cod_projeto": self.contrato_base.pk,
                "titulo": "OS auditada",
                "descricao": "Criada com auditoria",
                "valor_previsto": "R$ 999,99",
                "prazo_execucao": "2026-04-30",
                "coordenador": self.coordenador.pk,
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        os_request = SolicitacaoOrdemServico.objects.get(titulo="OS auditada")
        auditoria = RegistroAuditoria.objects.filter(
            object_id=os_request.pk,
            acao="criado",
            modelo="Solicitação Ordem Servico",
        ).first()
        self.assertIsNotNone(auditoria)
        self.assertEqual(auditoria.usuario, self.lider)
        self.assertEqual(auditoria.detalhes, "POST /solicitar-os/")

    def xest_atualizacao_via_view_gera_registro_auditoria(self):
        os_cadastrada = self.create_os(
            contrato=self.contrato_terceiro,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            prazo_execucao=date(2026, 4, 20),
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("registrar_entrega_os", args=[os_cadastrada.pk]),
            {
                "caminho_evidencia": "C:/audit/os.pdf",
                "avaliacao": "Aprovado",
                "data_entrega": "2026-04-21",
                "realizado": "on",
                "valor_pago": "350.00",
                "data_pagamento": "2026-04-22",
                "observacao": "Atualização auditada",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        auditoria = RegistroAuditoria.objects.filter(
            object_id=os_cadastrada.pk,
            acao="atualizado",
            modelo="Os",
        ).first()
        self.assertIsNotNone(auditoria)
        self.assertEqual(auditoria.usuario, self.gerente_lider)
        self.assertEqual(auditoria.detalhes, f"POST /ordem-servico/{os_cadastrada.pk}/registrar-entrega/")
        self.os.refresh_from_db()
        self.assertTrue(self.os.realizado)
        self.assertTrue(self.os.com_atraso)
        self.assertEqual(self.os.status, "finalizada")
        self.assertEqual(self.os.data_entrega, date(2026, 4, 22))

    def xest_registrar_entrega_os_bloqueia_gerente_lider_sem_centro_compartilhado(self):
        gerente_lider_fora = self.create_user("glfora", "gerente_lider")
        gerente_lider_fora.centros.add(self.outro_centro)
        self.client.force_login(gerente_lider_fora)

        response = self.client.get(reverse("registrar_entrega_os", args=[self.os.pk]), follow=False)

        self.assertRedirects(
            response,
            reverse("detalhes_os", kwargs={"pk": self.os.pk}),
            fetch_redirect_response=False,
        )


class AuditoriaViewTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.lider = self.create_user("lideraudit2", "lider_contrato")
        self.gerente_lider = self.create_user("glaudit2", "gerente_lider")
        self.coordenador = self.create_user("coordaudit2", "coordenador")
        self.coordenador.centros.add(self.centro)
        self.gerente_lider.centros.add(self.centro)
        self.contrato_base = self.create_contract(
            codigo="PRJ-AUD2",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-AUD-2",
        )

    def test_criacao_via_view_gera_registro_auditoria(self):
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("solicitar_os_com_contrato"),
            {
                "contrato": self.contrato_terceiro.pk,
                "cod_projeto": self.contrato_base.pk,
                "titulo": "OS auditada 2",
                "descricao": "Criada com auditoria",
                "valor_previsto": "R$ 999,99",
                "prazo_execucao": "2026-04-30",
                "coordenador": self.coordenador.pk,
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        os_request = SolicitacaoOrdemServico.objects.get(titulo="OS auditada 2")
        auditoria = RegistroAuditoria.objects.filter(
            object_id=os_request.pk,
            acao="criado",
            usuario=self.lider,
            detalhes="POST /solicitar-os/",
        ).first()
        self.assertIsNotNone(auditoria)

    def test_atualizacao_via_view_gera_registro_auditoria(self):
        os_cadastrada = self.create_os(
            contrato=self.contrato_terceiro,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            prazo_execucao=date(2026, 4, 20),
        )
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("registrar_entrega_os", args=[os_cadastrada.pk]),
            {
                "caminho_evidencia": "C:/audit/os.pdf",
                "avaliacao": "Aprovado",
                "data_entrega": "2026-04-21",
                "realizado": "on",
                "valor_pago": "350.00",
                "data_pagamento": "2026-04-22",
                "observacao": "Atualização auditada",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        auditoria = RegistroAuditoria.objects.filter(
            object_id=os_cadastrada.pk,
            acao="atualizado",
            usuario=self.gerente_lider,
            detalhes=f"POST /ordem-servico/{os_cadastrada.pk}/registrar-entrega/",
        ).first()
        self.assertIsNotNone(auditoria)
        os_cadastrada.refresh_from_db()
        self.assertTrue(os_cadastrada.realizado)
        self.assertTrue(os_cadastrada.com_atraso)
        self.assertEqual(os_cadastrada.status, "finalizada")


class ContratacaoFlowTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.lider = self.create_user("lidercontr", "lider_contrato")
        self.gerente_lider = self.create_user("glcontr", "gerente_lider")
        self.gerente_contrato = self.create_user("gccontr", "gerente_contrato")
        self.diretoria = self.create_user("dircontr", "diretoria")
        self.suprimento = self.create_user("supcontr", "suprimento")
        self.coordenador = self.create_user("coordcontr", "coordenador")
        self.coordenador.centros.add(self.centro)
        self.gerente_lider.centros.add(self.centro)
        self.contrato_base = self.create_contract(
            codigo="PRJ-CONTR",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.fornecedor = self.create_supplier(nome="Fornecedor Contratação")
        self.solicitacao_contrato = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação de contratação",
            fornecedor_escolhido=self.fornecedor,
            data_inicio=date(2026, 5, 1),
            data_fim=date(2026, 6, 1),
            valor_provisionado=Decimal("1500.00"),
            status="Solicitação de contratação",
        )
        self.solicitacao_prospeccao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Solicitação de prospecção",
            fornecedor_escolhido=self.fornecedor,
            data_inicio=date(2026, 5, 1),
            data_fim=date(2026, 6, 1),
            status="Fornecedor aprovado",
        )

    def test_detalhes_solicitacao_contrato_aprovacao_completa_define_status_final(self):
        Evento.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            empresa_terceira=self.fornecedor,
            descricao="Evento obrigatório contratação",
            data_prevista=date(2026, 5, 10),
            valor_previsto=Decimal("100.00"),
        )
        self.client.force_login(self.gerente_contrato)
        response_gerente = self.client.post(
            reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]),
            {"acao": "aprovar"},
            follow=False,
        )

        self.assertRedirects(
            response_gerente,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_gerente, "aprovado")

        self.client.force_login(self.diretoria)
        response_diretoria = self.client.post(
            reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]),
            {"acao": "aprovar"},
            follow=False,
        )

        self.assertRedirects(
            response_diretoria,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_diretor, "aprovado")
        self.assertEqual(self.solicitacao_contrato.status, "Fornecedor aprovado")

    def test_detalhes_solicitacao_contratacao_exibe_forma_pagamento(self):
        self.solicitacao_contrato.forma_pagamento = "conforme_medicao_aprovada"
        self.solicitacao_contrato.save(update_fields=["forma_pagamento"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Valor a ser contratado")
        self.assertNotContains(response, "Valor Disponível")
        self.assertContains(response, "Forma de pagamento")
        self.assertContains(response, "Conforme Medição Aprovada")

    def test_detalhes_solicitacao_contratacao_exibe_dias_para_prazo_numerico(self):
        self.solicitacao_contrato.forma_pagamento = "30.0"
        self.solicitacao_contrato.save(update_fields=["forma_pagamento"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Forma de pagamento")
        self.assertContains(response, "30 dias")

    def test_detalhes_solicitacao_contratacao_exibe_observacao_e_justificativa_sem_planejamento(self):
        self.solicitacao_contrato.requisitos = "Observação preenchida na contratação"
        self.solicitacao_contrato.justificativa_orcamento = "Justificativa preenchida sem planejamento"
        self.solicitacao_contrato.save(update_fields=["requisitos", "justificativa_orcamento"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Observação de contratação")
        self.assertContains(response, "Observação preenchida na contratação")
        self.assertContains(response, "Justificativa para contratação dos serviços sem planejamento")
        self.assertContains(response, "Justificativa preenchida sem planejamento")

    def test_suprimento_regride_contratacao_para_aprovacao_do_fornecedor(self):
        self.solicitacao_contrato.status = "Aprovação Final"
        self.solicitacao_contrato.aprovacao_fornecedor_gerente = "aprovado"
        self.solicitacao_contrato.aprovacao_fornecedor_diretor = "aprovado"
        self.solicitacao_contrato.aprovacao_gerencia = True
        self.solicitacao_contrato.justificativa_gerencia = "Aprovado antes"
        self.solicitacao_contrato.justificativa_diretoria = "Aprovado antes"
        self.solicitacao_contrato.save(
            update_fields=[
                "status",
                "aprovacao_fornecedor_gerente",
                "aprovacao_fornecedor_diretor",
                "aprovacao_gerencia",
                "justificativa_gerencia",
                "justificativa_diretoria",
            ]
        )

        self.assertTrue(can_supply_regress_supplier_approval(self.suprimento, self.solicitacao_contrato))
        self.client.force_login(self.suprimento)

        detail_response = self.client.get(reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))
        list_response = self.client.get(reverse("lista_solicitacoes"))

        self.assertContains(
            detail_response,
            reverse("regredir_solicitacao_contrato_aprovacao_fornecedor", args=[self.solicitacao_contrato.pk]),
        )
        self.assertContains(
            list_response,
            reverse("regredir_solicitacao_contrato_aprovacao_fornecedor", args=[self.solicitacao_contrato.pk]),
        )

        response = self.client.post(
            reverse("regredir_solicitacao_contrato_aprovacao_fornecedor", args=[self.solicitacao_contrato.pk]),
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.status, "Solicitação de contratação")
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_gerente, "pendente")
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_diretor, "pendente")
        self.assertFalse(self.solicitacao_contrato.aprovacao_gerencia)
        self.assertIsNone(self.solicitacao_contrato.justificativa_gerencia)
        self.assertIsNone(self.solicitacao_contrato.justificativa_diretoria)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("voltou para Solicitação de contratação", mail.outbox[0].subject)

    def test_suprimento_regride_contratacao_para_planejamento_e_nao_consegue_avancar(self):
        self.solicitacao_contrato.status = get_signed_files_pending_status()
        self.solicitacao_contrato.aprovacao_fornecedor_gerente = "aprovado"
        self.solicitacao_contrato.aprovacao_fornecedor_diretor = "aprovado"
        self.solicitacao_contrato.aprovacao_gerencia = True
        self.solicitacao_contrato.aprovacao_diretoria = True
        self.solicitacao_contrato.save(
            update_fields=[
                "status",
                "aprovacao_fornecedor_gerente",
                "aprovacao_fornecedor_diretor",
                "aprovacao_gerencia",
                "aprovacao_diretoria",
            ]
        )
        self.client.force_login(self.suprimento)

        detail_response = self.client.get(reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))

        option_statuses = [option["status"] for option in detail_response.context["regression_options"]]
        self.assertIn("Fornecedor aprovado", option_statuses)
        self.assertIn("Planejamento do Contrato", option_statuses)
        self.assertIn("Aprovação Final", option_statuses)
        self.assertNotIn("Onboarding", option_statuses)

        response = self.client.post(
            reverse("regredir_solicitacao_contrato_aprovacao_fornecedor", args=[self.solicitacao_contrato.pk]),
            {"target_status": "Planejamento do Contrato"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.status, "Planejamento do Contrato")
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_gerente, "aprovado")
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_diretor, "aprovado")
        self.assertFalse(self.solicitacao_contrato.aprovacao_gerencia)
        self.assertFalse(self.solicitacao_contrato.aprovacao_diretoria)

        response = self.client.post(
            reverse("regredir_solicitacao_contrato_aprovacao_fornecedor", args=[self.solicitacao_contrato.pk]),
            {"target_status": "Aprovação Final"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.status, "Planejamento do Contrato")

    def test_solicitante_pode_editar_contratacao_apos_regressao_do_suprimento(self):
        self.solicitacao_contrato.status = get_signed_files_pending_status()
        self.solicitacao_contrato.solicitante = self.lider.username
        self.solicitacao_contrato.aprovacao_fornecedor_gerente = "aprovado"
        self.solicitacao_contrato.aprovacao_fornecedor_diretor = "aprovado"
        self.solicitacao_contrato.aprovacao_gerencia = True
        self.solicitacao_contrato.aprovacao_diretoria = True
        self.solicitacao_contrato.save(
            update_fields=[
                "status",
                "solicitante",
                "aprovacao_fornecedor_gerente",
                "aprovacao_fornecedor_diretor",
                "aprovacao_gerencia",
                "aprovacao_diretoria",
            ]
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("regredir_solicitacao_contrato_aprovacao_fornecedor", args=[self.solicitacao_contrato.pk]),
            {"target_status": "Planejamento do Contrato"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.status, "Planejamento do Contrato")
        self.assertTrue(can_user_edit_contract_request(self.lider, self.solicitacao_contrato))

        self.client.force_login(self.lider)
        detail_response = self.client.get(reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))
        list_response = self.client.get(reverse("lista_solicitacoes"))

        self.assertContains(detail_response, reverse("editar_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))
        self.assertContains(list_response, reverse("editar_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))

        edit_response = self.client.post(
            reverse("editar_solicitacao_contrato", args=[self.solicitacao_contrato.pk]),
            {
                "contrato": self.contrato_base.pk,
                "fornecedor_escolhido": self.fornecedor.pk,
                "coordenador": self.coordenador.pk,
                "descricao": "Escopo revisado depois da regressão",
                "justificativa_fornecedor_escolhido": "Fornecedor mantido após regressão",
                "previsto_no_orcamento": "on",
                "requisitos": "Observações revisadas depois da regressão",
                "data_inicio": "01-05-2026",
                "data_fim": "01-06-2026",
                "valor_disponivel": "1.500,00",
                "valor_vendido": "2.000,00",
                "forma_pagamento": "30",
            },
            follow=False,
        )

        self.assertRedirects(
            edit_response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.descricao, "Escopo revisado depois da regressão")

    def test_timeline_solicitacao_contratacao_marca_proxima_etapa_quando_status_foi_concluido(self):
        self.solicitacao_contrato.status = "Fornecedor aprovado"
        self.solicitacao_contrato.save(update_fields=["status"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["current_index"], get_next_timeline_index(1, 6))
        self.assertEqual(response.context["status_order"][response.context["current_index"]], "Planejamento do Contrato")
        self.assertContains(response, "iniciou a elaboração")

    def test_timeline_solicitacao_contratacao_planejamento_concluido_marca_proxima_etapa(self):
        self.solicitacao_contrato.status = "Planejamento do Contrato"
        self.solicitacao_contrato.save(update_fields=["status"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["current_index"], get_next_timeline_index(2, 6))
        self.assertEqual(response.context["status_order"][response.context["current_index"]], "Aprovação Final")
        self.assertEqual(response.context["progress_percent"], calculate_timeline_progress_percent(3, 6))
        self.assertContains(response, '<div class="step active">', html=False)

    def test_timeline_solicitacao_contratacao_aprovacao_final_pendente_fica_na_etapa_atual(self):
        self.solicitacao_contrato.status = "Aprovação Final"
        self.solicitacao_contrato.aprovacao_gerencia = False
        self.solicitacao_contrato.reprovacao_gerencia = False
        self.solicitacao_contrato.save(update_fields=["status", "aprovacao_gerencia", "reprovacao_gerencia"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["status_order"][response.context["current_index"]], "Aprovação Final")
        self.assertEqual(response.context["progress_percent"], calculate_timeline_progress_percent(3, 6))

    def test_timeline_solicitacao_contratacao_aguardando_assinados_marca_onboarding_sem_barra_cheia(self):
        self.solicitacao_contrato.status = get_signed_files_pending_status()
        self.solicitacao_contrato.save(update_fields=["status"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["current_index"], 5)
        self.assertEqual(response.context["status_order"][response.context["current_index"]], "Onboarding")
        self.assertEqual(response.context["progress_percent"], calculate_timeline_progress_percent(5, 6))
        self.assertNotEqual(response.context["progress_percent"], "100.00")

    def test_detalhes_solicitacao_contrato_bloqueia_aprovacao_sem_evento(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]),
            {"acao": "aprovar"},
            follow=True,
        )

        self.assertRedirects(response, reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}))
        self.solicitacao_contrato.refresh_from_db()
        self.assertNotEqual(self.solicitacao_contrato.aprovacao_fornecedor_gerente, "aprovado")
        self.assertContains(response, "Cadastre ao menos um evento antes de avançar esta solicitação.")

    def test_detalhes_solicitacao_contrato_guarda_chuva_permite_aprovacao_sem_evento(self):
        self.solicitacao_contrato.guarda_chuva = True
        self.solicitacao_contrato.save(update_fields=["guarda_chuva"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]),
            {"acao": "aprovar"},
            follow=True,
        )

        self.assertRedirects(response, reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}))
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_gerente, "aprovado")
        self.assertNotContains(response, "Cadastre ao menos um evento antes de avançar esta solicitação.")

    def test_detalhes_solicitacao_contrato_esconde_botao_aprovar_sem_evento(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk])
        )

        self.assertNotContains(response, 'name="acao" value="aprovar"', html=False)
        self.assertContains(response, "Cadastre ao menos um evento antes de aprovar esta solicitacao.")
        self.assertContains(response, 'name="acao" value="reprovar"', html=False)

    def test_detalhes_solicitacao_contrato_guarda_chuva_exibe_botao_aprovar_sem_evento(self):
        self.solicitacao_contrato.guarda_chuva = True
        self.solicitacao_contrato.save(update_fields=["guarda_chuva"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk])
        )

        self.assertContains(response, 'name="acao" value="aprovar"', html=False)
        self.assertNotContains(response, "Cadastre ao menos um evento antes de aprovar esta solicitacao.")

    def test_detalhes_solicitacao_contrato_exibe_observacao_da_minuta(self):
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            numero_contrato="MIN-OBS-CONTR-001",
            objeto="Objeto da contratação",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
            observacao="Observação importante da minuta de contratação",
        )
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))

        self.assertContains(response, "Observações da Minuta do Contrato")
        self.assertContains(response, "Observação importante da minuta de contratação")

    def test_detalhes_solicitacao_prospeccao_exibe_observacao_da_minuta(self):
        DocumentoContratoTerceiro.objects.create(
            solicitacao=self.solicitacao_prospeccao,
            numero_contrato="MIN-OBS-PROS-001",
            objeto="Objeto da prospecção",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("2345.67"),
            observacao="Observação importante da minuta de prospecção",
        )
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("detalhes_solicitacao", args=[self.solicitacao_prospeccao.pk]))

        self.assertContains(response, "Observações da Minuta do Contrato")
        self.assertContains(response, "Observação importante da minuta de prospecção")

    def test_diretoria_aprova_solicitacao_contratacao_e_cobre_gerencia_quando_ausencia_esta_marcada(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        Evento.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            empresa_terceira=self.fornecedor,
            descricao="Evento obrigatório contratação",
            data_prevista=date(2026, 5, 10),
            valor_previsto=Decimal("100.00"),
        )
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]),
            {"acao": "aprovar", "papel_avaliacao": "diretoria"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_gerente, "aprovado")
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_diretor, "aprovado")
        self.assertEqual(
            self.solicitacao_contrato.aprocacao_fornecedor_gerente_em,
            self.solicitacao_contrato.aprocacao_fornecedor_diretor_em,
        )

    def test_diretoria_aprova_contratacao_e_retorna_a_pagina_anterior(self):
        self.solicitacao_contrato.guarda_chuva = True
        self.solicitacao_contrato.save(update_fields=["guarda_chuva"])
        self.client.force_login(self.diretoria)
        detalhe_url = reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk])
        origem = reverse("home")

        page = self.client.get(detalhe_url, HTTP_REFERER="http://testserver" + origem)
        self.assertEqual(page.context["approval_next"], "http://testserver" + origem)
        response = self.client.post(
            detalhe_url,
            {"acao": "aprovar", "papel_avaliacao": "diretoria", "next": page.context["approval_next"]},
        )

        self.assertRedirects(response, "http://testserver" + origem, fetch_redirect_response=False)

    def test_diretoria_pode_avaliar_minuta_de_contratacao_como_gerencia_quando_ausencia_esta_marcada(self):
        # A etapa de planejamento pressupõe aprovação do fornecedor.
        self.solicitacao_contrato.status = "Fornecedor aprovado"
        self.solicitacao_contrato.save(update_fields=["status"])
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            numero_contrato="MIN-DIR-AUS-001",
            objeto="Objeto da contratação",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
            observacao="Observação visível no contrato desenvolvido",
            arquivo_contrato=SimpleUploadedFile(
                "minuta-contrato.pdf",
                b"%PDF-1.4 draft",
                content_type="application/pdf",
            ),
        )
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("detalhes_minuta_contrato", args=[self.solicitacao_contrato.pk]),
            {"acao": "aprovar"},
            follow=False,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.solicitacao_contrato.refresh_from_db()
        self.assertTrue(self.solicitacao_contrato.aprovacao_gerencia)
        self.assertFalse(self.solicitacao_contrato.reprovacao_gerencia)

    def test_detalhes_minuta_contrato_exibe_observacao_no_contrato_desenvolvido(self):
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            numero_contrato="MIN-OBS-DET-001",
            objeto="Objeto da contratação",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
            observacao="Observação visível no contrato desenvolvido",
        )
        self.client.force_login(self.gerente_contrato)

        response = self.client.get(reverse("detalhes_minuta_contrato", args=[self.solicitacao_contrato.pk]))

        self.assertContains(response, "Contrato Desenvolvido")
        self.assertContains(response, "Observações")
        self.assertContains(response, "Observação visível no contrato desenvolvido")

    def test_aprovar_solicitacao_prospeccao_exige_evento(self):
        self.solicitacao_prospeccao.status = "Solicitação de prospecção"
        self.solicitacao_prospeccao.aprovado = None
        self.solicitacao_prospeccao.save(update_fields=["status", "aprovado"])
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("aprovar_solicitacao", args=[self.solicitacao_prospeccao.pk, "aprovar"]),
            follow=True,
        )

        self.assertRedirects(response, reverse("detalhes_solicitacao", kwargs={"pk": self.solicitacao_prospeccao.pk}))
        self.solicitacao_prospeccao.refresh_from_db()
        self.assertIsNone(self.solicitacao_prospeccao.aprovado)
        self.assertContains(response, "Cadastre ao menos um evento antes de aprovar esta solicitação.")

    def test_aprovar_solicitacao_prospeccao_guarda_chuva_permite_sem_evento(self):
        self.solicitacao_prospeccao.status = "Solicitação de prospecção"
        self.solicitacao_prospeccao.aprovado = None
        self.solicitacao_prospeccao.guarda_chuva = True
        self.solicitacao_prospeccao.save(update_fields=["status", "aprovado", "guarda_chuva"])
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("aprovar_solicitacao", args=[self.solicitacao_prospeccao.pk, "aprovar"]),
            follow=True,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"))
        self.solicitacao_prospeccao.refresh_from_db()
        self.assertTrue(self.solicitacao_prospeccao.aprovado)
        self.assertEqual(self.solicitacao_prospeccao.status, "Aprovada pelo suprimento")
        self.assertNotContains(response, "Cadastre ao menos um evento antes de aprovar esta solicitação.")

    def test_detalhes_solicitacao_prospeccao_esconde_botao_aprovar_sem_evento(self):
        self.solicitacao_prospeccao.status = "Solicitação de prospecção"
        self.solicitacao_prospeccao.aprovado = None
        self.solicitacao_prospeccao.save(update_fields=["status", "aprovado"])
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("detalhes_solicitacao", kwargs={"pk": self.solicitacao_prospeccao.pk})
        )

        self.assertNotContains(
            response,
            reverse("aprovar_solicitacao", args=[self.solicitacao_prospeccao.pk, "aprovar"]),
            html=False,
        )
        self.assertContains(response, "Cadastre ao menos um evento antes de aprovar esta solicitacao.")
        self.assertContains(
            response,
            reverse("aprovar_solicitacao", args=[self.solicitacao_prospeccao.pk, "reprovar"]),
            html=False,
        )

    def test_detalhes_solicitacao_prospeccao_guarda_chuva_exibe_botao_aprovar_sem_evento(self):
        self.solicitacao_prospeccao.status = "Solicitação de prospecção"
        self.solicitacao_prospeccao.aprovado = None
        self.solicitacao_prospeccao.guarda_chuva = True
        self.solicitacao_prospeccao.save(update_fields=["status", "aprovado", "guarda_chuva"])
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("detalhes_solicitacao", kwargs={"pk": self.solicitacao_prospeccao.pk})
        )

        self.assertContains(
            response,
            reverse("aprovar_solicitacao", args=[self.solicitacao_prospeccao.pk, "aprovar"]),
            html=False,
        )
        self.assertNotContains(response, "Cadastre ao menos um evento antes de aprovar esta solicitacao.")

    def test_detalhes_solicitacao_contrato_reprovacao_sem_justificativa_redireciona_para_mesma_tela(self):
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]),
            {"acao": "reprovar", "justificativa": ""},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )

    def test_reprovacao_da_solicitacao_contratacao_notifica_lider_e_retorna_para_etapa_inicial(self):
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]),
            {"acao": "reprovar", "justificativa": "Necessário revisar premissas da contratação."},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.status, "Solicitação de contratação")
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_diretor, "reprovado")
        self.assertEqual(self.solicitacao_contrato.justificativa_diretoria, "Necessário revisar premissas da contratação.")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.lider.email])

    def test_lider_pode_editar_solicitacao_contratacao_com_fornecedor_reprovado(self):
        self.solicitacao_contrato.aprovacao_fornecedor_gerente = "reprovado"
        self.solicitacao_contrato.aprovacao_fornecedor_diretor = "reprovado"
        self.solicitacao_contrato.justificativa_gerencia = "Revisar escopo."
        self.solicitacao_contrato.justificativa_diretoria = "Revisar valor."
        self.solicitacao_contrato.save(
            update_fields=[
                "aprovacao_fornecedor_gerente",
                "aprovacao_fornecedor_diretor",
                "justificativa_gerencia",
                "justificativa_diretoria",
            ]
        )

        self.assertTrue(can_user_adjust_rejected_contract_request(self.lider, self.solicitacao_contrato))
        self.client.force_login(self.lider)

        response = self.client.get(reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("editar_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))
        self.assertContains(response, reverse("reenviar_solicitacao_contrato_aprovacao", args=[self.solicitacao_contrato.pk]))

        response = self.client.post(
            reverse("editar_solicitacao_contrato", args=[self.solicitacao_contrato.pk]),
            {
                "contrato": self.contrato_base.pk,
                "fornecedor_escolhido": self.fornecedor.pk,
                "coordenador": self.coordenador.pk,
                "descricao": "Escopo ajustado pelo solicitante",
                "justificativa_fornecedor_escolhido": "Fornecedor mantido após revisão",
                "previsto_no_orcamento": "on",
                "requisitos": "Observações ajustadas",
                "data_inicio": "01-05-2026",
                "data_fim": "01-06-2026",
                "valor_disponivel": "1.500,00",
                "valor_vendido": "2.000,00",
                "forma_pagamento": "30",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.descricao, "Escopo ajustado pelo solicitante")
        self.assertEqual(self.solicitacao_contrato.valor_vendido, Decimal("2000.00"))

    def test_suprimento_pode_editar_solicitacao_contratacao_em_qualquer_etapa(self):
        self.solicitacao_contrato.status = "Aprovação Final"
        self.solicitacao_contrato.aprovacao_fornecedor_gerente = "aprovado"
        self.solicitacao_contrato.aprovacao_fornecedor_diretor = "aprovado"
        self.solicitacao_contrato.save(
            update_fields=[
                "status",
                "aprovacao_fornecedor_gerente",
                "aprovacao_fornecedor_diretor",
            ]
        )

        self.assertTrue(can_user_edit_contract_request(self.suprimento, self.solicitacao_contrato))
        self.assertFalse(can_user_adjust_rejected_contract_request(self.suprimento, self.solicitacao_contrato))
        self.client.force_login(self.suprimento)

        detail_response = self.client.get(reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))

        self.assertEqual(detail_response.status_code, 200)
        self.assertContains(detail_response, reverse("editar_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))
        self.assertNotContains(detail_response, reverse("reenviar_solicitacao_contrato_aprovacao", args=[self.solicitacao_contrato.pk]))

        list_response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(list_response.status_code, 200)
        self.assertContains(list_response, reverse("editar_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))

        edit_response = self.client.post(
            reverse("editar_solicitacao_contrato", args=[self.solicitacao_contrato.pk]),
            {
                "contrato": self.contrato_base.pk,
                "fornecedor_escolhido": self.fornecedor.pk,
                "coordenador": self.coordenador.pk,
                "descricao": "Escopo ajustado pelo suprimento",
                "justificativa_fornecedor_escolhido": "Fornecedor mantido",
                "previsto_no_orcamento": "on",
                "requisitos": "Observações do suprimento",
                "data_inicio": "01-05-2026",
                "data_fim": "01-06-2026",
                "valor_disponivel": "1.750,00",
                "valor_vendido": "2.250,00",
                "forma_pagamento": "60",
            },
            follow=False,
        )

        self.assertRedirects(
            edit_response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.descricao, "Escopo ajustado pelo suprimento")
        self.assertEqual(self.solicitacao_contrato.valor_disponivel, Decimal("1750.00"))

    def test_lider_reenvia_solicitacao_contratacao_para_aprovacao_apos_ajustes(self):
        self.solicitacao_contrato.aprovacao_fornecedor_gerente = "reprovado"
        self.solicitacao_contrato.aprovacao_fornecedor_diretor = "reprovado"
        self.solicitacao_contrato.justificativa_gerencia = "Revisar escopo."
        self.solicitacao_contrato.justificativa_diretoria = "Revisar valor."
        self.solicitacao_contrato.save(
            update_fields=[
                "aprovacao_fornecedor_gerente",
                "aprovacao_fornecedor_diretor",
                "justificativa_gerencia",
                "justificativa_diretoria",
            ]
        )
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("reenviar_solicitacao_contrato_aprovacao", args=[self.solicitacao_contrato.pk]),
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_gerente, "pendente")
        self.assertEqual(self.solicitacao_contrato.aprovacao_fornecedor_diretor, "pendente")
        self.assertIsNone(self.solicitacao_contrato.justificativa_gerencia)
        self.assertIsNone(self.solicitacao_contrato.justificativa_diretoria)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("reenviada para aprovação", mail.outbox[0].subject)

    def test_avaliar_minuta_contrato_sem_documento_nao_avanca_fluxo(self):
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("detalhes_minuta_contrato", args=[self.solicitacao_contrato.pk]),
            {"acao": "aprovar"},
            follow=False,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.solicitacao_contrato.refresh_from_db()
        self.assertFalse(self.solicitacao_contrato.aprovacao_gerencia)
        self.assertEqual(self.solicitacao_contrato.status, "Solicitação de contratação")
        self.assertEqual(len(mail.outbox), 0)

    def test_formulario_de_contratacao_aceita_valor_vendido_opcional(self):
        form = SolicitacaoContratoForm(
            data={
                "fornecedor_escolhido": self.fornecedor.pk,
                "contrato": self.contrato_base.pk,
                "coordenador": self.coordenador.pk,
                "descricao": "Solicitação com valor vendido",
                "requisitos": "Requisitos mínimos",
                "previsto_no_orcamento": "",
                "justificativa_fornecedor_escolhido": "Fornecedor conhecido",
                "valor_disponivel": "",
                "valor_vendido": "2.500,00",
                "data_inicio": "01-05-2026",
                "data_fim": "01-06-2026",
                "cronograma": "",
                "forma_pagamento": "30",
                "justificativa_orcamento": "Sem orçamento definido",
            },
            user=self.gerente_lider,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["valor_vendido"], Decimal("2500.00"))

    def test_forma_pagamento_de_contratacao_e_guarda_chuva_exibe_opcoes_textuais_primeiro(self):
        expected_first_options = [
            ("conforme_pagamento_cliente", "Conforme Pagamento do Cliente"),
            ("conforme_medicao_aprovada", "Conforme Medição Aprovada"),
        ]

        contratacao_form = SolicitacaoContratoForm(user=self.gerente_lider)
        guarda_chuva_form = SolicitacaoGuardaChuvaForm(user=self.gerente_lider)

        self.assertEqual(list(contratacao_form.fields["forma_pagamento"].choices)[1:3], expected_first_options)
        self.assertEqual(list(guarda_chuva_form.fields["forma_pagamento"].choices)[1:3], expected_first_options)

    def test_nova_solicitacao_contratacao_salva_proposta_tecnica_opcional(self):
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("nova_solicitacao_contrato"),
            {
                "fornecedor_escolhido": self.fornecedor.pk,
                "contrato": self.contrato_base.pk,
                "coordenador": self.coordenador.pk,
                "descricao": "Solicitação com proposta técnica",
                "requisitos": "Observações da contratação",
                "previsto_no_orcamento": "",
                "justificativa_fornecedor_escolhido": "Fornecedor qualificado",
                "valor_disponivel": "",
                "valor_vendido": "",
                "data_inicio": "01-05-2026",
                "data_fim": "01-06-2026",
                "forma_pagamento": "30",
                "justificativa_orcamento": "Sem planejamento",
                "proposta_tecnica": SimpleUploadedFile(
                    "proposta_tecnica.pdf",
                    b'%PDF-1.4\nconteudo proposta tecnica',
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        solicitacao = SolicitacaoContrato.objects.latest("id")
        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": solicitacao.pk}),
            fetch_redirect_response=False,
        )
        self.assertTrue(solicitacao.proposta_tecnica)
        self.assertIn("proposta_tecnica", solicitacao.proposta_tecnica.name)

    def test_nova_solicitacao_guarda_chuva_salva_proposta_tecnica_opcional(self):
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("nova_solicitacao_guarda_chuva"),
            {
                "fornecedor_escolhido": self.fornecedor.pk,
                "coordenador": self.coordenador.pk,
                "descricao": "Guarda-chuva com proposta técnica",
                "requisitos": "Observações da contratação",
                "previsto_no_orcamento": "",
                "justificativa_fornecedor_escolhido": "Fornecedor recorrente",
                "valor_disponivel": "",
                "valor_vendido": "",
                "data_inicio": "01-05-2026",
                "data_fim": "01-06-2026",
                "forma_pagamento": "30",
                "justificativa_orcamento": "Sem planejamento",
                "proposta_tecnica": SimpleUploadedFile(
                    "proposta_tecnica_guarda.pdf",
                    b'%PDF-1.4\nconteudo proposta tecnica guarda',
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        solicitacao = SolicitacaoContrato.objects.latest("id")
        self.assertTrue(solicitacao.guarda_chuva)
        self.assertTrue(solicitacao.proposta_tecnica)
        self.assertIn("proposta_tecnica_guarda", solicitacao.proposta_tecnica.name)

    def test_cadastrar_minuta_contrato_cria_documento_para_solicitacao_contrato(self):
        # A etapa de planejamento pressupõe aprovação do fornecedor.
        self.solicitacao_contrato.status = "Fornecedor aprovado"
        self.solicitacao_contrato.save(update_fields=["status"])
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_minuta_contrato", args=[self.solicitacao_contrato.pk]),
            {
                "numero_contrato": "MIN-CONTR-001",
                "objeto": "Objeto da contratação",
                "valor_total": "1.500,00",
                "observacao": "Minuta inicial",
            },
            follow=False,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        documento = self.solicitacao_contrato.minuta_contrato
        self.assertEqual(documento.numero_contrato, "MIN-CONTR-001")
        self.assertEqual(documento.prazo_inicio, date(2026, 5, 1))
        self.assertEqual(documento.prazo_fim, date(2026, 6, 1))
        self.assertEqual(documento.valor_total, Decimal("1500.00"))
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.status, "Planejamento do Contrato")

    def test_cadastrar_minuta_contrato_com_bm_vazio_mantem_botao_para_inserir_bm(self):
        # A etapa de planejamento pressupõe aprovação do fornecedor.
        self.solicitacao_contrato.status = "Fornecedor aprovado"
        self.solicitacao_contrato.save(update_fields=["status"])
        DocumentoBM.objects.create(solicitacao_contrato=self.solicitacao_contrato)
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_minuta_contrato", args=[self.solicitacao_contrato.pk]),
            {
                "numero_contrato": "MIN-CONTR-BM-VAZIO-001",
                "objeto": "Objeto da contratação",
                "valor_total": "1.500,00",
                "observacao": "Minuta inicial",
                "arquivo_contrato": SimpleUploadedFile(
                    "minuta-contrato.pdf",
                    b"%PDF-1.4 draft",
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.status, "Planejamento do Contrato")

        response = self.client.get(reverse("lista_solicitacoes"))
        self.assertContains(response, "Inserir Minuta do BM")
        self.assertContains(response, reverse("inserir_minuta_bm_contrato", args=[self.solicitacao_contrato.pk]))

        response = self.client.get(reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk]))
        self.assertContains(response, "Inserir Minuta do BM")
        self.assertContains(response, reverse("inserir_minuta_bm_contrato", args=[self.solicitacao_contrato.pk]))

    def test_cadastrar_minuta_contrato_guarda_chuva_envia_para_aprovacao_final_sem_bm(self):
        # A etapa de planejamento pressupõe aprovação do fornecedor.
        self.solicitacao_contrato.status = "Fornecedor aprovado"
        self.solicitacao_contrato.save(update_fields=["status"])
        self.solicitacao_contrato.guarda_chuva = True
        self.solicitacao_contrato.save(update_fields=["guarda_chuva"])
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_minuta_contrato", args=[self.solicitacao_contrato.pk]),
            {
                "numero_contrato": "MIN-CONTR-GC-001",
                "objeto": "Objeto da contratação guarda-chuva",
                "valor_total": "1.500,00",
                "observacao": "Minuta guarda-chuva",
                "arquivo_contrato": SimpleUploadedFile(
                    "minuta-guarda-chuva.pdf",
                    b"%PDF-1.4 draft",
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.status, "Aprovação Final")

    def test_inserir_minuta_bm_contratacao_com_contrato_existente_envia_para_aprovacao_final(self):
        # A etapa de planejamento pressupõe aprovação do fornecedor.
        self.solicitacao_contrato.status = "Fornecedor aprovado"
        self.solicitacao_contrato.save(update_fields=["status"])
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            numero_contrato="MIN-CONTR-BM-001",
            objeto="Objeto da contratação",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
            arquivo_contrato=SimpleUploadedFile(
                "minuta-contrato.pdf",
                b"%PDF-1.4 draft",
                content_type="application/pdf",
            ),
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("inserir_minuta_bm_contrato", args=[self.solicitacao_contrato.pk]),
            {
                "minuta_boletim": SimpleUploadedFile(
                    "minuta-bm.xlsx",
                    xlsx_fixture(),
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ),
            },
            follow=False,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.status, "Aprovação Final")
        self.assertIn("diretoria", get_responsible_groups_for_sla_item(self.solicitacao_contrato))

    def test_cadastrar_minuta_contrato_notifica_gerente_sem_email_para_diretoria_quando_ausente(self):
        # A etapa de planejamento pressupõe aprovação do fornecedor.
        self.solicitacao_contrato.status = "Fornecedor aprovado"
        self.solicitacao_contrato.save(update_fields=["status"])
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        mail.outbox = []
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_minuta_contrato", args=[self.solicitacao_contrato.pk]),
            {
                "numero_contrato": "MIN-CONTR-EMAIL-001",
                "objeto": "Objeto da contratação",
                "valor_total": "1.500,00",
                "observacao": "Minuta inicial",
                "arquivo_contrato": SimpleUploadedFile(
                    "minuta-contrato.pdf",
                    b"%PDF-1.4 draft",
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Foi anexado uma nova minuta de contrato")
        self.assertCountEqual(mail.outbox[0].to, [self.gerente_contrato.email])
        self.assertNotIn(self.diretoria.email, mail.outbox[0].to)

    def test_cadastrar_contrato_cria_documento_para_solicitacao_prospeccao(self):
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_contrato", args=[self.solicitacao_prospeccao.pk]),
            {
                "numero_contrato": "MIN-PROS-001",
                "objeto": "Objeto da prospecção",
                "valor_total": "2.345,67",
                "observacao": "Contrato de prospecção",
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao", kwargs={"pk": self.solicitacao_prospeccao.pk}),
            fetch_redirect_response=False,
        )
        documento = self.solicitacao_prospeccao.contrato_relacionado
        self.assertEqual(documento.numero_contrato, "MIN-PROS-001")
        self.assertEqual(documento.prazo_inicio, date(2026, 5, 1))
        self.assertEqual(documento.prazo_fim, date(2026, 6, 1))
        self.assertEqual(documento.valor_total, Decimal("2345.67"))

    def test_cadastrar_contrato_com_bm_vazio_mantem_planejamento(self):
        DocumentoBM.objects.create(solicitacao=self.solicitacao_prospeccao)
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_contrato", args=[self.solicitacao_prospeccao.pk]),
            {
                "numero_contrato": "MIN-PROS-BM-VAZIO-001",
                "objeto": "Objeto da prospecção",
                "valor_total": "2.345,67",
                "observacao": "Contrato de prospecção",
                "arquivo_contrato": SimpleUploadedFile(
                    "minuta.pdf",
                    b"%PDF-1.4 draft",
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao", kwargs={"pk": self.solicitacao_prospeccao.pk}),
            fetch_redirect_response=False,
        )
        self.solicitacao_prospeccao.refresh_from_db()
        self.assertEqual(self.solicitacao_prospeccao.status, "Planejamento do Contrato")

    def test_cadastrar_contrato_com_minuta_notifica_gerente_sem_email_para_diretoria_quando_ausente(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        mail.outbox = []
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("cadastrar_contrato", args=[self.solicitacao_prospeccao.pk]),
            {
                "numero_contrato": "MIN-PROS-EMAIL-001",
                "objeto": "Objeto da prospecção",
                "valor_total": "2.345,67",
                "observacao": "Contrato de prospecção",
                "arquivo_contrato": SimpleUploadedFile(
                    "minuta.pdf",
                    b"%PDF-1.4 draft",
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Foi anexado uma nova minuta de contrato")
        self.assertCountEqual(mail.outbox[0].to, [self.gerente_contrato.email])
        self.assertNotIn(self.diretoria.email, mail.outbox[0].to)

    def test_cadastrar_contrato_com_apenas_arquivo_assinado_nao_envia_email_de_nova_minuta(self):
        self.solicitacao_prospeccao.aprovacao_gerencia = True
        self.solicitacao_prospeccao.status = "Aguardando Arquivos Assinados"
        self.solicitacao_prospeccao.save(update_fields=["aprovacao_gerencia", "status"])
        DocumentoBM.objects.create(
            solicitacao=self.solicitacao_prospeccao,
            status_gerente="aprovado",
            minuta_boletim=SimpleUploadedFile("bm.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao=self.solicitacao_prospeccao,
            numero_contrato="MIN-PROS-ASS-001",
            objeto="Objeto da prospecção",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("2345.67"),
            arquivo_contrato=SimpleUploadedFile("minuta.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        PropostaFornecedor.objects.create(
            solicitacao=self.solicitacao_prospeccao,
            fornecedor=self.fornecedor,
            condicao_pagamento="30",
        )
        mail.outbox = []

        self.client.force_login(self.suprimento)
        response = self.client.post(
            reverse("cadastrar_contrato", args=[self.solicitacao_prospeccao.pk]),
            {
                "numero_contrato": "MIN-PROS-ASS-001",
                "objeto": "Objeto da prospecção",
                "valor_total": "2.345,67",
                "observacao": "Contrato assinado",
                "arquivo_contrato_assinado": SimpleUploadedFile(
                    "contrato-assinado.pdf",
                    b"%PDF-1.4 signed",
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertNotIn(
            "Foi anexado uma nova minuta de contrato",
            [email.subject for email in mail.outbox],
        )

    def test_cadastrar_minuta_contrato_com_apenas_arquivo_assinado_nao_envia_email_de_nova_minuta(self):
        self.solicitacao_contrato.aprovacao_gerencia = True
        self.solicitacao_contrato.status = "Aguardando Arquivos Assinados"
        self.solicitacao_contrato.save(update_fields=["aprovacao_gerencia", "status"])
        DocumentoBM.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            status_gerente="aprovado",
            minuta_boletim=SimpleUploadedFile("bm-contrato.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            numero_contrato="MIN-CONTR-ASS-001",
            objeto="Objeto da contratação",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
            arquivo_contrato=SimpleUploadedFile("minuta-contrato.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        PropostaFornecedor.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            fornecedor=self.fornecedor,
            condicao_pagamento="30",
        )
        mail.outbox = []

        self.client.force_login(self.suprimento)
        response = self.client.post(
            reverse("cadastrar_minuta_contrato", args=[self.solicitacao_contrato.pk]),
            {
                "numero_contrato": "MIN-CONTR-ASS-001",
                "objeto": "Objeto da contratação",
                "valor_total": "1.500,00",
                "observacao": "Contrato assinado",
                "arquivo_contrato_assinado": SimpleUploadedFile(
                    "contrato-contratacao-assinado.pdf",
                    b"%PDF-1.4 signed",
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertNotIn(
            "Foi anexado uma nova minuta de contrato",
            [email.subject for email in mail.outbox],
        )

    def test_cadastrar_minuta_bm_contrato_guarda_chuva_redireciona_sem_permitir_upload(self):
        self.solicitacao_contrato.guarda_chuva = True
        self.solicitacao_contrato.save(update_fields=["guarda_chuva"])
        self.client.force_login(self.suprimento)

        response = self.client.get(
            reverse("inserir_minuta_bm_contrato", args=[self.solicitacao_contrato.pk]),
            follow=True,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao_contrato", kwargs={"pk": self.solicitacao_contrato.pk}),
        )
        self.assertContains(response, "Solicitações guarda-chuva não exigem minuta de BM.")

    def test_upload_contrato_assinado_guarda_chuva_finaliza_solicitacao_sem_nova_aprovacao(self):
        self.solicitacao_contrato.guarda_chuva = True
        self.solicitacao_contrato.aprovacao_gerencia = True
        self.solicitacao_contrato.status = "Aguardando Arquivos Assinados"
        self.solicitacao_contrato.save(update_fields=["guarda_chuva", "aprovacao_gerencia", "status"])
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            numero_contrato="GC-FINAL-001",
            objeto="Objeto guarda-chuva final",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
            arquivo_contrato=SimpleUploadedFile("minuta-gc.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        PropostaFornecedor.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            fornecedor=self.fornecedor,
            condicao_pagamento="30",
        )

        self.client.force_login(self.suprimento)
        response = self.client.post(
            reverse("cadastrar_minuta_contrato", args=[self.solicitacao_contrato.pk]),
            {
                "numero_contrato": "GC-FINAL-001",
                "objeto": "Objeto guarda-chuva final",
                "valor_total": "1.500,00",
                "observacao": "Contrato assinado final",
                "arquivo_contrato_assinado": SimpleUploadedFile(
                    "contrato-guarda-chuva-final.pdf",
                    b"%PDF-1.4 signed",
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.status, "Onboarding")
        self.assertTrue(self.solicitacao_contrato.aprovacao_gerencia)
        contrato = ContratoTerceiros.objects.get(solicitacao=self.solicitacao_contrato)
        self.assertTrue(contrato.guarda_chuva)

    def test_detalhes_solicitacao_contratacao_exibe_botoes_de_avaliacao_de_minutas_para_gerente_contrato(self):
        documento_bm = DocumentoBM.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            status_gerente="pendente",
            minuta_boletim=SimpleUploadedFile("bm-detalhes.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            numero_contrato="MIN-DET-001",
            objeto="Objeto da contratação",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
        )

        self.client.force_login(self.gerente_contrato)
        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk])
        )

        self.assertContains(response, reverse("detalhe_bm_contrato", args=[documento_bm.pk]))
        self.assertContains(response, "Avaliar Minuta BM")
        self.assertContains(
            response,
            reverse("detalhes_minuta_contrato", args=[self.solicitacao_contrato.pk]),
        )
        self.assertContains(response, "Avaliar Contrato")

    def test_detalhes_solicitacao_contratacao_exibe_botoes_de_minutas_para_diretoria_quando_gerente_ausente(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        documento_bm = DocumentoBM.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            status_gerente="pendente",
            minuta_boletim=SimpleUploadedFile("bm-diretoria.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            numero_contrato="MIN-DET-DIR-001",
            objeto="Objeto da contratação",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
        )
        self.solicitacao_contrato.status = "Aprovação Final"
        self.solicitacao_contrato.save(update_fields=["status"])

        self.client.force_login(self.diretoria)
        response = self.client.get(
            reverse("detalhes_solicitacao_contrato", args=[self.solicitacao_contrato.pk])
        )

        self.assertContains(response, reverse("detalhe_bm_contrato", args=[documento_bm.pk]))
        self.assertContains(response, "Avaliar Minuta BM")
        self.assertContains(
            response,
            reverse("detalhes_minuta_contrato", args=[self.solicitacao_contrato.pk]),
        )
        self.assertContains(response, "Avaliar Contrato")

    def test_lista_solicitacoes_exibe_botoes_de_minutas_para_diretoria_quando_gerente_ausente(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        documento_bm = DocumentoBM.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            status_gerente="pendente",
            minuta_boletim=SimpleUploadedFile("bm-lista.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            numero_contrato="MIN-LISTA-DIR-001",
            objeto="Objeto da contratação",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
            arquivo_contrato=SimpleUploadedFile("minuta-lista-dir.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        self.solicitacao_contrato.status = "Aprovação Final"
        self.solicitacao_contrato.save(update_fields=["status"])

        self.client.force_login(self.diretoria)
        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertContains(response, reverse("detalhe_bm_contrato", args=[documento_bm.pk]))
        self.assertContains(response, "Avaliar Minuta BM")
        self.assertContains(
            response,
            reverse("detalhes_minuta_contrato", args=[self.solicitacao_contrato.pk]),
        )
        self.assertContains(response, "Avaliar Contrato")

    def test_fluxo_contratacao_notifica_suprimento_para_inserir_contrato_assinado_apos_duas_aprovacoes(self):
        # A etapa de planejamento pressupõe aprovação do fornecedor.
        self.solicitacao_contrato.status = "Fornecedor aprovado"
        self.solicitacao_contrato.save(update_fields=["status"])
        documento_bm = DocumentoBM.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            status_gerente="pendente",
            minuta_boletim=SimpleUploadedFile("bm-fluxo.pdf", b"%PDF-1.4", content_type="application/pdf"),
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            numero_contrato="MIN-SIGNED-NOTIFY-001",
            arquivo_contrato=SimpleUploadedFile("minuta.pdf", b"%PDF-1.4 draft", content_type="application/pdf"),
            objeto="Objeto da contratação",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
        )
        mail.outbox = []

        self.client.force_login(self.gerente_contrato)
        response_contrato = self.client.post(
            reverse("detalhes_minuta_contrato", args=[self.solicitacao_contrato.pk]),
            {"acao": "aprovar"},
            follow=False,
        )
        self.assertEqual(response_contrato.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)

        response_bm = self.client.post(
            reverse("detalhe_bm_contrato", args=[documento_bm.pk]),
            {"acao": "aprovar"},
            follow=False,
        )

        self.assertEqual(response_bm.status_code, 302)
        self.solicitacao_contrato.refresh_from_db()
        self.assertEqual(self.solicitacao_contrato.status, get_signed_files_pending_status())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Inserir arquivos assinados", mail.outbox[0].subject)
        self.assertIn(self.suprimento.email, mail.outbox[0].to)


class AutomaticContractCreationTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.lider = self.create_user("liderauto", "lider_contrato")
        self.gerente_contrato = self.create_user("gcauto", "gerente_contrato")
        self.suprimento = self.create_user("supauto", "suprimento")
        self.diretoria = self.create_user("dirauto", "diretoria")
        self.gerente_tecnico = self.create_user("gtauto", "gerente_lider")
        self.coordenador = self.create_user("coordauto", "coordenador")
        self.coordenador.centros.add(self.centro)
        self.gerente_tecnico.centros.add(self.centro)
        self.contrato_base = self.create_contract(
            codigo="PRJ-AUTO",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.fornecedor = self.create_supplier(nome="Fornecedor Auto")
        self.signed_pdf = SimpleUploadedFile(
            "assinado.pdf",
            b"%PDF-1.4 signed file",
            content_type="application/pdf",
        )

    def test_criar_contrato_se_aprovado_gera_contrato_para_prospeccao(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.fornecedor,
            descricao="Prospecção aprovada",
            status="Aprovação Final",
            aprovacao_gerencia=True,
        )
        DocumentoBM.objects.create(
            solicitacao=solicitacao,
            status_gerente="aprovado",
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao=solicitacao,
            numero_contrato="AUTO-PROS-001",
            objeto="Objeto automático",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("3210.00"),
            arquivo_contrato_assinado=SimpleUploadedFile(
                "contrato-assinado.pdf",
                b"%PDF-1.4 contract signed",
                content_type="application/pdf",
            ),
        )
        PropostaFornecedor.objects.create(
            solicitacao=solicitacao,
            fornecedor=self.fornecedor,
            condicao_pagamento="30",
        )
        evento = Evento.objects.create(
            prospeccao=solicitacao,
            empresa_terceira=self.fornecedor,
            descricao="Entrega prospecção",
            data_prevista=date(2026, 5, 10),
            valor_previsto=Decimal("100.00"),
        )

        contrato = criar_contrato_se_aprovado(solicitacao)

        self.assertIsNotNone(contrato)
        self.assertEqual(contrato.prospeccao, solicitacao)
        self.assertEqual(contrato.empresa_terceira, self.fornecedor)
        self.assertEqual(contrato.num_contrato, "AUTO-PROS-001")
        self.assertEqual(contrato.valor_total, Decimal("3210.00"))
        self.assertEqual(contrato.status, "ativo")
        self.assertIn("contratos/assinados/", str(contrato.num_contrato_arquivo))
        solicitacao.refresh_from_db()
        self.assertEqual(solicitacao.status, "Onboarding")
        evento.refresh_from_db()
        self.assertEqual(evento.contrato_terceiro, contrato)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox[0].subject,
            f"Processo concluido - Contrato gerado para {self.contrato_base.cod_projeto}",
        )
        self.assertCountEqual(
            mail.outbox[0].to,
            [
                self.suprimento.email,
                self.gerente_contrato.email,
                self.gerente_tecnico.email,
                self.coordenador.email,
                self.lider.email,
            ],
        )
        self.assertNotIn(self.diretoria.email, mail.outbox[0].to)

    def test_criar_contrato_se_aprovado_minuta_gera_contrato_para_contratacao(self):
        solicitacao = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.fornecedor,
            descricao="Contratação aprovada",
            status="Aprovação Final",
            aprovacao_gerencia=True,
            guarda_chuva=True,
            valor_provisionado=Decimal("4567.00"),
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=solicitacao,
            numero_contrato="AUTO-CONTR-001",
            objeto="Objeto contratação",
            prazo_inicio=date(2026, 7, 1),
            prazo_fim=date(2026, 8, 1),
            valor_total=Decimal("4567.00"),
            arquivo_contrato_assinado=SimpleUploadedFile(
                "contrato-assinado-contratacao.pdf",
                b"%PDF-1.4 contract signed contratacao",
                content_type="application/pdf",
            ),
        )
        PropostaFornecedor.objects.create(
            solicitacao_contrato=solicitacao,
            fornecedor=self.fornecedor,
            condicao_pagamento="60",
        )
        evento = Evento.objects.create(
            solicitacao_contrato=solicitacao,
            empresa_terceira=self.fornecedor,
            descricao="Entrega contratação",
            data_prevista=date(2026, 7, 10),
            valor_previsto=Decimal("100.00"),
        )

        contrato = criar_contrato_se_aprovado_minuta(solicitacao)

        self.assertIsNotNone(contrato)
        self.assertEqual(contrato.solicitacao, solicitacao)
        self.assertEqual(contrato.empresa_terceira, self.fornecedor)
        self.assertEqual(contrato.num_contrato, "AUTO-CONTR-001")
        self.assertTrue(contrato.guarda_chuva)
        self.assertEqual(contrato.valor_total, Decimal("4567.00"))
        self.assertIn("contratos/assinados/", str(contrato.num_contrato_arquivo))
        solicitacao.refresh_from_db()
        self.assertEqual(solicitacao.status, "Onboarding")
        evento.refresh_from_db()
        self.assertEqual(evento.contrato_terceiro, contrato)
        self.assertEqual(len(mail.outbox), 1)
        self.assertCountEqual(
            mail.outbox[0].to,
            [
                self.suprimento.email,
                self.gerente_contrato.email,
                self.gerente_tecnico.email,
                self.coordenador.email,
                self.lider.email,
            ],
        )
        self.assertNotIn(self.diretoria.email, mail.outbox[0].to)

    def test_aprovacao_minuta_guarda_chuva_sem_contrato_assinado_envia_para_arquivos_assinados(self):
        solicitacao = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.fornecedor,
            descricao="Guarda-chuva aguardando assinatura",
            status="Planejamento do Contrato",
            guarda_chuva=True,
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=solicitacao,
            numero_contrato="AUTO-CONTR-PEND-001",
            objeto="Objeto contratação",
            prazo_inicio=date(2026, 7, 1),
            prazo_fim=date(2026, 8, 1),
            valor_total=Decimal("4567.00"),
            arquivo_contrato=SimpleUploadedFile(
                "minuta-contrato.pdf",
                b"%PDF-1.4 contract draft",
                content_type="application/pdf",
            ),
        )
        mail.outbox = []
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("detalhes_minuta_contrato", args=[solicitacao.pk]),
            {"acao": "aprovar"},
            follow=True,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"))
        solicitacao.refresh_from_db()
        self.assertTrue(solicitacao.aprovacao_gerencia)
        self.assertEqual(solicitacao.status, "Aguardando Arquivos Assinados")
        self.assertTrue(
            any("Inserir arquivos assinados" in email.subject for email in mail.outbox)
        )

    def test_criar_contrato_se_aprovado_aguarda_arquivos_assinados(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.fornecedor,
            descricao="Prospecção aguardando assinaturas",
            status="Aprovação Final",
            aprovacao_gerencia=True,
        )
        DocumentoBM.objects.create(solicitacao=solicitacao, status_gerente="aprovado")
        DocumentoContratoTerceiro.objects.create(
            solicitacao=solicitacao,
            numero_contrato="AUTO-PEND-001",
            objeto="Objeto pendente",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1000.00"),
        )

        contrato = criar_contrato_se_aprovado(solicitacao)

        self.assertIsNone(contrato)
        solicitacao.refresh_from_db()
        self.assertEqual(solicitacao.status, get_signed_files_pending_status())

    def test_upload_do_contrato_assinado_conclui_criacao_do_contrato(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.fornecedor,
            descricao="Fluxo com assinados",
            status=get_signed_files_pending_status(),
            aprovacao_gerencia=True,
            data_inicio=date(2026, 5, 1),
            data_fim=date(2026, 6, 1),
        )
        DocumentoBM.objects.create(
            solicitacao=solicitacao,
            status_gerente="aprovado",
            minuta_boletim=SimpleUploadedFile("bm.pdf", b"%PDF-1.4 bm", content_type="application/pdf"),
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao=solicitacao,
            numero_contrato="AUTO-UP-001",
            objeto="Objeto upload",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
            arquivo_contrato=SimpleUploadedFile("contrato.pdf", b"%PDF-1.4 contrato", content_type="application/pdf"),
        )
        PropostaFornecedor.objects.create(
            solicitacao=solicitacao,
            fornecedor=self.fornecedor,
            condicao_pagamento="30",
        )

        self.client.force_login(self.suprimento)
        response_contrato = self.client.post(
            reverse("cadastrar_contrato", args=[solicitacao.pk]),
            {
                "numero_contrato": "AUTO-UP-001",
                "objeto": "Objeto upload",
                "valor_total": "1.500,00",
                "observacao": "",
                "arquivo_contrato_assinado": SimpleUploadedFile(
                    "contrato-final.pdf",
                    b"%PDF-1.4 final contrato",
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )
        self.assertEqual(response_contrato.status_code, 302)
        solicitacao.refresh_from_db()
        contrato = ContratoTerceiros.objects.get(prospeccao=solicitacao)
        self.assertEqual(solicitacao.status, "Onboarding")
        self.assertIn("contratos/assinados/", str(contrato.num_contrato_arquivo))

    def test_reenvio_de_contrato_assinado_conclui_prospeccao_com_contrato_existente(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.fornecedor,
            descricao="Prospecção com contrato existente",
            status=get_signed_files_pending_status(),
            aprovacao_gerencia=True,
            data_inicio=date(2026, 5, 1),
            data_fim=date(2026, 6, 1),
        )
        DocumentoBM.objects.create(solicitacao=solicitacao, status_gerente="aprovado")
        DocumentoContratoTerceiro.objects.create(
            solicitacao=solicitacao,
            numero_contrato="AUTO-REENVIO-001",
            objeto="Objeto reenvio",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1500.00"),
            arquivo_contrato=SimpleUploadedFile("contrato.pdf", b"%PDF-1.4 contrato", content_type="application/pdf"),
        )
        ContratoTerceiros.objects.create(
            cod_projeto=self.contrato_base,
            prospeccao=solicitacao,
            empresa_terceira=self.fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="AUTO-REENVIO-001",
            objeto="Objeto reenvio",
            status="ativo",
        )

        self.client.force_login(self.suprimento)
        response = self.client.post(
            reverse("cadastrar_contrato", args=[solicitacao.pk]),
            {
                "numero_contrato": "AUTO-REENVIO-001",
                "objeto": "Objeto reenvio",
                "valor_total": "1.500,00",
                "observacao": "",
                "arquivo_contrato_assinado": SimpleUploadedFile(
                    "contrato-assinado.pdf",
                    b"%PDF-1.4 contrato assinado",
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_solicitacao", args=[solicitacao.pk]),
            fetch_redirect_response=False,
        )
        solicitacao.refresh_from_db()
        self.assertEqual(solicitacao.status, "Onboarding")

    def test_upload_do_contrato_assinado_conclui_solicitacao_de_contratacao_comum(self):
        solicitacao = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.fornecedor,
            descricao="Contratação comum aguardando assinatura",
            status=get_signed_files_pending_status(),
            aprovacao_gerencia=True,
            valor_provisionado=Decimal("1500.00"),
            data_inicio=date(2026, 7, 1),
            data_fim=date(2026, 8, 1),
        )
        DocumentoBM.objects.create(
            solicitacao_contrato=solicitacao,
            status_gerente="aprovado",
            minuta_boletim=SimpleUploadedFile("bm.pdf", b"%PDF-1.4 bm", content_type="application/pdf"),
        )
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=solicitacao,
            numero_contrato="AUTO-CONTR-UP-001",
            objeto="Objeto contratação comum",
            valor_total=Decimal("1500.00"),
            prazo_inicio=date(2026, 7, 1),
            prazo_fim=date(2026, 8, 1),
            arquivo_contrato=SimpleUploadedFile("contrato.pdf", b"%PDF-1.4 contrato", content_type="application/pdf"),
        )
        PropostaFornecedor.objects.create(
            solicitacao_contrato=solicitacao,
            fornecedor=self.fornecedor,
            condicao_pagamento="30",
        )

        self.client.force_login(self.suprimento)
        response = self.client.post(
            reverse("cadastrar_minuta_contrato", args=[solicitacao.pk]),
            {
                "numero_contrato": "AUTO-CONTR-UP-001",
                "objeto": "Objeto contratação comum",
                "valor_total": "1.500,00",
                "observacao": "",
                "arquivo_contrato_assinado": SimpleUploadedFile(
                    "contrato-assinado.pdf",
                    b"%PDF-1.4 contrato assinado",
                    content_type="application/pdf",
                ),
            },
            follow=False,
        )

        self.assertRedirects(response, reverse("lista_solicitacoes"), fetch_redirect_response=False)
        solicitacao.refresh_from_db()
        self.assertEqual(solicitacao.status, "Onboarding")
        self.assertTrue(ContratoTerceiros.objects.filter(solicitacao=solicitacao).exists())


class SignedFilesDetailActionsTests(BaseUserTestCase):
    def setUp(self):
        self.suprimento = self.create_user("supdetailsigned", "suprimento")
        self.coordenador = self.create_user("coordsigned", "coordenador")
        self.lider = self.create_user("lidersigned", "lider_contrato")
        self.centro = self.create_center()
        self.coordenador.centros.add(self.centro)
        self.contrato_base = self.create_contract(
            codigo="PRJ-SIGNED-DETAIL",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.fornecedor = self.create_supplier(nome="Fornecedor Signed Detail")

    def test_detalhes_solicitacao_exibe_botoes_de_arquivos_assinados_para_suprimento(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.fornecedor,
            descricao="Prospecção aguardando assinados",
            status="Aguardando Arquivos Assinados",
        )
        DocumentoBM.objects.create(solicitacao=solicitacao)
        DocumentoContratoTerceiro.objects.create(
            solicitacao=solicitacao,
            numero_contrato="DET-SIGNED-001",
            objeto="Objeto",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1000.00"),
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("detalhes_solicitacao", args=[solicitacao.pk]))

        self.assertContains(response, "Inserir Contrato Assinado")
        self.assertNotContains(response, "Inserir BM Assinado")

    def test_detalhes_solicitacao_nao_exibe_botoes_de_arquivos_assinados_para_lider(self):
        solicitacao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.fornecedor,
            descricao="Prospecção aguardando assinados sem ação do líder",
            status="Aguardando Arquivos Assinados",
        )
        DocumentoBM.objects.create(solicitacao=solicitacao)
        DocumentoContratoTerceiro.objects.create(
            solicitacao=solicitacao,
            numero_contrato="DET-SIGNED-003",
            objeto="Objeto",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1000.00"),
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("detalhes_solicitacao", args=[solicitacao.pk]))

        self.assertNotContains(response, "Inserir Contrato Assinado")
        self.assertNotContains(response, "Inserir BM Assinado")

    def test_detalhes_solicitacao_contratacao_exibe_botoes_de_arquivos_assinados_para_suprimento(self):
        solicitacao = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.fornecedor,
            descricao="Contratação aguardando assinados",
            status="Aguardando Arquivos Assinados",
        )
        DocumentoBM.objects.create(solicitacao_contrato=solicitacao)
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=solicitacao,
            numero_contrato="DET-SIGNED-002",
            objeto="Objeto",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1000.00"),
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("detalhes_solicitacao_contrato", args=[solicitacao.pk]))

        self.assertContains(response, "Inserir Contrato Assinado")
        self.assertNotContains(response, "Inserir BM Assinado")

    def test_detalhes_solicitacao_contratacao_nao_exibe_botoes_de_arquivos_assinados_para_lider(self):
        solicitacao = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            fornecedor_escolhido=self.fornecedor,
            descricao="Contratação aguardando assinados sem ação do líder",
            status="Aguardando Arquivos Assinados",
        )
        DocumentoBM.objects.create(solicitacao_contrato=solicitacao)
        DocumentoContratoTerceiro.objects.create(
            solicitacao_contrato=solicitacao,
            numero_contrato="DET-SIGNED-004",
            objeto="Objeto",
            prazo_inicio=date(2026, 5, 1),
            prazo_fim=date(2026, 6, 1),
            valor_total=Decimal("1000.00"),
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("detalhes_solicitacao_contrato", args=[solicitacao.pk]))

        self.assertNotContains(response, "Inserir Contrato Assinado")
        self.assertNotContains(response, "Inserir BM Assinado")


class TemplateVisibilityTests(BaseUserTestCase):
    def setUp(self):
        self.suprimento = self.create_user("supritemplate", "suprimento")
        self.lider = self.create_user("lidertemplate", "lider_contrato")

    def test_base_mostra_report_apenas_para_suprimento(self):
        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("guia_permissoes"))
        self.assertContains(response, "Report")

        self.client.force_login(self.lider)
        response = self.client.get(reverse("guia_permissoes"))
        self.assertNotContains(response, "Report")

    def test_lista_ordens_servico_mostra_botao_solicitar_os_para_lider(self):
        self.client.force_login(self.lider)
        response = self.client.get(reverse("lista_ordens_servico"))
        self.assertContains(response, "Solicitar Nova OS")

    def test_novo_contrato_cliente_mostra_campo_lider_contrato_antes_de_salvar(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("novo_contrato"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="id_lider_contrato"')
        self.assertContains(response, "Líder de Contrato")

    def test_novo_contrato_fornecedor_mostra_campo_lider_contrato_antes_de_salvar(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("novo_contrato_fornecedor"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="id_lider_contrato"')


class DjangoAdminConfigurationTests(BaseUserTestCase):
    def admin_field_names(self, fieldsets):
        return [
            field
            for _, options in fieldsets
            for field in options.get("fields", ())
        ]

    def test_user_admin_mostra_gerente_contrato_ausente_apenas_para_gerente_contrato(self):
        model_admin = admin.site._registry[User]
        gerente_contrato = self.create_user("gc_admin_ausente", "gerente_contrato")
        lider = self.create_user("lider_admin_sem_ausente", "lider_contrato")

        self.assertIn(
            "gerente_contrato_ausente",
            self.admin_field_names(model_admin.get_fieldsets(None, gerente_contrato)),
        )
        self.assertNotIn(
            "gerente_contrato_ausente",
            self.admin_field_names(model_admin.get_fieldsets(None, lider)),
        )
        self.assertNotIn(
            "gerente_contrato_ausente",
            self.admin_field_names(model_admin.get_fieldsets(None, None)),
        )

    def test_user_admin_limpa_gerente_contrato_ausente_para_outros_grupos(self):
        model_admin = admin.site._registry[User]
        lider = self.create_user("lider_admin_ausente_invalido", "lider_contrato")
        lider.gerente_contrato_ausente = True

        model_admin.save_model(None, lider, None, True)

        lider.refresh_from_db()
        self.assertFalse(lider.gerente_contrato_ausente)

    def test_bm_admin_busca_por_numero_contrato_e_fornecedor(self):
        model_admin = admin.site._registry[BM]
        coordenador = self.create_user("coord_admin_bm", "coordenador")
        lider = self.create_user("lider_admin_bm", "lider_contrato")
        fornecedor = self.create_supplier("Fornecedor Busca BM", "55.555.555/0001-61")
        contrato_base = self.create_contract(
            codigo="PRJ-BM-ADMIN",
            coordenador=coordenador,
            lider_contrato=lider,
        )
        contrato = self.create_supplier_contract(
            cod_projeto=contrato_base,
            empresa_terceira=fornecedor,
            coordenador=coordenador,
            lider_contrato=lider,
            num_contrato="CT-BM-ADMIN",
        )
        evento = self.create_event(contrato=contrato)
        bm = BM.objects.create(
            contrato=contrato,
            evento=evento,
            numero_bm=42,
            valor_pago=Decimal("1200.00"),
            parcela_paga=1,
        )

        queryset = BM.objects.all()

        resultado_numero, _ = model_admin.get_search_results(None, queryset, "42")
        resultado_contrato, _ = model_admin.get_search_results(None, queryset, "CT-BM-ADMIN")
        resultado_fornecedor, _ = model_admin.get_search_results(None, queryset, "Fornecedor Busca BM")

        self.assertIn(bm, resultado_numero)
        self.assertIn(bm, resultado_contrato)
        self.assertIn(bm, resultado_fornecedor)

    def test_bm_admin_busca_por_evento_e_os(self):
        model_admin = admin.site._registry[BM]
        coordenador = self.create_user("coord_admin_bm_os", "coordenador")
        lider = self.create_user("lider_admin_bm_os", "lider_contrato")
        contrato_base = self.create_contract(
            codigo="PRJ-BM-OS",
            coordenador=coordenador,
            lider_contrato=lider,
        )
        contrato = self.create_supplier_contract(
            cod_projeto=contrato_base,
            coordenador=coordenador,
            lider_contrato=lider,
            num_contrato="CT-BM-OS",
        )
        evento = self.create_event(contrato=contrato)
        evento.descricao = "Entrega de marco administrativo"
        evento.save(update_fields=["descricao"])
        os = self.create_os(contrato=contrato, titulo="OS administrativa do BM")
        bm_evento = BM.objects.create(
            contrato=contrato,
            evento=evento,
            numero_bm=43,
            valor_pago=Decimal("900.00"),
            parcela_paga=1,
        )
        bm_os = BM.objects.create(
            contrato=contrato,
            os=os,
            numero_bm=44,
            valor_pago=Decimal("950.00"),
            parcela_paga=2,
        )

        queryset = BM.objects.all()

        resultado_evento, _ = model_admin.get_search_results(None, queryset, "marco administrativo")
        resultado_os, _ = model_admin.get_search_results(None, queryset, "OS administrativa")

        self.assertIn(bm_evento, resultado_evento)
        self.assertIn(bm_os, resultado_os)

    def test_contrato_terceiros_admin_aceita_guarda_chuva_sem_coordenador(self):
        model_admin = admin.site._registry[ContratoTerceiros]
        self.assertTrue(issubclass(model_admin.form, ContratoFornecedorForm))

        fornecedor = self.create_supplier("Fornecedor Admin Guarda Chuva", "55.555.555/0001-55")
        form = model_admin.form(
            data={
                "empresa_terceira": fornecedor.pk,
                "objeto": "Contrato guarda-chuva cadastrado pelo admin",
                "status": "ativo",
                "guarda_chuva": "true",
            }
        )

        self.assertFalse(form.fields["coordenador"].required)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["coordenador"])

    def test_contrato_terceiros_admin_salva_lider_contrato_em_guarda_chuva(self):
        model_admin = admin.site._registry[ContratoTerceiros]
        fornecedor = self.create_supplier("Fornecedor Admin Lider Guarda Chuva", "55.555.555/0001-56")
        lider = self.create_user("lider_admin_guardachuva", "lider_contrato")
        form = model_admin.form(
            data={
                "empresa_terceira": fornecedor.pk,
                "lider_contrato": lider.pk,
                "objeto": "Contrato guarda-chuva com líder pelo admin",
                "status": "ativo",
                "guarda_chuva": "true",
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        contrato = form.save()
        contrato.refresh_from_db()

        self.assertTrue(contrato.guarda_chuva)
        self.assertIsNone(contrato.coordenador)
        self.assertEqual(contrato.lider_contrato, lider)

    def test_contrato_terceiros_admin_aceita_formatos_de_data_do_admin(self):
        model_admin = admin.site._registry[ContratoTerceiros]
        fornecedor_iso = self.create_supplier("Fornecedor Admin Data ISO", "55.555.555/0001-59")
        fornecedor_br = self.create_supplier("Fornecedor Admin Data BR", "55.555.555/0001-60")

        form_iso = model_admin.form(
            data={
                "empresa_terceira": fornecedor_iso.pk,
                "objeto": "Contrato com datas em formato ISO",
                "status": "ativo",
                "data_inicio": "2026-06-01",
                "data_fim": "2026-06-30",
            }
        )
        form_br = model_admin.form(
            data={
                "empresa_terceira": fornecedor_br.pk,
                "objeto": "Contrato com datas em formato brasileiro",
                "status": "ativo",
                "data_inicio": "01/06/2026",
                "data_fim": "30/06/2026",
            }
        )

        self.assertTrue(form_iso.is_valid(), form_iso.errors)
        self.assertTrue(form_br.is_valid(), form_br.errors)
        self.assertEqual(form_iso.cleaned_data["data_inicio"], date(2026, 6, 1))
        self.assertEqual(form_iso.cleaned_data["data_fim"], date(2026, 6, 30))
        self.assertEqual(form_br.cleaned_data["data_inicio"], date(2026, 6, 1))
        self.assertEqual(form_br.cleaned_data["data_fim"], date(2026, 6, 30))

    def test_contrato_fornecedor_form_comum_limpa_lider_contrato_em_guarda_chuva(self):
        fornecedor = self.create_supplier("Fornecedor Form Comum Guarda Chuva", "55.555.555/0001-57")
        lider = self.create_user("lider_form_comum_guardachuva", "lider_contrato")
        form = ContratoFornecedorForm(
            data={
                "empresa_terceira": fornecedor.pk,
                "lider_contrato": lider.pk,
                "objeto": "Contrato guarda-chuva pelo form comum",
                "status": "ativo",
                "guarda_chuva": "true",
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        contrato = form.save()
        contrato.refresh_from_db()

        self.assertTrue(contrato.guarda_chuva)
        self.assertIsNone(contrato.coordenador)
        self.assertIsNone(contrato.lider_contrato)

    def test_detalhe_contrato_fornecedor_sem_projeto_nao_tenta_link_de_cliente_vazio(self):
        suprimento = self.create_user("sup_admin_sem_projeto", "suprimento")
        fornecedor = self.create_supplier("Fornecedor Admin Sem Projeto", "55.555.555/0001-58")
        contrato = ContratoTerceiros.objects.create(
            empresa_terceira=fornecedor,
            objeto="Contrato cadastrado sem projeto pelo admin",
            status="ativo",
            num_contrato="ADM-SEM-PROJ",
        )

        self.client.force_login(suprimento)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", args=[contrato.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ADM-SEM-PROJ")
        self.assertNotContains(response, "clientes//")


class AditivoContratoTerceiroTests(BaseUserTestCase):
    def setUp(self):
        self.centro = self.create_center()
        self.lider = self.create_user("lider_aditivo", "lider_contrato")
        self.gerente_lider = self.create_user("gl_aditivo", "gerente_lider")
        self.gerente_contrato = self.create_user("gc_aditivo", "gerente_contrato")
        self.diretoria = self.create_user("dir_aditivo", "diretoria")
        self.suprimento = self.create_user("sup_aditivo", "suprimento")
        self.coordenador = self.create_user("coord_aditivo", "coordenador")
        self.coordenador.centros.add(self.centro)
        self.gerente_lider.centros.add(self.centro)

        self.contrato_base = self.create_contract(
            codigo="PRJ-ADITIVO",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            valor_total=Decimal("1000.00"),
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-ADITIVO",
        )
        self.contrato_terceiro.valor_total = Decimal("1000.00")
        self.contrato_terceiro.data_fim = date(2026, 5, 31)
        self.contrato_terceiro.save(update_fields=["valor_total", "data_fim"])

    def create_aditivo(self):
        return AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Aumentar escopo do contrato",
            valor_total_anterior=Decimal("1000.00"),
            novo_valor_total=Decimal("1500.00"),
            data_fim_anterior=date(2026, 5, 31),
            nova_data_fim=date(2026, 6, 30),
        )

    def test_helper_permite_solicitacao_para_grupos_esperados(self):
        self.assertTrue(can_user_request_contract_addendum(self.lider, self.contrato_terceiro))
        self.assertTrue(can_user_request_contract_addendum(self.gerente_lider, self.contrato_terceiro))
        self.assertTrue(can_user_request_contract_addendum(self.gerente_contrato, self.contrato_terceiro))
        self.assertFalse(can_user_request_contract_addendum(self.suprimento, self.contrato_terceiro))

    def test_gerente_lider_lider_do_contrato_sem_coordenador_pode_solicitar_aditivo(self):
        contrato_base = self.create_contract(
            codigo="PRJ-ADITIVO-GL",
            coordenador=None,
            lider_contrato=self.gerente_lider,
        )
        contrato_terceiro = self.create_supplier_contract(
            cod_projeto=contrato_base,
            coordenador=None,
            lider_contrato=self.gerente_lider,
            num_contrato="CT-ADITIVO-GL",
        )

        self.assertTrue(can_user_request_contract_addendum(self.gerente_lider, contrato_terceiro))

        self.client.force_login(self.gerente_lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": contrato_terceiro.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("solicitar_aditivo_contrato", args=[contrato_terceiro.pk]))

    def test_timeline_aditivo_etapa_atual_fica_ativa_com_barra_ate_a_etapa(self):
        aditivo = self.create_aditivo()
        aditivo.status_gerente = "aprovado"
        aditivo.status_diretoria = "aprovado"
        aditivo.save(update_fields=["status_gerente", "status_diretoria"])
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("detalhes_aditivo_contrato", args=[aditivo.pk]))

        self.assertEqual(response.status_code, 200)
        timeline_steps = response.context["timeline_steps"]
        self.assertEqual(timeline_steps["current_index"], 2)
        self.assertEqual(timeline_steps["labels"][timeline_steps["current_index"]], "Minuta do Aditivo")
        self.assertEqual(timeline_steps["progress_percent"], float(calculate_timeline_progress_percent(2, 6)))
        self.assertContains(response, '<div class="step active">', html=False)

    def test_detalhe_contrato_exibe_botao_pedir_aditivo_para_lider(self):
        self.client.force_login(self.lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("solicitar_aditivo_contrato", args=[self.contrato_terceiro.pk]))

    def test_detalhe_contrato_encerrado_nao_exibe_pedir_aditivo_nem_aviso_de_data_fim(self):
        self.contrato_terceiro.status = "encerrado"
        self.contrato_terceiro.data_fim = date(2026, 5, 1)
        self.contrato_terceiro.save(update_fields=["status", "data_fim"])

        self.client.force_login(self.lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, reverse("solicitar_aditivo_contrato", args=[self.contrato_terceiro.pk]))
        self.assertNotContains(response, "ultrapassou a data final")

    def test_detalhe_contrato_usa_nova_data_fim_do_ultimo_aditivo_aprovado(self):
        self.contrato_terceiro.data_fim = date(2026, 5, 31)
        self.contrato_terceiro.save(update_fields=["data_fim"])
        aditivo = self.create_aditivo()
        nova_data_fim = timezone.localdate() + timedelta(days=30)
        aditivo.nova_data_fim = nova_data_fim
        aditivo.arquivo_aditivo_assinado = SimpleUploadedFile(
            "aditivo_assinado.pdf",
            b'%PDF-1.4\nconteudo',
            content_type="application/pdf",
        )
        aditivo.documento_assinado_enviado_em = timezone.now()
        aditivo.save(update_fields=["nova_data_fim", "arquivo_aditivo_assinado", "documento_assinado_enviado_em"])

        self.client.force_login(self.lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, nova_data_fim.strftime("%d/%m/%Y"))
        self.assertNotContains(response, "ultrapassou a data final")

    def test_detalhe_contrato_exibe_novo_valor_total_do_aditivo_somado_ao_valor_anterior(self):
        aditivo = self.create_aditivo()
        aditivo.valor_total_anterior = Decimal("1000.00")
        aditivo.novo_valor_total = Decimal("1500.00")
        aditivo.save(update_fields=["valor_total_anterior", "novo_valor_total"])

        self.client.force_login(self.lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Valor total anterior:")
        self.assertContains(response, "R$ 1.000,00")
        self.assertContains(response, "Valor do aditivo:")
        self.assertContains(response, "R$ 1.500,00")
        self.assertContains(response, "Novo valor total:")
        self.assertContains(response, "R$ 2.500,00")

    def test_detalhe_contrato_exibe_valor_total_somado_apenas_para_aditivo_assinado(self):
        aditivo = self.create_aditivo()
        aditivo.valor_total_anterior = Decimal("1000.00")
        aditivo.novo_valor_total = Decimal("1500.00")
        aditivo.save(update_fields=["valor_total_anterior", "novo_valor_total"])

        self.client.force_login(self.lider)
        response_sem_assinatura = self.client.get(
            reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk})
        )

        self.assertEqual(response_sem_assinatura.status_code, 200)
        self.assertEqual(response_sem_assinatura.context["valor_total_contrato_vigente"], Decimal("1000.00"))
        valor_total_html = response_sem_assinatura.content.decode().split("<strong>Valor Total:</strong>", 1)[1].split("</p>", 1)[0]
        self.assertIn("R$ 1.000,00", valor_total_html)

        aditivo.arquivo_aditivo_assinado = SimpleUploadedFile(
            "aditivo_assinado.pdf",
            b'%PDF-1.4\nconteudo',
            content_type="application/pdf",
        )
        aditivo.documento_assinado_enviado_em = timezone.now()
        aditivo.save(update_fields=["arquivo_aditivo_assinado", "documento_assinado_enviado_em"])

        response_assinado = self.client.get(
            reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk})
        )

        self.assertEqual(response_assinado.status_code, 200)
        self.assertEqual(response_assinado.context["valor_total_contrato_vigente"], Decimal("2500.00"))
        valor_total_html = response_assinado.content.decode().split("<strong>Valor Total:</strong>", 1)[1].split("</p>", 1)[0]
        self.assertIn("R$ 2.500,00", valor_total_html)

    def test_detalhe_contrato_exibe_valor_base_vigente_e_valores_de_multiplos_aditivos_assinados(self):
        primeiro_aditivo = self.create_aditivo()
        primeiro_aditivo.valor_total_anterior = Decimal("1000.00")
        primeiro_aditivo.novo_valor_total = Decimal("500.00")
        primeiro_aditivo.arquivo_aditivo_assinado = SimpleUploadedFile(
            "primeiro_aditivo.pdf",
            b'%PDF-1.4\nconteudo',
            content_type="application/pdf",
        )
        primeiro_aditivo.documento_assinado_enviado_em = timezone.now() - timedelta(days=2)
        primeiro_aditivo.save(
            update_fields=[
                "valor_total_anterior",
                "novo_valor_total",
                "arquivo_aditivo_assinado",
                "documento_assinado_enviado_em",
            ]
        )
        segundo_aditivo = AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_terceiro,
            solicitado_por=self.lider,
            motivo="Segundo acrescimo de escopo",
            valor_total_anterior=Decimal("1500.00"),
            novo_valor_total=Decimal("700.00"),
            data_fim_anterior=date(2026, 6, 30),
            nova_data_fim=date(2026, 7, 31),
            arquivo_aditivo_assinado=SimpleUploadedFile(
                "segundo_aditivo.pdf",
                b'%PDF-1.4\nconteudo',
                content_type="application/pdf",
            ),
            documento_assinado_enviado_em=timezone.now(),
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["valor_contrato_sem_aditivos"], Decimal("1000.00"))
        self.assertEqual(response.context["valor_total_contrato_vigente"], Decimal("2200.00"))
        valor_total_html = response.content.decode().split("<strong>Valor Total:</strong>", 1)[1].split("</p>", 1)[0]
        valor_base_html = response.content.decode().split("<strong>Valor do Contrato (sem aditivos):</strong>", 1)[1].split("</p>", 1)[0]
        self.assertIn("R$ 2.200,00", valor_total_html)
        self.assertIn("R$ 1.000,00", valor_base_html)
        self.assertContains(response, "Valor do aditivo:", count=2)
        self.assertContains(response, "R$ 500,00")
        self.assertContains(response, "R$ 700,00")
        self.assertContains(response, "R$ 1.500,00")
        self.assertContains(response, "R$ 2.200,00")

    def test_detalhe_contrato_destaca_evento_finalizado_em_verde(self):
        evento = self.create_event(
            contrato=self.contrato_terceiro,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
        )
        evento.realizado = True
        evento.valor_previsto = Decimal("500.00")
        evento.valor_pago = Decimal("500.00")
        evento.save(update_fields=["realizado", "valor_previsto", "valor_pago"])

        self.client.force_login(self.lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "table-success")
        self.assertContains(response, "Finalizado")

    def test_detalhe_contrato_guarda_chuva_exibe_eventos_e_solicitar_os(self):
        contrato_guarda_chuva = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-GC-DETALHE",
        )
        self.create_event(
            contrato=contrato_guarda_chuva,
            empresa_terceira=contrato_guarda_chuva.empresa_terceira,
            data_prevista=date(2026, 5, 20),
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": contrato_guarda_chuva.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Eventos do Contrato")
        self.assertContains(response, "Registrar Entrega")
        self.assertNotContains(response, "Cadastrar Evento")
        self.assertContains(response, "Solicitar Nova OS")

    def test_detalhe_contrato_guarda_chuva_exibe_solicitar_os_para_suprimento(self):
        contrato_guarda_chuva = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-GC-SUPR",
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": contrato_guarda_chuva.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Cadastrar OS")

    def test_detalhe_contrato_mostra_os_realizada_sem_pagamento_com_status_faltando_pagamento(self):
        contrato_gc_pagamento = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            guarda_chuva=True,
            num_contrato="CT-GC-OS-PAGAMENTO",
        )
        os_cadastrada = self.create_os(
            contrato=contrato_gc_pagamento,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            titulo="OS sem pagamento",
        )
        os_cadastrada.realizado = True
        os_cadastrada.status = "finalizada"
        os_cadastrada.valor_pago = None
        os_cadastrada.data_pagamento = None
        os_cadastrada.save(update_fields=["realizado", "status", "valor_pago", "data_pagamento"])

        self.client.force_login(self.lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": contrato_gc_pagamento.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Faltando Pagamento")
        self.assertNotContains(response, '<span class="badge bg-success">Finalizada</span>', html=False)

    def test_gerente_lider_fora_do_centro_nao_pode_solicitar_aditivo(self):
        gerente_lider_fora = self.create_user("gl_aditivo_fora", "gerente_lider")
        outro_centro = self.create_center(codigo="CT2", nome="Centro 2")
        gerente_lider_fora.centros.add(outro_centro)
        self.client.force_login(gerente_lider_fora)

        response = self.client.get(
            reverse("solicitar_aditivo_contrato", args=[self.contrato_terceiro.pk]),
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]),
        )

    def test_grupos_de_contrato_podem_solicitar_aditivo_em_contrato_guarda_chuva(self):
        outro_lider = self.create_user("lider_aditivo_guardachuva", "lider_contrato")
        gerente_lider_fora = self.create_user("gl_aditivo_guardachuva", "gerente_lider")
        outro_centro = self.create_center(codigo="CT2", nome="Centro 2")
        gerente_lider_fora.centros.add(outro_centro)
        contrato_guarda_chuva = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            guarda_chuva=True,
            num_contrato="CT-GC-ADITIVO",
        )

        self.assertTrue(can_user_request_contract_addendum(outro_lider, contrato_guarda_chuva))
        self.assertTrue(can_user_request_contract_addendum(gerente_lider_fora, contrato_guarda_chuva))
        self.assertTrue(can_user_request_contract_addendum(self.gerente_contrato, contrato_guarda_chuva))
        self.assertFalse(can_user_request_contract_addendum(self.suprimento, contrato_guarda_chuva))

    def test_gerente_lider_fora_do_centro_pode_ver_e_solicitar_aditivo_em_guarda_chuva(self):
        gerente_lider_fora = self.create_user("gl_aditivo_gc_view", "gerente_lider")
        outro_centro = self.create_center(codigo="CT3", nome="Centro 3")
        gerente_lider_fora.centros.add(outro_centro)
        contrato_guarda_chuva = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.contrato_terceiro.empresa_terceira,
            guarda_chuva=True,
            num_contrato="CT-GC-ADITIVO-VIEW",
        )
        self.client.force_login(gerente_lider_fora)

        detalhe_response = self.client.get(reverse("contrato_fornecedor_detalhe", args=[contrato_guarda_chuva.pk]))
        self.assertEqual(detalhe_response.status_code, 200)
        self.assertContains(detalhe_response, reverse("solicitar_aditivo_contrato", args=[contrato_guarda_chuva.pk]))

        response = self.client.post(
            reverse("solicitar_aditivo_contrato", args=[contrato_guarda_chuva.pk]),
            {
                "motivo": "Ajuste de escopo em guarda-chuva",
                "novo_valor_total": "500.00",
                "nova_data_fim": "2026-07-15",
            },
            follow=False,
        )

        aditivo = AditivoContratoTerceiro.objects.get(contrato=contrato_guarda_chuva)
        self.assertRedirects(
            response,
            reverse("detalhes_aditivo_contrato", kwargs={"pk": aditivo.pk}),
            fetch_redirect_response=False,
        )
        self.assertEqual(aditivo.solicitado_por, gerente_lider_fora)

    def test_solicitar_aditivo_notifica_gerencia_sem_email_para_diretoria(self):
        self.client.force_login(self.lider)
        response = self.client.post(
            reverse("solicitar_aditivo_contrato", args=[self.contrato_terceiro.pk]),
            {
                "motivo": "Prorrogar prazo por demanda adicional",
                "novo_valor_total": "1800.00",
                "nova_data_fim": "2026-07-15",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        aditivo = AditivoContratoTerceiro.objects.get(contrato=self.contrato_terceiro)
        self.assertEqual(aditivo.solicitado_por, self.lider)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.gerente_contrato.email, mail.outbox[0].to)
        self.assertNotIn(self.diretoria.email, mail.outbox[0].to)

    def test_lider_pode_cadastrar_evento_no_aditivo(self):
        aditivo = self.create_aditivo()
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("cadastrar_evento_aditivo", args=[aditivo.pk]),
            {
                "descricao": "Evento novo do aditivo",
                "data_prevista": "2026-06-10",
                "valor_previsto": "450,00",
                "data_prevista_pagamento": "2026-06-15",
                "observacao": "Escopo adicional",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        evento = Evento.objects.get(aditivo=aditivo)
        self.assertEqual(evento.descricao, "Evento novo do aditivo")
        self.assertIsNone(evento.contrato_terceiro)
        self.assertIsNone(evento.empresa_terceira)

    def test_gerente_lider_pode_cadastrar_evento_no_aditivo(self):
        aditivo = self.create_aditivo()
        self.client.force_login(self.gerente_lider)

        response = self.client.post(
            reverse("cadastrar_evento_aditivo", args=[aditivo.pk]),
            {
                "descricao": "Evento do gerente lider",
                "data_prevista": "2026-06-11",
                "valor_previsto": "250,00",
                "data_prevista_pagamento": "2026-06-18",
                "observacao": "Centro compartilhado",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(Evento.objects.filter(aditivo=aditivo, descricao="Evento do gerente lider").exists())

    def test_gerente_contrato_pode_cadastrar_e_editar_evento_no_aditivo(self):
        aditivo = self.create_aditivo()
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("cadastrar_evento_aditivo", args=[aditivo.pk]),
            {
                "descricao": "Evento da gerencia",
                "data_prevista": "2026-06-09",
                "valor_previsto": "200,00",
                "data_prevista_pagamento": "2026-06-16",
                "observacao": "Criado pela gerencia",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        evento = Evento.objects.get(aditivo=aditivo, descricao="Evento da gerencia")

        response = self.client.post(
            reverse("editar_evento_aditivo", args=[evento.pk]),
            {
                "descricao": "Evento da gerencia ajustado",
                "data_prevista": "2026-06-14",
                "valor_previsto": "275,00",
                "data_prevista_pagamento": "2026-06-19",
                "observacao": "Ajustado pela gerencia",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        evento.refresh_from_db()
        self.assertEqual(evento.descricao, "Evento da gerencia ajustado")
        self.assertEqual(evento.valor_previsto, Decimal("275.00"))

    def test_suprimento_pode_editar_evento_do_aditivo(self):
        aditivo = self.create_aditivo()
        evento = Evento.objects.create(
            aditivo=aditivo,
            descricao="Evento original",
            data_prevista=date(2026, 6, 10),
            valor_previsto=Decimal("300.00"),
        )
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("editar_evento_aditivo", args=[evento.pk]),
            {
                "descricao": "Evento ajustado",
                "data_prevista": "2026-06-12",
                "valor_previsto": "525,00",
                "data_prevista_pagamento": "2026-06-20",
                "observacao": "Ajustado pelo suprimento",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        evento.refresh_from_db()
        self.assertEqual(evento.descricao, "Evento ajustado")
        self.assertEqual(evento.data_prevista, date(2026, 6, 12))
        self.assertEqual(evento.valor_previsto, Decimal("525.00"))

    def test_diretoria_nao_pode_cadastrar_evento_no_aditivo(self):
        aditivo = self.create_aditivo()
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("cadastrar_evento_aditivo", args=[aditivo.pk]),
            {
                "descricao": "Evento bloqueado",
                "data_prevista": "2026-06-10",
                "valor_previsto": "150,00",
                "data_prevista_pagamento": "2026-06-15",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("detalhes_aditivo_contrato", args=[aditivo.pk]))
        self.assertFalse(Evento.objects.filter(aditivo=aditivo, descricao="Evento bloqueado").exists())

    def test_coordenador_nao_pode_editar_evento_do_aditivo(self):
        aditivo = self.create_aditivo()
        evento = Evento.objects.create(
            aditivo=aditivo,
            descricao="Evento protegido",
            data_prevista=date(2026, 6, 10),
            valor_previsto=Decimal("320.00"),
        )
        self.client.force_login(self.coordenador)

        response = self.client.post(
            reverse("editar_evento_aditivo", args=[evento.pk]),
            {
                "descricao": "Tentativa invalida",
                "data_prevista": "2026-06-12",
                "valor_previsto": "500,00",
                "data_prevista_pagamento": "2026-06-18",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("detalhes_aditivo_contrato", args=[aditivo.pk]))
        evento.refresh_from_db()
        self.assertEqual(evento.descricao, "Evento protegido")

    def test_detalhes_aditivo_exibe_botao_adicionar_evento_somente_para_perfis_corretos(self):
        aditivo = self.create_aditivo()

        self.client.force_login(self.lider)
        response = self.client.get(reverse("detalhes_aditivo_contrato", args=[aditivo.pk]))
        self.assertContains(response, reverse("cadastrar_evento_aditivo", args=[aditivo.pk]))

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("detalhes_aditivo_contrato", args=[aditivo.pk]))
        self.assertContains(response, reverse("cadastrar_evento_aditivo", args=[aditivo.pk]))

        self.client.force_login(self.diretoria)
        response = self.client.get(reverse("detalhes_aditivo_contrato", args=[aditivo.pk]))
        self.assertNotContains(response, reverse("cadastrar_evento_aditivo", args=[aditivo.pk]))

    def test_edicao_do_evento_do_aditivo_reflete_no_detalhe(self):
        aditivo = self.create_aditivo()
        evento = Evento.objects.create(
            aditivo=aditivo,
            descricao="Evento antigo",
            data_prevista=date(2026, 6, 10),
            valor_previsto=Decimal("320.00"),
        )
        self.client.force_login(self.suprimento)
        self.client.post(
            reverse("editar_evento_aditivo", args=[evento.pk]),
            {
                "descricao": "Evento atualizado no detalhe",
                "data_prevista": "2026-06-13",
                "valor_previsto": "330,00",
                "data_prevista_pagamento": "2026-06-21",
                "observacao": "Atualizacao visual",
            },
            follow=False,
        )

        response = self.client.get(reverse("detalhes_aditivo_contrato", args=[aditivo.pk]))
        self.assertContains(response, "Evento atualizado no detalhe")

    def test_evento_do_aditivo_nao_aparece_no_contrato_antes_da_conclusao(self):
        aditivo = self.create_aditivo()
        Evento.objects.create(
            aditivo=aditivo,
            descricao="Evento ainda nao incorporado",
            data_prevista=date(2026, 6, 18),
            valor_previsto=Decimal("700.00"),
            data_prevista_pagamento=date(2026, 6, 25),
        )

        self.client.force_login(self.lider)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]))
        self.assertNotContains(response, "Evento ainda nao incorporado")

    def test_aprovacao_da_solicitacao_notifica_suprimento_para_inserir_minuta(self):
        aditivo = self.create_aditivo()
        self.client.force_login(self.gerente_contrato)
        response = self.client.post(
            reverse("avaliar_solicitacao_aditivo_contrato", args=[aditivo.pk]),
            {"acao": "aprovar_gerente"},
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        aditivo.refresh_from_db()
        self.assertEqual(aditivo.status_gerente, "aprovado")
        self.assertEqual(len(mail.outbox), 0)

        self.client.force_login(self.diretoria)
        response = self.client.post(
            reverse("avaliar_solicitacao_aditivo_contrato", args=[aditivo.pk]),
            {"acao": "aprovar_diretoria"},
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        aditivo.refresh_from_db()
        self.assertEqual(aditivo.status_diretoria, "aprovado")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.suprimento.email, mail.outbox[0].to)

    def test_reprovacao_da_solicitacao_de_aditivo_notifica_solicitante(self):
        aditivo = self.create_aditivo()
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_solicitacao_aditivo_contrato", args=[aditivo.pk]),
            {"acao": "reprovar_gerente", "justificativa": "Necessário detalhar melhor o motivo do aditivo."},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_aditivo_contrato", kwargs={"pk": aditivo.pk}),
            fetch_redirect_response=False,
        )
        aditivo.refresh_from_db()
        self.assertEqual(aditivo.status_gerente, "reprovado")
        self.assertEqual(aditivo.justificativa_reprovacao_gerente, "Necessário detalhar melhor o motivo do aditivo.")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.lider.email])

    def test_diretoria_aprova_solicitacao_de_aditivo_e_cobre_gerencia_quando_ausencia_esta_marcada(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        aditivo = self.create_aditivo()
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("avaliar_solicitacao_aditivo_contrato", args=[aditivo.pk]),
            {"acao": "aprovar_diretoria"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_aditivo_contrato", kwargs={"pk": aditivo.pk}),
            fetch_redirect_response=False,
        )
        aditivo.refresh_from_db()
        self.assertEqual(aditivo.status_gerente, "aprovado")
        self.assertEqual(aditivo.status_diretoria, "aprovado")
        self.assertEqual(aditivo.data_aprovacao_gerente, aditivo.data_aprovacao_diretoria)

    def test_gerencia_nao_reavalia_solicitacao_de_aditivo_ja_decidida(self):
        aditivo = self.create_aditivo()
        aditivo.status_gerente = "aprovado"
        aditivo.data_aprovacao_gerente = timezone.now()
        aditivo.save(update_fields=["status_gerente", "data_aprovacao_gerente"])
        mail.outbox = []
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_solicitacao_aditivo_contrato", args=[aditivo.pk]),
            {"acao": "reprovar_gerente", "justificativa": "Não deveria reprocessar."},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_aditivo_contrato", kwargs={"pk": aditivo.pk}),
            fetch_redirect_response=False,
        )
        aditivo.refresh_from_db()
        self.assertEqual(aditivo.status_gerente, "aprovado")
        self.assertEqual(len(mail.outbox), 0)

    def test_tela_de_avaliacao_da_solicitacao_de_aditivo_exibe_apenas_acao_de_diretoria_quando_ausencia_esta_marcada(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        aditivo = self.create_aditivo()
        self.client.force_login(self.diretoria)

        response = self.client.get(reverse("avaliar_solicitacao_aditivo_contrato", args=[aditivo.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'value="aprovar_gerente"', html=False)
        self.assertContains(response, 'value="aprovar_diretoria"', html=False)

    def test_suprimento_envia_minuta_apos_dupla_aprovacao_da_solicitacao(self):
        aditivo = self.create_aditivo()
        aditivo.status_gerente = "aprovado"
        aditivo.status_diretoria = "aprovado"
        aditivo.save(update_fields=["status_gerente", "status_diretoria"])

        self.client.force_login(self.suprimento)
        response = self.client.post(
            reverse("enviar_documento_aditivo_contrato", args=[aditivo.pk]),
            {
                "arquivo_aditivo": SimpleUploadedFile("aditivo.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf"),
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        aditivo.refresh_from_db()
        self.assertTrue(bool(aditivo.arquivo_aditivo))
        self.assertEqual(aditivo.status_lider, "pendente")
        self.assertEqual(aditivo.status_gerente, "aprovado")
        self.assertEqual(aditivo.status_diretoria, "aprovado")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.gerente_contrato.email, mail.outbox[0].to)

    def test_suprimento_nao_envia_minuta_de_aditivo_antes_da_dupla_aprovacao(self):
        aditivo = self.create_aditivo()
        aditivo.status_gerente = "aprovado"
        aditivo.status_diretoria = "pendente"
        aditivo.save(update_fields=["status_gerente", "status_diretoria"])
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("enviar_documento_aditivo_contrato", args=[aditivo.pk]),
            {"arquivo_aditivo": SimpleUploadedFile("aditivo.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf")},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_aditivo_contrato", kwargs={"pk": aditivo.pk}),
            fetch_redirect_response=False,
        )
        aditivo.refresh_from_db()
        self.assertFalse(bool(aditivo.arquivo_aditivo))
        self.assertEqual(aditivo.status_lider, "pendente")
        self.assertEqual(len(mail.outbox), 0)

    def test_suprimento_envia_minuta_de_aditivo_notifica_gerente_sem_email_para_diretoria_quando_ausente(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        aditivo = self.create_aditivo()
        aditivo.status_gerente = "aprovado"
        aditivo.status_diretoria = "aprovado"
        aditivo.save(update_fields=["status_gerente", "status_diretoria"])

        self.client.force_login(self.suprimento)
        response = self.client.post(
            reverse("enviar_documento_aditivo_contrato", args=[aditivo.pk]),
            {
                "arquivo_aditivo": SimpleUploadedFile("aditivo.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf"),
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertCountEqual(mail.outbox[0].to, [self.gerente_contrato.email])
        self.assertNotIn(self.diretoria.email, mail.outbox[0].to)

    def test_reprovacao_da_minuta_exige_justificativa(self):
        aditivo = self.create_aditivo()
        aditivo.status_gerente = "aprovado"
        aditivo.status_diretoria = "aprovado"
        aditivo.arquivo_aditivo = SimpleUploadedFile("aditivo.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf")
        aditivo.save(update_fields=["status_gerente", "status_diretoria", "arquivo_aditivo"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_minuta_aditivo_contrato", args=[aditivo.pk]),
            {"acao": "reprovar_minuta", "justificativa": ""},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        aditivo.refresh_from_db()
        self.assertEqual(aditivo.status_lider, "pendente")
        self.assertContains(response, "justificativa")

    def test_avaliacao_de_minuta_de_aditivo_sem_documento_nao_avanca_fluxo(self):
        aditivo = self.create_aditivo()
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_minuta_aditivo_contrato", args=[aditivo.pk]),
            {"acao": "aprovar_minuta"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_aditivo_contrato", kwargs={"pk": aditivo.pk}),
            fetch_redirect_response=False,
        )
        aditivo.refresh_from_db()
        self.assertFalse(aditivo.tem_documento)
        self.assertEqual(aditivo.status_lider, "pendente")
        self.assertEqual(len(mail.outbox), 0)

    def test_minuta_de_aditivo_ja_avaliada_nao_dispara_novo_email(self):
        aditivo = self.create_aditivo()
        aditivo.status_gerente = "aprovado"
        aditivo.status_diretoria = "aprovado"
        aditivo.status_lider = "aprovado"
        aditivo.arquivo_aditivo = SimpleUploadedFile("aditivo.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf")
        aditivo.data_aprovacao_lider = timezone.now()
        aditivo.save(update_fields=["status_gerente", "status_diretoria", "status_lider", "arquivo_aditivo", "data_aprovacao_lider"])
        mail.outbox = []
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_minuta_aditivo_contrato", args=[aditivo.pk]),
            {"acao": "aprovar_minuta"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_aditivo_contrato", kwargs={"pk": aditivo.pk}),
            fetch_redirect_response=False,
        )
        aditivo.refresh_from_db()
        self.assertEqual(aditivo.status_lider, "aprovado")
        self.assertEqual(len(mail.outbox), 0)

    def test_aprovacao_da_minuta_notifica_suprimento_para_inserir_documento_assinado(self):
        aditivo = self.create_aditivo()
        aditivo.status_gerente = "aprovado"
        aditivo.status_diretoria = "aprovado"
        aditivo.arquivo_aditivo = SimpleUploadedFile("aditivo.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf")
        aditivo.save(update_fields=["status_gerente", "status_diretoria", "arquivo_aditivo"])
        self.client.force_login(self.gerente_contrato)

        response = self.client.post(
            reverse("avaliar_minuta_aditivo_contrato", args=[aditivo.pk]),
            {"acao": "aprovar_minuta"},
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        aditivo.refresh_from_db()
        self.assertEqual(aditivo.status_lider, "aprovado")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.suprimento.email, mail.outbox[0].to)

    def test_diretoria_pode_avaliar_minuta_de_aditivo_como_gerencia_quando_ausencia_esta_marcada(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        aditivo = self.create_aditivo()
        aditivo.status_gerente = "aprovado"
        aditivo.status_diretoria = "aprovado"
        aditivo.arquivo_aditivo = SimpleUploadedFile("aditivo.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf")
        aditivo.save(update_fields=["status_gerente", "status_diretoria", "arquivo_aditivo"])
        self.client.force_login(self.diretoria)

        response = self.client.post(
            reverse("avaliar_minuta_aditivo_contrato", args=[aditivo.pk]),
            {"acao": "aprovar_minuta"},
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhes_aditivo_contrato", kwargs={"pk": aditivo.pk}),
            fetch_redirect_response=False,
        )
        aditivo.refresh_from_db()
        self.assertEqual(aditivo.status_lider, "aprovado")

    def test_tela_de_avaliacao_da_minuta_de_aditivo_exibe_acao_para_diretoria_quando_ausencia_esta_marcada(self):
        self.gerente_contrato.gerente_contrato_ausente = True
        self.gerente_contrato.save(update_fields=["gerente_contrato_ausente"])
        aditivo = self.create_aditivo()
        aditivo.status_gerente = "aprovado"
        aditivo.status_diretoria = "aprovado"
        aditivo.arquivo_aditivo = SimpleUploadedFile("aditivo.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf")
        aditivo.save(update_fields=["status_gerente", "status_diretoria", "arquivo_aditivo"])
        self.client.force_login(self.diretoria)

        response = self.client.get(reverse("avaliar_minuta_aditivo_contrato", args=[aditivo.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="aprovar_minuta"', html=False)

    def test_inserir_documento_assinado_atualiza_contrato(self):
        aditivo = self.create_aditivo()
        evento_aditivo = Evento.objects.create(
            aditivo=aditivo,
            descricao="Evento incorporado pelo aditivo",
            data_prevista=date(2026, 6, 18),
            valor_previsto=Decimal("700.00"),
            data_prevista_pagamento=date(2026, 6, 25),
        )
        aditivo.status_gerente = "aprovado"
        aditivo.status_diretoria = "aprovado"
        aditivo.arquivo_aditivo = SimpleUploadedFile("aditivo.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf")
        aditivo.status_lider = "aprovado"
        aditivo.save(update_fields=["status_gerente", "status_diretoria", "arquivo_aditivo", "status_lider"])
        self.client.force_login(self.suprimento)

        response = self.client.post(
            reverse("enviar_aditivo_assinado_contrato", args=[aditivo.pk]),
            {"arquivo_aditivo_assinado": SimpleUploadedFile("aditivo_assinado.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf")},
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        aditivo.refresh_from_db()
        self.contrato_terceiro.refresh_from_db()
        self.assertTrue(bool(aditivo.arquivo_aditivo_assinado))
        self.assertEqual(self.contrato_terceiro.valor_total, Decimal("2500.00"))
        self.assertEqual(self.contrato_terceiro.data_fim, date(2026, 6, 30))
        evento_aditivo.refresh_from_db()
        self.assertEqual(evento_aditivo.contrato_terceiro, self.contrato_terceiro)
        self.assertEqual(evento_aditivo.empresa_terceira, self.contrato_terceiro.empresa_terceira)
        self.assertEqual(Evento.objects.filter(pk=evento_aditivo.pk, contrato_terceiro=self.contrato_terceiro).count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Aditivo concluido", mail.outbox[0].subject)
        self.assertIn(self.suprimento.email, mail.outbox[0].to)
        self.assertIn(self.gerente_contrato.email, mail.outbox[0].to)
        self.assertNotIn(self.diretoria.email, mail.outbox[0].to)

        response = self.client.get(reverse("contrato_fornecedor_detalhe", args=[self.contrato_terceiro.pk]))
        self.assertContains(response, "Evento incorporado pelo aditivo", count=1)

    def test_detalhe_contrato_exibe_download_do_aditivo_aprovado(self):
        aditivo = self.create_aditivo()
        aditivo.arquivo_aditivo_assinado = SimpleUploadedFile("aditivo_assinado.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf")
        aditivo.documento_assinado_enviado_em = timezone.now()
        aditivo.save(update_fields=["arquivo_aditivo_assinado", "documento_assinado_enviado_em"])

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Documento do aditivo assinado")
        self.assertContains(response, aditivo.arquivo_aditivo_assinado.url)

    def test_detalhes_aditivo_exibe_timeline(self):
        aditivo = self.create_aditivo()
        self.client.force_login(self.gerente_contrato)
        response = self.client.get(reverse("detalhes_aditivo_contrato", args=[aditivo.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="timeline-progress"')
        self.assertContains(response, "data-target-width=")
        self.assertContains(response, "Aprovacao da Solicitacao")

    def test_lista_solicitacoes_exibe_aditivo_para_usuario_relacionado(self):
        aditivo = self.create_aditivo()
        self.client.force_login(self.lider)
        response = self.client.get(reverse("lista_solicitacoes"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("detalhes_aditivo_contrato", args=[aditivo.pk]))

    def test_detalhe_contrato_formata_datas_do_grafico_sem_hora(self):
        evento = self.create_event(contrato=self.contrato_terceiro, realizado=True)
        evento.data_prevista_pagamento = datetime(2026, 5, 12, 15, 30, 45, 123000)
        evento.data_pagamento = datetime(2026, 5, 13, 16, 40, 55, 456000)
        evento.valor_previsto = Decimal("500.00")
        evento.valor_pago = Decimal("450.00")
        evento.save(
            update_fields=[
                "data_prevista_pagamento",
                "data_pagamento",
                "valor_previsto",
                "valor_pago",
                "realizado",
            ]
        )

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertIn("%d/%m/%Y", response.context["plot_div"])
        self.assertNotIn("15:30:45", response.context["plot_div"])
        self.assertNotIn("16:40:55", response.context["plot_div"])

    def test_detalhe_contrato_exibe_warning_quando_eventos_diferem_do_valor_total(self):
        evento = self.create_event(contrato=self.contrato_terceiro, empresa_terceira=self.contrato_terceiro.empresa_terceira)
        evento.valor_previsto = Decimal("500.00")
        evento.save(update_fields=["valor_previsto"])

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["exibir_warning_valor_eventos"])
        self.assertEqual(response.context["valor_total_contrato_vigente"], Decimal("1000.00"))
        self.assertEqual(response.context["total_eventos_previstos"], Decimal("500.00"))
        self.assertContains(response, "Atenção: a soma dos valores previstos dos eventos deste contrato")

    def test_detalhe_contrato_considera_valor_do_aditivo_aprovado_no_warning(self):
        aditivo = self.create_aditivo()
        aditivo.arquivo_aditivo_assinado = SimpleUploadedFile("aditivo_assinado.pdf", b'%PDF-1.4\nconteudo', content_type="application/pdf")
        aditivo.documento_assinado_enviado_em = timezone.now()
        aditivo.save(update_fields=["arquivo_aditivo_assinado", "documento_assinado_enviado_em"])

        evento = self.create_event(contrato=self.contrato_terceiro, empresa_terceira=self.contrato_terceiro.empresa_terceira)
        evento.valor_previsto = Decimal("1000.00")
        evento.save(update_fields=["valor_previsto"])

        self.client.force_login(self.suprimento)
        response = self.client.get(reverse("contrato_fornecedor_detalhe", kwargs={"pk": self.contrato_terceiro.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["exibir_warning_valor_eventos"])
        self.assertEqual(response.context["valor_total_contrato_vigente"], Decimal("2500.00"))
        self.assertEqual(response.context["total_eventos_previstos"], Decimal("1000.00"))
        self.assertContains(response, "Atenção: a soma dos valores previstos dos eventos deste contrato")


class DocmGenerationTests(BaseUserTestCase):
    def create_docm_template(self, document_text, header_text=""):
        temp_file = tempfile.NamedTemporaryFile(suffix=".docm", delete=False)
        temp_file.close()
        document_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body>'
            f'<w:p><w:r><w:t>{document_text}</w:t></w:r></w:p>'
            '</w:body>'
            '</w:document>'
        )
        header_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:p><w:r><w:t>{header_text}</w:t></w:r></w:p>'
            '</w:hdr>'
        )
        with zipfile.ZipFile(temp_file.name, "w") as docm_file:
            docm_file.writestr("word/document.xml", document_xml)
            docm_file.writestr("word/header1.xml", header_xml)
        return temp_file.name

    def read_docm_xml(self, response, filename):
        with zipfile.ZipFile(BytesIO(response.content)) as docm_file:
            return docm_file.read(filename).decode("utf-8")

    def setUp(self):
        self.suprimento = self.create_user("supr_docm", "suprimento")
        self.coordenador = self.create_user("coord_docm", "coordenador")
        self.lider = self.create_user("lider_docm", "lider_contrato")
        self.diretoria = self.create_user("dir_docm", "diretoria")
        self.coordenador.centros.add(self.create_center())
        self.cliente = self.create_client("Cliente Docm", "00.000.000/0001-55")
        self.fornecedor = self.create_supplier("Fornecedor Docm", "11.111.111/0001-55")
        self.fornecedor.endereco = "Rua das Flores"
        self.fornecedor.complemento = "Sala 101"
        self.fornecedor.numero = "123"
        self.fornecedor.bairro = "Centro"
        self.fornecedor.municipio = "Belo Horizonte"
        self.fornecedor.estado = "MG"
        self.fornecedor.cep = "30000-000"
        self.fornecedor.telefone = "31 99999-9999"
        self.fornecedor.email = "fornecedor.docm@example.com"
        self.fornecedor.ponto_focal = "Maria Silva"
        self.fornecedor.telefone_focal = "31 98888-8888"
        self.fornecedor.email_focal = "maria.silva@example.com"
        self.fornecedor.informacoes_bancarias = "Banco XPTO Ag 1234 Conta 56789"
        self.fornecedor.save()

        self.contrato_base = self.create_contract(
            codigo="PRJ-DOCM",
            cliente=self.cliente,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            valor_total=Decimal("1500.00"),
        )
        self.solicitacao_prospeccao = SolicitacaoProspeccao.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Servico especializado",
            data_inicio=date(2026, 5, 1),
            data_fim=date(2026, 5, 31),
            fornecedor_escolhido=self.fornecedor,
            status="Planejamento do contrato",
        )
        PropostaFornecedor.objects.create(
            solicitacao=self.solicitacao_prospeccao,
            fornecedor=self.fornecedor,
            valor_proposta=Decimal("1500.00"),
            arquivo_proposta=SimpleUploadedFile("proposta_tecnica.pdf", b'%PDF-1.4\npdf'),
        )
        self.solicitacao_contrato = SolicitacaoContrato.objects.create(
            contrato=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            descricao="Servico contratado",
            data_inicio=date(2026, 6, 1),
            data_fim=date(2026, 6, 30),
            fornecedor_escolhido=self.fornecedor,
            valor_provisionado=Decimal("2500.00"),
            status="Planejamento do contrato",
        )
        PropostaFornecedor.objects.create(
            solicitacao_contrato=self.solicitacao_contrato,
            fornecedor=self.fornecedor,
            valor_proposta=Decimal("2500.00"),
            arquivo_proposta=SimpleUploadedFile("proposta_contrato.pdf", b'%PDF-1.4\npdf'),
        )
        self.contrato_fornecedor = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            empresa_terceira=self.fornecedor,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            status="ativo",
            num_contrato="CT-DOCM-01",
        )
        self.contrato_fornecedor.data_inicio = date(2026, 5, 1)
        self.contrato_fornecedor.data_fim = date(2026, 5, 31)
        self.contrato_fornecedor.objeto = "Servico especializado"
        self.contrato_fornecedor.valor_total = Decimal("1500.00")
        self.contrato_fornecedor.save()
        self.aditivo = AditivoContratoTerceiro.objects.create(
            contrato=self.contrato_fornecedor,
            solicitado_por=self.lider,
            motivo="Prorrogacao contratual",
            valor_total_anterior=Decimal("1500.00"),
            novo_valor_total=Decimal("2500.00"),
            data_fim_anterior=date(2026, 5, 31),
            nova_data_fim=date(2026, 6, 30),
        )
        self.os_solicitacao = self.create_os_request(
            contrato=self.create_supplier_contract(
                cod_projeto=self.contrato_base,
                empresa_terceira=self.fornecedor,
                coordenador=self.coordenador,
                lider_contrato=self.lider,
                guarda_chuva=True,
                num_contrato="CT-OS-DOCM-01",
                status="ativo",
            ),
            solicitante=self.lider,
            lider_contrato=self.lider,
            coordenador=self.coordenador,
            titulo="OS de teste",
            status="pendente_suprimento",
            data_prevista_pagamento=date(2026, 5, 25),
        )
        self.os_solicitacao.descricao = "Execução de serviço especializado"
        self.os_solicitacao.valor_previsto = Decimal("3500.00")
        self.os_solicitacao.prazo_execucao = date(2026, 6, 20)
        self.os_solicitacao.aprovacao_diretor = "aprovado"
        self.os_solicitacao.aprovado_diretor_em = timezone.make_aware(datetime(2026, 5, 15, 14, 35))
        self.os_solicitacao.save(
            update_fields=["descricao", "valor_previsto", "prazo_execucao", "aprovacao_diretor", "aprovado_diretor_em"]
        )
        RegistroAuditoria.objects.create(
            content_object=self.os_solicitacao,
            acao="atualizado",
            usuario=self.diretoria,
            modelo="SolicitacaoOrdemServico",
            representacao_objeto=str(self.os_solicitacao),
            detalhes="POST /ordem-servico/aprovacao-diretoria/",
            data_hora=self.os_solicitacao.aprovado_diretor_em,
        )

    def test_gerar_minuta_contrato_docm_substitui_placeholders(self):
        template_path = self.create_docm_template(
            "__nome_empresa_terceira__ __descricao__ __ valor_proposta__ __valor_proposta_extenso__ __contrato__ __dias_totais__ __data_inicio__ __data_fim__ __documento_proposta__ ☒ ESPECÍFICO    ☐ GUARDA-CHUVA",
            "__numero_revisao__ __data_hoje__ __cod_contrato__",
        )
        self.client.force_login(self.suprimento)

        with patch("gestao_contratos.views.CONTRACT_TEMPLATE_DOCM_PATH", Path(template_path)):
            response = self.client.post(
                reverse("gerar_minuta_contrato_docm", args=[self.solicitacao_prospeccao.id]),
                {
                    "numero_contrato": "CONT-DOCM-001",
                    "objeto": "Servico especializado",
                    "valor_total": "1.500,00",
                    "observacao": "Observacao teste",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/vnd.ms-word.document.macroEnabled.12")
        self.assertIn("Contrato_CONT-DOCM-001.docm", response["Content-Disposition"])
        document_xml = self.read_docm_xml(response, "word/document.xml")
        header_xml = self.read_docm_xml(response, "word/header1.xml")
        self.assertIn("FORNECEDOR DOCM", document_xml)
        self.assertIn("Servico especializado", document_xml)
        self.assertIn("R$ 1.500,00", document_xml)
        self.assertIn("mil e quinhentos reais", document_xml)
        self.assertIn("PRJ-DOCM", document_xml)
        self.assertIn("30 dias", document_xml)
        self.assertIn("01/05/2026", document_xml)
        self.assertIn("31/05/2026", document_xml)
        self.assertIn("proposta_tecnica", document_xml)
        self.assertIn(".pdf", document_xml)
        self.assertIn("☒ ESPECÍFICO    ☐ GUARDA-CHUVA", document_xml)
        self.assertIn("CONT-DOCM-001", header_xml)

    def test_gerar_minuta_contrato_docm_marca_guarda_chuva_quando_for_o_caso(self):
        self.solicitacao_prospeccao.guarda_chuva = True
        self.solicitacao_prospeccao.save(update_fields=["guarda_chuva"])
        template_path = self.create_docm_template(
            "☒ ESPECÍFICO    ☐ GUARDA-CHUVA",
            "__cod_contrato__",
        )
        self.client.force_login(self.suprimento)

        with patch("gestao_contratos.views.CONTRACT_TEMPLATE_DOCM_PATH", Path(template_path)):
            response = self.client.post(
                reverse("gerar_minuta_contrato_docm", args=[self.solicitacao_prospeccao.id]),
                {
                    "numero_contrato": "CONT-DOCM-GC",
                    "objeto": "Servico especializado",
                    "valor_total": "1.500,00",
                    "observacao": "Observacao teste",
                },
            )

        self.assertEqual(response.status_code, 200)
        document_xml = self.read_docm_xml(response, "word/document.xml")
        self.assertIn("☐ ESPECÍFICO    ☒ GUARDA-CHUVA", document_xml)

    def test_gerar_minuta_contrato_contratacao_docm_substitui_placeholders(self):
        template_path = self.create_docm_template(
            "__nome_empresa_terceira__ __descricao__ __ valor_proposta__ __contrato__ __data_inicio__ __data_fim__",
            "__cod_contrato__",
        )
        self.client.force_login(self.suprimento)

        with patch("gestao_contratos.views.CONTRACT_TEMPLATE_DOCM_PATH", Path(template_path)):
            response = self.client.post(
                reverse("gerar_minuta_contrato_contratacao_docm", args=[self.solicitacao_contrato.id]),
                {
                    "numero_contrato": "CONT-DOCM-002",
                    "objeto": "Servico contratado",
                    "valor_total": "2.500,00",
                    "observacao": "Observacao teste",
                },
            )

        self.assertEqual(response.status_code, 200)
        document_xml = self.read_docm_xml(response, "word/document.xml")
        self.assertIn("FORNECEDOR DOCM", document_xml)
        self.assertIn("R$ 2.500,00", document_xml)
        self.assertIn("PRJ-DOCM", document_xml)
        self.assertIn("01/06/2026", document_xml)
        self.assertIn("30/06/2026", document_xml)

    def test_gerar_minuta_contrato_docm_sem_exigir_campos_preenchidos(self):
        template_path = self.create_docm_template(
            "__nome_empresa_terceira__ __descricao__ __contrato__",
            "__cod_contrato__",
        )
        self.client.force_login(self.suprimento)

        with patch("gestao_contratos.views.CONTRACT_TEMPLATE_DOCM_PATH", Path(template_path)):
            response = self.client.post(
                reverse("gerar_minuta_contrato_docm", args=[self.solicitacao_prospeccao.id]),
                {
                    "numero_contrato": "",
                    "objeto": "",
                    "valor_total": "",
                    "observacao": "",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/vnd.ms-word.document.macroEnabled.12")
        document_xml = self.read_docm_xml(response, "word/document.xml")
        self.assertIn("FORNECEDOR DOCM", document_xml)
        self.assertIn("PRJ-DOCM", document_xml)

    def test_gerar_aditivo_contrato_docm_substitui_placeholders(self):
        template_path = self.create_docm_template(
            "__ordem_aditivo__ __numero_contrato__ __data_fim__ __data_inicio_aditivo__ __data_fim_aditivo__ __descricao__ __novo_valor _total__ __novo_valor _total_extenso__ __contrato__ __informacoes_bancarias__ __dias_totais_novo__ __data_inicio__ __nova_data_fim__ __data_hoje_completo__ __nome_empresa__",
            "__ordem_aditivo__ __numero_contrato__ __numero_revisao__ __data_hoje__",
        )
        self.client.force_login(self.suprimento)

        with patch("gestao_contratos.views.ADDENDUM_TEMPLATE_DOCM_PATH", Path(template_path)):
            response = self.client.get(reverse("gerar_aditivo_contrato_docm", args=[self.aditivo.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/vnd.ms-word.document.macroEnabled.12")
        document_xml = self.read_docm_xml(response, "word/document.xml")
        header_xml = self.read_docm_xml(response, "word/header1.xml")
        self.assertIn("1º", document_xml)
        self.assertIn("CT-DOCM-01", document_xml)
        self.assertIn("31/05/2026", document_xml)
        self.assertIn("01/06/2026", document_xml)
        self.assertIn("30/06/2026", document_xml)
        self.assertIn("Servico especializado", document_xml)
        self.assertIn("R$ 2.500,00", document_xml)
        self.assertIn("dois mil e quinhentos reais", document_xml)
        self.assertIn("PRJ-DOCM", document_xml)
        self.assertIn("BANCO XPTO AG 1234 CONTA 56789", document_xml)
        self.assertIn("29 dias", document_xml)
        self.assertIn("FORNECEDOR DOCM", document_xml)
        self.assertIn("CT-DOCM-01", header_xml)

    def test_gerar_aditivo_docm_bloqueia_usuario_sem_permissao(self):
        self.client.force_login(self.lider)

        response = self.client.get(
            reverse("gerar_aditivo_contrato_docm", args=[self.aditivo.id]),
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("contrato_fornecedor_detalhe", args=[self.contrato_fornecedor.id]),
            fetch_redirect_response=False,
        )

    def test_gerar_aditivo_docm_redireciona_quando_modelo_nao_existe(self):
        self.client.force_login(self.suprimento)

        with patch("gestao_contratos.views.ADDENDUM_TEMPLATE_DOCM_PATH", Path("C:/modelo/inexistente_aditivo.docm")):
            response = self.client.get(
                reverse("gerar_aditivo_contrato_docm", args=[self.aditivo.id]),
                follow=False,
            )

        self.assertRedirects(
            response,
            reverse("enviar_documento_aditivo_contrato", args=[self.aditivo.id]),
            fetch_redirect_response=False,
        )

    def test_upload_contrato_os_exibe_botao_gerar_os(self):
        self.client.force_login(self.suprimento)

        response = self.client.get(reverse("upload_contrato_os", args=[self.os_solicitacao.id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("gerar_os_docm", args=[self.os_solicitacao.id]))
        self.assertContains(response, "Gerar OS")

    def test_gerar_os_docm_substitui_placeholders(self):
        template_path = self.create_docm_template(
            "__empresa_terceira__ __num_contrato__ __num_os__ __coordenador__ __lider_contrato__ __objeto_contrato__ __descricao_os__ __prazo_execucao__ __valor_os__ __centro_tecnico__ - __cod_projeto__ __autorizado_diretoria__ __data_autorizacao__ __data_hoje__",
            "",
        )
        self.client.force_login(self.suprimento)

        with patch("gestao_contratos.views.OS_TEMPLATE_DOCM_PATH", Path(template_path)):
            response = self.client.post(reverse("gerar_os_docm", args=[self.os_solicitacao.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/vnd.ms-word.document.macroEnabled.12")
        self.assertIn(f'OS_{self.os_solicitacao.id}.docm', response["Content-Disposition"])
        document_xml = self.read_docm_xml(response, "word/document.xml")
        self.assertIn("FORNECEDOR DOCM", document_xml)
        self.assertIn("CT-OS-DOCM-01", document_xml)
        self.assertIn(str(self.os_solicitacao.id), document_xml)
        self.assertIn(self.coordenador.get_full_name() or self.coordenador.username, document_xml)
        self.assertIn(self.lider.get_full_name() or self.lider.username, document_xml)
        self.assertIn("Objeto contrato fornecedor", document_xml)
        self.assertIn("Execução de serviço especializado", document_xml)
        self.assertIn("20/06/2026", document_xml)
        self.assertNotIn("zero dias", document_xml.lower())
        self.assertIn("R$ 3.500,00", document_xml)
        self.assertIn("tres mil e quinhentos reais", document_xml)
        self.assertIn("CT1", document_xml)
        self.assertIn("PRJ-DOCM", document_xml)
        self.assertIn(self.diretoria.get_full_name() or self.diretoria.username, document_xml)
        self.assertIn("15/05/2026 14:35", document_xml)

    def test_gerar_os_docm_bloqueia_usuario_sem_permissao(self):
        self.client.force_login(self.lider)

        response = self.client.post(
            reverse("gerar_os_docm", args=[self.os_solicitacao.id]),
            follow=False,
        )

        self.assertRedirects(
            response,
            reverse("detalhe_ordem_servico", args=[self.os_solicitacao.id]),
            fetch_redirect_response=False,
        )

    def test_gerar_os_docm_redireciona_quando_modelo_nao_existe(self):
        self.client.force_login(self.suprimento)

        with patch("gestao_contratos.views.OS_TEMPLATE_DOCM_PATH", Path("C:/modelo/inexistente_os.docm")):
            response = self.client.post(
                reverse("gerar_os_docm", args=[self.os_solicitacao.id]),
                follow=False,
            )

        self.assertRedirects(
            response,
            reverse("upload_contrato_os", args=[self.os_solicitacao.id]),
            fetch_redirect_response=False,
        )

    def test_geradores_docm_cobrem_cpf_cnpj_e_campos_endereco_faltantes(self):
        contract_template_path = self.create_docm_template(
            "__cpf_cnpj__ __complemento__ __nome_empresa_terceira__",
            "",
        )
        addendum_template_path = self.create_docm_template(
            "__cpf_cnpj__ __complemento__ __bairro__ __municipio__ __estado__ __cep__ __telefone__ __email__ __ponto_focal__ __telefone_focal__ __email_focal__",
            "☒ ESPECÍFICO    ☐ GUARDA-CHUVA",
        )
        self.client.force_login(self.suprimento)

        with patch("gestao_contratos.views.CONTRACT_TEMPLATE_DOCM_PATH", Path(contract_template_path)):
            contract_response = self.client.post(
                reverse("gerar_minuta_contrato_docm", args=[self.solicitacao_prospeccao.id]),
                {
                    "numero_contrato": "CONT-DOCM-003",
                    "objeto": "Servico contratado",
                    "valor_total": "2.500,00",
                    "observacao": "Observacao teste",
                },
            )

        with patch("gestao_contratos.views.ADDENDUM_TEMPLATE_DOCM_PATH", Path(addendum_template_path)):
            addendum_response = self.client.get(reverse("gerar_aditivo_contrato_docm", args=[self.aditivo.id]))

        self.assertEqual(contract_response.status_code, 200)
        self.assertEqual(addendum_response.status_code, 200)

        contract_document_xml = self.read_docm_xml(contract_response, "word/document.xml")
        addendum_document_xml = self.read_docm_xml(addendum_response, "word/document.xml")
        addendum_header_xml = self.read_docm_xml(addendum_response, "word/header1.xml")

        self.assertIn("11.111.111/0001-55", contract_document_xml)
        self.assertIn("SALA 101", contract_document_xml)
        self.assertIn("11.111.111/0001-55", addendum_document_xml)
        self.assertIn("SALA 101", addendum_document_xml)
        self.assertIn("CENTRO", addendum_document_xml)
        self.assertIn("BELO HORIZONTE", addendum_document_xml)
        self.assertIn("MG", addendum_document_xml)
        self.assertIn("30000-000", addendum_document_xml)
        self.assertIn("31 99999-9999", addendum_document_xml)
        self.assertIn("fornecedor.docm@example.com", addendum_document_xml)
        self.assertIn("MARIA SILVA", addendum_document_xml)
        self.assertIn("31 98888-8888", addendum_document_xml)
        self.assertIn("maria.silva@example.com", addendum_document_xml)
        self.assertIn("☒ ESPECÍFICO    ☐ GUARDA-CHUVA", addendum_header_xml)


class ContractSupplierFileUploadTests(BaseUserTestCase):
    def setUp(self):
        self.suprimento = self.create_user("supuploadcontract", "suprimento")
        self.coordenador = self.create_user("coorduploadcontract", "coordenador")
        self.lider = self.create_user("lideruploadcontract", "lider_contrato")
        self.contrato_base = self.create_contract(
            codigo="PRJ-UP-FILE",
            coordenador=self.coordenador,
            lider_contrato=self.lider,
        )
        self.contrato_terceiro = self.create_supplier_contract(
            cod_projeto=self.contrato_base,
            coordenador=self.coordenador,
            lider_contrato=self.lider,
            num_contrato="CT-UP-FILE",
        )

    def test_contrato_fornecedor_editar_aceita_nome_de_arquivo_longo(self):
        self.client.force_login(self.suprimento)
        long_name = (
            "CT_170_hJ8n0no.2025_-_SUS_-QUIROPTEROLOGICA__CONSULTORIA_"
            "HBR046-23DI02_R1_assinado.pdf"
        )

        response = self.client.post(
            reverse("contrato_fornecedor_editar", args=[self.contrato_terceiro.pk]),
            {
                "lider_contrato": self.lider.pk,
                "condicao_pagamento": "30 dias",
                "num_contrato_arquivo": SimpleUploadedFile(
                    long_name,
                    b"%PDF-1.4 contrato fornecedor",
                    content_type="application/pdf",
                ),
                "num_contrato": "CT-UP-FILE",
                "observacao": "Arquivo longo",
                "cod_projeto": self.contrato_base.pk,
                "prospeccao": "",
                "empresa_terceira": self.contrato_terceiro.empresa_terceira.pk,
                "coordenador": self.coordenador.pk,
                "coordenadores": [self.coordenador.pk],
                "data_inicio": "01-06-2026",
                "data_fim": "30-06-2026",
                "valor_total": "1500.00",
                "status": "ativo",
                "objeto": self.contrato_terceiro.objeto,
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.contrato_terceiro.refresh_from_db()
        saved_name = str(self.contrato_terceiro.num_contrato_arquivo.name)
        self.assertTrue(saved_name.startswith("contrato_do_fornecedor/"))
        self.assertLessEqual(len(saved_name), 255)


class ShortenedUploadPathTests(TestCase):
    def test_shortened_upload_path_limita_nome_e_preserva_diretorio(self):
        upload_path = ShortenedUploadPath("contratos/assinados", "contrato_assinado")
        long_name = (
            "..\\pasta\\CT_170_hJ8n0no.2025_-_SUS_-QUIROPTEROLOGICA__CONSULTORIA_"
            "HBR046-23DI02_R1_assinado_com_nome_muito_maior_do_que_o_storage_suporta.pdf"
        )

        generated = upload_path(instance=None, filename=long_name)

        self.assertTrue(generated.startswith("contratos/assinados/"))
        self.assertTrue(generated.endswith(".pdf"))
        self.assertLessEqual(len(generated), 255)
        self.assertNotIn("..", generated)
        self.assertNotIn("\\", generated)


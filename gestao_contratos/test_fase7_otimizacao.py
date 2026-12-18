from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from django.db import connection
from django.test import SimpleTestCase
from openpyxl import Workbook, load_workbook

from .financial_exports import MONEY_FORMAT, table
from . import bm_cycles, test_financeiro_fase2 as financial_fixtures
from .tests import BaseUserTestCase
from .views import business_days_between, replace_placeholders_in_docm


class Fase7CaracterizacaoTests(SimpleTestCase):
    def test_sla_conta_inicio_exclusivo_fim_inclusivo(self):
        monday = date(2026, 1, 5)
        for start_offset in range(7):
            start = monday + timedelta(days=start_offset)
            holidays = {start, start + timedelta(days=3), start + timedelta(days=8)}
            for days in (-2, 0, 1, 5, 6, 7, 8, 14, 47, 366, 2400):
                end = start + timedelta(days=days)
                for calendar in (None, set(), holidays):
                    dates = (start + timedelta(days=i) for i in range(1, days + 1))
                    expected = sum(day.weekday() < 5 and day not in (calendar or ()) for day in dates)
                    self.assertEqual(business_days_between(start, end, calendar), expected)
        self.assertEqual(business_days_between(date.max - timedelta(days=1), date.max), 1)

    def test_docm_preserva_macros_xml_sem_alteracoes_e_substituicao_sequencial(self):
        ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        untouched = f'<w:document xmlns:w="{ns}"><w:p><w:r><w:t>Sem marcador</w:t></w:r></w:p></w:document>'.encode()
        document = (f'<w:document xmlns:w="{ns}"><w:p/><w:p><w:r><w:t>__no</w:t></w:r>'
                    '<w:r><w:t>me__</w:t></w:r></w:p></w:document>').encode()
        source = BytesIO()
        with ZipFile(source, "w", ZIP_DEFLATED) as doc:
            doc.writestr("word/document.xml", document)
            doc.writestr("word/header1.xml", untouched)
            doc.writestr("word/vbaProject.bin", b"macro\x00")
        output = replace_placeholders_in_docm(source, {"__nome__": "__cliente__", "__cliente__": "A & B"})
        with ZipFile(BytesIO(output)) as actual:
            self.assertEqual(actual.namelist(), ["word/document.xml", "word/header1.xml", "word/vbaProject.bin"])
            self.assertEqual(actual.read("word/header1.xml"), untouched)
            self.assertEqual(actual.read("word/vbaProject.bin"), b"macro\x00")
            self.assertIn(b"A &amp; B", actual.read("word/document.xml"))
            self.assertNotIn(b"__cliente__", actual.read("word/document.xml"))
            self.assertTrue(all(member.compress_type == ZIP_DEFLATED for member in actual.infolist()))

    def test_tabela_excel_preserva_estilos_e_tipos_em_multiplas_abas(self):
        workbook = Workbook(write_only=True)
        expected_day = date(2026, 1, 5)
        for sheet_name in ("Principal", "Histórico"):
            table(workbook, sheet_name, ("Texto", "Valor", "Data", "Ausente"),
                  [("=texto", Decimal("10.25"), expected_day, None), ("Duas\nlinhas", -2, None, None)],
                  money=(2,), dates=(3,), wrap=(1, 4), row_height=90)
        stream = BytesIO()
        workbook.save(stream)
        stream.seek(0)
        output = load_workbook(stream)
        try:
            self.assertEqual(output.sheetnames, ["Principal", "Histórico"])
            for sheet in output:
                self.assertEqual(sheet.freeze_panes, "A2")
                self.assertEqual(sheet.auto_filter.ref, "A1:D3")
                self.assertEqual(sheet.sheet_format.defaultRowHeight, 90)
                self.assertEqual(sheet.column_dimensions["A"].width, 24)
                self.assertTrue(sheet["A1"].font.bold)
                self.assertEqual(sheet["B1"].fill.fgColor.rgb, "000D7E66")
                self.assertEqual((sheet["A2"].value, sheet["A2"].data_type), ("'=texto", "s"))
                self.assertEqual((sheet["A3"].value, sheet["A3"].alignment.vertical), ("Duas\nlinhas", "top"))
                self.assertEqual((sheet["B2"].value, sheet["B2"].number_format), (10.25, MONEY_FORMAT))
                self.assertEqual((sheet["C2"].value.date(), sheet["C2"].number_format), (expected_day, "dd/mm/yyyy"))
                self.assertIsNone(sheet["D2"].value)
                self.assertTrue(sheet["D2"].alignment.wrap_text)
        finally:
            output.close()


class Fase7FuncoesSQLiteTests(BaseUserTestCase):
    def test_valores_do_ciclo_refletem_gravacao_entre_comandos(self):
        finance = self.create_user("f7_fin", "financeiro")
        leader = self.create_user("f7_lider", "lider_contrato")
        project = self.create_contract(lider_contrato=leader)
        contract = self.create_supplier_contract(cod_projeto=project, lider_contrato=leader)
        origin = self.create_event(contrato=contract)
        from .models import BM

        bm = BM.objects.create(contrato=contract, evento=origin, numero_bm=15, parcela_paga=1,
                               valor_pago=Decimal("100"), data_pagamento=date(2026, 11, 15),
                               status_gerente="aprovado", aprovacao_pagamento="aprovado")
        sql = (
            "SELECT hidro_bm_cycle_authorized_cents(%s), hidro_bm_cycle_balance(%s), "
            "hidro_bm_cycle_unbilled(%s)"
        )
        with connection.cursor() as cursor:
            self.assertEqual(cursor.execute(sql, [bm.pk] * 3).fetchone(), (10000, 0, 0))
            bm_cycles.process_bm(bm.pk, finance, today=date(2026, 11, 15))
            self.assertEqual(cursor.execute(sql, [bm.pk] * 3).fetchone(), (10000, 10000, 10000))
            financial_fixtures.FinanceiroFase2Tests.nf(self, bm, value="25")
            self.assertEqual(cursor.execute(sql, [bm.pk] * 3).fetchone(), (10000, 10000, 7500))
            self.assertEqual(cursor.execute(sql, [None] * 3).fetchone(), (0, 0, 0))

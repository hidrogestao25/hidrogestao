"""Gera bancos sintéticos por escala usando os models e serviços da aplicação."""
import argparse
from collections import Counter
from datetime import date, timedelta
from itertools import cycle
import json
import random
import sqlite3
from zipfile import ZipFile

from .sandbox import configure, run_directory


SIZES = {
    384: (10, 30, 50, 100, 300),
    1000: (30, 100, 200, 500, 800),
    5000: (75, 250, 500, 2000, 4000),
    10000: (150, 500, 1000, 5000, 8000),
    25000: (300, 1000, 2500, 10000, 20000),
}
ROLES = tuple(
    role for role, count in (
        ("suprimento", 5), ("financeiro", 5), ("diretoria", 2),
        ("gerente_contrato", 2), ("lider_contrato", 3), ("coordenador", 2), ("gerente", 1)
    ) for _ in range(count)
)
PASSWORD = "Somente-Carga-Hidro-Sintetica-2026!"
WINDOW = {"data_inicial": "2026-11-01", "data_limite": "2026-11-30"}
TODAY = date(2026, 12, 16)


def chunk_indices(start, end, size=100):
    for first in range(start, end, size):
        yield range(first, min(first + size, end))


def seed(directory, database, volumes, users, number, distribution, legacy_os_projects=False):
    configure(directory, database)
    import django
    django.setup()
    from django.conf import settings
    from django.contrib.auth.models import Permission
    from django.contrib.auth.hashers import make_password
    from django.core.exceptions import ValidationError
    from django.core.management import call_command
    from django.db import connection, transaction
    from django.utils import timezone

    from gestao_contratos import bm_cycles, models as m
    from gestao_contratos import payment_services as payments
    from gestao_contratos.solicitacao_services import alterar_solicitacao
    from gestao_contratos.test_auditoria import pdf
    from gestao_contratos.tests import BaseUserTestCase

    rand = random.Random(number)
    call_command("migrate", interactive=False, verbosity=0)
    options = dict(seed=number, distribution=distribution, users=users, window=WINDOW,
                   legacy_os_projects=legacy_os_projects)
    principals, members = {}, []
    clients, projects, suppliers, contracts, events, orders, requests, addenda = [], [], [], [], [], [], [], []
    bms, invoices, payable = [], [], []
    declined = Counter()
    helper = BaseUserTestCase()
    hash_value = make_password(PASSWORD)
    with transaction.atomic():
        centers = [helper.create_center(codigo=f"CT-CARGA-{i:02d}", nome=f"Centro sintético {i}") for i in range(8)]
        # Intercala perfis também nos degraus iniciais.
        roles = ["suprimento", "financeiro", "diretoria", "gerente_contrato", "lider_contrato",
                 "coordenador", "suprimento", "financeiro", "lider_contrato", "gerente",
                 "suprimento", "financeiro", "diretoria", "coordenador", "lider_contrato",
                 "suprimento", "financeiro", "gerente_contrato", "suprimento", "financeiro"]
        assert Counter(roles) == Counter(ROLES)
        for i, role in zip(range(users), cycle(roles)):
            username = f"hidro-carga-{i:03d}"
            user = m.User.objects.create(username=username, first_name=f"Carga {i:03d}",
                                         email=f"{username}@example.invalid", password=hash_value, grupo=role)
            user.centros.add(centers[i % len(centers)])
            # A afiliação ao primeiro centro mantém um subconjunto comum de leitura.
            user.centros.add(centers[0])
            if role == "suprimento":
                user.user_permissions.add(*Permission.objects.filter(
                    content_type__app_label="gestao_contratos",
                    codename__in=["arquivar_solicitacaoordemservico", "cancelar_solicitacaoordemservico"],
                ))
            members.append({"username": username, "role": role, "id": user.pk})
            principals.setdefault(role, []).append(user)
        for day in (date(2026, 10, 31), date(2026, 11, 28), date(2026, 12, 28), date(2027, 1, 28)):
            m.CalendarioPagamento.objects.create(data_pagamento=day, observacao="Calendário sintético")
        m.Feriado.objects.create(data=date(2026, 11, 20), nome="Feriado sintético", ativo=True)
    supply = principals["suprimento"][0]
    finance = principals["financeiro"][0]
    leaders = principals["lider_contrato"]
    coordinators = principals["coordenador"]
    media = settings.MEDIA_ROOT / "modelos_word"
    media.mkdir(parents=True, exist_ok=True)
    xml = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           '<w:body><w:p><w:r><w:t>Documento sintético __num_os__ __nome_empresa__ '
           '__valor_os__ __cod_projeto__</w:t></w:r></w:p></w:body></w:document>')
    for model in ("Modelo Ordem de Serviço.docm", "Modelo Contrato.docm", "Modelo Aditivo.docm"):
        with ZipFile(media / model, "w") as archive:
            archive.writestr("word/document.xml", xml)
            archive.writestr("word/vbaProject.bin", b"MARCADOR-SINTETICO-SEM-MACRO")

    def add_roster(target):
        project_count, supplier_count, contract_count, order_count, _ = target
        with transaction.atomic():
            for i in range(len(projects), project_count):
                if i % 3 == 0:
                    clients.append(helper.create_client(nome=f"Cliente sintético {i:04d}",
                                                        cpf_cnpj=f"{10000000000000+i:014d}"))
                lead = leaders[i % len(leaders)]
                coord = coordinators[i % len(coordinators)]
                project = helper.create_contract(codigo=f"CARGA-P{i:04d}", cliente=clients[-1],
                                                  lider_contrato=lead, coordenador=coord)
                if i % 17 == 16:
                    project.status = "encerrado"
                    project.save(update_fields=["status"])
                projects.append(project)
            for i in range(len(suppliers), supplier_count):
                suppliers.append(helper.create_supplier(nome=f"Fornecedor Sintético {i:04d}",
                                                        cpf_cnpj=f"{20000000000000+i:014d}"))
            for i in range(len(contracts), contract_count):
                p = projects[i % len(projects)]
                contract = helper.create_supplier_contract(
                    cod_projeto=p, empresa_terceira=suppliers[i % len(suppliers)],
                    num_contrato=f"CARGA-C{i:04d}", lider_contrato=p.lider_contrato,
                    coordenador=p.coordenador, guarda_chuva=i % 7 == 0,
                    status="encerrado" if i % 19 == 18 else "ativo")
                contracts.append(contract)
                events.append(helper.create_event(contrato=contract, data_prevista=date(2026, 11, 19)))
                if i % 13 == 0:
                    req = helper.create_os_request(contrato=contract, solicitante=p.lider_contrato,
                                                   lider_contrato=p.lider_contrato,
                                                   titulo=f"OS solicitada sintética {i}")
                    requests.append(req)
                    addenda.append(m.AditivoContratoTerceiro.objects.create(
                        contrato=contract, solicitado_por=p.lider_contrato, motivo="Aditivo sintético"))
            for i in range(len(orders), order_count):
                contract = contracts[i % len(contracts)]
                project = contract.cod_projeto
                order = helper.create_os(contrato=contract, titulo=f"OS sintética {i}",
                                         lider_contrato=project.lider_contrato, coordenador=project.coordenador,
                                         data_prevista_pagamento=date(2026, 11, 10 + i % 16))
                project_variant = i if legacy_os_projects else i // len(contracts)
                if contract.guarda_chuva and project_variant % 2 == 1:
                    # A referência do projeto atendido é fixada antes do primeiro BM.
                    alternate = projects[(project.pk + 2) % len(projects)]
                    order.cod_projeto = alternate
                    order.lider_contrato = alternate.lider_contrato
                    order.coordenador = alternate.coordenador
                    order.save(update_fields=["cod_projeto", "lider_contrato", "coordenador"])
                orders.append(order)

    def create_bm(i, invoice_due):
        day = date(2026, 11, 10 + i % 16) if i % 10 != 9 else date(2026, 10, 20)
        index = rand.randrange(len(contracts))
        if distribution == "concentrada" and i % 10 < 8:
            index %= 3
        if i % 3 == 0 and i > 0:
            order = orders[rand.randrange(len(orders))] if distribution == "dispersa" else orders[index]
            relations = {"contrato": order.contrato, "os": order}
        else:
            relations = {"contrato": contracts[index], "evento": events[index]}
        approved = i % 8 >= 2
        bm = m.BM.objects.create(
            **relations, numero_bm=i + 1, parcela_paga=1, valor_pago="100.00",
            data_pagamento=day, status_gerente="aprovado" if approved else "pendente",
            aprovacao_pagamento="aprovado" if approved and i % 7 else "pendente",
            **({"arquivo_bm": pdf()} if i == 0 else {}),
        )
        bms.append(bm)
        if not invoice_due:
            return bm, None
        nf = m.NF.objects.create(
            contrato=bm.contrato_financeiro, evento=bm.evento, os=bm.os, bm=bm,
            numero_nf=f"CARGA-{i:06}", serie="S", tipo_documento="nf",
            valor_pago="80.00", valor_pago_liquido=None if i % 11 == 0 else "75.25",
            parcela_paga=1, data_pagamento=day, data_emissao=day - timedelta(days=1),
            vencimento_original=day,
        )
        invoices.append(nf.pk)
        if approved and i % 7 and i % 13 and i % 23:
            payable.append(nf.pk)
        return bm, nf

    def enrich(bm, nf, index):
        try:
            if nf and index % 23 == 0 and bm.aprovacao_pagamento == "aprovado":
                move, _ = payments.record_payment(nf_id=nf.pk, user=finance,
                    valor="80.00" if index % 46 == 0 else "20.00", data_pagamento=bm.data_pagamento,
                    key=f"fixture-payment-{index}")
                if index % 46 == 0:
                    payments.reverse_payment(movement_id=move.pk, user=supply, valor="5.00",
                        data_estorno=bm.data_pagamento, motivo="Estorno sintético", key=f"fixture-reverse-{index}")
            elif nf and index % 43 == 0:
                payments.schedule(nf_id=nf.pk, user=supply, valor="10.00", data_prevista=date(2026, 12, 24),
                                  motivo="Programação sintética", key=f"fixture-schedule-{index}")
            if index % 41 == 0 and bm.aprovacao_pagamento == "aprovado":
                bm_cycles.process_bm(bm.pk, supply, today=TODAY, reprogram_only=True)
        except ValidationError as error:
            declined[type(error).__name__] += 1

    for total in volumes:
        target = SIZES[total]
        add_roster(target)
        first_bm = len(bms)
        need = target[-1] - len(invoices)
        with_invoice = set(rand.sample(range(first_bm, total), need))
        for ix in chunk_indices(first_bm, total):
            extras = []
            with transaction.atomic():
                for i in ix:
                    bm, nf = create_bm(i, i in with_invoice)
                    if i % 23 == 0 or i % 41 == 0 or i % 43 == 0:
                        extras.append((bm, nf, i))
            for example in extras:
                enrich(*example)
        if first_bm == 0:
            for index, operation in ((1, "arquivar"), (2, "cancelar")):
                try:
                    alterar_solicitacao(model=m.SolicitacaoOrdemServico, pk=requests[index].pk,
                                        user=supply, operacao=operation, motivo="Estado sintético de teste")
                except (ValidationError, ValueError):
                    declined[operation] += 1
        path = directory / f"fixture-{total}.sqlite3"
        if path.exists():
            raise FileExistsError(path)
        with sqlite3.connect(path) as target_db:
            connection.connection.backup(target_db)
            check = target_db.execute("PRAGMA integrity_check").fetchall()
            assert check == [("ok",)], check
            fk = target_db.execute("PRAGMA foreign_key_check").fetchall()
            assert not fk, fk
        assert len(bms) == total and len(invoices) == target[-1]
        manifest = {
            **options, "volumes": dict(projects=len(projects), suppliers=len(suppliers),
                contracts=len(contracts), orders=len(orders), bms=len(bms), invoices=len(invoices)),
            "login": members, "projects": [p.pk for p in projects], "suppliers": [p.pk for p in suppliers],
            "contracts": [p.pk for p in contracts], "orders": [p.pk for p in orders],
            "requests": [p.pk for p in requests], "addenda": [p.pk for p in addenda],
            "bms": [p.pk for p in bms], "without_nf": [p.pk for i, p in enumerate(bms)
                if i >= first_bm and i not in with_invoice and p.aprovacao_pagamento == "aprovado"],
            "invoices": invoices, "payable": payable,
            "private_file": bms[0].arquivo_bm.name,
            "counts": {model.__name__: model.objects.count() for model in (
                m.Cliente, m.Evento, m.SolicitacaoOrdemServico, m.AditivoContratoTerceiro,
                m.PagamentoNF, m.ProgramacaoPagamento, m.ReprogramacaoPagamento,
                m.CicloPagamentoBM, m.RegistroAuditoria
            )},
            "declined_by_service": dict(declined), "foreign_key_errors": len(fk),
            "integrity_check": check[0][0], "bytes": path.stat().st_size,
        }
        target_manifest = directory / f"fixture-{total}.json"
        target_manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        print("FIXTURE", total, manifest["counts"], path.stat().st_size, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("--volumes", nargs="+", type=int, choices=tuple(SIZES), default=list(SIZES)[:-1])
    parser.add_argument("--users", type=int, default=200)
    parser.add_argument("--seed", type=int, default=42616)
    parser.add_argument("--distribution", choices=("dispersa", "concentrada"), default="dispersa")
    parser.add_argument("--legacy-os-projects", action="store_true",
                        help="Reproduz a alternância por paridade das bases da primeira campanha.")
    args = parser.parse_args()
    if args.users < len(ROLES):
        parser.error("São necessários pelo menos 20 usuários para representar todos os perfis.")
    directory = run_directory(args.root, create=True)
    database = directory / "build.sqlite3"
    if database.exists():
        parser.error("Use um diretório novo para gerar a base.")
    minimum = min(args.volumes)
    # As populações crescem sem remoções, preservando as transições de cada escala.
    levels = sorted(set(args.volumes) | ({384} if minimum != 384 else set()))
    seed(directory, database, levels, args.users, args.seed, args.distribution, args.legacy_os_projects)


if __name__ == "__main__":
    main()

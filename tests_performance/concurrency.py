"""Testes por barreira para operações reais e leituras autenticadas da aplicação."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import json
from threading import Barrier
from time import perf_counter
from uuid import uuid4

from .http_client import Client, hidden
from .integrity import save, snapshot
from .run import prepare, servers
from .sandbox import configure, run_directory
from .scenarios import TODAY, payment


PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


def paired(actions):
    from django.core.exceptions import PermissionDenied, ValidationError
    from django.db import OperationalError, close_old_connections, connections

    barrier = Barrier(len(actions))

    def execute(action):
        start = perf_counter()
        close_old_connections()
        try:
            barrier.wait(timeout=12)
            return {**action(), "pair_ms": round((perf_counter() - start) * 1000, 2)}
        except (PermissionDenied, ValidationError) as error:
            return {"outcome": "business_rejection", "reason": str(error)}
        except OperationalError as error:
            return {"outcome": "technical", "reason": str(error), "lock": int("lock" in str(error).lower())}
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(actions)) as pool:
        jobs = [pool.submit(execute, action) for action in actions]
        return [job.result() for job in jobs]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("tag", default="CONCORRENCIA")
    parser.add_argument("--volume", type=int, default=384)
    parser.add_argument("--journal", choices=("DELETE", "WAL"), default="DELETE")
    parser.add_argument("--busy", type=float)
    parser.add_argument("--workers", type=int, choices=(1, 2, 3, 4), default=2)
    opts = parser.parse_args()
    root = run_directory(opts.root)
    if not opts.tag.replace("-", "").replace("_", "").isalnum():
        parser.error("Use uma etiqueta local alfanumérica.")
    box, path, data = prepare(root, opts.volume, opts.tag, opts.journal)
    configure(root, path, busy=opts.busy)
    import django
    django.setup()
    from django.db import connections
    from django.utils import timezone
    from gestao_contratos import bm_cycles as cycles, models as m
    from gestao_contratos import payment_services as services
    from gestao_contratos.test_auditoria import pdf
    from gestao_contratos.tests import BaseUserTestCase
    from gestao_contratos.views import criar_contrato_se_aprovado

    helper = BaseUserTestCase()
    today = date.fromisoformat(TODAY)
    fixed = date(2026, 11, 18)
    supply = list(m.User.objects.filter(grupo="suprimento").order_by("pk")[:2])
    finance = list(m.User.objects.filter(grupo="financeiro").order_by("pk")[:2])
    director = list(m.User.objects.filter(grupo="diretoria").order_by("pk")[:2])
    coordinator = m.User.objects.filter(grupo="coordenador").first()
    contract = m.ContratoTerceiros.objects.get(pk=data["contracts"][0])
    event = m.Evento.objects.filter(contrato_terceiro=contract).first()
    increment = 0
    results = []
    clients = []

    def new_bm(*, origin=None, director_status="aprovado"):
        nonlocal increment
        increment += 1
        relation = {"evento": event} if origin is None else {"os": origin}
        return m.BM.objects.create(contrato=contract, numero_bm=150000+increment, parcela_paga=1,
                                   valor_pago="100.00", data_pagamento=fixed, status_gerente="aprovado",
                                   aprovacao_pagamento=director_status, **relation)

    def new_nf(bm):
        return m.NF.objects.create(bm=bm, evento=bm.evento, os=bm.os, contrato=bm.contrato_financeiro,
                                   numero_nf=f"CONC-{bm.pk}", serie="C", tipo_documento="nf",
                                   data_emissao=fixed, data_pagamento=fixed, parcela_paga=1,
                                   valor_pago="80.00", valor_pago_liquido="75.00")

    def http(client, name, path, **options):
        row, body = client.request(name, path, **options)
        if "json" in row["content_type"]:
            row["json_body"] = json.loads(body)
        return row

    def image_nf(client, bm, number):
        url = f"/evento/{bm.evento_id}/cadastrar-nf/" if bm.evento_id else f"/os/{bm.os_id}/cadastrar-nf/"
        ready, content = client.request("nf-form", url, params={"bm": bm.pk}, capture=True)
        token = hidden(content, "submission_token")
        if not token or ready["status"] != 200:
            raise ValueError(f"Formulário de NF indisponível: {ready['status']}.")
        fields = {"bm": bm.pk, "numero_nf": number, "serie": "CC", "tipo_documento": "nf",
                  "data_emissao": fixed.isoformat(), "valor_pago": "30,00", "valor_pago_liquido": "26,00",
                  "parcela_paga": 1, "data_pagamento": fixed.isoformat(), "submission_token": token}
        return lambda: http(client, "nf-create", url, post=fields, kind="status", business="write",
                            multipart=[("arquivo_nf", "nota-sintetica.pdf", PDF)], allow=(400, 409))

    def nf_equivalent(bm, quantity):
        rows = list(m.NF.objects.filter(bm=bm).values("valor_pago", "valor_pago_liquido"))
        return len(rows) == quantity and all(
            row == {"valor_pago": Decimal("30.00"), "valor_pago_liquido": Decimal("26.00")} for row in rows
        )

    def export(client):
        return http(client, "xlsx-contas", "/financeiro/relatorios/contas/",
                    params={"historico": "1"}, kind="xlsx", capture=True)

    def forecast(client):
        return http(client, "previsao", "/previsao-pagamentos/", params=data["window"])

    def do(name, actions, verify):
        try:
            rows = paired(actions)
            valid, state = verify(rows)
            status = "passou" if valid and not any(r["outcome"] in ("technical", "functional") for r in rows) else "falhou"
            item = dict(case=name, status=status, actions=rows, state=state)
        except Exception as error:
            item = dict(case=name, status="bloqueado", reason=f"{type(error).__name__}: {error}")
        results.append(item)
        save(box / "results.json", results)
        print(json.dumps(item, ensure_ascii=False), flush=True)

    def check_payment(nf, cents, count):
        from gestao_contratos.payment_queries import invoice_paid_cents
        return lambda _: (invoice_paid_cents(nf) == cents and nf.movimentos.count() == count,
                          {"signed_cents": invoice_paid_cents(nf), "movements": nf.movimentos.count()})

    def check_nf(bm):
        return lambda _: (nf_equivalent(bm, 1), {"invoices": m.NF.objects.filter(bm=bm).count()})

    def model_check(name, call, verify):
        try:
            actions = call()
        except Exception as error:
            results.append(dict(case=name, status="bloqueado", reason=f"{type(error).__name__}: {error}"))
            save(box / "results.json", results)
            return
        do(name, actions, verify)

    before = snapshot(path)
    save(box / "before.json", before)
    with servers(root, box, path, 6, opts.workers, opts.busy, False, "auto") as configs:
        for j, user in enumerate([*supply, *finance, *director, coordinator]):
            client = Client(configs[j % len(configs)]["port"], user.grupo)
            login = client.login(user.username)
            if len(login) != 2 or login[1]["outcome"] != "ok":
                raise RuntimeError(f"Autenticação sintética indisponível para perfil {user.grupo}.")
            clients.append(client)
        s0, s1, f0, f1, d0, d1, co = clients
        try:
            bm = new_bm()
            model_check("01-nf-mesmo-bm-identidade-fiscal", lambda: (
                image_nf(f0, bm, f"CUR-{bm.pk}"), image_nf(f1, bm, f"CUR-{bm.pk}")), check_nf(bm))
            inv = new_nf(new_bm())
            do("02a-liquidacao-identica-saldo-limitado", [
                lambda: payment(f0, inv.pk, key="mesma-chamada", value="80,00", allow=(400,409)),
                lambda: payment(f1, inv.pk, key="mesma-chamada", value="80,00", allow=(400,409)),
            ], check_payment(inv, 8000, 1))
            inv = new_nf(new_bm())
            # Sessões separadas do mesmo ator para simular a repetição idempotente.
            replay = Client(configs[-1]["port"], finance[0].grupo)
            clients.append(replay)
            replay.login(finance[0].username)
            do("02b-reenvio-mesma-chave-mesmo-ator", [
                lambda: payment(f0, inv.pk, key="replay-curto"), lambda: payment(replay, inv.pk, key="replay-curto"),
            ], check_payment(inv, 25, 1))
            bm = new_bm()
            model_check("03-cadastro-nf-durante-previsao", lambda: (
                image_nf(f0, bm, f"CUR-{bm.pk}"), lambda: forecast(d0)), check_nf(bm))
            bm = new_bm(director_status="pendente")
            def approval(rows):
                bm.refresh_from_db()
                return bm.aprovacao_pagamento == "aprovado" and rows[0].get("json_body", {}).get("success"), {
                    "approval": bm.aprovacao_pagamento}
            do("04-aprovacao-e-consulta-mesmo-bm", [
                lambda: http(d0, "aprovar-bm", f"/bms/{bm.pk}/avaliar/",
                             post={"acao": "aprovar_pagamento"}, kind="status", business="write"),
                lambda: http(s0, "detalhe-bm", f"/bms/{bm.pk}/financeiro/"),
            ], approval)
            inv = new_nf(new_bm())
            do("05-pagamento-durante-relatorio", [lambda: payment(f0, inv.pk), lambda: export(f1)],
               check_payment(inv, 25, 1))
            inv = new_nf(new_bm())
            initial, _ = services.record_payment(nf_id=inv.pk, user=finance[0], valor="20.00",
                                                 data_pagamento=fixed, key="pre-estorno")
            do("06-estorno-durante-consulta", [
                lambda: http(s0, "estorno", f"/notas-fiscais/{inv.pk}/pagamentos/{initial.pk}/estorno/",
                    post={"key": "cur-reverse", "valor": "5,00", "motivo": "Estorno sintético",
                          "data_estorno": TODAY}, ajax=True, kind="json", business="write"),
                lambda: http(f1, "consulta-nf", f"/notas-fiscais/{inv.pk}/"),
            ], check_payment(inv, 1500, 2))
            bm = new_bm()
            plan = cycles.reprogramming_plan(cycles.raw_connection(), bm.pk)
            fields = {k: plan[k] for k in ("cycle_id", "version", "balance_cents", "calendar_id", "next_date")}
            def reprogram(user):
                results = cycles.process_bm(bm.pk, user, reason="Concorrência sintética",
                                            reprogram_only=True, expected=fields)
                return {"outcome": "ok", "created_cycles": results["created"]}
            def cycles_check(rows):
                qs = m.CicloPagamentoBM.objects.filter(bm_id=bm.pk)
                heads = qs.filter(sucessor__isnull=True).count()
                return qs.count() == 2 and heads == 1 and sum(r["outcome"] == "ok" for r in rows) == 1, {
                    "cycles": qs.count(), "heads": heads}
            do("07-reprogramacao-simultanea", [lambda: reprogram(supply[0]), lambda: reprogram(finance[1])], cycles_check)
            state = cycles.cycle_state(cycles.raw_connection(), bm.pk)
            def revision(user, value):
                obj = cycles.change_director(state["cycle"]["id"], user, value, "Concorrência sintética",
                    expected_version=state["version"], expected_decision=cycles.decision_version(state))
                return {"outcome": "ok", "revision_id": obj.pk}
            def check_revision(_):
                count = m.RevisaoDiretoriaCicloBM.objects.filter(ciclo_id=state["cycle"]["id"]).count()
                return count == 1, {"revisions": count}
            if state["cycle"]:
                do("08-decisoes-concorrentes-mesmo-ciclo", [
                    lambda: revision(director[0], True), lambda: revision(director[1], False),
                ], check_revision)
            else:
                results.append(dict(case="08-decisoes-concorrentes-mesmo-ciclo", status="bloqueado",
                                    reason="O cenário anterior não produziu ciclo vigente."))
                save(box / "results.json", results)
            inv = new_nf(new_bm())
            do("09-indicadores-durante-pagamento", [
                lambda: payment(f0, inv.pk), lambda: http(s0, "indicadores", "/indicadores-suprimento/"),
            ], check_payment(inv, 25, 1))
            calendar_day = date(2027, 2, 7)
            def calendar():
                item = m.CalendarioPagamento.objects.create(data_pagamento=calendar_day, observacao="Teste controlado")
                return {"outcome": "ok", "calendar_id": item.pk, "surface": "ORM do fixture"}
            do("10-calendario-durante-previsao", [calendar, lambda: forecast(d1)],
               lambda _: (m.CalendarioPagamento.objects.filter(data_pagamento=calendar_day).count() == 1,
                           {"calendar_date": calendar_day.isoformat()}))
            do("11-planilhas-simultaneas", [lambda: export(f0), lambda: export(f1)],
               lambda rows: (all(r["outcome"]=="ok" for r in rows), {"bytes": [r["size"] for r in rows]}))
            request = m.SolicitacaoOrdemServico.objects.filter(arquivada=False,cancelada_em__isnull=True).first()
            def docm(client):
                return http(client, "docm", f"/ordem-servico/{request.pk}/gerar-docm/",
                            post={}, kind="docm", capture=True, business="read")
            do("12-documentos-simultaneos", [lambda: docm(s0), lambda: docm(s1)],
               lambda rows: (all(r["outcome"]=="ok" for r in rows), {"bytes": [r["size"] for r in rows]}))
            n0, n1 = new_nf(new_bm()), new_nf(new_bm())
            def upload(client, nf):
                return payment(client, nf.pk, multipart=[("comprovante", "recibo-sintetico.pdf", PDF)])
            def check_files(_):
                files = [nf.movimentos.get().comprovante for nf in (n0, n1)]
                return (len({file.name for file in files}) == 2 and all(file.storage.exists(file.name) for file in files),
                        {"receipts": len(files), "distinct": len({file.name for file in files})})
            do("13-uploads-simultaneos", [lambda: upload(f0, n0), lambda: upload(f1, n1)], check_files)
            req = helper.create_os_request(contrato=contract, solicitante=contract.lider_contrato,
                                           lider_contrato=contract.lider_contrato, titulo="Concorrência de arquivamento")
            def archive(client, action):
                return http(client, action, f"/solicitacoes/os/{req.pk}/estado/{action}/",
                            post={"motivo": "Ensaio da operação", "token": str(uuid4()), "confirmar": "on"}, want=302,
                            kind="status", business="write")
            def check_req(_):
                req.refresh_from_db()
                return req.cancelada and req.arquivada, {"cancelada": req.cancelada, "arquivada": req.arquivada}
            do("14-arquivamento-e-cancelamento", [lambda: archive(s0,"arquivar"), lambda: archive(s1,"cancelar")],
               check_req)
            o0 = helper.create_os(contrato=contract, titulo="Guarda-chuva projeto A")
            o1 = helper.create_os(contrato=contract, titulo="Guarda-chuva projeto B")
            alternate = m.Contrato.objects.exclude(pk=contract.cod_projeto_id).first()
            o1.cod_projeto = alternate
            o1.coordenador = alternate.coordenador
            o1.lider_contrato = alternate.lider_contrato
            o1.save(update_fields=["cod_projeto","coordenador","lider_contrato"])
            b0, b1 = new_bm(origin=o0), new_bm(origin=o1)
            model_check("15-guarda-chuva-projetos-distintos", lambda: (
                image_nf(f0, b0, f"GUARDA-{b0.pk}"), image_nf(f1, b1, f"GUARDA-{b1.pk}")),
                lambda _: (nf_equivalent(b0, 1) and nf_equivalent(b1, 1),
                           {"project_0": o0.cod_projeto_id, "project_1": o1.cod_projeto_id}))
            n0, n1 = new_nf(new_bm()), new_nf(new_bm())
            do("16-bms-distintos-mesmo-contrato", [lambda: payment(f0,n0.pk), lambda: payment(f1,n1.pk)],
               lambda _: (n0.movimentos.count() == n1.movimentos.count() == 1,
                          {"invoice_0": n0.pk, "invoice_1": n1.pk}))
            private_path = "/arquivos/" + data["private_file"]
            unauth = Client(configs[0]["port"], "anonimo")
            clients.append(unauth)
            do("17-controles-legitimos-de-acesso", [
                lambda: http(unauth, "media-anonima", private_path, want=302, kind="status"),
                lambda: http(co, "pagamento-sem-perfil", f"/notas-fiscais/{n0.pk}/pagamentos/novo/",
                             want=403, kind="status"),
            ], lambda rows: (all(r["outcome"]=="ok" for r in rows), {"allowed": False}))
            leader = Client(configs[0]["port"], "lider_contrato")
            clients.append(leader)
            project = contract.cod_projeto
            leader.login(project.lider_contrato.username)
            _, request_form = leader.request("form-solicitacao-os", "/solicitar-os/")
            request_token = hidden(request_form, "submission_token") or ""
            title = "Solicitação OS sintética pela liderança"
            do("18-solicitacao-os-e-criacao-de-os", [
                lambda: http(leader, "solicitar-os", "/solicitar-os/", post={
                    "contrato": contract.pk, "cod_projeto": contract.cod_projeto_id,
                    "coordenador": project.coordenador_id, "submission_token": request_token,
                    "titulo": title, "descricao": "Criação pelo fluxo real de liderança",
                    "valor_previsto": "42,50", "prazo_execucao": "2027-01-25",
                }, want=302, kind="status", business="write"),
                lambda: http(s0, "criar-os", f"/contratos-guarda-chuva/{contract.pk}/cadastrar-os/", post={
                    "titulo": "OS sintética do Suprimento", "descricao": "Criação autorizada",
                    "valor": "43,50", "prazo_execucao": "2027-01-25",
                }, want=302, kind="status", business="write"),
            ], lambda rows: (
                m.SolicitacaoOrdemServico.objects.filter(titulo=title, contrato=contract,
                    valor_previsto=Decimal("42.50")).count()==1 and m.OS.objects.filter(
                    titulo="OS sintética do Suprimento", contrato=contract, valor=Decimal("43.50")).count()==1,
                {"request_title": title, "expected_os_value_cents": 4350}))
            def logout():
                result = http(leader, "logout", "/accounts/logout/", post={}, want=302, kind="status")
                result["session_removed"] = not leader.cookies.get("sessionid")
                result["private_redirect"] = http(leader, "tentativa-pos-logout", private_path, want=302,
                                                  kind="status")["status"]
                return result
            do("19-logout-e-garantia-de-sessao-encerrada", [logout],
               lambda rows: (rows[0]["session_removed"] and rows[0]["private_redirect"]==302,
                             {"session_removed":rows[0]["session_removed"]}))
            prospect = m.SolicitacaoProspeccao.objects.create(
                contrato=project, coordenador=project.coordenador,
                lider_contrato=project.lider_contrato, fornecedor_escolhido=contract.empresa_terceira,
                descricao="Onboarding de fixture", status="Aprovação Final", aprovacao_gerencia=True)
            m.DocumentoBM.objects.create(solicitacao=prospect, status_gerente="aprovado")
            m.DocumentoContratoTerceiro.objects.create(
                solicitacao=prospect, numero_contrato="CARGA-ONBOARDING", objeto="Onboarding sintético",
                prazo_inicio=date(2026,11,1), prazo_fim=date(2027,3,1), valor_total="42.00",
                arquivo_contrato_assinado=pdf())
            m.PropostaFornecedor.objects.create(solicitacao=prospect, fornecedor=contract.empresa_terceira,
                                                condicao_pagamento="30")
            created_contract = criar_contrato_se_aprovado(prospect)
            prospect.refresh_from_db()
            if created_contract is None:
                results.append(dict(case="20-onboarding-e-propostas", status="bloqueado",
                                    reason="O serviço não confirmou a criação do contrato da fixture."))
                save(box/"results.json", results)
            else:
                do("20-onboarding-e-propostas", [
                    lambda: http(s0,"propostas",f"/solicitacoes/{prospect.pk}/propostas/"),
                    lambda: http(s1,"novo-contrato",f"/contratos_fornecedores/{created_contract.pk}/"),
                ], lambda _: (prospect.status=="Onboarding" and created_contract.empresa_terceira_id==contract.empresa_terceira_id,
                              {"status":prospect.status, "contract":created_contract.pk}))
        finally:
            for client in clients:
                client.close()
    connections.close_all()
    after = snapshot(path)
    save(box / "after.json", after)
    previous = {r[0]: r for r in before["ledger"]}
    current = {r[0]: r for r in after["ledger"]}
    safety = {k: after[k] for k in (
        "integrity", "fk_errors", "out_of_range_invoice_balances",
        "duplicate_heads", "invalid_invoice_origins", "cash_cents", "active_balance_cents",
    )}
    safety["ledger_lost_or_changed"] = sum(current.get(i) != row for i, row in previous.items())
    safety["new_ledger_movements"] = len(current) - len(previous)
    safety["schema_unchanged"] = before["schema"] == after["schema"]
    safety["passed"] = sum(r["status"] == "passou" for r in results)
    safety["failed_or_blocked"] = len(results) - safety["passed"]
    save(box / "checks.json", safety)
    print(json.dumps(safety, ensure_ascii=False), flush=True)
    return (safety["failed_or_blocked"] > 0 or safety["integrity"] != ["ok"] or not safety["schema_unchanged"]
            or any(safety[k] for k in ("fk_errors", "out_of_range_invoice_balances", "duplicate_heads",
                                       "invalid_invoice_origins", "ledger_lost_or_changed")))


if __name__ == "__main__":
    raise SystemExit(main())

from random import Random
from urllib.parse import quote
from uuid import uuid4


FINANCE = {"financeiro", "suprimento"}
FORECAST = FINANCE | {"diretoria", "gerente", "gerente_contrato"}
TODAY = "2026-12-16"


def read_paths(role, data, rand):
    sid = rand.choice(data["contracts"])
    oid = rand.choice(data["orders"])
    bid = rand.choice(data["bms"])
    nid = rand.choice(data["invoices"])
    page = {"page": rand.randint(1, 5)}
    paths = [
        ("dashboard", "/", {}),
        ("projetos", "/contratos/", page),
        ("contratos", "/contratos_fornecedores/", page),
        ("solicitacoes", "/fornecedores/solicitacoes/", page),
        ("ordens", "/ordens-servico/", page),
    ]
    if role in {"suprimento", "financeiro", "diretoria", "gerente_contrato"}:
        paths += [("fornecedores", "/fornecedores/", page),
                  ("detalhe-contrato", f"/contratos_fornecedores/{sid}/", {}),
                  ("detalhe-os", f"/ordem-servicos/{oid}/", {})]
    if role in FINANCE or role == "diretoria":
        paths += [("contas", "/financeiro/contas-a-pagar/", {"page": 1, "historico": "1"}),
                  ("detalhe-bm", f"/bms/{bid}/financeiro/", {}),
                  ("detalhe-nf", f"/notas-fiscais/{nid}/", {}),
                  ("historico", "/financeiro/historico/", {})]
    if role in FORECAST:
        paths.append(("previsao", "/previsao-pagamentos/", data["window"]))
    if role == "suprimento":
        paths.append(("indicadores", "/indicadores-suprimento/", {}))
    return paths


def choose_read(role, data, rand, *, high=False, routes=None):
    paths = read_paths(role, data, rand)
    if routes:
        selected = [p for p in paths if p[0] in routes]
        if selected:
            paths = selected
    if role in FORECAST and not routes and rand.random() < (0.5 if high else 0.1):
        return next(item for item in paths if item[0] == "previsao")
    weights = [2.6 if name == "dashboard" else (0.3 if name in {"detalhe-contrato", "previsao"} else 1)
               for name, _, _ in paths]
    return rand.choices(paths, weights, k=1)[0]


def payment(client, invoice, *, key=None, value="0,25", multipart=None, allow=()):
    row, _ = client.request(
        "pagamento", f"/notas-fiscais/{invoice}/pagamentos/novo/",
        post={"valor": value, "data_pagamento": TODAY, "observacao": "Carga sintética",
              "key": key or uuid4().hex}, kind="json", ajax=True, business="write", allow=allow,
        multipart=multipart,
    )
    if row["status"] == 400 and not row["lock"] and (
        "Pagamento superior ao saldo fiscal disponível" in row.get("response_error", "")
        or "NF cancelada não admite novas liquidações" in row.get("response_error", "")
    ):
        row["outcome"] = "business_rejection"
    return row


def reads_for_baseline(role, data):
    routes = read_paths(role, data, Random(data["seed"]))
    extras = []
    if role in FINANCE:
        extras += [("xlsx-contas", "/financeiro/relatorios/contas/", {"historico": "1"}, "xlsx"),
                   ("download", "/arquivos/" + quote(data["private_file"], safe="/"), {}, "pdf")]
    if role == "suprimento":
        extras += [("xlsx-bms", "/previsao-pagamentos/bms/excel/", data["window"], "xlsx"),
                   ("aditivo", f"/aditivos_fornecedor/{data['addenda'][0]}/", {}, "html"),
                   ("propostas", "/fornecedores/solicitacoes/", {"tipo": "prospeccao"}, "html")]
    return [(*r, "html") for r in routes] + extras

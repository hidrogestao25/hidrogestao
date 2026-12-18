"""Confere recuperação das duas operações fiscais concorrentes em cópias da evidência."""
import argparse
from decimal import Decimal
import json

from .concurrency import PDF
from .http_client import Client, hidden
from .integrity import save, snapshot
from .run import servers
from .sandbox import configure, run_directory


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("--source", choices=("CONCORRENCIA-R2","CONCORRENCIA-WAL"), default="CONCORRENCIA-R2")
    args=parser.parse_args()
    root=run_directory(args.root)
    box=root/"rodadas"/("RECUPERACAO-"+args.source)
    box.mkdir(parents=True,exist_ok=False)
    sql=box/"ensaio.sqlite3"
    original=root/"rodadas"/args.source/"ensaio.sqlite3"
    # Usar backup do SQLite, que incorpora WAL confirmado na réplica de origem.
    import sqlite3
    with sqlite3.connect(original.as_uri()+"?mode=ro",uri=True) as src,sqlite3.connect(sql) as dst:
        src.backup(dst)
    before=snapshot(sql)
    configure(root,sql)
    import django
    django.setup()
    from gestao_contratos import models as m
    from django.db import connections

    finance=m.User.objects.filter(grupo="financeiro").order_by("pk").first()
    candidates=list(m.BM.objects.filter(os__titulo__in=["Guarda-chuva projeto A","Guarda-chuva projeto B"],
                                         numero_bm__gte=150000).order_by("pk"))
    assert len(candidates)==2
    existing=[b for b in candidates if m.NF.objects.filter(bm=b).exists()]
    missed=[b for b in candidates if not m.NF.objects.filter(bm=b).exists()]
    initial_results=json.loads((root/"rodadas"/args.source/"results.json").read_text(encoding="utf-8"))
    if len(existing)!=1 or len(missed)!=1:
        save(box/"results.json",dict(status="indeterminado",reason="A cópia não contém uma única NF pendente do par."))
        return 1
    b=missed[0]
    portal=f"/os/{b.os_id}/cadastrar-nf/"
    winning_nf=m.NF.objects.get(bm=existing[0])
    first_id=winning_nf.pk
    first_gross=winning_nf.valor_pago
    first_net=winning_nf.valor_pago_liquido
    with servers(root,box,sql,6,1,None,False,"auto") as worker:
        client=Client(worker[0]["port"],"financeiro")
        try:
            login=client.login(finance.username)
            assert login[-1]["outcome"]=="ok"
            page,body=client.request("nf-form-recuperacao",portal,params={"bm":b.pk},capture=True)
            token=hidden(body,"submission_token")
            assert page["status"]==200 and token
            row,payload=client.request("nf-recuperacao",portal,post={
                "bm":b.pk,"numero_nf":f"GUARDA-{b.pk}","serie":"CC","tipo_documento":"nf",
                "data_emissao":"2026-11-18","valor_pago":"30,00","valor_pago_liquido":"26,00",
                "parcela_paga":1,"data_pagamento":"2026-11-18","submission_token":token
            },kind="status",business="write",multipart=[("arquivo_nf","nota-sintetica.pdf",PDF)])
            returned=json.loads(payload) if "json" in row["content_type"] else {}
            records = list(m.NF.objects.filter(bm=b))
            valid=(row["status"]==200 and returned.get("success") is True and len(records)==1
                   and records[0].valor_pago==Decimal("30") and records[0].valor_pago_liquido==Decimal("26")
                   and records[0].os.cod_projeto_id==b.os.cod_projeto_id)
            winning_nf.refresh_from_db()
            preserved=(winning_nf.pk==first_id and winning_nf.valor_pago==first_gross
                       and winning_nf.valor_pago_liquido==first_net)
            result=dict(source=args.source, case="recuperacao de NF de projeto independente",
                        original_case=next(x for x in initial_results if x["case"].startswith("15-"))["status"],
                        http=row,success=returned.get("success"),count_after=len(records),
                        existing_invoice_preserved=preserved,valid=bool(valid and preserved))
        finally:
            client.close()
    connections.close_all()
    after=snapshot(sql)
    result["integrity"]=after["integrity"]
    result["fk_errors"]=after["fk_errors"]
    result["ledger_unchanged"]=after["ledger"]==before["ledger"]
    result["valid"]=result["valid"] and result["integrity"]==["ok"] and not result["fk_errors"] and result["ledger_unchanged"]
    save(box/"results.json",result)
    print(json.dumps(result,ensure_ascii=False),flush=True)
    return not result["valid"]


if __name__=="__main__":
    raise SystemExit(main())

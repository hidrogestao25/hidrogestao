"""Verifica os dois papéis que ficaram fora da composição principal de carga."""
import argparse
from urllib.parse import quote

from .fixture import PASSWORD
from .http_client import Client
from .integrity import save, snapshot
from .run import prepare, servers
from .sandbox import configure, run_directory


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    opts=parser.parse_args()
    root=run_directory(opts.root)
    box,sql,data=prepare(root,384,"PERFIS-COMPLEMENTARES","DELETE")
    configure(root,sql)
    import django
    django.setup()
    from django.db import connections
    from gestao_contratos.models import CentroDeTrabalho, User

    manager=User.objects.create_user(username="carga-gerente-lider",grupo="gerente_lider",
                                      email="carga-gerente-lider@example.invalid",password=PASSWORD)
    manager.centros.add(CentroDeTrabalho.objects.order_by("pk").first())
    supplier=User.objects.create_user(username="carga-fornecedor",grupo="fornecedor",
                                       email="carga-fornecedor@example.invalid",password=PASSWORD)
    before=snapshot(sql)
    rows=[]
    with servers(root,box,sql,4,1,None,False,"auto") as config:
        for actor in (manager,supplier):
            client=Client(config[0]["port"],actor.grupo)
            try:
                rows.extend(client.login(actor.username))
                row,_=client.request("dashboard","/")
                rows.append(row)
                if actor.grupo=="gerente_lider":
                    for name,path,params in (("projetos","/contratos/",{}),
                                             ("previsao","/previsao-pagamentos/",data["window"])):
                        row,_=client.request(name,path,params=params)
                        rows.append(row)
                else:
                    row,_=client.request("acesso-fornecedor-a-documento-interno",
                                         "/arquivos/"+quote(data["private_file"],safe="/"),
                                         want=404,kind="status")
                    rows.append(row)
            finally:
                client.close()
    connections.close_all()
    after=snapshot(sql)
    result=dict(rows=rows,integrity=after["integrity"],fk_errors=after["fk_errors"],
                ledger_unchanged=after["ledger"]==before["ledger"],all_ok=all(r["outcome"]=="ok" for r in rows))
    save(box/"results.json",result)
    print(result,flush=True)
    return not result["all_ok"]


if __name__=="__main__":
    raise SystemExit(main())

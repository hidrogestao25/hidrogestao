"""Caracteriza uma falha de resposta em réplica, sem usar o resultado como benchmark HTTP."""
import argparse
import hashlib
import re
import traceback

from .integrity import save, snapshot
from .run import prepare
from .sandbox import configure, run_directory


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("--volume",type=int,default=10000)
    parser.add_argument("--tag")
    opts=parser.parse_args()
    root=run_directory(opts.root)
    tag=opts.tag or f"DIAGNOSTICO-{opts.volume}"
    if not tag.startswith("DIAGNOSTICO-") or not tag.replace("-","").isalnum():
        parser.error("Use etiqueta local DIAGNOSTICO- seguida de caracteres alfanuméricos.")
    box,sql,data=prepare(root,opts.volume,tag,"DELETE")
    configure(root,sql)
    import django
    django.setup()
    from django.test import Client
    from django.db import connection, connections
    from gestao_contratos.models import User

    before=snapshot(sql)
    client=Client(HTTP_HOST="127.0.0.1")
    user=User.objects.filter(grupo="diretoria").order_by("id").first()
    client.force_login(user)
    result={"volume":opts.volume,"profile":"diretoria","surface":"cliente interno Django, diagnóstico"}
    failed_sql=[]
    def capture(execute, statement, params, many, context):
        try:
            return execute(statement,params,many,context)
        except Exception:
            # Apenas formato da instrução e cardinalidade; valores de parâmetros não são gravados.
            text=str(statement)
            tables=re.findall(r'\b(?:FROM|JOIN)\s+["`]?([A-Za-z0-9_]+)',text,re.I)
            failed_sql.append(dict(length=len(text),parameters=len(params or ()),
                or_terms=len(re.findall(r"\bOR\b",text,re.I)),
                and_terms=len(re.findall(r"\bAND\b",text,re.I)),tables=list(dict.fromkeys(tables)),
                sha256=hashlib.sha256(text.encode()).hexdigest()))
            raise
    try:
        with connection.execute_wrapper(capture):
            response=client.get("/previsao-pagamentos/",data["window"])
        result.update(status=response.status_code,bytes=len(response.content),exception=None)
    except Exception as error:
        result.update(status=None,exception=type(error).__name__,message=str(error),
                      sqlite_code=getattr(error.__cause__,"sqlite_errorname",None))
        (box/"traceback.txt").write_text(traceback.format_exc(),encoding="utf-8")
    finally:
        connections.close_all()
    after=snapshot(sql)
    result["failed_sql_shape"]=failed_sql
    result["integrity"]=after["integrity"]
    result["fk_errors"]=after["fk_errors"]
    result["ledger_unchanged"]=before["ledger"]==after["ledger"]
    save(box/"results.json",result)
    print(result,flush=True)


if __name__=="__main__":
    main()

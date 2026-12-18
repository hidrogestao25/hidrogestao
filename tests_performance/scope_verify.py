"""Reconcilia identidade fiscal e apropriação por escopo em cada cópia concluída."""
import argparse
from collections import Counter
import json
import sqlite3

from .integrity import save
from .sandbox import configure, run_directory


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def identities(path, media=None):
    with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
        rows=db.execute("""
            SELECT n.id,n.bm_id,n.evento_id,n.os_id,n.contrato_id,
                   c.empresa_terceira_id,coalesce(o.cod_projeto_id,c.cod_projeto_id),
                   n.valor_pago,n.valor_pago_liquido,n.numero_nf,n.serie,n.data_emissao,
                   n.tipo_documento,n.cancelada_em
            FROM gestao_contratos_nf n
            JOIN gestao_contratos_contratoterceiros c ON c.id=n.contrato_id
            LEFT JOIN gestao_contratos_os o ON o.id=n.os_id
        """).fetchall()
        result={row[0]:row[1:] for row in rows}
        repeated=db.execute("""
            SELECT c.empresa_terceira_id,n.numero_nf,n.serie,count(*)
            FROM gestao_contratos_nf n JOIN gestao_contratos_contratoterceiros c ON c.id=n.contrato_id
            WHERE n.numero_nf IS NOT NULL AND n.numero_nf!='' AND n.cancelada_em IS NULL
            GROUP BY c.empresa_terceira_id,n.numero_nf,n.serie HAVING count(*)>1
        """).fetchall()
        missing=[]
        if media is not None:
            for table,field in (("nf","arquivo_nf"),("pagamentonf","comprovante"),("bm","arquivo_bm")):
                for ident,name in db.execute(f"SELECT id,{field} FROM gestao_contratos_{table} "
                                             f"WHERE {field} IS NOT NULL AND {field}!=''"):
                    candidate=(media/name).resolve()
                    if not candidate.is_relative_to(media.resolve()) or not candidate.is_file():
                        missing.append((table,ident,field))
    return result,repeated,missing


def expected_allocations(before,after,final_ids):
    old_ledger={row[0]:row[1:] for row in before["ledger"]}
    new_ledger={row[0]:row[1:] for row in after["ledger"]}
    increments=Counter()
    for key,row in new_ledger.items():
        if key in old_ledger:
            continue
        nf_id,kind,amount,_=row
        nf=final_ids.get(nf_id)
        if nf is None:
            raise ValueError(f"Movimento sem NF presente na conciliação: {key}")
        scope=f"{nf[5]}/{nf[3]}/{nf[2]}"
        increments[scope]+= -amount if kind=="estorno" else amount
    before_map=before["allocation_gross_net_cash_balance"]
    after_map=after["allocation_gross_net_cash_balance"]
    differences=[]
    for scope in set(before_map)|set(after_map)|set(increments):
        a=before_map.get(scope,[0,0,0,0])
        expected=[a[0],a[1],a[2]+increments[scope],a[3]-increments[scope]]
        b=after_map.get(scope,[0,0,0,0])
        if expected!=b:
            differences.append({"scope":scope,"expected":expected,"observed":b})
    return differences


def storage_inventory(root):
    configure(root,root/"fixture-384.sqlite3")
    import django
    django.setup()
    from django.apps import apps
    from django.db.models import FileField

    columns=[(model._meta.db_table,field.column) for model in
             apps.get_app_config("gestao_contratos").get_models()
             for field in model._meta.fields if isinstance(field,FileField)]
    report=[]
    for dataset in (root,root/"concentrado"):
        if not dataset.is_dir():
            continue
        referenced=set()
        databases=list(dataset.glob("fixture-*.sqlite3"))+list(dataset.glob("rodadas/*/ensaio.sqlite3"))
        for path in databases:
            with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
                for table,field in columns:
                    for (name,) in db.execute(f'SELECT "{field}" FROM "{table}" WHERE "{field}" IS NOT NULL AND "{field}"!=\'\''):
                        referenced.add(name.replace("\\","/"))
        media=dataset/"media"
        stored={p.relative_to(media).as_posix() for p in media.rglob("*")
                if p.is_file() and p.relative_to(media).parts[0]!="modelos_word"}
        report.append(dict(dataset=dataset.name,databases=len(databases),referenced=len(referenced),
                           stored=len(stored),unreferenced_candidates=sorted(stored-referenced),
                           missing_references=sorted(referenced-stored)))
    save(root/"storage-verification.json",report)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    args=parser.parse_args()
    root=run_directory(args.root)
    rows=[]
    cached={}
    for dataset in (root,root/"concentrado"):
        for directory in sorted((dataset/"rodadas").glob("*")):
            dbpath=directory/"ensaio.sqlite3"
            if not dbpath.is_file():
                continue
            final=directory/"after.json"
            if not final.is_file():
                final=directory/"after-recovered.json"
            summaries=list(directory.glob("*/summary.json"))
            is_concurrency=directory.name.startswith("CONCORRENCIA")
            if not final.is_file() or not (directory/"before.json").is_file() or not (summaries or is_concurrency):
                continue
            volume=384 if is_concurrency else read(summaries[0])["volume"]
            fixture=dataset/f"fixture-{volume}.sqlite3"
            if fixture not in cached:
                cached[fixture]=identities(fixture)[0]
            original=cached[fixture]
            final_ids,duplicates,missing=identities(dbpath,dataset/"media")
            changed=[number for number,row in original.items() if final_ids.get(number)!=row]
            additions=sorted(final_ids.keys()-original.keys())
            differences=[] if is_concurrency else expected_allocations(
                read(directory/"before.json"),read(final),final_ids)
            report=dict(round=directory.name,volume=volume,original_nf_count=len(original),
                 original_identity_changes=len(changed),new_nf_count=len(additions),
                 duplicate_candidates=duplicates,missing_referenced_documents=missing,
                 incorrect_allocation_count=len(differences),
                 allocation_validation="casos específicos" if is_concurrency else "deltas esperados de movimentos",
                 ok=not changed and not duplicates and not missing and not differences)
            if not report["ok"]:
                report.update(changed=changed,allocation_issues=differences)
            rows.append(report)
            print(directory.name,report["ok"],flush=True)
    save(root/"scope-verification.json",rows)
    storage_inventory(root)
    return not all(r["ok"] for r in rows)


if __name__=="__main__":
    raise SystemExit(main())

"""Compara a revisão fiscal original e a otimizada com histórico real sintético."""
import argparse
from time import perf_counter

from .integrity import save, snapshot
from .run import prepare
from .sandbox import configure, run_directory


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root')
    opts=parser.parse_args()
    root=run_directory(opts.root)
    box,database,_=prepare(root,10000,'PLANO-SQL-POS','DELETE')
    configure(root,database)
    import django
    django.setup()
    from django.db import connection, connections
    from gestao_contratos import models as m, bm_cycles
    from gestao_contratos.financial_audit import financial_audit_context

    before=snapshot(database)
    nf=m.NF.objects.filter(cancelada_em__isnull=True,movimentos__isnull=True,financeiro_autorizou=False).first()
    user=m.User.objects.filter(grupo='suprimento').first()
    original=nf.numero_nf
    db=bm_cycles.raw_connection()
    previous=bm_cycles.financial_state(db,nf.bm_id)['version']
    with financial_audit_context(user,'Correção sintética de identidade fiscal'):
        nf.numero_nf=f'PROVA-POS-{nf.pk}'
        nf.save(update_fields=['numero_nf'])
        nf.numero_nf=original
        nf.save(update_fields=['numero_nf'])
    revised=bm_cycles.financial_state(db,nf.bm_id)['version']
    condition=f'a.estado_anterior IS NOT NULL AND a.estado_posterior IS NOT NULL AND ({bm_cycles.FISCAL_REVISION_CHANGED}) ORDER BY a.id'
    queries={
        'antes':"""SELECT a.id FROM gestao_contratos_registroauditoria a
            JOIN django_content_type t ON t.id=a.content_type_id AND t.app_label='gestao_contratos' AND t.model='nf'
            JOIN gestao_contratos_nf n ON n.id=a.object_id WHERE n.bm_id=? AND """+condition,
        'depois':"""SELECT a.id FROM gestao_contratos_nf n CROSS JOIN django_content_type t
            CROSS JOIN gestao_contratos_registroauditoria a WHERE n.bm_id=? AND t.app_label='gestao_contratos'
            AND t.model='nf' AND a.content_type_id=t.id AND a.object_id=n.id AND """+condition,
    }
    ids=list(m.BM.objects.order_by('pk').values_list('pk',flat=True)[:150])
    if nf.bm_id not in ids:
        ids.append(nf.bm_id)
    result={'sample':len(ids),'revised_bm':nf.bm_id,'version_detects_reverted_change':previous!=revised}
    values={}
    for name,sql in queries.items():
        start=perf_counter()
        values[name]=[db.execute(sql,(ident,)).fetchall() for ident in ids]
        result[name]={'elapsed_ms':(perf_counter()-start)*1000,'plan':db.execute('EXPLAIN QUERY PLAN '+sql,(nf.bm_id,)).fetchall(),
                      'revision_ids_for_changed_nf':values[name][ids.index(nf.bm_id)]}
    result['all_ids_equal']=values['antes']==values['depois']
    connections.close_all()
    after=snapshot(database)
    result.update(ledger_unchanged=before['ledger']==after['ledger'],integrity=after['integrity'],fk_errors=after['fk_errors'],
                  schema_unchanged=before['schema']==after['schema'])
    save(box/'results.json',result)
    print(result,flush=True)
    return not (result['all_ids_equal'] and result['version_detects_reverted_change'] and result['ledger_unchanged'] and not result['fk_errors'])


if __name__=='__main__':
    raise SystemExit(main())

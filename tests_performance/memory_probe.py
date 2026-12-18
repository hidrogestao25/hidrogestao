"""Diagnóstico de retenção Python/RSS separado do ensaio de resistência."""
import argparse
import gc
from time import perf_counter
import tracemalloc

from .integrity import save, snapshot
from .run import prepare
from .sandbox import configure, run_directory


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root')
    opts=parser.parse_args()
    root=run_directory(opts.root)
    box,database,data=prepare(root,384,'MEMORIA-POS','DELETE')
    configure(root,database)
    import django
    django.setup()
    import psutil
    from django.db import connections
    from django.test import Client
    from gestao_contratos.models import User

    before=snapshot(database)
    process=psutil.Process()
    client=Client(HTTP_HOST='127.0.0.1')
    client.force_login(User.objects.filter(grupo='diretoria').first())

    def request():
        response=client.get('/previsao-pagamentos/',data['window'])
        assert response.status_code==200
        return len(response.content)

    tracemalloc.start(1)
    results=[]
    initial=None
    for cycle in range(5):
        started=perf_counter()
        sizes=[request() for _ in range(2)]
        rss_before_gc=process.memory_info().rss
        collected=gc.collect()
        rss_after_gc=process.memory_info().rss
        current,peak=tracemalloc.get_traced_memory()
        trace_overhead=tracemalloc.get_tracemalloc_memory()
        now=tracemalloc.take_snapshot()
        if initial is None:
            initial=now
        diff=[{'location':str(item.traceback[0]),'size_diff':item.size_diff,'count_diff':item.count_diff}
              for item in now.compare_to(initial,'lineno')[:10]]
        rows={'cycle':cycle,'requests_total':(cycle+1)*2,'elapsed_s':perf_counter()-started,'response_bytes':sizes,
              'rss_before_gc':rss_before_gc,'rss_after_gc':rss_after_gc,
              'python_traced_bytes':current,'python_peak_bytes':peak,'objects_in_gc':len(gc.get_objects()),
              'tracemalloc_overhead_bytes':trace_overhead,'collected':collected,'top_python_allocations':diff}
        results.append(rows)
        save(box/'results.json',results)
        print(cycle,rows['rss_after_gc'],rows['python_traced_bytes'],flush=True)
    tracemalloc.stop()
    connections.close_all()
    after=snapshot(database)
    save(box/'checks.json',{'ledger_unchanged':before['ledger']==after['ledger'],
         'integrity':after['integrity'],'fk_errors':after['fk_errors']})


if __name__=='__main__':
    main()

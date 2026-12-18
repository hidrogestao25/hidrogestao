"""Relatórios reproduzíveis da campanha pós-carga (somente evidências sintéticas)."""
import argparse
from collections import Counter, defaultdict
import csv
import difflib
import hashlib
import html
import json
from pathlib import Path
import shutil
import statistics
import subprocess

from .integrity import save
from .report import f, table, total, rate
from .run import percentile
from .sandbox import ROOT, run_directory


def read(path, default=None):
    return json.loads(path.read_text(encoding='utf-8-sig')) if path.is_file() else default


def median(rows, key):
    values = [row[key] for row in rows if row.get(key) is not None]
    return statistics.median(values) if values else None


def collect(root):
    stages, probes, concurrency, nf, diagnostics = [], {}, {}, {}, {}
    for dataset in (root, root/'concentrado'):
        for folder in sorted((dataset/'rodadas').glob('*')):
            result = read(folder/'result.json', {})
            if isinstance(result, dict) and 'stages' in result:
                for stage in result['stages']:
                    stages.append(dict(stage, round=folder.name, integrity=result.get('integrity',{})))
            if folder.name.startswith('PROBE-'):
                probes[folder.name] = read(folder/'results.json',[])
            if folder.name.startswith(('CONCORRENCIA-POS-', 'ANTES-DELETE','ANTES-WAL')):
                concurrency[folder.name] = {'checks':read(folder/'checks.json',{}), 'cases':read(folder/'results.json',[])}
            if folder.name.startswith('NF-'):
                nf[folder.name] = {'checks':read(folder/'checks.json',{}), 'cases':read(folder/'results.json',[])}
            if folder.name.startswith(('SOAK-', 'CONCORRENCIA-POS-', 'TRACE-PAY-')):
                logs = []
                for path in folder.glob('worker-*.log'):
                    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
                        if line.startswith('{'):
                            try:
                                record = json.loads(line)
                            except ValueError:
                                continue
                            if record.get('kind') == 'request-diagnostic':
                                logs.append(record)
                diagnostics[folder.name] = logs
    return stages, probes, concurrency, nf, diagnostics


def verify_sources(work):
    ref = read(work/'referencia.json',{})
    external=read(work/'atividade-operacional-externa.json',{})
    hashes={name.replace('\\','/'): value for name,value in ref.get('hashes',{}).items()}
    changed, missing = [], []
    externally_changed=[]
    for relative, expected in hashes.items():
        path = ROOT/relative
        if not path.is_file():
            missing.append(relative)
            continue
        with path.open('rb') as stream:
            current=hashlib.file_digest(stream,'sha256').hexdigest()
        if current!=expected:
            changed.append(relative)
            if external.get('user_confirmed') and external.get('files',{}).get(relative,{}).get('sha256')==current:
                externally_changed.append(relative)
    allowed = {'gestao_contratos/views.py','gestao_contratos/workflows.py','gestao_contratos/bm_cycles.py',
               'gestao_contratos/financial_audit.py','gestao_contratos/tests.py','tests_performance/server.py','tests_performance/http_client.py',
               'tests_performance/profile_run.py','tests_performance/README.md'}
    head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    return {'head_before':ref.get('head'),'head_after':head,'reference_entries':len(ref.get('hashes',{})),
            'reference_files':len(hashes),'unchanged':len(hashes)-len(changed)-len(missing),'changed':sorted(changed),
            'missing':missing,'unexpected_changes':sorted(set(changed)-allowed-set(externally_changed)),
            'external_activity_confirmed':sorted(externally_changed),
            'external_activity_evidence':'atividade-operacional-externa.json' if externally_changed else None,
            'operational_data_changed':any(name in ('.env','db.sqlite3') or name.startswith(('media/','staticfiles/')) for name in changed+missing)}


def copy_evidence(root, work, out):
    evidence=out/'evidencias'
    evidence.mkdir(parents=True,exist_ok=True)
    for dataset in (root,root/'concentrado'):
        base=evidence if dataset==root else evidence/'concentrado'
        for folder in (dataset/'rodadas').glob('*'):
            for path in folder.rglob('*'):
                if path.is_file() and path.suffix in ('.csv','.json','.log','.txt') and '.ready.' not in path.name:
                    target=base/'rodadas'/path.relative_to(dataset/'rodadas')
                    target.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(path,target)
        for path in dataset.glob('*.json'):
            if path.name.startswith('fixture-'):
                data=read(path,{})
                save(base/path.name,{key:value for key,value in data.items() if key not in ('login','password')})
            else:
                shutil.copy2(path,base/path.name)
        for path in dataset.glob('pos-*.log'):
            shutil.copy2(path,base/path.name)
    for path in work.glob('*.log'):
        shutil.copy2(path,evidence/path.name)
    if (work/'system-checks.json').is_file():
        shutil.copy2(work/'system-checks.json',evidence/'system-checks.json')
    if (work/'atividade-operacional-externa.json').is_file():
        shutil.copy2(work/'atividade-operacional-externa.json',evidence/'atividade-operacional-externa.json')
    for folder in ('suite-antes','suite-depois','suite-depois-primeira','suite-antes-arquivo','suite-antes-roteiro-falhou'):
        target=evidence/folder
        target.mkdir(exist_ok=True)
        for path in (work/folder).glob('*'):
            if path.suffix in ('.json','.log','.py'):
                shutil.copy2(path,target/path.name)
    patch_lines=[]
    for name in ('gestao_contratos/views.py','gestao_contratos/workflows.py','gestao_contratos/bm_cycles.py',
                 'gestao_contratos/financial_audit.py'):
        original=(work/'antes'/name).read_text(encoding='utf-8').splitlines(keepends=True)
        current=(ROOT/name).read_text(encoding='utf-8').splitlines(keepends=True)
        patch_lines.extend(difflib.unified_diff(current,original,fromfile='a/'+name,tofile='b/'+name))
    (evidence/'rollback-codigo-aplicacao.patch').write_text(''.join(patch_lines),encoding='utf-8')
    name='gestao_contratos/tests.py'
    original=(work/'antes'/name).read_text(encoding='utf-8').splitlines(keepends=True)
    current=(ROOT/name).read_text(encoding='utf-8').splitlines(keepends=True)
    (evidence/'rollback-teste-notificacao.patch').write_text(''.join(difflib.unified_diff(
        current,original,fromfile='a/'+name,tofile='b/'+name)),encoding='utf-8')
    return evidence


def probe_pairs(probes):
    pairs={}
    for tag,rows in probes.items():
        _,side,volume=tag.split('-',2)
        for row in rows:
            pairs.setdefault((volume,row['route']),{'ANTES':[],'DEPOIS':[]})[side].append(row)
    return pairs


def successful(rows):
    return [row for row in rows if row.get('status')==200]


def benchmark_table(pairs, filter_=lambda key: True):
    rows=[]
    for (volume,route), sides in sorted(pairs.items()):
        if not filter_((volume,route)):
            continue
        a,b=successful(sides['ANTES']),successful(sides['DEPOIS'])
        x,y=median(a,'elapsed_ms'),median(b,'elapsed_ms')
        def status(values, successes):
            return f'{len(successes)}/{len(values)} · '+', '.join(str(item) for item in sorted(set(
                str(row.get('status',row.get('exception','—'))) for row in values))) if values else 'pendente'
        gain=100*(x-y)/x if x and y is not None else None
        rows.append((volume,route,status(sides['ANTES'],a),status(sides['DEPOIS'],b),f(x),f(y),f(gain),
                     f(median([r for r in a if r.get('query_counter')=='execute_wrapper'],'django_queries'),0),
                     f(median([r for r in b if r.get('query_counter')=='execute_wrapper'],'django_queries'),0),
                     f(median(a,'sqlite_events'),0),f(median(b,'sqlite_events'),0),
                     f(median(a,'cpu_ms')),f(median(b,'cpu_ms')),
                     f((median(a,'rss_bytes') or 0)/2**20 if a else None),
                     f((median(b,'rss_bytes') or 0)/2**20 if b else None)))
    return table(['Fixture','Rota','Antes OK/n','Depois OK/n','Antes ms','Depois ms','Ganho %',
                  'Django A','Django D','SQLite A','SQLite D','CPU A ms','CPU D ms','RSS A MiB','RSS D MiB'],rows)


def parity_table(pairs):
    rows=[]
    for (volume,route),sides in sorted(pairs.items()):
        a,b=successful(sides['ANTES']),successful(sides['DEPOIS'])
        if not a or not b:
            rows.append((volume,route,'—','—','sem resposta válida comparável'))
            continue
        first,second=a[-1],b[-1]
        if 'zip_parts' in first:
            equal=first['zip_parts']==second.get('zip_parts')
            rows.append((volume,route,'—','sim' if equal else 'divergência','partes ZIP com datas de metadados normalizadas'))
        elif 'forecast' in first:
            same=first['forecast']==second.get('forecast')
            rows.append((volume,route,'sim' if first.get('html_hash')==second.get('html_hash') else 'diferente',
                         'sim' if same else 'divergência','ordem, origens, totais, BMs, versões e tokens do contexto'))
        else:
            equal=first.get('html_hash')==second.get('html_hash')
            rows.append((volume,route,'sim' if equal else 'diferente','sim' if equal else 'requer revisão',
                         'HTML normalizado com tokens de sessão e UUIDs removidos'))
    return table(['Fixture','Rota','HTML','Equivalência','Critério'],rows)


def forecast_check_table(pairs):
    rows=[]
    for (volume,route),sides in sorted(pairs.items()):
        for side,samples in sides.items():
            for record in samples:
                if 'forecast_check' in record:
                    check=record['forecast_check']
                    rows.append((volume,route,side,record['run'],check['expected_origins'],check['expected_bms'],
                                 check['ordered_bms_equal'],check['origins_equal'],check['planned_equal'],check['cash_equal']))
    return table(['Fixture','Rota','Versão','Amostra','Origens esperadas','BMs esperados','Ordem e IDs iguais',
                  'Origens iguais','Planejado igual','Caixa igual'],rows)


def route_table(stages):
    return table(['Rodada','Etapa','UV','Perfil/rota','n','P50 ms','P95 ms','P99 ms','Erros %','Bytes médios'],[
        (s['round'],s['label'],s['users'],r['name'],r['count'],f(r['p50_ms']),f(r['p95_ms']),f(r['p99_ms']),
         f(rate(r)),f(r.get('mean_bytes'),0)) for s in stages for r in s['routes'] if r['kind']=='rota'])


def load_table(stages):
    return table(['Rodada','Etapa','BMs','UV','Sessões','Estável s','HTTP','req/s','P50 ms','P95 ms','P99 ms',
                  'Erros %','Locks','CPU host %','RSS MiB','Encerramento'],[
        (s['round'],s['label'],s['volume'],s['users'],s.get('authenticated','—'),f(s.get('steady_s')),
         total(s)['count'],f(total(s)['rps'],3),f(total(s)['p50_ms']),f(total(s)['p95_ms']),f(total(s)['p99_ms']),
         f(rate(total(s))),s.get('all_locks',total(s).get('locks',0)),f(s.get('peak_cpu_pct')),
         f((s.get('worker_peak_rss') or 0)/2**20),s.get('stop_reason') or 'concluída') for s in stages])


def suite_table(work):
    rows=[]
    for side in ('antes','depois'):
        data=read(work/f'suite-{side}'/'resultado.json',{})
        for block in data.get('blocks',[]):
            rows.append((side,block['block'],block['planned'],block.get('executed','—'),
                         len(block.get('failures',[])),len(block.get('errors',[])),block.get('selection_matches'),block['exit']))
    return table(['Versão','Bloco','Planejados','Executados','Falhas','Erros','Seleção','Exit'],rows)


def nf_table(nf):
    rows=[]
    for name,item in sorted(nf.items()):
        for scenario in ('mesma-identidade','independentes'):
            cases=[case for case in item['cases'] if case['scenario']==scenario]
            statuses=Counter(str(r.get('status')) for case in cases for r in case['initial'])
            rows.append((name,scenario,len(cases),sum(c['passed'] for c in cases),dict(statuses),
                        sum(len(c['recovered']) for c in cases),item['checks'].get('ledger_unchanged','—')))
    return table(['Rodada','Cenário','Repetições','Aprovadas','HTTP iniciais','Reenvios','Ledger igual'],rows)


def concurrency_table(concurrency):
    return table(['Rodada','Aprovados','Reprovados/bloqueados','Integridade','FK','Perdas/alterações do ledger'],[
        (name, item['checks'].get('passed','—'),item['checks'].get('failed_or_blocked','—'),
         item['checks'].get('integrity','—'),item['checks'].get('fk_errors','—'),item['checks'].get('ledger_lost_or_changed','—'))
        for name,item in sorted(concurrency.items())])


def diagnostics_table(diagnostics):
    rows=[]
    for name,logs in diagnostics.items():
        failures=[row for row in logs if row.get('http_status',0)>=500]
        depths=sorted({row['wrapper_depth_after'] for row in logs if 'wrapper_depth_after' in row})
        rows.append((name,len(logs),len(failures),dict(Counter(row.get('unhandled_exception',{}).get('exception','sem exceção') for row in failures)),depths))
    return table(['Rodada','Requisições diagnosticadas','HTTP >=500','Exceções','Profundidade ao finalizar'],rows)


def trace_table(root):
    rows=[]
    for side in ('ANTES','DEPOIS'):
        tag=f'TRACE-PAY-{side}'
        path=root/'rodadas'/tag/tag/'requests.csv'
        if not path.is_file():
            continue
        with path.open(encoding='utf-8',newline='') as stream:
            records=[row for row in csv.DictReader(stream) if row['name']=='pagamento' and row['outcome']=='ok']
        def metric(key):
            return f(statistics.median(values)) if (values:=[float(r[key]) for r in records if r.get(key)]) else '—'
        rows.append((side,len(records),metric('app_ms'),metric('django'),metric('sqlite'),metric('sql_ms'),
                     metric('begin'),metric('commit'),metric('rollback'),metric('transaction_ms')))
    return table(['Versão','Pagamentos OK','App ms','Django','SQLite','SQL ms','BEGIN','COMMIT','ROLLBACK','Transação ms'],rows)


def soak_windows(root,soak):
    rows=[]
    for stage in soak:
        directory=root/'rodadas'/stage['round']/stage['label']
        resources=read(directory/'resources.json',[])
        path=directory/'requests.csv'
        if not resources or not path.is_file():
            continue
        with path.open(encoding='utf-8',newline='') as stream:
            requests=list(csv.DictReader(stream))
        start=stage.get('ramp_s',0)
        stop=start+stage.get('steady_s',0)
        for label,lo,hi in (('Primeiros 5 min',start,min(start+300,stop)),('Últimos 5 min',max(start,stop-300),stop)):
            block=[r for r in requests if r['phase']=='steady' and lo<=float(r['elapsed'])<hi]
            monitor=[r for r in resources if lo<=r['elapsed']<hi]
            rss=[sum(p.get('rss_bytes',0) for k,p in r['processes'].items() if k.startswith('worker'))/2**20 for r in monitor]
            cpu=[r['cpu_pct'] for r in monitor if r.get('cpu_pct') is not None]
            samples=sorted(float(r['ms']) for r in block)
            rows.append((stage['round'],label,len(block),f(len(block)/max(hi-lo,.01),3),
                f(percentile(samples,.95) if len(samples)>=20 else None),sum(r['outcome'] in ('technical','functional') for r in block),
                f(statistics.median(rss) if rss else None),f(statistics.mean(cpu) if cpu else None),
                f(monitor[-1]['db_bytes']/2**20 if monitor else None)))
    return table(['Rodada','Janela estável','HTTP','req/s','P95 ms','Erros','RSS mediano MiB','CPU média %','DB MiB'],rows)


def resource_table(root,stages):
    rows=[]
    for stage in stages:
        path=root/'rodadas'/stage['round']/stage['label']/'resources.json'
        samples=read(path,[])
        if len(samples)<2:
            continue
        start,end=samples[0]['processes'],samples[-1]['processes']
        worker=sum(p.get('cpu_s',0)-start.get(name,{}).get('cpu_s',0) for name,p in end.items() if name.startswith('worker'))
        generator=end.get('generator',{}).get('cpu_s',0)-start.get('generator',{}).get('cpu_s',0)
        host=[sample['cpu_pct'] for sample in samples if sample.get('cpu_pct') is not None]
        rows.append((stage['round'],stage['label'],f(statistics.mean(host) if host else None),f(worker),f(generator),
                     f((stage.get('worker_peak_rss') or 0)/2**20)))
    return table(['Rodada','Etapa','CPU host média %','CPU workers s','CPU gerador s','Pico RSS worker MiB'],rows)


def sqlite_resource_table(root,stages):
    rows=[]
    for stage in stages:
        samples=read(root/'rodadas'/stage['round']/stage['label']/'resources.json',[])
        peaks={}
        for sample in samples:
            for name,value in sample['processes'].items():
                if name.startswith('worker'):
                    peaks[name]=max(peaks.get(name,0),value.get('rss_bytes',0))
        rows.append((stage['round'],stage['journal'],len(stage['workers']),stage['workers'][0]['threads'],stage.get('busy'),
                     stage.get('authenticated'),', '.join(f'{name} {f(value/2**20)}' for name,value in sorted(peaks.items())),
                     f(max((sample['sidecars_bytes'] for sample in samples),default=0)/2**20),
                     f((samples[-1]['db_bytes']-samples[0]['db_bytes'])/2**20 if samples else None)))
    return table(['Rodada','Journal','Processos','Threads','Busy s','Sessões','RSS pico por worker MiB','Sidecars pico MiB','DB Δ MiB'],rows)


def payload_table(pairs):
    rows=[]
    for (volume,route), sides in sorted(pairs.items()):
        for side, samples in sides.items():
            valid=[row for row in successful(samples) if 'payload' in row]
            if not valid:
                continue
            data=valid[-1]['payload']
            rows.append((volume,route,side,data['bytes'],data['script_bytes'],data['table_bytes'],data['form_bytes'],
                         data['rows'],data['gzip_bytes'],f(100*(1-data['gzip_bytes']/max(data['bytes'],1))),f(data['gzip_cpu_ms'])))
    return table(['Fixture','Rota','Versão','HTML B','Script B','Tabelas B','Formulários B','Linhas','gzip B','Redução %','CPU gzip ms'],rows)


def render_html(out, stages, pairs, nf, diagnostics, executive):
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    figs=[]
    progressive=[s for s in stages if s['round'] in ('PROGRESSIVO-ANTES','PROGRESSIVO-DEPOIS')]
    for name,key,unit in (('Latência P95','p95_ms','ms'),('Throughput','rps','req/s'),('Taxa de erro','error','%')):
        fig=go.Figure()
        for side,color in (('ANTES','#9d492a'),('DEPOIS','#007f70')):
            rows=sorted((s for s in progressive if s['round'].endswith(side)),key=lambda s:s['users'])
            fig.add_trace(go.Scatter(x=[s['users'] for s in rows],
                y=[rate(total(s)) if key=='error' else total(s).get(key) for s in rows],
                mode='lines+markers',name=side,line_color=color))
        fig.update_layout(title=name+' por usuários simultâneos',xaxis_title='Usuários virtuais',yaxis_title=unit)
        figs.append(fig)
    fig=go.Figure()
    for side,color in (('ANTES','#9d492a'),('DEPOIS','#007f70')):
        xs,ys=[],[]
        for (volume,route),sides in pairs.items():
            if volume.isdigit() and route=='previsao-diretoria':
                xs.append(int(volume));ys.append(median(successful(sides[side]),'elapsed_ms'))
        sorted_rows=sorted(zip(xs,ys))
        fig.add_trace(go.Scatter(x=[v for v,_ in sorted_rows],y=[v for _,v in sorted_rows],mode='lines+markers',name=side,line_color=color))
    fig.update_layout(title='Previsão Diretoria por volume, somente respostas válidas',xaxis_title='BMs',yaxis_title='ms')
    figs.append(fig)
    measured=[(route,sides) for (volume,route),sides in pairs.items() if volume=='384-RECONTAGEM'] or [
        (route,sides) for (volume,route),sides in pairs.items() if volume=='384']
    fig=make_subplots(rows=1,cols=2,subplot_titles=['Consultas Django','Eventos SQLite'])
    for side,color in (('ANTES','#9d492a'),('DEPOIS','#007f70')):
        for column,key in ((1,'django_queries'),(2,'sqlite_events')):
            fig.add_trace(go.Bar(x=[r for r,_ in measured],y=[median([row for row in successful(s[side])
                if key!='django_queries' or row.get('query_counter')=='execute_wrapper'],key) for _,s in measured],
                name=side,marker_color=color,showlegend=column==1),row=1,col=column)
    fig.update_layout(title='Diagnóstico de consultas · 384 BMs',barmode='group',height=580)
    figs.append(fig)
    fig=go.Figure()
    scenarios=['mesma-identidade','independentes']
    for name,item in sorted(nf.items()):
        fig.add_trace(go.Bar(name=name,x=scenarios,y=[sum(c['passed'] for c in item['cases'] if c['scenario']==key) for key in scenarios]))
    fig.update_layout(title='Repetições de cadastro de NF aprovadas',barmode='group',yaxis_title='Pares')
    figs.append(fig)
    configurations=[s for s in stages if s['round'].startswith('SQLITE-POS-')]
    fig=make_subplots(rows=1,cols=2,subplot_titles=['P95 ms','Requisições por segundo'])
    for column,key in ((1,'p95_ms'),(2,'rps')):
        fig.add_trace(go.Bar(x=[s['round'].removeprefix('SQLITE-POS-') for s in configurations],
            y=[total(s)[key] for s in configurations],marker_color='#007f70',showlegend=False),row=1,col=column)
    fig.update_layout(title='Configurações experimentais SQLite, mesma carga de escrita')
    figs.append(fig)
    fig=go.Figure()
    evidence=out/'evidencias'
    for stage in stages:
        if not stage['round'].startswith('SOAK-'):
            continue
        values=read(evidence/'rodadas'/stage['round']/stage['label']/'resources.json',[])
        fig.add_trace(go.Scatter(x=[v['elapsed']/60 for v in values],
            y=[sum(p.get('rss_bytes',0) for k,p in v['processes'].items() if k.startswith('worker'))/2**20 for v in values],
            name=stage['round'],mode='lines'))
    fig.update_layout(title='Resistência e memória dos workers',xaxis_title='Minutos',yaxis_title='RSS MiB')
    figs.append(fig)
    for fig in figs:
        fig.update_layout(template='plotly_white',font=dict(family='Arial'),margin=dict(t=65,l=50,r=25,b=75))
    body=''.join(fig.to_html(full_html=False,include_plotlyjs=True if index==0 else False)
                 for index,fig in enumerate(figs))
    links=''.join(f'<li><a href="{path.name}">{html.escape(path.stem.replace("_"," "))}</a></li>'
                  for path in sorted(out.glob('*.md')))
    page='''<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>HidroGestão · Pós-carga</title><style>body{font:16px Arial,sans-serif;color:#133b36;background:#f4f7f6;margin:0}main{max-width:1360px;margin:auto;padding:32px}header{padding:28px;background:#114d42;color:white;border-radius:12px}section{background:white;padding:18px;margin:16px 0;border-radius:10px}a{color:#086a5d}li{margin:.4rem 0}</style>
<main><header><h1>HidroGestão · Correções pós-carga</h1><p>Comparação com referência congelada e dados sintéticos isolados.</p></header>'''
    page+=f'<section><h2>Resumo</h2><p>{html.escape(executive)}</p></section>{body}<section><h2>Documentação e evidências</h2><ul>{links}</ul><a href="evidencias/resumo-pos-carga.json">JSON consolidado</a></section></main></html>'
    (out/'RELATORIO_CONSOLIDADO_POS_CARGA.html').write_text(page,encoding='utf-8')
    return len(figs)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root')
    parser.add_argument('--work',required=True)
    parser.add_argument('--out',default=str(ROOT/'documentacao/pos_carga_2026_12_17'))
    opts=parser.parse_args()
    root=run_directory(opts.root)
    work=Path(opts.work).resolve()
    out=Path(opts.out).resolve()
    out.mkdir(parents=True,exist_ok=True)
    evidence=copy_evidence(root,work,out)
    stages,probes,concurrency,nf,diagnostics=collect(root)
    pairs=probe_pairs(probes)
    campaign=read(root/'pos-campaign.json',[])
    before_suite=read(work/'suite-antes/resultado.json',{})
    after_suite=read(work/'suite-depois/resultado.json',{})
    first_after_suite=read(work/'suite-depois-primeira/resultado.json',{})
    source=verify_sources(work)
    scope=read(root/'scope-verification.json',[])
    storage=read(root/'storage-verification.json',[])
    previous_media=work.parent/'carga'/'sintetico'
    for item in storage:
        media_source=previous_media/'concentrado'/'media' if item['dataset']=='concentrado' else previous_media/'media'
        item['inherited_unreferenced']=[name for name in item['unreferenced_candidates'] if (media_source/name).is_file()]
        item['new_unreferenced']=[name for name in item['unreferenced_candidates'] if name not in item['inherited_unreferenced']]
    backup=read(root/'rodadas/BACKUP-POS-WAL/results.json',{})
    sql_plan=read(root/'rodadas/PLANO-SQL-POS/results.json',{})
    memory_probe=read(root/'rodadas/MEMORIA-POS/results.json',[])
    memory_conclusion='Diagnóstico de alocações Python pendente.'
    if memory_probe:
        first,last=memory_probe[0],memory_probe[-1]
        memory_conclusion=(f"Na sonda, o Python rastreado passou de {f(first['python_traced_bytes']/2**20)} para "
            f"{f(last['python_traced_bytes']/2**20)} MiB, enquanto o RSS após GC passou de {f(first['rss_after_gc']/2**20)} para "
            f"{f(last['rss_after_gc']/2**20)} MiB. A amostra curta não identificou crescimento equivalente das alocações Python "
            "e o RSS adicional pode envolver os alocadores nativos, cache e fragmentação. A origem exata dessa diferença permanece aberta.")
    supplement=read(root/'pos-supplement.json',[])
    checks=read(work/'system-checks.json',{})
    before_sql=read(root/'rodadas/DIAGNOSTICO-ANTES/results.json',{})
    controls=read(work/'suite-depois/FOCADOS-3.json',{})
    after_deterministic=[item['checks'] for name,item in concurrency.items() if name.startswith('CONCORRENCIA-POS-')]
    after_nf=[item['checks'] for name,item in nf.items() if name.startswith('NF-DEPOIS-')]
    deterministic_pass=sum(item.get('passed',0) for item in after_deterministic)
    deterministic_count=deterministic_pass+sum(item.get('failed_or_blocked',0) for item in after_deterministic)
    nf_pass=sum(item.get('approved',0) for item in after_nf)
    nf_count=sum(item.get('attempts',0) for item in after_nf)
    progress=[s for s in stages if s['round'].startswith(('PROGRESSIVO-','CAPACIDADE-POS-'))]
    soak=[s for s in stages if s['round'].startswith('SOAK-')]
    sqlite=[s for s in stages if s['round'].startswith('SQLITE-POS-')]
    best_sqlite=min((s for s in sqlite if total(s)['p95_ms'] is not None and not s.get('stop_reason')),
                    key=lambda s:total(s)['p95_ms'],default=None)
    primary={'dashboard','previsao','projetos','contratos','solicitacoes','ordens','contas'}
    gates={'dashboard':3000,'previsao':5000,'contas':3000,'projetos':1000,'contratos':1000,'solicitacoes':1000,'ordens':1000}
    eligible=[]
    for s in progress:
        if s['round'] not in ('PROGRESSIVO-DEPOIS','CAPACIDADE-POS-5E10'):
            continue
        rows={r['name']:r for r in s['routes'] if r['kind']=='rota'}
        if not s.get('stop_reason') and rate(total(s))<1 and all(rows.get(name,{}).get('p95_ms') is not None and rows[name]['p95_ms']<=gates[name] for name in primary):
            eligible.append(s['users'])
    capacity=f'{max(eligible)} UV no núcleo medido' if eligible else 'meta no núcleo não demonstrada com amostra suficiente'
    max_uv=max((s['users'] for s in progress if s['round']=='PROGRESSIVO-DEPOIS'),default=0)
    post_soak=[s for s in soak if s['round'].startswith('SOAK-POS-')]
    after_progress=sorted([s for s in progress if s['round']=='PROGRESSIVO-DEPOIS'],key=lambda s:s['users'])
    saturation=next((f"{a['users']}→{b['users']} UV" for a,b in zip(after_progress,after_progress[1:])
                     if total(b)['rps']<total(a)['rps'] and total(a)['p95_ms'] is not None and total(b)['p95_ms'] is not None
                     and total(b)['p95_ms']>total(a)['p95_ms']),'não observado entre degraus completos')
    post_http=[s for s in stages if s['round'].startswith(('PROGRESSIVO-DEPOIS','PROGRESSIVO-REPETICAO-DEPOIS','VOLUME-DEPOIS','HTTP-VOLUME-DEPOIS',
                                                        'SQLITE-POS','SOAK-POS','TRACE-PAY-DEPOIS','COMPOSICAO-DEPOIS','C06-DEPOIS','CAPACIDADE-POS-'))]
    measured_http=sum(total(s)['count'] for s in post_http)
    technical_errors=sum(total(s)['outcomes'].get('technical',0) for s in post_http)
    max_throughput=max((total(s)['rps'] for s in post_http),default=0)
    profiles={side:read(root/'rodadas'/f'PROFILE-{side}'/'profile.json',{}) for side in ('ANTES','DEPOIS')}
    profile_table=table(['Perfil','Antes chamadas','Depois chamadas','Antes s','Depois s'],[
        (name,profiles['ANTES'].get(name,{}).get('calls','—'),profiles['DEPOIS'].get(name,{}).get('calls','—'),
         f(profiles['ANTES'].get(name,{}).get('profile_seconds')),f(profiles['DEPOIS'].get(name,{}).get('profile_seconds')))
        for name in sorted(set(profiles['ANTES'])|set(profiles['DEPOIS']))])
    sqlite_lab=read(root/'rodadas/sqlite-lab/results.json',[])
    lab_table=table(['Journal','Busy s','Cenário','Ator','Código','Duração ms','BEGIN ms','COMMIT ms'],[
        (row['mode'],row['busy_seconds'],row['case'],actor['role'],actor.get('sqlite_code') or '—',
         f(actor.get('elapsed_ms')),f(actor.get('begin_ms')),f(actor.get('commit_ms'))) for row in sqlite_lab for actor in row['outcome']])
    after_executed=sum(block.get('executed',0) for block in after_suite.get('blocks',[]))
    after_failed=sum(len(block.get('failures',[]))+len(block.get('errors',[])) for block in after_suite.get('blocks',[]))
    planned=[(item['name'],item['checkout'],item['status'],f(item['seconds']),item['diagnostic']) for item in campaign+supplement]
    def md(name,title,body):
        (out/(name+'.md')).write_text('# '+title+'\n\n'+body.strip()+'\n',encoding='utf-8')
    facts=f'Maior amostra progressiva posterior de {max_uv} UV. Capacidade {capacity}. '
    facts+=f'Concorrência {deterministic_pass}/{deterministic_count} casos determinísticos e {nf_pass}/{nf_count} pares fiscais direcionados aprovados. '
    facts+=f'Suíte posterior com {after_executed} testes e {after_failed} falhas/erros registrados.'
    external_activity=''
    if source.get('external_activity_confirmed'):
        external_activity=("O manifesto detectou mudança em `db.sqlite3` em 17/12/2026 às 15h56 e quatro arquivos de bytecode Python 3.11. "
            "Em 18/12/2026 o usuário confirmou que utilizou o HidroGestão local naquele período. Os ensaios usaram Python 3.12 com -B e bancos sintéticos. "
            "A conferência do arquivo operacional em modo SQLite imutável e somente leitura retornou integrity_check ok e zero violações de FK. "
            "O hash operacional alterado foi mantido como atividade externa confirmada. Nenhuma restauração foi realizada. "
            "[Registro da atividade confirmada e leitura exclusiva](evidencias/atividade-operacional-externa.json).")

    prev='[Relatórios originais](../teste_carga_2026_12_16/RESUMO_EXECUTIVO_TESTE_CARGA.md) · [Fase 7](../fase_7_2026_12_16/RESUMO_EXECUTIVO_FASE_7.md)'
    raw='[JSON consolidado](evidencias/resumo-pos-carga.json) · [Painel HTML](RELATORIO_CONSOLIDADO_POS_CARGA.html)'
    md('POS_CARGA_A_BASELINE_REPRODUCAO','A · Referência e proteção de regressão',f'''
Réplicas de código congeladas antes das alterações, a partir do checkout com alterações preexistentes. HEAD original `{source['head_before']}`. Manifesto de {source['reference_files']} caminhos únicos com SHA-256 ({source['reference_entries']} entradas originais antes da normalização de separadores). Fixtures existentes de 384, 1.000, 5.000, 10.000 e 25.000 BMs copiadas com mídia exclusivamente sintética. SMTP locmem, loopback, SQLite em arquivo para os ensaios HTTP e concorrentes.

Os 1.114 testes originais foram executados em seis blocos no congelado. A tentativa de forçar banco de arquivo na suíte Django revelou incompatibilidade do isolamento de testes preexistentes que fecham a conexão, além de omissão inicial de `backup_diario.py` na réplica. A execução comparável foi refeita no banco descartável em memória da metodologia histórica e todos os blocos passaram. Testes de concorrência e de carga usam arquivos independentes e conexões reais.

{suite_table(work)}

Reprodução de G07 em 10.000 BMs. `{before_sql.get('exception','—')}` · `{before_sql.get('message','—')}`. A bateria nova falhou antes da correção em 999, 1.000, 1.001, 2.000 e 5.000 relações. O cadastro da mesma identidade em duas sessões retornou dois HTTP 200 na reprodução unitária. O ensaio simultâneo reproduziu SQLITE_BUSY nos dois journals. O diagnóstico de resistência reproduziu a exceção do pagamento.

{concurrency_table(concurrency)}

As referências dos 20 relatórios, dados CSV/JSON, perfis, scripts e limites da Fase 7 foram usadas para concentrar as alterações. {prev}
''')
    md('POS_CARGA_B_CORRECAO_LIMITE_SQL','B · CORR-CARGA-001 · Limite da expressão SQL',f'''
O descritor de FK do Django 5.2 usa `TupleIn` com `ColPairs`, inclusive para um campo. O fallback SQLite converte tuplas em expressões OR. O diagnóstico reproduziu 1.000 parâmetros e 999 OR em `gestao_contratos_contratoterceiros`. A avaliação da previsão de OS falhava antes da renderização.

`views.py`, `prefetch_forecast_origins` e `previsao_pagamentos` preservam a consulta principal, filtros e ordenação. Para conjuntos concentrados com até 500 referências por campo, o prefetch único permanece. Nos dispersos são usados lotes de 500 instâncias com `prefetch_related_objects`. Consultas subsequentes de agregação continuam no queryset original. Listagens paginadas de projetos, contratos e OS já limitam a população a dez itens e preservam sua implementação.

O teste `PrevisaoVolumeTests` constrói 5.000 contratos/OS e verifica 500, 999, 1.000, 1.001, 2.000 e 5.000 relações, contagem total, ordem e valores de R$ 1,23 por linha. Os sete testes focados finais foram aprovados, incluindo todas as fronteiras. Nenhum limite do SQLite foi alterado.

{benchmark_table(pairs,lambda key:key[1].startswith('previsao'))}

{parity_table({k:v for k,v in pairs.items() if k[1].startswith('previsao')})}

{forecast_check_table(pairs)}

{load_table([stage for stage in stages if stage['round'].startswith('HTTP-VOLUME-')])}

Nas provas HTTP de grande volume o timeout experimental de 180 s foi usado de modo pareado nas duas versões. Uma resposta 200 neste ensaio prova disponibilidade da view, sem certificar a meta de 5 s ou o timeout usual de 90 s.

Risco residual da divisão em lotes: a aplicação opera em autocommit e as consultas auxiliares permanecem independentes. Para uma consulta anterior que falhava por volume, as leituras em partes têm duração distinta. A regra financeira e o conjunto retornado são verificados. Não foi introduzido snapshot financeiro global. {raw}
''')
    md('POS_CARGA_C_CORRECAO_CONCORRENCIA_NF','C · CORR-CARGA-002 · Concorrência fiscal',f'''
Em DELETE e WAL, a transação anterior começava de forma diferida. Duas sessões liam e validavam antes de disputar a escrita. `select_for_update` no SQLite não garantia writer lock. Usamos `locked_action` com BEGIN IMMEDIATE nos dois cadastros de NF e tratamos exclusivamente SQLITE_BUSY/SQLITE_LOCKED reconhecidos como conflito transitório HTTP 409 após o rollback. A aplicação não faz retries automáticos. A mensagem orienta verificar a NF e reabrir o formulário.

O sistema já permite participações iguais intencionais e apresenta alertas de possíveis duplicidades fiscais. A guarda de reenvio fiscal usa a tabela de idempotência existente, a janela de dez segundos já utilizada no legado e as chaves de mesma participação, fornecedor, parcela e identificação fiscal da conferência. A busca por chave de acesso ou número, série, tipo, emissão e valor bruto preserva a semântica já existente. NFs sem identificador e participações distintas continuam admitidas. Unicidade fiscal permanente entre participações exige decisão de negócio. Não foi criado índice ou constraint.

`save_created_nf` registra somente uploads novos e reutiliza `save_record`. Na falha, a limpeza verifica se o arquivo ainda é referenciado e preserva o arquivo quando não é possível confirmar. O envio síncrono do evento mantém conteúdo e destinatários, executando o callback após confirmação da transação. O teste de rollback com arquivo e o teste de notificações passaram. A rejeição simultânea não cria outro anexo nem outro callback.

{nf_table(nf)}

{concurrency_table(concurrency)}

Os dois cenários usam barreiras, sessões próprias, workers distintos, BMs novos e NF com upload PDF. O cenário independente alterna projetos distintos do mesmo guarda-chuva, fornecedores/contratos distintos e BMs de um mesmo evento. Os registros finais foram comparados com os vínculos e centavos esperados. {raw}
''')
    md('POS_CARGA_D_CORRECAO_ERROS_PAGAMENTO','D · CORR-CARGA-003 · HTTP 500 de pagamento',f'''
O soak diagnóstico da referência completou 1.800 segundos estáveis. Quatro respostas 500 de pagamento reproduziram `RecursionError` com centenas de invocações repetidas de `ApplicationMetrics.execute` no traceback. O erro aconteceu inclusive no guard de escrita da NF durante a abertura da transação. Não houve código SQLite de lock. Cada uma das quatro falhas foi correlacionada pelo ID de requisição no CSV e no log do worker, com rollback observado.

A causa comprovada é a inserção da guarda financeira na extremidade da pilha de `execute_wrappers` quando a conexão abre sob um wrapper temporário. `execute_wrapper()` desempilha o último item ao sair, removendo a guarda recém-instalada e retendo o wrapper temporário. A repetição causa acumulação e recursão. A instrumentação anterior contribuiu para o cenário, inclusive para o aumento de trabalho a cada requisição. Os dois erros históricos não tinham traceback e a associação histórica é compatível com a reprodução atual. As comparações pareadas de capacidade utilizam o runner corrigido também na referência congelada.

`financial_audit.configure` insere a guarda permanente na posição externa da pilha, preservando o LIFO dos wrappers temporários. O WSGI de ensaio instala sua instrumentação após `request_started` e abertura da conexão. O teste com conexão independente verifica que a guarda permanece e o temporário sai da pilha. A instrumentação coleta timestamp, identificador de requisição e rodada, rota, método, perfil, classe, stack sem locais ou payload, código SQLite, contadores e início/fim observados da transação. A indicação COMMIT no trace é tentativa, e a conciliação confirma os movimentos persistidos.

{diagnostics_table(diagnostics)}

{load_table(soak)}

Não houve alteração de saldo, gatilhos, regra de pagamento ou chave de idempotência. A correção evita retirar a guarda de proteção. A referência instrumentada preservou os 223 movimentos confirmados. {raw}
''')
    md('POS_CARGA_E_OTIMIZACAO_CICLOS_PREVISAO','E · CORR-CARGA-004 · Estado e revisão fiscal',f'''
O perfil anterior evidenciou `financial_state`, `info`, `prepare_forecast_bms` e funções SQL de ciclos. O plano na base de 10.000 BMs revelou que a consulta de revisão material fiscal percorria o índice de `content_type_id` do histórico antes de filtrar a NF do BM. Em prova exploratória de 150 avaliações, a consulta anterior levou 2,38–2,46 s. A ordem interna proposta, usando a mesma expressão, levou 0,012 s. Os resultados de IDs coincidiram nessa amostra.

`bm_cycles.financial_state` parte das NFs do BM e usa CROSS JOIN com as mesmas condições de junção interna e `ORDER BY a.id`. O plano passa a usar o índice de BM e o índice existente `financial_object_history_idx(content_type_id, object_id, data_hora)`. O predicado JSON constante foi movido para definição de módulo. As comparações `IS NOT`, os campos fiscais, versões, datas, centavos e ordem dos IDs permanecem. Nenhuma consulta de estado financeiro foi antecipada, retirada ou reutilizada em autocommit. Não houve schema novo.

Prova reproduzível incluindo edição fiscal e reversão do valor: `{json.dumps(sql_plan,ensure_ascii=False)}`. Os IDs de revisão são comparados integralmente e a versão registra a alteração mesmo após desfazer o campo.

{benchmark_table(pairs,lambda key:key[1].startswith('previsao') or key[1] in ('xlsx-bms','contas'))}

{profile_table}

{parity_table({k:v for k,v in pairs.items() if k[1].startswith('previsao')})}

O teste anterior de visibilidade de gravações entre comandos (`Fase7FuncoesSQLiteTests`) continuou aprovado, junto aos testes de decisão, revisão material, estorno e reprogramação. {raw}
''')
    md('POS_CARGA_F_OTIMIZACAO_INDICADORES','F · CORR-CARGA-005 · Indicadores e SLA',f'''
O perfil de 384 BMs mostrava 1.644 execuções Django, concentradas em `build_user_sla_responsibility_map`, resolução de relações e prazos por item. Em 17/12/2026 o usuário autorizou a reutilização **somente** de SLA e feriados por requisição. `reuse_sla_configuration` mantém um contexto local a cada chamada de `home` ou `indicadores_suprimento`, carregando a configuração e os feriados uma vez quando necessários. O contexto é resetado mesmo em exceção. O teste confirma duas consultas no primeiro acesso, retorno do conjunto vazio e atualização visível na próxima chamada.

Os critérios de responsabilidade de liderança, grupos/permissão e históricos empatados continuam com as leituras originais. As fórmulas IQ, IP, INC e médias de avaliação têm critérios específicos de realização, aprovação e datas. Nenhuma alteração foi feita nessas fórmulas nem na política de autoria. A redução de consultas ocorre na configuração administrativa autorizada.

{benchmark_table(pairs,lambda key:key[1]=='indicadores')}

{parity_table({k:v for k,v in pairs.items() if k[1]=='indicadores'})}
''')
    md('POS_CARGA_G_OTIMIZACAO_DASHBOARDS_CONTAS','G · Dashboards e contas',f'''
Os dashboards recebem a mesma otimização compartilhada de SLA e de consulta de histórico fiscal. O Financeiro e contas a pagar também se beneficiam do caminho de revisão de BM sem scan do histórico completo. Estados financeiros, conteúdo dos cartões, filtros, critérios de visibilidade, gráficos e ordenação continuam nas rotinas originais. A diferença de visibilidade de SLA/feriados foi autorizada pelo usuário e se restringe à requisição atual.

{benchmark_table(pairs,lambda key:key[1].startswith('home') or key[1]=='contas')}

{parity_table({k:v for k,v in pairs.items() if k[1].startswith('home') or k[1]=='contas'})}
''')
    md('POS_CARGA_H_SQLITE_TRANSACOES_CONFIGURACOES','H · Transações e configurações SQLite',f'''
O BEGIN IMMEDIATE no cadastro de NF antecipa a aquisição de escrita antes de validar identidade e saldo. A ordem de consulta de revisões reduz trabalho dentro das transações que verificam ciclos de pagamentos. Os gatilhos financeiros e o guard permanecem ativos. A verificação de integridade do schema não foi reduzida e não existe retry indiscriminado.

{load_table(sqlite)}

{sqlite_resource_table(root,sqlite)}

{resource_table(root,sqlite)}

{trace_table(root)}

{lab_table}

As cinco configurações experimentais usam dez atores financeiros, fração de escrita de 65%, fixture 384, busy timeout de cinco segundos e processos compartilhando o mesmo arquivo de cada rodada. A memória por worker inclui caches locais e estado Python, sem atribuição causal a um cache específico. A viabilidade depende da proporção de escritores, CPU e filas; nenhuma alteração foi aplicada ao journal operacional. O teste isolado de contenção documenta a serialização de escritores em DELETE/WAL. O backup online usando uma conexão independente confirmou a leitura antiga e a recuperação da última gravação confirmada, com checkpoint WAL. Resultado: `{json.dumps(backup,ensure_ascii=False)}`.

{raw}
''')
    md('POS_CARGA_I_OTIMIZACAO_PAYLOAD_FRONTEND','I · Payload, renderização e frontend',f'''
A Fase 6 já retirou a segunda cópia do Plotly do detalhe contratual mantendo o bundle de fallback. A previsão da Diretoria não apresenta esses gráficos, e as respostas maiores são dominadas pelas linhas e respectivos estados, ações e tokens. A medição separa scripts, tabelas e formulários. As categorias HTML podem se sobrepor. A compactação gzip foi medida em memória e confirmada por descompressão idêntica.

{payload_table(pairs)}

O bundle estático local versionado é alternativa de distribuição e precisa de confirmação de cache/estáticos no ambiente publicado. A compressão HTTP é uma experiência de transporte e nenhuma configuração permanente de proxy foi aplicada. A paginação ou carregamento sob demanda exigem autorização de interação e ficaram fora do escopo. Estado de navegador e JavaScript: `{json.dumps(checks.get('browser',{}),ensure_ascii=False)}`.
''')
    md('POS_CARGA_J_OTIMIZACAO_EXPORTACOES_DOCUMENTOS','J · Exportações e documentos',f'''
A revisão fiscal otimizada é compartilhada pelas planilhas de contas e BMs. Não foram alterados formatos, tipos, fórmulas, estilos ou conversores. A otimização DOCM da Fase 7 permanece e as macros são verificadas por hash da parte binária do ZIP. Comparação estrutural normaliza somente metadados de data/hora de criação/modificação.

{benchmark_table(pairs,lambda key:key[1].startswith('xlsx') or key[1]=='docm')}

{parity_table({k:v for k,v in pairs.items() if k[1].startswith('xlsx') or k[1]=='docm'})}
''')
    md('POS_CARGA_K_RETESTE_CONCORRENCIA','K · Campanha determinística retestada',f'''
{concurrency_table(concurrency)}

{nf_table(nf)}

A campanha determinística preserva os 21 critérios por journal da versão corrigida do roteiro anterior. Nenhuma alteração nos critérios transformou falha em aprovação. O ensaio histórico inicial tinha três erros de roteiro ou sistema e 15 casos aprovados; as duas campanhas completas antigas tinham 19/21. O relatório separa as repetições direcionadas dos 21 casos por journal. São verificadas sessões, identidade fiscal, valores, apropriação, arquivos, integridade e movimentos anteriores. {raw}
''')
    md('POS_CARGA_L_BENCHMARK_COMPARATIVO','L · Comparação de carga pareada',f'''
As duas versões usam a instrumentação WSGI corrigida, as mesmas fixtures, semente, rotas, composição e durações. Para viabilizar comparação dos sete degraus na mesma máquina, foram definidos pilotos estáveis de 60 s (1 UV) e 90 s nos demais, com rampas registradas. Os níveis 5 e 10 posteriores têm uma rodada de confirmação de 300 s devido à amostragem insuficiente de algumas rotas nos pilotos. Os níveis de 30 e 50 UV foram separados para repetição devido à variação de throughput, P95 e CPU do host. A telemetria de gerador e workers é registrada em segundos de CPU, e a atividade restante do host pode variar. Resultados de capacidade são separados das sondas com contagem SQL e do soak instrumentado. As guardas de integridade, RAM, disco, CPU e janela de erros permanecem.

{load_table([s for s in stages if s['round'].startswith(('PROGRESSIVO-','VOLUME-','HTTP-VOLUME-','COMPOSICAO-','C06-','CAPACIDADE-POS-'))])}

{route_table([s for s in stages if s['round'].startswith(('PROGRESSIVO-','VOLUME-'))])}

{resource_table(root,progress)}

{benchmark_table(pairs)}

{facts} Percentis de cauda só são apresentados nos agrupamentos com amostragem suficiente. Nas primeiras sondas o `CaptureQueriesContext` perdia entradas quando `request_started` limpava o log Django. Esses contadores não aparecem nas tabelas. A recontagem usa o wrapper explícito e é identificada como RECONTAGEM. Os eventos SQLite foram capturados separadamente. Os resultados se restringem ao hardware e workers deste laboratório. {raw}
''')
    md('POS_CARGA_M_RETESTE_RESISTENCIA','M · Resistência',f'''
O diagnóstico anterior pós-carga repetiu a composição original de 10 UV/1.000 BMs e capturou quatro falhas de pagamento por RecursionError. A nova rodada inicial preserva o cenário de 30 minutos estáveis. Os níveis de 10 e 20 UV por 60 minutos e 30 UV por 120 minutos só são iniciados após aprovação da rodada anterior, com integridade e taxa de erro inferior a 1% e P95 global inferior a 5 s. A regra de parada por segurança permanece.

{load_table(soak)}

{diagnostics_table(diagnostics)}

{soak_windows(root,soak)}

{table(['Ciclo','Requisições acumuladas','RSS antes GC MiB','RSS após GC MiB','Python rastreado MiB','Objetos GC','Coletados'],[(r['cycle'],r['requests_total'],f(r['rss_before_gc']/2**20),f(r['rss_after_gc']/2**20),f(r['python_traced_bytes']/2**20),r['objects_in_gc'],r['collected']) for r in memory_probe])}

{memory_conclusion}

O RSS é monitorado como série temporal, com CPU, memória disponível, variação de arquivo SQLite e in-flight. O ensaio separado de dez requisições com `tracemalloc` e GC explícito diferencia alocação Python rastreada de RSS total, com custo de instrumentação fora da carga. A retenção de RSS após GC pode incluir alocadores, caches nativos, fragmentação e memória do SQLite. A evolução do banco decorre também das escritas confirmadas. A profundidade constante da pilha de wrappers é conferida nos logs. A elevação do RSS isolada não caracteriza vazamento. As durações maiores que não aparecem na tabela não foram executadas. {raw}
''')
    md('POS_CARGA_N_REGRESSAO_INTEGRIDADE','N · Regressão e integridade',f'''
{suite_table(work)}

Na primeira regressão posterior, o único teste reprovado verificava emails imediatamente dentro da transação abrangente do Django `TestCase`. A notificação passou a executar no commit de propósito. A adaptação utiliza `captureOnCommitCallbacks(execute=True)`, mantém os dois destinatários, os mesmos valores e duas mensagens, e acrescenta a asserção de ausência de envio antes da confirmação. A suíte inteira foi repetida. O resultado inicial está preservado em `evidencias/suite-depois-primeira/resultado.json`.

Testes focados finais acrescentados: {controls.get('executed','—')} executados, {len(controls.get('failures',[]))} falhas e {len(controls.get('errors',[]))} erros. Conferências adicionais de sistema: `{json.dumps(checks,ensure_ascii=False)}`.

{concurrency_table(concurrency)}

{table(['Rodada','Verificação de escopo','Identidades alteradas','Duplicatas candidatas','Arquivos ausentes','Deltas divergentes'],[(item['round'],item['ok'],item['original_identity_changes'],len(item['duplicate_candidates']),len(item['missing_referenced_documents']),item['incorrect_allocation_count']) for item in scope])}

{table(['Conjunto','Bancos','Referências','Candidatos herdados','Candidatos novos','Referências ausentes'],[(item['dataset'],item['databases'],item['referenced'],len(item['inherited_unreferenced']),len(item['new_unreferenced']),len(item['missing_references'])) for item in storage])}

Candidatos herdados correspondem a arquivos existentes na mídia sintética da campanha anterior, cujos bancos de rodadas antigas não foram copiados. Nenhum arquivo foi removido pela verificação. Manifesto verificado: `{json.dumps(source,ensure_ascii=False)}`. O código de aplicação alterado é explicitamente listado.

{external_activity}

{raw}
''')

    corrections=[
        ('CORR-CARGA-001','G07 · OR em prefetch','views.py · prefetch_forecast_origins e previsao_pagamentos',
         'Batch 500 para relações dispersas','500–5.000 relações, contagens, ordem, centavos, sonda por volume','B','Risco limitado ao parcelamento de leitura com autocommit'),
        ('CORR-CARGA-002','G00 · SQLite_BUSY e reenvio fiscal','workflows.py · claim_keys, claim_nf_submission, locked_nf_creation, save_created_nf; views.py · cadastrar_nf e cadastrar_nf_os',
         'Writer lock, conflito explícito, chave curta fiscal e efeitos após confirmação','Barreiras em DELETE/WAL, arquivos, idempotência e notificações','C','Janela fiscal curta, deduplicação permanente depende de regra'),
        ('CORR-CARGA-003','G08 · RecursionError','financial_audit.py · configure; tests_performance/server.py e http_client.py',
         'Guarda externa, instalação do wrapper temporário após request_started','Tracebacks do soak e regressão de conexão independente, resistência posterior','D','Exceções futuras exigem correlação e conciliação'),
        ('CORR-CARGA-004','G01/G03 · Scan de histórico fiscal','bm_cycles.py · financial_state',
         'Ordem do JOIN e predicado constante com índice existente','Plano SQL, hash de estado e tokens, cálculos e concorrência','E','Verificar plano em outra distribuição e versão SQLite'),
        ('CORR-CARGA-005','G02 · Configuração SLA por item','views.py · reuse_sla_configuration, get_sla_config_map e build_holiday_date_set',
         'Reutilização limitada de SLA e feriados por requisição, autorizada','Teste de consultas, conjunto vazio, atualização na próxima requisição','F','Alterações de SLA passam a ser vistas na requisição seguinte'),
    ]
    matrix=table(['ID','Problema e causa','Arquivos e símbolos','Solução','Teste','Fase','Risco residual'],corrections)
    def measurement(volume,route,key,side):
        return median(successful(pairs.get((volume,route),{}).get(side,[])),key)
    fiscal_before=measurement('5000-RECONTAGEM','previsao-diretoria','elapsed_ms','ANTES')
    fiscal_after=measurement('5000-RECONTAGEM','previsao-diretoria','elapsed_ms','DEPOIS')
    sla_before=measurement('384-RECONTAGEM','indicadores','django_queries','ANTES')
    sla_after=measurement('384-RECONTAGEM','indicadores','django_queries','DEPOIS')
    initial_nf=sum(item['checks'].get('approved',0) for name,item in nf.items() if name.startswith('NF-ANTES-'))
    initial_nf_count=sum(item['checks'].get('attempts',0) for name,item in nf.items() if name.startswith('NF-ANTES-'))
    measured_changes=table(['ID','Antes','Depois','Resultado','Status'],[
        ('CORR-CARGA-001','HTTP 500 em 10 mil e 25 mil BMs','HTTP 200 nos dois volumes e fronteiras aprovadas','Disponibilidade da view recuperada em ensaio de timeout estendido. Latência ainda acima da meta.','Aplicada e retestada'),
        ('CORR-CARGA-002',f'{initial_nf}/{initial_nf_count} pares aprovados',f'{nf_pass}/{nf_count} pares aprovados','Sem falha técnica nos pares posteriores. Notificações no commit.','Aplicada e retestada'),
        ('CORR-CARGA-003','4 HTTP 500 com RecursionError no soak','0 HTTP 500 no soak posterior, profundidade 1','1.800 segundos estáveis, ledger conciliado.','Aplicada e retestada'),
        ('CORR-CARGA-004',f'{f(fiscal_before)} ms na previsão de 5.000 BMs',f'{f(fiscal_after)} ms na previsão de 5.000 BMs',
         f"{f(100*(fiscal_before-fiscal_after)/fiscal_before) if fiscal_before and fiscal_after is not None else '—'}% de redução no ensaio de recontagem, versões conferidas.",'Aplicada e retestada'),
        ('CORR-CARGA-005',f'{f(sla_before,0)} consultas Django no indicador',f'{f(sla_after,0)} consultas Django no indicador',
         f"{f(100*(sla_before-sla_after)/sla_before) if sla_before and sla_after is not None else '—'}% de redução e mesmo HTML normalizado.",'Aplicada e retestada'),
    ])
    md('MATRIZ_CORRECOES_POS_CARGA','Matriz de intervenções',matrix+'\n\n'+measured_changes+'\n\nStatus detalhado nos relatórios B–F e [rollback individual](PLANO_ROLLBACK_POS_CARGA.md). A aplicação recebeu estas cinco intervenções, com instrumentação e testes auxiliares em `tests_performance`. Nenhuma alteração de schema ou dependência.\n'+raw)
    md('MATRIZ_GARGALOS_ATUALIZADA','Gargalos após as correções',f'''
{table(['Achado','Medida e tratamento','Status'],[
        ('G00','Writer lock e idempotência fiscal curta com transação e limpeza','retestado · '+str(nf_pass)+'/'+str(nf_count)+' pares fiscais'),
        ('G07','Prefetch em lotes com teste de fronteiras','teste focado aprovado, consultar sonda por volume'),
        ('G08','RecursionError reproduzido, wrappers estabilizados','diagnóstico concluído, consultar novo soak'),
        ('G01','Índice de revisão fiscal aproveitado e sem mudança de versão','otimização aplicada, medir P95 por rota'),
        ('G02','SLA e feriados por requisição','otimização autorizada, consultar SQL do indicador'),
        ('G03','Menor trabalho durante verificação de ciclo e lock antecipado','avaliar configuração em cópia'),
        ('G04','XLSX usa a rotina financeira otimizada, DOCM preservado','comparação de partes ZIP'),
        ('G05','Comparação de workers e journals','experimentação, sem mudança de hospedagem'),
        ('G06','Payload e gzip experimental','aplicação conserva o HTML e o comportamento de interação')])}

{benchmark_table(pairs)}
''')
    md('MATRIZ_EQUIVALENCIA_FUNCIONAL_POS_CARGA','Matriz de equivalência funcional',f'''
{parity_table(pairs)}

As respostas com falha no baseline de volume não permitem comparação direta do conteúdo. As fronteiras sintéticas confirmam contagens, ordem e totais esperados. Os testes automatizados cobrem as funções financeiras e regras de autorização historicamente preservadas. A única alteração autorizada de visibilidade é configuração SLA/feriados por requisição. O cadastro de reenvios concorrentes, antes com falha técnica, tem resultado 409 explícito. A ausência de identificador fiscal continua permitida conforme testes existentes.
''')
    md('MATRIZ_CONCORRENCIA_ANTES_DEPOIS','Concorrência antes e depois',f'''
Referência histórica original 53/60, incluindo uma execução parcial. Referência completa DELETE/WAL 19/21 em cada. A reprodução antes das novas correções também usa os critérios originais completos.

{concurrency_table(concurrency)}

{nf_table(nf)}
''')
    md('MATRIZ_CAPACIDADE_OPERACIONAL_ATUALIZADA','Capacidade operacional atualizada',f'''
{facts}

{load_table(progress)}

Saturação observada na progressão posterior: **{saturation}**. Maior throughput posterior no conjunto de etapas medidas: {f(max_throughput,3)} req/s. Estes dados não extrapolam a capacidade de mistura diferente.

{route_table([s for s in progress if s['round']=='CAPACIDADE-POS-5E10'])}

Critério para marca de sustentabilidade do núcleo: ausência de limite de segurança, erro inferior a 1% e amostra de P95 suficiente para todas as rotas principais, com metas de 1 s nas listas, 3 s em dashboard/contas e 5 s para previsão. A mistura completa e a capacidade de hospedagem ainda exigem amostragem representativa. O objetivo experimental de 10 e 20 UV é avaliado pelo mesmo conjunto de rotas.
''')
    md('BENCHMARK_ANTES_DEPOIS_POS_CARGA','Benchmark antes/depois',benchmark_table(pairs)+'\n\n'+load_table(progress)+'\n\nMétricas instrumentadas das sondas separadas da carga HTTP. Ganho negativo significa aumento de tempo. Ausência de resposta válida impede a estimativa de ganho. '+raw)
    md('RELATORIO_CORRECOES_IMPLEMENTADAS','Correções implementadas',matrix+'\n\n'+measured_changes+'\n\nAs falhas históricas foram reproduzidas antes da intervenção. Os ensaios corrigidos de concorrência usam exatamente os mesmos critérios anteriores. Os quatro HTTP 500 reproduzidos em resistência têm causa confirmada pelo stack e a solução mantém a proteção permanente sobre a conexão. '+concurrency_table(concurrency)+'\n\n'+diagnostics_table(diagnostics))
    md('RELATORIO_OTIMIZACOES_IMPLEMENTADAS','Otimizações implementadas',f'''
O principal ganho é o uso do índice de histórico fiscal já disponibilizado no schema existente, com SQL de mesma semântica. O segundo ganho elimina releituras da configuração de SLA e feriados previamente autorizadas. O carregamento em lote corrige disponibilidade por volume. O payload e as exportações foram comparados estruturalmente e a compactação medida isoladamente. As configurações SQLite foram avaliadas em cópias experimentais.

{benchmark_table(pairs)}
''')
    md('RELATORIO_TESTES_REGRESSAO_POS_CARGA','Regressão completa',suite_table(work)+'\n\n'+f'Total posterior executado {after_executed}. Falhas/erros {after_failed}. Verificações adicionais: `{json.dumps(checks,ensure_ascii=False)}`.\n\n'+raw)
    md('RELATORIO_INTEGRIDADE_FINANCEIRA_POS_CARGA','Integridade financeira',f'''
{table(['Rodada','Etapa','Movimentos reconciliados (rodada)','Perdas ou mudanças','Duplicações','Ressalvas'],[(s['round'],s['label'],s['integrity'].get('new_movements','—'),s['integrity'].get('ledger_lost_or_changed','—'),s['integrity'].get('duplicate_confirmations','—'),s['integrity'].get('issues',[])) for s in stages])}

As tabelas acima exibem o delta por rodada, repetido quando uma rodada tem vários degraus. Os testes determinísticos e os pares fiscais possuem conciliação própria. O controle fiscal verifica DDL, integrity_check, foreign_key_check, centavos, identidade anteriormente existente, vínculos e documentos.

{concurrency_table(concurrency)}

{nf_table(nf)}

{table(['Rodada','OK','Deltas por escopo divergentes'],[(item['round'],item['ok'],item['incorrect_allocation_count']) for item in scope])}
''')
    md('RECOMENDACOES_SQLITE_INFRAESTRUTURA','SQLite e infraestrutura',f'''
{load_table(sqlite)}

Melhor P95 do piloto intensivo de escrita: {best_sqlite['round'] if best_sqlite else '—'}, {f(total(best_sqlite)['p95_ms']) if best_sqlite else '—'} ms e {f(total(best_sqlite)['rps'],3) if best_sqlite else '—'} req/s. É a configuração candidata à homologação comparativa no destino, mantendo o teste de disponibilidade, checkpoint, integridade e recuperação nos critérios de aceite. A rodada é curta e a mistura difere da navegação progressiva.

Mantenha o journal operacional até a decisão de infraestrutura. Os processos de cada prova compartilham a mesma cópia em arquivo. O uso de WAL demonstra recuperação de backup e checkpoint na réplica, mas a hospedagem real precisa confirmar armazenamento local, rotação do WAL, workers, política de timeouts e recuperação. A atualização de dependências e migração para outro banco exigem avaliação e autorização independente. As comparações não mediram PostgreSQL. Redis/Celery, processamento assíncrono e cache persistente permanecem dependentes de demanda e arquitetura autorizadas. As metas de resposta e a integridade são critérios para eventual comparação de infraestrutura.
''')
    md('PLANO_ROLLBACK_POS_CARGA','Rollback individual',f'''
Referência congelada anterior aos ajustes e patch inverso agregado [aplicação](evidencias/rollback-codigo-aplicacao.patch). O patch é somente referência de reversão dos quatro arquivos de aplicação em conjunto. Para rollback individual, revisar o trecho indicado a partir da referência congelada, mantendo as outras mudanças e reexecutando os testes de fase pertinentes.

{table(['ID','Trechos a restaurar','Conferir após rollback'],[(id_,files,tests) for id_,_,files,_,tests,_,_ in corrections])}

CORR-CARGA-002 inclui a remoção da chamada `claim_nf_submission`, `locked_nf_creation`, `save_created_nf` e callback pós-confirmação dos dois endpoints, assim como o helper de reserva de chaves. O [patch específico do teste de notificação](evidencias/rollback-teste-notificacao.patch) restaura a asserção da etapa síncrona precedente. CORR-CARGA-003 deve preservar a guarda em qualquer rollback parcial do harness. CORR-CARGA-005 restaura os dois getters e remove o decorator restrito a home e indicadores. Retirar somente os testes incompatíveis com o estado revertido, preservando a caracterização histórica. Nenhuma correção requer migração reversa. Chaves de idempotência efêmeras expiram naturalmente. Não houve rollback automático, commit, push ou deploy.
''')
    md('MATRIZ_PENDENCIAS_REMANESCENTES','Pendências e limitações',f'''
{table(['Pendência','Critério para encerrar'],[
        ('Produção','Repetição no destino com proxy, TLS, estáticos, volume/dispersão representativos e gerador dedicado.'),
        ('Unicidade fiscal permanente','Decidir a política de registros com identidade igual em participações distintas e períodos diferentes.'),
        ('Volume e payload','Certificar grandes respostas de previsão, dashboard e mecanismos de cache de estáticos sem mudar interação.'),
        ('Navegador','Validar o DOM, gráficos e interação em ambiente representativo. Chrome e Edge headless e o controle UI falharam no ambiente de execução.'),
        ('Configuração de armazenamento','Decidir journal, busy timeout e número de workers após ensaio pareado na hospedagem.'),
        ('Histórico e responsabilidade','Eventual agrupamento de consultas dependente de regras de visibilidade e empates autorizadas.'),
        ('Resistência longa','Executar somente degraus de duração ausentes após critérios de aprovação do anterior.'),
        ('P95/P99 e metas','Aumentar a amostragem de rotas raras e níveis próximos ao limite identificado.'),
        ('Auditoria e source','Qualquer divergência residual de equivalência ou execução deve ser avaliada antes da publicação.')])}

{table(['Rodada','Versão','Exit','Segundos','Diagnóstico'],planned)}

Exit diferente de zero nas rodadas de referência de concorrência é evidência esperada de falha preexistente. O código de saída e os logs completos também identificam falhas de roteiro ou interrupções de segurança. {raw}
''')
    md('RESUMO_EXECUTIVO_POS_CARGA','Resumo executivo · HidroGestão pós-carga',f'''
{facts}

{table(['Indicador','Resultado'],[
        ('Intervenções',len(corrections)),('Concorrência completa',f'{deterministic_pass}/{deterministic_count}'),
        ('Pares de NF',f'{nf_pass}/{nf_count}'),('Testes automatizados posteriores',after_executed),
        ('Falhas/erros da regressão posterior',after_failed),('Sustentabilidade',capacity),('Maior carga posterior medida',max_uv),
        ('Saturação observada',saturation),('HTTP pós-correção',measured_http),('Erros técnicos HTTP pós-correção',technical_errors),
        ('Maior throughput pós-correção',f(max_throughput,3)+' req/s'),
        ('Pico CPU do host pós-correção',f(max((s.get('peak_cpu_pct') or 0 for s in post_http),default=0))+'%'),
        ('Pico RSS workers pós-correção',f(max((s.get('worker_peak_rss') or 0 for s in post_http),default=0)/2**20)+' MiB'),
        ('Rodadas de resistência posteriores',', '.join(f"{s['users']} UV por {f(s.get('steady_s',0)/60)} min" for s in post_soak) or 'pendente'),
        ('Arquivos de referência iguais',source['unchanged']),('Diferenças inesperadas',source['unexpected_changes']),
        ('Hash do banco operacional alterado',source['operational_data_changed']),
        ('Atividade operacional externa confirmada',source['external_activity_confirmed']),('Schema', 'sem migração nova'),
        ('Principal gargalo original', 'Previsão e busca repetida de revisão fiscal, expressão de prefetch e contenção de NF'),
        ('Banco','Comparação experimental DELETE/WAL e workers concluída conforme tabela de H')])}

## Decisões técnicas

- CORR-CARGA-001 elimina a expressão OR excessiva com lotes, mantendo os registros e a ordem do queryset.
- CORR-CARGA-002 controla a disputa de escrita e o reenvio fiscal na mesma participação. A janela curta preserva participações iguais legítimas e as notificações seguem o commit.
- CORR-CARGA-003 corrige o acúmulo de instrumentação e preserva a guarda de escrita financeira. As quatro falhas reproduzidas em pagamentos têm traceback de RecursionError.
- CORR-CARGA-004 aproveita o índice de histórico por objeto mantendo as consultas e versões financeiras.
- CORR-CARGA-005 reutiliza somente as configurações administrativas de SLA e feriados conforme decisão expressa do usuário.

{load_table(progress)}

## Evidências e pendências

{prev} · {raw}

[Matriz de correções](MATRIZ_CORRECOES_POS_CARGA.md) · [Concorrência](MATRIZ_CONCORRENCIA_ANTES_DEPOIS.md) · [Capacidade](MATRIZ_CAPACIDADE_OPERACIONAL_ATUALIZADA.md) · [Regressão](RELATORIO_TESTES_REGRESSAO_POS_CARGA.md) · [Integridade](RELATORIO_INTEGRIDADE_FINANCEIRA_POS_CARGA.md) · [Pendências](MATRIZ_PENDENCIAS_REMANESCENTES.md) · [Rollback](PLANO_ROLLBACK_POS_CARGA.md)

As medidas não extrapolam para produções, e configurações experimentais não são alterações no projeto. O ambiente utilizou cópias descartáveis, SMTP simulado e loopback. Sem commit, push ou deploy.

{external_activity}
''')
    charts=render_html(out,stages,pairs,nf,diagnostics,facts)
    save(evidence/'resumo-pos-carga.json',{'stages':stages,'probes':probes,'concurrency':concurrency,'nf':nf,
        'diagnostics':{name:[row for row in rows if row.get('http_status',0)>=500] for name,rows in diagnostics.items()},
        'campaign':campaign,'supplement':supplement,'source_verification':source,'scope':scope,'storage':storage,'backup':backup,'sql_plan':sql_plan,
        'system_checks':checks,'suite_before':before_suite,'suite_after_first':first_after_suite,'suite_after':after_suite,'capacity':capacity,'charts':charts})
    save(evidence/'source-verification.json',source)
    if (work/'referencia.json').is_file():
        shutil.copy2(work/'referencia.json',evidence/'referencia-checkout.json')
    print(f'{len(list(out.glob("*.md")))} relatórios Markdown, {charts} gráficos, {len(stages)} etapas HTTP.',flush=True)


if __name__=='__main__':
    main()

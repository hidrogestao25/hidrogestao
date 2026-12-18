"""Campanha pós-carga serial em referência congelada e checkout corrigido."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter

from .integrity import save
from .resume import keep_awake
from .sandbox import ROOT, run_directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root')
    parser.add_argument('--before', required=True)
    parser.add_argument('--suite-script')
    parser.add_argument('--keep-awake', action='store_true')
    opts = parser.parse_args()
    root = run_directory(opts.root)
    before = Path(opts.before).resolve()
    if before == ROOT or not (before/'gestao_contratos/views.py').is_file():
        parser.error('Indique uma cópia congelada da versão de referência.')
    records = []

    def execute(label, module, args=(), *, checkout=ROOT, dataset=root, diagnostic=False, script=None):
        logfile = root/f'pos-{label}.log'
        if logfile.exists():
            raise FileExistsError(logfile)
        env = {**os.environ, 'HIDRO_LOAD_POLICY':'estrita', 'HIDRO_LOAD_DIAGNOSTIC':'1' if diagnostic else '0'}
        start = perf_counter()
        print('INICIO', label, flush=True)
        command = [sys.executable, '-B', str(script)] if script else [
            sys.executable, '-B', '-m', f'tests_performance.{module}', str(dataset), *args]
        with logfile.open('wb') as stream:
            status = subprocess.run(command, cwd=checkout, env=env, stdout=stream, stderr=subprocess.STDOUT).returncode
        item = {'name':label, 'module':module, 'checkout':'antes' if checkout==before else 'depois',
                'dataset':dataset.name, 'status':status, 'seconds':round(perf_counter()-start,2),
                'arguments':list(args), 'diagnostic':diagnostic, 'log':logfile.name}
        records.append(item)
        save(root/'pos-campaign.json', records)
        print('TERMINOU', label, status, item['seconds'], flush=True)
        return status

    with keep_awake(opts.keep_awake) as awake:
        print('MANTER ATIVO', awake, flush=True)
        # Primeiro confiabilidade e equivalência. Rodadas sintéticas têm nomes
        # únicos e usam cópias novas das mesmas fixtures em cada versão.
        for mode in ('DELETE','WAL'):
            execute(f'CONCORRENCIA-POS-{mode}', 'concurrency', (f'CONCORRENCIA-POS-{mode}', '--journal',mode), diagnostic=True)
            for side, checkout in (('ANTES',before),('DEPOIS',ROOT)):
                tag=f'NF-{side}-{mode}'
                execute(tag,'nf_contention',(tag,'--journal',mode,'--repeat','30'),checkout=checkout,diagnostic=True)
        if opts.suite_script:
            execute('REGRESSAO','suite',script=Path(opts.suite_script).resolve())
        for side, checkout in (('ANTES',before),('DEPOIS',ROOT)):
            tag=f'PROBE-{side}-384'
            execute(tag,'pos_probe',(tag,'--volume','384','--repeats','2'),checkout=checkout)
        for volume in (1000,5000,10000,25000):
            for side, checkout in (('ANTES',before),('DEPOIS',ROOT)):
                tag=f'PROBE-{side}-{volume}'
                routes=('previsao-diretoria','home-diretoria','contas','projetos','ordens') if volume<25000 else (
                    'previsao-diretoria','projetos','ordens')
                execute(tag,'pos_probe',(tag,'--volume',str(volume),'--repeats','1','--routes',*routes),checkout=checkout)
        concentrated=root/'concentrado'
        if concentrated.is_dir():
            for volume in (384,1000):
                for side, checkout in (('ANTES',before),('DEPOIS',ROOT)):
                    tag=f'PROBE-{side}-CONCENTRADO-{volume}'
                    execute(tag,'pos_probe',(tag,'--volume',str(volume),'--repeats','2','--routes',
                        'previsao-diretoria','home-diretoria','contrato'),checkout=checkout,dataset=concentrated)

        # Mesmo mix, mesma semente e tempos pareados. O executor interrompe
        # novos degraus se detectar falha de integridade ou limite de segurança.
        stages = ('L01:1:10:60:0','L02:5:30:90:0','L03:10:30:90:0','L04:20:60:90:0',
                  'L05:25:30:90:0','L06:30:30:90:0','L07:50:30:90:0')
        for side, checkout in (('ANTES',before),('DEPOIS',ROOT)):
            tag=f'PROGRESSIVO-{side}'
            args=(tag,'--volume','384','--recovery','8', *(arg for stage in stages for arg in ('--stage',stage)))
            execute(tag,'run',args,checkout=checkout)
            for volume in (1000,5000):
                tag=f'VOLUME-{side}-{volume}-10'
                routes=() if volume==1000 else ('--routes','projetos','contratos','contas','ordens')
                execute(tag,'run',(tag,'--volume',str(volume),'--users','10','--ramp','10','--seconds','60',*routes),checkout=checkout)

        for mode, workers, threads in (('DELETE',1,8),('DELETE',2,4),('WAL',1,8),('WAL',2,4),('WAL',4,2)):
            tag=f'SQLITE-POS-{mode}-{workers}P{threads}T'
            execute(tag,'run',(tag,'--volume','384','--users','10','--ramp','8','--seconds','60',
                '--finance-only','--writes','.65','--journal',mode,'--workers',str(workers),'--threads',str(threads),'--busy','5'))
        execute('SQLITE-LAB-POS','sqlite_lab',('--rounds','1'))
        # A rodada de resistência preserva o cenário de 1.000 BMs/10 usuários.
        # A instrumentação de erros registra stack e transações sem SQL/valores.
        for users, duration in ((10,1800),(10,3600),(20,3600),(30,7200)):
            tag=f'SOAK-POS-{users}U-{duration//60}M'
            status=execute(tag,'run',(tag,'--volume','1000','--users',str(users),'--ramp','30',
                '--seconds',str(duration),'--writes','.10'),diagnostic=True)
            if status!=0:
                break
            result=json.loads((root/'rodadas'/tag/'result.json').read_text(encoding='utf-8'))
            stage=result['stages'][0]
            metrics=next(row for row in stage['routes'] if row['kind']=='total')
            errors=sum(metrics['outcomes'].get(name,0) for name in ('technical','functional'))
            if result['integrity']['issues'] or not metrics['count'] or errors/metrics['count']>=.01 or (metrics['p95_ms'] or 1e9)>=5000:
                break
        execute('ESCOPO-POS','scope_verify')


if __name__ == '__main__':
    main()

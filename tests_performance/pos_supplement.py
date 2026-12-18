"""Fechamento serial, contagem SQL corrigida, perfil e nova regressão integral."""
import argparse
from pathlib import Path
import os
import shutil
import subprocess
import sys
from time import perf_counter

from .integrity import save
from .resume import keep_awake
from .sandbox import ROOT, run_directory


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root')
    parser.add_argument('--work',required=True)
    parser.add_argument('--keep-awake',action='store_true')
    opts=parser.parse_args()
    root=run_directory(opts.root)
    work=Path(opts.work).resolve()
    before=work/'antes'
    records=[]

    def run(label,module,args=(),checkout=ROOT,diagnostic=False,script=None):
        log=root/f'pos-final-{label}.log'
        if log.exists():
            raise FileExistsError(log)
        env={**os.environ,'HIDRO_LOAD_POLICY':'estrita','HIDRO_LOAD_DIAGNOSTIC':'1' if diagnostic else '0'}
        command=[sys.executable,'-B',str(script),*args] if script else [
            sys.executable,'-B','-m',f'tests_performance.{module}',str(root),*args]
        start=perf_counter()
        print('INICIO',label,flush=True)
        with log.open('wb') as stream:
            status=subprocess.run(command,cwd=checkout,env=env,stdout=stream,stderr=subprocess.STDOUT).returncode
        records.append({'name':label,'module':module,'checkout':'antes' if checkout==before else 'depois',
                        'status':status,'seconds':round(perf_counter()-start,2),'diagnostic':diagnostic,
                        'arguments':list(args),'log':log.name})
        save(root/'pos-supplement.json',records)
        print('TERMINOU',label,status,records[-1]['seconds'],flush=True)
        return status

    with keep_awake(opts.keep_awake):
        # Preserva a primeira execução de regressão (uma adaptação de teste de
        # callback on_commit foi necessária, mantendo destinatários e contagem).
        shutil.copytree(work/'suite-depois',work/'suite-depois-primeira')
        shutil.copy2(ROOT/'tests_performance/pos_probe.py',before/'tests_performance/pos_probe.py')
        shutil.copy2(ROOT/'tests_performance/profile_run.py',before/'tests_performance/profile_run.py')
        shutil.copy2(ROOT/'gestao_contratos/test_pos_carga.py',before/'gestao_contratos/test_pos_carga.py')
        run('GUARDA-ANTES','suite',('worker','GUARDA-ANTES',
            'gestao_contratos.test_pos_carga.GuardasConexaoTests'),checkout=before,script=work/'suite-antes/run.py')
        run('REGRESSAO-FINAL','suite',script=work/'suite-depois/run.py')
        # CaptureQueriesContext no cliente interno pode perder comandos quando
        # request_started limpa queries_log. A recontagem usa execute_wrapper.
        for volume in (384,1000,5000,10000,25000):
            for side,checkout in (('ANTES',before),('DEPOIS',ROOT)):
                tag=f'PROBE-{side}-{volume}-RECONTAGEM'
                args=(tag,'--volume',str(volume),'--repeats','2' if volume==384 else '1','--accurate-queries')
                if volume==25000:
                    args+=('--routes','previsao-diretoria','projetos','ordens')
                run(tag,'pos_probe',args,checkout=checkout)
        for side,checkout in (('ANTES',before),('DEPOIS',ROOT)):
            tag=f'PROFILE-{side}'
            run(tag,'profile_run',('--tag',tag,'--skip-volume-diagnostic'),checkout=checkout)
            tag=f'TRACE-PAY-{side}'
            run(tag,'run',(tag,'--volume','384','--finance-only','--users','1','--ramp','0','--seconds','30',
                       '--writes','1','--trace'),checkout=checkout,diagnostic=True)
        for volume in (10000,25000):
            for side,checkout in (('ANTES',before),('DEPOIS',ROOT)):
                tag=f'HTTP-VOLUME-{side}-{volume}'
                run(tag,'run',(tag,'--volume',str(volume),'--baseline','--roles','diretoria','--routes','previsao',
                    '--repeats','1','--baseline-timeout','180'),checkout=checkout)
        for side,checkout in (('ANTES',before),('DEPOIS',ROOT)):
            tag=f'COMPOSICAO-{side}'
            plan=('C01:10:6:50:0','C02:10:6:50:.05','C03:10:6:50:.20','C04:10:6:50:.40','C05:10:6:50:.50')
            run(tag,'run',(tag,'--volume','1000','--recovery','8',*(arg for stage in plan for arg in ('--stage',stage))),checkout=checkout)
            tag=f'C06-{side}'
            run(tag,'run',(tag,'--volume','1000','--finance-only','--users','10','--ramp','8','--seconds','50',
                           '--writes','.80'),checkout=checkout)
        for side,checkout in (('ANTES',before),('DEPOIS',ROOT)):
            tag=f'PROGRESSIVO-REPETICAO-{side}'
            run(tag,'run',(tag,'--volume','384','--recovery','8','--stage','L06:30:30:90:0',
                           '--stage','L07:50:30:90:0'),checkout=checkout)
        run('CAPACIDADE-POS-5E10','run',('CAPACIDADE-POS-5E10','--volume','384','--recovery','8',
            '--stage','L02:5:30:300:0','--stage','L03:10:30:300:0'))
        run('PLANO-SQL','sql_plan_probe')
        run('MEMORIA','memory_probe')
        run('SYSTEM','pos_system',('--out',str(work/'system-checks.json')))
        run('ESCOPO-FINAL','scope_verify')
        run('RELATORIO-FINAL','pos_report',('--work',str(work)))


if __name__=='__main__':
    main()

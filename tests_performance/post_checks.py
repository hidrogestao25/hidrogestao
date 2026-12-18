"""Verificações diagnósticas finais, em sequência após as medições de capacidade."""
import argparse
import os
import subprocess
import sys
from time import perf_counter

from .integrity import save
from .sandbox import run_directory


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    args=parser.parse_args()
    root=run_directory(args.root)
    records=[]
    steps=[
        ("DIAGNOSTICO-10000-SQL","diagnose",("--volume","10000","--tag","DIAGNOSTICO-10000-SQL")),
        ("PERFIS-COMPLEMENTARES","roles_probe",()),
        ("VOLUME-384-R2","run",("VOLUME-384-R2","--volume","384","--baseline","--roles","diretoria",
            "--routes","previsao","contas","dashboard","contratos","projetos","ordens","--repeats","1")),
        ("TRACE-PAGAMENTOS","run",("TRACE-PAGAMENTOS","--volume","384","--finance-only","--users","1",
            "--writes","1","--ramp","0","--seconds","20","--trace")),
        ("ESCOPO-E-ARQUIVOS","scope_verify",()),
    ]
    for label,module,trailing in steps:
        logfile=root/f"final-{label}.log"
        if logfile.exists():
            raise FileExistsError(logfile)
        start=perf_counter()
        print("INICIO",label,flush=True)
        with logfile.open("wb") as stream:
            result=subprocess.run([sys.executable,"-B","-m",f"tests_performance.{module}",str(root),*trailing],
                env={**os.environ,"HIDRO_LOAD_POLICY":"estrita"},stdout=stream,stderr=subprocess.STDOUT)
        records.append(dict(name=label,status=result.returncode,seconds=round(perf_counter()-start,2),
                            log=logfile.name,arguments=list(trailing)))
        save(root/"post-results.json",records)
        print("TERMINOU",label,result.returncode,records[-1]["seconds"],flush=True)


if __name__=="__main__":
    main()

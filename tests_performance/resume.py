"""Retoma rodadas pendentes após interrupção, preservando os resultados existentes."""
import argparse
from contextlib import contextmanager
import ctypes
import os
import shutil
import subprocess
import sys
from time import perf_counter

from .integrity import save
from .sandbox import run_directory


@contextmanager
def keep_awake(enabled):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True) if enabled and os.name == "nt" else None
    active = bool(kernel and kernel.SetThreadExecutionState(0x80000001))
    try:
        yield active
    finally:
        if active:
            kernel.SetThreadExecutionState(0x80000000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("--keep-awake", action="store_true")
    parser.add_argument("--skip-soak", action="store_true")
    parser.add_argument("--soak-seconds", type=int, default=1800)
    args = parser.parse_args()
    root = run_directory(args.root)
    records = []

    def execute(label, module, trailing=(), *, location=None, policy="estrita"):
        logfile = root/f"retomada-{label}.log"
        if logfile.exists():
            raise FileExistsError(logfile)
        start = perf_counter()
        print("INICIO", label, flush=True)
        with logfile.open("wb") as stream:
            env = {**os.environ,"HIDRO_LOAD_POLICY":policy}
            status = subprocess.run([sys.executable,"-B","-m",f"tests_performance.{module}",
                                     str(location or root),*trailing], env=env,
                                    stdout=stream, stderr=subprocess.STDOUT).returncode
        detail = dict(name=label, module=module, code=status, seconds=round(perf_counter()-start,2),
                      arguments=list(trailing), policy=policy, log=logfile.name)
        records.append(detail)
        save(root/"resume-results.json",records)
        print("TERMINOU", label,status,detail["seconds"],flush=True)
        return status

    with keep_awake(args.keep_awake) as awake:
        print("Solicitação temporária para manter o sistema ativo:",awake,flush=True)
        execute("CONCORRENCIA-R2","concurrency",("CONCORRENCIA-R2",))
        execute("CONCORRENCIA-WAL","concurrency",("CONCORRENCIA-WAL","--journal","WAL"))
        execute("LOCUST-R2","locust_runner",("--tag","LOCUST-R2","--time","45"))
        execute("POLITICA-DECLARADA","run",("POLITICA-DECLARADA","--volume","384","--baseline",
            "--roles","financeiro","diretoria","--routes","dashboard","previsao","contas","--repeats","2"),
                policy="declarada")
        for volume in (1000,5000,10000,25000):
            tag=f"VOLUME-{volume}-R2"
            routes=("previsao","contas","dashboard","contratos","projetos","ordens") if volume<25000 else (
                "contratos","projetos","ordens","solicitacoes")
            execute(tag,"run",(tag,"--volume",str(volume),"--baseline","--roles","diretoria",
                               "--routes",*routes,"--repeats","1"))
        execute("VOLUME-1000-10","run",("VOLUME-1000-10","--volume","1000","--users","10",
                                        "--ramp","10","--seconds","50"))
        execute("VOLUME-5000-10","run",("VOLUME-5000-10","--volume","5000","--users","10",
                "--ramp","10","--seconds","50","--routes","projetos","contratos","contas","ordens"))
        concentrated=root/"concentrado"
        if execute("FIXTURE-CONCENTRADA","fixture",("--volumes","384","1000","--distribution","concentrada"),
                   location=concentrated)==0:
            for volume in (384,1000):
                tag=f"VOLUME-CONCENTRADO-{volume}"
                execute(tag,"run",(tag,"--volume",str(volume),"--baseline","--roles","diretoria",
                        "--routes","previsao","detalhe-contrato","dashboard","--repeats","2"),location=concentrated)
                if (concentrated/"rodadas"/tag).exists():
                    shutil.copytree(concentrated/"rodadas"/tag,root/"rodadas"/tag,
                                    ignore=shutil.ignore_patterns("*.sqlite3","*.sqlite3-*","*.ready.json"))
        execute("PROFILE","profile_run")
        if not args.skip_soak:
            execute("SOAK","run",("SOAK","--volume","1000","--users","10","--ramp","30",
                                   "--seconds",str(args.soak_seconds),"--writes","0.10"))


if __name__=="__main__":
    main()

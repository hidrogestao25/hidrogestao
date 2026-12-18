"""Campanha serial de ensaios complementares, com decisões conservadoras de escala."""
import argparse
import json
import importlib.util
import shutil
import subprocess
import sys
from time import perf_counter

from .integrity import save
from .sandbox import run_directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("--soak-s", type=int, default=1800)
    parser.add_argument("--skip-soak", action="store_true")
    parser.add_argument("--skip-volume", action="store_true")
    parser.add_argument("--pilot-only", action="store_true")
    args = parser.parse_args()
    root = run_directory(args.root)
    observations = []

    def execute(label, module, extra=(), target=None):
        logfile = root / f"campanha-{label}.log"
        start = perf_counter()
        print("INICIO", label, flush=True)
        with logfile.open("wb") as f:
            code = subprocess.run([sys.executable, "-B", "-m", f"tests_performance.{module}",
                                   str(target or root), *extra],
                                  stdout=f, stderr=subprocess.STDOUT).returncode
        elapsed = round(perf_counter()-start, 2)
        observations.append({"name": label, "module": module, "code": code, "seconds": elapsed,
                             "log": logfile.name, "arguments": list(extra)})
        save(root/"campaign.json", observations)
        print("TERMINOU", label, code, elapsed, flush=True)
        return code

    execute("CONCORRENCIA", "concurrency", ("CONCORRENCIA",))
    execute("SQLITE-LAB", "sqlite_lab", ("--rounds", "1"))
    if importlib.util.find_spec("locust") is not None:
        execute("LOCUST", "locust_runner")
    if args.pilot_only:
        return
    execute("COMPOSICAO", "run", ("COMPOSICAO", "--volume", "1000", "--recovery", "8",
        "--stage", "C01:10:6:50:0", "--stage", "C02:10:6:50:0.05", "--stage", "C03:10:6:50:0.20",
        "--stage", "C04:10:6:50:0.40", "--stage", "C05:10:6:50:0.50"))
    execute("C06", "run", ("C06", "--volume", "1000", "--finance-only", "--users", "10",
                            "--ramp", "8", "--seconds", "50", "--writes", "0.80"))
    for tag, mode, threads, workers, busy in (
        ("HTTP-DELETE", "DELETE", "8", "1", "5"),
        ("HTTP-WAL", "WAL", "8", "1", "5"),
        ("HTTP-WAL-2P", "WAL", "4", "2", "5"),
        ("HTTP-DELETE-200MS", "DELETE", "4", "2", "0.2"),
    ):
        execute(tag, "run", (tag, "--volume", "384", "--journal", mode, "--threads", threads,
            "--workers", workers, "--busy", busy, "--finance-only", "--users", "10",
            "--ramp", "8", "--seconds", "50", "--writes", ".65"))
    execute("SPIKE", "run", ("SPIKE", "--volume", "384", "--recovery", "0", "--stage", "pre-pico:5:6:35:0",
        "--stage", "pico:30:2:45:0", "--stage", "recuperacao:5:4:40:0"))
    # Degraus de estresse só após recuperação satisfatória. Valida erros e
    # latência do degrau anterior antes de expor este host a mais usuários.
    spike = root/"rodadas"/"SPIKE"/"result.json"
    safe_to_escalate = False
    if spike.exists():
        metric = json.loads(spike.read_text(encoding="utf-8"))
        safe_to_escalate = len(metric["stages"]) == 3 and not metric["integrity"]["issues"] and not any(
            item.get("stop_reason") for item in metric["stages"])
    if safe_to_escalate:
        first = execute("ESTRESSE-50", "run", ("ESTRESSE-50", "--volume", "384", "--users", "50",
                  "--ramp", "15", "--seconds", "60", "--high"))
        if first == 0:
            r = json.loads((root/"rodadas"/"ESTRESSE-50"/"result.json").read_text(encoding="utf-8"))
            metric = next(x for x in r["stages"][0]["routes"] if x["kind"] == "total")
            errors = sum(metric["outcomes"].get(k,0) for k in ("technical","functional"))
            if metric["count"] and errors / metric["count"] < .01 and (metric["p95_ms"] or 1e9) < 5000:
                execute("ESTRESSE-100", "run", ("ESTRESSE-100", "--volume", "384", "--users", "100",
                        "--ramp", "25", "--seconds", "55", "--high"))
    if not args.skip_volume:
        for volume in (384, 1000, 5000, 10000, 25000):
            tag = f"VOLUME-{volume}"
            routes = ("previsao", "contas", "dashboard", "contratos", "projetos", "ordens")
            if volume == 25000:
                routes = ("contratos", "projetos", "ordens", "solicitacoes")
            execute(tag, "run", (tag, "--volume", str(volume), "--baseline", "--roles", "diretoria",
                                 "--routes", *routes, "--repeats", "1"))
        execute("VOLUME-1000-10", "run", ("VOLUME-1000-10", "--volume", "1000", "--users", "10",
                                         "--ramp", "10", "--seconds", "50"))
        execute("VOLUME-5000-10", "run", ("VOLUME-5000-10", "--volume", "5000", "--users", "10",
            "--ramp", "10", "--seconds", "50", "--routes", "projetos", "contratos", "contas", "ordens"))
        concentrated = root / "concentrado"
        if execute("FIXTURE-CONCENTRADA", "fixture", ("--volumes", "384","1000","--distribution","concentrada"),
                   target=concentrated) == 0:
            for volume in (384,1000):
                label = f"VOLUME-CONCENTRADO-{volume}"
                execute(label, "run", (label, "--volume", str(volume), "--baseline", "--roles", "diretoria",
                    "--routes", "previsao", "detalhe-contrato", "dashboard", "--repeats", "2"),
                    target=concentrated)
                if (concentrated/"rodadas"/label).exists():
                    shutil.copytree(concentrated/"rodadas"/label, root/"rodadas"/label,
                                    ignore=shutil.ignore_patterns("*.sqlite3", "*.sqlite3-*", "*.ready.json"))
    if not args.skip_soak:
        execute("SOAK", "run", ("SOAK", "--volume", "1000", "--users", "10", "--ramp", "30",
                                "--seconds", str(args.soak_s), "--writes", "0.10"))
    execute("PROFILE", "profile_run")


if __name__ == "__main__":
    main()

"""Perfil diagnóstico separado do teste HTTP, com banco SQLite descartável."""
import argparse
from cProfile import Profile
import io
import json
from pstats import Stats
import subprocess
import sys

from .integrity import save
from .run import prepare
from .sandbox import configure, run_directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("--tag", default="PROFILE")
    parser.add_argument("--skip-volume-diagnostic", action="store_true")
    opts = parser.parse_args()
    root = run_directory(opts.root)
    if not opts.tag.replace('-', '').isalnum():
        parser.error('Use etiqueta alfanumérica.')
    box, db, data = prepare(root, 384, opts.tag, "DELETE")
    configure(root, db)
    import django
    django.setup()
    from django.test import Client
    from gestao_contratos.models import User

    output = {}
    for name, role, route, params in (
        ("previsao-diretoria", "diretoria", "/previsao-pagamentos/", data["window"]),
        ("previsao-financeiro", "financeiro", "/previsao-pagamentos/", data["window"]),
        ("home-suprimento", "suprimento", "/", {}),
        ("indicadores", "suprimento", "/indicadores-suprimento/", {}),
    ):
        client = Client(HTTP_HOST="127.0.0.1")
        user = User.objects.filter(grupo=role).order_by("id").first()
        client.force_login(user)
        client.get(route, params)
        profile = Profile()
        response = profile.runcall(client.get, route, params)
        assert response.status_code == 200
        stream = io.StringIO()
        stat = Stats(profile,stream=stream).strip_dirs().sort_stats("cumulative")
        stat.print_stats(35)
        stat.sort_stats("tottime").print_stats(35)
        file = box / f"{name}.txt"
        file.write_text(stream.getvalue(),encoding="utf-8")
        output[name] = {"calls": stat.total_calls, "profile_seconds": stat.total_tt,
                        "bytes": len(response.content), "profile": file.name}
    save(box/"profile.json",output)
    if opts.skip_volume_diagnostic:
        return
    # Uma referência HTTP que devolveu erro precisa de diagnóstico separado,
    # sem tratar o tempo de resposta do erro como duração da funcionalidade.
    failed_volumes = set()
    for path in root.glob("rodadas/VOLUME-*/BASE/summary.json"):
        stage = json.loads(path.read_text(encoding="utf-8"))
        if any(row["kind"]=="rota" and row["name"]=="previsao" and row["outcomes"].get("technical",0)
               for row in stage["routes"]):
            failed_volumes.add(stage["volume"])
    for volume in sorted(failed_volumes):
        if not (root/"rodadas"/f"DIAGNOSTICO-{volume}").exists():
            subprocess.run([sys.executable,"-B","-m","tests_performance.diagnose",str(root),
                            "--volume",str(volume)],check=True)


if __name__ == "__main__":
    main()

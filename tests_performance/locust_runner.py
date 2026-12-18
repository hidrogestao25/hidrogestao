"""Inicia um servidor e um ensaio Locust no mesmo ambiente isolado."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

from .integrity import reconcile, save, snapshot
from .run import prepare, servers
from .sandbox import run_directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("--tag", default="LOCUST")
    parser.add_argument("--users", type=int, choices=range(1, 21), default=5)
    parser.add_argument("--time", type=int, choices=range(10, 181), default=45)
    opts = parser.parse_args()
    root = run_directory(opts.root)
    if not opts.tag.replace("-", "").replace("_", "").isalnum():
        parser.error("Use uma etiqueta local alfanumérica.")
    box, sql, _ = prepare(root, 384, opts.tag, "DELETE")
    before = snapshot(sql)
    with servers(root, box, sql, 8, 1, None, False, "auto") as config:
        port = config[0]["port"]
        locust = Path(__file__).with_name("locustfile.py")
        # PYTHONPATH por si só não processa os arquivos .pth de pywin32 no Windows.
        bootstrap = ("import os,site,runpy; "
                     "[site.addsitedir(p) for p in os.environ.get('PYTHONPATH','').split(os.pathsep) if p]; "
                     "runpy.run_module('locust',run_name='__main__')")
        command = [sys.executable, "-B", "-c", bootstrap, "-f", str(locust),
                   "--headless", "--host", f"http://127.0.0.1:{port}", "--users", str(opts.users),
                   "--spawn-rate", "2", "--run-time", f"{opts.time}s", "--stop-timeout", "75",
                   "--csv", str(box/"locust"), "--csv-full-history"]
        env = {**os.environ, "HIDRO_LOCUST_MANIFEST": str(root / "fixture-384.json"),
               "LOCUST_SKIP_UPDATE_CHECK": "1"}
        with (box/"locust.log").open("wb") as stream:
            proc = subprocess.run(command, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                  timeout=opts.time+95)
    report = reconcile(before, snapshot(sql), [])
    report["locust_exit"] = proc.returncode
    save(box / "result.json", report)
    return proc.returncode or bool(report["issues"])


if __name__ == "__main__":
    raise SystemExit(main())

"""Registra o runtime efetivo sem ler credenciais ou o ambiente de produção."""
import argparse
from importlib.metadata import distributions, version, PackageNotFoundError
import os
import platform
import shutil
import sqlite3
import sys

from .integrity import save
from .monitor import Monitor, psutil
from .sandbox import ROOT, configure, run_directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    opts = parser.parse_args()
    directory = run_directory(opts.root)
    fixture = directory / "fixture-384.sqlite3"
    configure(directory, fixture)
    import django
    django.setup()
    from django.conf import settings

    requirements = dict(line.strip().split("==", 1) for line in
        (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines() if "==" in line)
    declared = {}
    for name, expected in requirements.items():
        try:
            resolved = version(name)
        except PackageNotFoundError:
            resolved = None
        declared[name] = {"pin": expected, "resolved": resolved, "matches": expected == resolved}
    with sqlite3.connect(fixture.as_uri()+"?mode=ro", uri=True) as db:
        pragmas = {key: db.execute("PRAGMA "+key).fetchone()[0] for key in (
            "journal_mode", "busy_timeout", "synchronous", "page_size", "cache_size",
        )}
    processor = platform.processor()
    if os.name == "nt":
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as registry:
            processor = winreg.QueryValueEx(registry, "ProcessorNameString")[0].strip()
    data = {
        "system": {"platform": platform.platform(), "python": sys.version.splitlines()[0],
                   "processor": processor, "logical": os.cpu_count(),
                   "physical": psutil.cpu_count(logical=False) if psutil else None,
                   **Monitor().system(),
                   "disk_total_bytes": shutil.disk_usage(directory).total,
                   "disk_free_bytes": shutil.disk_usage(directory).free},
        "django": django.get_version(), "sqlite": sqlite3.sqlite_version,
        "dependencies": sorted({(d.metadata["Name"],d.version) for d in distributions() if d.metadata["Name"]}),
        "declared": declared, "tools": {},
        "settings": {"db_options": settings.DATABASES["default"].get("OPTIONS", {}),
                     "connection_max_age": settings.DATABASES["default"].get("CONN_MAX_AGE", 0),
                     "cache_backend": [r["BACKEND"] for r in settings.CACHES.values()],
                     "session_engine": settings.SESSION_ENGINE, "db_pragmas_read_probe": pragmas,
                     "foreign_keys": "Django SQLite DatabaseWrapper habilita foreign_keys por conexão"},
    }
    for tool in ("waitress", "locust", "psutil", "plotly"):
        try:
            data["tools"][tool] = version(tool)
        except PackageNotFoundError:
            data["tools"][tool] = None
    save(directory/"environment.json",data)


if __name__ == "__main__":
    main()

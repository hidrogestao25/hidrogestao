import os
from pathlib import Path
import secrets


MARKER = ".hidro-carga"
ROOT = Path(__file__).resolve().parents[1]


def run_directory(path, *, create=False):
    location = Path(path).resolve()
    if location == ROOT or location in ROOT.parents:
        raise ValueError("Use um diretório exclusivo para os ensaios.")
    if create:
        location.mkdir(parents=True, exist_ok=True)
        if not (location / MARKER).exists():
            if any(location.iterdir()):
                raise ValueError("Use um diretório vazio para iniciar.")
            (location / MARKER).write_text(secrets.token_urlsafe(48), encoding="utf-8")
    if not (location / MARKER).is_file():
        raise ValueError(f"Diretório sem marcador de ensaio: {location}")
    return location


def configure(directory, database, *, busy=None):
    directory = run_directory(directory)
    database = Path(database).resolve()
    if not database.is_relative_to(directory) or database.suffix != ".sqlite3":
        raise ValueError("O banco deve ser um arquivo SQLite dentro do ensaio.")
    policy = os.environ.get("HIDRO_LOAD_POLICY", "estrita")
    if policy not in ("estrita", "declarada"):
        raise ValueError("Política sintética deve ser estrita ou declarada.")
    declared = policy == "declarada"
    os.environ.update(
        HIDRO_LOAD_ROOT=str(directory),
        HIDRO_LOAD_DB=str(database),
        DJANGO_SETTINGS_MODULE="tests_performance.settings_load",
        DJANGO_DEBUG="False",
        DJANGO_SECRET_KEY=(directory / MARKER).read_text(encoding="utf-8"),
        DJANGO_ALLOWED_HOSTS="127.0.0.1,localhost",
        DJANGO_CSRF_TRUSTED_ORIGINS="",
        EMAIL_HOST_USER="",
        EMAIL_HOST_PASSWORD="",
        FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL="false" if declared else "true",
        FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA="false" if declared else "true",
        FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO="false",
        FINANCEIRO_PERMITIR_REPROGRAMACAO_ANTECIPADA="true" if declared else "false",
    )
    if busy is not None:
        os.environ["HIDRO_LOAD_BUSY_SECONDS"] = str(busy)
    else:
        os.environ.pop("HIDRO_LOAD_BUSY_SECONDS", None)

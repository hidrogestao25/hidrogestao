import os
from pathlib import Path
from unittest.mock import patch

from .sandbox import ROOT, run_directory


_exists = Path.exists
with patch.object(Path, "exists", lambda p: p != ROOT / ".env" and _exists(p)):
    from HIDROGestao.settings import *


LOAD_ROOT = run_directory(os.environ["HIDRO_LOAD_ROOT"])
LOAD_DATABASE = Path(os.environ["HIDRO_LOAD_DB"]).resolve()
if not LOAD_DATABASE.is_relative_to(LOAD_ROOT) or LOAD_DATABASE.suffix != ".sqlite3":
    raise ValueError("Banco de carga fora do diretório isolado.")

DATABASES = {"default": {**DATABASES["default"], "NAME": LOAD_DATABASE}}
if "HIDRO_LOAD_BUSY_SECONDS" in os.environ:
    DATABASES["default"]["OPTIONS"] = {"timeout": float(os.environ["HIDRO_LOAD_BUSY_SECONDS"])}
MEDIA_ROOT = LOAD_ROOT / "media"
STATIC_ROOT = LOAD_ROOT / "static-coletado"
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
EMAIL_HOST = "localhost"
DEFAULT_FROM_EMAIL = "hidro-carga@example.invalid"
SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False

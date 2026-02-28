from pathlib import Path
import importlib.util
import re
import sys
from contextlib import asynccontextmanager
from threading import Thread
from types import ModuleType

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
import uvicorn

from SETTINGS import (
    LOG_LEVEL,
    PORT,
    PYTHON_DISABLE_BYTECODE_CACHE,
    RELOAD,
    SERVER_HOST,
    TEXT_ENCODING,
    VERSION_HISTORY_LIMIT,
)

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "FRONTEND" / "index.html"
FAVICON_FILE = BASE_DIR / "FRONTEND" / "favicon.svg"
VERSION_FILE = BASE_DIR / "VERSION.md"
VERSION_LINE_PATTERN = re.compile(r"^\s*(v\d+(?:\.\d+){1,})\b.*$")

if PYTHON_DISABLE_BYTECODE_CACHE:
    sys.dont_write_bytecode = True

if VERSION_HISTORY_LIMIT <= 0:
    raise RuntimeError("VERSION_HISTORY_LIMIT must be greater than 0")


def _load_users_login_connector_module() -> ModuleType:
    connector_path = BASE_DIR / "BACKEND" / "users-login-connector.py"
    module_name = "users_login_connector"
    spec = importlib.util.spec_from_file_location(module_name, str(connector_path))
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to load BACKEND/users-login-connector.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


app = FastAPI(title="Module Version Button")
_connector_module = _load_users_login_connector_module()
users_login_connector = _connector_module.register_users_login_connector(
    app=app,
    base_dir=BASE_DIR,
    text_encoding=TEXT_ENCODING,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    from BACKEND.version_button_update import watch_version_file

    users_login_connector.refresh_integrations()
    watcher = Thread(target=watch_version_file, name="version-watcher", daemon=True)
    watcher.start()
    yield


app.router.lifespan_context = lifespan


@app.get("/", include_in_schema=False)
def read_index() -> FileResponse:
    if not INDEX_FILE.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(INDEX_FILE, media_type=f"text/html; charset={TEXT_ENCODING}")


@app.get("/favicon.ico", include_in_schema=False)
def read_favicon() -> FileResponse:
    if not FAVICON_FILE.exists():
        raise HTTPException(status_code=404, detail="favicon not found")
    return FileResponse(FAVICON_FILE, media_type="image/svg+xml")


@app.get("/api/versions")
def read_versions() -> dict[str, list[str]]:
    if not VERSION_FILE.exists():
        return {"versions": []}

    lines = VERSION_FILE.read_text(encoding=TEXT_ENCODING).splitlines()
    versions = []
    for line in lines:
        if VERSION_LINE_PATTERN.match(line):
            versions.append(line.strip())
    return {"versions": versions[-VERSION_HISTORY_LIMIT:]}


if __name__ == "__main__":
    uvicorn.run("run:app", host=SERVER_HOST, port=PORT, reload=RELOAD, log_level=LOG_LEVEL)

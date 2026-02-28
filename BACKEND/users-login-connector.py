from __future__ import annotations

import asyncio
import importlib.util
import mimetypes
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import request
from uuid import uuid4
from zipfile import ZipFile

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from SETTINGS import MODULE_USERS_LOGIN_FOLDER, MODULE_USERS_LOGIN_REPO


@dataclass(frozen=True)
class ModuleRecord:
    name: str
    slug: str
    abs_path: Path
    rel_path: str
    accessible: bool
    error: str | None
    web_entry: str | None
    has_run_app: bool


class ModuleAppCwdWrapper:
    def __init__(self, wrapped_app: Any, module_cwd: Path, lock: asyncio.Lock):
        self.wrapped_app = wrapped_app
        self.module_cwd = module_cwd
        self.lock = lock

    async def __call__(self, scope, receive, send):
        async with self.lock:
            old_cwd = os.getcwd()
            try:
                os.chdir(self.module_cwd)
                await self.wrapped_app(scope, receive, send)
            finally:
                os.chdir(old_cwd)


class UsersDbConnector:
    MODULE_WEB_ENTRY_CANDIDATES = (
        "index.html",
        "login.html",
        "FRONTEND/index.html",
        "FRONTEND/login.html",
        "frontend/login.html",
        "frontend/index.html",
        "public/index.html",
        "dist/index.html",
    )

    def __init__(self, app: FastAPI, base_dir: Path, text_encoding: str):
        self.app = app
        self.base_dir = base_dir
        self.text_encoding = text_encoding
        self.users_login_module_name = MODULE_USERS_LOGIN_FOLDER
        if isinstance(MODULE_USERS_LOGIN_REPO, str):
            configured_sources = (MODULE_USERS_LOGIN_REPO,)
        else:
            configured_sources = tuple(MODULE_USERS_LOGIN_REPO)
        self.MODULE_USERS_LOGIN_REPO = self._normalize_repo_sources(configured_sources)
        self.modules_dir = base_dir / "MODULES"
        self.users_login_module_dir = self.modules_dir / self.users_login_module_name
        self.mounted_module_slugs: set[str] = set()
        self.mounted_module_app_slugs: set[str] = set()
        self.module_cwd_lock = asyncio.Lock()
        self._register_routes()

    def _register_routes(self) -> None:
        @self.app.get("/api/modules")
        def read_modules() -> dict[str, list[dict[str, Any]]]:
            records = self.refresh_integrations()
            return {"modules": [self._serialize_module(record) for record in records]}

        @self.app.post("/api/auth", include_in_schema=False)
        def bridge_module_api_auth(request: Request) -> RedirectResponse:
            module_slug = self._resolve_active_module_slug(request)
            if not module_slug:
                raise HTTPException(status_code=404, detail="no active module selected")
            module = self._find_module_by_slug(module_slug)
            if not module or module.slug not in self.mounted_module_app_slugs:
                raise HTTPException(status_code=404, detail="active module backend unavailable")
            return RedirectResponse(url=f"/modules/{module_slug}/app/api/auth", status_code=307)

        @self.app.get("/assets/{asset_path:path}", include_in_schema=False)
        def bridge_module_assets(request: Request, asset_path: str) -> RedirectResponse:
            module_slug = self._resolve_active_module_slug(request)
            if not module_slug:
                raise HTTPException(status_code=404, detail="no active module selected")
            module = self._find_module_by_slug(module_slug)
            if not module or module.slug not in self.mounted_module_app_slugs:
                raise HTTPException(status_code=404, detail="active module backend unavailable")
            return RedirectResponse(url=f"/modules/{module_slug}/app/assets/{asset_path}", status_code=307)

        @self.app.get("/modules/{module_slug}/app/assets/{asset_path:path}", include_in_schema=False)
        def serve_module_app_asset(module_slug: str, asset_path: str) -> Response:
            module = self._find_module_by_slug(module_slug)
            if not module or not module.accessible:
                raise HTTPException(status_code=404, detail="module not found")

            file_path = self._resolve_module_asset_path(module, f"assets/{asset_path}")
            if file_path is None:
                raise HTTPException(status_code=404, detail="module asset not found")

            if file_path.suffix.lower() == ".js":
                js_code = file_path.read_text(encoding=self.text_encoding)
                patched = self._rewrite_module_js(js_code, module_slug)
                return Response(content=patched, media_type="application/javascript")

            media_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
            return FileResponse(file_path, media_type=media_type)

        @self.app.get("/modules/{module_slug}/open", include_in_schema=False)
        def open_module(module_slug: str) -> HTMLResponse:
            module = self._find_module_by_slug(module_slug)
            if not module or not module.accessible or not module.web_entry:
                raise HTTPException(status_code=404, detail="module open entry not found")

            entry_file = module.abs_path / module.web_entry
            if not entry_file.exists() or not entry_file.is_file():
                raise HTTPException(status_code=404, detail="module entry file not found")

            html = entry_file.read_text(encoding=self.text_encoding)
            adapted = self._sanitize_template_markup(
                self._rewrite_module_entry_html(html, module_slug)
            )
            return HTMLResponse(content=adapted)

        @self.app.get("/modules/{module_slug}/root/{requested_path:path}", include_in_schema=False)
        def module_root_asset(module_slug: str, requested_path: str) -> FileResponse:
            module = self._find_module_by_slug(module_slug)
            if not module or not module.accessible:
                raise HTTPException(status_code=404, detail="module not found")

            asset_file = self._resolve_module_asset_path(module, requested_path)
            if asset_file is None:
                raise HTTPException(status_code=404, detail="module asset not found")

            media_type = mimetypes.guess_type(str(asset_file))[0] or "application/octet-stream"
            return FileResponse(asset_file, media_type=media_type)

        @self.app.post("/api/modules/users-login/install")
        def install_users_login_module() -> dict[str, str]:
            self.modules_dir.mkdir(exist_ok=True)

            if self.users_login_module_dir.exists():
                try:
                    next(self.users_login_module_dir.iterdir(), None)
                except Exception as exc:
                    raise HTTPException(
                        status_code=500,
                        detail=f"module exists but is not accessible: {exc}",
                    ) from exc
                return {
                    "status": "already_installed",
                    "path": str(self.users_login_module_dir.relative_to(self.base_dir)),
                }

            tmp_path = self.base_dir / ".tmp" / f"{self.users_login_module_name}-{uuid4().hex}"
            zip_file = tmp_path / f"{self.users_login_module_name}.zip"
            extract_dir = tmp_path / "extract"
            try:
                extract_dir.mkdir(parents=True, exist_ok=True)
                try:
                    self._download_users_login_archive(zip_file)
                except Exception as exc:
                    raise HTTPException(status_code=502, detail=f"download failed: {exc}") from exc

                try:
                    extracted_root = self._extract_archive_root(zip_file, extract_dir)
                    shutil.copytree(extracted_root, self.users_login_module_dir)
                except Exception as exc:
                    raise HTTPException(status_code=500, detail=f"install failed: {exc}") from exc
            finally:
                shutil.rmtree(tmp_path, ignore_errors=True)

            self.refresh_integrations()
            return {
                "status": "installed",
                "path": str(self.users_login_module_dir.relative_to(self.base_dir)),
            }

        @self.app.post("/api/modules/users-login/uninstall")
        def uninstall_users_login_module() -> dict[str, str]:
            if not self.users_login_module_dir.exists():
                return {"status": "not_installed", "path": f"MODULES/{self.users_login_module_name}"}

            try:
                shutil.rmtree(self.users_login_module_dir)
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"uninstall failed: {exc}") from exc

            self.mounted_module_slugs.discard(self.users_login_module_name)
            self.mounted_module_app_slugs.discard(self.users_login_module_name)
            self.refresh_integrations()
            return {"status": "uninstalled", "path": f"MODULES/{self.users_login_module_name}"}

    def refresh_integrations(self) -> list[ModuleRecord]:
        records = self._discover_modules()
        for record in records:
            self._mount_module_static(record)
            self._mount_module_app(record)
        return records

    def _download_users_login_archive(self, zip_file: Path) -> None:
        last_error = None
        for url in self.MODULE_USERS_LOGIN_REPO:
            try:
                with request.urlopen(url, timeout=30) as response:
                    if response.status >= 400:
                        raise RuntimeError(f"HTTP {response.status} for {url}")
                    zip_file.write_bytes(response.read())
                    return
            except Exception as exc:
                last_error = exc
        raise RuntimeError(f"all archive URLs failed: {last_error}")

    @staticmethod
    def _normalize_repo_sources(sources: tuple[str, ...]) -> tuple[str, ...]:
        normalized: list[str] = []
        for source in sources:
            candidate = source.strip()
            if not candidate:
                continue
            if candidate.startswith("https://github.com/") and candidate.endswith(".git"):
                repo_path = candidate[len("https://github.com/") : -len(".git")].strip("/")
                normalized.append(f"https://codeload.github.com/{repo_path}/zip/refs/heads/main")
                normalized.append(f"https://codeload.github.com/{repo_path}/zip/refs/heads/master")
            else:
                normalized.append(candidate)
        return tuple(normalized)

    @staticmethod
    def _extract_archive_root(zip_file: Path, extract_dir: Path) -> Path:
        with ZipFile(zip_file) as archive:
            archive.extractall(extract_dir)
        directories = [p for p in extract_dir.iterdir() if p.is_dir()]
        if len(directories) != 1:
            raise RuntimeError("unexpected archive structure")
        return directories[0]

    @staticmethod
    def _slugify(text: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
        return slug or "module"

    def _discover_modules(self) -> list[ModuleRecord]:
        if not self.modules_dir.exists():
            return []

        records: list[ModuleRecord] = []
        used_slugs: set[str] = set()
        for module_dir in sorted(self.modules_dir.iterdir(), key=lambda p: p.name.lower()):
            if not module_dir.is_dir():
                continue

            base_slug = self._slugify(module_dir.name)
            slug = base_slug
            suffix = 2
            while slug in used_slugs:
                slug = f"{base_slug}-{suffix}"
                suffix += 1
            used_slugs.add(slug)

            rel_path = str(module_dir.relative_to(self.base_dir)).replace("\\", "/")
            try:
                next(module_dir.iterdir(), None)
            except Exception as exc:
                records.append(
                    ModuleRecord(
                        name=module_dir.name,
                        slug=slug,
                        abs_path=module_dir,
                        rel_path=rel_path,
                        accessible=False,
                        error=str(exc),
                        web_entry=None,
                        has_run_app=False,
                    )
                )
                continue

            web_entry = None
            for candidate in self.MODULE_WEB_ENTRY_CANDIDATES:
                candidate_path = module_dir / candidate
                if candidate_path.exists() and candidate_path.is_file():
                    web_entry = candidate.replace("\\", "/")
                    break

            records.append(
                ModuleRecord(
                    name=module_dir.name,
                    slug=slug,
                    abs_path=module_dir,
                    rel_path=rel_path,
                    accessible=True,
                    error=None,
                    web_entry=web_entry,
                    has_run_app=(module_dir / "run.py").exists(),
                )
            )
        return records

    def _mount_module_static(self, record: ModuleRecord) -> None:
        if not record.accessible or record.slug in self.mounted_module_slugs:
            return
        self.app.mount(
            f"/modules/{record.slug}/files",
            StaticFiles(directory=str(record.abs_path), html=False),
            name=f"module-files-{record.slug}",
        )
        self.mounted_module_slugs.add(record.slug)

    def _load_module_asgi_app(self, record: ModuleRecord) -> Any | None:
        run_file = record.abs_path / "run.py"
        if not run_file.exists() or not run_file.is_file():
            return None

        module_name = f"codex_module_{record.slug.replace('-', '_')}_run"
        old_cwd = os.getcwd()
        try:
            os.chdir(record.abs_path)
            os.environ.setdefault("BITWARDEN_ENABLED", "false")
            os.environ.setdefault("SESSION_SIGNING_KEY", f"module-{record.slug}-session-key")
            spec = importlib.util.spec_from_file_location(module_name, str(run_file))
            if spec is None or spec.loader is None:
                return None
            loaded_module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(loaded_module)
            init_db = getattr(loaded_module, "initialize_database", None)
            if callable(init_db):
                init_db()
            return getattr(loaded_module, "app", None)
        except Exception:
            return None
        finally:
            os.chdir(old_cwd)

    def _mount_module_app(self, record: ModuleRecord) -> None:
        if not record.accessible or not record.has_run_app:
            return
        if record.slug in self.mounted_module_app_slugs:
            return

        module_app = self._load_module_asgi_app(record)
        if module_app is None:
            return

        wrapped_module_app = ModuleAppCwdWrapper(
            wrapped_app=module_app,
            module_cwd=record.abs_path,
            lock=self.module_cwd_lock,
        )
        self.app.mount(
            f"/modules/{record.slug}/app",
            wrapped_module_app,
            name=f"module-app-{record.slug}",
        )
        self.mounted_module_app_slugs.add(record.slug)

    def _serialize_module(self, record: ModuleRecord) -> dict[str, Any]:
        open_url = (
            f"/modules/{record.slug}/app/"
            if record.slug in self.mounted_module_app_slugs
            else (
                f"/modules/{record.slug}/open"
                if record.accessible and record.web_entry
                else None
            )
        )
        return {
            "name": record.name,
            "slug": record.slug,
            "path": record.rel_path,
            "accessible": record.accessible,
            "error": record.error,
            "web_entry": record.web_entry,
            "open_url": open_url,
            "has_backend_app": record.slug in self.mounted_module_app_slugs,
        }

    def _find_module_by_slug(self, module_slug: str) -> ModuleRecord | None:
        for record in self.refresh_integrations():
            if record.slug == module_slug:
                return record
        return None

    @staticmethod
    def _resolve_module_asset_path(module: ModuleRecord, requested_path: str) -> Path | None:
        normalized = requested_path.strip().lstrip("/").replace("\\", "/")
        if not normalized:
            return None

        primary = module.abs_path / normalized
        if primary.exists() and primary.is_file():
            return primary

        if normalized.startswith("assets/"):
            rest = normalized[len("assets/") :]
            for prefix in ("FRONTEND", "frontend"):
                candidate = module.abs_path / prefix / rest
                if candidate.exists() and candidate.is_file():
                    return candidate
        return None

    @staticmethod
    def _rewrite_module_js(js_code: str, module_slug: str) -> str:
        return js_code.replace(
            'window.location.href = payload.redirect_url || "/";',
            f'window.location.href = payload.redirect_url === "/" ? "/modules/{module_slug}/app/" : (payload.redirect_url || "/modules/{module_slug}/app/");',
        )

    @staticmethod
    def _rewrite_module_entry_html(html: str, module_slug: str) -> str:
        def replacer(match: re.Match[str]) -> str:
            left, path, right = match.group(1), match.group(2), match.group(3)
            return f"{left}/modules/{module_slug}/root/{path}{right}"

        pattern = re.compile(r'((?:src|href)\s*=\s*["\'])/(?!/)([^"\']*)(["\'])', re.IGNORECASE)
        return pattern.sub(replacer, html)

    def _sanitize_template_markup(self, html: str) -> str:
        replacements = {
            "{{ html_charset }}": self.text_encoding,
            "{{ csrf_token_value }}": "",
            "{{ auth_username_max_length }}": "64",
            "{{ auth_password_min_length }}": "6",
            "{{ auth_password_max_length }}": "128",
            "{{ error_message or \"\" }}": "",
        }
        for source, target in replacements.items():
            html = html.replace(source, target)
        html = re.sub(r"{%[^%]*%}", "", html)
        html = re.sub(r"{{[^}]*}}", "", html)
        return html

    @staticmethod
    def _resolve_active_module_slug(request: Request) -> str | None:
        cookie_slug = (request.cookies.get("active_module_slug") or "").strip()
        if cookie_slug:
            return cookie_slug
        referer = request.headers.get("referer") or ""
        match = re.search(r"/modules/([a-z0-9\-]+)/app/?", referer)
        if match:
            return match.group(1)
        return None


def register_users_login_connector(app: FastAPI, base_dir: Path, text_encoding: str) -> UsersDbConnector:
    return UsersDbConnector(app=app, base_dir=base_dir, text_encoding=text_encoding)

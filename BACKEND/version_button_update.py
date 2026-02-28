from __future__ import annotations

import sys
import argparse
import re
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
VERSION_FILE = BASE_DIR / "VERSION.md"
HTML_FILE = BASE_DIR / "FRONTEND" / "index.html"

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

VERSION_LINE_PATTERN = re.compile(r"^\s*(v\d+\.\d+\.\d+)\b")
HTML_VERSION_PATTERN = re.compile(
    r'(<span\s+class="version"\s*>)(v\d+\.\d+\.\d+)(</span>)'
)

from SETTINGS import PYTHON_DISABLE_BYTECODE_CACHE, VERSION_FILE_POLL_SECONDS

if PYTHON_DISABLE_BYTECODE_CACHE:
    sys.dont_write_bytecode = True

if VERSION_FILE_POLL_SECONDS <= 0:
    raise RuntimeError("VERSION_FILE_POLL_SECONDS must be greater than 0")


def read_latest_version(version_file: Path) -> str | None:
    """Return the last version-like line (vX.Y.Z) from VERSION.md."""
    if not version_file.exists():
        return None

    lines = version_file.read_text(encoding="utf-8").splitlines()
    for line in reversed(lines):
        match = VERSION_LINE_PATTERN.match(line)
        if match:
            return match.group(1)
    return None


def read_html_version(html_file: Path) -> str | None:
    """Read current version label from FRONTEND/index.html."""
    if not html_file.exists():
        return None

    content = html_file.read_text(encoding="utf-8")
    match = HTML_VERSION_PATTERN.search(content)
    if not match:
        return None
    return match.group(2)


def update_html_version(html_file: Path, new_version: str) -> bool:
    """Replace the first <span class="version">... value with new_version."""
    if not html_file.exists():
        return False

    content = html_file.read_text(encoding="utf-8")
    updated_content, replacements = HTML_VERSION_PATTERN.subn(
        rf"\1{new_version}\3",
        content,
        count=1,
    )

    if replacements == 0 or updated_content == content:
        return False

    html_file.write_text(updated_content, encoding="utf-8")
    return True


def sync_version() -> None:
    """Sync version in HTML with the latest version found in VERSION.md."""
    latest_version = read_latest_version(VERSION_FILE)
    if latest_version is None:
        return

    html_version = read_html_version(HTML_FILE)
    if html_version is None:
        return

    if latest_version == html_version:
        return

    update_html_version(HTML_FILE, latest_version)


def watch_version_file() -> None:
    """Poll VERSION.md mtime and run sync when the file changes."""
    last_mtime: float | None = (
        VERSION_FILE.stat().st_mtime if VERSION_FILE.exists() else None
    )
    sync_version()

    while True:
        current_mtime = VERSION_FILE.stat().st_mtime if VERSION_FILE.exists() else None
        if current_mtime != last_mtime:
            last_mtime = current_mtime
            sync_version()
        time.sleep(VERSION_FILE_POLL_SECONDS)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync version label in FRONTEND/index.html from VERSION.md."
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run sync once and exit (without file watching).",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.once:
        sync_version()
    else:
        watch_version_file()


if __name__ == "__main__":
    main()

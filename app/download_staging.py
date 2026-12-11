"""Identify temporary download directories owned by BeetList."""

import shutil
from pathlib import Path
from tempfile import mkdtemp


STAGING_MARKER = ".beetlist-staging"
STAGING_PREFIXES = ("attempt-", "ytptube-", "reviewed-fallback-")


def new_staging_directory(root: Path, prefix: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(prefix=prefix, dir=root))
    try:
        (directory / STAGING_MARKER).touch(exist_ok=False)
    except OSError:
        directory.rmdir()
        raise
    return directory


def clear_managed_staging(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for path in root.iterdir():
        if not path.name.startswith(STAGING_PREFIXES) or path.is_symlink() or not path.is_dir():
            continue
        marker = path / STAGING_MARKER
        if not marker.is_symlink() and marker.is_file():
            shutil.rmtree(path)

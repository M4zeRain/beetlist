import logging
import subprocess
import sys
from pathlib import Path

from library_artwork import reuse_library_cover
from runtime_paths import BEET_CMD, DOWNLOAD_DIR

LOG = logging.getLogger(__name__)
# Downloads always move into the library, also when the beets settings index files in place.
IMPORT = [*BEET_CMD, "import", "-A", "-s", "--move"]


def run_import(paths: list[str]) -> None:
    if sys.stdin is not None and sys.stdin.isatty():
        # Beets can ask what to do with a duplicate, and somebody is there to answer.
        subprocess.run([*IMPORT, *paths], check=True)
        return
    result = subprocess.run([*IMPORT, *paths], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding="utf-8", errors="replace")
    if result.returncode:
        LOG.error("Beets could not import the files (exit code %s).", result.returncode, extra={"details": result.stdout})
        raise subprocess.CalledProcessError(result.returncode, result.args)
    LOG.debug("Beets imported the files", extra={"details": result.stdout})


def import_downloads(files: list[Path] | None = None) -> None:
    if files is not None:
        if files:
            for path in files:
                reuse_library_cover(path)
            run_import([*map(str, files)])
        return

    if not DOWNLOAD_DIR.exists():
        return

    has_files = any(p.is_file() for p in DOWNLOAD_DIR.rglob("*"))
    if not has_files:
        LOG.debug("No downloaded files to import.")
        return

    run_import([str(DOWNLOAD_DIR)])

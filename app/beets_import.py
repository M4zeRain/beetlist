import subprocess
from pathlib import Path

from library_artwork import reuse_library_cover
from runtime_paths import BEET_CMD, DOWNLOAD_DIR

# Downloads always move into the library, also when the beets settings index files in place.
IMPORT = [*BEET_CMD, "import", "-A", "-s", "--move"]


def import_downloads(files: list[Path] | None = None) -> None:
    if files is not None:
        if files:
            for path in files:
                reuse_library_cover(path)
            subprocess.run([*IMPORT, *map(str, files)], check=True)
        return

    if not DOWNLOAD_DIR.exists():
        return

    has_files = any(p.is_file() for p in DOWNLOAD_DIR.rglob("*"))
    if not has_files:
        print("No downloaded files to import.")
        return

    subprocess.run([*IMPORT, str(DOWNLOAD_DIR)], check=True)

import subprocess
from pathlib import Path

from library_artwork import reuse_library_cover
from runtime_paths import BEET_CMD, DOWNLOAD_DIR


def import_downloads(files: list[Path] | None = None) -> None:
    if files is not None:
        if files:
            for path in files:
                reuse_library_cover(path)
            subprocess.run([*BEET_CMD, "import", "-A", "-s", *map(str, files)], check=True)
        return

    if not DOWNLOAD_DIR.exists():
        return

    has_files = any(p.is_file() for p in DOWNLOAD_DIR.rglob("*"))
    if not has_files:
        print("No downloaded files to import.")
        return

    cmd = BEET_CMD + ["import", "-A", "-s", str(DOWNLOAD_DIR)]
    subprocess.run(cmd, check=True)

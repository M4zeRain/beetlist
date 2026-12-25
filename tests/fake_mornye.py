"""A small stand-in for the Mornye package and its command, for tests."""

from pathlib import Path


OPTIONS = ("--service", "--quality", "--no-fallback", "--json", "--timeout")
MANAGER = """
import os


class ExtensionManager:
    def __init__(self, ext_dir=None, auto_install_downloads=True):
        pass

    def install_from_file(self, path, settings=None):
        with open(os.environ["MORNYE_FIXTURE_INSTALLED"], "a") as log:
            print(path.name, file=log)
"""


def write_package(site: Path, *, version: str = "2.3.0", schema: int | None = 1, manager: str = MANAGER) -> Path:
    """Write an importable package. Put the returned folder on PYTHONPATH."""
    (site / "mornye" / "core").mkdir(parents=True, exist_ok=True)
    (site / "mornye" / "__init__.py").write_text("")
    (site / "mornye" / "core" / "__init__.py").write_text("")
    (site / "mornye" / "core" / "report.py").write_text(
        "class RunReport:\n    pass\n" + ("" if schema is None else f"\n    SCHEMA_VERSION = {schema}\n"))
    (site / "mornye" / "extensions.py").write_text(manager)
    info = site / "mornye-1.dist-info"
    info.mkdir(exist_ok=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: mornye\nVersion: {version}\n")
    return site


def write_command(path: Path, *, options=OPTIONS, code: int = 0) -> Path:
    path.write_text(f"#!/usr/bin/env python3\nimport sys\nassert sys.argv[1:] == ['--help']\n"
                    f"print('usage: mornye [-h]\\n\\n  ' + '\\n  '.join({[f'{name} VALUE  Text' for name in options]!r}))\nsys.exit({code})\n")
    path.chmod(0o755)
    return path

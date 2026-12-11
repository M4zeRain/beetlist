import shutil

from runtime_paths import DOWNLOAD_DIR as RUN_DIR


def has_contents() -> bool:
    return RUN_DIR.exists() and any(RUN_DIR.iterdir())


def clear_run_dir() -> None:
    if not RUN_DIR.exists():
        return

    for child in RUN_DIR.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def prompt_and_clear() -> None:
    if not has_contents():
        print("Run folder is empty.")
        return

    print(f"Run folder contains files: {RUN_DIR}")
    answer = input("Clear it? [y/n]: ").strip().lower()
    if answer == "y":
        clear_run_dir()
        print("Run folder cleared.")
    else:
        print("Skipped.")


def main() -> None:
    prompt_and_clear()


if __name__ == "__main__":
    main()
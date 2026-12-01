
import os
import zipfile
from pathlib import Path

# Project root directory
ROOT = Path(__file__).resolve().parent

# Output ZIP
OUTPUT = ROOT.parent / f"{ROOT.name}_clean_source.zip"

# Folders to exclude
EXCLUDED_DIRS = {
    "node_modules",
    "__pycache__",
    ".git",
    ".venv",
    "venv",
    "env",
    "dist",
    "build",
    ".next",
    "coverage",
    ".pytest_cache",
    ".mypy_cache",
    ".idea",
    ".vscode",
    "site-packages",
}

# Exact filenames to exclude
EXCLUDED_FILES = {
    ".env",
    ".env.local",
    ".env.development",
    ".env.production",
    ".env.test",
    ".DS_Store",
    "Thumbs.db",
}

# Extensions to exclude
EXCLUDED_EXTENSIONS = {
    ".pyc", ".pyo", ".log",
    ".pem", ".key", ".p12",
    ".pfx", ".sqlite", ".db",
}

# Sensitive filename patterns
SENSITIVE_NAMES = {
    "id_rsa",
    "id_ed25519",
    "credentials.json",
    "service-account.json",
}

def should_exclude(path):
    parts = set(path.parts)
    name = path.name.lower()

    if parts & EXCLUDED_DIRS:
        return True

    if name in EXCLUDED_FILES:
        return True

    if path.suffix.lower() in EXCLUDED_EXTENSIONS:
        return True

    if name in SENSITIVE_NAMES:
        return True

    if name.startswith(".env."):
        return True

    return False


def create_zip():
    added = 0
    skipped = 0

    with zipfile.ZipFile(
        OUTPUT, "w", zipfile.ZIP_DEFLATED
    ) as archive:

        for current, dirs, files in os.walk(ROOT):

            current_path = Path(current)

            # Remove excluded directories
            dirs[:] = [
                d for d in dirs
                if not should_exclude(
                    current_path / d
                )
            ]

            for filename in files:
                file_path = current_path / filename
                relative = file_path.relative_to(ROOT)

                if should_exclude(relative):
                    skipped += 1
                    continue

                # Never include the export script itself
                if file_path.name == "export_source.py":
                    continue

                archive.write(
                    file_path,
                    relative.as_posix()
                )
                added += 1

    print("Source export completed!")
    print(f"Included files: {added}")
    print(f"Excluded files: {skipped}")
    print(f"ZIP location: {OUTPUT}")


if __name__ == "__main__":
    create_zip()

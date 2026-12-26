"""Shared paths, the data contract (pictures.json, cases.json, files.json) and safe file writes."""

import hashlib
import json
import os
from pathlib import Path

KIT_DIR = Path(__file__).resolve().parent
GROUPS = ["remove", "add", "replace", "expand-side", "expand-all"]


class KitError(Exception):
    """A problem to show to the user as a plain message."""


def repo_root():
    for folder in [KIT_DIR, *KIT_DIR.parents]:
        if (folder / ".git").exists():
            return folder
    return KIT_DIR


def data_dir(text):
    """The data folder, refused when it is inside the repository (or the kit)."""
    path = Path(text).expanduser().resolve()
    root = repo_root().resolve()
    if path == root or root in path.parents:
        raise KitError(f"The data folder must be outside the repository ({root}). Pick another --data folder.")
    path.mkdir(parents=True, exist_ok=True)
    return path


def inside(base, relative):
    """base / relative, refused when it would leave base."""
    text = str(relative).replace("\\", "/")
    parts = text.split("/")
    if not text or text.startswith("/") or ".." in parts or (parts[0].endswith(":")):
        raise KitError(f"Unsafe path in a data file: {relative!r}")
    return Path(base).joinpath(*parts)


def read_json(path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as error:
        raise KitError(f"Cannot read {path}: {error}") from error


def write_text(path, text):
    """Write a file in one step, so an interrupted run never leaves half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def write_json(path, value):
    write_text(path, json.dumps(value, indent=1, ensure_ascii=False) + "\n")


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_list(data, name, key):
    """Entries of the kit's <name>.json plus those of <data>/<name>.json (your own photos)."""
    entries = {}
    for folder in (KIT_DIR, Path(data)):
        content = read_json(folder / f"{name}.json")
        for entry in (content or {}).get(key, []):
            entries[str(entry["id"])] = entry
    return entries


def load_pictures(data):
    return load_list(data, "pictures", "pictures")


def load_cases(data):
    cases = load_list(data, "cases", "cases")
    for case_id, case in cases.items():
        # Case ids become folder names.
        if not case_id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_." for c in case_id) \
                or case_id.startswith("."):
            raise KitError(f"Case id {case_id!r} may only use letters, digits, '-', '_' and '.'.")
        if case.get("group") not in GROUPS:
            raise KitError(f"Case {case_id}: unknown group {case.get('group')!r}.")
    return cases


def load_files():
    return read_json(KIT_DIR / "files.json")["files"]


def files_by_id():
    return {entry["id"]: entry for entry in load_files()}


def lora_names():
    """{files.json id: file name} of the LoRAs."""
    return {entry["id"]: Path(entry["path"]).name for entry in load_files() if entry["id"].startswith("lora")}

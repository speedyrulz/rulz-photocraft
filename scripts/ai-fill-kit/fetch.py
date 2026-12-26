"""Downloads (resumable, checked) and safe unpacking of the engine."""

import os
import shutil
import stat
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from common import KitError, inside, load_cases, load_files, load_pictures, sha256_file, write_json, read_json

# Estimates for what files.json does not record.
ENGINE_ZIPS_BYTES = 1_000_000_000
ENGINE_UNPACKED_BYTES = 2_500_000_000


def plan(data, pictures_only, extra):
    """Everything fetch would have on disk, as a list of dicts."""
    items = []
    pictures = load_pictures(data)
    used = {case["picture"] for case in load_cases(data).values()} or set(pictures)
    for picture_id in sorted(used):
        picture = pictures.get(picture_id)
        if not picture:
            raise KitError(f"A case uses picture {picture_id!r}, which pictures.json does not list.")
        if picture.get("url"):
            items.append({"what": f"photo {picture_id} by {picture.get('author', '?')}", "url": picture["url"],
                          "path": picture["path"], "size": None, "sha256": picture.get("sha256"),
                          "licence": picture.get("licence", "?"), "picture": True})
    if not pictures_only:
        for entry in load_files():
            if entry["set"] == "core" or (extra and entry["set"] == "extra"):
                items.append(dict(entry, picture=False))
    return items


def human(size):
    return f"{size / 1e9:.2f} GB" if size >= 1e8 else f"{size / 1e6:.1f} MB"


def fetch(data, pictures_only, extra, accept_licence, out=print):
    items = plan(data, pictures_only, extra)
    needed = 0
    out("Files:")
    for item in items:
        target = inside(data, item["path"])
        part = target.with_name(target.name + ".part")
        have = target.exists()
        if not have and item["size"]:
            needed += item["size"] - (part.stat().st_size if part.exists() else 0)
        size = human(item["size"]) if item["size"] else "size not recorded"
        out(f"  {'have ' if have else 'get  '} {item['what']}: {size}, licence: {item['licence']}")
        out(f"        {item['url']}")
    engine_missing = not pictures_only and any(
        i["id"].startswith("engine") and not inside(data, i["path"]).exists() for i in items if not i["picture"])
    if engine_missing:
        needed += ENGINE_ZIPS_BYTES
    if not pictures_only and find_server(data) is None:
        needed += ENGINE_UNPACKED_BYTES
    free = shutil.disk_usage(data).free
    out(f"Free disk needed: about {human(needed)} (engine zips and unpacked engine are estimates). "
        f"Free now: {human(free)}.")
    if not pictures_only:
        out("Licence: the Qwen weights (model, VAE, LoRAs) are for \"research or evaluation only\".")
        if not accept_licence:
            out("Nothing was downloaded. Read the Qwen Research License, then run again with "
                "--accept-qwen-licence, or use --pictures-only for the photos alone.")
            return 2
    if needed > free:
        raise KitError("Not enough free disk space.")
    for item in items:
        download(item["url"], inside(data, item["path"]), item["size"], item["sha256"], out)
    if not pictures_only:
        unpack_engine(data, [i for i in items if not i["picture"] and i["id"].startswith("engine")], out)
    out("Done.")
    return 0


def download(url, target, size, sha256, out=print):
    """Download into target.part, resuming with a Range request; rename only when the checks pass."""
    target = Path(target)
    if target.exists():
        if sha256 and sha256_file(target) != sha256:
            raise KitError(f"{target} does not match its expected SHA-256. Delete or move it, then fetch again.")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    offset = part.stat().st_size if part.exists() else 0
    if size and offset > size:
        part.unlink()
        offset = 0
    if not (size and offset == size):
        headers = {"User-Agent": "ai-fill-kit"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        out(f"downloading {target.name}" + (f" from byte {offset}" if offset else ""))
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
                if response.status == 206:
                    if not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
                        raise KitError(f"{target.name}: the server resumed at the wrong place. Run fetch again.")
                    mode = "ab"
                else:
                    mode, offset = "wb", 0
                length = response.headers.get("Content-Length")
                expected = offset + int(length) if length else None
                done, shown = offset, offset
                with open(part, mode) as handle:
                    while block := response.read(1 << 20):
                        handle.write(block)
                        done += len(block)
                        if done - shown >= 500_000_000:
                            shown = done
                            out(f"  {human(done)}" + (f" of {human(size)}" if size else ""))
            if (expected and done < expected) or (size and done < size):
                raise KitError(f"{target.name}: the download stopped early. Run fetch again to resume.")
        except urllib.error.HTTPError as error:
            # 416: the .part already holds everything (size not recorded); the hash below decides.
            if not (error.code == 416 and offset):
                raise KitError(f"{target.name}: the server answered {error.code}. Run fetch again.") from error
        except (urllib.error.URLError, OSError, ConnectionError) as error:
            raise KitError(f"{target.name}: download failed ({error}). Run fetch again to resume.") from error
    actual = part.stat().st_size
    if size and actual != size or sha256 and sha256_file(part) != sha256:
        part.unlink()
        raise KitError(f"{target.name}: size or SHA-256 is wrong; the partial file was deleted. Run fetch again.")
    os.replace(part, target)


def safe_extract(archive, folder):
    """Unzip, refusing members that would land outside folder."""
    folder = Path(folder).resolve()
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        for member in members:
            name = member.filename.replace("\\", "/")
            parts = name.split("/")
            if name.startswith("/") or ".." in parts or any(":" in p for p in parts) \
                    or stat.S_ISLNK(member.external_attr >> 16):
                raise KitError(f"{Path(archive).name} holds an unsafe path: {member.filename!r}. Nothing unpacked.")
        for member in members:
            target = folder.joinpath(*[p for p in member.filename.replace("\\", "/").split("/") if p not in ("", ".")])
            if member.filename.endswith(("/", "\\")):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(member) as source, open(target, "wb") as sink:
                shutil.copyfileobj(source, sink)


def find_server(data):
    engine = Path(data) / "engine"
    for name in ("sd-server.exe", "sd-server"):
        found = sorted(p for p in engine.rglob(name) if p.is_file())
        if found:
            return found[0]
    return None


def unpack_engine(data, items, out=print):
    engine = Path(data) / "engine"
    marker = engine / "unpacked.json"
    wanted = sorted(i["sha256"] for i in items)
    if read_json(marker) == wanted and find_server(data):
        return
    out("unpacking the engine")
    for item in items:
        safe_extract(inside(data, item["path"]), engine)
    server = find_server(data)
    if not server:
        raise KitError("The engine zips hold no sd-server.")
    server.chmod(server.stat().st_mode | 0o755)
    # The CUDA DLLs must sit next to sd-server.exe.
    for dll in list(engine.rglob("*.dll")):
        beside = server.parent / dll.name
        if not beside.exists():
            shutil.copy2(dll, beside)
    write_json(marker, wanted)

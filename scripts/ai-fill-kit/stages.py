"""prepare and the GPU stages: what to run, running it, and recording every result."""

import base64
import hashlib
import io
import json
import statistics
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

import numpy as np
from PIL import Image, ImageDraw

import engine as engines
import imaging
import strategies
from common import (GROUPS, KitError, files_by_id, inside, load_cases, load_pictures, lora_names, read_json,
                    sha256_file, write_json)

SEEDS = [1000, 1001, 1002]


def load_picture(data, pictures, case):
    entry = pictures.get(case["picture"])
    if not entry:
        raise KitError(f"Case {case['id']}: picture {case['picture']!r} is not in pictures.json.")
    path = inside(data, entry["path"])
    if not path.exists():
        raise KitError(f"Case {case['id']}: {path} is missing. Run fetch (or --pictures-only).")
    return np.array(imaging.load_image(path))


def default_strategies(data, group):
    """The screen set; outline-lora only when its extra LoRA has been downloaded."""
    names = list(strategies.STRATEGIES[group])
    if "outline-lora" in names and not inside(data, files_by_id()["lora-remove"]["path"]).exists():
        names.remove("outline-lora")
    return names


def result_id(case_id, strategy, megapixels, seed, vae="vae", label=""):
    return (f"{case_id}__{strategy}__{megapixels:g}mp__s{seed}" + ("" if vae == "vae" else "__texfix")
            + (f"__label-{label}" if label else ""))


def make_tasks(data, stage, chosen=None, only=(), seeds=None, label=""):
    """The (case, strategy, megapixels, seed, vae, label) combinations of a stage.
    chosen: {group: [strategy, ...]}."""
    cases = load_cases(data)
    chosen = chosen or {}
    for group, names in chosen.items():
        if group not in GROUPS:
            raise KitError(f"Unknown group {group!r}. Groups: {', '.join(GROUPS)}.")
        for name in names:
            strategies.check_strategy(group, name)
    if stage in ("confirm", "sizes") and not chosen:
        raise KitError(f"{stage} needs --strategy group=name for each group to run, e.g. --strategy remove=outline")
    by_group = {g: [c for c in cases.values() if c["group"] == g] for g in GROUPS}
    tasks = []
    for group, members in by_group.items():
        if not members:
            continue
        names = chosen.get(group) or default_strategies(data, group)[:1]
        if stage == "smoke":
            tasks += [(members[0], names[0], 1.0, SEEDS[0], "vae")]
        elif stage == "screen":
            tasks += [(c, s, 1.0, SEEDS[0], "vae") for c in members for s in default_strategies(data, group)]
        elif stage == "confirm" and group in chosen:
            tasks += [(c, s, 1.0, seed, "vae") for s in names for c in members for seed in SEEDS[:seeds or 3]]
        elif stage == "sizes" and group in chosen:
            tasks += [(c, s, mp, seed, "vae") for s in names for c in members[:2] for mp in (1.5, 2.0)
                      for seed in SEEDS[:seeds or 1]]
        elif stage == "vae":
            tasks += [(members[0], s, 1.0, SEEDS[0], vae) for s in names for vae in ("vae", "vae-texture-fix")]
    if only:
        tasks = [t for t in tasks if any(o in result_id(t[0]["id"], *t[1:]) for o in only)]
    # One engine start per VAE.
    return [(*t, label) for t in sorted(tasks, key=lambda t: t[4] != "vae")]


def results(data):
    found = {}
    for path in sorted(Path(data, "runs").glob("*/result.json")):
        record = read_json(path)
        found[record["id"]] = record
    return found


class Current:
    """The fingerprint each result would have if it were made now, to find out-of-date ones."""

    def __init__(self, data):
        self.data = Path(data)
        self.cases, self.pictures, self.known = load_cases(data), load_pictures(data), {}

    def inputs(self, case_id, strategy, megapixels, vae):
        key = (case_id, strategy, megapixels, vae)
        if key not in self.known:
            if case_id not in self.cases:
                raise KitError(f"case {case_id} no longer exists")
            case = self.cases[case_id]
            self.known[key] = strategies.fingerprint(
                strategies.build(case, load_picture(self.data, self.pictures, case), strategy, megapixels), vae)
        return self.known[key]


def run_settings(options):
    """How the engine is started, as far as it can change a result, its speed or its memory use."""
    def without_folder(text):
        name, separator, value = text.partition("=")
        value = value if separator else name
        value = PureWindowsPath(value).name if PureWindowsPath(value).anchor else value
        return f"{name}={value}" if separator else value

    exe = options.get("exe")
    if exe and not Path(exe).is_file():
        raise KitError(f"There is no engine at {exe}.")
    return {"memory": options.get("memory", "default"), "vram_limit_gb": options.get("vram_limit"),
            "engine_args": [without_folder(a) for a in options.get("engine_args", ())],
            "engine": f"other, sha256 {sha256_file(exe)[:12]}" if exe else "pinned"}


def pending(data, tasks, settings, retry_failed=False, redo_changed=False, limit=None):
    """The tasks without a finished result. Stops when a stored result was made with other settings."""
    done, current = results(data), Current(data)
    todo, changed = [], []
    for task in tasks:
        name = result_id(task[0]["id"], *task[1:])
        record = done.get(name)
        if record is None:
            todo.append(task)
        elif (record.get("settings"), record.get("inputs")) != \
                (settings, current.inputs(task[0]["id"], task[1], task[2], task[4])):
            changed.append(name)
            todo.append(task)
        elif retry_failed and record["status"] != "ok":
            todo.append(task)
    if changed and not redo_changed:
        raise KitError(f"{len(changed)} stored results were made with other settings, pictures, prompts or files, "
                       f"for example {changed[0]}. Add --label NAME to keep them and store this run beside them, "
                       "or --redo-changed to replace them.")
    return todo[:limit] if limit is not None else todo


def estimate_seconds(data, todo):
    """From this data folder's earlier times only; None when a size has never been measured."""
    seen = {}
    for record in results(data).values():
        if record.get("seconds") and record["status"] != "failed":
            seen.setdefault(record["megapixels"], []).append(record["seconds"])
    total = 0.0
    for task in todo:
        if task[2] not in seen:
            return None
        total += statistics.median(seen[task[2]])
    return total


def describe_run(data, todo, out=print):
    cards = engines.gpu_info()
    if cards:
        for name, total, _, free in cards:
            out(f"GPU: {name}, {free} MiB of VRAM free of {total} MiB")
    else:
        out("GPU: nvidia-smi gave no answer (no NVIDIA card or driver found)")
    out(f"Generations to run: {len(todo)}")
    seconds = estimate_seconds(data, todo)
    if seconds is None:
        sizes = sorted({t[2] for t in todo})
        measured = bool(results(data))
        out("Estimated time: " + (f"unknown until a {'/'.join(f'{s:g}' for s in sizes)} MP result exists"
                                  if measured else "unknown until smoke has run"))
    else:
        out(f"Estimated time: about {seconds / 60:.0f} minutes, plus loading the model")


def run_stage(data, todo, options, out=print):
    """Run the tasks, one engine per VAE. Returns how many ended as ok, failed, invalid or skipped.
    options: exe, memory, vram_limit, engine_args, timeout, note."""
    data = Path(data)
    pictures = load_pictures(data)
    files = files_by_id()
    settings = run_settings(options)
    counts = {"ok": 0, "failed": 0, "invalid": 0, "skipped": 0}
    server = None
    crashes = 0
    try:
        for number, (case, strategy, megapixels, seed, vae, label) in enumerate(todo, 1):
            name = result_id(case["id"], strategy, megapixels, seed, vae, label)
            out(f"[{number}/{len(todo)}] {name}")
            try:
                job = strategies.build(case, load_picture(data, pictures, case), strategy, megapixels)
                if job.lora and not inside(data, files[job.lora[0]]["path"]).exists():
                    raise KitError(f"{files[job.lora[0]]['path']} is missing; run fetch"
                                   + (" --extra" if files[job.lora[0]]["set"] == "extra" else "") + ".")
            except KitError as error:
                out(f"  skipped: {error}")  # Nothing was generated, so nothing is recorded.
                counts["skipped"] += 1
                continue
            if server is not None and (server.vae != vae or not server.alive()):
                server.stop()
                server = None
            if server is None:
                server = engines.Engine(data, options.get("exe"), vae, options.get("memory", "default"),
                                        options.get("engine_args", ()), vram_limit=options.get("vram_limit"))
            record = new_record(server, job, name, seed, megapixels, label, settings, options.get("note"))
            if server.process is None:
                out("  starting the engine")
                try:
                    server.start()
                except engines.EngineError as error:
                    record.update(error=str(error), failure=error.kind)
                    record["allocation_failure"] = bool(engines.ALLOCATION_FAILED.search(server.log_since(0)))
                    log_failure(data, record)
                    counts["failed"] += 1
                    raise
            run_one(data, server, job, record, options.get("timeout", 900))
            counts[record["status"]] += 1
            out(f"  {record['status']}" + (f": {record['error']}" if record["error"] else
                                          f" in {record['seconds']:.1f} s"))
            crashes = 0 if server.alive() else crashes + 1
            if crashes >= 2:
                raise KitError(f"The engine stopped twice in a row. See {server.log_path}. "
                               "If it ran out of memory, try --memory offload.")
    finally:
        if server is not None:
            server.stop()
        missed = len(todo) - sum(counts.values())
        out(f"Summary: {counts['ok']} done, {counts['failed']} failed, {counts['invalid']} invalid, "
            f"{counts['skipped']} skipped" + (f", {missed} not reached" if missed else ""))
    return counts


def new_record(server, job, name, seed, megapixels, label, settings, note):
    case = job.case
    return {
        "id": name, "run": uuid.uuid4().hex, "case": case["id"], "group": job.group, "strategy": job.strategy,
        "megapixels": megapixels, "seed": seed, "vae": server.vae, "label": label, "status": "failed", "error": None,
        # failure: an EngineError kind, or "kit" for a problem outside the engine.
        "failure": None, "allocation_failure": False,
        "settings": settings, "inputs": strategies.fingerprint(job, server.vae),
        "asked": {"prompt": case.get("prompt", ""), "scene": case.get("scene", ""), "extend": case.get("extend", {})},
        "prompt": job.prompt, "request": strategies.request_body(job, seed), "window": job.window._asdict(),
        "launch_flags": None, "engine_revision": files_by_id()["engine"]["revision"],
        "file_sha256": strategies.used_files(job, server.vae),
        "note": note or "", "first_after_start": server.jobs_done == 0,
        "when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seconds": None, "engine_seconds": None, "memory": None, "lora_log": None, "measures": None, "paste": None,
    }


def log_failure(data, record):
    """failures.jsonl keeps every failure, so a later success does not hide it."""
    with open(data / "failures.jsonl", "a", encoding="utf-8") as log:
        log.write(json.dumps({k: record[k] for k in (
            "id", "run", "case", "group", "strategy", "megapixels", "vae", "label", "settings", "inputs", "status",
            "error", "failure", "allocation_failure", "memory", "when")}) + "\n")


def run_one(data, server, job, record, timeout):
    """One generation, recorded whether it works or not."""
    record["launch_flags"] = server.flags
    folder = data / "runs" / record["id"]
    folder.mkdir(parents=True, exist_ok=True)
    offset = server.log_size()
    server.jobs_done += 1
    try:
        with engines.MemoryMonitor(server.process.pid, server.cards_before) as monitor:
            record["memory"] = monitor.peaks  # Filled in when the block ends, also after a failure.
            started = time.monotonic()
            reply = server.generate(strategies.with_images(record["request"], job), timeout)
            record["seconds"] = round(time.monotonic() - started, 2)
        if reply.get("started") and reply.get("completed"):
            record["engine_seconds"] = (reply["completed"] - reply["started"]) / 1000
        try:
            encoded = reply["result"]["images"][0]["b64_json"]
            raw = Image.open(io.BytesIO(base64.b64decode(encoded)))
            raw.load()
        except (KeyError, IndexError, TypeError, ValueError, OSError) as error:
            raise engines.EngineError(f"The engine's answer holds no readable picture ({error}).",
                                      "failed") from error
        time.sleep(0.2)  # Let the last log lines land.
        found = engines.parse_lora_log(server.log_since(offset))
        record["lora_log"] = found
        problem = engines.lora_problem(found, lora_names()[job.lora[0]] if job.lora else None)
        save_images(data, folder, job, record, raw)
        record["status"], record["error"] = ("invalid", problem) if problem else ("ok", None)
    except (KitError, OSError, ValueError, MemoryError) as error:
        record["error"] = str(error) or type(error).__name__
        record["failure"] = getattr(error, "kind", "failed" if isinstance(error, MemoryError) else "kit")
    record["allocation_failure"] = bool(engines.ALLOCATION_FAILED.search(
        f"{record['error']}\n{server.log_since(offset)}"))
    if record["status"] != "ok":
        log_failure(data, record)
    write_json(folder / "result.json", record)


def save_images(data, folder, job, record, raw):
    result = imaging.fit_result(raw, job.window)
    raw.convert("RGB").save(folder / "raw.png")
    final, record["paste"] = strategies.paste_back(job, result)
    record["measures"] = imaging.measures(job.clean, result, job.out_mask, job.ring)
    Image.fromarray(final).save(folder / "final.png", compress_level=3)
    digest = hashlib.sha256(job.picture.tobytes()).hexdigest()[:12]
    record["original"] = f"{job.case['id']}-{digest}.png"  # The case may get another picture later.
    original = data / "originals" / record["original"]
    original.parent.mkdir(exist_ok=True)
    Image.fromarray(job.picture).save(original, compress_level=3)
    size = (final.shape[1], final.shape[0])
    record["crops"] = []
    for side, box in imaging.seam_crops(size, job.mask, job.canvas):
        Image.fromarray(final).crop(box).save(folder / f"crop-{side}.png")
        record["crops"].append(f"crop-{side}.png")


def prepare(data, tasks, out=print):
    """Write what each task would send, without a GPU. Returns the folders."""
    data = Path(data)
    pictures = load_pictures(data)
    made = []
    for case, strategy, megapixels in tasks:
        try:
            job = strategies.build(case, load_picture(data, pictures, case), strategy, megapixels)
        except KitError as error:
            out(f"skipped: {error}")
            continue
        folder = data / "prepared" / f"{case['id']}__{strategy}__{megapixels:g}mp"
        folder.mkdir(parents=True, exist_ok=True)
        for key, value in job.images.items():
            for index, array in enumerate(value if key == "ref_images" else [value], 1):
                Image.fromarray(array).save(folder / (f"ref-{index}.png" if key == "ref_images" else f"{key}.png"))
        write_json(folder / "request.json", {"request": strategies.request_body(job, SEEDS[0]),
                                            "window": job.window._asdict()})
        out(f"{folder}  ({job.window.out_w} x {job.window.out_h})")
        made.append(folder)
    return made


def contact_sheet(data, folders, out=print):
    """One row of thumbnails per prepared folder, with its name."""
    if not folders:
        return
    tile, label = 256, 16
    rows = []
    for folder in folders:
        paths = sorted(folder.glob("*.png"), reverse=True)  # ref-2, ref-1 / mask_image, init_image
        rows.append((folder.name, sorted(paths, key=lambda p: (p.name == "mask_image.png", p.name))))
    columns = 4
    cell = (tile * 2, tile + label)
    sheet = Image.new("RGB", (cell[0] * columns, cell[1] * ((len(rows) + columns - 1) // columns)), (40, 40, 40))
    draw = ImageDraw.Draw(sheet)
    for index, (name, paths) in enumerate(rows):
        x, y = index % columns * cell[0], index // columns * cell[1]
        draw.text((x + 4, y + 2), name[:80], fill=(255, 255, 255))
        for slot, path in enumerate(paths[:2]):
            thumb = Image.open(path).convert("RGB")
            thumb.thumbnail((tile - 4, tile - 4))
            sheet.paste(thumb, (x + slot * tile + 2, y + label))
    target = Path(data) / "prepared" / "contact-sheet.png"
    sheet.save(target)
    out(f"contact sheet: {target}")

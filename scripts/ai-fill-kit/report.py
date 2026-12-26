"""report.md. Anything not measured or not judged says so; it never counts as a pass."""

import json
import statistics
from pathlib import Path

from common import GROUPS, KitError, load_cases, read_json, write_text
from stages import Current, results

SPEED_LIMIT = 60.0
# Windows keeps a little shared memory for any GPU program; more than this counts as spilling.
SHARED_LIMIT_MIB = 512
SMALL_CARD_MIB = 12800  # "12 GB" cards report about 12282 MiB.
# Windows and the driver keep part of a 12 GB card for themselves, so less than 12288 is usable.
SMALL_CARD_USABLE_MIB = 11776


def verdict_for_seeds(records, scores, expand):
    """(state, usable, judged, spoiled) for one picture's results at seeds of one strategy.
    state: pass, fail, screening, not judged, not measured."""
    usable = unusable = invalid = waiting = 0
    for record in records:
        score = scores.get(record["id"])
        if record["status"] == "failed":
            unusable += 1
        elif record["status"] == "invalid":
            invalid += 1
        elif not score or score.get("run") != record["run"] or score.get("usable") is None \
                or (expand and score.get("seam") is None):
            waiting += 1
        elif score["usable"] and not (expand and score["seam"]):
            usable += 1
        else:
            unusable += 1
    judged = usable + unusable
    if usable >= 2:
        state = "pass"
    elif unusable >= 2:
        state = "fail"
    elif judged == 1 and len(records) == 1:
        state = "screening"
    elif not records:
        state = "not measured"
    elif waiting or invalid or len(records) < 3:
        state = "not judged"
    else:
        state = "fail"
    return state, usable, judged, invalid


def group_verdict(states, total):
    """states: one per picture run; total: pictures in the group."""
    if not states or total == 0:
        return "not measured"
    passed, failed = states.count("pass"), states.count("fail")
    if passed >= 0.75 * total:
        return "pass"
    if failed > 0.25 * total:
        return "fail"
    if all(s == "screening" for s in states):
        return "screening only"
    if any(s == "screening" for s in states):
        return "not judged (partly screening only)"
    return "not judged" if len(states) == total else "not judged (not all pictures run)"


def not_generated(run):
    """A failure that says nothing about the engine: a refused request, or trouble outside it."""
    return run["failure"] in ("refused", "kit") and not run["allocation_failure"]


def engine_failures(runs):
    return [r for r in runs if r["status"] == "failed" and not not_generated(r)]


def speed_line(records, runs):
    """records: the stored results of a row; runs: those and its earlier failed attempts."""
    later = [r["seconds"] for r in records if r["seconds"] and not r["first_after_start"]]
    first = [r["seconds"] for r in records if r["seconds"] and r["first_after_start"]]
    firsts = f"first run after start {max(first):.1f} s" if first else "first run after start not measured"
    times = (f"model loaded, median {statistics.median(later):.1f} s, slowest {max(later):.1f} s "
             f"over {len(later)} runs; {firsts}") if later else firsts
    broken = engine_failures(runs)
    timeouts = sum(1 for r in broken if r["failure"] == "timeout")
    if timeouts:
        return f"fail ({timeouts} runs timed out): {times}"
    if later and max(later) > SPEED_LIMIT:
        return f"fail: {times}"
    if broken:
        return f"not shown ({len(broken)} runs failed during generation): {times}"
    return f"pass: {times}" if later else f"not measured ({firsts})"


def peak(runs, key):
    values = [r["memory"][key] for r in runs if r["memory"] and r["memory"].get(key) is not None]
    return max(values) if values else None


def memory_lines(runs):
    """The memory line and the 12 GB line. runs: the stored results and the earlier failed attempts."""
    dedicated, shared = peak(runs, "process_dedicated_mib"), peak(runs, "process_shared_mib")
    used, ram = peak(runs, "gpu_used_mib"), peak(runs, "process_ram_mib")
    cards = sorted({(r["memory"]["card"], r["memory"]["gpu_total_mib"]) for r in runs
                    if r["memory"] and r["memory"]["card"]})
    total = max((size for _, size in cards), default=None)
    broken = engine_failures(runs)
    full = sum(1 for r in broken if r["allocation_failure"])
    finished = [r for r in runs if r["status"] != "failed"]
    unmeasured = sum(1 for r in finished if not r["memory"] or any(
        r["memory"][key] is None for key in ("process_dedicated_mib", "process_shared_mib", "card")))
    if full:
        verdict = f"fail (out of memory in {full} runs)"
    elif shared is not None and shared > SHARED_LIMIT_MIB:
        verdict = "fail (spills into shared memory)"
    elif broken:
        kinds = ", ".join(sorted({r["failure"] for r in broken}))
        verdict = f"not shown ({len(broken)} runs failed in a way that can be a lack of memory: {kinds})"
    elif not finished:
        verdict = "not measured"
    elif unmeasured:
        verdict = f"not measured (numbers or the card used are missing for {unmeasured} of {len(finished)} runs)"
    elif len(cards) > 1:
        verdict = "not shown (the runs used different cards)"
    else:
        verdict = "pass, for this card only"
    show = lambda v: "not measured" if v is None else f"{v} MiB"
    names = " and ".join(f"{name} ({size} MiB)" for name, size in cards) or "card not known"
    line = (f"{verdict}: {names}, peak dedicated {show(dedicated)}, shared {show(shared)}, whole card {show(used)}, "
            f"engine RAM {show(ram)}")
    recovered = sum(1 for r in finished if r["allocation_failure"])
    if recovered:
        line += f"; in {recovered} runs the engine ran short of memory and recovered by itself (see its log)"

    limit = runs[0]["settings"]["vram_limit_gb"]
    if not verdict.startswith("pass"):
        small = "not shown (no memory pass)"
    elif total <= SMALL_CARD_MIB:
        small = "yes (measured on such a card)"
    elif not limit or limit > 12:
        small = f"not shown (measured on a {total} MiB card without a --vram-limit of 12 or less)"
    elif used > SMALL_CARD_USABLE_MIB:
        small = f"not shown (the whole card reached {used} MiB; at most {SMALL_CARD_USABLE_MIB} would fit)"
    else:
        small = f"yes (approximated on a larger card with --vram-limit {limit:g}; the whole card stayed at {used} MiB)"
    return line, small


def measure_line(records):
    parts = []
    for key, label in (("kept_mean_abs_diff", "kept-area difference"), ("grey_share", "grey left"),
                       ("red_share", "red left")):
        values = [r["measures"][key] for r in records if r["measures"] and r["measures"].get(key) is not None]
        if values:
            parts.append(f"{label} mean {statistics.fmean(values):.3f}, worst {max(values):.3f}")
    shifts = [max(map(abs, r["measures"]["shift_px"])) for r in records
              if r["measures"] and r["measures"].get("shift_px") is not None]
    parts.append(f"largest shift {max(shifts)} px" if shifts else "shift not measured")
    return "; ".join(parts) if records else "not measured"


def lora_line(records):
    counts = {}
    for record in records:
        for name, entry in (record.get("lora_log") or {}).items():
            for x, y in entry["applied"]:
                counts[f"{name} {x}/{y}"] = counts.get(f"{name} {x}/{y}", 0) + 1
    return ", ".join(f"{k} ({v} lines)" for k, v in sorted(counts.items()))


def row_key(run):
    """Results made with different settings never share a row."""
    return run["label"], run["megapixels"], run["vae"], run["strategy"], json.dumps(run["settings"], sort_keys=True)


def row_title(key):
    label, megapixels, vae, strategy, settings = key
    settings = json.loads(settings)
    parts = [f"{strategy}, {megapixels:g} MP"]
    parts += ["texture-fix VAE"] if vae != "vae" else []
    parts += [f"label {label}"] if label else []
    parts += [f"--memory {settings['memory']}"] if settings["memory"] != "default" else []
    parts += [f"--vram-limit {settings['vram_limit_gb']:g}"] if settings["vram_limit_gb"] else []
    parts += ["engine flags " + " ".join(settings["engine_args"])] if settings["engine_args"] else []
    parts += [f"engine: {settings['engine']}"] if settings["engine"] != "pinned" else []
    return "### " + ", ".join(parts)


def split_outdated(data, runs):
    """(current runs, {run: why it is out of date})."""
    current, good, old = Current(data), [], {}
    for run in runs:
        try:
            now = current.inputs(run["case"], run["strategy"], run["megapixels"], run["vae"])
            why = None if run["inputs"] == now else "made with other pictures, prompts or files"
        except KitError as error:
            why = f"cannot be compared: {error}"
        except KeyError:
            why = "made with an older version of this kit"
        if why:
            memory = "; it ran out of memory" if run.get("allocation_failure") and run["status"] == "failed" else ""
            old[run["run"]] = f"{run['id']}: {why}{memory}"
        else:
            good.append(run)
    return good, old


def build_report(data):
    data = Path(data)
    cases = load_cases(data)
    scores = read_json(data / "scores.json", {})
    stored = list(results(data).values())
    failures = []
    if (data / "failures.jsonl").exists():
        failures = [json.loads(line) for line in (data / "failures.jsonl").read_text("utf-8").splitlines() if line]
    known = {r["run"] for r in stored}
    earlier = [f for f in failures if f["run"] not in known and f["status"] == "failed"]
    runs, outdated = split_outdated(data, stored + earlier)
    lines = ["# AI Fill test report", "",
             "Limits: a picture passes when 2 of 3 seeds are usable; a group passes when at least 75% of its "
             "pictures pass with one fixed strategy; expand also needs no visible seam; 60 s or less per "
             "variation at 1 MP with the model loaded; fits in dedicated VRAM on the smallest supported card "
             "(12 GB). The automatic numbers are a help, not a verdict.", ""]
    notes = sorted({r["note"] for r in runs if r.get("note")})
    if notes:
        lines += ["Notes given at run time: " + "; ".join(notes), ""]
    if outdated:
        lines += ["## Out of date, not counted below", ""] + [f"- {text}" for text in sorted(set(outdated.values()))]
        lines += [""]
    for group in GROUPS:
        members = [c for c in cases.values() if c["group"] == group]
        lines += [f"## {group}", "", f"Pictures in this group: {len(members)}"
                  + (" (the plan asks for at least 8)" if len(members) < 8 else ""), ""]
        mine = [r for r in runs if r["group"] == group]
        if not mine:
            lines += ["Results: not measured", ""]
            continue
        for key in sorted({row_key(r) for r in mine}):
            label, megapixels, vae, strategy, _ = key
            attempts = [r for r in mine if row_key(r) == key]
            subset = [r for r in attempts if r["run"] in known]
            states, usable, judged = [], 0, 0
            for case in members:
                of_case = [r for r in subset if r["case"] == case["id"]]
                if not of_case:
                    continue
                state, good, seen, _ = verdict_for_seeds(of_case, scores, group.startswith("expand"))
                states.append(state)
                usable += good
                judged += seen
            count = lambda status, among: sum(1 for r in among if r["status"] == status)
            verdict = group_verdict(states, len(members))
            if label or megapixels != 1.0 or vae != "vae":
                verdict = f"comparison only (the limits are judged at 1 MP, normal VAE, no label): {verdict}"
            memory, small_card = memory_lines(attempts)
            lines += [row_title(key), "",
                      f"- Verdict: {verdict}",
                      f"- Pictures run: {len(states)} of {len(members)}; passed {states.count('pass')}, failed "
                      f"{states.count('fail')}, screening only {states.count('screening')}, not judged "
                      f"{states.count('not judged')}",
                      f"- Results: {len(subset)}; judged or failed {judged}; usable {usable}"
                      + (" (seam-free counted as usable)" if group.startswith("expand") else ""),
                      f"- Failed generations: {count('failed', subset)} now, {count('failed', attempts)} "
                      f"attempts in all. Invalid results (LoRA not confirmed): {count('invalid', subset)} now",
                      f"- Speed: {speed_line(subset, attempts)}",
                      f"- Memory: {memory}",
                      f"- 12 GB card (smallest supported): {small_card}",
                      f"- Automatic measures: {measure_line(subset)}"]
            if lora_line(subset):
                lines.append(f"- LoRA tensors applied: {lora_line(subset)}")
            lines.append("")
        problems = sorted({f"{r['id']}: {r['error']}" for r in mine if r["status"] != "ok"})
        if problems:
            lines += ["Problems:", ""] + [f"- {p}" for p in problems] + [""]
    write_text(data / "report.md", "\n".join(lines))
    return data / "report.md"

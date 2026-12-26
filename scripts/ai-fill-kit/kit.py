"""AI Fill test kit: command line. See README.md."""

import argparse
import re
import signal
import sys

sys.dont_write_bytecode = True  # keep the repository clean

if sys.version_info < (3, 10):
    sys.exit("This kit needs Python 3.10 or newer.")

from common import KitError, data_dir, load_cases  # noqa: E402

GPU_COMMANDS = ("smoke", "screen", "confirm", "sizes", "vae")


def gigabytes(text):
    value = float(text)
    if not 0 < value < 1000:
        raise ValueError(text)
    return value


def label_name(text):
    if not re.fullmatch(r"[A-Za-z0-9-]{1,40}", text):
        raise argparse.ArgumentTypeError("use only letters, digits and dashes, at most 40")
    return text.lower()  # Windows folder names ignore case.


def parser():
    top = argparse.ArgumentParser(prog="kit.py", description=__doc__)
    commands = top.add_subparsers(dest="command", required=True)

    def add(name, text):
        sub = commands.add_parser(name, help=text)
        sub.add_argument("--data", required=True, help="folder for downloads and results, outside the repository")
        return sub

    sub = add("fetch", "download photos, engine and models")
    sub.add_argument("--accept-qwen-licence", action="store_true")
    sub.add_argument("--pictures-only", action="store_true")
    sub.add_argument("--extra", action="store_true")
    sub = add("prepare", "write the images that would be sent (no GPU)")
    sub.add_argument("--all", action="store_true")
    sub.add_argument("--case")
    sub.add_argument("--strategy")
    sub.add_argument("--mp", type=float, default=1.0)
    for name in GPU_COMMANDS:
        sub = add(name, "GPU stage")
        sub.add_argument("--yes-use-gpu", action="store_true")
        if name in ("confirm", "sizes", "vae"):
            sub.add_argument("--strategy", action="append", default=[], metavar="group=name")
        if name in ("confirm", "sizes"):
            sub.add_argument("--seeds", type=int, choices=(1, 2, 3))
        sub.add_argument("--only", action="append", default=[], help="run only ids containing this text")
        sub.add_argument("--limit", type=int)
        sub.add_argument("--retry-failed", action="store_true")
        sub.add_argument("--redo-changed", action="store_true", help="replace results made with other settings")
        sub.add_argument("--label", type=label_name, help="keep this run's results apart, under this name")
        sub.add_argument("--vram-limit", type=gigabytes, metavar="GB",
                         help="limit the engine's own video memory (its --max-vram); approximates a smaller card")
        sub.add_argument("--memory", choices=("default", "offload"), default="default")
        sub.add_argument("--engine-arg", action="append", default=[], help="extra engine flag, as --engine-arg=--x")
        sub.add_argument("--engine-exe", help="another sd-server than the downloaded one")
        sub.add_argument("--timeout", type=int, default=900, help="seconds per generation")
        sub.add_argument("--note", help="recorded with each result")
    add("review", "judge the results in your browser")
    add("report", "write report.md")
    return top


def chosen_strategies(pairs):
    """{group: [strategy, ...]}"""
    chosen = {}
    for pair in pairs:
        group, separator, name = pair.partition("=")
        if not separator or name in chosen.get(group, ()):
            raise KitError(f"--strategy takes group=name, each pair once; got {pair!r}.")
        chosen.setdefault(group, []).append(name)
    return chosen


def run(args):
    data = data_dir(args.data)
    if args.command == "fetch":
        import fetch
        return fetch.fetch(data, args.pictures_only, args.extra, args.accept_qwen_licence)
    if args.command == "review":
        import review
        review.serve(data)
        return 0
    if args.command == "report":
        import report
        print(report.build_report(data))
        return 0
    import stages
    cases = load_cases(data)
    if not cases:
        raise KitError("There are no cases (cases.json).")
    if args.command == "prepare":
        if args.all:
            tasks = [(c, s, args.mp) for c in cases.values() for s in stages.default_strategies(data, c["group"])]
        else:
            if args.case not in cases:
                raise KitError("Give --all, or --case with one of: " + ", ".join(cases))
            case = cases[args.case]
            names = [args.strategy] if args.strategy else stages.default_strategies(data, case["group"])
            tasks = [(case, s, args.mp) for s in names]
        folders = stages.prepare(data, tasks)
        if args.all:
            stages.contact_sheet(data, folders)
        return 0
    chosen = chosen_strategies(getattr(args, "strategy", []))
    if any(a.startswith("--max-vram") for a in args.engine_arg):
        raise KitError("Use --vram-limit instead of --engine-arg=--max-vram, so that the report knows about it.")
    options = {"exe": args.engine_exe, "memory": args.memory, "vram_limit": args.vram_limit,
               "engine_args": args.engine_arg, "timeout": args.timeout, "note": args.note}
    tasks = stages.make_tasks(data, args.command, chosen, args.only, getattr(args, "seeds", None), args.label or "")
    if not tasks:
        raise KitError("No case matches, so there is nothing to run.")
    todo = stages.pending(data, tasks, stages.run_settings(options), args.retry_failed, args.redo_changed, args.limit)
    single = [group for group, names in chosen.items() if len(names) == 1]
    if args.command == "confirm" and single:
        print(f"Not blind for {', '.join(single)}: with one strategy you know which one you judge.")
    stages.describe_run(data, todo)
    if not args.yes_use_gpu:
        print("Nothing was run. Add --yes-use-gpu to use the GPU.")
        return 2
    if todo:
        if not stages.run_stage(data, todo, options)["ok"]:
            raise KitError("Nothing succeeded in this run.")
        return 0
    found = stages.results(data)
    if not any(r and r["status"] == "ok" for r in (found.get(stages.result_id(t[0]["id"], *t[1:])) for t in tasks)):
        raise KitError("Nothing to run, and none of the stored results succeeded. Try --retry-failed.")
    print("Nothing to run: all results are already there.")
    return 0


def _interrupt(*_):
    raise KeyboardInterrupt


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # Windows code pages cannot show every name.
    args = parser().parse_args(argv)
    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)
    try:
        return run(args)
    except KitError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())

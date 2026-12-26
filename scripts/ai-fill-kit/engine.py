"""The sd-server process: start, check it is ours, talk to it, read its log, measure memory, stop."""

import atexit
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from common import KitError, files_by_id, inside
from fetch import find_server

LORA_APPLIED = re.compile(r"\(\s*(\d+)\s*/\s*(\d+)\s*\) LoRA tensors have been applied, lora_file_path = (.*?)(?: --- .*)?$")
LORA_SKIPPED = re.compile(r"\(\s*(\d+)\s*/\s*(\d+)\s*\) incompatible LoRA tensors have been skipped, "
                          r"lora_file_path = (.*?)(?: --- .*)?$")
# Debug lines are left out: the engine uses them for normal fallbacks.
ALLOCATION_FAILED = re.compile(r"^(?!\s*\[D).*(?:out of memory|(?:failed|unable) to allocate|could not allocate|"
                               r"allocation failed|cudaMalloc failed|insufficient memory|bad_alloc)",
                               re.IGNORECASE | re.MULTILINE)
CONTACT_ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException)


class EngineError(KitError):
    """kind: refused (the request or a flag was not accepted), start, timeout, died, lost, failed."""

    def __init__(self, message, kind):
        super().__init__(message)
        self.kind = kind


def parse_lora_log(text):
    """{lora file name: {"applied": [[x, y], ...], "skipped": n}} from the engine's log lines."""
    found = {}
    for line in text.splitlines():
        line = line.rstrip()
        for pattern, kind in ((LORA_APPLIED, "applied"), (LORA_SKIPPED, "skipped")):
            match = pattern.search(line)
            if match:
                name = re.split(r"[\\/]", match.group(3).strip())[-1]
                entry = found.setdefault(name, {"applied": [], "skipped": 0})
                if kind == "applied":
                    entry["applied"].append([int(match.group(1)), int(match.group(2))])
                else:
                    entry["skipped"] += int(match.group(1))
    return found


def lora_problem(found, asked):
    """Why a run's LoRA use cannot be trusted, or None. asked: the file name, or None.

    The kit starts the engine with --lora-apply-mode forward, which logs the count after every
    generation that used a LoRA. So a run without a line is not assumed to be fine."""
    others = [name for name in found if name != asked]
    if others:
        return f"a LoRA that was not asked for was applied: {', '.join(others)}"
    if asked is None:
        return None
    entry = found.get(asked)
    if not entry or not entry["applied"]:
        return "the engine log has no LoRA line for this run"
    if any(x != y or y == 0 for x, y in entry["applied"]):
        return "LoRA applied only partly: " + ", ".join(f"{x}/{y}" for x, y in entry["applied"])
    if entry["skipped"]:
        return f"{entry['skipped']} LoRA tensors were skipped as incompatible"
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# No proxies and no redirects: pictures must not leave this computer.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def call(port, key, method, path, body=None, timeout=60):
    """(status, json) from the engine on 127.0.0.1."""
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
    try:
        with OPENER.open(request, timeout=timeout) as response:
            status, content = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, content = error.code, error.read()
    try:
        return status, json.loads(content or b"{}")
    except ValueError:
        return status, {"error": content[:200].decode("utf-8", "replace")}


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def windows_job(process):
    """Kill the engine when the kit dies, however it dies (Windows Job Object, kill on close)."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("Basic", Basic), ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    info = Extended()
    info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (job and kernel.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            and kernel.AssignProcessToJobObject(job, int(process._handle))):
        print("warning: could not tie the engine to this window; after a crash check Task Manager for sd-server.")
    return job  # Kept open for as long as the kit runs.


def port_owners(port):
    """Windows: pids listening on the port, or None when it cannot be read."""
    try:
        text = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, errors="replace",
                              timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    owners = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[2].endswith(":0"):
            owners.add(int(parts[-1]))
    return owners or None


class Engine:
    def __init__(self, data, exe=None, vae="vae", memory="default", extra_args=(), start_timeout=600,
                 vram_limit=None):
        self.data = Path(data)
        self.exe = Path(exe).resolve() if exe else find_server(data)
        self.vae = vae
        self.memory = memory
        self.vram_limit = vram_limit
        self.cards_before = None
        self.extra_args = list(extra_args)
        self.start_timeout = start_timeout
        self.process = self.log_path = self.key_file = None
        self.port = self.key = None
        self.flags = []
        self.jobs_done = 0

    def model_paths(self):
        files = files_by_id()
        paths = {name: inside(self.data, files[name]["path"]) for name in ("model", "text-encoder", "vision", self.vae)}
        missing = [str(p) for p in paths.values() if not p.exists()]
        if self.exe is None or not self.exe.exists():
            missing.append("the engine (sd-server)")
        if missing:
            raise KitError("Missing: " + ", ".join(missing) + ". Run fetch first"
                           + (" with --extra" if self.vae != "vae" else "") + ".")
        return paths

    def start(self):
        paths = self.model_paths()
        (self.data / "loras").mkdir(exist_ok=True)
        (self.data / "logs").mkdir(exist_ok=True)
        (self.data / "engine-run").mkdir(exist_ok=True)
        self.key = secrets.token_hex(32)
        self.key_file = self.data / "engine-run" / f"key-{os.getpid()}.txt"
        descriptor = os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(self.key + "\n")
        self.port = free_port()
        self.flags = ["--diffusion-model", str(paths["model"]), "--llm", str(paths["text-encoder"]),
                      "--llm_vision", str(paths["vision"]), "--vae", str(paths[self.vae]),
                      "--lora-model-dir", str(self.data / "loras"), "--lora-apply-mode", "forward",
                      "--listen-ip", "127.0.0.1", "--listen-port", str(self.port),
                      "--api-key-file", str(self.key_file), "-v"]
        if self.memory == "offload":
            self.flags.append("--offload-to-cpu")
        if self.vram_limit:
            self.flags += ["--max-vram", f"{self.vram_limit:g}"]  # GiB, for each card
        self.flags += self.extra_args
        command = [str(self.exe), *self.flags]
        if self.exe.suffix == ".py":  # the fake engine of the tests
            command.insert(0, sys.executable)
        self.log_path = self.data / "logs" / f"engine-{time.strftime('%Y%m%d-%H%M%S')}-{self.port}.log"
        self.cards_before = gpu_info()
        options = {}
        if os.name == "nt":
            # Ctrl+C must reach only the kit, which cancels the job and then stops the engine.
            options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options["start_new_session"] = True
        with open(self.log_path, "wb") as log:
            self.process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                            stdin=subprocess.DEVNULL, cwd=self.data / "engine-run", **options)
        atexit.register(self.stop)
        if os.name == "nt":
            self._job = windows_job(self.process)
        self.jobs_done = 0
        try:
            self._wait_until_ready()
        except BaseException:
            self.stop()
            raise

    def _wait_until_ready(self):
        deadline = time.monotonic() + self.start_timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                kind = "refused" if "unknown argument" in self.log_since(0) else "start"
                raise EngineError(f"The engine stopped while starting. Its log ({self.log_path}) ends:\n"
                                  f"{self.log_tail()}", kind)
            try:
                status, _ = call(self.port, self.key, "GET", "/sdcpp/v1/capabilities", timeout=10)
                if status == 200:
                    wrong, _ = call(self.port, "not-the-key", "GET", "/sdcpp/v1/capabilities", timeout=10)
                    owners = port_owners(self.port) if os.name == "nt" and self.exe.suffix != ".py" else None
                    if wrong != 401 or (owners and owners != {self.process.pid}) or self.process.poll() is not None:
                        raise KitError(f"The program answering on port {self.port} is not the engine the kit "
                                       "started. Nothing was sent to it.")
                    return
                if status == 401:
                    raise KitError(f"The program on port {self.port} refused our key.")
            except CONTACT_ERRORS:
                pass
            time.sleep(0.3)
        raise EngineError(f"The engine did not answer within {self.start_timeout} s. See {self.log_path}.", "start")

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def stop(self):
        """Stop only the process this object started."""
        process, self.process = self.process, None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=15)
        if self.key_file and self.key_file.exists():
            self.key_file.unlink()

    def log_size(self):
        return self.log_path.stat().st_size

    def log_since(self, offset):
        with open(self.log_path, "rb") as handle:
            handle.seek(offset)
            return handle.read().decode("utf-8", "replace")

    def log_tail(self, lines=25):
        return "\n".join(self.log_since(max(0, self.log_size() - 8000)).splitlines()[-lines:])

    def generate(self, body, timeout=900, poll=0.5):
        """Submit and wait. Returns the finished job's JSON; raises EngineError on failure. A
        timeout or Ctrl+C cancels the job."""
        job = None
        try:
            status, reply = call(self.port, self.key, "POST", "/sdcpp/v1/img_gen", body, timeout=120)
            if status != 202:
                raise EngineError(f"The engine refused the request ({status}): {reply.get('error', reply)}"
                                  + (" (a LoRA file the engine cannot find is reported like this)"
                                     if body.get("lora") and status == 400 else ""),
                                  "refused" if status == 400 else "failed")
            job = reply["id"]
            deadline = time.monotonic() + timeout
            while True:
                status, reply = call(self.port, self.key, "GET", f"/sdcpp/v1/jobs/{job}")
                if status != 200:
                    raise EngineError(f"The engine lost the job ({status}).", "failed")
                if reply["status"] == "completed":
                    return reply
                if reply["status"] in ("failed", "cancelled"):
                    error = reply.get("error") or {}
                    raise EngineError(f"Generation {reply['status']}: {error.get('message') or error.get('code')}",
                                      "failed")
                if time.monotonic() > deadline:
                    self.cancel(job)
                    raise EngineError(f"No result after {timeout} s; the job was cancelled.", "timeout")
                time.sleep(poll)
        except KeyboardInterrupt:
            if job:
                self.cancel(job)
            raise
        except CONTACT_ERRORS as error:
            try:
                code = self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                raise EngineError(f"Lost contact with the engine: {error}", "lost") from error
            raise EngineError(f"The engine died (exit code {code}).", "died") from error

    def cancel(self, job):
        try:
            call(self.port, self.key, "POST", f"/sdcpp/v1/jobs/{job}/cancel", {}, timeout=10)
        except CONTACT_ERRORS:
            pass


def _run(command, timeout=20):
    try:
        done = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def gpu_info():
    """[(name, total MiB, used MiB, free MiB), ...] from nvidia-smi, or None."""
    if not shutil.which("nvidia-smi"):
        return None
    text = _run(["nvidia-smi", "--query-gpu=name,memory.total,memory.used,memory.free",
                 "--format=csv,noheader,nounits"])
    try:
        return [(name, int(total), int(used), int(free)) for name, total, used, free in
                (line.rsplit(", ", 3) for line in text.strip().splitlines())]
    except (AttributeError, ValueError):
        return None


def process_ram(pid):
    """Resident memory of a process in MiB, or None."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + \
                    [(n, ctypes.c_size_t) for n in
                     ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                      "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]

            kernel, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
            handle = kernel.OpenProcess(0x1000, False, pid)
            counters = Counters(cb=ctypes.sizeof(Counters))
            ok = handle and psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
            kernel.CloseHandle(handle)
            return counters.WorkingSetSize // (1 << 20) if ok else None
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, AttributeError):
        pass
    return None


def process_gpu_memory(pid):
    """Windows: (dedicated MiB, shared MiB) of the process from the performance counters, or None.
    Windows spills to shared memory without an error, so this is the number that shows it."""
    if os.name != "nt":
        return None
    script = (f"(Get-Counter '\\GPU Process Memory(pid_{int(pid)}_*)\\Dedicated Usage',"
              f"'\\GPU Process Memory(pid_{int(pid)}_*)\\Shared Usage').CounterSamples | "
              "ForEach-Object { $_.Path + '|' + [long]$_.CookedValue }")
    text = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=30)
    totals = {}
    for line in (text or "").splitlines():
        path, _, value = line.strip().rpartition("|")
        for kind in ("dedicated usage", "shared usage"):
            if path.lower().endswith(kind) and value.isdigit():
                totals[kind] = totals.get(kind, 0) + int(value)
    if len(totals) < 2:
        return None
    return totals["dedicated usage"] / (1 << 20), totals["shared usage"] / (1 << 20)


def used_card(before, peaks):
    """Index of the card the engine used: the only one whose use clearly rose since before the engine
    started. None when that is unclear. Both arguments are lists like gpu_info's."""
    if not before or not peaks or [c[:2] for c in before] != [c[:2] for c in peaks]:
        return None
    rises = [peak[2] - start[2] for start, peak in zip(before, peaks)]
    best = rises.index(max(rises))
    others = rises[:best] + rises[best + 1:]
    return best if rises[best] >= 1024 and all(rise < 512 for rise in others) else None


class MemoryMonitor:
    """Peaks while a job runs. A value that could never be read stays None ("not measured").
    cards_before: gpu_info() from before the engine started."""

    def __init__(self, pid, cards_before):
        self.pid = pid
        self.cards_before = cards_before
        self.cards = None
        self.peaks = {"card": None, "cards": None, "gpu_used_mib": None, "gpu_total_mib": None,
                      "process_dedicated_mib": None,
                      "process_shared_mib": None, "process_ram_mib": None}
        self.done = threading.Event()
        self.threads = [threading.Thread(target=self._loop, args=(f,), daemon=True)
                        for f in (self._card, self._process)]

    def _peak(self, key, value):
        if value is not None and (self.peaks[key] is None or value > self.peaks[key]):
            self.peaks[key] = round(value)

    def _card(self):
        cards = gpu_info()
        if cards and self.cards and len(cards) == len(self.cards):
            self.cards = [max(old, new, key=lambda card: card[2]) for old, new in zip(self.cards, cards)]
        elif cards:
            self.cards = cards
        self._peak("process_ram_mib", process_ram(self.pid))

    def _process(self):
        values = process_gpu_memory(self.pid)
        if values:
            self._peak("process_dedicated_mib", values[0])
            self._peak("process_shared_mib", values[1])

    def _loop(self, sample):
        while True:
            sample()
            if self.done.wait(1.0):
                return

    def __enter__(self):
        for thread in self.threads:
            thread.start()
        return self

    def __exit__(self, *exc):
        self.done.set()
        for thread in self.threads:
            thread.join(timeout=40)
        before = self.cards_before or []
        self.peaks["cards"] = [{"name": c[0], "total_mib": c[1], "peak_used_mib": c[2],
                                "used_before_engine_mib": before[i][2] if i < len(before) else None}
                               for i, c in enumerate(self.cards or [])]
        index = used_card(before, self.cards)
        if index is not None:
            self.peaks["card"], self.peaks["gpu_total_mib"], self.peaks["gpu_used_mib"], _ = self.cards[index]

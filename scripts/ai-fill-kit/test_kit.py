"""python -m unittest (from this folder). No GPU, no internet, no model files."""

import contextlib
import hashlib
import io
import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

import numpy as np
from PIL import Image

import common
import engine
import fetch
import imaging
import kit
import report
import review
import stages
import strategies

# A stand-in for sd-server. The case prompt steers it: FAIL, SLOW, PARTIAL, NOLINE.
# With a file die-once in its folder it runs out of memory and dies once.
FAKE_ENGINE = r'''
import base64, io, json, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from PIL import Image

args = sys.argv[1:]
value = lambda name: args[args.index(name) + 1]
key = Path(value("--api-key-file")).read_text().strip()
loras = Path(value("--lora-model-dir"))
jobs = {}

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        if self.headers.get("Authorization") == "Bearer " + key:
            return True
        self.send(401, {"error": "unauthorized"})

    def do_GET(self):
        if not self.allowed(): return
        if self.path == "/sdcpp/v1/capabilities": return self.send(200, {})
        self.send(200, jobs[self.path.rsplit("/", 1)[1]])

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        if not self.allowed(): return
        if self.path.endswith("/cancel"):
            job = jobs[self.path.split("/")[-2]]
            job["status"] = "cancelled"
            print("cancelled by client", flush=True)
            return self.send(200, job)
        if any(not (loras / l["path"]).exists() for l in body["lora"]):
            return self.send(400, {"error": "invalid generation parameters"})
        if Path("die-once").exists():
            Path("die-once").unlink()
            print("[E] ggml_backend_cuda_buffer_type_alloc_buffer: cudaMalloc failed: out of memory", flush=True)
            os._exit(1)
        prompt = body["prompt"]
        for lora in body["lora"]:
            if "NOLINE" not in prompt:
                x = 3 if "PARTIAL" in prompt else 4
                print(f"[I] diffusion model: ({x} / 4) LoRA tensors have been applied, lora_file_path = "
                      f"{loras / lora['path']} --- lora.hpp:1154", flush=True)
        source = (body.get("ref_images") or [body.get("init_image")])[0]
        image = Image.open(io.BytesIO(base64.b64decode(source))).convert("RGB")
        assert image.size == (body["width"], body["height"])
        out = io.BytesIO()
        image.point(lambda v: min(255, v + 3)).save(out, "PNG")
        job_id = str(len(jobs) + 1)
        job = {"id": job_id, "status": "completed", "started": 1000, "completed": 3500,
               "result": {"images": [{"b64_json": base64.b64encode(out.getvalue()).decode()}]}}
        if "FAIL" in prompt:
            job = {"id": job_id, "status": "failed", "error": {"message": "boom"}}
        if "SLOW" in prompt:
            job = {"id": job_id, "status": "generating"}
        jobs[job_id] = job
        self.send(202, {"id": job_id})

ThreadingHTTPServer(("127.0.0.1", int(value("--listen-port"))), Handler).serve_forever()
'''


def noise(width, height, seed=1):
    return np.random.default_rng(seed).integers(0, 256, (height, width, 3), np.uint8)


def smooth(width, height):
    y, x = np.mgrid[0:height, 0:width]
    return np.dstack([x * 200 // width + 20, y * 200 // height + 20,
                      ((x // 16 + y // 16) % 2) * 60 + 60]).astype(np.uint8)


class Framing(unittest.TestCase):
    def test_windows_are_never_stretched(self):
        rng = np.random.default_rng(5)
        for _ in range(400):
            w, h = (int(v) for v in rng.integers(200, 6000, 2))
            x0, y0 = int(rng.integers(0, w - 2)), int(rng.integers(0, h - 2))
            box = (x0, y0, int(rng.integers(x0 + 1, w + 1)), int(rng.integers(y0 + 1, h + 1)))
            target = int(rng.choice([1.0, 1.5, 2.0]) * imaging.MEGAPIXEL)
            window = imaging.frame(w, h, box, target)
            self.assertEqual((window.out_w % 32, window.out_h % 32), (0, 0))
            self.assertLess(window.out_w * window.out_h, imaging.MAX_PIXELS * 1.06)
            self.assertAlmostEqual(window.w * window.scale, window.out_w, places=6)
            self.assertAlmostEqual(window.h * window.scale, window.out_h, places=6)
            self.assertTrue(window.x <= box[0] + 1e-6 and window.x + window.w >= box[2] - 1e-6, (w, h, box, window))
            self.assertTrue(window.y <= box[1] + 1e-6 and window.y + window.h >= box[3] - 1e-6, (w, h, box, window))

    def test_positions_survive_the_round_trip(self):
        for width, height, cx, cy in [(1800, 1200, 901, 633), (700, 500, 350, 250), (3001, 2003, 77, 1900)]:
            picture = np.full((height, width, 3), 20, np.uint8)
            picture[cy - 6:cy + 7, cx - 6:cx + 7] = 240
            mask = np.zeros((height, width), bool)
            mask[max(0, cy - 30):cy + 30, max(0, cx - 30):cx + 30] = True
            window = imaging.frame(width, height, imaging.bounding_box(mask))
            out, _ = imaging.paste_fill(picture, mask, window, imaging.window_image(picture, window))
            weight = np.clip(out[cy - 25:cy + 26, cx - 25:cx + 26, 0].astype(float) - 20, 0, None)
            ys, xs = np.mgrid[-25:26, -25:26]
            self.assertLess(abs((weight * xs).sum() / weight.sum()), 0.5)
            self.assertLess(abs((weight * ys).sum() / weight.sum()), 0.5)

    def test_nothing_outside_the_feathered_mask_changes(self):
        picture = noise(900, 700)
        mask = imaging.selection_mask([{"ellipse": [0.3, 0.3, 0.6, 0.6]}], 900, 700)
        window = imaging.frame(900, 700, imaging.bounding_box(mask))
        out, info = imaging.paste_fill(picture, mask, window, noise(window.out_w, window.out_h, 2))
        far = ~imaging.dilate(mask, info["feather_px"])
        self.assertTrue(np.array_equal(out[far], picture[far]))
        self.assertFalse(np.array_equal(out[mask], picture[mask]))

    def test_selection_on_the_edge(self):
        picture = smooth(800, 600)
        mask = imaging.selection_mask([{"rect": [0, 0, 0.2, 1]}], 800, 600)
        window = imaging.frame(800, 600, imaging.bounding_box(mask))
        sent = imaging.window_mask(mask, window)
        if window.x < 0:  # padding continues the selection
            self.assertTrue(sent[window.out_h // 2, 0])
        out, _ = imaging.paste_fill(picture, mask, window, np.full((window.out_h, window.out_w, 3), 9, np.uint8))
        self.assertTrue((out[:, 0] < 40).all())
        self.assertTrue(np.array_equal(out[:, 400:], picture[:, 400:]))
        self.assertEqual([n for n, _ in imaging.seam_crops((800, 600), mask)], ["right"])


class Expand(unittest.TestCase):
    def check(self, width, height, extend):
        picture = smooth(width, height)
        canvas = imaging.expand_canvas(width, height, extend)
        window = imaging.expand_frame(canvas)
        sent, new = imaging.expand_window_image(picture, canvas, window)
        self.assertTrue((sent[new] == 128).all())
        self.assertAlmostEqual(window.w / window.h, window.out_w / window.out_h, places=6)
        result = np.zeros_like(sent)
        result[:] = (10, 200, 10)
        out, info = imaging.paste_expand(picture, canvas, window, result)
        self.assertEqual(out.shape[:2], (canvas.height, canvas.width))
        added = np.ones(out.shape[:2], bool)
        added[canvas.top:canvas.top + height, canvas.left:canvas.left + width] = False
        self.assertTrue((out[added] == (10, 200, 10)).all(), "new area must all come from the result")
        band = info["band_px"]
        old = out[canvas.top:canvas.top + height, canvas.left:canvas.left + width]
        inner = (slice(band if canvas.top else 0, height - band if canvas.bottom else height),
                 slice(band if canvas.left else 0, width - band if canvas.right else width))
        self.assertTrue(np.array_equal(old[inner], picture[inner]))
        return window, new

    def test_one_side_all_sides_and_large(self):
        for extend in ({"right": 0.5}, {"left": 0.3}, {"top": 3.0}, {"bottom": 0.2},
                       {"left": 0.3, "right": 0.3, "top": 0.3, "bottom": 0.3}):
            window, new = self.check(1600, 1000, extend)
            self.assertTrue(0.1 - 0.02 <= new.mean() <= 5 / 6 + 0.02, (extend, new.mean()))

    def test_thin_strips_keep_enough_grey(self):
        for size, extend in [((2000, 3000), {"right": 0.02}), ((4000, 800), {"top": 0.03}),
                             ((800, 4000), {"left": 0.05})]:
            _, new = self.check(*size, extend)
            self.assertGreaterEqual(new.mean(), 0.1 - 0.02, (size, extend))

    def test_too_large_is_refused(self):
        for extend in ({"right": 6.0}, {"left": 2, "right": 2, "top": 2, "bottom": 2}):
            with self.assertRaisesRegex(ValueError, "too large"):
                imaging.expand_frame(imaging.expand_canvas(1000, 800, extend))


class Marks(unittest.TestCase):
    def test_ring_is_outside_the_selection_and_red_is_measured(self):
        mask = np.zeros((1024, 1024), bool)
        mask[300:500, 300:500] = True
        ring = imaging.outline_ring(mask)
        self.assertFalse((ring & imaging.dilate(mask, 2)).any())
        clean = smooth(1024, 1024)
        left_over = imaging.mark_outline(clean, mask)
        self.assertGreater(imaging.measures(clean, left_over, mask, ring)["red_share"], 0.9)
        self.assertEqual(imaging.measures(clean, clean, mask, ring)["red_share"], 0)
        shifted = np.roll(clean, 5, axis=1)
        self.assertEqual(imaging.measures(clean, shifted, mask)["shift_px"], [5, 0])


class LoraLog(unittest.TestCase):
    LINE = "[I] diffusion model: (%s) LoRA tensors have been applied, lora_file_path = C:\\d\\loras\\a.safetensors --- lora.hpp:1154\n"

    def test_only_a_complete_application_counts(self):
        problem = lambda text, asked="a.safetensors": engine.lora_problem(engine.parse_lora_log(text), asked)
        self.assertIsNone(problem(self.LINE % "480 / 480"))
        self.assertIsNotNone(problem(self.LINE % "400 / 480"))
        self.assertIsNotNone(problem("[W] Only " + self.LINE[4:] % "1 / 480"))
        self.assertIsNotNone(problem(self.LINE % "0 / 0"))
        self.assertIsNotNone(problem("nothing about it"))
        self.assertIsNotNone(problem(self.LINE % "4 / 4", None), "a LoRA nobody asked for")
        self.assertIsNotNone(problem(self.LINE % "4 / 4" + "[W] (2 / 6) incompatible LoRA tensors have been skipped, "
                                     "lora_file_path = /x/a.safetensors\n"))
        self.assertIsNone(problem("", None))


class Downloads(unittest.TestCase):
    PAYLOAD = bytes(range(256)) * 4000

    def setUp(self):
        test = self
        self.ranges, self.honour_range = [], True

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                wanted = self.headers.get("Range")
                test.ranges.append(wanted)
                start = int(wanted[6:-1]) if wanted and test.honour_range else 0
                body = test.PAYLOAD[start:]
                self.send_response(206 if start else 200)
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(test.PAYLOAD) - 1}/{len(test.PAYLOAD)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.folder = Path(tempfile.mkdtemp())
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/f"
        self.sha = hashlib.sha256(self.PAYLOAD).hexdigest()
        environment = mock.patch.dict("os.environ", {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"})
        environment.start()
        self.addCleanup(environment.stop)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.folder)

    def get(self, sha=None, size=None):
        fetch.download(self.url, self.folder / "f", size, sha or self.sha, out=lambda *_: None)

    def test_resumes_a_partial_file(self):
        (self.folder / "f.part").write_bytes(self.PAYLOAD[:1000])
        self.get(size=len(self.PAYLOAD))
        self.assertEqual((self.folder / "f").read_bytes(), self.PAYLOAD)
        self.assertEqual(self.ranges, ["bytes=1000-"])

    def test_restarts_when_the_server_ignores_the_range(self):
        self.honour_range = False
        (self.folder / "f.part").write_bytes(b"x" * 1000)
        self.get()
        self.assertEqual((self.folder / "f").read_bytes(), self.PAYLOAD)

    def test_bad_checksum_removes_only_the_partial_file(self):
        with self.assertRaises(common.KitError):
            self.get(sha="0" * 64)
        self.assertEqual(list(self.folder.iterdir()), [])
        (self.folder / "f").write_bytes(b"someone's file")
        with self.assertRaises(common.KitError):
            self.get()
        self.assertEqual((self.folder / "f").read_bytes(), b"someone's file")

    def test_zip_traversal_is_refused(self):
        for bad in ("../evil", "a/../../evil", "/evil", "C:/evil", "a\\..\\..\\evil"):
            archive = self.folder / "a.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("good.txt", "g")
                bundle.writestr(bad, "e")
            with self.assertRaises(common.KitError, msg=bad):
                fetch.safe_extract(archive, self.folder / "out")
            self.assertFalse((self.folder / "out" / "good.txt").exists())
        self.assertFalse((self.folder / "evil").exists())

    def test_engine_dlls_end_up_beside_the_server(self):
        for name, member in (("e.zip", "bin/sd-server.exe"), ("c.zip", "cuda/cublas.dll")):
            with zipfile.ZipFile(self.folder / name, "w") as bundle:
                bundle.writestr(member, name)
        fetch.unpack_engine(self.folder, [{"path": "e.zip", "sha256": "1"}, {"path": "c.zip", "sha256": "2"}],
                            out=lambda *_: None)
        self.assertTrue((fetch.find_server(self.folder).parent / "cublas.dll").exists())


class Kit(unittest.TestCase):
    """The command line against a temporary kit folder and the fake engine."""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp)
        fake_kit, self.data = self.temp / "kit", self.temp / "data"
        fake_kit.mkdir()
        shutil.copy(common.KIT_DIR / "files.json", fake_kit)
        patch = mock.patch.object(common, "KIT_DIR", fake_kit)
        patch.start()
        self.addCleanup(patch.stop)
        (self.data / "pictures").mkdir(parents=True)
        Image.fromarray(smooth(1200, 900)).save(self.data / "pictures" / "p.png")
        common.write_json(self.data / "pictures.json", {"pictures": [
            {"id": "p", "path": "pictures/p.png", "url": "http://127.0.0.1:9/never", "sha256": "0" * 64}]})
        self.cases([("r1", "remove", ""), ("a1", "add", "a red umbrella"), ("e1", "expand-side", "")])
        for entry in common.load_files():
            if entry["set"] == "core" and not entry["id"].startswith("engine"):
                path = self.data / entry["path"]
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(b"not a model")
        self.fake = self.temp / "fake_sd_server.py"
        self.fake.write_text(FAKE_ENGINE)

    def cases(self, specs):
        cases = []
        for name, group, prompt in specs:
            case = {"id": name, "group": group, "picture": "p", "prompt": prompt}
            if group.startswith("expand"):
                case["extend"] = {"right": 0.4}
                case["scene"] = prompt
            else:
                case["selection"] = [{"ellipse": [0.4, 0.4, 0.6, 0.6]}]
            cases.append(case)
        common.write_json(self.data / "cases.json", {"cases": cases})

    def run_kit(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = kit.main([args[0], "--data", str(self.data), *args[1:]])
        return code, out.getvalue()

    def stage(self, *args):
        return self.run_kit(args[0], "--yes-use-gpu", "--engine-exe", str(self.fake), *args[1:])

    def test_gpu_stages_need_the_flag(self):
        with mock.patch.object(engine.Engine, "start", side_effect=AssertionError("engine started")):
            for command in ("smoke", "screen"):
                code, text = self.run_kit(command, "--engine-exe", str(self.fake))
                self.assertEqual(code, 2)
                self.assertIn("Generations to run", text)
                self.assertIn("unknown until smoke has run", text)

    def test_weights_need_the_licence_flag(self):
        with mock.patch.object(fetch, "download", side_effect=AssertionError("downloaded")):
            code, text = self.run_kit("fetch")
        self.assertEqual(code, 2)
        self.assertIn("research or evaluation only", text)
        with mock.patch.object(fetch, "download") as download:
            self.assertEqual(self.run_kit("fetch", "--pictures-only")[0], 0)
        self.assertEqual([c.args[0] for c in download.call_args_list], ["http://127.0.0.1:9/never"])

    def test_data_folder_inside_the_repository_is_refused(self):
        with mock.patch.object(common, "KIT_DIR", Path(__file__).resolve().parent):
            with self.assertRaises(common.KitError):
                common.data_dir(Path(__file__).resolve().parent / "data")

    def test_prepare_writes_every_strategy(self):
        code, text = self.run_kit("prepare", "--all")
        self.assertEqual(code, 0, text)
        self.assertTrue((self.data / "prepared" / "contact-sheet.png").exists())
        self.assertTrue((self.data / "prepared" / "a1__two-refs__1mp" / "ref-2.png").exists())
        self.assertTrue((self.data / "prepared" / "r1__latent-mask__1mp" / "mask_image.png").exists())

    def test_stage_records_resumes_and_stops_the_engine(self):
        stopped = []
        original = engine.Engine.stop

        def stop(server):
            process = server.process
            original(server)
            if process:
                stopped.append(process.poll())

        (self.data / "loras" / "p_q_image_2.1_outpaint_turbo_v0.2.safetensors").write_bytes(b"x")
        with mock.patch.object(engine.Engine, "stop", stop):
            code, text = self.stage("screen")
        self.assertEqual(code, 0, text)
        self.assertEqual(len(stopped), 1)
        self.assertIsNotNone(stopped[0])
        records = stages.results(self.data)
        self.assertEqual(len(records), 4 + 3 + 2)
        self.assertEqual({r["status"] for r in records.values()}, {"ok"}, text)
        record = records["r1__hole-lora__1mp__s1000"]
        self.assertEqual(record["engine_seconds"], 2.5)
        self.assertNotIn("ref_images", record["request"])
        self.assertEqual(record["request"]["sample_params"]["custom_sigmas"], strategies.SIGMAS)
        self.assertEqual(sum(r["first_after_start"] for r in records.values()), 1)
        self.assertFalse(list((self.data / "engine-run").glob("key-*")))
        code, text = self.stage("screen")
        self.assertIn("Generations to run: 0", text)

    def test_failures_bad_loras_and_timeouts_are_counted(self):
        self.cases([("e1", "expand-side", "FAIL"), ("e2", "expand-side", "PARTIAL"),
                    ("e3", "expand-side", "NOLINE"), ("e4", "expand-side", "SLOW")])
        (self.data / "loras" / "p_q_image_2.1_outpaint_turbo_v0.2.safetensors").write_bytes(b"x")
        code, text = self.stage("screen", "--only", "__border__", "--timeout", "1")
        self.assertEqual(code, 1, text)
        self.assertIn("Summary: 0 done, 2 failed, 2 invalid, 0 skipped", text)
        records = stages.results(self.data)
        status = {r["case"]: r["status"] for r in records.values()}
        self.assertEqual(status, {"e1": "failed", "e2": "invalid", "e3": "invalid", "e4": "failed"}, text)
        log = next((self.data / "logs").iterdir()).read_text()
        self.assertIn("cancelled by client", log)
        report_text = report.build_report(self.data).read_text()
        self.assertIn("Failed generations: 2 now", report_text)
        self.assertIn("Speed: fail (1 runs timed out)", report_text)
        self.assertNotIn("Verdict: pass", report_text)

    def test_report_never_passes_what_is_missing(self):
        self.cases([("r1", "remove", "")])
        text = report.build_report(self.data).read_text()
        self.assertIn("not measured", text)
        self.assertNotIn(": pass", text)
        self.stage("smoke")
        text = report.build_report(self.data).read_text()
        self.assertIn("Verdict: not judged", text)
        self.assertIn("Speed: not measured", text)
        self.assertNotIn(": pass", text)
        record = next(iter(stages.results(self.data).values()))
        score = {record["id"]: {"run": record["run"], "usable": True, "seam": False}}
        common.write_json(self.data / "scores.json", score)
        self.assertIn("Verdict: screening only", report.build_report(self.data).read_text())

    def test_two_of_three_seeds_pass(self):
        self.cases([("r1", "remove", "")])
        code, text = self.stage("confirm", "--strategy", "remove=hole")
        self.assertEqual(code, 0, text)
        records = sorted(stages.results(self.data).values(), key=lambda r: r["seed"])
        scores = {r["id"]: {"run": r["run"], "usable": i < 2, "seam": False} for i, r in enumerate(records)}
        common.write_json(self.data / "scores.json", scores)
        self.assertIn("Verdict: pass", report.build_report(self.data).read_text())
        scores[records[1]["id"]]["run"] = "an older run"
        common.write_json(self.data / "scores.json", scores)
        self.assertNotIn("Verdict: pass", report.build_report(self.data).read_text())

    def measured(self, total=16376, peak=9000):
        """Pretend the engine uses the second of two cards, up to `peak` MiB of `total`."""
        running = []
        start, stop = engine.Engine.start, engine.Engine.stop

        def cards():
            return [("Small", 8192, 3000, 5000), ("Big", total, peak if running else 500, 100)]

        def started(server):
            start(server)
            running.append(1)

        def stopped(server):
            stop(server)
            running.clear()

        for target, name, value in ((engine, "gpu_info", cards), (engine.Engine, "start", started),
                                    (engine.Engine, "stop", stopped),
                                    (engine, "process_gpu_memory", lambda pid: (peak - 500, 100))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def report_text(self):
        return report.build_report(self.data).read_text()

    def test_a_retry_does_not_erase_an_out_of_memory(self):
        self.cases([("r1", "remove", ""), ("r2", "remove", "")])
        self.measured()
        (self.data / "engine-run").mkdir()
        (self.data / "engine-run" / "die-once").touch()
        code, text = self.stage("screen", "--only", "__hole__")
        self.assertEqual(code, 0, text)
        self.assertIn("Summary: 1 done, 1 failed", text)
        failed = stages.results(self.data)["r1__hole__1mp__s1000"]
        self.assertEqual((failed["failure"], failed["allocation_failure"]), ("died", True))
        self.assertIsNotNone(failed["memory"]["process_dedicated_mib"])
        self.assertEqual(self.stage("screen", "--only", "__hole__", "--retry-failed")[0], 0)
        text = self.report_text()
        self.assertIn("Failed generations: 0 now, 1 attempts in all", text)
        self.assertIn("Memory: fail (out of memory in 1 runs)", text)
        self.assertNotIn("Speed: pass", text)

    def test_only_engine_failures_count_against_memory(self):
        run = {"status": "failed", "failure": "refused", "allocation_failure": False, "memory": None}
        good = {"status": "ok", "failure": None, "allocation_failure": False, "memory": {
            "card": "Big", "gpu_total_mib": 16376, "gpu_used_mib": 9000, "process_dedicated_mib": 8500,
            "process_shared_mib": 100, "process_ram_mib": 5}, "settings": {"vram_limit_gb": None}}
        for kind, passes in (("refused", True), ("kit", True), ("died", False), ("lost", False), ("timeout", False),
                             ("failed", False), ("start", False)):
            line, _ = report.memory_lines([good, dict(run, failure=kind)])
            self.assertEqual(line.startswith("pass"), passes, line)
        self.assertTrue(report.memory_lines([good, dict(run, allocation_failure=True)])[0].startswith("fail"))
        unknown = dict(good, memory=dict(good["memory"], card=None))
        self.assertTrue(report.memory_lines([good, unknown])[0].startswith("not measured"))

    def test_the_12_gb_line_needs_a_small_card_or_a_limit_that_was_kept(self):
        self.cases([("r1", "remove", "")])
        for total, peak, options, small in (
                (16376, 9000, [], "not shown"), (12282, 9000, [], "yes"),
                (16376, 9000, ["--vram-limit", "10"], "yes (approximated"),
                (16376, 13000, ["--vram-limit", "10"], "not shown"), (16376, 9000, ["--vram-limit", "14"], "not shown")):
            self.measured(total, peak)
            shutil.rmtree(self.data / "runs", ignore_errors=True)
            code, text = self.stage("smoke", *options)
            self.assertEqual(code, 0, text)
            text = self.report_text()
            self.assertIn(f"Memory: pass, for this card only: Big ({total} MiB)", text)
            self.assertIn(f"12 GB card (smallest supported): {small}", text, (total, peak, options))
        record = next(iter(stages.results(self.data).values()))
        flags = record["launch_flags"]
        self.assertEqual(flags[flags.index("--max-vram") + 1], "14")

    def test_the_card_used_is_the_one_that_filled_up(self):
        before = [("A", 8192, 3000, 5000), ("B", 16376, 500, 15000)]
        peaks = lambda a, b: [("A", 8192, a, 0), ("B", 16376, b, 0)]
        self.assertEqual(engine.used_card(before, peaks(3010, 9000)), 1)
        self.assertEqual(engine.used_card(before, peaks(8000, 510)), 0)
        for unclear in (peaks(3010, 600), peaks(7000, 6000), None, peaks(1, 1)[:1]):
            self.assertIsNone(engine.used_card(before, unclear))
        self.assertIsNone(engine.used_card(None, peaks(3010, 9000)))

    def test_results_made_with_other_settings_are_not_reused(self):
        self.cases([("a1", "add", "a red umbrella")])
        self.assertEqual(self.stage("smoke")[0], 0)
        first = next(iter(stages.results(self.data).values()))
        code, text = self.stage("smoke")
        self.assertEqual((code, "Generations to run: 0" in text), (0, True), text)
        code, text = self.stage("smoke", "--memory", "offload")
        self.assertEqual(code, 1)
        self.assertIn("--redo-changed", text)
        self.cases([("a1", "add", "a blue boat")])
        code, text = self.stage("smoke")
        self.assertEqual((code, "--label" in text), (1, True), text)
        self.assertEqual(next(iter(stages.results(self.data).values()))["run"], first["run"])
        text = self.report_text()
        self.assertIn("## Out of date, not counted below", text)
        self.assertNotIn("### outline", text)
        shown = review.Review(self.data)
        page = shown.item_page(shown.order[0], "")
        self.assertIn("a red umbrella", page)
        self.assertNotIn("a blue boat", page)
        self.assertEqual(self.stage("smoke", "--redo-changed")[0], 0)
        self.assertIn("### outline", self.report_text())

    def test_a_label_keeps_results_apart(self):
        self.cases([("r1", "remove", "")])
        self.assertEqual(self.stage("confirm", "--strategy", "remove=hole")[0], 0)
        plain = stages.results(self.data)
        code, text = self.stage("smoke", "--label", "Big-Doc", "--memory", "offload")
        self.assertEqual(code, 0, text)
        found = stages.results(self.data)
        self.assertEqual(len(found), len(plain) + 1)
        self.assertEqual({k: found[k] for k in plain}, plain)
        self.assertIn("r1__hole__1mp__s1000__label-big-doc", found)
        text = self.report_text()
        plain_row, labelled = text.split("### hole, 1 MP, label big-doc, --memory offload")
        self.assertIn("Results: 3;", plain_row)
        self.assertIn("Results: 1;", labelled)
        self.assertIn("Verdict: comparison only", labelled)

    def test_a_stage_without_a_success_fails(self):
        (self.data / "pictures" / "p.png").unlink()
        code, text = self.stage("smoke")
        self.assertEqual(code, 1)
        self.assertIn("Summary: 0 done, 0 failed, 0 invalid, 3 skipped", text)

    def test_two_strategies_can_be_confirmed_together(self):
        code, text = self.run_kit("confirm", "--strategy", "remove=hole", "--strategy", "remove=outline")
        self.assertIn("Generations to run: 6", text)
        self.assertNotIn("Not blind", text)
        self.assertIn("Not blind for remove", self.run_kit("confirm", "--strategy", "remove=hole")[1])

    def test_review_page(self):
        self.cases([("a1", "add", "<script>x</script>")])
        self.stage("smoke")
        server = review.make_server(self.data)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def get(path, data=None, host=None):
            request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data)
            if host:
                request.add_header("Host", host)
            try:
                with opener.open(request) as response:
                    return response.status, response.read()
            except urllib.error.HTTPError as error:
                return error.code, error.read()

        token = server.review.order[0]
        status, page = get(f"/item/{token}")
        self.assertEqual(status, 200)
        self.assertNotIn(b"<script", page)
        self.assertNotIn(b"outline", page, "the strategy must stay hidden")
        self.assertEqual(get(f"/img/{token}/final.png")[0], 200)
        for path in (f"/img/{token}/result.json", f"/img/{token}/..%2Fresult.json", "/img/nope/final.png"):
            self.assertEqual(get(path)[0], 404, path)
        self.assertEqual(get("/", host="evil.example")[0], 403)
        form = {"usable": "yes", "seam": "no", "note": "fine", "csrf": "wrong"}
        self.assertEqual(get(f"/item/{token}", urllib.parse.urlencode(form).encode())[0], 403)
        self.assertFalse((self.data / "scores.json").exists())
        form["csrf"] = server.csrf
        self.assertEqual(get(f"/item/{token}", urllib.parse.urlencode(form).encode())[0], 200)
        self.assertEqual(list(common.read_json(self.data / "scores.json").values())[0]["note"], "fine")


if __name__ == "__main__":
    unittest.main()

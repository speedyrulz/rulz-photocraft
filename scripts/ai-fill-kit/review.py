"""The blind judging page: plain HTML forms on 127.0.0.1, no scripts, nothing from outside."""

import hashlib
import html
import random
import secrets
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from common import load_cases, read_json, write_json
from stages import results

SHUFFLE_SEED = 1234
STYLE = ("body{font-family:sans-serif;margin:16px;background:#222;color:#eee}a{color:#9cf}"
         "figure{display:inline-block;margin:0 12px 12px 0;vertical-align:top}.fit{max-width:46vw;max-height:70vh}"
         "fieldset{display:inline-block;margin-right:12px}textarea{width:40em}")


class Review:
    """The items to judge, in a fixed shuffled order, and their scores. What was asked comes from the
    stored result, because the case may have changed since."""

    def __init__(self, data):
        self.data = Path(data)
        cases = load_cases(data)
        found = [r for r in results(data).values() if r["status"] == "ok" and r["case"] in cases and "asked" in r]
        found.sort(key=lambda r: r["id"])
        random.Random(SHUFFLE_SEED).shuffle(found)
        # The token names a result without telling its strategy.
        self.items = {hashlib.sha256((r["id"] + r["run"]).encode()).hexdigest()[:16]: r for r in found}
        self.order = list(self.items)

    def scores(self):
        return read_json(self.data / "scores.json", {})

    def judged(self, record, scores):
        score = scores.get(record["id"])
        return bool(score) and score.get("run") == record["run"]

    def image_path(self, token, name):
        """Only the known files of known results."""
        record = self.items.get(token)
        if record is None:
            return None
        if name == "original.png":
            return self.data / "originals" / record["original"]
        if name == "final.png" or name in record.get("crops", []):
            return self.data / "runs" / record["id"] / name
        return None

    def save(self, token, form):
        record = self.items[token]
        yes_no = {"yes": True, "no": False}
        usable, seam = yes_no.get(form.get("usable")), yes_no.get(form.get("seam"))
        if usable is None or seam is None:
            return False
        scores = self.scores()
        scores[record["id"]] = {"run": record["run"], "usable": usable, "seam": seam,
                                "note": form.get("note", "")[:2000]}
        write_json(self.data / "scores.json", scores)
        return True

    def index_page(self):
        scores = self.scores()
        done = sum(self.judged(r, scores) for r in self.items.values())
        rows = []
        for number, token in enumerate(self.order, 1):
            record = self.items[token]
            state = "judged" if self.judged(record, scores) else "to judge"
            rows.append(f'<li><a href="/item/{token}">Result {number}</a> '
                        f'({html.escape(record["group"])}) {state}</li>')
        return page("AI Fill review", f"<p>{done} of {len(self.items)} judged.</p><ol>{''.join(rows)}</ol>")

    def item_page(self, token, csrf, message=""):
        record = self.items[token]
        asked = record["asked"]
        number = self.order.index(token) + 1
        score = self.scores().get(record["id"]) or {}
        if score.get("run") != record["run"]:
            score = {}
        group = record["group"]
        if group.startswith("expand"):
            ask = "Grow the picture: " + ", ".join(f"{k} {v:g}" for k, v in asked["extend"].items() if v)
            if asked["scene"]:
                ask += f". Scene: {asked['scene']}"
        elif group == "remove":
            ask = "Remove the selected thing."
        else:
            ask = f"{group.capitalize()}: {asked['prompt']}"

        def shot(name, title, fit=True):
            url = f"/img/{token}/{urllib.parse.quote(name)}"
            size = ' class="fit"' if fit else ""
            return (f'<figure><figcaption>{html.escape(title)} <a href="{url}">full size</a></figcaption>'
                    f'<img{size} src="{url}" alt="{html.escape(title)}"></figure>')

        def question(name, title):
            options = "".join(
                f'<label><input type="radio" name="{name}" value="{value}" required'
                f'{" checked" if score.get(name) is (value == "yes") else ""}> {value}</label> '
                for value in ("yes", "no"))
            return f"<fieldset><legend>{title}</legend>{options}</fieldset>"

        crops = "".join(shot(n, "100% at the " + n[5:-4] + " edge", fit=False) for n in record.get("crops", []))
        body = (f'<p><a href="/">All results</a> - result {number} of {len(self.order)}</p>'
                f"<p><b>{html.escape(ask)}</b></p><p>{html.escape(message)}</p>"
                f'{shot("original.png", "Original")}{shot("final.png", "Result")}<div>{crops}</div>'
                f'<form method="post" action="/item/{token}">'
                f'<input type="hidden" name="csrf" value="{csrf}">'
                f'{question("usable", "Usable?")}{question("seam", "Visible seam at 100%?")}'
                f'<p><label>Note (optional)<br><textarea name="note" rows="3">'
                f'{html.escape(score.get("note", ""))}</textarea></label></p>'
                f'<button type="submit">Save and go to the next</button></form>')
        return page(f"Result {number}", body)

    def next_after(self, token):
        scores = self.scores()
        start = self.order.index(token) + 1
        for candidate in self.order[start:] + self.order[:start]:
            if not self.judged(self.items[candidate], scores):
                return f"/item/{candidate}"
        return "/"


def page(title, body):
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f"<style>{STYLE}</style></head><body><h1>{html.escape(title)}</h1>{body}</body></html>")


def make_server(data, port=0):
    review = Review(data)
    csrf = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body=b"", kind="text/html; charset=utf-8", location=None):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; form-action 'self'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(body)

        def local_host(self):
            # Another site pointed at 127.0.0.1 (DNS rebinding) would send its own name here.
            port = self.server.server_address[1]
            if self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return True
            self.reply(403, b"wrong host")
            return False

        def do_GET(self):
            if not self.local_host():
                return
            parts = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path).split("/")[1:]
            if parts == [""]:
                return self.reply(200, review.index_page().encode())
            if len(parts) == 2 and parts[0] == "item" and parts[1] in review.items:
                return self.reply(200, review.item_page(parts[1], csrf).encode())
            if len(parts) == 3 and parts[0] == "img":
                path = review.image_path(parts[1], parts[2])
                if path and path.is_file():
                    return self.reply(200, path.read_bytes(), "image/png")
            self.reply(404, b"not found")

        def do_POST(self):
            if not self.local_host():
                return
            parts = urllib.parse.urlsplit(self.path).path.split("/")[1:]
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if not 0 <= length <= 100_000:
                return self.reply(400, b"bad request")
            form = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode("utf-8", "replace")))
            if not secrets.compare_digest(form.get("csrf", "").encode(), csrf.encode()):
                return self.reply(403, b"wrong token; reload the page")
            if len(parts) != 2 or parts[0] != "item" or parts[1] not in review.items:
                return self.reply(404, b"not found")
            if not review.save(parts[1], form):
                return self.reply(200, review.item_page(parts[1], csrf, "Answer both questions.").encode())
            self.reply(303, location=review.next_after(parts[1]))

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.review, server.csrf = review, csrf
    return server


def serve(data, out=print):
    server = make_server(data)
    if not server.review.items:
        out("No results to judge yet.")
        server.server_close()
        return
    out(f"Open http://127.0.0.1:{server.server_address[1]}/ in your browser. Ctrl+C to stop.")
    try:
        server.serve_forever()
    finally:
        server.server_close()

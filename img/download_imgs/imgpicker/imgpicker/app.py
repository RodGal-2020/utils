"""imgpicker: find images for a list of files, pick them with one click.

Usage (from the folder where the images should go; they land in ./downloads/):
    python pick_images.py                      # opens the GUI in the browser
    python pick_images.py --auto               # no GUI: take the best-ranked image
    python pick_images.py --only laplace gauss --sources commons,wikidata
    PIXABAY_API_KEY=... python pick_images.py  # also search Pixabay

Input CSV columns: file,query,kind,commons_title (only `file` and `query`
are required). `kind` selects a profile in labels.toml (person, document,
diagram, artwork, place, any). `commons_title` pins an exact Commons file
as the first candidate.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import queue
import sys
import threading
import time
import traceback
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from PIL import Image

from . import sources as S
from .classify import Clip, Config, annotate, rescore
from .net import Cache, Http

STATIC = Path(__file__).with_name("static")
CREDIT_FIELDS = ["file", "commons_title", "author", "license", "url", "source"]
ALL_SOURCES = ["commons", "wikidata", "openverse", "pixabay"]
SOURCE_ORDER = {"pinned": 0, "wikidata": 1, "commons": 2, "openverse": 3, "pixabay": 4}


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


class Picker:
    def __init__(self, args):
        self.args = args
        self.dest: Path = args.dest
        self.dest.mkdir(parents=True, exist_ok=True)
        self.cfg = Config(args.config)
        self.http = Http(Cache(self.dest / ".imgpicker-cache.sqlite"))
        self.clip = Clip(self.cfg, enabled=not args.no_clip)
        self.sources = args.sources
        self.lock = threading.RLock()
        self.rows_pool = ThreadPoolExecutor(4)    # one task per row/page
        self.io_pool = ThreadPoolExecutor(12)     # one task per source call
        self.clip_queue: queue.Queue = queue.Queue()
        self.csv_header, self.rows = self._read_rows()
        self.state = {r["file"]: self._new_entry() for r in self.rows}
        self._load_previous_choices()
        threading.Thread(target=self._clip_worker, daemon=True).start()

    # ------------------------------------------------------------------ input
    def _read_rows(self):
        with self.args.csv.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            header = list(reader.fieldnames or [])
            rows = []
            for r in reader:
                name = Path((r.get("file") or "").strip()).stem
                if not name:
                    continue
                rows.append({**r, "file": name, "query": (r.get("query") or name).strip(),
                             "kind": (r.get("kind") or "any").strip() or "any",
                             "commons_title": (r.get("commons_title") or "").strip()})
        for col in ("file", "query", "kind", "commons_title"):
            if col not in header:
                header.append(col)
        if self.args.only:
            wanted = {Path(o).stem for o in self.args.only}
            rows = [r for r in rows if r["file"] in wanted]
        return header, rows

    def _save_csv(self) -> None:
        """Writes query/kind edits back to the CSV (other rows untouched)."""
        path = self.args.csv
        with path.open(newline="", encoding="utf-8") as f:
            all_rows = list(csv.DictReader(f))
        edits = {r["file"]: r for r in self.rows}
        for r in all_rows:
            name = Path((r.get("file") or "").strip()).stem
            if name in edits:
                r["query"], r["kind"] = edits[name]["query"], edits[name]["kind"]
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=self.csv_header, extrasaction="ignore")
            w.writeheader()
            w.writerows(all_rows)

    @staticmethod
    def _new_entry() -> dict:
        return {"cands": {}, "pages": 0, "loading": False, "errors": [],
                "chosen": None, "chosen_title": "", "skipped": False, "busy": False}

    def _credits(self) -> dict:
        path = self.dest / "credits.csv"
        if not path.exists():
            return {}
        with path.open(newline="", encoding="utf-8") as f:
            return {Path(r["file"]).stem: r for r in csv.DictReader(f)}

    def _load_previous_choices(self) -> None:
        credits = self._credits()
        skipped = set(json.loads((self.dest / ".skipped.json").read_text())) \
            if (self.dest / ".skipped.json").exists() else set()
        for name, entry in self.state.items():
            if (self.dest / f"{name}.png").exists():
                entry["chosen_title"] = credits.get(name, {}).get("commons_title", "(existing file)")
            entry["skipped"] = name in skipped

    def _save_skipped(self) -> None:
        names = sorted(n for n, e in self.state.items() if e["skipped"])
        (self.dest / ".skipped.json").write_text(json.dumps(names))

    def row(self, name: str) -> dict:
        for r in self.rows:
            if r["file"] == name:
                return r
        raise KeyError(name)

    # --------------------------------------------------------------- fetching
    def ensure_page(self, name: str, page: int):
        """Schedules page `page` of candidates for `name` (no-op if loaded)."""
        with self.lock:
            entry = self.state[name]
            if entry["loading"] or entry["pages"] > page:
                return None
            entry["loading"] = True
        return self.rows_pool.submit(self._fetch_page, name, page)

    def _fetch_page(self, name: str, page: int) -> None:
        row, n = self.row(name), self.args.per_source
        query, kind = row["query"], row["kind"]
        suffix = self.cfg.kind(kind).get("query_suffix", "")
        q_plus = query if not suffix or suffix.lower() in query.lower() else f"{query} {suffix}"
        calls = []
        if page == 0 and row["commons_title"]:
            calls.append(("pinned", lambda: S.commons_files(self.http, [row["commons_title"]], prior=10.0)))
        if "wikidata" in self.sources and page == 0:
            calls.append(("wikidata", lambda: S.wikidata_images(self.http, query)))
        if "commons" in self.sources:
            # Half with the plain query, half with the kind suffix (e.g. "portrait").
            calls.append(("commons", lambda: S.commons_search(self.http, query, n, page)))
            if q_plus != query:
                calls.append(("commons", lambda: S.commons_search(self.http, q_plus, max(3, n // 2), page)))
        if "openverse" in self.sources:
            calls.append(("openverse", lambda: S.openverse_search(self.http, q_plus, n, page)))
        if "pixabay" in self.sources and self.args.pixabay_key:
            calls.append(("pixabay", lambda: S.pixabay_search(self.http, q_plus, n, page, self.args.pixabay_key)))

        futures = [(src, self.io_pool.submit(fn)) for src, fn in calls]
        new, errors = [], []
        for src, fut in futures:
            try:
                for c in fut.result():
                    if src == "pinned":
                        c["source"] = "pinned"
                    new.append(c)
            except Exception as e:
                errors.append(f"{src}: {e}")
                log(f"[!] {name} / {src}: {e}")
        new.sort(key=lambda c: SOURCE_ORDER.get(c["source"], 9))
        with self.lock:
            entry = self.state[name]
            seen = {S.dedup_key(c["title"]) for c in entry["cands"].values()}
            added = []
            for c in new:
                key = S.dedup_key(c["title"])
                if c["id"] in entry["cands"] or key in seen or not c.get("thumb"):
                    continue
                seen.add(key)
                c["page"] = page
                entry["cands"][c["id"]] = annotate(c, self.cfg, kind)
                added.append(c["id"])
            entry["pages"] = page + 1
            entry["loading"] = False
            entry["errors"] = errors
        if self.clip.status != "off":
            for cid in added:
                self.clip_queue.put((name, cid))
        log(f"[+] {name}: page {page + 1}, {len(added)} new candidates")

    def _clip_worker(self) -> None:
        while True:
            batch = [self.clip_queue.get()]
            while len(batch) < 16:
                try:
                    batch.append(self.clip_queue.get_nowait())
                except queue.Empty:
                    break
            if self.clip.status == "off":
                continue
            items = []
            for name, cid in batch:
                cand = self.state.get(name, {}).get("cands", {}).get(cid)
                if not cand:
                    continue
                cached = self.http.cache.get("clip:" + cand["thumb"]) if self.http.cache else None
                if cached:
                    cand["clip"] = cached
                    rescore(cand, self.cfg, self.row(name)["kind"])
                    continue
                items.append((name, cand))
            raws = list(self.io_pool.map(lambda it: self._safe_get(it[1]["thumb"]), items))
            results = self.clip.classify([r or b"" for r in raws])
            with self.lock:
                for (name, cand), res in zip(items, results):
                    cand["clip"] = res or {}
                    if res and self.http.cache:
                        self.http.cache.set("clip:" + cand["thumb"], res)
                    rescore(cand, self.cfg, self.row(name)["kind"])

    def _safe_get(self, url: str) -> bytes | None:
        try:
            return self.http.get(url)
        except Exception:
            return None

    # --------------------------------------------------------------- choosing
    def choose(self, name: str, cid: str) -> dict:
        with self.lock:
            entry = self.state[name]
            cand = entry["cands"].get(cid)
            if not cand:
                raise KeyError(f"unknown candidate {cid}")
            entry["busy"] = True
        try:
            full = cand["full"]
            url = (S.commons_full_url(self.http, full["commons"], self.args.max_side)
                   if "commons" in full else full["url"])
            img = Image.open(io.BytesIO(self.http.get(url)))
            if img.mode not in ("RGB", "RGBA", "L", "LA"):
                img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
            img.thumbnail((self.args.max_side, self.args.max_side), Image.LANCZOS)
            img.save(self.dest / f"{name}.png", "PNG", optimize=True)
            credits = self._credits()
            credits[name] = {"file": f"{name}.png",
                             "commons_title": full.get("commons", cand["title"]),
                             "author": cand.get("author", ""), "license": cand.get("license", ""),
                             "url": cand.get("page_url", ""), "source": cand["source"]}
            with (self.dest / "credits.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=CREDIT_FIELDS, extrasaction="ignore")
                w.writeheader()
                for k in sorted(credits):
                    w.writerow(credits[k])
            with self.lock:
                entry["chosen"], entry["chosen_title"] = cid, cand["title"]
                entry["skipped"] = False
            self._save_skipped()
            log(f"[✓] {name}.png <- {cand['source']}: {cand['title']}")
            return {"ok": True}
        finally:
            entry["busy"] = False

    def set_query(self, name: str, query: str, kind: str) -> None:
        with self.lock:
            row = self.row(name)
            row["query"], row["kind"] = query.strip() or row["query"], kind or row["kind"]
            chosen, title, skipped = (self.state[name][k] for k in ("chosen", "chosen_title", "skipped"))
            self.state[name] = {**self._new_entry(), "chosen_title": title, "skipped": skipped}
        self._save_csv()
        self.ensure_page(name, 0)

    def skip(self, name: str, value: bool) -> None:
        with self.lock:
            self.state[name]["skipped"] = value
        self._save_skipped()

    # ---------------------------------------------------------------- JSON
    def rows_json(self) -> dict:
        with self.lock:
            return {
                "rows": [{"file": r["file"], "query": r["query"], "kind": r["kind"],
                          "chosen": bool(self.state[r["file"]]["chosen_title"]),
                          "chosen_title": self.state[r["file"]]["chosen_title"],
                          "skipped": self.state[r["file"]]["skipped"],
                          "loading": self.state[r["file"]]["loading"],
                          "count": len(self.state[r["file"]]["cands"])} for r in self.rows],
                "kinds": sorted(self.cfg.kinds),
                "labels": sorted(self.cfg.labels),
                "clip": self.clip.status, "clip_error": self.clip.error,
                "sources": self.sources, "dest": str(self.dest),
            }

    def row_json(self, name: str) -> dict:
        self.ensure_page(name, 0)
        with self.lock:
            entry, row = self.state[name], self.row(name)
            kind = self.cfg.kind(row["kind"])
            cands = sorted(entry["cands"].values(), key=lambda c: -c["score"])
            return {
                "file": name, "query": row["query"], "kind": row["kind"],
                "prefer": kind.get("prefer", []), "avoid": kind.get("avoid", []),
                "loading": entry["loading"], "pages": entry["pages"], "errors": entry["errors"],
                "chosen": entry["chosen"], "chosen_title": entry["chosen_title"],
                "skipped": entry["skipped"], "busy": entry["busy"],
                "clip_pending": sum(1 for c in cands if "clip" not in c) if self.clip.status != "off" else 0,
                "cands": [{k: c.get(k) for k in ("id", "source", "title", "thumb", "page_url", "author",
                                                  "license", "width", "height", "label", "fit", "score",
                                                  "meta", "clip", "page")} for c in cands],
            }

    # ------------------------------------------------------------- auto mode
    def auto(self) -> int:
        failed = 0
        for r in self.rows:
            name = r["file"]
            if (self.dest / f"{name}.png").exists() and not self.args.force:
                log(f"[=] {name}: already chosen, skipped")
                continue
            fut = self.ensure_page(name, 0)
            if fut:
                fut.result()
            if self.clip.status != "off":  # wait for CLIP labels of this row
                while any("clip" not in c for c in self.state[name]["cands"].values()):
                    time.sleep(0.2)
            data = self.row_json(name)
            best = next((c for c in data["cands"] if c["fit"] != "avoid"), None)
            if not best:
                log(f"[!] {name}: no suitable candidate")
                failed += 1
                continue
            try:
                self.choose(name, best["id"])
            except Exception as e:
                log(f"[!] {name}: {e}")
                failed += 1
        return 1 if failed else 0


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

def make_handler(picker: Picker):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # silence default access log
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, code: int = 200) -> None:
            self._send(code, json.dumps(data).encode(), "application/json")

        def do_GET(self):
            url = urlsplit(self.path)
            qs = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path in ("/", "/index.html"):
                    self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
                elif url.path == "/api/rows":
                    self._json(picker.rows_json())
                elif url.path == "/api/row":
                    self._json(picker.row_json(qs["file"]))
                elif url.path.startswith("/out/"):
                    f = picker.dest / Path(url.path[5:]).name
                    if f.suffix == ".png" and f.exists():
                        self._send(200, f.read_bytes(), "image/png")
                    else:
                        self._send(404, b"not found", "text/plain")
                else:
                    self._send(404, b"not found", "text/plain")
            except KeyError as e:
                self._json({"error": f"unknown {e}"}, 404)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            path = urlsplit(self.path).path
            try:
                if path == "/api/choose":
                    self._json(picker.choose(body["file"], body["id"]))
                elif path == "/api/more":
                    entry = picker.state[body["file"]]
                    picker.ensure_page(body["file"], entry["pages"])
                    self._json({"ok": True})
                elif path == "/api/query":
                    picker.set_query(body["file"], body.get("query", ""), body.get("kind", ""))
                    self._json({"ok": True})
                elif path == "/api/skip":
                    picker.skip(body["file"], bool(body.get("value", True)))
                    self._json({"ok": True})
                else:
                    self._json({"error": "not found"}, 404)
            except Exception as e:
                traceback.print_exc()
                self._json({"error": str(e)}, 500)

    return Handler


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None, default_csv: Path | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--csv", type=Path, default=default_csv or Path("images.csv"),
                   help="input CSV (default: images.csv next to pick_images.py)")
    p.add_argument("--dest", type=Path, default=Path.cwd() / "downloads",
                   help="output folder (default: ./downloads/)")
    p.add_argument("--sources", default="commons,wikidata,openverse,pixabay",
                   help="comma-separated sources (default: all; pixabay needs a key)")
    p.add_argument("--per-source", type=int, default=10,
                   help="candidates per source and page (10)")
    p.add_argument("--max-side", type=int, default=800,
                   help="longer side of the saved PNG, in pixels (800)")
    p.add_argument("--config", type=Path, default=None,
                   help="labels/kinds TOML (default: imgpicker/labels.toml)")
    p.add_argument("--pixabay-key", default=os.environ.get("PIXABAY_API_KEY", ""),
                   help="Pixabay API key (default: $PIXABAY_API_KEY)")
    p.add_argument("--no-clip", action="store_true", help="never use CLIP, even if installed")
    p.add_argument("--only", nargs="+", metavar="FILE", help="process only these rows")
    p.add_argument("--auto", action="store_true", help="no GUI: choose the best-ranked candidate")
    p.add_argument("--force", action="store_true", help="with --auto: redo rows already chosen")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true", help="do not open the browser")
    args = p.parse_args(argv)

    args.sources = [s.strip() for s in args.sources.split(",") if s.strip() in ALL_SOURCES]
    if "pixabay" in args.sources and not args.pixabay_key:
        args.sources.remove("pixabay")
        log("Pixabay disabled: set PIXABAY_API_KEY or --pixabay-key to enable it")
    args.dest = args.dest.resolve()
    if not args.csv.exists():
        sys.exit(f"CSV not found: {args.csv}")

    picker = Picker(args)
    log(f"{len(picker.rows)} rows | sources: {', '.join(args.sources)} | CLIP: {picker.clip.status}"
        f"{' (' + picker.clip.error + ')' if picker.clip.error else ''} | output: {args.dest}")
    if args.auto:
        return picker.auto()

    for r in picker.rows:  # prefetch everything so switching rows is instant
        picker.ensure_page(r["file"], 0)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(picker))
    url = f"http://127.0.0.1:{args.port}/"
    log(f"GUI at {url}  (Ctrl+C to quit)")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("bye")
    return 0

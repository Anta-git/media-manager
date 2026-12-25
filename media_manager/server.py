"""Local web server. Listens on this PC only."""
import json, mimetypes, os, re, secrets, shutil, sqlite3, subprocess, sys, threading, traceback, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from . import actions, backup, db, dupes, media, mover, problems, rules, scanner, similar, tagger

PORT = int(os.environ.get("MEDIA_MANAGER_PORT", 8765))
TOKEN = secrets.token_urlsafe(24)
STATIC = db.APP / "static"
mimetypes.add_type("image/avif", ".avif")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("video/webm", ".webm")


class Job:
    def __init__(self, name):
        self.name, self.message, self.result, self.failed = name, "Starting", None, False
        self.done = self.total = self.errors = 0
        self.unit, self.cancelled, self.running = "files", False, True

    def view(self):
        return dict(self.__dict__)


CHANGES_FILES = {"Moving files", "Undo", "Removing duplicates", "Removing unreadable files", "Deleting files"}
job, job_lock = None, threading.Lock()
thumbs = threading.Semaphore(8)


def start(name, fn, *args):
    global job
    with job_lock:
        if job and job.running:
            raise ValueError(f"Wait for the current task to finish: {job.name}")
        job = j = Job(name)

    def work():
        try:
            j.result = fn(*args, j)
        except Exception as e:
            traceback.print_exc()
            j.result, j.failed = str(e) or type(e).__name__, True
        finally:
            j.running = False
            db.close()
    threading.Thread(target=work, daemon=False).start()
    return j.view()


SORTS = {"newest": "f.taken DESC,f.id", "oldest": "f.taken,f.id", "largest": "f.size DESC,f.id",
         "least sure": "f.category_score IS NULL,f.category_score,f.id", "name": "f.name,f.id",
         # Multiplying by a large seed modulo a prime scatters IDs, yet pages stay consistent for that seed.
         "random": "(f.id*{seed})%2147483647,f.id"}

PAGE = 120
COLUMNS = ("f.id,f.path,f.name,f.kind,f.size,f.width,f.height,f.duration,f.taken,f.date_source,f.source,"
           "f.camera,f.gps,f.rating,f.character,f.category,f.category_score,f.taught,f.error,f.tagged,f.favorite")


def files(q):
    where, args = rules.compile_conditions(q.get("conditions", []))
    con = db.connect()
    offset = max(0, int(q.get("offset", 0)))
    if q.get("similar"):
        ids, scores = similar.rank(int(q["similar"]), (r[0] for r in con.execute(f"SELECT f.id FROM files f WHERE {where} AND f.tagged=1", args)))
        page = dict(zip(ids[offset:offset + PAGE].tolist(), scores[offset:offset + PAGE].tolist()))
        rows = {r["id"]: r for r in con.execute(f"SELECT {COLUMNS} FROM files f WHERE f.id IN ({','.join('?' * len(page))})", list(page))}
        return {"total": len(ids), "files": [{**dict(rows[i]), "score": s} for i, s in page.items() if i in rows]}
    order = SORTS.get(q.get("sort"), SORTS["newest"]).format(seed=10 ** 8 + int(q.get("seed", 0)) % 10 ** 9)
    total = con.execute(f"SELECT COUNT(*) FROM files f WHERE {where}", args).fetchone()[0]
    rows = con.execute(f"SELECT {COLUMNS} FROM files f WHERE {where} ORDER BY {order} LIMIT {PAGE} OFFSET ?", (*args, offset))
    return {"total": total, "files": [dict(r) for r in rows]}


def stats(_):
    con = db.connect()
    group = lambda c: [list(r) for r in con.execute(
        f"SELECT COALESCE({c},'none'),COUNT(*) FROM files f WHERE missing=0 GROUP BY 1 ORDER BY 2 DESC LIMIT 40")]
    one = con.execute("SELECT COUNT(*),COALESCE(SUM(size),0),COALESCE(SUM(tagged),0),"
                      "COALESCE(SUM(error IS NOT NULL),0) FROM files WHERE missing=0").fetchone()
    return {"total": one[0], "bytes": one[1], "tagged": one[2], "errors": one[3], "kind": group("kind"),
            "source": group("source"), "rating": group("rating"), "category": group("category"), "date_source": group("date_source"),
            "year": sorted(group("substr(taken,1,4)"), reverse=True), "model": tagger.ready(),
            "taught": [list(r) for r in con.execute("SELECT taught,COUNT(*) FROM files WHERE taught IS NOT NULL GROUP BY 1")],
            "tools": bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))}


def file_tags(q):
    return [dict(r) for r in db.connect().execute(
        "SELECT t.name,ft.score FROM file_tags ft JOIN tags t ON t.id=ft.tag_id WHERE ft.file_id=? ORDER BY ft.score DESC", (int(q["id"]),))]


def tag_counts(q):
    """Every tag among the files matching the current filters, A to Z, with how many files have it."""
    where, args = rules.compile_conditions(q.get("conditions", []))
    return sorted([r[0], r[1]] for r in db.connect().execute(
        "SELECT t.name,c.n FROM (SELECT ft.tag_id,COUNT(*) n FROM file_tags ft WHERE ft.file_id IN "
        f"(SELECT f.id FROM files f WHERE {where}) GROUP BY ft.tag_id) c JOIN tags t ON t.id=c.tag_id", args))


def tag_search(q):
    return [r[0] for r in db.connect().execute(
        "SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.id WHERE instr(t.name,?)>0 GROUP BY t.id "
        "ORDER BY COUNT(*) DESC LIMIT 12", (str(q.get("text", "")).lower().replace(" ", "_"),))]


def teach(q):
    name = str(q.get("category") or "").strip()[:60].replace(",", "") or None
    if name and name.lower() in ("none", "unknown"):
        raise ValueError("Pick a different category name")
    with db.write_lock, db.connect() as con:
        con.executemany("UPDATE files SET taught=?,category=?,category_score=? WHERE id=?",
                        [(name, name, 1 if name else None, int(i)) for i in q["ids"]])
    return {"ok": True}


def favorite(q):
    with db.write_lock, db.connect() as con:
        con.executemany("UPDATE files SET favorite=? WHERE id=?", [(bool(q["on"]), int(i)) for i in q["ids"]])
    return {"ok": True}


def searches(_=None):
    row = db.connect().execute("SELECT value FROM settings WHERE key='searches'").fetchone()
    return json.loads(row[0]) if row else []


def save_search(q):
    """Remember a set of filters under a name. Reusing a name replaces it; no filters removes it."""
    name, conditions = str(q["name"]).strip()[:60], q.get("conditions") or []
    if not name:
        raise ValueError("Give the search a name")
    rules.compile_conditions(conditions)
    keep = [s for s in searches() if s["name"].lower() != name.lower()]
    if conditions:
        keep.append({"name": name, "conditions": conditions, "sort": q["sort"] if q.get("sort") in SORTS else "newest"})
    with db.write_lock, db.connect() as con:
        con.execute("INSERT OR REPLACE INTO settings VALUES('searches',?)", (json.dumps(sorted(keep, key=lambda s: s["name"].lower())),))
    return searches()


def plan(_):
    con = db.connect()
    b = con.execute("SELECT * FROM batches WHERE status='planned' ORDER BY id DESC LIMIT 1").fetchone()
    if not b:
        return None
    groups = {}
    for r in con.execute("SELECT m.file_id,m.src,m.dst,m.rule FROM moves m WHERE m.batch_id=? ORDER BY m.id", (b["id"],)):
        # When everything goes to one folder, what matters is where files come from.
        flat = r["rule"] == mover.EVERYTHING
        folder = os.path.dirname(r["src"]) if flat else os.path.relpath(os.path.dirname(r["dst"]), b["dest"])
        g = groups.setdefault(folder, {"folder": folder, "rule": r["rule"], "count": 0, "samples": []})
        g["count"] += 1
        if len(g["samples"]) < 8:
            g["samples"].append(r["file_id"])
    total = sum(g["count"] for g in groups.values())
    every = con.execute("SELECT COUNT(*) FROM files WHERE missing=0").fetchone()[0]
    return {"id": b["id"], "dest": b["dest"], "total": total, "staying": every - total,
            "flat": any(g["rule"] == mover.EVERYTHING for g in groups.values()),
            "groups": sorted(groups.values(), key=lambda g: g["folder"].lower())}


def history(_):
    con, out = db.connect(), []
    for b in con.execute("SELECT * FROM batches WHERE status<>'planned' ORDER BY id DESC"):
        c = dict(con.execute("SELECT status,COUNT(*) FROM moves WHERE batch_id=? GROUP BY 1", (b["id"],)).fetchall())
        notes = [dict(r) for r in con.execute("SELECT src,note FROM moves WHERE batch_id=? AND note IS NOT NULL LIMIT 50", (b["id"],))]
        out.append({**dict(b), "counts": c, "notes": notes})
    return out


def browse(_):
    """Windows' own folder picker, in a separate process so it cannot hang the server."""
    code = ("import tkinter as t;from tkinter import filedialog as f;r=t.Tk();r.withdraw();"
            "r.attributes('-topmost',1);import sys;sys.stdout.buffer.write(f.askdirectory(parent=r).encode())")
    p = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, creationflags=media.NO_WINDOW)
    if p.returncode:
        raise ValueError("The folder picker is not available here. Type or paste the path instead.")
    return {"path": os.path.normpath(p.stdout.decode()) if p.stdout else ""}


def not_while_moving():
    if job and job.running and job.name in CHANGES_FILES:
        raise ValueError(f"Wait for the current task to finish: {job.name}")


def rename(q):
    not_while_moving()
    return actions.rename(q)


def delete_now(q):
    """Delete one file right away, without the progress bar."""
    not_while_moving()
    return {"message": actions.delete([q["id"]], Job("Delete"))}


def cancel(_):
    if job:
        job.cancelled = True
    return {"ok": True}


def tag(_):
    if not tagger.ready():
        raise ValueError("Download the AI model first")
    return start("AI tagging", tagger.run)


API = {
    "job": lambda q: job.view() if job else None, "cancel": cancel, "stats": stats, "files": files,
    "tags": file_tags, "tag_search": tag_search, "tag_counts": tag_counts, "teach": teach, "rules": lambda q: rules.load(),
    "save_rules": lambda q: rules.save(q["rules"]) or {"ok": True},
    "reset_rules": lambda q: rules.save(rules.DEFAULT_RULES) or rules.load(),
    "scan": lambda q: start("Scan", scanner.scan, str(q["path"]).strip().strip('"')), "tag": tag,
    "download_model": lambda q: start("Model download", tagger.download),
    "learn": lambda q: start("Learning categories", tagger.learn),
    "preview": lambda q: start("Preview", mover.make_plan, str(q["dest"]).strip().strip('"'), rules.load()),
    "gather": lambda q: start("Preview", mover.gather_plan, str(q["dest"]).strip().strip('"'), bool(q.get("flatten")), bool(q.get("unreadable"))),
    "plan": plan, "apply": lambda q: start("Moving files", mover.apply, int(q["id"])),
    "undo": lambda q: start("Undo", mover.undo, int(q["id"])), "history": history,
    "find_dupes": lambda q: start("Duplicate search", dupes.find), "dupes": dupes.view, "mark_dupe": dupes.mark,
    "delete_dupes": lambda q: start("Removing duplicates", dupes.delete, str(q["kind"]), int(q["count"])), "deletions": dupes.log,
    "problems": problems.view, "problem_count": problems.count,
    "recheck": lambda q: start("Check again", problems.recheck, list(q["ids"])),
    "remove_problems": lambda q: start("Removing unreadable files", problems.remove, list(q["ids"])), "browse": browse, "reveal": actions.reveal,
    "open": actions.open_file, "open_with": actions.open_with, "copy": actions.copy, "delete_now": delete_now, "rename": rename, "searches": searches, "save_search": save_search, "favorite": favorite,
    "move_to": lambda q: start("Moving files", mover.move_to, list(q["ids"]), str(q["dest"]).strip().strip('"')),
    "delete_files": lambda q: start("Deleting files", actions.delete, list(q["ids"])),
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, body=b"", kind="application/json", **headers):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        """Refuse other host names, so a website cannot reach us via DNS tricks."""
        return self.headers.get("Host", "") in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(size) if size < 20_000_000 else b""
            # The token is only in our own page, so other sites cannot trigger moves.
            if not self.local() or not secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN):
                return self.send(403, b'{"error":"Reload this page"}')
            fn = API.get(self.path.removeprefix("/api/"))
            if not fn:
                return self.send(404, b'{"error":"Not found"}')
            self.send(200, json.dumps(fn(json.loads(body or b"{}"))).encode())
        except (ValueError, KeyError, TypeError) as e:
            self.send(400, json.dumps({"error": str(e)}).encode())
        except ConnectionError:
            pass
        except Exception as e:
            traceback.print_exc()
            self.send(500, json.dumps({"error": str(e)}).encode())
        finally:
            db.close()

    def do_GET(self):
        try:
            if not self.local():
                return self.send(403)
            u = urlparse(self.path)
            if u.path == "/":
                html = (STATIC / "index.html").read_text("utf-8").replace("__TOKEN__", TOKEN)
                return self.send(200, html.encode(), "text/html; charset=utf-8", Cache_Control="no-store", X_Frame_Options="DENY")
            m = re.fullmatch(r"/(thumb|media)/(\d+)", u.path)
            same = self.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none")
            row = m and same and db.connect().execute("SELECT * FROM files WHERE id=?", (int(m[2]),)).fetchone()
            if not row:
                return self.send(404)
            self.thumb(row) if m[1] == "thumb" else self.media(row["path"])
        except ConnectionError:
            pass
        except Exception:
            try:
                self.send(404)
            except ConnectionError:
                pass
        finally:
            db.close()

    def thumb(self, row):
        out = db.DATA / "thumbs" / f"{row['id'] % 256:02x}" / f"{row['id']}-{row['mtime_ns']}.jpg"
        if not out.exists():
            with thumbs:
                media.thumbnail(row["path"], row["kind"], row["duration"], out)
        # Always revalidate: file numbers are reused if the library is rebuilt.
        tag = f'"{row["mtime_ns"]}-{row["size"]}"'
        if self.headers.get("If-None-Match") == tag:
            return self.send(304, ETag=tag, Cache_Control="private, no-cache")
        self.send(200, out.read_bytes(), "image/jpeg", ETag=tag, Cache_Control="private, no-cache")

    def media(self, path):
        """Serve the original, with range support so videos can seek."""
        kind = mimetypes.guess_type(path)[0] or "image/jpeg"
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            a, b, code = 0, size - 1, 200
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if m and (m[1] or m[2]) and size:
                if m[1]:
                    a, b = int(m[1]), min(int(m[2] or b), b)
                else:
                    a = max(0, size - int(m[2]))
                code = 206
                if a > b:
                    return self.send(416, Content_Range=f"bytes */{size}")
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(b - a + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("X-Content-Type-Options", "nosniff")
            if code == 206:
                self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
            self.end_headers()
            f.seek(a)
            left = b - a + 1
            while left > 0 and (chunk := f.read(min(1 << 18, left))):
                self.wfile.write(chunk)
                left -= len(chunk)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False      # on Windows, reuse would let two copies run at once


def main():
    try:
        srv = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Port {PORT} is busy. Media Manager may already be running: http://127.0.0.1:{PORT}")
        webbrowser.open(f"http://127.0.0.1:{PORT}")
        return
    try:
        backup.daily()
    except (OSError, sqlite3.Error) as e:
        print(f"Could not back up the library: {e}")
    db.init()
    scanner.refresh_sources()
    mover.recover()
    print(f"Media Manager is running at http://127.0.0.1:{PORT}\nKeep this window open. Press Ctrl+C to stop.")
    if "--no-browser" not in sys.argv:
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        if job and job.running:
            print("Finishing the current file, then stopping...")
            job.cancelled = True


if __name__ == "__main__":
    main()

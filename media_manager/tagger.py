"""Local AI tagging, plus categories learned from the user's own examples.

Everything runs on this PC. The network is used only by download(), which
fetches the model once, when the user asks for it.
"""
import csv, hashlib, json, queue, threading, urllib.request
from concurrent.futures import ThreadPoolExecutor
import numpy as np
from . import db, media, similar

REPO = "SmilingWolf/wd-eva02-large-tagger-v3"
REVISION = "b25b82a03f7282e41aa2f257a52c7583b710bd1c"
FILES = {   # name: (bytes, sha256)
    "config.json": (634, None),
    "selected_tags.csv": (308468, None),
    "model.safetensors": (1260796004, "74f05b0aad869d9f91fbc597bc8d157d98abdead573d5c23509a195dbb8a7ef5"),
}
GENERAL, CHARACTER = 0.35, 0.75
BATCH = 16


def ready():
    return all((db.MODEL_DIR / n).is_file() and (db.MODEL_DIR / n).stat().st_size == s for n, (s, _) in FILES.items())


def download(job):
    db.MODEL_DIR.mkdir(parents=True, exist_ok=True)
    job.total, job.unit = sum(s for s, _ in FILES.values()), "bytes"
    job.message = "Downloading the AI model"
    for name, (size, sha) in FILES.items():
        out = db.MODEL_DIR / name
        if out.is_file() and out.stat().st_size == size:
            job.done += size
            continue
        tmp, h = out.with_name(name + ".part"), hashlib.sha256()
        req = urllib.request.Request(f"https://huggingface.co/{REPO}/resolve/{REVISION}/{name}",
                                     headers={"User-Agent": "python-urllib"})
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
            while chunk := r.read(1 << 20):
                if job.cancelled:
                    return "Stopped"
                f.write(chunk)
                h.update(chunk)
                job.done += len(chunk)
        if tmp.stat().st_size != size or (sha and h.hexdigest() != sha):
            tmp.unlink()
            raise ValueError(f"{name} did not match its published checksum, so it was discarded")
        tmp.replace(out)
    return "AI model is ready"


def prepare(im):
    """Pad to a white square, 448px, BGR, scaled to -1..1: what the model was trained on."""
    from PIL import Image
    side = max(im.size)
    sq = Image.new("RGB", (side, side), "white")
    sq.paste(im, ((side - im.width) // 2, (side - im.height) // 2))
    a = np.asarray(sq.resize((448, 448), Image.BICUBIC), dtype=np.float32)
    return (a[:, :, ::-1].transpose(2, 0, 1) / 127.5 - 1).astype(np.float16)


class Model:
    def __init__(self):
        import timm, torch
        from safetensors.torch import load_file
        self.torch = torch
        self.dev = "cuda" if torch.cuda.is_available() else "cpu"
        self.dtype = torch.float16 if self.dev == "cuda" else torch.float32
        cfg = json.loads((db.MODEL_DIR / "config.json").read_text())
        net = timm.create_model(cfg["architecture"], num_classes=cfg["num_classes"], **cfg.get("model_args", {}))
        net.load_state_dict(load_file(db.MODEL_DIR / "model.safetensors"))
        self.net = net.to(self.dev, self.dtype).eval()
        with open(db.MODEL_DIR / "selected_tags.csv", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.names = [r["name"].lower() for r in rows]
        self.cat = np.array([int(r["category"]) for r in rows])

    def __call__(self, x):
        t = self.torch
        try:
            with t.inference_mode():
                emb = self.net.forward_head(self.net.forward_features(
                    t.from_numpy(x).to(self.dev, self.dtype)), pre_logits=True)
                return t.sigmoid(self.net.get_classifier()(emb).float()).cpu().numpy(), emb.float().cpu().numpy()
        except t.cuda.OutOfMemoryError:
            t.cuda.empty_cache()
            if len(x) == 1:
                raise RuntimeError("The graphics card is out of memory. Close ComfyUI or games and try again.")
        half = len(x) // 2
        a, b = self(x[:half]), self(x[half:])
        return np.concatenate([a[0], b[0]]), np.concatenate([a[1], b[1]])


def summarise(names, cat, probs, embs):
    """Merge the frames of one file into tags, rating, character and embedding."""
    best, mean = probs.max(0), probs.mean(0)
    r = np.where(cat == 9)[0]
    rating = names[r[mean[r].argmax()]]
    chars = np.where((cat == 4) & (best >= CHARACTER))[0]
    keep = np.concatenate([np.where((cat == 0) & (best >= GENERAL))[0], chars])
    character = names[chars[best[chars].argmax()]] if len(chars) else None
    e = embs.mean(0)
    e = e / (np.linalg.norm(e) or 1)
    return [(names[i], round(float(best[i]), 3)) for i in keep], rating, character, e.astype(np.float16).tobytes()


def run(job, model_factory=Model):
    con = db.connect()
    todo = con.execute("SELECT id,path,kind,duration FROM files WHERE tagged=0 AND missing=0 AND error IS NULL "
                       "ORDER BY id").fetchall()
    job.total, job.message = len(todo), "Loading the AI model"
    if not todo:
        return "Everything is already tagged"
    model = model_factory()
    job.message = "Tagging"
    ids = {r["name"]: r["id"] for r in con.execute("SELECT id,name FROM tags")}
    q, stop = queue.Queue(maxsize=64), threading.Event()

    def put(item):
        while not stop.is_set():
            try:
                return q.put(item, timeout=0.5)
            except queue.Full:
                pass

    def load(r):
        if stop.is_set():
            return
        try:
            x = np.stack([prepare(i) for i in media.frames(r["path"], r["kind"], r["duration"])])
            put((r["id"], x, None))
        except Exception as e:
            put((r["id"], None, f"{type(e).__name__}: {e}"[:300]))

    def store(group):
        good = [g for g in group if g[1] is not None]
        results = []
        if good:
            xs = np.concatenate([g[1] for g in good])
            parts = [model(xs[i:i + BATCH]) for i in range(0, len(xs), BATCH)]
            probs, embs = (np.concatenate(p) for p in zip(*parts))
            at = 0
            for fid, x, _ in good:
                results.append((fid, *summarise(model.names, model.cat, probs[at:at + len(x)], embs[at:at + len(x)])))
                at += len(x)
        with db.write_lock, con:
            for fid, tags, rating, character, emb in results:
                for name, _ in tags:
                    if name not in ids:
                        con.execute("INSERT OR IGNORE INTO tags(name) VALUES(?)", (name,))
                        ids[name] = con.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()[0]
                con.execute("DELETE FROM file_tags WHERE file_id=?", (fid,))
                con.executemany("INSERT INTO file_tags VALUES(?,?,?)", [(fid, ids[n], s) for n, s in tags])
                con.execute("UPDATE files SET tagged=1,rating=?,character=?,embedding=? WHERE id=?",
                            (rating, character, emb, fid))
            for fid, x, err in group:
                if x is None:
                    con.execute("UPDATE files SET error=?,problem=NULL WHERE id=?", (err, fid))
                    job.errors += 1
        similar.reset()
        job.done += len(group)

    pool = ThreadPoolExecutor(10)
    try:
        for r in todo:
            pool.submit(load, r)
        group = []
        while job.done + len(group) < len(todo) and not job.cancelled:
            try:
                group.append(q.get(timeout=0.5))
            except queue.Empty:
                continue
            if len(group) >= BATCH or job.done + len(group) == len(todo):
                store(group)
                group = []
    finally:
        stop.set()
        pool.shutdown(wait=True, cancel_futures=True)
    note = learn(job) if not job.cancelled else ""
    return (f"{'Stopped. ' if job.cancelled else ''}{job.done - job.errors:,} files tagged, {job.errors:,} unreadable. {note}").strip()


MIN_EXAMPLES, CONFIDENT = 5, 0.8


def learn(job):
    """Fit a small classifier on the user's examples and apply it to everything tagged."""
    con = db.connect()
    rows = con.execute("SELECT taught,embedding FROM files WHERE taught IS NOT NULL AND embedding IS NOT NULL").fetchall()
    counts = {}
    for r in rows:
        counts[r["taught"]] = counts.get(r["taught"], 0) + 1
    names = sorted(n for n, c in counts.items() if c >= MIN_EXAMPLES)
    with db.write_lock, con:
        con.execute("UPDATE files SET category=taught, category_score=CASE WHEN taught IS NULL THEN NULL ELSE 1 END")
    if len(names) < 2:
        return f"Teach at least two categories with {MIN_EXAMPLES} examples each to have the rest sorted for you." if counts else ""
    vec = lambda b: np.frombuffer(b, dtype=np.float16).astype(np.float32)
    rows = [r for r in rows if r["taught"] in names]
    X, y = np.stack([vec(r["embedding"]) for r in rows]), np.array([names.index(r["taught"]) for r in rows])
    mu = X.mean(0)
    scale = (X - mu).std() or 1
    Z = np.c_[(X - mu) / scale, np.ones(len(X))]
    Y = np.eye(len(names), dtype=np.float32)[y]
    weight = (1 / np.bincount(y, minlength=len(names)))[y][:, None] / len(names)   # balance uneven categories
    W = np.zeros((Z.shape[1], len(names)), dtype=np.float32)
    step = 1 / (0.5 * (Z ** 2).sum(1).max() + 0.01)

    def soft(z):
        p = np.exp(z - z.max(1, keepdims=True))
        return p / p.sum(1, keepdims=True)
    for _ in range(500):
        W -= step * (Z.T @ ((soft(Z @ W) - Y) * weight) + 0.001 * W)
    cur = con.execute("SELECT id,embedding FROM files WHERE taught IS NULL AND embedding IS NOT NULL")
    updates = []
    while chunk := cur.fetchmany(5000):
        E = np.stack([vec(r["embedding"]) for r in chunk])
        P = soft(np.c_[(E - mu) / scale, np.ones(len(E))] @ W)
        for r, p in zip(chunk, P):
            if p.max() >= CONFIDENT:
                updates.append((names[int(p.argmax())], float(p.max()), r["id"]))
    with db.write_lock, con:
        con.executemany("UPDATE files SET category=?,category_score=? WHERE id=?", updates)
    return f"{len(updates):,} files matched to your categories"

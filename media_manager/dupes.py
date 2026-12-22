"""Find copies of the same picture, and send unwanted ones to the Recycle Bin.

Being wrong costs someone a picture, so matching is strict and works in two steps:
 1. fingerprints() finds candidate pairs cheaply. It may suggest too many.
 2. same_picture() lines a pair up at full detail and looks for any *local*
    difference. One small changed spot is enough to reject a pair, however alike
    the rest is. Compression damage is told apart from edits by re-compressing the
    better copy with the other file's settings and seeing whether that explains it.
Animations and videos only match when the files are byte-for-byte identical.
"""
import ctypes, hashlib, io, os, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import numpy as np
from PIL import Image, ImageOps, JpegImagePlugin
from . import db, media

LIMIT = 5.5            # largest local difference (0-255) still put down to resizing and compression
HOPELESS = 26          # beyond this no re-compression could explain it
MAX_SIDE = 2048        # detail level for comparison
MIN_SIDE = 300         # smaller copies hold too little detail to rule out an edit
MAX_SHRINK = 4
SIG = 16


class Unsuitable(ValueError):
    pass


def _open(path):
    """RGBA pixels at full size, plus how the file was compressed."""
    with Image.open(path) as im:
        if getattr(im, "is_animated", False):
            raise Unsuitable("animated")
        if im.mode[0] in "IF":
            raise Unsuitable("high bit depth")       # converting would clip and hide differences
        how = None
        if im.format in ("JPEG", "MPO"):
            sampling = JpegImagePlugin.get_sampling(im)
            how = {"format": "JPEG", "qtables": im.quantization, "subsampling": sampling if sampling >= 0 else 2}
        elif im.format in ("WEBP", "AVIF"):
            how = {"format": im.format}
        return ImageOps.exif_transpose(im).convert("RGBA"), how


def signature(path):
    im, _ = _open(path)
    im.thumbnail((256, 256), Image.BOX, reducing_gap=None)
    return np.asarray(im.resize((SIG, SIG), Image.BOX), np.uint8).tobytes()


def _ycc(im):
    """Brightness, two colour channels and transparency."""
    a = np.asarray(im, np.float32)
    r, g, b, t = a[..., 0], a[..., 1], a[..., 2], a[..., 3]
    y = 0.299 * r + 0.587 * g + 0.114 * b
    return y, (b - y) * 0.564, (r - y) * 0.713, t


def _worst(d, n):
    """Largest average difference over any n-by-n patch, on two overlapping grids each way."""
    best = 0.0
    for oy in (0, n // 2):
        for ox in (0, n // 2):
            e = d[oy:, ox:]
            h, w = e.shape[0] // n * n, e.shape[1] // n * n
            if h and w:
                best = max(best, float(np.abs(e[:h, :w].reshape(h // n, n, w // n, n).mean((1, 3))).max()))
    return best


def difference(a, b):
    """How visible the most visible local difference is. 0 means none."""
    A, B = _ycc(a), _ycc(b)
    worst = max(_worst(A[0] - B[0], 8), _worst(A[3] - B[3], 8))
    return worst if worst > HOPELESS else max(worst, _worst(A[1] - B[1], 16), _worst(A[2] - B[2], 16))


def _recompress(im, how, quality=None):
    buf = io.BytesIO()
    opts = dict(how)
    if quality:
        opts["quality"] = quality
    im.convert("RGB").save(buf, **opts)
    out = Image.open(io.BytesIO(buf.getvalue())).convert("RGB")
    out.putalpha(im.getchannel("A"))
    return out


def aligned(w1, h1, w2, h2):
    """True if one size is the other scaled, allowing only for rounding. Rules out crops."""
    if w1 * h1 > w2 * h2:
        w1, h1, w2, h2 = w2, h2, w1, h1
    return abs(h1 - h2 * w1 / w2) <= 1.01 or abs(w1 - w2 * h1 / h2) <= 1.01


def same_picture(p1, p2):
    a, ha = _open(p1)
    b, hb = _open(p2)
    if a.width * a.height > b.width * b.height:
        a, b, ha, hb = b, a, hb, ha                  # a is the smaller
    if not aligned(*a.size, *b.size):
        return False
    if a.size != b.size and (min(a.size) < MIN_SIDE or b.width > a.width * MAX_SHRINK):
        return False
    if a.size == b.size and not ha and not hb:       # both lossless: nothing excuses a difference
        return int(np.abs(np.asarray(a, np.int16) - np.asarray(b, np.int16)).max()) <= 2
    original = a.size
    if max(a.size) > MAX_SIDE:
        k = MAX_SIDE / max(a.size)
        size = (max(1, round(a.width * k)), max(1, round(a.height * k)))
        a, b = a.resize(size, Image.LANCZOS), b.resize(size, Image.LANCZOS)
        filters, ha, hb = [None], None, None         # codec settings no longer line up
    else:
        filters = [None] if a.size == b.size else [Image.LANCZOS, Image.BICUBIC, Image.BOX]
    lossy_b = hb if b.size == a.size == original else None
    for f in filters:
        # Each pass asks: would shrinking b this way, then saving it like a, give a?
        c = b if f is None else b.resize(a.size, f)
        d = difference(a, c)
        if d <= LIMIT:
            return True
        if d > HOPELESS:
            return False
        for how, target, other in ((ha, a, c), (lossy_b, c, a)):
            if not how:
                continue
            for q in ((None,) if how["format"] == "JPEG" else (90, 80, 75, 60)):
                try:
                    if difference(target, _recompress(other, how, q)) <= LIMIT:
                        return True
                except (OSError, ValueError):
                    break
    return False


def _sha(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").digest()


def _fresh(r):
    try:
        st = os.stat(r["path"])
        return st.st_size == r["size"] and st.st_mtime_ns == r["mtime_ns"]
    except OSError:
        return False


def _cached(con, job, column, rows, fn, label):
    """Compute fn(path) for each row, remembering results between runs."""
    have = {r[0]: r[1] for r in con.execute(
        f"SELECT p.file_id,p.{column} FROM prints p JOIN files f ON f.id=p.file_id "
        f"WHERE p.{column} IS NOT NULL AND p.size=f.size AND p.mtime_ns=f.mtime_ns")}
    todo = [r for r in rows if r["id"] not in have]
    job.message, job.done, job.total = label, 0, len(todo)

    def one(r):
        if job.cancelled:
            return None
        try:
            return fn(r["path"]) if _fresh(r) else None
        except Unsuitable:
            return b""                               # remembered, never compared
        except Exception:
            if column == "sig":
                try:                                 # e.g. HEIC: fine, just not comparable here
                    media.load_image(r["path"])
                except Exception as e:
                    bad.append((f"{type(e).__name__}: {e}"[:300], r["id"]))
            return None
    bad = []
    with ThreadPoolExecutor(10) as pool:
        for i in range(0, len(todo), 200):
            if job.cancelled:
                break
            part = todo[i:i + 200]
            out = [(r, v) for r, v in zip(part, pool.map(one, part)) if v is not None]
            with db.write_lock, con:
                con.executemany("DELETE FROM prints WHERE file_id=? AND (size<>? OR mtime_ns<>?)",
                                [(r["id"], r["size"], r["mtime_ns"]) for r, _ in out])
                con.executemany(f"INSERT INTO prints(file_id,size,mtime_ns,{column}) VALUES(?,?,?,?) "
                                f"ON CONFLICT(file_id) DO UPDATE SET {column}=excluded.{column}",
                                [(r["id"], r["size"], r["mtime_ns"], v) for r, v in out])
            have.update((r["id"], v) for r, v in out)
            job.done += len(part)
    if bad:                                          # list them under Unreadable
        with db.write_lock, con:
            con.executemany("UPDATE files SET error=?,problem=NULL WHERE id=? AND error IS NULL", bad)
        job.errors += len(bad)
    return have


def candidates(sigs, sizes, job=None):
    """Pairs whose fingerprints nearly agree, as index pairs."""
    n = len(sigs)
    S = sigs.reshape(n, -1).astype(np.int16)
    mean = S.reshape(n, -1, 4).mean((1, 2))
    order = np.argsort(mean, kind="stable")
    S, mean = S[order], mean[order]
    W, H = sizes[order, 0].astype(np.float64), sizes[order, 1].astype(np.float64)
    coarse = S.reshape(n, 4, 4, 4, 4, 4).mean((2, 4)).reshape(n, -1).astype(np.float32)
    ends = np.searchsorted(mean, mean + 2.0, side="right")
    pairs = []
    for i in range(n):
        if job and i % 500 == 0:
            job.done = i
            if job.cancelled:
                break
        a, b = i + 1, ends[i]
        if a >= b:
            continue
        w, h = W[a:b], H[a:b]
        small_w, small_h = np.minimum(w, W[i]), np.minimum(h, H[i])
        big_w, big_h = np.maximum(w, W[i]), np.maximum(h, H[i])
        near = np.nonzero((np.abs(small_h - big_h * small_w / big_w) <= 1.5) | (np.abs(small_w - big_w * small_h / big_h) <= 1.5))[0] + a
        if len(near):
            near = near[np.abs(coarse[near] - coarse[i]).max(1) <= 6]
        if len(near):
            near = near[np.abs(S[near] - S[i]).max(1) <= 16]
            pairs += [(int(order[i]), int(order[j])) for j in near]
    return pairs


def _rank(r):
    """Best copy first: most pixels, then lossless, then largest file, then a known source, then oldest."""
    lossy = r["path"].rsplit(".", 1)[-1].lower() not in ("png", "bmp", "tif", "tiff")
    return (-(r["width"] or 0) * (r["height"] or 0), lossy, -r["size"], r["source"] == "Unknown", r["taken"] or "9", len(r["path"]), r["id"])


def _star(rows, edges, check):
    """Split linked files into groups where every member was compared with the one being kept.

    Chains (A like B, B like C) are never trusted: small differences could add up.
    """
    groups, left = [], sorted(rows, key=_rank)
    while left:
        keep, rest, members = left[0], [], []
        for r in left[1:]:
            pair = (min(keep["id"], r["id"]), max(keep["id"], r["id"]))
            (members if pair in edges and check(keep, r) else rest).append(r)
        if members:
            groups.append((keep, members))
        left = rest
    return groups


def find(job):
    con = db.connect()
    rows = [dict(r) for r in con.execute("SELECT id,path,kind,size,mtime_ns,width,height,source,taken FROM files "
                                         "WHERE missing=0 AND error IS NULL AND size>0")]
    sizes = {}
    for r in rows:
        sizes.setdefault(r["size"], []).append(r)
    shas = _cached(con, job, "sha", [r for g in sizes.values() if len(g) > 1 for r in g], _sha, "Checking for identical files")
    if job.cancelled:
        return "Stopped. Nothing was changed."
    same, copies = {}, {}
    for r in rows:
        if r["id"] in shas:
            same.setdefault((r["size"], shas[r["id"]]), []).append(r)
    skip = set()
    for g in same.values():
        g.sort(key=_rank)
        copies[g[0]["id"]] = g[1:]
        skip |= {r["id"] for r in g[1:]}

    pics = [r for r in rows if r["kind"] == "image" and r["id"] not in skip and r["width"] and r["height"]]
    sigs = _cached(con, job, "sig", pics, signature, "Fingerprinting pictures")
    if job.cancelled:
        return "Stopped. Search again to continue; finished fingerprints are kept."
    pics = [r for r in pics if len(sigs.get(r["id"], b"")) == SIG * SIG * 4]
    job.message, job.done, job.total = "Looking for possible matches", 0, len(pics)
    edges = {}
    if len(pics) > 1:
        S = np.frombuffer(b"".join(sigs[r["id"]] for r in pics), np.uint8)
        S = S.reshape(len(pics), -1)
        for i, j in candidates(S, np.array([(r["width"], r["height"]) for r in pics]), job):
            a, b = pics[i]["id"], pics[j]["id"]
            edges[(min(a, b), max(a, b))] = True
    byid, parent = {r["id"]: r for r in pics}, {}

    def root(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a, b in edges:
        parent[root(a)] = root(b)
    linked = {}
    for x in list(parent):
        linked.setdefault(root(x), []).append(byid[x])
    job.message, job.done, job.total = "Comparing pictures in detail", 0, sum(map(len, linked.values()))

    def check(a, b):
        if job.cancelled:
            return False
        try:
            return same_picture(a["path"], b["path"])
        except Exception:
            return False
    groups, used = [], set()
    with ThreadPoolExecutor(8) as pool:
        for part, result in zip(linked.values(), pool.map(lambda g: _star(g, edges, check), linked.values())):
            for keep, members in result:
                out = [(keep, "keep")] + [(c, "exact") for c in copies.get(keep["id"], [])]
                for m in members:
                    out += [(x, "picture") for x in [m, *copies.get(m["id"], [])]]
                groups.append(out)
                used |= {x["id"] for x, _ in out}
            job.done += len(part)
    if job.cancelled:
        return "Stopped. Nothing was changed."
    for k, c in copies.items():
        if c and k not in used:
            keep = next(g[0] for g in same.values() if g[0]["id"] == k)
            groups.append([(keep, "keep")] + [(x, "exact") for x in c])
    with db.write_lock, con:
        con.execute("DELETE FROM dupes")
        for n, g in enumerate(groups, 1):
            kind = "picture" if any(m == "picture" for _, m in g) else "exact"
            con.executemany("INSERT INTO dupes(group_id,file_id,kind,match,keep) VALUES(?,?,?,?,?)",
                            [(n, r["id"], kind, m, m == "keep") for r, m in g])
    extra = sum(len(g) - 1 for g in groups)
    note = f". {job.errors:,} unreadable files were left out (see Unreadable)" if job.errors else ""
    return (f"{len(groups):,} pictures have copies, {extra:,} extra files" if groups else "No duplicates found") + note


# --- review and deletion ---------------------------------------------------

LIVE = ("SELECT d.group_id FROM dupes d JOIN files f ON f.id=d.file_id WHERE f.missing=0 AND (?='all' OR d.kind=?) "
        "GROUP BY d.group_id HAVING COUNT(*)>1 AND SUM(d.keep)>0")


def view(q):
    con, kind = db.connect(), q.get("kind", "all")
    ids = [r[0] for r in con.execute(LIVE + " ORDER BY COUNT(*) DESC,d.group_id", (kind, kind))]
    off = max(0, int(q.get("offset", 0)))
    groups = []
    for g in ids[off:off + 30]:
        groups.append({"id": g, "files": [dict(r) for r in con.execute(
            "SELECT f.id,f.path,f.name,f.kind,f.size,f.width,f.height,f.duration,f.taken,f.source,d.match,d.keep FROM dupes d "
            "JOIN files f ON f.id=d.file_id WHERE d.group_id=? AND f.missing=0 ORDER BY d.match<>'keep',d.match,f.id", (g,))]})
    n, size = con.execute(f"SELECT COUNT(*),COALESCE(SUM(f.size),0) FROM dupes d JOIN files f ON f.id=d.file_id "
                          f"WHERE f.missing=0 AND d.keep=0 AND d.group_id IN ({LIVE})", (kind, kind)).fetchone()
    return {"groups": groups, "total": len(ids), "marked": n, "bytes": size}


def mark(q):
    """Choose which copies stay. A group always keeps at least one."""
    g, con = int(q["group"]), db.connect()
    with db.write_lock, con:
        if q.get("all"):
            con.execute("UPDATE dupes SET keep=1 WHERE group_id=?", (g,))
            return {"ok": True}
        if not q["keep"] and not con.execute("SELECT 1 FROM dupes d JOIN files f ON f.id=d.file_id WHERE d.group_id=? AND d.keep=1 "
                                             "AND f.missing=0 AND d.file_id<>?", (g, int(q["file"]))).fetchone():
            raise ValueError("At least one copy has to stay. Mark another one to keep first.")
        con.execute("UPDATE dupes SET keep=? WHERE group_id=? AND file_id=?", (bool(q["keep"]), g, int(q["file"])))
    return {"ok": True}


def recycle(path):
    """Send one file to the Recycle Bin. Refuses anything that would be permanent."""
    path = os.path.abspath(path)
    if len(path) > 259:
        raise OSError("path is too long for the Recycle Bin")
    if ctypes.windll.kernel32.GetDriveTypeW(os.path.splitdrive(path)[0] + "\\") != 3:
        raise OSError("this drive has no Recycle Bin")

    class Op(ctypes.Structure):
        _fields_ = [("hwnd", ctypes.c_void_p), ("func", ctypes.c_uint), ("src", ctypes.c_wchar_p), ("dst", ctypes.c_wchar_p),
                    ("flags", ctypes.c_ushort), ("aborted", ctypes.c_int), ("maps", ctypes.c_void_p), ("title", ctypes.c_wchar_p)]
    # Undoable, quiet, but Windows still asks before deleting anything it cannot recycle.
    names = ctypes.create_unicode_buffer(path + "\0")
    op = Op(None, 3, ctypes.cast(names, ctypes.c_wchar_p), None, 0x0040 | 0x0010 | 0x0004 | 0x0400 | 0x4000, 0, None, None)
    for _ in range(2):                                   # Windows itself waits about a second each time
        code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if code != 32 or not os.path.exists(path):       # 32: still open, perhaps in our own viewer
            break
        time.sleep(0.25)
    if code == 32:
        raise OSError("another program is using this file")
    if code or op.aborted or os.path.exists(path):
        raise OSError(f"Windows could not recycle it (code {code})")


def delete(kind, expected, job):
    """Recycle every copy marked for removal, rechecking each one first."""
    con = db.connect()
    rows = con.execute(f"SELECT d.group_id,d.keep,f.* FROM dupes d JOIN files f ON f.id=d.file_id WHERE f.missing=0 "
                       f"AND d.group_id IN ({LIVE}) ORDER BY d.group_id", (kind, kind)).fetchall()
    groups = {}
    for r in rows:
        groups.setdefault(r["group_id"], ([], []))[0 if r["keep"] else 1].append(r)
    job.total, job.message = sum(len(d) for _, d in groups.values()), "Moving copies to the Recycle Bin"
    if job.total != expected:
        raise ValueError("The selection changed since you confirmed. Check it and try again.")
    when, freed = datetime.now().isoformat(sep=" ", timespec="seconds"), 0
    for keep, drop in groups.values():
        for r in drop:
            if job.cancelled:
                break
            note = None
            try:
                safe = [k for k in keep if _fresh(k)]
                if not safe:
                    raise OSError("the copy to keep is missing or changed")
                if not _fresh(r):
                    raise OSError("file changed since the search")
                if any(os.path.samefile(k["path"], r["path"]) for k in safe):
                    raise OSError("this is the same file as the one being kept, seen through another folder")
                recycle(r["path"])
                freed += r["size"]
            except OSError as e:
                note = str(e)[:300]
                job.errors += 1
            with db.write_lock, con:
                if note is None:
                    con.execute("UPDATE files SET missing=1 WHERE id=?", (r["id"],))
                    con.execute("DELETE FROM dupes WHERE file_id=?", (r["id"],))
                con.execute("INSERT INTO deletions(created,path,kept,size,note) VALUES(?,?,?,?,?)",
                            (when, r["path"], keep[0]["path"], r["size"], note))
            job.done += 1
    return (f"{'Stopped. ' if job.cancelled else ''}{job.done - job.errors:,} copies moved to the Recycle Bin ({freed / 1e6:,.1f} MB)"
            + (f", {job.errors:,} skipped (see History)" if job.errors else ""))


def log(_):
    con = db.connect()
    return [{**dict(b), "files": [dict(r) for r in con.execute(
        "SELECT path,kept,note FROM deletions WHERE created=? ORDER BY note IS NULL,id LIMIT 200", (b["created"],))]}
        for b in con.execute("SELECT created,SUM(note IS NULL) deleted,SUM(note IS NOT NULL) skipped,"
                             "SUM(CASE WHEN note IS NULL THEN size ELSE 0 END) bytes FROM deletions GROUP BY created ORDER BY created DESC")]

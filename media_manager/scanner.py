"""Walk folders and index what is there. Read-only; safe to stop and rerun."""
import os, stat
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from . import db, media, sources

SKIP_DIRS = {"$recycle.bin", "system volume information", "node_modules", ".git", ".venv", "windows",
             "program files", "program files (x86)", "appdata"}
CLOUD_ONLY = 0x00400000 | 0x00001000     # reading these would trigger a cloud download


def walk(root, denied=None):
    own = str(db.APP).lower()
    for d, dirs, names in os.walk(root, onerror=denied and (lambda e: denied.append(e.filename))):
        dirs[:] = [x for x in dirs if x.lower() not in SKIP_DIRS and os.path.join(d, x).lower() != own]
        for n in names:
            ext = n.rsplit(".", 1)[-1].lower() if "." in n else ""
            if ext not in media.IMAGE and ext not in media.VIDEO:
                continue
            p = os.path.join(d, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and not getattr(st, "st_file_attributes", 0) & CLOUD_ONLY:
                yield p, ext, st


def _inspect(item):
    path, ext, st = item
    p = Path(path)
    src, named = sources.identify(p.name)
    try:
        info, err = media.details(path, ext), None
    except Exception as e:
        info, err = {"kind": "video" if ext in media.VIDEO else "image"}, f"{type(e).__name__}: {e}"[:300]
    # A photo's own timestamp wins, then the ID in the filename, then video metadata.
    exif = info.get("taken") if info["kind"] != "video" else None
    for taken, why in ((exif, "photo metadata"), (named, "filename"), (info.get("taken"), "video metadata"),
                       (datetime.fromtimestamp(min(st.st_mtime, st.st_ctime) if st.st_mtime <= 0 else st.st_mtime),
                        "file modified date")):
        if taken:
            break
    if info.get("camera") and not src:
        src = "Camera"
    return (path, str(p.parent), p.name, ext, info["kind"], st.st_size, st.st_mtime_ns, info.get("width"),
            info.get("height"), info.get("duration"), taken.isoformat(sep=" ", timespec="seconds"), why,
            src or "Unknown", info.get("camera"), info.get("gps"), err)


UPSERT = """INSERT INTO files(path,folder,name,ext,kind,size,mtime_ns,width,height,duration,taken,date_source,
  source,camera,gps,error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
  ON CONFLICT(path) DO UPDATE SET folder=excluded.folder,name=excluded.name,ext=excluded.ext,kind=excluded.kind,
  size=excluded.size,mtime_ns=excluded.mtime_ns,width=excluded.width,height=excluded.height,
  duration=excluded.duration,taken=excluded.taken,date_source=excluded.date_source,source=excluded.source,
  camera=excluded.camera,gps=excluded.gps,error=excluded.error,missing=0,tagged=0,embedding=NULL,problem=NULL"""


def scan(root, job):
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        raise ValueError(f"Folder not found: {root}")
    con = db.connect()
    prefix = root.rstrip("\\/") + os.sep
    # Compare in Python: LIKE would treat "_" in folder names as a wildcard.
    known = {r["path"].lower(): r for r in con.execute("SELECT id,path,size,mtime_ns,missing FROM files")
             if r["path"].lower().startswith(prefix.lower())}
    job.message = "Listing files"
    seen, todo, back, denied = set(), [], [], []
    for item in walk(root, denied):
        if job.cancelled:
            return "Stopped"
        key = item[0].lower()
        seen.add(key)
        k = known.get(key)
        if k is None or k["size"] != item[2].st_size or k["mtime_ns"] != item[2].st_mtime_ns:
            todo.append(item)
        elif k["missing"]:
            back.append((k["id"],))
        job.message = f"Listing files: {len(seen):,} found"
    gone = [(r["id"],) for key, r in known.items() if key not in seen]
    with db.write_lock, con:
        con.executemany("UPDATE files SET missing=1 WHERE id=?", gone)
        con.executemany("UPDATE files SET missing=0 WHERE id=?", back)
    job.total, job.message = len(todo), "Reading file details"
    with ThreadPoolExecutor(12) as pool:
        for i in range(0, len(todo), 400):
            if job.cancelled:
                return f"Stopped after {job.done:,} files. Scan again to continue."
            rows = list(pool.map(_inspect, todo[i:i + 400]))
            with db.write_lock, con:
                con.executemany(UPSERT, rows)
            job.done += len(rows)
            job.errors += sum(1 for r in rows if r[-1])
    return (f"{len(seen):,} files found, {len(todo):,} new or changed, {job.errors:,} unreadable"
            + (f". {len(denied):,} folders could not be opened: {'; '.join(denied[:3])}" if denied else ""))


def refresh_sources():
    """Bring libraries scanned by an older version in line with today's source names."""
    con = db.connect()
    old = con.execute(f"SELECT id,name FROM files WHERE source NOT IN ({','.join('?' * len(sources.NAMES))})", sources.NAMES).fetchall()
    with db.write_lock, con:
        con.executemany("UPDATE files SET source=? WHERE id=?", [(sources.identify(r["name"])[0] or "Unknown", r["id"]) for r in old])
    return len(old)

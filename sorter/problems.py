"""Explain why a file could not be read, and let the user deal with it."""
import html, os, re
from datetime import datetime
from . import db, dupes, media, scanner

REASONS = {     # key: (title, what it means), in the order shown
    "webpage": ("Saved web pages, not pictures", "The download failed, and an error page was saved under a picture's name. There is no picture inside. You would need to download it again."),
    "text": ("Text files, not pictures", "These hold text under a picture or video name, usually from a failed download."),
    "empty": ("Empty files", "These contain nothing at all."),
    "blank": ("Blank data", "The file has a size but holds only zeros, usually after an interrupted download or a disk problem."),
    "damaged": ("Damaged or cut off", "Part of the file is missing or corrupt. Some still show part of the picture, so look before removing them."),
    "wrongtype": ("Wrong file extension", "The contents are a different kind of file than the name says. Renaming the file may fix it."),
    "huge": ("Too large to open safely", "The picture has more pixels than this program will load. The file itself is probably fine."),
    "slow": ("Took too long to read", "The file may be fine. Try checking it again."),
    "locked": ("Could not be opened", "Windows refused access, or another program is using the file. Try checking it again."),
    "unknown": ("Unrecognized format", "The contents match no picture or video format this program knows."),
}


def _format(b):
    if b[:3] == b"\xff\xd8\xff":
        return "JPEG", "image"
    if b[:4] == b"\x89PNG":
        return "PNG", "image"
    if b[:4] == b"GIF8":
        return "GIF", "image"
    if b[:4] == b"RIFF":
        return {b"WEBP": ("WebP", "image"), b"AVI ": ("AVI", "video")}.get(b[8:12])
    if b[4:8] == b"ftyp":
        return ("AVIF/HEIC", "image") if b[8:12] in (b"avif", b"avis", b"heic", b"heix", b"mif1") else ("MP4", "video")
    if b[:4] == b"\x1aE\xdf\xa3":
        return "WebM/MKV", "video"
    if b[:4] == b"%PDF":
        return "PDF", "other"
    if b[:4] in (b"PK\x03\x04", b"Rar!") or b[:2] == b"7z":
        return "archive", "other"
    return None


def diagnose(path, ext, error):
    """Return (reason key, short detail) by looking at the contents."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            b = f.read(65536)
            blank = size > 0 and not any(b)
            while blank and (more := f.read(1 << 20)):
                blank = not any(more)
    except OSError as e:
        return "locked", e.strerror or type(e).__name__
    if not size:
        return "empty", ""
    if blank:
        return "blank", ""
    if re.search(r"DecompressionBomb", error or ""):
        return "huge", ""
    if re.search(r"TimeoutExpired|timed out", error or ""):
        return "slow", ""
    if re.match(r"PermissionError", error or ""):
        return "locked", "It can be opened now"
    known = _format(b)
    if known:
        name, kind = known
        expected = "video" if ext in media.VIDEO else "image"
        if kind != expected:
            return "wrongtype", f"Contents are {name}"
        return "damaged", "Ends too early" if "truncated" in (error or "").lower() else f"{name} data with errors"
    text = b.decode("utf-8", "ignore")
    if re.match(r"\s*(<!doctype html|<html|<head|<body|<\?xml|<error|<!--)", text.lstrip("\ufeff"), re.I):
        m = re.search(r"<(title|h1|message|code)[^>]*>(.*?)</\1>", text, re.I | re.S)
        said = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", m[2]))).strip()[:120] if m else ""
        return "webpage", f"Page says: {said}" if said else ""
    if b"\0" not in b and sum(c < 9 or 13 < c < 32 for c in b) == 0 and len(text) > len(b) * 0.9:
        return "text", f"Starts with: {re.sub(chr(92) + 's+', ' ', text).strip()[:80]}"
    return "unknown", ""


def count(_=None):
    return db.connect().execute("SELECT COUNT(*) FROM files WHERE missing=0 AND error IS NOT NULL").fetchone()[0]


def view(_):
    con = db.connect()
    rows = [dict(r) for r in con.execute("SELECT id,path,name,ext,size,taken,error,problem FROM files WHERE missing=0 AND error IS NOT NULL "
                                         "ORDER BY folder,name LIMIT 3000")]
    found, groups = [], {k: [] for k in REASONS}
    for r in rows:
        key, _, detail = (r.pop("problem") or "").partition("|")
        if key not in REASONS:
            key, detail = diagnose(r["path"], r["ext"], r["error"])
            if key != "locked":              # that can change without the file changing
                found.append((f"{key}|{detail}", r["id"]))
        r["detail"] = detail
        groups[key].append(r)
    if found:
        with db.write_lock, con:
            con.executemany("UPDATE files SET problem=? WHERE id=?", found)
    return {"total": count(), "shown": len(rows), "groups": [
        {"key": k, "title": REASONS[k][0], "help": REASONS[k][1], "files": g} for k, g in groups.items() if g]}


def _chosen(ids):
    """Only files still listed as unreadable can be acted on from this screen."""
    con, out = db.connect(), []
    for i in ids:
        r = con.execute("SELECT * FROM files WHERE id=? AND missing=0 AND error IS NOT NULL", (int(i),)).fetchone()
        if r:
            out.append(r)
    return out


def recheck(ids, job):
    """Read files again from scratch, contents included."""
    con = db.connect()
    rows = _chosen(ids)
    job.total, job.message, fixed, gone = len(rows), "Checking files again", 0, 0
    for r in rows:
        if job.cancelled:
            break
        try:
            st = os.stat(r["path"])
        except OSError:
            with db.write_lock, con:
                con.execute("UPDATE files SET missing=1 WHERE id=?", (r["id"],))
            gone += 1
            job.done += 1
            continue
        new = list(scanner._inspect((r["path"], r["ext"], st)))
        if new[-1] is None:
            try:
                media.frames(r["path"], new[4], new[9])
            except Exception as e:
                new[-1] = f"{type(e).__name__}: {e}"[:300]
        with db.write_lock, con:
            con.execute(scanner.UPSERT, new)
        fixed += new[-1] is None
        job.done += 1
    return (f"{fixed:,} readable now, {job.done - fixed - gone:,} still unreadable" + (f", {gone:,} no longer there" if gone else "")
            + (". Run Tag with AI to include the fixed files." if fixed else ""))


def remove(ids, job):
    """Send chosen unreadable files to the Recycle Bin."""
    con, rows = db.connect(), _chosen(ids)
    job.total, job.message = len(rows), "Moving files to the Recycle Bin"
    when, freed = datetime.now().isoformat(sep=" ", timespec="seconds"), 0
    for r in rows:
        if job.cancelled:
            break
        note = None
        try:
            if not dupes._fresh(r):
                raise OSError("file changed since it was listed; check it again first")
            dupes.recycle(r["path"])
            freed += r["size"]
        except OSError as e:
            note = str(e)[:300]
            job.errors += 1
        with db.write_lock, con:
            if note is None:
                con.execute("UPDATE files SET missing=1 WHERE id=?", (r["id"],))
                con.execute("DELETE FROM dupes WHERE file_id=?", (r["id"],))
            con.execute("INSERT INTO deletions(created,path,kept,size,note) VALUES(?,?,'',?,?)", (when, r["path"], r["size"], note))
        job.done += 1
    return (f"{job.done - job.errors:,} files moved to the Recycle Bin" + (f", {job.errors:,} skipped (see History)" if job.errors else ""))

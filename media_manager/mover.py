"""Planning, moving and undoing. Nothing is ever overwritten.

Each move is written to the journal before the file is touched, so a crash or
power cut can always be reconciled by recover().
"""
import hashlib, os, shutil
from datetime import datetime
from . import db, rules as R


def lp(p):
    """Allow paths beyond Windows' 260-character limit."""
    p = os.path.abspath(p)
    if os.name != "nt" or p.startswith("\\\\?\\"):
        return p
    return "\\\\?\\UNC\\" + p[2:] if p.startswith("\\\\") else "\\\\?\\" + p


EVERYTHING = "(everything)"      # stands in for the rule name when gathering


def _destination(dest):
    if not dest or not os.path.isabs(dest):
        raise ValueError("Choose a full destination path, such as D:\\Sorted")
    dest = os.path.abspath(dest)
    if not os.path.isdir(os.path.splitdrive(dest)[0] + os.sep):
        raise ValueError(f"The drive for {dest} is not available")
    if os.path.isfile(dest):
        raise ValueError(f"{dest} is a file, not a folder")
    return dest


def make_plan(dest, ruleset, job):
    """Plan a sort: each file goes to the folder its first matching rule names."""
    dest = _destination(dest)
    R.validate(ruleset)
    return _plan(dest, ((rule["name"], os.path.join(dest, *R.folder_for(rule["folder"], f)), f)
                        for rule, f in R.assign(ruleset)), job)


def gather_plan(dest, flatten, unreadable, job):
    """Plan moving every scanned file straight into one folder.

    Files already somewhere inside that folder stay put unless flatten is set, so
    gathering into a sorted collection does not undo the sorting.
    """
    dest = _destination(dest)
    inside = os.path.normcase(dest).rstrip(os.sep) + os.sep
    skipped = 0

    def items():
        nonlocal skipped
        for f in db.connect().execute("SELECT * FROM files WHERE missing=0 AND (error IS NULL OR ?) ORDER BY id", (bool(unreadable),)):
            if not flatten and os.path.normcase(f["folder"]).startswith(inside):
                skipped += 1
            else:
                yield EVERYTHING, dest, f
    result = _plan(dest, items(), job)
    return result + (f", {skipped:,} left in its subfolders" if skipped else "")


def move_to(ids, dest, job):
    """Move chosen files into a folder straight away. Undoable from History."""
    dest, con = _destination(dest), db.connect()
    rows = [r for i in dict.fromkeys(map(int, ids))
            if (r := con.execute("SELECT * FROM files WHERE id=? AND missing=0", (i,)).fetchone())]
    result = _plan(dest, (("Moved from the Library", dest, r) for r in rows), job)
    bid = con.execute("SELECT id FROM batches WHERE status='planned'").fetchone()
    if not bid or not con.execute("SELECT 1 FROM moves WHERE batch_id=?", (bid[0],)).fetchone():
        return result
    job.done = 0
    return apply(bid[0], job)


def _plan(dest, items, job):
    con = db.connect()
    used, listing, rows, already, suffix = set(), {}, [], 0, {}
    job.message = "Working out destinations"
    for rule, folder, f in items:
        if job.cancelled:
            return "Stopped"
        job.done += 1
        if os.path.normcase(folder) == os.path.normcase(f["folder"]):
            already += 1
            continue
        key = os.path.normcase(folder)
        if key not in listing:
            try:
                listing[key] = {n.lower() for n in os.listdir(lp(folder))}
            except OSError:
                listing[key] = set()
        stem, ext = os.path.splitext(f["name"])
        name, n = f["name"], suffix.get((key, f["name"].lower()), 2)
        while name.lower() in listing[key] or (key, name.lower()) in used:
            name, n = f"{stem} ({n}){ext}", n + 1
        suffix[(key, f["name"].lower())] = n         # many sources can share a name; do not recount
        used.add((key, name.lower()))
        rows.append((f["id"], f["path"], os.path.join(folder, name), f["size"], f["mtime_ns"], rule))
    with db.write_lock, con:
        old = "SELECT id FROM batches WHERE status='planned'"
        con.execute(f"DELETE FROM moves WHERE batch_id IN ({old})")
        con.execute("DELETE FROM batches WHERE status='planned'")
        bid = con.execute("INSERT INTO batches(created,dest,status) VALUES(?,?,'planned')",
                          (datetime.now().isoformat(sep=" ", timespec="seconds"), dest)).lastrowid
        con.executemany("INSERT INTO moves(batch_id,file_id,src,dst,size,mtime_ns,rule,status) "
                        "VALUES(?,?,?,?,?,?,?,'planned')", [(bid, *r) for r in rows])
    return f"{len(rows):,} files to move, {already:,} already in place"


def _sha(p):
    with open(p, "rb") as f:
        return hashlib.file_digest(f, "sha256").digest()


def _same_drive(a, b):
    return os.path.splitdrive(os.path.abspath(a))[0].lower() == os.path.splitdrive(os.path.abspath(b))[0].lower()


def transfer(src, dst):
    s, d = lp(src), lp(dst)
    os.makedirs(os.path.dirname(d), exist_ok=True)
    if os.path.lexists(d):
        raise FileExistsError("a file with that name is already there")
    if _same_drive(src, dst):
        os.rename(s, d)          # on Windows this refuses to overwrite
        return
    tmp = d + ".partial"
    try:
        shutil.copy2(s, tmp)
        if _sha(s) != _sha(tmp):
            raise OSError("copy did not match the original")
        os.rename(tmp, d)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    os.remove(s)                 # only after a verified copy is in place


def _space_check(con, bid, a, b):
    need = {}
    for r in con.execute(f"SELECT {a} s,{b} d,size FROM moves WHERE batch_id=? AND status IN('planned','done')", (bid,)):
        if not _same_drive(r["s"], r["d"]):
            drive = os.path.splitdrive(r["d"])[0] + os.sep
            need[drive] = need.get(drive, 0) + r["size"]
    for drive, n in need.items():
        if n + 1e9 > shutil.disk_usage(drive).free:
            raise ValueError(f"Not enough free space on {drive}: {n / 1e9:.1f} GB needed")


def _relocate(con, file_id, path):
    con.execute("DELETE FROM files WHERE path=? AND id<>? AND missing=1", (path, file_id))
    con.execute("UPDATE files SET path=?,folder=?,name=?,missing=0 WHERE id=?",
                (path, os.path.dirname(path), os.path.basename(path), file_id))


def _run(bid, job, undo):
    con = db.connect()
    a, b = ("dst", "src") if undo else ("src", "dst")
    before, during, after = ("done", "undoing", "undone") if undo else ("planned", "moving", "done")
    _space_check(con, bid, a, b)
    rows = con.execute(f"SELECT * FROM moves WHERE batch_id=? AND status=? ORDER BY id {'DESC' if undo else ''}",
                       (bid, before)).fetchall()
    job.total, job.message = len(rows), "Undoing moves" if undo else "Moving files"
    for r in rows:
        if job.cancelled:
            break
        frm, to = r[a], r[b]
        try:
            st = os.stat(lp(frm))
            if st.st_size != r["size"] or (not undo and st.st_mtime_ns != r["mtime_ns"]):
                raise OSError("file changed since the preview" if not undo else "file changed since it was moved")
            with db.write_lock, con:
                con.execute("UPDATE moves SET status=?,note=NULL WHERE id=?", (during, r["id"]))
            transfer(frm, to)
            with db.write_lock, con:
                con.execute("UPDATE moves SET status=? WHERE id=?", (after, r["id"]))
                _relocate(con, r["file_id"], to)
        except Exception as e:
            job.errors += 1
            # If the file did arrive, keep the journal truthful about where it is.
            arrived = os.path.exists(lp(to)) and not os.path.exists(lp(frm))
            with db.write_lock, con:
                con.execute("UPDATE moves SET status=?,note=? WHERE id=?",
                            (after if arrived else before if undo else "failed", str(e)[:300], r["id"]))
                if arrived:
                    _relocate(con, r["file_id"], to)
        job.done += 1
    if undo:
        _prune(con, bid)
    left = con.execute("SELECT COUNT(*) FROM moves WHERE batch_id=? AND status='done'", (bid,)).fetchone()[0]
    with db.write_lock, con:
        con.execute("UPDATE batches SET status=? WHERE id=?", ("undone" if undo and not left else "applied", bid))
    ok = job.done - job.errors
    return (f"{'Stopped. ' if job.cancelled else ''}{ok:,} files {'returned' if undo else 'moved'}"
            + (f", {job.errors:,} skipped (see History)" if job.errors else ""))


def _prune(con, bid):
    """After undo, remove folders this program made, only where now empty."""
    dest = con.execute("SELECT dest FROM batches WHERE id=?", (bid,)).fetchone()[0]
    dirs = {os.path.dirname(r[0]) for r in con.execute("SELECT dst FROM moves WHERE batch_id=? AND status='undone'", (bid,))}
    for d in sorted(dirs, key=len, reverse=True):
        while len(d) > len(dest):
            try:
                os.rmdir(lp(d))          # fails, harmlessly, unless empty
            except OSError:
                break
            d = os.path.dirname(d)


def apply(bid, job):
    row = db.connect().execute("SELECT status FROM batches WHERE id=?", (bid,)).fetchone()
    if not row or row[0] != "planned":
        raise ValueError("That preview is out of date. Make a new one.")
    with db.write_lock, db.connect() as con:
        con.execute("UPDATE batches SET status='applied' WHERE id=?", (bid,))
    return _run(bid, job, False)


def undo(bid, job):
    return _run(bid, job, True)


def recover():
    """Settle any move that was in flight when the program last stopped."""
    con = db.connect()
    for r in con.execute("SELECT * FROM moves WHERE status IN('moving','undoing')").fetchall():
        undoing = r["status"] == "undoing"
        frm, to = (r["dst"], r["src"]) if undoing else (r["src"], r["dst"])
        here, there = os.path.exists(lp(frm)), os.path.exists(lp(to))
        with db.write_lock, con:
            if there and not here:
                con.execute("UPDATE moves SET status=? WHERE id=?", ("undone" if undoing else "done", r["id"]))
                _relocate(con, r["file_id"], to)
            else:
                note = "interrupted; a complete copy exists in both places" if there else "interrupted; file was not moved"
                con.execute("UPDATE moves SET status=?,note=? WHERE id=?", ("done" if undoing else "failed", note, r["id"]))

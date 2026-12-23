"""Things the user can do to a file from the Library."""
import os, re, subprocess
from datetime import datetime
from . import db, dupes, media, mover, rules


def path_of(file_id):
    r = db.connect().execute("SELECT path FROM files WHERE id=?", (int(file_id),)).fetchone()
    if not r or not os.path.isfile(r[0]):
        raise ValueError("That file is no longer there. Scan its folder again to update the Library.")
    return r[0]


def open_file(q):
    """Open in whatever app Windows uses for this type."""
    os.startfile(path_of(q["id"]))
    return {"ok": True}


def open_with(q):
    """Windows' own app chooser."""
    subprocess.Popen(f'rundll32.exe shell32.dll,OpenAs_RunDLL {path_of(q["id"])}')
    return {"ok": True}


def reveal(q):
    subprocess.Popen(f'explorer /select,"{path_of(q["id"])}"')
    return {"ok": True}


def copy(q):
    """Put the files themselves on the clipboard, ready to paste into a folder or a chat."""
    paths = [path_of(i) for i in q["ids"]]
    if not paths:
        raise ValueError("Select some files first")
    # Paths go in through standard input, never as part of the command.
    code = ("[Console]::InputEncoding=[Text.UTF8Encoding]::new($false);"
            "Set-Clipboard -LiteralPath @([Console]::In.ReadToEnd() -split \"`n\" | Where-Object {$_})")
    p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-STA", "-Command", code], timeout=60,
                       input="\n".join(paths).encode("utf-8"), capture_output=True, creationflags=media.NO_WINDOW)
    if p.returncode or p.stderr.strip():
        raise ValueError("Windows could not copy the files")
    return {"copied": len(paths)}


def rename(q):
    """Give a file a new name in the same folder. The extension always stays."""
    old, stem = path_of(q["id"]), str(q["name"]).strip()
    if not stem or re.search(r'[<>:"/\\|?*\x00-\x1f]', stem) or rules._RESERVED.fullmatch(stem):
        raise ValueError('That name will not work in Windows. Avoid < > : " / \\ | ? * and leave it at least one character long.')
    new = os.path.join(os.path.dirname(old), stem + os.path.splitext(old)[1])
    if new == old:
        return {"ok": True}
    if os.path.lexists(mover.lp(new)) and os.path.normcase(new) != os.path.normcase(old):
        raise ValueError("A file with that name is already in this folder.")
    try:
        os.rename(mover.lp(old), mover.lp(new))
    except OSError as e:
        raise ValueError(f"Not renamed: {e.strerror or e}")
    con = db.connect()
    with db.write_lock, con:
        mover._relocate(con, int(q["id"]), new)
        # Keep earlier sorts undoable: they need to know where the file is now.
        con.execute("UPDATE moves SET dst=? WHERE file_id=? AND dst=? AND status='done'", (new, int(q["id"]), old))
    return {"ok": True}


def recycle_all(rows, kept, job, only_if_unchanged=True):
    """Recycle files one by one, recording each in History. Returns the last problem, if any."""
    con, problem = db.connect(), None
    job.total, job.message = len(rows), "Moving files to the Recycle Bin"
    when = datetime.now().isoformat(sep=" ", timespec="seconds")
    for r in rows:
        if job.cancelled:
            break
        note = None
        try:
            if only_if_unchanged and not dupes._fresh(r):
                raise OSError("file changed since it was listed; check it again first")
            if not os.path.isfile(r["path"]):
                raise OSError("file is no longer there")
            dupes.recycle(r["path"])
        except OSError as e:
            note = problem = str(e)[:300]
            job.errors += 1
        with db.write_lock, con:
            if note is None:
                con.execute("UPDATE files SET missing=1 WHERE id=?", (r["id"],))
                con.execute("DELETE FROM dupes WHERE file_id=?", (r["id"],))
            con.execute("INSERT INTO deletions(created,path,kept,size,note) VALUES(?,?,?,?,?)", (when, r["path"], kept, r["size"], note))
        job.done += 1
    return problem


def summary(job):
    return (f"{'Stopped. ' if job.cancelled else ''}{job.done - job.errors:,} files moved to the Recycle Bin"
            + (f", {job.errors:,} skipped (see History)" if job.errors else ""))


def delete(ids, job):
    con = db.connect()
    rows = [r for i in dict.fromkeys(map(int, ids))
            if (r := con.execute("SELECT * FROM files WHERE id=? AND missing=0", (i,)).fetchone())]
    # The user is looking at the file as it is now, so an edit since the scan does not matter.
    problem = recycle_all(rows, None, job, only_if_unchanged=False)
    if problem and len(rows) == 1:
        raise ValueError(f"Not deleted: {problem}")
    return summary(job)

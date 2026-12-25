"""Daily copies of the library index: tags, categories, favorites and undo history."""
import sqlite3
from datetime import date
from . import db

KEEP = 3


def daily():
    """Copy the index once a day, before anything changes it. Returns the new file, if one was made."""
    source, folder = db.DATA / "library.db", db.DATA / "backups"
    target = folder / f"library-{date.today().isoformat()}.db"
    if target.exists() or not source.exists() or not source.stat().st_size:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".part")
    part.unlink(missing_ok=True)
    try:
        src, dst = sqlite3.connect(source, timeout=30), sqlite3.connect(part)
        try:
            src.backup(dst)              # safe even with changes still in the write-ahead log
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("the library index looks damaged")
        finally:
            src.close()
            dst.close()
        part.replace(target)
    except BaseException:
        part.unlink(missing_ok=True)     # a failed copy never pushes out a good one
        raise
    for old in sorted(folder.glob("library-????-??-??.db"))[:-KEEP]:
        old.unlink()
    return target

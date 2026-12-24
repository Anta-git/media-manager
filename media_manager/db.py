"""SQLite index. One connection per thread; writers share a lock."""
import os, sqlite3, threading
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("MEDIA_MANAGER_DATA") or APP / "data")
MODEL_DIR = Path(os.environ.get("MEDIA_MANAGER_MODEL") or APP / "models" / "wd-eva02-large-tagger-v3")

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE COLLATE NOCASE,
  folder TEXT, name TEXT, ext TEXT, kind TEXT, size INTEGER, mtime_ns INTEGER,
  width INTEGER, height INTEGER, duration REAL, taken TEXT, date_source TEXT,
  source TEXT, camera TEXT, gps TEXT, error TEXT, missing INTEGER DEFAULT 0,
  tagged INTEGER DEFAULT 0, rating TEXT, character TEXT, embedding BLOB,
  category TEXT, category_score REAL, taught TEXT);
CREATE INDEX IF NOT EXISTS files_taken ON files(taken);
CREATE INDEX IF NOT EXISTS files_tagged ON files(tagged);
CREATE TABLE IF NOT EXISTS tags(id INTEGER PRIMARY KEY, name TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS file_tags(
  file_id INTEGER, tag_id INTEGER, score REAL, PRIMARY KEY(file_id, tag_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS file_tags_tag ON file_tags(tag_id, file_id);
CREATE TABLE IF NOT EXISTS batches(
  id INTEGER PRIMARY KEY, created TEXT, dest TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS moves(
  id INTEGER PRIMARY KEY, batch_id INTEGER, file_id INTEGER, src TEXT, dst TEXT,
  size INTEGER, mtime_ns INTEGER, rule TEXT, status TEXT, note TEXT);
CREATE INDEX IF NOT EXISTS moves_batch ON moves(batch_id, status);
CREATE TABLE IF NOT EXISTS prints(
  file_id INTEGER PRIMARY KEY, size INTEGER, mtime_ns INTEGER, sha BLOB, sig BLOB);
CREATE TABLE IF NOT EXISTS dupes(
  group_id INTEGER, file_id INTEGER PRIMARY KEY, kind TEXT, match TEXT, keep INTEGER);
CREATE INDEX IF NOT EXISTS dupes_group ON dupes(group_id);
CREATE TABLE IF NOT EXISTS deletions(
  id INTEGER PRIMARY KEY, created TEXT, path TEXT, kept TEXT, size INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""
_local = threading.local()
write_lock = threading.RLock()


def connect():
    con = getattr(_local, "con", None)
    if con is None:
        DATA.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(DATA / "library.db", timeout=60)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        _local.con = con
    return con


def init():
    with write_lock, connect() as con:
        con.executescript(SCHEMA)
        have = {r[1] for r in con.execute("PRAGMA table_info(files)")}
        for column, kind in (("problem", "TEXT"), ("favorite", "INTEGER DEFAULT 0")):
            if column not in have:                       # libraries made before this existed
                con.execute(f"ALTER TABLE files ADD COLUMN {column} {kind}")


def close():
    con = getattr(_local, "con", None)
    if con is not None:
        con.close()
        _local.con = None

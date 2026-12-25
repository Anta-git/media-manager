"""Find pictures that look alike, by comparing what the AI saw in each one.

Tagging stores a 1024-number embedding per file. They are unit length, so a
matrix product gives every cosine similarity at once. That exact search is fast
enough for 100,000 files (see tools/benchmark.py), so there is no approximate
index to build, tune or keep up to date.
"""
import threading
import numpy as np
from . import db

_lock, _cache, _version = threading.Lock(), None, 0


def reset():
    """Call after storing embeddings, so the next search reads them again."""
    global _version
    _version += 1


def _load():
    global _cache
    with _lock:
        if not _cache or _cache[0] != _version:
            version = _version           # taken first: a change while loading must trigger another load
            _cache = None                # free the old copy before building the new one
            ids, rows = [], []
            for r in db.connect().execute("SELECT id,embedding FROM files WHERE embedding IS NOT NULL ORDER BY id"):
                ids.append(r[0])
                rows.append(r[1])
            matrix = np.empty((len(rows), len(rows[0]) // 2 if rows else 0), np.float32)
            for i, b in enumerate(rows):
                matrix[i] = np.frombuffer(b, np.float16)
            _cache = version, np.array(ids, np.int64), matrix
        return _cache[1:]


def rank(file_id, candidates):
    """Order candidate file IDs from most to least similar. Returns (ids, scores)."""
    ids, matrix = _load()
    at = np.searchsorted(ids, file_id)
    if at == len(ids) or ids[at] != file_id:
        raise ValueError("The AI has not looked at this file yet. Run Tag with AI in Set up first.")
    keep = np.isin(ids, np.fromiter(candidates, np.int64))
    keep[at] = False
    scores = (matrix @ matrix[at])[keep]
    order = np.argsort(-scores, kind="stable")
    return ids[keep][order], scores[order]

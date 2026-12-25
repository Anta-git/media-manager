# Media Manager

A local-first app for browsing, searching, de-duplicating and organizing very large image and video collections. It
tags files with a vision model on your own graphics card, so nothing is uploaded.

- **Search language**: `(cat or dog) -type:video width>=1920 year:2023`, parsed into parameterized SQL.
- **Find similar**: ranks the whole library by what the AI saw in a picture, optionally within a search.
- **Teach by example**: mark a few pictures as a category and the rest are sorted to match.
- **Duplicate finder**: matches the same picture across sizes, formats and quality, but treats small edits as different.
- **Safe file handling**: every move is previewed, journaled and undoable, and interrupted moves are recovered.

## How it works

| Part | Approach |
|---|---|
| `query.py` | Recursive descent parser. User text only ever becomes SQL parameters, and errors point at the character. |
| `similar.py` | Exact cosine search over 1024-number embeddings with NumPy. |
| `tagger.py` | Parallel image decoding feeds batched GPU inference; a small classifier learns categories from embeddings. |
| `dupes.py` | Compact fingerprints find candidates, then a strict local comparison confirms them. |
| `mover.py` | Write-ahead journal, crash recovery and checksum-verified moves between drives. |
| `server.py` | Python standard library HTTP server, bound to this PC, with a per-run token and host checks. |
| `static/index.html` | One page of plain JavaScript, with no build step or dependencies. |

**Why exact similarity search?** An approximate index would be faster, but needs building, tuning and updating. On a
made-up library of 100,000 files with 2.3 million tags, exact search takes about 0.4 seconds, after about 1.2 seconds for the
first one (desktop PC, `python tools/benchmark.py`). That is quick enough to keep the simpler design.

**How is the parser tested?** Besides fixed cases, a test builds 300 random expressions alongside equivalent Python
functions and checks that both select the same files.

## Using it

Double-click `Start Media Manager.bat`, then work through the tabs:

1. **Set up**: scan a folder, then run AI tagging. Both can be stopped and continued.
2. **Library**: search, filter, and save searches you use often. Press `/` to search; **Search tips** lists the syntax. Click a picture to view it; right-click it, or select several, to open, copy,
   rename, move or delete them. Press F while viewing to mark a favorite. Delete sends files to
   the Recycle Bin. Click tags in the side list to narrow the results; counts follow the current filters. Select examples of a category, such as Memes, and press Teach. Teach at least
   two categories (for example Memes and Art) with 5 or more examples each, then press Apply to all files.
3. **Duplicates**: find identical files, and the same picture at another size, format or quality. Review them, then
   move the extras to the Recycle Bin. Small edits count as different pictures.
4. **Sort**: adjust the rules, make a preview, then move. Or choose **Everything into one folder** to gather files from
   every scanned folder into one place.
5. **Unreadable**: files that could not be opened, grouped by cause. Find them in Explorer, check them again, or
   move them to the Recycle Bin.
6. **History**: undo any sort, and see which files were removed.

## Good to know

- Nothing moves until you approve a preview. Files are never overwritten, and only
  files you confirm are removed, to the Recycle Bin. Name clashes get ` (2)` added.
- Moves to another drive are copied and checksum-verified before the original is removed.
- Dates come from photo metadata, then the ID in Twitter and 4chan filenames, then video metadata, then the
  file's modified date. Filename dates are when the file was posted.
- `data/` holds the index, move history and thumbnails. Deleting it loses the ability to undo.
- The index is backed up to `data/backups/` on the first start of each day, keeping the last 3. To restore one, close the
  app, delete `library.db`, `library.db-wal` and `library.db-shm` from `data/`, then copy the backup there as `library.db`.
  Backups cover tags, categories, favorites and history, not the pictures themselves.
- It uses ComfyUI's Python (`../ComfyUI/.venv`) without changing it. If you move either folder, edit `PY` in the
  .bat file. Any Python 3.11+ works after `pip install -r requirements-ai.txt`. ffmpeg must be on PATH.
- The AI is SmilingWolf's wd-eva02-large-tagger-v3 (Apache 2.0). Close ComfyUI while tagging to free graphics memory.

## Tests

    pip install -r requirements.txt
    python -m unittest discover tests

The tests use a stand-in for the AI model, so they need no graphics card or download. GitHub Actions runs them on
Windows with Python 3.11 and 3.13 for every push.
